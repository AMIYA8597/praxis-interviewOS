import os
import time
import threading
import numpy as np
import logging
from typing import Dict, Any, Optional

from .protocol import RealtimeTranscriber
from .local_faster_whisper import FasterWhisperTranscriber, _get_model
from .cloud_groq import GroqCloudTranscriber

logger = logging.getLogger(__name__)

# The RTF describes the hardware, not a session, so it is measured once per process.
_rtf_cache: Optional[float] = None
_rtf_lock = threading.Lock()


def compute_local_rtf() -> float:
    """
    Measures the Real-Time Factor (RTF) of the local faster-whisper model.
    A 2-second dummy audio chunk is transcribed to measure wall-clock latency.

    The model is loaded before the timer starts: the first call otherwise measures
    the (multi-second) model load and wrongly reports the hardware as too slow.
    The result is cached for the life of the process.
    """
    global _rtf_cache
    with _rtf_lock:
        if _rtf_cache is not None:
            return _rtf_cache

        logger.info("Measuring local STT Real-Time Factor (RTF)...")
        _get_model()  # load weights outside the timed region

        # 2 seconds of 16kHz audio (seeded so the benchmark is reproducible)
        duration_sec = 2.0
        num_samples = int(16000 * duration_sec)
        rng = np.random.default_rng(0)
        fake_audio = rng.integers(-32768, 32767, num_samples, dtype=np.int16).tobytes()

        transcriber = FasterWhisperTranscriber()

        start_t = time.perf_counter()
        # Synchronously run the private method for benchmarking purposes
        _ = transcriber._run_faster_whisper(fake_audio)
        end_t = time.perf_counter()

        processing_time = end_t - start_t
        rtf = processing_time / duration_sec
        logger.info(f"Local STT RTF: {rtf:.3f} (Processed {duration_sec}s of audio in {processing_time:.3f}s)")

        _rtf_cache = rtf
        return rtf

def select_transcriber(hardware_profile: Dict[str, Any], settings: Dict[str, Any], enqueue_event_cb=None) -> RealtimeTranscriber:
    local_only = settings.get("LOCAL_ONLY_MODE", "true").lower() == "true"
    groq_key = os.environ.get("GROQ_API_KEY")
    
    # Check if Groq is preferred/configured
    # In an actual deployment, this preference might come from user settings.
    # We always benchmark local RTF to make the safety check.
    try:
        local_rtf = compute_local_rtf()
    except Exception as e:
        logger.error(f"Failed to measure local RTF: {e}")
        local_rtf = 999.0  # assume unacceptably slow if failing
        
    rtf_safety_threshold = 0.7
    
    if local_rtf > rtf_safety_threshold:
        msg = f"Local transcription is running slower than real-time on this hardware (RTF {local_rtf:.2f} > {rtf_safety_threshold}). Configure a cloud STT provider in Settings for better performance."
        logger.warning(msg)
        if enqueue_event_cb:
            # Envelope lives in the realtime service; the gateway must not hard-depend on it.
            try:
                from realtime_agent.app.protocol import Envelope
            except ImportError:
                Envelope = None
            if Envelope is not None:
                evt = Envelope(
                    type="system.alert",
                    session_id="",
                    sequence=0,
                    payload={"message": msg, "severity": "warning"}
                )
                enqueue_event_cb(evt)
            
        if not local_only and groq_key:
            logger.info("Routing to cloud_groq STT due to high local RTF.")
            return GroqCloudTranscriber()
        else:
            logger.warning("Forced to use local STT despite high RTF due to LOCAL_ONLY_MODE or missing API key.")
            return FasterWhisperTranscriber()
    else:
        logger.info(f"Local STT is sufficiently fast (RTF {local_rtf:.2f}). Using local_faster_whisper.")
        return FasterWhisperTranscriber()
