"""
The API must start, and answer its liveness probe, without a reachable database.

Regression: a startup `ALTER TABLE` ran unconditionally in the lifespan and aborted startup on
any database error, so the CI image check (which runs the container with no Postgres) failed
and a database blip at deploy time would have crash-looped every new instance.
"""
import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

from backend.app.db import schema_patches as sp


def test_api_starts_and_answers_liveness_without_a_database(monkeypatch):
    """Mirrors the CI `docker-build-check` step: no Postgres, no Redis, /health/live must answer."""
    from fastapi.testclient import TestClient

    from backend.app import main as backend_main
    from packages.config.settings import Settings

    async def no_queue(_url):
        return None

    monkeypatch.setattr(backend_main, "create_arq_pool", no_queue)  # skip the Redis connect timeout
    cfg = Settings(
        APP_ENV="test",
        DATABASE_URL="postgresql://praxis:unused@127.0.0.1:1/praxis",  # nothing listens on port 1
        REDIS_URL="redis://127.0.0.1:1/0",
    )

    with TestClient(backend_main.create_app(cfg)) as client:
        assert client.get("/health/live").status_code == 200


def _fake_engine(present_columns, dialect="postgresql"):
    executed = []
    conn = MagicMock()

    async def execute(stmt, params=None):
        executed.append(str(stmt))
        if len(executed) == 1:  # the pg_attribute lookup
            return [(col,) for col in present_columns]
        return MagicMock()

    conn.execute = execute
    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=conn)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    engine = MagicMock()
    engine.dialect.name = dialect
    engine.begin.return_value = begin_cm
    return engine, executed


async def test_no_ddl_or_table_lock_when_columns_already_exist():
    engine, executed = _fake_engine(("id", *sp.APPLICATION_COLUMNS))

    assert await sp.ensure_application_columns(engine) == []
    assert len(executed) == 1 and "pg_attribute" in executed[0]


async def test_only_missing_columns_are_added_under_a_lock_timeout():
    engine, executed = _fake_engine(("id", "company", "role"))

    added = await sp.ensure_application_columns(engine)

    assert added == ["source", "recruiter", "interview_round", "next_action", "notes"]
    assert "lock_timeout" in executed[1]
    alter = executed[2]
    assert alter.startswith("ALTER TABLE applications ")
    assert alter.count("ADD COLUMN IF NOT EXISTS") == 5  # one statement, one lock acquisition
    assert "EXISTS company " not in alter and "EXISTS role " not in alter


async def test_missing_table_is_left_to_the_migrations():
    engine, executed = _fake_engine(())

    assert await sp.ensure_application_columns(engine) == []
    assert len(executed) == 1


async def test_non_postgres_databases_are_skipped():
    engine, _ = _fake_engine((), dialect="sqlite")

    assert await sp.ensure_application_columns(engine) == []
    engine.begin.assert_not_called()


async def test_database_errors_never_escape(monkeypatch):
    log = MagicMock()
    monkeypatch.setattr(sp, "logger", log)
    engine = MagicMock()
    engine.dialect.name = "postgresql"
    engine.begin.side_effect = ConnectionRefusedError(111, "Connection refused")

    await sp.apply_startup_schema_patches(engine)

    assert log.warning.call_args.args[0] == "schema_patch_skipped"


async def test_a_hanging_database_cannot_stall_startup(monkeypatch):
    log = MagicMock()
    monkeypatch.setattr(sp, "logger", log)

    async def hang(_engine):
        await asyncio.sleep(30)

    monkeypatch.setattr(sp, "ensure_application_columns", hang)

    started = time.perf_counter()
    await sp.apply_startup_schema_patches(MagicMock(), timeout_s=0.05)

    assert time.perf_counter() - started < 5
    assert log.warning.call_args.args[0] == "schema_patch_skipped"
