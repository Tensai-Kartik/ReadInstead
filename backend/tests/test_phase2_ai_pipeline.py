"""
Phase 2 Regression & Verification Suite: AI Pipeline Reliability and Performance
=============================================================================
All LLM and DB persistence tests here use deterministic mocked Groq API clients
and an in-memory Supabase table emulator so behavior is verified without live
credentials or billing. Clearly distinct from live Groq/Supabase tests.
"""

import asyncio
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

import main as app_main
from services.cache_service import SmartCacheService
from services.groq_service import (
    GroqKeyPoolManager,
    GroqOpenAIService,
    RateLimitedGroqClient,
    TokenManager,
)
from services.perf_logger import clear_tracker, start_tracker
from services.supabase_db import SupabaseDatabaseService


# ---------------------------------------------------------------------------
# In-memory Supabase emulator (with update + upsert + delete support)
# ---------------------------------------------------------------------------
class _Resp:
    def __init__(self, data):
        self.data = data


class _FakeQuery:
    def __init__(self, store: dict, table: str):
        self.store = store
        self.table = table
        self._op = "select"
        self._filters = []
        self._limit = None
        self._order = None
        self._payload = None
        self._on_conflict = None

    def select(self, *_args):
        self._op = "select"
        return self

    def insert(self, payload):
        self._op = "insert"
        self._payload = payload
        return self

    def update(self, payload):
        self._op = "update"
        self._payload = payload
        return self

    def upsert(self, payload, on_conflict=None):
        self._op = "upsert"
        self._payload = payload
        self._on_conflict = on_conflict
        return self

    def delete(self):
        self._op = "delete"
        return self

    def eq(self, col, val):
        self._filters.append(("eq", col, val))
        return self

    def in_(self, col, vals):
        self._filters.append(("in", col, list(vals or [])))
        return self

    def order(self, col, desc=False):
        self._order = (col, desc)
        return self

    def limit(self, n):
        self._limit = n
        return self

    def _matches(self, row):
        for op, k, v in self._filters:
            if op == "eq" and row.get(k) != v:
                return False
            if op == "in" and row.get(k) not in v:
                return False
        return True

    def execute(self):
        rows = self.store.setdefault(self.table, [])
        if self._op == "select":
            matched = [dict(r) for r in rows if self._matches(r)]
            if self._order:
                col, desc = self._order
                matched.sort(
                    key=lambda r: r.get(col, 0) if isinstance(r.get(col), (int, float)) else str(r.get(col, "")),
                    reverse=desc,
                )
            if self._limit is not None:
                matched = matched[: self._limit]
            return _Resp(matched)

        if self._op == "insert":
            items = self._payload if isinstance(self._payload, list) else [self._payload]
            inserted = []
            for item in items:
                rec = dict(item)
                rec.setdefault("id", str(uuid.uuid4()))
                rec.setdefault("created_at", "2026-12-18T00:00:00Z")
                if self.table == "history":
                    rec.setdefault("last_opened_at", "2026-12-18T00:00:00Z")
                rows.append(rec)
                inserted.append(dict(rec))
            return _Resp(inserted)

        if self._op == "update":
            updated = []
            for r in rows:
                if self._matches(r):
                    r.update(self._payload)
                    updated.append(dict(r))
            return _Resp(updated)

        if self._op == "upsert":
            items = self._payload if isinstance(self._payload, list) else [self._payload]
            conflict_cols = [c.strip() for c in (self._on_conflict or "").split(",") if c.strip()]
            out = []
            for item in items:
                rec = dict(item)
                existing = None
                if conflict_cols:
                    for r in rows:
                        if all(r.get(c) == rec.get(c) for c in conflict_cols):
                            existing = r
                            break
                if existing is not None:
                    existing.update(rec)
                    out.append(dict(existing))
                else:
                    rec.setdefault("id", str(uuid.uuid4()))
                    rec.setdefault("created_at", "2026-12-18T00:00:00Z")
                    if self.table == "history":
                        rec.setdefault("last_opened_at", "2026-12-18T00:00:00Z")
                    rows.append(rec)
                    out.append(dict(rec))
            return _Resp(out)

        if self._op == "delete":
            kept = [r for r in rows if not self._matches(r)]
            deleted = [dict(r) for r in rows if self._matches(r)]
            self.store[self.table] = kept
            return _Resp(deleted)

        return _Resp([])


class _FakeSupabaseClient:
    def __init__(self):
        self.store = {}
        self.auth = SimpleNamespace(
            admin=SimpleNamespace(get_user_by_id=lambda uid: SimpleNamespace(user=SimpleNamespace(id=uid))),
        )

    def table(self, name: str):
        return _FakeQuery(self.store, name)


# ---------------------------------------------------------------------------
# Deterministic Mock Groq API Client Factory
# ---------------------------------------------------------------------------
def _make_mock_groq_factory(call_log: list, fail_chunk_idx_once: int = None, delay_s: float = 0.0):
    failed_once = {"done": False}
    created_keys = []

    def _factory(api_key: str):
        created_keys.append(api_key)

        async def _create(**kwargs):
            if delay_s > 0:
                await asyncio.sleep(delay_s)
            model = kwargs.get("model")
            messages = kwargs.get("messages", [])
            user_prompt = messages[-1]["content"] if messages else ""
            prompt_est = TokenManager.estimate_tokens(user_prompt)
            call_log.append({
                "api_key": api_key,
                "model": model,
                "prompt_est_tokens": prompt_est,
                "prompt_preview": user_prompt[:140],
            })

            if "SECTION TRANSCRIPT" in user_prompt:
                # Extract section number
                if fail_chunk_idx_once is not None and not failed_once["done"] and f"Section #{fail_chunk_idx_once + 1}" in user_prompt:
                    failed_once["done"] = True
                    raise RuntimeError("Simulated transient chunk failure")
                payload = {
                    "chunk_summary": f"Grounded summary of section extracted from transcript ({len(user_prompt)} chars).",
                    "key_points": ["Point A from transcript", "Point B from transcript", "Point C from transcript"],
                    "important_concepts": [{"term": "Vector Clock", "definition": "Logical time ordering across nodes."}],
                    "examples": ["DynamoDB ring example"],
                    "timestamp_range": "00:00 - 05:00",
                    "start_seconds": 0,
                    "end_seconds": 300,
                }
            elif "consolidating Section #" in user_prompt:
                payload = {
                    "section_summary": "Consolidated section narrative preserving technical topics and timestamps.",
                    "section_key_points": ["Section point 1", "Section point 2", "Section point 3"],
                    "section_concepts": [{"term": "Quorum", "definition": "N/2 + 1 majority consensus."}],
                }
            elif "definitive study summary" in user_prompt:
                payload = {
                    "executive_summary": "Comprehensive technical synthesis covering all video segments from opening principles to final architectural trade-offs and distributed consensus.",
                    "tldr": "Complete overview of distributed systems consensus, storage engines, and fault tolerance.",
                    "detailed_notes": ["Note 1", "Note 2", "Note 3", "Note 4", "Note 5", "Note 6"],
                    "key_takeaways": ["Takeaway 1", "Takeaway 2", "Takeaway 3", "Takeaway 4"],
                    "important_concepts": [{"term": "LSM Tree", "definition": "Write-optimized storage structure."}],
                    "chapter_timeline": [
                        {"time": "00:00", "seconds": 0, "title": "Opening", "description": "Introduction"},
                        {"time": "30:00", "seconds": 1800, "title": "Middle", "description": "Core mechanisms"},
                        {"time": "55:00", "seconds": 3300, "title": "Conclusion", "description": "Wrap-up"},
                    ],
                }
            else:
                payload = {
                    "mcqs": [
                        {
                            "question_text": "What guarantees quorum intersection?",
                            "question_type": "MCQs",
                            "difficulty": "Medium",
                            "options": ["N/2 + 1", "N/4", "1", "N"],
                            "correct_answer": "N/2 + 1",
                            "explanation": "Majority overlap guarantees intersecting quorums.",
                            "start_seconds": 60,
                            "end_seconds": 180,
                            "timestamp": "01:00",
                            "chunk_id": "chunk_0",
                        },
                        {
                            "question_text": "Which structure converts random writes to sequential writes?",
                            "question_type": "MCQs",
                            "difficulty": "Easy",
                            "options": ["LSM Tree", "B-Tree", "Heap", "Stack"],
                            "correct_answer": "LSM Tree",
                            "explanation": "LSM trees buffer writes in MemTables.",
                            "start_seconds": 600,
                            "end_seconds": 900,
                            "timestamp": "10:00",
                            "chunk_id": "chunk_1",
                        },
                    ],
                    "short_answer_questions": [
                        {
                            "question_text": "What is a MemTable?",
                            "question_type": "Short Answer",
                            "difficulty": "Easy",
                            "correct_answer": "In-memory write buffer.",
                            "explanation": "Flushed to SSTables sequentially.",
                            "start_seconds": 300,
                            "end_seconds": 400,
                            "timestamp": "05:00",
                            "chunk_id": "chunk_0",
                        }
                    ],
                    "long_answer_questions": [],
                    "fill_in_the_blanks": [],
                    "true_false_questions": [],
                    "flashcards": [
                        {"front": "What is Raft?", "back": "Leader-based consensus algorithm.", "start_seconds": 120, "end_seconds": 240, "timestamp": "02:00", "chunk_id": "chunk_0"},
                        {"front": "What is MVCC?", "back": "Multi-Version Concurrency Control.", "start_seconds": 900, "end_seconds": 1000, "timestamp": "15:00", "chunk_id": "chunk_2"},
                    ],
                }

            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))],
                usage=SimpleNamespace(prompt_tokens=prompt_est, completion_tokens=220, total_tokens=prompt_est + 220),
            )

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))

    return _factory, created_keys


def _build_transcript(num_segments: int, words_per_seg: int, step_sec: int = 30) -> str:
    blocks = []
    for i in range(num_segments):
        ts = TokenManager.format_seconds(i * step_sec)
        body = f"Segment {i} discusses distributed consensus Raft quorum LSM trees MVCC hashing. " * max(1, words_per_seg // 11)
        blocks.append(f"[{ts}] {body.strip()}")
    return " ".join(blocks)


# ---------------------------------------------------------------------------
# 1. Short, Medium, and Long Video Hierarchical Pipeline Tests (Mocked Groq)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_short_video_generation_mocked():
    call_log = []
    factory, _ = _make_mock_groq_factory(call_log)
    pool = GroqKeyPoolManager(["gsk_mock_1"])
    svc = GroqOpenAIService(pool_manager=pool, client_factory=factory)
    svc.client.min_delay_seconds = 0.0

    transcript = _build_transcript(num_segments=6, words_per_seg=40, step_sec=60)
    assert TokenManager.estimate_tokens(transcript) <= 2500

    res = await svc.generate_all_learning_materials(transcript, "Short Lecture", video_duration_seconds=360)
    # Short path: 1 chunk + final summary + Q&A = 3 calls
    assert len(call_log) == 3
    assert svc.last_metrics["chunking"]["chunk_count"] == 1
    assert svc.last_metrics["groq"]["api_requests"] == 3
    assert svc.last_metrics["groq"]["input_tokens"] > 0
    assert svc.last_metrics["groq"]["output_tokens"] == 660
    assert len(res["mcqs"]) >= 2 and len(res["flashcards"]) >= 2
    assert res["video_chunks_data"][0]["start_seconds"] == 0


@pytest.mark.asyncio
async def test_medium_video_hierarchical_pipeline_mocked():
    call_log = []
    factory, _ = _make_mock_groq_factory(call_log)
    pool = GroqKeyPoolManager(["gsk_mock_1"])
    svc = GroqOpenAIService(pool_manager=pool, client_factory=factory)
    svc.client.min_delay_seconds = 0.0

    # ~7,000 tokens -> 2-3 chunks (medium: <= 5 chunks, skips section reduction)
    transcript = _build_transcript(num_segments=45, words_per_seg=110, step_sec=40)
    res = await svc.generate_all_learning_materials(transcript, "Medium Lecture", video_duration_seconds=1800)

    n_chunks = svc.last_metrics["chunking"]["chunk_count"]
    assert 2 <= n_chunks <= 5
    # n_chunks + 1 final summary + 1 Q&A
    assert len(call_log) == n_chunks + 2
    assert svc.last_metrics["groq"]["api_requests"] == n_chunks + 2
    assert svc.last_metrics["groq"]["input_tokens"] > 0
    assert svc.last_metrics["timings_s"]["ai_section_synthesis_s"] == 0.0
    assert [c["sequence_number"] for c in res["video_chunks_data"]] == list(range(n_chunks))


@pytest.mark.asyncio
async def test_long_video_recursive_synthesis_and_bounded_qna_mocked():
    call_log = []
    factory, _ = _make_mock_groq_factory(call_log)
    pool = GroqKeyPoolManager(["gsk_mock_1"])
    svc = GroqOpenAIService(pool_manager=pool, client_factory=factory)
    svc.client.min_delay_seconds = 0.0

    # ~35,000 tokens -> ~10-12 chunks (long video: > 5 chunks triggers hierarchical section reduction)
    transcript = _build_transcript(num_segments=220, words_per_seg=110, step_sec=30)
    res = await svc.generate_all_learning_materials(transcript, "Long 110m Lecture", video_duration_seconds=6600)

    n_chunks = svc.last_metrics["chunking"]["chunk_count"]
    assert n_chunks >= 9
    assert svc.last_metrics["timings_s"]["ai_section_synthesis_s"] > 0.0
    assert svc.last_metrics["groq"]["api_requests"] == len(call_log)
    assert svc.last_metrics["groq"]["input_tokens"] > 0
    # Verify EVERY Groq request stayed strictly under MAX_REQUEST_INPUT_TOKENS
    assert all(c["prompt_est_tokens"] <= TokenManager.MAX_REQUEST_INPUT_TOKENS for c in call_log)
    # Verify timestamps preserved chronologically across all chunks
    chunks_db = res["video_chunks_data"]
    assert chunks_db[0]["start_seconds"] == 0
    assert chunks_db[-1]["end_seconds"] >= 6600
    for i in range(1, len(chunks_db)):
        assert chunks_db[i]["start_seconds"] >= chunks_db[i - 1]["start_seconds"]


# ---------------------------------------------------------------------------
# 2. Strict Chunk Boundary & Multilingual Token Tests
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("case_name,text", [
    ("punctuated_long", ("Distributed consensus relies on leader election and log replication. " * 900).strip()),
    ("unpunctuated_long", " ".join(["consensusprotocol"] * 5000)),
    ("single_giant_word", "a" * 20000),
    ("multilingual_hindi_jp_ar", ("यह एक परीक्षण वाक्य है। 日本語のテスト文章です。 هذه جملة اختبارية. " * 350).strip()),
    ("huge_timestamp_segment", "[00:00] " + ("tokenword " * 5500)),
])
def test_hard_max_chunk_input_tokens_enforced_everywhere(case_name, text):
    chunks = TokenManager.create_token_aware_chunks(text, video_duration_seconds=3600)
    assert len(chunks) >= 2, f"{case_name} should produce multiple chunks"
    for c in chunks:
        assert c["token_count"] <= TokenManager.HARD_MAX_CHUNK_INPUT_TOKENS, f"{case_name} exceeded hard max: {c['token_count']}"
        assert TokenManager.estimate_tokens(c["transcript"]) <= TokenManager.HARD_MAX_CHUNK_INPUT_TOKENS


@pytest.mark.asyncio
async def test_client_rejects_oversized_prompt():
    pool = GroqKeyPoolManager(["gsk_mock_1"])
    client = RateLimitedGroqClient(pool)
    huge_msg = [{"role": "user", "content": "word " * 7000}]
    with pytest.raises(ValueError, match="MAX_REQUEST_INPUT_TOKENS"):
        await client.execute_structured_request(huge_msg, stage="oversize_test")


# ---------------------------------------------------------------------------
# 3. Groq Rate Limit, Header Backoff, Key Rotation & Client Reuse Tests
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_groq_429_rotates_key_before_switching_model_and_reuses_clients():
    attempts_seen = []
    created_clients = []

    class _RateLimitErr(Exception):
        def __init__(self, msg, headers):
            super().__init__(msg)
            self.status_code = 429
            self.response = SimpleNamespace(status_code=429, headers=headers)

    def _factory(api_key: str):
        created_clients.append(api_key)

        async def _create(**kwargs):
            model = kwargs.get("model")
            attempts_seen.append((api_key, model))
            if api_key == "gsk_key_1":
                raise _RateLimitErr("429 Rate limit reached", {"retry-after": "5"})
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
                usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20, total_tokens=120),
            )

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))

    pool = GroqKeyPoolManager(["gsk_key_1", "gsk_key_2"])
    client = RateLimitedGroqClient(pool, client_factory=_factory)
    client.min_delay_seconds = 0.0

    tracker = start_tracker("rate_limit_test", "vid1")
    try:
        out1 = await client.execute_structured_request([{"role": "user", "content": "hello"}], stage="s1")
        out2 = await client.execute_structured_request([{"role": "user", "content": "hello again"}], stage="s2")
    finally:
        perf = tracker.finalize("completed")
        clear_tracker()

    assert out1 == {"ok": True} and out2 == {"ok": True}
    # On 429 for key_1, it rotated IMMEDIATELY to key_2 on the SAME primary model (openai/gpt-oss-20b),
    # rather than hammering key_1 with 3 more fallback models!
    assert attempts_seen[0] == ("gsk_key_1", "openai/gpt-oss-20b")
    assert attempts_seen[1] == ("gsk_key_2", "openai/gpt-oss-20b")
    # Third call went straight to non-cooled key_2 and reused its cached AsyncOpenAI client!
    assert attempts_seen[2] == ("gsk_key_2", "openai/gpt-oss-20b")
    assert created_clients == ["gsk_key_1", "gsk_key_2"]
    assert perf["groq"]["rate_limit_errors"] == 1
    assert perf["groq"]["retries"] == 1
    assert perf["groq"]["api_requests"] == 3


# ---------------------------------------------------------------------------
# 4. Partial Failure Checkpointing & Recovery (No Duplicate Chunk Regeneration)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_partial_failure_checkpoints_chunks_and_recovers_without_reprocessing():
    fake_client = _FakeSupabaseClient()
    db = SupabaseDatabaseService()
    db._client = fake_client

    transcript = _build_transcript(num_segments=60, words_per_seg=110, step_sec=30)
    expected_chunks = TokenManager.create_token_aware_chunks(transcript, video_duration_seconds=1800)
    assert len(expected_chunks) >= 3

    call_log_run1 = []
    factory_fail, _ = _make_mock_groq_factory(call_log_run1, fail_chunk_idx_once=2)
    pool = GroqKeyPoolManager(["gsk_mock_1"])
    svc_fail = GroqOpenAIService(pool_manager=pool, client_factory=factory_fail)
    svc_fail.client.min_delay_seconds = 0.0

    # Force client to fail immediately on chunk 2 (no model fallback masking)
    svc_fail.client.max_retries = 1

    # Simulate placeholder creation + chunk checkpointing on Run 1
    placeholder = await db.upsert_processing_video_placeholder(
        {"youtube_id": "rec_vid_1", "title": "Recoverable Lecture", "duration": "30:00", "duration_seconds": 1800},
        transcript,
    )
    vid_id = placeholder["id"]

    async def _fail_only_once(**kwargs):
        raise RuntimeError("Hard network drop on chunk 2")

    with pytest.raises(RuntimeError):
        # Fail after chunks 0 and 1 succeed
        async def _cp(c):
            await db.save_single_video_chunk(vid_id, c)

        # Wrap extract_chunk_knowledge on chunk 2 to raise after 0 and 1
        orig_extract = svc_fail.extract_chunk_knowledge

        async def _patched_extract(chunk, title):
            if chunk["sequence_number"] == 2:
                raise RuntimeError("Simulated mid-run crash at chunk 2")
            return await orig_extract(chunk, title)

        svc_fail.extract_chunk_knowledge = _patched_extract
        await svc_fail.generate_all_learning_materials(
            transcript, "Recoverable Lecture", video_duration_seconds=1800, on_chunk_complete=_cp
        )

    await db.update_video_status(vid_id, "failed")
    saved_chunks_after_crash = await db.get_video_chunks(vid_id)
    assert [c["sequence_number"] for c in saved_chunks_after_crash] == [0, 1]

    # Run 2: Recover using saved_chunks_after_crash
    call_log_run2 = []
    factory_ok, _ = _make_mock_groq_factory(call_log_run2)
    svc_recover = GroqOpenAIService(pool_manager=pool, client_factory=factory_ok)
    svc_recover.client.min_delay_seconds = 0.0

    res = await svc_recover.generate_all_learning_materials(
        transcript,
        "Recoverable Lecture",
        video_duration_seconds=1800,
        existing_chunks=saved_chunks_after_crash,
        on_chunk_complete=lambda c: db.save_single_video_chunk(vid_id, c),
    )

    assert svc_recover.last_metrics["chunking"]["chunks_reused"] == 2
    assert svc_recover.last_metrics["chunking"]["chunks_processed"] == len(expected_chunks) - 2
    # Confirm chunks 0 and 1 were NEVER sent to Groq again!
    chunk_prompts_run2 = [c["prompt_preview"] for c in call_log_run2 if "SECTION TRANSCRIPT" in c["prompt_preview"]]
    assert not any("Section #1 " in p or "Section #2 " in p for p in chunk_prompts_run2)
    assert len(res["video_chunks_data"]) == len(expected_chunks)


# ---------------------------------------------------------------------------
# 5. Concurrent Duplicate Request Prevention + Async Background Endpoint + Caching
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_concurrent_duplicate_requests_deduplicated_and_isolated():
    fake_db = _FakeSupabaseClient()
    orig_client = app_main.db_service._client
    app_main.db_service._client = fake_db
    app_main.job_manager._jobs.clear()
    app_main.job_manager._jobs_by_video_id.clear()

    call_log = []
    factory, _ = _make_mock_groq_factory(call_log, delay_s=0.05)

    meta_mock = AsyncMock(return_value={
        "title": "Concurrency Lecture",
        "channel": "CS Dept",
        "duration": "10:00",
        "duration_seconds": 600,
        "thumbnail_url": "https://example.com/t.jpg",
    })
    tr_mock = AsyncMock(return_value=_build_transcript(num_segments=6, words_per_seg=40, step_sec=60))

    user_a = "11111111-1111-4111-8111-111111111111"
    user_b = "22222222-2222-4222-8222-222222222222"

    class _PatchedGroqSvc(GroqOpenAIService):
        def __init__(self, pool_manager=None):
            effective_pool = pool_manager if (pool_manager and pool_manager.keys) else GroqKeyPoolManager(["gsk_mock_1"])
            super().__init__(pool_manager=effective_pool, client_factory=factory)
            self.client.min_delay_seconds = 0.0

    try:
        with patch.object(app_main.whisper_service, "fetch_youtube_metadata", meta_mock), \
             patch.object(app_main.whisper_service, "fetch_youtube_transcript", tr_mock), \
             patch.object(app_main, "GroqOpenAIService", _PatchedGroqSvc):
            transport = ASGITransport(app=app_main.app)
            async with AsyncClient(transport=transport, base_url="http://test") as ac:
                r1, r2 = await asyncio.gather(
                    ac.post("/api/process-url", json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "user_id": user_a}),
                    ac.post("/api/process-url", json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "user_id": user_b}),
                )
                assert r1.status_code == 200 and r2.status_code == 200
                # Whisper & Groq ran ONLY ONCE across both concurrent requests!
                assert meta_mock.await_count == 1
                assert tr_mock.await_count == 1
                assert len(call_log) == 3

                d1, d2 = r1.json(), r2.json()
                assert d1["performance"]["deduplicated_inflight"] ^ d2["performance"]["deduplicated_inflight"] is True

                # User A saves a note, then User B hits cache -> 0 Whisper/Groq calls, isolated note!
                vid_id = d1["video"]["id"]
                await ac.post("/api/save-note", json={"video_id": vid_id, "user_id": user_a, "content": "User A private note"})
                r3 = await ac.post("/api/process-url", json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "user_id": user_b})
                assert r3.status_code == 200
                d3 = r3.json()
                assert d3["performance"]["cache_hit"] is True
                assert d3["personal_note"] == ""
                assert meta_mock.await_count == 1
                assert len(call_log) == 3

                # Async endpoint + status polling
                r_async = await ac.post("/api/process-url-async", json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "user_id": user_a})
                assert r_async.status_code == 202
                assert r_async.json()["cache_hit"] is True
                r_stat = await ac.get(f"/api/video-status/{vid_id}?user_id={user_a}")
                assert r_stat.status_code == 200
                assert r_stat.json()["status"] == "completed"
                assert r_stat.json()["payload"]["personal_note"] == "User A private note"
    finally:
        app_main.db_service._client = orig_client


@pytest.mark.asyncio
async def test_cache_invalidation_for_incomplete_or_legacy_payloads():
    assert app_main.is_incomplete_payload({
        "video": {"id": "1", "title": "T", "pipeline_version": "v1_single", "duration_seconds": 600, "processing_status": "completed"},
        "summary": {"executive_summary": "A" * 80, "tldr": "B" * 30},
        "questions": [{}, {}],
        "flashcards": [{}, {}],
    }) is True

    assert app_main.is_incomplete_payload({
        "video": {"id": "1", "title": "T", "pipeline_version": "v2_hierarchical", "duration_seconds": 0, "processing_status": "completed"},
        "summary": {"executive_summary": "A" * 80, "tldr": "B" * 30},
        "questions": [{}, {}],
        "flashcards": [{}, {}],
    }) is True

    assert app_main.is_incomplete_payload({
        "video": {"id": "1", "title": "T", "pipeline_version": "v2_hierarchical", "duration_seconds": 600, "processing_status": "completed"},
        "summary": {"executive_summary": "Real lecture summary covering distributed algorithms.", "tldr": "Distributed consensus summary."},
        "questions": [{}, {}],
        "flashcards": [{}, {}],
    }) is False


@pytest.mark.asyncio
async def test_default_models_exclude_compound_and_fallback_to_llama_on_truncated_json():
    assert all("compound" not in m for m in RateLimitedGroqClient.DEFAULT_MODELS)
    assert "llama-3.3-70b-versatile" in RateLimitedGroqClient.DEFAULT_MODELS
    assert "llama-3.1-8b-instant" in RateLimitedGroqClient.DEFAULT_MODELS

    seen_models = []

    class _FakeCompletions:
        async def create(self, **kwargs):
            seen_models.append(kwargs["model"])
            raw = '{"mcqs": [' if kwargs["model"] == "openai/gpt-oss-20b" else '{"mcqs": [{"question_text": "Q1"}], "flashcards": []}'
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=raw))],
                usage=SimpleNamespace(prompt_tokens=100, completion_tokens=120, total_tokens=220),
            )

    class _FakeClient:
        def __init__(self, _key):
            self.chat = SimpleNamespace(completions=_FakeCompletions())
        async def close(self):
            return None

    pool = GroqKeyPoolManager(["gsk_test_1"])
    client = RateLimitedGroqClient(pool, client_factory=lambda k: _FakeClient(k))
    client.min_delay_seconds = 0.0
    try:
        res = await client.execute_structured_request(
            messages=[{"role": "user", "content": "Generate Q&A"}],
            max_completion_tokens=3000,
            stage="qna_flashcards",
        )
        assert res["mcqs"][0]["question_text"] == "Q1"
        assert seen_models == ["openai/gpt-oss-20b", "llama-3.3-70b-versatile"]
    finally:
        await client.aclose()
