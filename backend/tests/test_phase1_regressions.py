"""
Phase 1 Regression Test Suite: Correctness, Security, and Reliability
=====================================================================
Covers every confirmed bug from BENCHMARK_REPORT.md and verification_checks.json:
1. Supabase security & strict multi-user isolation (service-role safe) + RLS SQL checks
2. YouTube transcription v1.x compatibility & English track prioritization
3. Transcript reliability (no fabricated fallback, explicit faster-whisper error)
4. Real video duration resolution (no hardcoded 25:00 / 15:30 / 765 fallbacks)
5. RAG timestamp non-inversion, chronological ordering, first/last/exact/duration queries
6. Chat persistence (_ensure_user_exists implemented, strict user-scoped save/load)
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
ROOT_DIR = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

import main as app_main
from services.groq_service import TokenManager
from services.rag_service import QueryIntentRouter, RAGService
from services.supabase_db import SupabaseDatabaseService, normalize_user_id, sanitize_uuid
from services.whisper_service import LocalWhisperService


# ---------------------------------------------------------------------------
# Lightweight in-memory Supabase table/client emulator for deterministic isolation tests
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
                matched.sort(key=lambda r: str(r.get(col, "")), reverse=desc)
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


class _FakeAuthAdmin:
    def __init__(self, valid_users: dict):
        self.valid_users = valid_users

    def get_user_by_id(self, uid):
        return SimpleNamespace(user=self.valid_users.get(uid))


class _FakeAuth:
    def __init__(self, tokens: dict, valid_users: dict):
        self.tokens = tokens
        self.admin = _FakeAuthAdmin(valid_users)

    def get_user(self, token):
        uid = self.tokens.get(token)
        if not uid:
            raise ValueError("Invalid token")
        return SimpleNamespace(user=SimpleNamespace(id=uid))


class _FakeSupabaseClient:
    def __init__(self, tokens=None):
        self.store = {}
        self.tokens = tokens or {}
        self.valid_users = {uid: SimpleNamespace(id=uid) for uid in self.tokens.values()}
        self.auth = _FakeAuth(self.tokens, self.valid_users)

    def table(self, name: str):
        return _FakeQuery(self.store, name)


# ---------------------------------------------------------------------------
# 1. Supabase Security, User Isolation & RLS Tests
# ---------------------------------------------------------------------------
def test_rls_policies_enforce_auth_uid():
    import re
    sql = (ROOT_DIR / "supabase_schema.sql").read_text(encoding="utf-8")
    for table, col in [
        ("public.notes", "user_id"),
        ("public.history", "user_id"),
        ("public.profiles", "id"),
        ("public.quiz_attempts", "user_id"),
        ("public.chat_messages", "user_id"),
    ]:
        matches = re.findall(rf"CREATE POLICY[^;]*?ON\s+{re.escape(table)}\b[^;]*?;", sql)
        assert matches, f"Missing CREATE POLICY for {table}"
        for policy_block in matches:
            assert "USING (true)" not in policy_block, f"Insecure USING (true) policy on {table}"
            assert f"auth.uid() = {col}" in policy_block, f"Policy on {table} does not enforce auth.uid() = {col}"


def test_normalize_user_id_never_collapses_none_or_distinct_users():
    assert normalize_user_id(None) is None
    assert normalize_user_id("") is None
    assert normalize_user_id("null") is None
    assert sanitize_uuid(None) is None
    uid_a = normalize_user_id("user_alpha")
    uid_b = normalize_user_id("user_beta")
    assert uid_a is not None and uid_b is not None
    assert uid_a != uid_b


@pytest.mark.asyncio
async def test_multi_user_strict_data_isolation_and_ownership():
    user_a = "11111111-1111-4111-8111-111111111111"
    user_b = "22222222-2222-4222-8222-222222222222"
    fake_client = _FakeSupabaseClient(tokens={"token_a": user_a, "token_b": user_b})
    db = SupabaseDatabaseService()
    db._client = fake_client

    llm_sample = {
        "executive_summary": "A thorough technical summary covering algorithms and distributed consensus.",
        "tldr": "Consensus algorithms overview.",
        "detailed_notes": ["Note 1", "Note 2"],
        "key_takeaways": ["Takeaway 1"],
        "important_concepts": [{"term": "Raft", "definition": "Consensus protocol"}],
        "chapter_timeline": [{"time": "00:00", "seconds": 0, "title": "Intro", "description": "Start"}],
        "mcqs": [{"question_text": "Q1", "correct_answer": "A", "options": ["A", "B"], "explanation": "E"}],
        "flashcards": [{"front": "F1", "back": "B1"}],
    }

    # User A processes shared Video 1 and private Video 2
    v1 = await db.save_complete_video_payload(
        {"youtube_id": "vid_shared", "title": "Shared Video", "duration": "10:00", "duration_seconds": 600},
        "[00:00] Intro [05:00] Body [09:50] End",
        llm_sample,
        user_id=user_a,
    )
    v2 = await db.save_complete_video_payload(
        {"youtube_id": "vid_only_a", "title": "User A Private Video", "duration": "08:00", "duration_seconds": 480},
        "[00:00] Intro [04:00] Body [07:50] End",
        llm_sample,
        user_id=user_a,
    )

    # User B accesses shared cached Video 1 (creating User B's history record)
    await db.create_history_record(user_b, v1["id"])

    # Unauthenticated fetch_all_videos(None) MUST return []
    assert await db.fetch_all_videos(None) == []

    # User A sees v1 and v2; User B sees ONLY v1
    a_videos = await db.fetch_all_videos(user_a)
    b_videos = await db.fetch_all_videos(user_b)
    assert {v["id"] for v in a_videos} == {v1["id"], v2["id"]}
    assert [v["id"] for v in b_videos] == [v1["id"]]

    # Notes isolation across users on shared video v1
    assert await db.save_user_note(v1["id"], "User A confidential note", user_a) is True
    assert await db.save_user_note(v1["id"], "User B separate note", user_b) is True
    assert await db.save_user_note(v1["id"], "Anon note", None) is False

    payload_a = await db.fetch_complete_video_payload(v1["id"], user_id=user_a)
    payload_b = await db.fetch_complete_video_payload(v1["id"], user_id=user_b)
    payload_anon = await db.fetch_complete_video_payload(v1["id"], user_id=None)
    assert payload_a["personal_note"] == "User A confidential note"
    assert payload_b["personal_note"] == "User B separate note"
    assert payload_anon["personal_note"] == ""

    # Chat history isolation + _ensure_user_exists
    assert hasattr(db, "_ensure_user_exists")
    assert await db.save_chat_message(v1["id"], "user", "User A question", user_a) is not None
    assert await db.save_chat_message(v1["id"], "assistant", "User A answer", user_a, [{"timestamp": "00:00"}]) is not None
    assert await db.save_chat_message(v1["id"], "user", "User B question", user_b) is not None
    assert await db.save_chat_message(v1["id"], "user", "Anon question", None) is None

    chat_a = await db.get_chat_history(v1["id"], user_a)
    chat_b = await db.get_chat_history(v1["id"], user_b)
    assert len(chat_a) == 2 and all(m["user_id"] == user_a for m in chat_a)
    assert len(chat_b) == 1 and chat_b[0]["content"] == "User B question"
    assert await db.get_chat_history(v1["id"], None) == []

    # Quiz attempt isolation
    await db.save_quiz_attempt({"video_id": v1["id"], "user_id": user_a, "score": 5, "total_questions": 5, "accuracy": 100})
    assert len(await db.get_quiz_attempts(v1["id"], user_a)) == 1
    assert await db.get_quiz_attempts(v1["id"], user_b) == []
    assert await db.get_quiz_attempts(v1["id"], None) == []

    # Ownership check on delete: User B cannot delete User A's v2
    del_b_on_v2 = await db.delete_video_for_user(v2["id"], user_b)
    assert del_b_on_v2["deleted"] is False
    assert del_b_on_v2["reason"] == "not_found_or_forbidden"
    assert await db.get_video_record(v2["id"]) is not None

    # User A deletes shared v1 -> removes ONLY User A's data; shared video & User B's history remain!
    del_a_on_v1 = await db.delete_video_for_user(v1["id"], user_a)
    assert del_a_on_v1["deleted"] is True
    assert del_a_on_v1["global_deleted"] is False
    assert await db.get_video_record(v1["id"]) is not None
    assert [v["id"] for v in await db.fetch_all_videos(user_b)] == [v1["id"]]
    assert await db.get_chat_history(v1["id"], user_a) == []
    assert len(await db.get_chat_history(v1["id"], user_b)) == 1


@pytest.mark.asyncio
async def test_http_endpoints_auth_and_isolation():
    user_a = "11111111-1111-4111-8111-111111111111"
    user_b = "22222222-2222-4222-8222-222222222222"
    fake_client = _FakeSupabaseClient(tokens={"token_a": user_a, "token_b": user_b})

    orig_client = app_main.db_service._client
    app_main.db_service._client = fake_client
    try:
        transport = ASGITransport(app=app_main.app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            # Unauthenticated user-scoped endpoints fail closed
            assert (await ac.get("/api/videos")).json() == {"videos": []}
            assert (await ac.post("/api/save-note", json={"video_id": "v1", "content": "hi"})).status_code == 401
            assert (await ac.get("/api/chat-history/v1")).status_code == 401
            assert (await ac.get("/api/quiz-attempts/v1")).status_code == 401
            assert (await ac.delete("/api/videos/v1")).status_code == 401

            # Forged / mismatched user_id against Bearer token returns 403
            r_forged = await ac.get(
                f"/api/videos?user_id={user_b}",
                headers={"Authorization": "Bearer token_a"},
            )
            assert r_forged.status_code == 403

            # Invalid Bearer token returns 401
            r_bad_tok = await ac.get("/api/videos", headers={"Authorization": "Bearer invalid_tok"})
            assert r_bad_tok.status_code == 401
    finally:
        app_main.db_service._client = orig_client


# ---------------------------------------------------------------------------
# 2. YouTube Transcription v1.x Compatibility & English Priority Tests
# ---------------------------------------------------------------------------
def test_youtube_transcript_prefers_english_over_arabic():
    class _Track:
        def __init__(self, lang, is_generated=False, lines=None, is_translatable=True):
            self.language_code = lang
            self.is_generated = is_generated
            self._lines = lines or []
            self.is_translatable = is_translatable

        def fetch(self):
            return [SimpleNamespace(text=txt, start=i * 5) for i, txt in enumerate(self._lines)]

    class _FakeTranscriptList:
        def __init__(self, tracks):
            self._tracks = tracks

        def __iter__(self):
            return iter(self._tracks)

        def find_manually_created_transcript(self, langs):
            for t in self._tracks:
                if not t.is_generated and t.language_code in langs:
                    return t
            raise Exception("No manual transcript")

        def find_transcript(self, langs):
            for t in self._tracks:
                if t.language_code in langs:
                    return t
            raise Exception("No matching transcript")

    ar_track = _Track("ar", is_generated=False, lines=["هذه صورة للرقم ثلاثة مرسومة بإهمال " * 6])
    en_track = _Track("en", is_generated=True, lines=["Look at this neural network architecture and gradient descent optimization " * 4])

    class _FakeYTApi:
        def list(self, _video_id):
            return _FakeTranscriptList([ar_track, en_track])

    ws = LocalWhisperService()
    with patch("youtube_transcript_api.YouTubeTranscriptApi", _FakeYTApi):
        out = ws._fetch_youtube_transcript_api_sync("aircAruvnKk")

    assert out is not None
    assert "neural network architecture" in out
    assert "هذه صورة" not in out


@pytest.mark.asyncio
async def test_no_fabricated_transcript_fallback_when_captions_unavailable():
    ws = LocalWhisperService()
    assert not hasattr(ws, "_build_contextual_fallback_transcript")
    assert not hasattr(ws, "_fetch_direct_youtube_timedtext")
    assert not hasattr(ws, "_fetch_innertube_captions")

    with patch.object(ws, "_fetch_youtube_transcript_api_sync", return_value=None), \
         patch.object(ws, "_fetch_ytdlp_subtitles_sync", return_value=None):
        res = await ws.fetch_youtube_transcript("no_captions_id")
    assert res is None
    assert ws.last_transcript_metrics["is_fallback"] is False


# ---------------------------------------------------------------------------
# 3. Transcript Reliability (Explicit Whisper Error, No Silent Fake String)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_whisper_unavailable_raises_explicit_error():
    ws = LocalWhisperService()
    with patch.object(ws, "_get_model", return_value=None):
        with pytest.raises(RuntimeError, match="Audio transcription unavailable"):
            await ws.transcribe_audio_file("sample.mp4")


@pytest.mark.asyncio
async def test_process_file_returns_explicit_error_when_whisper_fails():
    transport = ASGITransport(app=app_main.app)
    with patch.object(app_main.whisper_service, "_get_model", return_value=None):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            resp = await ac.post(
                "/api/process-file",
                files={"file": ("clip.mp4", b"fake-mp4-bytes", "video/mp4")},
            )
    assert resp.status_code == 422
    assert "unavailable" in resp.json()["detail"].lower()


# ---------------------------------------------------------------------------
# 4. Real Video Duration Resolution (No 25:00 / 15:30 / 765 Fallbacks)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_metadata_does_not_default_to_25_00():
    ws = LocalWhisperService()
    # Simulate HTML & yt-dlp both failing to provide duration
    with patch("urllib.request.urlopen", side_effect=OSError("offline")), \
         patch("yt_dlp.YoutubeDL") as mock_ydl:
        mock_ydl.return_value.__enter__.return_value.extract_info.return_value = None
        meta = await ws.fetch_youtube_metadata("unknown_id")
    assert meta["duration_seconds"] == 0
    assert meta["duration"] is None
    assert ws.last_metadata_metrics["duration_resolved"] is False


def test_ffprobe_resolves_real_mp4_duration():
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe not installed")
    ws = LocalWhisperService()
    with tempfile.TemporaryDirectory() as tmpdir:
        mp4_path = os.path.join(tmpdir, "tone_5s.mp4")
        subprocess.run(
            [
                "ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
                "-c:a", "aac", mp4_path,
            ],
            capture_output=True,
            check=True,
        )
        dur = ws.get_media_duration_seconds(mp4_path)
    assert 4 <= dur <= 6


# ---------------------------------------------------------------------------
# 5. RAG Timestamp Ordering, Non-Inversion, Window & Duration Queries
# ---------------------------------------------------------------------------
def test_rag_chunk_timestamps_non_inverted_and_temporal_queries():
    # Reproduces both skewed timestamps and CS50-style delayed intro [02:03]
    transcript = (
        "[02:03] " + ("opening lecture introduction algorithms complexity " * 35)
        + " [09:00] " + ("middle dynamic programming memoization table " * 35)
        + " [19:30] " + ("final conclusion summary takeaways exam prep " * 35)
    )
    chunks = RAGService.chunk_transcript(transcript, video_duration_seconds=1200)
    assert len(chunks) >= 3

    for i, c in enumerate(chunks):
        assert c["sequence_number"] == i
        assert 0 <= c["start_seconds"] <= c["end_seconds"], f"Inverted chunk {i}: {c}"
        if i > 0:
            assert c["start_seconds"] >= chunks[i - 1]["start_seconds"]

    # First-window query (0..300s) MUST match chunk 0 starting at 123s
    first_intent = QueryIntentRouter.classify_intent("What happens in the first 5 minutes?", 1200)
    first_matches = RAGService.retrieve_chunks_by_time_range(
        chunks, first_intent["start_seconds"], first_intent["end_seconds"]
    )
    assert len(first_matches) >= 1 and first_matches[0]["sequence_number"] == 0

    # Last-window query (900..1200s) MUST match final chunk
    last_intent = QueryIntentRouter.classify_intent("What happens in the last 5 minutes?", 1200)
    last_matches = RAGService.retrieve_chunks_by_time_range(
        chunks, last_intent["start_seconds"], last_intent["end_seconds"]
    )
    assert len(last_matches) >= 1 and last_matches[-1]["sequence_number"] == len(chunks) - 1

    # Exact timestamp query at 09:00 (540s)
    exact_intent = QueryIntentRouter.classify_intent("What is discussed at 09:00?", 1200)
    exact_matches = RAGService.retrieve_chunks_by_time_range(
        chunks, exact_intent["start_seconds"], exact_intent["end_seconds"]
    )
    assert any("dynamic programming" in m["content"] for m in exact_matches)


@pytest.mark.asyncio
async def test_rag_metadata_duration_query_reports_exact_25_00_without_override():
    # Even if a video is literally 25:00 (1500s), RAG must report 25:00 accurately
    res = await RAGService.answer_question(
        query="How long is this video?",
        video_title="Exact 25 Minute Lecture",
        chunks=[],
        pool_manager=app_main.groq_key_manager,
        video_metadata={"duration": "25:00", "duration_seconds": 1500, "channel": "MIT"},
    )
    assert "25:00" in res["answer"]
    assert res["debug_info"]["duration_seconds"] == 1500


def test_token_chunker_enforces_hard_max_on_unpunctuated_text():
    plain_no_punct = " ".join(["tokenword"] * 6000)
    chunks = TokenManager.create_token_aware_chunks(plain_no_punct, video_duration_seconds=3600)
    assert len(chunks) >= 2
    assert max(c["token_count"] for c in chunks) <= TokenManager.HARD_MAX_CHUNK_INPUT_TOKENS
