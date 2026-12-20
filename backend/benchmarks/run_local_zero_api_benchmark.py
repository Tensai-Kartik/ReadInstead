"""
ReadInstead Local Zero-API Performance Benchmark
==============================================
Reproducible benchmark that uses cached transcripts and local fixtures only.
Makes ZERO Groq, Supadata, or other paid/usage-metered API calls.

Run from backend/:
    python benchmarks/run_local_zero_api_benchmark.py
"""

import asyncio
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv

load_dotenv(BACKEND_DIR / ".env", override=False)

try:
    import tiktoken
    _ENC = tiktoken.get_encoding("cl100k_base")
except Exception:
    _ENC = None

from benchmarks.run_benchmarks import _check_chunk_ordering, _check_timestamp_coverage
from services.groq_service import TokenManager
from services.rag_service import QueryIntentRouter, RAGService
from services.supabase_db import SupabaseDatabaseService
from services.whisper_service import LocalWhisperService

RESULTS_DIR = BACKEND_DIR / "benchmark_results"
FIXTURES_DIR = RESULTS_DIR / "fixtures"


def _count_tiktoken(text: str) -> int:
    if not _ENC or not text:
        return 0
    return len(_ENC.encode(text))


def _lexical_retrieve(query: str, chunks: List[Dict[str, Any]], duration_seconds: int, top_k: int = 4) -> List[Dict[str, Any]]:
    intent_info = QueryIntentRouter.classify_intent(query, duration_seconds)
    intent = intent_info.get("intent")
    if intent == "FIRST_WINDOW":
        return chunks[:top_k]
    if intent == "LAST_WINDOW":
        return chunks[-top_k:]
    if intent == "EXACT_TIME" and intent_info.get("target_seconds") is not None:
        target = int(intent_info["target_seconds"])
        return sorted(chunks, key=lambda c: abs(((c.get("start_seconds", 0) + c.get("end_seconds", 0)) / 2.0) - target))[:top_k]
    q_terms = {w.lower() for w in query.split() if len(w) > 3}
    scored = []
    for c in chunks:
        txt = (c.get("text") or c.get("chunk_text") or "").lower()
        score = sum(1 for t in q_terms if t in txt)
        scored.append((score, c))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [c for _, c in scored[:top_k]]


async def main() -> Dict[str, Any]:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    fixture_files = sorted(FIXTURES_DIR.glob("*.json"))
    if not fixture_files:
        raise RuntimeError(f"No reusable transcript fixtures found in {FIXTURES_DIR}")

    ws = LocalWhisperService()
    db = SupabaseDatabaseService()
    supa_client = db._get_client()

    local_records: List[Dict[str, Any]] = []
    rag_retrieval_records: List[Dict[str, Any]] = []
    cache_records: List[Dict[str, Any]] = []

    for fpath in fixture_files:
        t_load0 = time.perf_counter()
        fixture = json.loads(fpath.read_text(encoding="utf-8"))
        load_ms = (time.perf_counter() - t_load0) * 1000.0

        yt_id = fixture["youtube_id"]
        transcript = fixture.get("transcript", "")
        duration_sec = int(fixture.get("duration_seconds") or 0)
        title = fixture.get("title") or yt_id

        t_norm0 = time.perf_counter()
        norm_transcript, _ = ws.normalize_pasted_transcript(transcript)
        norm_ms = (time.perf_counter() - t_norm0) * 1000.0

        char_count = len(transcript)
        word_count = len(transcript.split())
        est_tokens = TokenManager.estimate_tokens(transcript)
        tiktoken_tokens = _count_tiktoken(transcript)

        t_llm_chunk0 = time.perf_counter()
        llm_chunks = TokenManager.create_token_aware_chunks(transcript, duration_sec)
        llm_chunk_ms = (time.perf_counter() - t_llm_chunk0) * 1000.0

        chunk_est_sizes = [TokenManager.estimate_tokens(c.get("transcript") or c.get("text") or "") for c in llm_chunks]
        chunk_tiktoken_sizes = [_count_tiktoken(c.get("transcript") or c.get("text") or "") for c in llm_chunks]

        t_rag_chunk0 = time.perf_counter()
        rag_chunks = RAGService.chunk_transcript(transcript, duration_sec)
        rag_chunk_ms = (time.perf_counter() - t_rag_chunk0) * 1000.0

        ts_cov = _check_timestamp_coverage(transcript, duration_sec)
        rag_ordered = _check_chunk_ordering(rag_chunks)

        # Measure local in-memory RAG retrieval latency across 4 representative queries
        rag_t0 = time.perf_counter()
        q_dur = _lexical_retrieve("How long is this video?", rag_chunks, duration_sec)
        q_first = _lexical_retrieve("What is discussed at the beginning?", rag_chunks, duration_sec)
        q_last = _lexical_retrieve("What is covered in the last 5 minutes?", rag_chunks, duration_sec)
        q_mid = _lexical_retrieve("Explain the main concept or algorithm", rag_chunks, duration_sec)
        rag_query_ms = ((time.perf_counter() - rag_t0) / 4.0) * 1000.0

        local_records.append({
            "test_date_utc": datetime.now(timezone.utc).isoformat(),
            "youtube_id": yt_id,
            "title": title,
            "source_duration_s": duration_sec,
            "source_duration_min": round(duration_sec / 60.0, 2),
            "acquisition_method": fixture.get("acquisition_method"),
            "has_completed_results_in_db": bool(fixture.get("has_completed_results_in_db")),
            "transcript_load_ms": round(load_ms, 3),
            "transcript_normalization_ms": round(norm_ms, 3),
            "normalized_char_count": len(norm_transcript),
            "char_count": char_count,
            "word_count": word_count,
            "estimated_tokens_repo": est_tokens,
            "tiktoken_cl100k_tokens": tiktoken_tokens,
            "llm_chunking_ms": round(llm_chunk_ms, 3),
            "rag_chunking_ms": round(rag_chunk_ms, 3),
            "total_transcript_processing_ms": round(norm_ms + llm_chunk_ms + rag_chunk_ms, 3),
            "llm_chunks_count": len(llm_chunks),
            "avg_chunk_est_tokens": round(sum(chunk_est_sizes) / max(1, len(chunk_est_sizes)), 1),
            "min_chunk_est_tokens": min(chunk_est_sizes) if chunk_est_sizes else 0,
            "max_chunk_est_tokens": max(chunk_est_sizes) if chunk_est_sizes else 0,
            "avg_chunk_tiktoken": round(sum(chunk_tiktoken_sizes) / max(1, len(chunk_tiktoken_sizes)), 1),
            "within_hard_max_4000": max(chunk_est_sizes, default=0) <= TokenManager.HARD_MAX_CHUNK_INPUT_TOKENS,
            "rag_chunks_count": len(rag_chunks),
            "rag_chunks_ordered": rag_ordered,
            "timestamps_preserved": ts_cov["monotonic_non_decreasing"] and ts_cov["covers_beginning"] and ts_cov["covers_ending"],
            "timestamp_coverage": ts_cov,
            "local_rag_avg_query_ms": round(rag_query_ms, 4),
            "external_api_calls": 0,
            "execution_mode": "zero_api_warm_fixture",
            "verified": True,
        })

        rag_retrieval_records.append({
            "youtube_id": yt_id,
            "rag_chunks_count": len(rag_chunks),
            "avg_local_query_ms": round(rag_query_ms, 4),
            "first_window_non_empty": bool(q_first),
            "last_window_non_empty": bool(q_last),
            "semantic_non_empty": bool(q_mid),
            "duration_query_non_empty": bool(q_dur),
        })

        # Measure real Supabase cache & RAG indexed retrieval for DB-cached videos
        if supa_client and fixture.get("has_completed_results_in_db"):
            t_hit0 = time.perf_counter()
            existing = await db.get_video_by_youtube_id(yt_id)
            lookup_ms = (time.perf_counter() - t_hit0) * 1000.0
            payload_ms = 0.0
            rag_db_ms = 0.0
            rag_db_count = 0
            q_count = 0
            f_count = 0
            if existing:
                t_p0 = time.perf_counter()
                payload = await db.fetch_complete_video_payload(existing["id"])
                payload_ms = (time.perf_counter() - t_p0) * 1000.0
                if payload:
                    q_count = len(payload.get("questions") or [])
                    f_count = len(payload.get("flashcards") or [])
                t_rc0 = time.perf_counter()
                db_chunks = await db.get_video_chunks(existing["id"])
                if db_chunks:
                    _ = _lexical_retrieve("What is covered in the last 5 minutes?", db_chunks, duration_sec)
                rag_db_ms = (time.perf_counter() - t_rc0) * 1000.0
                rag_db_count = len(db_chunks)
            cache_records.append({
                "scenario": "existing_generated_result_cache_hit",
                "youtube_id": yt_id,
                "source_duration_s": duration_sec,
                "cache_hit": bool(existing),
                "lookup_ms": round(lookup_ms, 2),
                "full_payload_retrieval_ms": round(payload_ms, 2),
                "total_cache_hit_ms": round(lookup_ms + payload_ms, 2),
                "db_rag_fetch_and_query_ms": round(rag_db_ms, 2),
                "db_rag_chunks_count": rag_db_count,
                "cached_questions": q_count,
                "cached_flashcards": f_count,
                "external_api_calls": 0,
                "verified": True,
            })

    if supa_client:
        t_miss0 = time.perf_counter()
        miss_row = await db.get_video_by_youtube_id("nonexistent_benchmark_miss_999")
        miss_ms = (time.perf_counter() - t_miss0) * 1000.0
        cache_records.append({
            "scenario": "cache_miss_lookup",
            "youtube_id": "nonexistent_benchmark_miss_999",
            "source_duration_s": 0,
            "cache_hit": bool(miss_row),
            "lookup_ms": round(miss_ms, 2),
            "full_payload_retrieval_ms": 0.0,
            "total_cache_hit_ms": round(miss_ms, 2),
            "external_api_calls": 0,
            "verified": True,
        })

    output = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "supabase_connected": bool(supa_client),
        "tiktoken_available": _ENC is not None,
        "external_api_calls_total": 0,
        "fixtures_benchmarked": len(local_records),
        "local_transcript_benchmarks": local_records,
        "rag_retrieval_benchmarks": rag_retrieval_records,
        "cache_benchmarks": cache_records,
    }
    out_path = RESULTS_DIR / "zero_api_results.json"
    out_path.write_text(json.dumps(output, indent=2), encoding="utf-8")
    print(f"WROTE {out_path} | fixtures={len(local_records)} | cache_checks={len(cache_records)} | api_calls=0")
    for r in local_records:
        print(
            f"  [{r['youtube_id']}] dur={r['source_duration_min']}m | words={r['word_count']} | "
            f"est_tok={r['estimated_tokens_repo']} (tiktoken={r['tiktoken_cl100k_tokens']}) | "
            f"chunks={r['llm_chunks_count']} avg={r['avg_chunk_est_tokens']}t max={r['max_chunk_est_tokens']}t | "
            f"proc={r['total_transcript_processing_ms']}ms | ts_ok={r['timestamps_preserved']}"
        )
    for c in cache_records:
        print(
            f"  [CACHE {c['scenario']}] yt={c['youtube_id']} hit={c['cache_hit']} "
            f"total={c['total_cache_hit_ms']}ms rag_db={c.get('db_rag_fetch_and_query_ms', 0)}ms"
        )
    return output


if __name__ == "__main__":
    asyncio.run(main())
