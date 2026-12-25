"""
Best-effort schema self-heal run at API startup.

The canonical schema lives in `supabase/migrations`. This only covers databases that missed
`20260919000000_extend_applications.sql`, which left the application tracker returning 500s.

It must never stop the API from starting: liveness probes (and the CI image check) run the
container without a reachable database, and a crash there takes the whole service down for
the sake of one optional page.
"""
import asyncio
import logging
from typing import List

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

logger = logging.getLogger(__name__)

APPLICATION_COLUMNS = ("company", "role", "source", "recruiter", "interview_round", "next_action", "notes")
SCHEMA_PATCH_TIMEOUT_S = 10.0
# A waiting ALTER TABLE blocks every later query on the table, so give up quickly instead.
SCHEMA_PATCH_LOCK_TIMEOUT = "3s"


async def ensure_application_columns(engine: AsyncEngine) -> List[str]:
    """Add whichever `applications` tracker columns are missing; return the ones added."""
    if engine.dialect.name != "postgresql":
        return []
    async with engine.begin() as conn:
        # A catalog read takes no lock on `applications`. ALTER TABLE needs an ACCESS EXCLUSIVE
        # lock even with IF NOT EXISTS, so only issue it when something is actually missing.
        result = await conn.execute(
            text(
                "SELECT attname FROM pg_attribute "
                "WHERE attrelid = to_regclass('applications') AND attnum > 0 AND NOT attisdropped"
            )
        )
        present = {row[0] for row in result}
        if not present:
            return []  # table not created yet: the migrations have not run, nothing to patch
        missing = [col for col in APPLICATION_COLUMNS if col not in present]
        if not missing:
            return []
        await conn.execute(text(f"SET LOCAL lock_timeout = '{SCHEMA_PATCH_LOCK_TIMEOUT}'"))
        # Column names come from the constant above, never from input.
        await conn.execute(
            text(
                "ALTER TABLE applications "
                + ", ".join(f"ADD COLUMN IF NOT EXISTS {col} text" for col in missing)
            )
        )
    return missing


async def apply_startup_schema_patches(
    engine: AsyncEngine, timeout_s: float = SCHEMA_PATCH_TIMEOUT_S
) -> None:
    """Run the self-heal; log and carry on if the database is unavailable or slow."""
    try:
        added = await asyncio.wait_for(ensure_application_columns(engine), timeout=timeout_s)
    except Exception as e:  # unreachable DB, missing privilege, lock or startup timeout
        logger.warning(
            "schema_patch_skipped",
            extra={"table": "applications", "error_type": type(e).__name__},
        )
        return
    if added:
        logger.warning("schema_patch_applied", extra={"table": "applications", "columns": added})
