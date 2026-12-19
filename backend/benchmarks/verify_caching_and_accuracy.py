"""
ReadInstead Caching, User Isolation, Accuracy & Reliability Verification Suite
==============================================================================
Verifies:
- YouTube ID & SHA-256 cache key extraction
- Payload completeness validation
- Live multi-user Supabase cache hit & user isolation (when Supabase creds exist)
- Deterministic verification of identified bugs in DB isolation, Whisper fallback,
  RAG chunk timestamp calculation, and TokenManager chunk bounds.
"""

import asyncio
import inspect
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv

load_dotenv(BACKEND_DIR / ".env")

from main import is_incomplete_payload
from services.cache_service import SmartCacheService
from services.groq_service import GroqKeyPoolManager, RateLimitedGroqClient, TokenManager
from services.rag_service import QueryIntentRouter, RAGService, TemporalParser
from services.supabase_db import SupabaseDatabaseService, sanitize_uuid
from services.whisper_service import LocalWhisperService

RESULTS_DIR = Path(__file__).resolve().parent / "results"


async def verify_live_supabase_caching(db: SupabaseDatabaseService) -> Dict[str, Any]:
    """
    Tests cross-user video caching & user isolation against live Supabase
    using isolated benchmark records and cleans up afterwards.
    """
    bench_yt_id = f"bench_cache_{int(time.time())}"
    user_a = "11111111-1111-4111-8111-111111111111"
    user_b = "22222222-2222-4222-8222-222222222222"

    sample_transcript = "[00:00] Welcome to the cache benchmark video. [05:00] Core algorithm analysis. [10:00] Summary and conclusion."
    sample_llm = {
        "executive_summary": "Detailed executive summary covering algorithm analysis, complexity bounds, and conclusion for benchmark verification.",
        "tldr": "Benchmark test summary verifying database caching.",
        "detailed_notes": ["Point 1", "Point 2"],
        "key_takeaways": ["Takeaway 1", "Takeaway 2"],
        "important_concepts": [{"term": "Benchmark", "definition": "Controlled measurement."}],
        "chapter_timeline": [{"time": "00:00", "seconds": 0, "title": "Intro", "description": "Opening"}],
        "mcqs": [
            {
                "question_text": "What is covered at 05:00?",
                "question_type": "MCQs",
                "difficulty": "Easy",
                "options": ["A", "B", "C", "D"],
                "correct_answer": "A",
                "explanation": "Explained at 05:00",
                "start_seconds": 300,
                "end_seconds": 360,
                "timestamp": "05:00",
                "chunk_id": "chunk_0",
            },
            {
                "question_text": "What is covered at 10:00?",
                "question_type": "MCQs",
                "difficulty": "Easy",
                "options": ["A", "B", "C", "D"],
                "correct_answer": "B",
                "explanation": "Explained at 10:00",
                "start_seconds": 600,
                "end_seconds": 660,
                "timestamp": "10:00",
                "chunk_id": "chunk_1",
            },
        ],
        "flashcards": [
            {"front": "Term 1", "back": "Def 1", "start_seconds": 0, "end_seconds": 60, "timestamp": "00:00"},
            {"front": "Term 2", "back": "Def 2", "start_seconds": 300, "end_seconds": 360, "timestamp": "05:00"},
        ],
    }

    video_data = {
        "youtube_id": bench_yt_id,
        "title": "[BENCHMARK] Cache Isolation Check",
        "youtube_url": f"https://www.youtube.com/watch?v={bench_yt_id}",
        "duration": "12:00",
        "duration_seconds": 720,
        "channel": "Benchmark Channel",
        "thumbnail_url": "https://example.com/thumb.jpg",
        "processing_status": "completed",
        "pipeline_version": "v2_hierarchical",
    }

    saved = await db.save_complete_video_payload(video_data, sample_transcript, sample_llm, user_id=user_a)
    vid_id = saved.get("id")
    if not vid_id:
        return {"status": "failed", "reason": "Failed to insert benchmark video into Supabase"}

    try:
        t0 = time.perf_counter()
        existing = await db.get_video_by_youtube_id(bench_yt_id)
        payload = await db.fetch_complete_video_payload(existing["id"]) if existing else None
        cache_hit_s = time.perf_counter() - t0
        complete_ok = payload is not None and not is_incomplete_payload(payload)

        # Check user isolation via fetch_all_videos
        user_b_videos = await db.fetch_all_videos(user_id=user_b)
        leaked_to_user_b = any(v.get("id") == vid_id for v in user_b_videos)

        return {
            "status": "passed" if complete_ok else "failed",
            "cache_hit_response_time_s": round(cache_hit_s, 6),
            "cache_hit_payload_valid": complete_ok,
            "user_isolation_leaked_to_user_b": leaked_to_user_b,
        }
    finally:
        await db.delete_video(vid_id)


async def run_verifications() -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []

    # 1. YouTube ID extraction across URL variants
    url_cases = [
        ("https://www.youtube.com/watch?v=aircAruvnKk", "aircAruvnKk"),
        ("https://youtu.be/aircAruvnKk?t=42", "aircAruvnKk"),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/live/HtSuA80QTyo", "HtSuA80QTyo"),
        ("https://www.youtube.com/embed/UuIEbpQms8o", "UuIEbpQms8o"),
        ("aircAruvnKk", "aircAruvnKk"),
    ]
    url_ok = all(SmartCacheService.extract_youtube_id(u) == expected for u, expected in url_cases)
    checks.append({
        "name": "cache_youtube_id_extraction",
        "status": "passed" if url_ok else "failed",
        "cases_tested": len(url_cases),
    })

    # 2. SHA-256 file hash determinism
    h1 = SmartCacheService.compute_sha256_bytes(b"readinstead-benchmark-payload")
    h2 = SmartCacheService.compute_sha256_bytes(b"readinstead-benchmark-payload")
    h3 = SmartCacheService.compute_sha256_bytes(b"readinstead-benchmark-payload-2")
    checks.append({
        "name": "cache_sha256_determinism",
        "status": "passed" if (h1 == h2 and h1 != h3 and len(h1) == 64) else "failed",
    })

    # 3. Incomplete payload cache invalidation checks
    legacy_payload = {
        "video": {"id": "1", "title": "Valid Title", "pipeline_version": "v1_single"},
        "summary": {"executive_summary": "A" * 100, "tldr": "B" * 30},
        "questions": [{"q": 1}, {"q": 2}],
        "flashcards": [{"f": 1}, {"f": 2}],
    }
    valid_payload = {
        "video": {"id": "1", "title": "Valid Title", "pipeline_version": "v2_hierarchical"},
        "summary": {"executive_summary": "Real lecture summary covering neural networks.", "tldr": "Neural nets explained."},
        "questions": [{"q": 1}, {"q": 2}],
        "flashcards": [{"f": 1}, {"f": 2}],
    }
    incomp_ok = is_incomplete_payload(legacy_payload) is True and is_incomplete_payload(valid_payload) is False
    checks.append({
        "name": "cache_incomplete_payload_invalidation",
        "status": "passed" if incomp_ok else "failed",
    })

    # 4. Verify SupabaseDatabaseService defines _ensure_user_exists
    has_ensure_method = hasattr(SupabaseDatabaseService, "_ensure_user_exists")
    checks.append({
        "name": "verify_supabase_ensure_user_exists_implemented",
        "status": "passed" if has_ensure_method else "failed",
        "detail": "SupabaseDatabaseService._ensure_user_exists must be defined for save_chat_message.",
    })

    # 5. Verify fetch_all_videos enforces user_id scoping via history table
    fetch_all_src = inspect.getsource(SupabaseDatabaseService.fetch_all_videos)
    uses_user_id_in_query = "history" in fetch_all_src and "normalize_user_id" in fetch_all_src
    checks.append({
        "name": "verify_fetch_all_videos_user_isolation",
        "status": "passed" if uses_user_id_in_query else "failed",
        "detail": "SupabaseDatabaseService.fetch_all_videos must scope results strictly via history + user_id.",
    })

    # 6. Verify fetch_complete_video_payload scopes notes by user_id
    fetch_payload_src = inspect.getsource(SupabaseDatabaseService.fetch_complete_video_payload)
    notes_filtered_by_user = "notes" in fetch_payload_src and '.eq("user_id", clean_user_id)' in fetch_payload_src
    checks.append({
        "name": "verify_notes_user_isolation",
        "status": "passed" if notes_filtered_by_user else "failed",
        "detail": "fetch_complete_video_payload must filter notes by user_id.",
    })

    # 7. Verify RAGService.chunk_transcript never produces end_seconds < start_seconds
    skewed_transcript = (
        "[00:00] " + ("word " * 179) +
        " [09:00] " + ("word " * 179) +
        " [09:30] " + ("word " * 180)
    )
    skewed_chunks = RAGService.chunk_transcript(skewed_transcript, video_duration_seconds=600)
    inverted_ranges = [
        (c["sequence_number"], c["start_seconds"], c["end_seconds"])
        for c in skewed_chunks
        if c["end_seconds"] < c["start_seconds"]
    ]
    checks.append({
        "name": "verify_rag_chunk_non_inverted_time_ranges",
        "status": "passed" if not inverted_ranges else "failed",
        "inverted_chunks": inverted_ranges,
    })

    # 8. Verify TokenManager enforces HARD_MAX_CHUNK_INPUT_TOKENS on unpunctuated text
    plain_no_punct = " ".join(["tokenword"] * 6000)
    plain_chunks = TokenManager.create_token_aware_chunks(plain_no_punct, video_duration_seconds=3600)
    max_plain_tokens = max((c["token_count"] for c in plain_chunks), default=0)
    checks.append({
        "name": "verify_token_chunker_unpunctuated_text_bounded",
        "status": "passed" if max_plain_tokens <= TokenManager.HARD_MAX_CHUNK_INPUT_TOKENS else "failed",
        "chunk_count": len(plain_chunks),
        "max_chunk_tokens": max_plain_tokens,
        "hard_max_limit": TokenManager.HARD_MAX_CHUNK_INPUT_TOKENS,
    })

    # 9. Verify LocalWhisperService.transcribe_audio_file raises explicit error when faster-whisper missing
    ws = LocalWhisperService(model_size="base")
    whisper_explicit_error = False
    whisper_msg = ""
    if ws._get_model() is None:
        try:
            await ws.transcribe_audio_file("nonexistent_sample.mp4")
        except RuntimeError as rte:
            whisper_explicit_error = True
            whisper_msg = str(rte)
    checks.append({
        "name": "verify_whisper_missing_dependency_explicit_error",
        "status": "passed" if (ws._get_model() is not None or whisper_explicit_error) else "failed",
        "error_message": whisper_msg,
        "faster_whisper_installed": ws._get_model() is not None,
    })

    # 10. Verify YouTube Transcript API selects English for 3Blue1Brown (aircAruvnKk)
    ws_lang = LocalWhisperService(model_size="base")
    tr_3b1b = await ws_lang.fetch_youtube_transcript("aircAruvnKk")
    is_ascii_english = bool(tr_3b1b and sum(1 for ch in tr_3b1b if "a" <= ch.lower() <= "z") > len(tr_3b1b) * 0.4)
    checks.append({
        "name": "verify_youtube_transcript_english_selection",
        "status": "passed" if is_ascii_english else "failed",
        "source_used": ws_lang.last_transcript_metrics.get("source"),
        "sample_prefix": (tr_3b1b or "")[:120],
    })

    # 11. Live Supabase caching test (only if configured)
    has_supabase = bool(
        os.environ.get("SUPABASE_URL", "").strip()
        and (os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip() or os.environ.get("SUPABASE_ANON_KEY", "").strip())
    )
    if has_supabase:
        db = SupabaseDatabaseService()
        live_cache = await verify_live_supabase_caching(db)
        checks.append({"name": "live_supabase_cross_user_caching", **live_cache})
    else:
        checks.append({
            "name": "live_supabase_cross_user_caching",
            "status": "UNTESTED",
            "reason": "Missing SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY/SUPABASE_ANON_KEY in environment",
        })

    return {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "checks": checks,
    }


async def main():
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    report = await run_verifications()
    out_path = RESULTS_DIR / "verification_checks.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
    for c in report["checks"]:
        print(f"[{c['status']}] {c['name']}")
    print(f"\nSaved verification results -> {out_path}")


if __name__ == "__main__":
    asyncio.run(main())
