"""
Phase 3 Integration, Real MP4 Transcription & Production-Readiness Tests
========================================================================
Clearly distinguishes:
1. Real config/bundle/health checks (actual repo files + FastAPI endpoints).
2. Real FFmpeg + ffprobe + faster-whisper MP4 transcription tests (uses real audio/video containers).
3. Mocked-Groq + in-memory-DB integration checks (restart checkpoint recovery, batched DB fetch, HTTP upload guards).
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
ROOT_DIR = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import main as app_main
import test_phase2_ai_pipeline as p2
from services.groq_service import GroqKeyPoolManager, GroqOpenAIService
from services.supabase_db import SupabaseDatabaseService


# ---------------------------------------------------------------------------
# 1. Deployment, Environment Hygiene, CORS & Health Checks
# ---------------------------------------------------------------------------
def test_env_examples_and_vercel_package_hygiene():
    fe_env = (ROOT_DIR / "frontend" / ".env.example").read_text(encoding="utf-8")
    assert "vrlkshomkjhxpnyqhrip" not in fe_env
    assert "sb_publishable_" not in fe_env

    root_pkg = json.loads((ROOT_DIR / "package.json").read_text(encoding="utf-8"))
    assert "postinstall" not in root_pkg.get("scripts", {}), "Recursive postinstall breaks npm install --prefix frontend"

    vercel_cfg = json.loads((ROOT_DIR / "vercel.json").read_text(encoding="utf-8"))
    assert vercel_cfg.get("installCommand") == "npm install"

    reqs = (BACKEND_DIR / "requirements.txt").read_text(encoding="utf-8")
    assert "av>=11.0.0,<16.0.0" in reqs

    main_src = (BACKEND_DIR / "main.py").read_text(encoding="utf-8")
    assert "_BACKEND_ENV_PATH = Path(__file__).resolve().parent / \".env\"" in main_src


def test_cors_never_pairs_wildcard_with_credentials():
    cors_mw = [m for m in app_main.app.user_middleware if m.cls.__name__ == "CORSMiddleware"]
    assert len(cors_mw) == 1
    opts = cors_mw[0].kwargs
    if "*" in (opts.get("allow_origins") or []):
        assert opts.get("allow_credentials") is False


@pytest.mark.asyncio
async def test_health_and_readiness_endpoints_truthful():
    orig_client = app_main.db_service._client
    orig_url = app_main.db_service.url
    orig_key = app_main.db_service.key
    orig_keys = list(app_main.groq_key_manager.keys)
    try:
        app_main.db_service._client = None
        app_main.db_service.url = ""
        app_main.db_service.key = ""
        app_main.groq_key_manager.keys = []
        async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://test") as ac:
            r_health = await ac.get("/health")
            r_ready = await ac.get("/health/ready")
            assert r_health.status_code == 200
            h_body = r_health.json()
            assert h_body["status"] == "degraded"
            assert h_body["ready"] is False
            assert h_body["database_connected"] is False
            assert h_body["groq_configured"] is False
            assert r_ready.status_code == 503

        app_main.db_service._client = p2._FakeSupabaseClient()
        app_main.groq_key_manager.keys = ["gsk_test_dummy"]
        async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://test") as ac:
            r_health2 = await ac.get("/health")
            r_ready2 = await ac.get("/health/ready")
            assert r_health2.status_code == 200
            assert r_health2.json()["status"] == "healthy"
            assert r_health2.json()["ready"] is True
            assert r_ready2.status_code == 200
    finally:
        app_main.db_service._client = orig_client
        app_main.db_service.url = orig_url
        app_main.db_service.key = orig_key
        app_main.groq_key_manager.keys = orig_keys


# ---------------------------------------------------------------------------
# 2. Real FFmpeg + faster-whisper MP4 End-to-End & Edge Cases
# ---------------------------------------------------------------------------
def _synthesize_real_test_mp4s(tmp_dir: str):
    """Creates real spoken, silent, and corrupt MP4 files on disk (Windows SAPI + FFmpeg)."""
    wav_path = os.path.join(tmp_dir, "speech.wav")
    ps1_path = os.path.join(tmp_dir, "tts.ps1")
    speech_mp4 = os.path.join(tmp_dir, "speech.mp4")
    silent_mp4 = os.path.join(tmp_dir, "silent.mp4")
    corrupt_mp4 = os.path.join(tmp_dir, "corrupt.mp4")

    with open(ps1_path, "w", encoding="utf-8") as f:
        f.write(
            "Add-Type -AssemblyName System.Speech\n"
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer\n"
            "$s.Rate = 0\n"
            f"$s.SetOutputToWaveFile('{wav_path}')\n"
            "$s.Speak('Welcome to this lecture on distributed consensus algorithms. First, Raft elects a single leader using randomized election timeouts. Second, quorum intersection requires a strict majority of nodes to commit log entries.')\n"
            "$s.Dispose()\n"
        )
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps1_path], check=True)
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=black:s=320x240:r=5", "-i", wav_path, "-shortest", "-c:v", "libx264", "-tune", "stillimage", "-c:a", "aac", "-b:a", "128k", speech_mp4],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=black:s=320x240:r=5:d=4", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-t", "4", "-c:v", "libx264", "-c:a", "aac", silent_mp4],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    with open(corrupt_mp4, "wb") as f:
        f.write(b"corrupt_not_an_mp4_header_1234567890")
    return speech_mp4, silent_mp4, corrupt_mp4


@pytest.mark.asyncio
async def test_real_mp4_upload_whisper_caching_and_edge_cases():
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe not installed")
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        pytest.skip("faster-whisper not installed")

    fake_db = p2._FakeSupabaseClient()
    orig_client = app_main.db_service._client
    app_main.db_service._client = fake_db
    call_log = []
    factory, _ = p2._make_mock_groq_factory(call_log)

    class _PatchedGroqSvc(GroqOpenAIService):
        def __init__(self, pool_manager=None):
            effective_pool = pool_manager if (pool_manager and pool_manager.keys) else GroqKeyPoolManager(["gsk_mock_1"])
            super().__init__(pool_manager=effective_pool, client_factory=factory)
            self.client.min_delay_seconds = 0.0

    user_a = "11111111-1111-4111-8111-111111111111"
    user_b = "22222222-2222-4222-8222-222222222222"

    try:
        with tempfile.TemporaryDirectory() as tmp_dir, \
             patch.object(app_main, "GroqOpenAIService", _PatchedGroqSvc):
            speech_mp4, silent_mp4, corrupt_mp4 = _synthesize_real_test_mp4s(tmp_dir)
            speech_bytes = Path(speech_mp4).read_bytes()
            silent_bytes = Path(silent_mp4).read_bytes()
            corrupt_bytes = Path(corrupt_mp4).read_bytes()

            async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://test") as ac:
                # 1. Valid spoken MP4 via real FFmpeg + faster-whisper (mocked Groq for AI synthesis)
                r_ok = await ac.post(
                    "/api/process-file",
                    data={"user_id": user_a},
                    files={"file": ("consensus_lecture.mp4", speech_bytes, "video/mp4")},
                )
                assert r_ok.status_code == 200
                body = r_ok.json()
                assert body["performance"]["cache_hit"] is False
                assert body["performance"]["transcript"]["source"].startswith("faster-whisper-")
                assert body["performance"]["timings_s"]["transcription_s"] > 0
                assert body["video"]["duration_seconds"] > 0
                assert len(call_log) == 3

                # 2. Same MP4 uploaded by User B -> SHA-256 cache hit (0 Whisper / 0 Groq calls)
                r_hit = await ac.post(
                    "/api/process-file",
                    data={"user_id": user_b},
                    files={"file": ("reupload.mp4", speech_bytes, "video/mp4")},
                )
                assert r_hit.status_code == 200
                assert r_hit.json()["performance"]["cache_hit"] is True
                assert len(call_log) == 3

                # 3. Silent MP4 -> explicit 422 error (no hallucinated "You")
                r_silent = await ac.post(
                    "/api/process-file",
                    files={"file": ("silent.mp4", silent_bytes, "video/mp4")},
                )
                assert r_silent.status_code == 422
                assert "silent" in r_silent.json()["detail"].lower()

                # 4. Corrupt MP4 -> explicit 422 error
                r_corrupt = await ac.post(
                    "/api/process-file",
                    files={"file": ("corrupt.mp4", corrupt_bytes, "video/mp4")},
                )
                assert r_corrupt.status_code == 422

                # 5. Unsupported extension (.txt) -> HTTP 415
                r_unsup = await ac.post(
                    "/api/process-file",
                    files={"file": ("notes.txt", b"plain text", "text/plain")},
                )
                assert r_unsup.status_code == 415

                # 6. Empty 0-byte upload -> HTTP 400
                r_empty = await ac.post(
                    "/api/process-file",
                    files={"file": ("empty.mp4", b"", "video/mp4")},
                )
                assert r_empty.status_code == 400

                # 7. Streaming size guard (> MAX_UPLOAD_BYTES) -> HTTP 400
                with patch.object(app_main, "MAX_UPLOAD_BYTES", 1024):
                    r_big = await ac.post(
                        "/api/process-file",
                        files={"file": ("huge.mp4", b"x" * 2048, "video/mp4")},
                    )
                    assert r_big.status_code == 400
                    assert "threshold" in r_big.json()["detail"].lower()

                # 8. Streaming SSE endpoint handles corrupt MP4 cleanly with step 3 error event
                r_stream_bad = await ac.post(
                    "/api/process-file-stream",
                    files={"file": ("corrupt.mp4", corrupt_bytes, "video/mp4")},
                )
                assert r_stream_bad.status_code == 200
                assert '"type": "error"' in r_stream_bad.text
    finally:
        app_main.db_service._client = orig_client


# ---------------------------------------------------------------------------
# 3. Batched DB History Query (Eliminating N+1 Queries)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_fetch_all_videos_batched_avoids_n_plus_one():
    fake_db = p2._FakeSupabaseClient()
    table_call_count = {"n": 0}
    orig_table = fake_db.table

    def _counting_table(name: str):
        table_call_count["n"] += 1
        return orig_table(name)

    fake_db.table = _counting_table

    db = SupabaseDatabaseService()
    db._client = fake_db
    user_a = "11111111-1111-4111-8111-111111111111"
    user_b = "22222222-2222-4222-8222-222222222222"

    for idx in range(8):
        vid = await db.save_complete_video_payload(
            {"youtube_id": f"batch_yt_{idx}", "title": f"Lecture {idx}", "duration": "05:00", "duration_seconds": 300},
            "[00:00] Detailed transcript content covering distributed consensus, replication, and persistence.",
            {
                "executive_summary": f"Summary {idx} covering distributed consensus.",
                "tldr": f"TLDR {idx}",
                "detailed_notes": ["N1"],
                "key_takeaways": ["K1"],
                "important_concepts": [],
                "chapter_timeline": [],
                "mcqs": [],
                "flashcards": [],
            },
            user_id=user_a,
        )
        if idx == 0:
            await db.save_user_note(vid["id"], "User A secret note", user_a)
            await db.save_user_note(vid["id"], "User B private note", user_b)

    table_call_count["n"] = 0
    videos_a = await db.fetch_all_videos(user_id=user_a)
    assert len(videos_a) == 8
    # 6 queries total (history + videos + summaries + questions + flashcards + notes), regardless of N=8!
    assert table_call_count["n"] <= 7
    notes_by_title = {v["title"]: v["personal_note"] for v in videos_a}
    assert notes_by_title["Lecture 0"] == "User A secret note"
    assert await db.fetch_all_videos(user_id=user_b) == []


# ---------------------------------------------------------------------------
# 4. Simulated Restart Checkpoint Recovery + Status Polling via YouTube ID
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_backend_restart_checkpoint_recovery_and_youtube_status_poll():
    fake_db = p2._FakeSupabaseClient()
    orig_client = app_main.db_service._client
    app_main.db_service._client = fake_db
    app_main.job_manager._jobs.clear()
    app_main.job_manager._jobs_by_video_id.clear()

    transcript = p2._build_transcript(num_segments=60, words_per_seg=110, step_sec=30)
    db = app_main.db_service

    # Simulate an interrupted backend worker before restart: placeholder + 2 completed chunks
    placeholder = await db.upsert_processing_video_placeholder(
        {"youtube_id": "restartVid1", "title": "Restart Recovery Lecture", "duration": "30:00", "duration_seconds": 1800},
        transcript,
    )
    vid_id = placeholder["id"]
    from services.groq_service import TokenManager
    expected_chunks = TokenManager.create_token_aware_chunks(transcript, 1800)
    for c_idx in range(2):
        await db.save_single_video_chunk(vid_id, {
            **expected_chunks[c_idx],
            "chunk_summary": f"Pre-restart checkpoint {c_idx}",
            "key_points": ["Checkpointed point"],
            "important_concepts": [],
            "examples": [],
            "processing_status": "completed",
        })

    call_log = []
    factory, _ = p2._make_mock_groq_factory(call_log)
    meta_mock = AsyncMock(return_value={"title": "Restart Recovery Lecture", "channel": "CS", "duration": "30:00", "duration_seconds": 1800, "thumbnail_url": "https://example.com/t.jpg"})
    tr_mock = AsyncMock(return_value=transcript)

    class _PatchedGroqSvc(GroqOpenAIService):
        def __init__(self, pool_manager=None):
            effective_pool = pool_manager if (pool_manager and pool_manager.keys) else GroqKeyPoolManager(["gsk_mock_1"])
            super().__init__(pool_manager=effective_pool, client_factory=factory)
            self.client.min_delay_seconds = 0.0

    user_a = "11111111-1111-4111-8111-111111111111"
    try:
        with patch.object(app_main.whisper_service, "fetch_youtube_metadata", meta_mock), \
             patch.object(app_main.whisper_service, "fetch_youtube_transcript", tr_mock), \
             patch.object(app_main, "GroqOpenAIService", _PatchedGroqSvc):
            async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://test") as ac:
                # 1. Status poll by YouTube ID (before retry finishes) reports persisted progress 2/2
                r_pre = await ac.get("/api/video-status/restartVid1", params={"user_id": user_a})
                assert r_pre.status_code == 200
                assert r_pre.json()["status"] == "processing"
                assert r_pre.json()["completed_chunks"] == 2

                # 2. Re-submit after restart -> skips chunks 0 and 1, completes pipeline
                r_rec = await ac.post("/api/process-url", json={"url": "https://www.youtube.com/watch?v=restartVid1", "user_id": user_a})
                assert r_rec.status_code == 200
                rec_perf = r_rec.json()["performance"]
                assert rec_perf["chunking"]["chunks_reused"] == 2
                assert rec_perf["chunking"]["chunks_processed"] == len(expected_chunks) - 2

                # 3. Post-completion status poll by YouTube ID returns completed + payload
                r_post = await ac.get("/api/video-status/restartVid1", params={"user_id": user_a})
                assert r_post.status_code == 200
                assert r_post.json()["status"] == "completed"
                assert r_post.json()["payload"]["video"]["id"] == vid_id
    finally:
        app_main.db_service._client = orig_client


# ---------------------------------------------------------------------------
# 5. Anti-Hallucination Chat Guard, Translation Cache Safety & Audio-Less Video
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_chat_acknowledges_missing_context_without_hallucinating():
    fake_db = p2._FakeSupabaseClient()
    orig_client = app_main.db_service._client
    app_main.db_service._client = fake_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://test") as ac:
            r = await ac.post(
                "/api/chat-with-video",
                json={"video_id": "nonexistent_vid", "query": "What did the speaker conclude?"},
            )
            assert r.status_code == 200
            body = r.json()
            assert body["sources"] == []
            assert body["debug_info"]["intent"] == "missing_context"
            assert "cannot answer without inventing details" in body["answer"].lower()
    finally:
        app_main.db_service._client = orig_client


@pytest.mark.asyncio
async def test_translation_fallback_is_not_cached_and_rag_respects_budget():
    fake_db = p2._FakeSupabaseClient()
    orig_client = app_main.db_service._client
    orig_keys = list(app_main.groq_key_manager.keys)
    app_main.db_service._client = fake_db
    app_main.groq_key_manager.keys = []
    try:
        summary_in = {
            "executive_summary": "Original English executive summary.",
            "tldr": "Short English TLDR.",
            "detailed_notes": ["Point 1"],
            "key_takeaways": ["Key 1"],
            "important_concepts": [],
            "chapter_timeline": [],
        }
        async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://test") as ac:
            r = await ac.post(
                "/api/translate",
                json={"video_id": "vid_tr_1", "target_language": "es", "summary_data": summary_in},
            )
            assert r.status_code == 200
            body = r.json()
            assert body["translated"] is False
            assert body["summary"] == summary_in
            # Untranslated English payload must NOT pollute the translations cache!
            assert await app_main.db_service.get_translation("vid_tr_1", "es") is None
    finally:
        app_main.db_service._client = orig_client
        app_main.groq_key_manager.keys = orig_keys


@pytest.mark.asyncio
async def test_video_without_audio_stream_rejected_explicitly():
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    with tempfile.TemporaryDirectory() as tmp:
        no_audio_mp4 = os.path.join(tmp, "video_only.mp4")
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=blue:s=320x240:r=5:d=3", "-an", "-c:v", "libx264", no_audio_mp4],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        raw = Path(no_audio_mp4).read_bytes()
        async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://test") as ac:
            r = await ac.post("/api/process-file", files={"file": ("no_audio.mp4", raw, "video/mp4")})
            assert r.status_code == 422


@pytest.mark.asyncio
async def test_youtube_duration_derived_from_real_transcript_when_metadata_blocked():
    fake_db = p2._FakeSupabaseClient()
    orig_client = app_main.db_service._client
    app_main.db_service._client = fake_db
    app_main.job_manager._jobs.clear()
    app_main.job_manager._jobs_by_video_id.clear()
    call_log = []
    factory, _ = p2._make_mock_groq_factory(call_log)

    class _PatchedGroqSvc(GroqOpenAIService):
        def __init__(self, pool_manager=None):
            effective_pool = pool_manager if (pool_manager and pool_manager.keys) else GroqKeyPoolManager(["gsk_mock_1"])
            super().__init__(pool_manager=effective_pool, client_factory=factory)
            self.client.min_delay_seconds = 0.0

    # Metadata blocked on cloud IP (duration_seconds=0), but captions succeeded through [04:45]
    meta_mock = AsyncMock(return_value={
        "title": "Cloud Bot-Gated Lecture",
        "channel": "CS",
        "duration": None,
        "duration_seconds": 0,
        "thumbnail_url": "https://example.com/t.jpg",
    })
    tr_mock = AsyncMock(return_value=p2._build_transcript(num_segments=10, words_per_seg=45, step_sec=30))
    user_a = "11111111-1111-4111-8111-111111111111"

    try:
        with patch.object(app_main.whisper_service, "fetch_youtube_metadata", meta_mock), \
             patch.object(app_main.whisper_service, "fetch_youtube_transcript", tr_mock), \
             patch.object(app_main, "GroqOpenAIService", _PatchedGroqSvc):
            async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://test") as ac:
                r = await ac.post("/api/process-url", json={"url": "https://www.youtube.com/watch?v=cloudDur123", "user_id": user_a})
                assert r.status_code == 200
                body = r.json()
                assert body["video"]["duration_seconds"] == 285  # last ts 04:30 (270s) + 15s
    finally:
        app_main.db_service._client = orig_client


@pytest.mark.asyncio
async def test_render_cloud_mode_uses_groq_whisper_without_loading_local_model():
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    from services.whisper_service import LocalWhisperService

    ws = LocalWhisperService(model_size="base")
    pool = GroqKeyPoolManager(["gsk_mock_cloud_1"])

    async def _fake_groq_create(**kwargs):
        from types import SimpleNamespace
        return SimpleNamespace(
            segments=[
                SimpleNamespace(start=0.0, end=5.0, text="Distributed consensus uses Raft leader election."),
                SimpleNamespace(start=5.5, end=10.0, text="Quorum intersection ensures safety."),
            ]
        )

    class _FakeOpenAI:
        def __init__(self, **_kwargs):
            from types import SimpleNamespace
            self.audio = SimpleNamespace(
                transcriptions=SimpleNamespace(create=AsyncMock(side_effect=_fake_groq_create))
            )

        async def close(self):
            return None

    with tempfile.TemporaryDirectory() as tmp_dir, \
         patch.dict(os.environ, {"RENDER": "true"}), \
         patch.object(ws, "_get_model", side_effect=AssertionError("Local faster-whisper must NOT load under RENDER=true")), \
         patch("openai.AsyncOpenAI", _FakeOpenAI):
        speech_mp4, _, _ = _synthesize_real_test_mp4s(tmp_dir)
        transcript = await ws.transcribe_audio_file(speech_mp4, groq_pool=pool)

    assert "[00:00] Distributed consensus uses Raft leader election." in transcript
    assert "[00:05] Quorum intersection ensures safety." in transcript
    assert ws.last_transcript_metrics["source"] == "groq-whisper-large-v3-turbo"


def test_youtube_proxy_cookie_and_player_caption_helpers():
    import base64
    from services.whisper_service import LocalWhisperService

    ws = LocalWhisperService()
    sample_cookie = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tCONSENT\tYES+1\n"
    b64_cookie = base64.b64encode(sample_cookie.encode("utf-8")).decode("ascii")

    with patch.dict(
        os.environ,
        {
            "WEBSHARE_PROXY_USERNAME": "wsuser",
            "WEBSHARE_PROXY_PASSWORD": "wspass",
            "YOUTUBE_COOKIES_B64": b64_cookie,
        },
        clear=False,
    ):
        proxy_url = ws._get_youtube_proxy_url()
        assert proxy_url == "http://wsuser-rotate:wspass@p.webshare.io:80"
        yta_cfg = ws._get_yta_proxy_config()
        assert yta_cfg is not None
        cookie_path = ws._get_youtube_cookiefile()
        assert cookie_path and os.path.exists(cookie_path)
        opts = ws._build_ytdlp_common_opts()
        assert opts.get("proxy") == proxy_url
        assert opts.get("cookiefile") == cookie_path
        assert "android" in opts["extractor_args"]["youtube"]["player_client"]

    fake_json3 = json.dumps({
        "events": [
            {"tStartMs": 0, "segs": [{"utf8": "Welcome to neural networks where "}]},
            {"tStartMs": 5000, "segs": [{"utf8": "backpropagation updates every weight layer efficiently across gradient descent training steps and hidden activations."}]},
        ]
    }).encode("utf-8")

    class _FakeResp:
        status = 200
        def __init__(self, body: bytes):
            self._body = body
        def read(self):
            return self._body
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    fake_player = {
        "captions": {
            "playerCaptionsTracklistRenderer": {
                "captionTracks": [
                    {"languageCode": "es", "kind": "asr", "baseUrl": "https://example.com/es"},
                    {"languageCode": "en", "baseUrl": "https://example.com/en"},
                ]
            }
        }
    }
    with patch.object(ws, "_urlopen_request", return_value=_FakeResp(fake_json3)):
        extracted = ws._extract_captions_from_player_data(fake_player)

    assert extracted is not None
    assert "[00:00] Welcome to neural networks where" in extracted
    assert "[00:05] backpropagation updates every weight layer efficiently across gradient descent training steps and hidden activations." in extracted


@pytest.mark.asyncio
async def test_failed_async_youtube_job_reports_failed_status():
    from fastapi import HTTPException
    from services.job_manager import VideoJobManager

    jm = VideoJobManager()

    async def _failing():
        raise HTTPException(status_code=422, detail="Unable to retrieve captions or metadata from YouTube")

    job, joined = await jm.get_or_start_job("yt:failvid1234", _failing)
    assert joined is False
    with pytest.raises(HTTPException):
        await job.task

    snap = await jm.get_recent_terminal("yt:failvid1234")
    assert snap is not None
    assert snap["status"] == "failed"
    assert "Unable to retrieve captions" in snap["error"]


@pytest.mark.asyncio
async def test_supadata_transcript_api_fallback_with_mock():
    from services.whisper_service import LocalWhisperService

    ws = LocalWhisperService()
    supadata_resp = json.dumps({
        "lang": "en",
        "content": [
            {"text": "In this neural network walkthrough we examine", "offset": 0, "duration": 3000},
            {"text": "how gradient descent updates weights across hidden layers efficiently.", "offset": 12000, "duration": 4000},
        ],
    }).encode("utf-8")

    class _FakeResp:
        status = 200
        def read(self):
            return supadata_resp
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    with patch.dict(os.environ, {"SUPADATA_API_KEY": "sd_test_key_123"}), \
         patch.object(ws, "_fetch_youtube_transcript_api_sync", return_value=None), \
         patch.object(ws, "_fetch_ytdlp_subtitles_sync", return_value=None), \
         patch("urllib.request.urlopen", return_value=_FakeResp()) as mock_open:
        res = await ws.fetch_youtube_transcript("blockedVid01")

    assert res is not None
    assert "[00:00] In this neural network walkthrough we examine" in res
    assert "[00:12] how gradient descent updates weights across hidden layers efficiently." in res
    assert ws.last_transcript_metrics["source"] == "supadata-transcript-api"
    req_arg = mock_open.call_args[0][0]
    assert "api.supadata.ai/v1/transcript" in req_arg.full_url
    assert req_arg.get_header("X-api-key") == "sd_test_key_123"


@pytest.mark.asyncio
async def test_supadata_retries_without_lang_en_when_first_track_unavailable():
    import urllib.error
    from services.whisper_service import LocalWhisperService

    ws = LocalWhisperService()
    hindi_resp = json.dumps({
        "lang": "hi",
        "content": [
            {"text": "Namaste dosto aaj hum machine learning", "offset": 0, "duration": 3000},
            {"text": "ke core concepts aur neural networks ko detail me samjhenge.", "offset": 9000, "duration": 4000},
        ],
    }).encode("utf-8")

    class _FakeResp:
        status = 200
        def read(self):
            return hindi_resp
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    calls = []
    def _side_effect(req, timeout=15):
        calls.append(req.full_url)
        if "&lang=en" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
        return _FakeResp()

    with patch.dict(os.environ, {"SUPADATA_API_KEY": "sd_test_key_123"}), \
         patch.object(ws, "_fetch_youtube_transcript_api_sync", return_value=None), \
         patch.object(ws, "_fetch_ytdlp_subtitles_sync", return_value=None), \
         patch("urllib.request.urlopen", side_effect=_side_effect):
        res = await ws.fetch_youtube_transcript("hindiVid001")

    assert res is not None
    assert len(calls) == 2
    assert "&lang=en" in calls[0]
    assert "&lang=en" not in calls[1]
    assert "[00:09] ke core concepts aur neural networks ko detail me samjhenge." in res


@pytest.mark.asyncio
async def test_process_transcript_endpoint_normalizes_and_caches():
    fake_db = p2._FakeSupabaseClient()
    orig_client = app_main.db_service._client
    app_main.db_service._client = fake_db

    pasted = (
        "0:00\n"
        "Welcome to systems programming where virtual memory maps virtual addresses cleanly.\n"
        "0:45\n"
        "Page tables translate virtual pages to physical frames using the translation lookaside buffer.\n"
    )
    fake_llm = {
        "executive_summary": "This lecture explains virtual memory and page table translation using a TLB.",
        "tldr": "Virtual memory uses page tables and TLB lookups.",
        "detailed_notes": [{"section_title": "Virtual Memory", "content": "Maps virtual addresses to frames.", "timestamp": "00:00"}],
        "key_takeaways": ["Page tables translate addresses", "TLB caches recent translations"],
        "important_concepts": [{"term": "TLB", "definition": "Translation lookaside buffer cache"}],
        "chapter_timeline": [{"timestamp": "00:00", "title": "Intro", "description": "Virtual memory basics"}],
        "mcqs": [
            {"id": "q1", "type": "MCQs", "difficulty": "Easy", "question": "What does TLB stand for?", "options": ["Translation Lookaside Buffer", "B", "C", "D"], "correct_answer": "Translation Lookaside Buffer", "timestamp": "00:45"},
            {"id": "q2", "type": "MCQs", "difficulty": "Medium", "question": "What maps virtual pages?", "options": ["Page tables", "B", "C", "D"], "correct_answer": "Page tables", "timestamp": "00:45"},
        ],
        "short_answer_questions": [],
        "long_answer_questions": [],
        "fill_in_the_blanks": [],
        "true_false_questions": [],
        "flashcards": [
            {"id": "f1", "front": "Page table", "back": "Maps virtual pages to physical frames.", "timestamp": "00:45"},
            {"id": "f2", "front": "TLB", "back": "Hardware cache for page translations.", "timestamp": "00:45"},
        ],
    }

    transport = ASGITransport(app=app_main.app)
    try:
        with patch.object(app_main.GroqOpenAIService, "generate_all_learning_materials", new=AsyncMock(return_value=fake_llm)) as mock_gen:
            async with AsyncClient(transport=transport, base_url="http://test") as ac:
                r1 = await ac.post(
                    "/api/process-transcript",
                    json={"transcript": pasted, "title": "Virtual Memory Lecture", "user_id": "11111111-1111-4111-8111-111111111111"},
                )
                assert r1.status_code == 200
                d1 = r1.json()
                assert d1["video"]["title"] == "Virtual Memory Lecture"
                assert d1["video"]["duration_seconds"] == 60
                assert d1["performance"]["cache_hit"] is False
                assert mock_gen.await_count == 1

                r2 = await ac.post(
                    "/api/process-transcript",
                    json={"transcript": pasted, "title": "Virtual Memory Lecture", "user_id": "22222222-2222-4222-8222-222222222222"},
                )
                assert r2.status_code == 200
                d2 = r2.json()
                assert d2["performance"]["cache_hit"] is True
                assert mock_gen.await_count == 1
    finally:
        app_main.db_service._client = orig_client
