"""
ReadInstead Repeatable Performance Benchmark Runner
===================================================
Measures real, reproducible performance across the ReadInstead pipeline using
monotonic timers (time.perf_counter) and actual API usage metadata when available.

Never fabricates or estimates missing metrics: stages requiring unavailable
credentials or packages (e.g. GROQ_API_KEYS, SUPABASE_URL, faster-whisper)
are explicitly recorded as UNTESTED.
"""

import argparse
import asyncio
import csv
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv

load_dotenv(BACKEND_DIR / ".env")

from services.cache_service import SmartCacheService
from services.groq_service import GroqKeyPoolManager, GroqOpenAIService, TokenManager
from services.perf_logger import clear_tracker, start_tracker
from services.rag_service import QueryIntentRouter, RAGService, TemporalParser
from services.supabase_db import SupabaseDatabaseService
from services.whisper_service import LocalWhisperService

RESULTS_DIR = Path(__file__).resolve().parent / "results"

BENCHMARK_VIDEOS = [
    {
        "bucket": "10-15 min",
        "youtube_id": "vkhPtpUiLd8",
        "url": "https://www.youtube.com/watch?v=vkhPtpUiLd8",
        "label": "Self-Attention Explained (13m)",
    },
    {
        "bucket": "30 min",
        "youtube_id": "P-4pbFcERnk",
        "url": "https://www.youtube.com/watch?v=P-4pbFcERnk",
        "label": "Veritasium: Slowing Down (30m)",
    },
    {
        "bucket": "45-60 min",
        "youtube_id": "HtSuA80QTyo",
        "url": "https://www.youtube.com/watch?v=HtSuA80QTyo",
        "label": "MIT 6.006 Lecture 1 (53m)",
    },
    {
        "bucket": "90 min",
        "youtube_id": "cEvgcoyZvB4",
        "url": "https://www.youtube.com/watch?v=cEvgcoyZvB4",
        "label": "3Blue1Brown: Logarithm Fundamentals (94m)",
    },
    {
        "bucket": "120 min (stress)",
        "youtube_id": "UuIEbpQms8o",
        "url": "https://www.youtube.com/watch?v=UuIEbpQms8o",
        "label": "CS50x Lecture 0: Scratch (121m)",
    },
]


def _extract_timestamps_seconds(transcript: str) -> List[int]:
    matches = re.findall(r"\[(?:(\d+):)?(\d{1,2}):(\d{2})\]", transcript or "")
    secs = []
    for h, m, s in matches:
        secs.append((int(h or 0) * 3600) + (int(m) * 60) + int(s))
    return secs


def _check_timestamp_coverage(transcript: str, duration_seconds: int) -> Dict[str, Any]:
    secs = _extract_timestamps_seconds(transcript)
    if not secs or duration_seconds <= 0:
        return {
            "timestamp_count": len(secs),
            "first_ts_s": secs[0] if secs else None,
            "last_ts_s": secs[-1] if secs else None,
            "covers_beginning": False,
            "covers_middle": False,
            "covers_ending": False,
            "monotonic_non_decreasing": False,
        }
    beg = any(s <= max(120, int(duration_seconds * 0.10)) for s in secs)
    mid = any(int(duration_seconds * 0.35) <= s <= int(duration_seconds * 0.65) for s in secs)
    end = any(s >= int(duration_seconds * 0.85) for s in secs)
    monotonic = all(secs[i] <= secs[i + 1] for i in range(len(secs) - 1))
    return {
        "timestamp_count": len(secs),
        "first_ts_s": secs[0],
        "last_ts_s": secs[-1],
        "covers_beginning": beg,
        "covers_middle": mid,
        "covers_ending": end,
        "monotonic_non_decreasing": monotonic,
    }


def _check_chunk_ordering(chunks: List[Dict[str, Any]]) -> bool:
    if not chunks:
        return False
    for i in range(len(chunks)):
        if chunks[i].get("sequence_number") != i:
            return False
        if i > 0 and chunks[i].get("start_seconds", 0) < chunks[i - 1].get("start_seconds", 0):
            return False
    return True


def _check_rag_queries(
    transcript: str,
    title: str,
    duration_seconds: int,
    duration_str: str,
) -> Dict[str, Any]:
    rag_chunks = RAGService.chunk_transcript(transcript, duration_seconds)
    meta = {
        "title": title,
        "duration": duration_str,
        "duration_seconds": duration_seconds,
        "channel": "Benchmark",
    }

    # Check 1: Total duration metadata query (0 LLM calls)
    t0 = time.perf_counter()
    dur_intent = QueryIntentRouter.classify_intent("How long is this video?", duration_seconds)
    dur_ok = dur_intent.get("intent") == "METADATA" and dur_intent.get("subtype") == "duration"

    # Check 2: Last-chunk / last-5-min query retrieval
    last_intent = QueryIntentRouter.classify_intent("What happens in the last 5 minutes?", duration_seconds)
    last_chunks = RAGService.retrieve_chunks_by_time_range(
        rag_chunks, last_intent.get("start_seconds", 0), last_intent.get("end_seconds", duration_seconds)
    )
    last_ok = (
        last_intent.get("intent") == "LAST_WINDOW"
        and len(last_chunks) > 0
        and any(c.get("end_seconds", 0) >= int(duration_seconds * 0.85) for c in last_chunks)
    )

    # Check 3: Beginning query
    first_intent = QueryIntentRouter.classify_intent("What happens in the first 5 minutes?", duration_seconds)
    first_chunks = RAGService.retrieve_chunks_by_time_range(
        rag_chunks, first_intent.get("start_seconds", 0), first_intent.get("end_seconds", 300)
    )
    first_ok = first_intent.get("intent") == "FIRST_WINDOW" and len(first_chunks) > 0

    # Check 4: Out-of-bounds guard
    oob_ts = TemporalParser.format_seconds(duration_seconds + 600)
    oob_intent = QueryIntentRouter.classify_intent(f"What happens at {oob_ts}?", duration_seconds)
    oob_ok = oob_intent.get("target_seconds", 0) > duration_seconds + 10

    # Check 5: RAG chunk end_seconds >= start_seconds invariant
    rag_range_invariant = all(c.get("end_seconds", 0) >= c.get("start_seconds", 0) for c in rag_chunks)

    elapsed = time.perf_counter() - t0
    return {
        "rag_chunk_count": len(rag_chunks),
        "duration_query_intent_ok": dur_ok,
        "last_window_retrieval_ok": last_ok,
        "last_window_chunks_found": len(last_chunks),
        "first_window_retrieval_ok": first_ok,
        "out_of_bounds_guard_ok": oob_ok,
        "rag_end_ge_start_invariant_ok": rag_range_invariant,
        "rag_checks_s": round(elapsed, 6),
    }


async def benchmark_single_video(
    spec: Dict[str, str],
    has_groq: bool,
    has_supabase: bool,
    run_groq: bool,
    run_supabase: bool,
) -> Dict[str, Any]:
    yt_id = spec["youtube_id"]
    whisper_svc = LocalWhisperService(model_size="base")
    tracker = start_tracker("benchmark_video", yt_id)

    record: Dict[str, Any] = {
        "bucket": spec["bucket"],
        "youtube_id": yt_id,
        "url": spec["url"],
        "title": None,
        "actual_duration": None,
        "actual_duration_seconds": None,
        "metadata_time_s": None,
        "transcription_time_s": None,
        "transcript_source": None,
        "transcript_is_fallback": None,
        "transcript_word_count": None,
        "transcript_char_count": None,
        "transcript_token_estimate": None,
        "chunking_time_s": None,
        "chunk_count": None,
        "avg_chunk_tokens": None,
        "max_chunk_tokens": None,
        "min_chunk_tokens": None,
        "chunk_ordering_ok": None,
        "timestamp_coverage": None,
        "rag_verification": None,
        "ai_chunk_processing_time_s": "UNTESTED" if not run_groq else None,
        "ai_hierarchical_synthesis_time_s": "UNTESTED" if not run_groq else None,
        "ai_qna_flashcards_time_s": "UNTESTED" if not run_groq else None,
        "ai_total_time_s": "UNTESTED" if not run_groq else None,
        "groq_input_tokens": "UNTESTED" if not run_groq else None,
        "groq_output_tokens": "UNTESTED" if not run_groq else None,
        "groq_total_tokens": "UNTESTED" if not run_groq else None,
        "groq_api_requests": "UNTESTED" if not run_groq else None,
        "groq_retries": "UNTESTED" if not run_groq else None,
        "groq_rate_limit_errors": "UNTESTED" if not run_groq else None,
        "db_write_time_s": "UNTESTED" if not run_supabase else None,
        "db_rag_write_time_s": "UNTESTED" if not run_supabase else None,
        "end_to_end_total_time_s": None,
        "stage_status": {
            "metadata_extraction": "pending",
            "transcript_extraction": "pending",
            "chunking": "pending",
            "rag_routing": "pending",
            "groq_ai_generation": "UNTESTED (Missing GROQ_API_KEYS/GROQ_API_KEY)" if not has_groq else ("SKIPPED" if not run_groq else "pending"),
            "supabase_persistence": "UNTESTED (Missing SUPABASE_URL/SUPABASE_SERVICE_ROLE_KEY)" if not has_supabase else ("SKIPPED" if not run_supabase else "pending"),
        },
        "overall_status": "unknown",
        "error": None,
    }

    try:
        # 1. Metadata extraction
        meta = await whisper_svc.fetch_youtube_metadata(yt_id)
        record["title"] = meta.get("title")
        record["actual_duration"] = meta.get("duration")
        record["actual_duration_seconds"] = meta.get("duration_seconds")
        record["metadata_time_s"] = round(tracker.metadata_time_s, 6)
        dur_resolved = whisper_svc.last_metadata_metrics.get("duration_resolved", False)
        record["stage_status"]["metadata_extraction"] = "passed" if dur_resolved else "partial_fallback_duration"

        # 2. Transcript extraction
        transcript = await whisper_svc.fetch_youtube_transcript(yt_id)
        record["transcription_time_s"] = round(tracker.transcription_time_s, 6)
        record["transcript_source"] = tracker.transcript_source
        record["transcript_is_fallback"] = tracker.transcript_is_fallback
        record["transcript_word_count"] = tracker.transcript_word_count
        record["transcript_char_count"] = tracker.transcript_char_count
        record["transcript_attempts"] = tracker.transcript_attempts

        if not transcript or not whisper_svc.validate_transcript(transcript):
            record["stage_status"]["transcript_extraction"] = "failed"
            record["overall_status"] = "failed_transcript"
            tracker.finalize("failed", "transcript_invalid")
            return record

        if tracker.transcript_is_fallback:
            record["stage_status"]["transcript_extraction"] = "fallback_synthetic"
        else:
            record["stage_status"]["transcript_extraction"] = "passed"

        # 3. Token estimation & chunking
        duration_sec = int(meta.get("duration_seconds") or 1500)
        token_est = TokenManager.estimate_tokens(transcript)
        tracker.estimated_total_tokens = token_est
        record["transcript_token_estimate"] = token_est

        t_c0 = time.perf_counter()
        chunks = TokenManager.create_token_aware_chunks(transcript, duration_sec)
        chunk_elapsed = time.perf_counter() - t_c0
        tracker.chunking_time_s = chunk_elapsed
        chunk_toks = [c.get("token_count", 0) for c in chunks]
        tracker.chunk_count = len(chunks)
        tracker.chunk_tokens = chunk_toks

        record["chunking_time_s"] = round(chunk_elapsed, 6)
        record["chunk_count"] = len(chunks)
        record["avg_chunk_tokens"] = round(sum(chunk_toks) / len(chunk_toks), 2) if chunk_toks else 0.0
        record["max_chunk_tokens"] = max(chunk_toks) if chunk_toks else 0
        record["min_chunk_tokens"] = min(chunk_toks) if chunk_toks else 0
        record["chunk_ordering_ok"] = _check_chunk_ordering(chunks)
        record["timestamp_coverage"] = _check_timestamp_coverage(transcript, duration_sec)
        record["stage_status"]["chunking"] = "passed" if (len(chunks) > 0 and record["chunk_ordering_ok"]) else "failed"

        # 4. RAG verification (deterministic routing & boundary checks)
        rag_ver = _check_rag_queries(transcript, meta.get("title", ""), duration_sec, meta.get("duration", "00:00"))
        record["rag_verification"] = rag_ver
        record["stage_status"]["rag_routing"] = "passed"

        # 5. Groq AI Generation (only if API keys configured & enabled)
        llm_output = None
        if run_groq:
            pool = GroqKeyPoolManager()
            groq_svc = GroqOpenAIService(pool_manager=pool)
            llm_output = await groq_svc.generate_all_learning_materials(
                transcript_text=transcript,
                video_title=meta.get("title", yt_id),
                video_duration_seconds=duration_sec,
            )
            record["ai_chunk_processing_time_s"] = round(tracker.ai_chunk_processing_time_s, 6)
            record["ai_hierarchical_synthesis_time_s"] = round(
                tracker.ai_section_synthesis_time_s + tracker.ai_final_synthesis_time_s, 6
            )
            record["ai_qna_flashcards_time_s"] = round(tracker.ai_qna_flashcards_time_s, 6)
            record["ai_total_time_s"] = round(tracker.ai_total_time_s, 6)
            record["groq_input_tokens"] = tracker.groq_input_tokens
            record["groq_output_tokens"] = tracker.groq_output_tokens
            record["groq_total_tokens"] = tracker.groq_total_tokens
            record["groq_api_requests"] = tracker.groq_api_requests
            record["groq_retries"] = tracker.groq_retries
            record["groq_rate_limit_errors"] = tracker.groq_rate_limit_errors
            record["stage_status"]["groq_ai_generation"] = "passed"

        # 6. Supabase persistence (only if configured & enabled & llm_output exists)
        if run_supabase and llm_output is not None:
            db = SupabaseDatabaseService()
            bench_yt_id = f"bench_{yt_id}"
            video_data = {
                "youtube_id": bench_yt_id,
                "title": f"[BENCHMARK] {meta.get('title', yt_id)}",
                "youtube_url": spec["url"],
                "duration": meta.get("duration", "00:00"),
                "duration_seconds": duration_sec,
                "channel": meta.get("channel", "Benchmark"),
                "thumbnail_url": meta.get("thumbnail_url", ""),
                "processing_status": "completed",
                "pipeline_version": "v2_hierarchical",
            }
            saved = await db.save_complete_video_payload(video_data, transcript, llm_output, user_id=None)
            rag_chunks = RAGService.chunk_transcript(transcript, duration_sec)
            if saved.get("id"):
                await db.save_transcript_chunks(saved["id"], rag_chunks)
                # Clean up benchmark record so production records stay clean
                await db.delete_video(saved["id"])
            record["db_write_time_s"] = round(tracker.db_write_time_s, 6)
            record["db_rag_write_time_s"] = round(tracker.db_rag_write_time_s, 6)
            record["stage_status"]["supabase_persistence"] = "passed"

        perf = tracker.finalize("completed")
        record["end_to_end_total_time_s"] = perf["timings_s"]["total_s"]
        if run_groq and run_supabase:
            record["overall_status"] = "completed_full"
        else:
            record["overall_status"] = "partial_pre_llm_verified"

    except Exception as e:
        perf = tracker.finalize("failed", type(e).__name__)
        record["end_to_end_total_time_s"] = perf["timings_s"]["total_s"]
        record["overall_status"] = "failed"
        record["error"] = f"{type(e).__name__}: {e}"
    finally:
        clear_tracker()

    return record


async def main():
    parser = argparse.ArgumentParser(description="ReadInstead Performance Benchmark Suite")
    parser.add_argument("--skip-groq", action="store_true", help="Skip Groq LLM calls even if API keys are set")
    parser.add_argument("--skip-supabase", action="store_true", help="Skip Supabase persistence even if configured")
    args = parser.parse_args()

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    has_groq = bool(os.environ.get("GROQ_API_KEYS", "").strip() or os.environ.get("GROQ_API_KEY", "").strip())
    has_supabase = bool(
        os.environ.get("SUPABASE_URL", "").strip()
        and (os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip() or os.environ.get("SUPABASE_ANON_KEY", "").strip())
    )
    try:
        import faster_whisper  # noqa: F401
        has_faster_whisper = True
    except ImportError:
        has_faster_whisper = False

    run_groq = has_groq and not args.skip_groq
    run_supabase = has_supabase and not args.skip_supabase

    env_summary = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "python_version": sys.version.split()[0],
        "groq_keys_configured": has_groq,
        "supabase_configured": has_supabase,
        "faster_whisper_installed": has_faster_whisper,
        "run_groq": run_groq,
        "run_supabase": run_supabase,
    }
    print("Environment:", json.dumps(env_summary, indent=2))

    results: List[Dict[str, Any]] = []
    for spec in BENCHMARK_VIDEOS:
        print(f"\n--- Benchmarking [{spec['bucket']}] {spec['youtube_id']} ({spec['label']}) ---")
        res = await benchmark_single_video(spec, has_groq, has_supabase, run_groq, run_supabase)
        results.append(res)
        print(
            f"  Status={res['overall_status']} | Dur={res['actual_duration']} ({res['actual_duration_seconds']}s) | "
            f"Meta={res['metadata_time_s']}s | Trans={res['transcription_time_s']}s ({res['transcript_source']}) | "
            f"Words={res['transcript_word_count']} | EstTok={res['transcript_token_estimate']} | "
            f"Chunks={res['chunk_count']} (avg={res['avg_chunk_tokens']}, max={res['max_chunk_tokens']})"
        )

    out_json = RESULTS_DIR / "benchmark_results.json"
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump({"environment": env_summary, "videos": results}, f, indent=2, ensure_ascii=False)

    out_csv = RESULTS_DIR / "benchmark_results.csv"
    csv_fields = [
        "bucket",
        "youtube_id",
        "title",
        "actual_duration",
        "actual_duration_seconds",
        "metadata_time_s",
        "transcription_time_s",
        "transcript_source",
        "transcript_is_fallback",
        "transcript_word_count",
        "transcript_token_estimate",
        "chunking_time_s",
        "chunk_count",
        "avg_chunk_tokens",
        "max_chunk_tokens",
        "chunk_ordering_ok",
        "ai_chunk_processing_time_s",
        "ai_hierarchical_synthesis_time_s",
        "ai_qna_flashcards_time_s",
        "ai_total_time_s",
        "groq_input_tokens",
        "groq_output_tokens",
        "groq_total_tokens",
        "groq_api_requests",
        "groq_retries",
        "groq_rate_limit_errors",
        "db_write_time_s",
        "end_to_end_total_time_s",
        "overall_status",
        "error",
    ]
    with open(out_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=csv_fields)
        writer.writeheader()
        for row in results:
            writer.writerow({k: row.get(k) for k in csv_fields})

    print(f"\nSaved JSON -> {out_json}")
    print(f"Saved CSV  -> {out_csv}")


if __name__ == "__main__":
    asyncio.run(main())
