import contextvars
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger("ReadInstead.Perf")


@dataclass
class GroqCallRecord:
    stage: str
    model: str
    key_slot: str
    latency_s: float
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    usage_source: str = "unavailable"
    retries: int = 0
    rate_limit_errors: int = 0
    success: bool = True
    error_type: Optional[str] = None


@dataclass
class PerformanceTracker:
    """Per-request monotonic performance and API usage tracker (no secrets or PII)."""
    pipeline: str = "unknown"
    video_ref: str = ""
    cache_hit: bool = False
    deduplicated_inflight: bool = False
    _t_start: float = field(default_factory=time.perf_counter)

    # Stage durations (seconds, monotonic)
    metadata_time_s: float = 0.0
    transcription_time_s: float = 0.0
    chunking_time_s: float = 0.0
    ai_chunk_processing_time_s: float = 0.0
    ai_section_synthesis_time_s: float = 0.0
    ai_final_synthesis_time_s: float = 0.0
    ai_qna_flashcards_time_s: float = 0.0
    ai_total_time_s: float = 0.0
    db_cache_lookup_time_s: float = 0.0
    db_write_time_s: float = 0.0
    db_rag_write_time_s: float = 0.0
    db_read_time_s: float = 0.0
    total_time_s: float = 0.0

    # Transcript & chunk metrics
    video_duration_seconds: int = 0
    transcript_source: str = ""
    transcript_is_fallback: bool = False
    transcript_word_count: int = 0
    transcript_char_count: int = 0
    estimated_total_tokens: int = 0
    chunk_count: int = 0
    chunks_processed: int = 0
    chunks_reused: int = 0
    chunk_tokens: List[int] = field(default_factory=list)

    # Groq API usage & reliability metrics
    groq_api_requests: int = 0
    groq_retries: int = 0
    groq_rate_limit_errors: int = 0
    groq_input_tokens: int = 0
    groq_output_tokens: int = 0
    groq_total_tokens: int = 0
    groq_calls: List[GroqCallRecord] = field(default_factory=list)

    # Per-layer transcript extraction telemetry
    transcript_attempts: List[Dict[str, Any]] = field(default_factory=list)

    status: str = "in_progress"
    error_message: Optional[str] = None

    def finalize(self, status: str = "completed", error_message: Optional[str] = None) -> Dict[str, Any]:
        self.total_time_s = round(time.perf_counter() - self._t_start, 6)
        self.status = status
        if error_message:
            self.error_message = error_message
        return self.to_dict()

    def record_groq_call(self, record: GroqCallRecord) -> None:
        self.groq_calls.append(record)
        self.groq_api_requests += 1
        if not record.success:
            self.groq_retries += max(1, record.retries)
        self.groq_rate_limit_errors += record.rate_limit_errors
        self.groq_input_tokens += record.prompt_tokens
        self.groq_output_tokens += record.completion_tokens
        self.groq_total_tokens += record.total_tokens

    def to_dict(self) -> Dict[str, Any]:
        avg_chunk = round(sum(self.chunk_tokens) / len(self.chunk_tokens), 2) if self.chunk_tokens else 0.0
        max_chunk = max(self.chunk_tokens) if self.chunk_tokens else 0
        min_chunk = min(self.chunk_tokens) if self.chunk_tokens else 0
        return {
            "pipeline": self.pipeline,
            "video_ref": self.video_ref,
            "status": self.status,
            "cache_hit": self.cache_hit,
            "deduplicated_inflight": self.deduplicated_inflight,
            "video_duration_seconds": self.video_duration_seconds,
            "transcript": {
                "source": self.transcript_source,
                "is_fallback": self.transcript_is_fallback,
                "word_count": self.transcript_word_count,
                "char_count": self.transcript_char_count,
                "estimated_tokens": self.estimated_total_tokens,
                "attempts": self.transcript_attempts,
            },
            "chunking": {
                "chunk_count": self.chunk_count,
                "chunks_processed": self.chunks_processed,
                "chunks_reused": self.chunks_reused,
                "avg_chunk_tokens": avg_chunk,
                "max_chunk_tokens": max_chunk,
                "min_chunk_tokens": min_chunk,
            },
            "timings_s": {
                "metadata_s": round(self.metadata_time_s, 6),
                "transcription_s": round(self.transcription_time_s, 6),
                "chunking_s": round(self.chunking_time_s, 6),
                "ai_chunk_processing_s": round(self.ai_chunk_processing_time_s, 6),
                "ai_section_synthesis_s": round(self.ai_section_synthesis_time_s, 6),
                "ai_hierarchical_synthesis_s": round(self.ai_section_synthesis_time_s + self.ai_final_synthesis_time_s, 6),
                "ai_final_synthesis_s": round(self.ai_final_synthesis_time_s, 6),
                "ai_qna_flashcards_s": round(self.ai_qna_flashcards_time_s, 6),
                "ai_total_s": round(self.ai_total_time_s, 6),
                "db_cache_lookup_s": round(self.db_cache_lookup_time_s, 6),
                "db_write_s": round(self.db_write_time_s, 6),
                "db_rag_write_s": round(self.db_rag_write_time_s, 6),
                "db_read_s": round(self.db_read_time_s, 6),
                "total_s": round(self.total_time_s, 6),
            },
            "groq": {
                "api_requests": self.groq_api_requests,
                "retries": self.groq_retries,
                "rate_limit_errors": self.groq_rate_limit_errors,
                "input_tokens": self.groq_input_tokens,
                "output_tokens": self.groq_output_tokens,
                "total_tokens": self.groq_total_tokens,
                "calls": [
                    {
                        "stage": c.stage,
                        "model": c.model,
                        "key_slot": c.key_slot,
                        "latency_s": round(c.latency_s, 6),
                        "prompt_tokens": c.prompt_tokens,
                        "completion_tokens": c.completion_tokens,
                        "total_tokens": c.total_tokens,
                        "usage_source": c.usage_source,
                        "retries": c.retries,
                        "rate_limit_errors": c.rate_limit_errors,
                        "success": c.success,
                        "error_type": c.error_type,
                    }
                    for c in self.groq_calls
                ],
            },
            "error_message": self.error_message,
        }

    def log_summary(self) -> None:
        summary = self.to_dict()
        # Omit per-call list in compact single-line log to keep logs clean
        compact = dict(summary)
        compact["groq"] = {k: v for k, v in summary["groq"].items() if k != "calls"}
        logger.info("[PERF] %s", json.dumps(compact, ensure_ascii=False))


_current_tracker: contextvars.ContextVar[Optional[PerformanceTracker]] = contextvars.ContextVar(
    "readinstead_perf_tracker", default=None
)


def start_tracker(pipeline: str, video_ref: str = "") -> PerformanceTracker:
    tracker = PerformanceTracker(pipeline=pipeline, video_ref=video_ref)
    _current_tracker.set(tracker)
    return tracker


def get_current_tracker() -> Optional[PerformanceTracker]:
    return _current_tracker.get()


def clear_tracker() -> None:
    _current_tracker.set(None)
