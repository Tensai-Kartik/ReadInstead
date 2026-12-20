import os
import re
import hashlib
import shutil
import tempfile
import logging
import asyncio
import json
import datetime
from pathlib import Path
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Header, status
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from typing import Optional, Dict, Any, List

_BACKEND_ENV_PATH = Path(__file__).resolve().parent / ".env"
if _BACKEND_ENV_PATH.exists():
    load_dotenv(dotenv_path=_BACKEND_ENV_PATH, override=False)
load_dotenv(override=False)

from services.whisper_service import LocalWhisperService
from services.groq_service import GroqOpenAIService, GroqKeyPoolManager
from services.cache_service import SmartCacheService
from services.supabase_db import SupabaseDatabaseService, normalize_user_id
from services.rag_service import RAGService
from services.translation_service import TranslationService
from services.perf_logger import start_tracker, clear_tracker
from services.job_manager import VideoJobManager


async def resolve_request_user_id(
    authorization: Optional[str],
    declared_user_id: Optional[str] = None,
) -> Optional[str]:
    """
    Resolves and validates the acting user_id for user-scoped endpoints.
    - If Authorization: Bearer <jwt> is provided, verifies it via Supabase Auth
      and rejects mismatched declared_user_id with HTTP 403.
    - Otherwise normalizes declared_user_id (returning None when absent).
    """
    norm_declared = normalize_user_id(declared_user_id)
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        if not token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid empty Bearer token.",
            )
        auth_uid = await db_service.verify_jwt_user(token)
        if not auth_uid:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired authentication token.",
            )
        if norm_declared and norm_declared != auth_uid:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: user_id does not match authenticated user.",
            )
        return auth_uid
    return norm_declared

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("ReadInstead.MainAPI")

app = FastAPI(
    title="ReadInstead AI SaaS Production Backend",
    description="FastAPI service with local faster-whisper, RAG Video Chat, Round-Robin Groq Key Pool, Multilingual support, and Supabase database persistence.",
    version="3.0.0"
)

_raw_cors = os.environ.get("CORS_ALLOWED_ORIGINS", "").strip()
_cors_origins = [o.strip().rstrip("/") for o in _raw_cors.split(",") if o.strip()] if _raw_cors else ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=bool(_raw_cors),
    allow_methods=["*"],
    allow_headers=["*"],
)

whisper_service = LocalWhisperService(model_size="base")
db_service = SupabaseDatabaseService()
groq_key_manager = GroqKeyPoolManager()
job_manager = VideoJobManager()

PIPELINE_VERSION = "v2_hierarchical"

class ProcessUrlRequest(BaseModel):
    url: str = Field(..., description="YouTube URL or valid HTTP video link")
    user_id: Optional[str] = Field(None, description="User ID associated with history")
    groq_api_key: Optional[str] = Field(None, description="Optional custom Groq API key override")
    force_refresh: Optional[bool] = Field(False, description="Force re-processing of video ignoring cache")

class ProcessTranscriptRequest(BaseModel):
    transcript: str = Field(..., description="Raw transcript, YouTube copy-paste transcript, or VTT/SRT captions")
    title: Optional[str] = Field(None, description="Optional custom title")
    youtube_url: Optional[str] = Field(None, description="Optional YouTube URL for title/thumbnail enrichment")
    user_id: Optional[str] = Field(None, description="User ID associated with history")
    groq_api_key: Optional[str] = Field(None, description="Optional custom Groq API key override")

def is_incomplete_payload(payload: Dict[str, Any]) -> bool:
    if not payload or not isinstance(payload, dict):
        return True
    
    video = payload.get("video") or {}
    title = video.get("title", "")
    if "Educational Video (" in title or title == "Educational Video":
        return True

    # Invalidate legacy single-shot pipeline cache if not v2_hierarchical
    if video.get("pipeline_version") != PIPELINE_VERSION:
        logger.info(f"[CACHE VERSION CHECK] Video ID '{video.get('id')}' has legacy version '{video.get('pipeline_version')}'. Re-processing with {PIPELINE_VERSION}.")
        return True

    if "processing_status" in video and video.get("processing_status") != "completed":
        return True

    if "duration_seconds" in video and int(video.get("duration_seconds") or 0) <= 0:
        return True

    summary = payload.get("summary") or {}
    exec_summary = summary.get("executive_summary", "")
    tldr = summary.get("tldr", "")
    
    generic_markers = [
        "aiming to inform and educate",
        "without specific details",
        "imparting knowledge and understanding",
        "comprehensive educational study transcript",
        "transcript is empty",
        "transcript content is missing",
        "impossible to provide",
        "no content is available",
        "educational resource"
    ]
    combined_text = f"{exec_summary} {tldr}".lower()
    for marker in generic_markers:
        if marker in combined_text:
            return True

    questions = payload.get("questions") or []
    flashcards = payload.get("flashcards") or []

    if len(questions) < 2 or len(flashcards) < 2:
        return True

    return False

class QuizAttemptRequest(BaseModel):
    video_id: str
    user_id: Optional[str] = None
    score: int
    total_questions: int
    accuracy: float
    difficulty: Optional[str] = "All"
    answers_json: List[Dict[str, Any]] = []

class RAGChatRequest(BaseModel):
    video_id: str
    query: str
    video_title: Optional[str] = "Educational Video"
    user_id: Optional[str] = None
    context_hint: Optional[str] = None

class TranslationRequest(BaseModel):
    video_id: str
    target_language: str = "es"
    summary_data: Dict[str, Any]

class SaveNoteRequest(BaseModel):
    video_id: str
    content: str
    user_id: Optional[str] = None

@app.get("/", status_code=status.HTTP_200_OK)
def root_endpoint():
    return {
        "status": "healthy",
        "service": "ReadInstead AI SaaS API",
        "docs": "/docs",
        "health": "/health"
    }

def _build_health_snapshot() -> Dict[str, Any]:
    db_connected = db_service._get_client() is not None
    keys_count = len(groq_key_manager.keys)
    ffmpeg_ok = bool(shutil.which("ffmpeg"))
    ffprobe_ok = bool(shutil.which("ffprobe"))
    try:
        import importlib.util
        whisper_ok = importlib.util.find_spec("faster_whisper") is not None
    except Exception:
        whisper_ok = False
    ready = db_connected and keys_count > 0
    return {
        "status": "healthy" if ready else "degraded",
        "ready": ready,
        "service": "ReadInstead Backend",
        "engine": "faster-whisper + Groq OpenAI RAG",
        "groq_configured": keys_count > 0,
        "active_keys_count": keys_count,
        "database_connected": db_connected,
        "database": "Supabase PostgreSQL (Connected)" if db_connected else "Not Configured",
        "ffmpeg_available": ffmpeg_ok,
        "ffprobe_available": ffprobe_ok,
        "faster_whisper_available": whisper_ok,
        "worker_mode": "single_process_in_memory",
        "caching": "Active (YouTube ID + SHA-256 + Translations)" if db_connected else "Disabled (Database Unavailable)",
    }

@app.get("/health", status_code=status.HTTP_200_OK)
def health_check():
    return _build_health_snapshot()

@app.get("/health/ready")
def readiness_check():
    snap = _build_health_snapshot()
    return JSONResponse(
        status_code=status.HTTP_200_OK if snap["ready"] else status.HTTP_503_SERVICE_UNAVAILABLE,
        content=snap,
    )

def _build_user_scoped_payload_copy(
    base_payload: Dict[str, Any],
    personal_note: str = "",
    deduplicated: bool = False,
) -> Dict[str, Any]:
    """Returns a user-isolated shallow copy of a shared video payload without leaking caller notes."""
    copied = dict(base_payload)
    copied["personal_note"] = personal_note
    if deduplicated and isinstance(copied.get("performance"), dict):
        perf_copy = dict(copied["performance"])
        perf_copy["deduplicated_inflight"] = True
        copied["performance"] = perf_copy
    return copied


async def _execute_youtube_pipeline_job(
    youtube_id: str,
    clean_url: str,
    groq_api_key: Optional[str],
    force_refresh: bool,
    initiator_user_id: Optional[str],
    pipeline_name: str = "process_url",
    progress_queue: Optional[asyncio.Queue] = None,
) -> Dict[str, Any]:
    job_key = f"yt:{youtube_id}"
    tracker = start_tracker(pipeline_name, youtube_id)
    placeholder_vid: Optional[str] = None
    try:
        if force_refresh:
            await db_service.delete_video_by_youtube_id(youtube_id)

        meta = await whisper_service.fetch_youtube_metadata(youtube_id)
        video_title = meta.get("title") or f"YouTube Video ({youtube_id})"
        duration_sec = int(meta.get("duration_seconds") or 0)

        if progress_queue:
            await progress_queue.put(("meta", 1, 1, f"Metadata retrieved: {video_title[:40]}..."))
        await job_manager.update_progress(job_key, stage="metadata", message=f"Metadata retrieved: {video_title[:40]}")

        transcript = await whisper_service.fetch_youtube_transcript(youtube_id)
        if not transcript or not whisper_service.validate_transcript(transcript):
            detail = (
                "Unable to retrieve captions or metadata from YouTube (YouTube may be blocking cloud server requests). Please try again or upload an MP4/audio file directly."
                if duration_sec <= 0
                else "No real captions or transcript are available for this YouTube video."
            )
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=detail,
            )

        if duration_sec <= 0 or not meta.get("duration"):
            from services.groq_service import TokenManager
            segs = TokenManager.split_into_semantic_segments(transcript)
            max_ts = max((int(s.get("start_seconds") or 0) for s in segs), default=0)
            if max_ts > 0:
                duration_sec = max_ts + 15
                meta["duration_seconds"] = duration_sec
                meta["duration"] = whisper_service.format_duration(duration_sec)
            else:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Unable to resolve real video duration from YouTube metadata."
                )

        word_count = len(transcript.split())
        if progress_queue:
            await progress_queue.put(("transcript", word_count, 1, f"Transcript verified ({word_count} words)"))

        from services.groq_service import TokenManager
        chunks_preview = TokenManager.create_token_aware_chunks(transcript, duration_sec)
        total_sections = max(1, len(chunks_preview))
        await job_manager.update_progress(job_key, stage="chunking", total_chunks=total_sections, completed_chunks=0)
        if progress_queue:
            await progress_queue.put(("chunking", total_sections, total_sections, f"Prepared {total_sections} section(s) with boundary alignment"))

        # Check for recoverable checkpointed chunks from a prior interrupted run
        existing_chunks: List[Dict[str, Any]] = []
        existing_video = None if force_refresh else await db_service.get_video_by_youtube_id(youtube_id)
        if existing_video and existing_video.get("id") and existing_video.get("processing_status") in ("processing", "failed"):
            existing_chunks = await db_service.get_video_chunks(existing_video["id"])

        video_data = {
            "youtube_id": youtube_id,
            "title": video_title,
            "youtube_url": clean_url,
            "duration": meta["duration"],
            "duration_seconds": duration_sec,
            "channel": meta.get("channel", "YouTube Channel"),
            "thumbnail_url": meta.get("thumbnail_url", f"https://img.youtube.com/vi/{youtube_id}/maxresdefault.jpg"),
            "processing_status": "processing",
            "pipeline_version": PIPELINE_VERSION,
        }
        placeholder = await db_service.upsert_processing_video_placeholder(video_data, transcript)
        placeholder_vid = placeholder.get("id")
        if placeholder_vid:
            await job_manager.bind_video_id(job_key, placeholder_vid)

        pool = GroqKeyPoolManager([groq_api_key]) if groq_api_key else groq_key_manager
        service = GroqOpenAIService(pool_manager=pool)

        completed_counter = 0

        async def _on_chunk_cp(chunk_rec: Dict[str, Any]) -> None:
            nonlocal completed_counter
            completed_counter += 1
            if placeholder_vid:
                await db_service.save_single_video_chunk(placeholder_vid, chunk_rec)
            await job_manager.update_progress(job_key, completed_chunks=completed_counter)

        async def _progress_hook(stage: str, curr: int, total: int, msg: str) -> None:
            await job_manager.update_progress(job_key, stage=stage, message=msg)
            if progress_queue:
                await progress_queue.put((stage, curr, total, msg))

        llm_output = await service.generate_all_learning_materials(
            transcript,
            video_title,
            video_duration_seconds=duration_sec,
            on_progress=_progress_hook,
            existing_chunks=existing_chunks,
            on_chunk_complete=_on_chunk_cp,
        )

        video_data["processing_status"] = "completed"
        saved_video = await db_service.finalize_video_payload(
            placeholder_vid, video_data, transcript, llm_output, initiator_user_id
        )
        video_id = saved_video.get("id") or placeholder_vid or "temp_vid"
        rag_chunks = RAGService.chunk_transcript(transcript, duration_sec)
        await db_service.save_transcript_chunks(video_id, rag_chunks)

        all_questions = (
            llm_output.get("mcqs", []) +
            llm_output.get("short_answer_questions", []) +
            llm_output.get("long_answer_questions", []) +
            llm_output.get("fill_in_the_blanks", []) +
            llm_output.get("true_false_questions", [])
        )
        perf_metrics = tracker.finalize("completed")
        tracker.log_summary()

        return {
            "video": saved_video,
            "summary": {
                "executive_summary": llm_output.get("executive_summary", ""),
                "tldr": llm_output.get("tldr", ""),
                "detailed_notes": llm_output.get("detailed_notes", []),
                "key_takeaways": llm_output.get("key_takeaways", []),
                "important_concepts": llm_output.get("important_concepts", []),
                "chapter_timeline": llm_output.get("chapter_timeline", [])
            },
            "questions": all_questions,
            "flashcards": llm_output.get("flashcards", []),
            "performance": perf_metrics,
        }
    except HTTPException as he:
        if placeholder_vid:
            await db_service.update_video_status(placeholder_vid, "failed")
        tracker.finalize("failed", f"HTTP_{he.status_code}")
        tracker.log_summary()
        raise
    except Exception as e:
        if placeholder_vid:
            await db_service.update_video_status(placeholder_vid, "failed")
        tracker.finalize("failed", type(e).__name__)
        tracker.log_summary()
        raise
    finally:
        clear_tracker()


@app.post("/api/process-url-stream")
async def process_url_stream_endpoint(
    req: ProcessUrlRequest,
    authorization: Optional[str] = Header(None),
):
    effective_user_id = await resolve_request_user_id(authorization, req.user_id)

    async def event_generator():
        clean_url = req.url.strip() if req.url else ""
        if not clean_url:
            yield f"data: {json.dumps({'type': 'error', 'step_id': 1, 'message': 'URL field is required.'})}\n\n"
            return

        youtube_id = SmartCacheService.extract_youtube_id(clean_url)
        if not youtube_id:
            yield f"data: {json.dumps({'type': 'error', 'step_id': 1, 'message': 'Invalid YouTube link. Please provide a valid YouTube video URL.'})}\n\n"
            return

        logger.info(f"[STREAM PIPELINE] Starting URL stream for '{clean_url}' (YouTube ID: {youtube_id})")
        tracker = start_tracker("process_url_stream", youtube_id)

        try:
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 1, 'status': 'in_progress', 'progress': 5, 'message': 'Checking cache and fetching video metadata...'})}\n\n"

            if not req.force_refresh:
                existing_video = await db_service.get_video_by_youtube_id(youtube_id)
                if existing_video and existing_video.get("processing_status") == "completed":
                    payload = await db_service.fetch_complete_video_payload(existing_video["id"], user_id=effective_user_id)
                    if payload and not is_incomplete_payload(payload):
                        logger.info(f"[STREAM CACHE HIT] Reusing verified cached payload for '{youtube_id}'")
                        tracker.cache_hit = True
                        if effective_user_id:
                            await db_service.create_history_record(effective_user_id, existing_video["id"])
                        for s_id in range(1, 9):
                            yield f"data: {json.dumps({'type': 'progress', 'step_id': s_id, 'status': 'completed', 'progress': int((s_id / 8) * 100), 'message': 'Loaded from verified cache'})}\n\n"
                        perf_metrics = tracker.finalize("completed")
                        tracker.log_summary()
                        payload["performance"] = perf_metrics
                        yield f"data: {json.dumps({'type': 'complete', 'progress': 100, 'payload': payload, 'data': payload, 'performance': perf_metrics})}\n\n"
                        return
                    elif existing_video.get("processing_status") == "completed":
                        logger.info(f"[STREAM CACHE INVALIDATED] Stale payload detected for '{youtube_id}'. Re-processing...")
                        await db_service.delete_video_by_youtube_id(youtube_id)

            clear_tracker()
            progress_queue: asyncio.Queue = asyncio.Queue()
            job_key = f"yt:{youtube_id}"

            job, joined = await job_manager.get_or_start_job(
                job_key,
                lambda: _execute_youtube_pipeline_job(
                    youtube_id=youtube_id,
                    clean_url=clean_url,
                    groq_api_key=req.groq_api_key,
                    force_refresh=bool(req.force_refresh),
                    initiator_user_id=effective_user_id,
                    pipeline_name="process_url_stream",
                    progress_queue=progress_queue,
                ),
            )

            if joined:
                yield f"data: {json.dumps({'type': 'progress', 'step_id': 5, 'status': 'in_progress', 'progress': 60, 'message': 'Joining active processing job for this video...'})}\n\n"
                idle_ticks = 0
                while not job.task.done():
                    await asyncio.sleep(0.25)
                    idle_ticks += 1
                    if idle_ticks >= 32:
                        idle_ticks = 0
                        yield ": keepalive\n\n"
                final_payload = await asyncio.shield(job.task)
                vid_id = (final_payload.get("video") or {}).get("id")
                user_note = ""
                if effective_user_id and vid_id:
                    await db_service.create_history_record(effective_user_id, vid_id)
                    scoped = await db_service.fetch_complete_video_payload(vid_id, user_id=effective_user_id)
                    if scoped:
                        user_note = scoped.get("personal_note", "")
                final_payload = _build_user_scoped_payload_copy(final_payload, personal_note=user_note, deduplicated=True)
            else:
                idle_ticks = 0
                while not job.task.done() or not progress_queue.empty():
                    try:
                        stage, curr, total, msg = await asyncio.wait_for(progress_queue.get(), timeout=0.25)
                        idle_ticks = 0
                        if stage == "meta":
                            yield f"data: {json.dumps({'type': 'progress', 'step_id': 1, 'status': 'completed', 'progress': 15, 'message': msg})}\n\n"
                            yield f"data: {json.dumps({'type': 'progress', 'step_id': 2, 'status': 'completed', 'progress': 30, 'message': 'Caption stream ready'})}\n\n"
                        elif stage == "transcript":
                            yield f"data: {json.dumps({'type': 'progress', 'step_id': 3, 'status': 'completed', 'progress': 45, 'message': msg})}\n\n"
                        elif stage == "chunking":
                            yield f"data: {json.dumps({'type': 'progress', 'step_id': 4, 'status': 'completed', 'progress': 58, 'message': msg})}\n\n"
                        elif stage == "processing_chunks":
                            pct = int(60 + (curr / max(1, total)) * 18)
                            yield f"data: {json.dumps({'type': 'progress', 'step_id': 5, 'status': 'in_progress', 'progress': pct, 'message': msg})}\n\n"
                        elif stage in ["section_synthesis", "final_synthesis"]:
                            yield f"data: {json.dumps({'type': 'progress', 'step_id': 5, 'status': 'in_progress', 'progress': 79, 'message': msg})}\n\n"
                        elif stage == "qna_generation":
                            yield f"data: {json.dumps({'type': 'progress', 'step_id': 6, 'status': 'in_progress', 'progress': 84, 'message': msg})}\n\n"
                    except asyncio.TimeoutError:
                        idle_ticks += 1
                        if idle_ticks >= 32:
                            idle_ticks = 0
                            yield ": keepalive\n\n"
                final_payload = await asyncio.shield(job.task)

            for s_id, pct, label in [
                (5, 80, "Executive summary and timeline generated"),
                (6, 90, f"Generated {len(final_payload.get('questions', []))} adaptive questions with timestamps"),
                (7, 95, f"Created {len(final_payload.get('flashcards', []))} flashcards"),
                (8, 100, "Indexed into knowledge base"),
            ]:
                yield f"data: {json.dumps({'type': 'progress', 'step_id': s_id, 'status': 'completed', 'progress': pct, 'message': label})}\n\n"

            yield f"data: {json.dumps({'type': 'complete', 'progress': 100, 'payload': final_payload, 'data': final_payload, 'performance': final_payload.get('performance')})}\n\n"

        except HTTPException as he:
            logger.error(f"[STREAM PIPELINE HTTP ERROR] {he.detail}")
            yield f"data: {json.dumps({'type': 'error', 'message': he.detail})}\n\n"
        except Exception as e:
            logger.error(f"[STREAM PIPELINE ERROR] {e}")
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"
        finally:
            clear_tracker()

    return StreamingResponse(event_generator(), media_type="text/event-stream", headers=SSE_HEADERS)


@app.post("/api/process-url-async", status_code=status.HTTP_202_ACCEPTED)
async def process_url_async_endpoint(
    req: ProcessUrlRequest,
    authorization: Optional[str] = Header(None),
):
    """Starts or joins background video processing so long videos do not depend on a single HTTP stream."""
    if not req.url or not req.url.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="URL field is required.")
    effective_user_id = await resolve_request_user_id(authorization, req.user_id)
    clean_url = req.url.strip()
    youtube_id = SmartCacheService.extract_youtube_id(clean_url)
    if not youtube_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid YouTube link.")

    if not req.force_refresh:
        existing_video = await db_service.get_video_by_youtube_id(youtube_id)
        if existing_video and existing_video.get("processing_status") == "completed":
            payload = await db_service.fetch_complete_video_payload(existing_video["id"], user_id=effective_user_id)
            if payload and not is_incomplete_payload(payload):
                if effective_user_id:
                    await db_service.create_history_record(effective_user_id, existing_video["id"])
                return {"status": "completed", "cache_hit": True, "video_id": existing_video["id"], "payload": payload}

    job_key = f"yt:{youtube_id}"
    job, joined = await job_manager.get_or_start_job(
        job_key,
        lambda: _execute_youtube_pipeline_job(
            youtube_id=youtube_id,
            clean_url=clean_url,
            groq_api_key=req.groq_api_key,
            force_refresh=bool(req.force_refresh),
            initiator_user_id=effective_user_id,
            pipeline_name="process_url_async",
        ),
    )
    return {
        "status": job.status,
        "job_key": job_key,
        "video_id": job.video_id,
        "deduplicated": joined,
    }


@app.post("/api/process-url", status_code=status.HTTP_200_OK)
async def process_url_endpoint(
    req: ProcessUrlRequest,
    authorization: Optional[str] = Header(None),
):
    if not req.url or not req.url.strip():
        logger.error("[PIPELINE STEP 0] Failed: URL field is required.")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="URL field is required."
        )

    effective_user_id = await resolve_request_user_id(authorization, req.user_id)
    clean_url = req.url.strip()
    youtube_id = SmartCacheService.extract_youtube_id(clean_url)
    if not youtube_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid YouTube link. Please provide a valid YouTube video URL."
        )

    logger.info(f"[PIPELINE STEP 1] Processing URL: '{clean_url}' | Extracted YouTube ID: '{youtube_id}'")
    tracker = start_tracker("process_url", youtube_id)

    try:
        # 1. SMART CACHING CHECK WITH INCOMPLETE PAYLOAD REPLACEMENT
        if not req.force_refresh:
            existing_video = await db_service.get_video_by_youtube_id(youtube_id)
            if existing_video and existing_video.get("processing_status") == "completed":
                payload = await db_service.fetch_complete_video_payload(existing_video["id"], user_id=effective_user_id)
                if payload and not is_incomplete_payload(payload):
                    logger.info(f"[PIPELINE STEP 1] [CACHE HIT SUCCESS] Reusing verified cached payload for YouTube ID: '{youtube_id}'")
                    tracker.cache_hit = True
                    if effective_user_id:
                        await db_service.create_history_record(effective_user_id, existing_video["id"])
                    perf_metrics = tracker.finalize("completed")
                    tracker.log_summary()
                    payload["performance"] = perf_metrics
                    return payload
                else:
                    logger.info(f"[PIPELINE STEP 1] [CACHE INVALIDATED] Stale/incomplete payload detected for '{youtube_id}'. Purging and re-processing...")
                    await db_service.delete_video_by_youtube_id(youtube_id)

        clear_tracker()
        job_key = f"yt:{youtube_id}"
        job, joined = await job_manager.get_or_start_job(
            job_key,
            lambda: _execute_youtube_pipeline_job(
                youtube_id=youtube_id,
                clean_url=clean_url,
                groq_api_key=req.groq_api_key,
                force_refresh=bool(req.force_refresh),
                initiator_user_id=effective_user_id,
                pipeline_name="process_url",
            ),
        )
        result = await asyncio.shield(job.task)
        if joined:
            vid_id = (result.get("video") or {}).get("id")
            user_note = ""
            if effective_user_id and vid_id:
                await db_service.create_history_record(effective_user_id, vid_id)
                scoped = await db_service.fetch_complete_video_payload(vid_id, user_id=effective_user_id)
                if scoped:
                    user_note = scoped.get("personal_note", "")
            return _build_user_scoped_payload_copy(result, personal_note=user_note, deduplicated=True)
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[PIPELINE CRITICAL ERROR] Pipeline execution failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"An error occurred while processing the video URL: {str(e)}"
        )
    finally:
        clear_tracker()

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
}

ALLOWED_MEDIA_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".mp3", ".wav", ".m4a", ".ogg", ".flac"}
MAX_UPLOAD_BYTES = 50 * 1024 * 1024


async def _save_validated_upload_to_tempfile(file: UploadFile) -> tuple[str, str, str]:
    """
    Validates media file extension, streams upload in 1MB chunks to avoid full-file RAM buffering,
    enforces MAX_UPLOAD_BYTES (50MB), and returns (tmp_path, sha256_hex, filename).
    """
    if not file or not file.filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A valid video file upload is required.",
        )

    filename = file.filename
    _, ext = os.path.splitext(filename)
    ext_lower = ext.lower()
    content_type = (file.content_type or "").lower()
    if ext_lower and ext_lower not in ALLOWED_MEDIA_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Unsupported media file extension '{ext_lower}'. Allowed: {', '.join(sorted(ALLOWED_MEDIA_EXTENSIONS))}",
        )
    if not ext_lower and content_type and not (content_type.startswith(("video/", "audio/")) or content_type == "application/octet-stream"):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Unsupported media content type '{content_type}'.",
        )

    hasher = hashlib.sha256()
    total_bytes = 0
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext_lower or ".mp4") as tmp:
            tmp_path = tmp.name
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="File size exceeds maximum permitted threshold of 50MB.",
                    )
                hasher.update(chunk)
                tmp.write(chunk)
        if total_bytes == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Uploaded file is empty (0 bytes).",
            )
        return tmp_path, hasher.hexdigest(), filename
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


@app.post("/api/process-file-stream")
async def process_file_stream_endpoint(
    file: UploadFile = File(...),
    user_id: Optional[str] = Form(None),
    groq_api_key: Optional[str] = Form(None),
    authorization: Optional[str] = Header(None),
):
    effective_user_id = await resolve_request_user_id(authorization, user_id)
    tmp_path, file_hash, filename = await _save_validated_upload_to_tempfile(file)

    async def file_event_generator():
        tracker = start_tracker("process_file_stream", filename[:64])
        try:
            # STEP 1: Uploading & Checksum
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 1, 'status': 'in_progress', 'progress': 10, 'message': 'Computing file checksum & checking cache...'})}\n\n"
            
            tracker.video_ref = f"sha256:{file_hash[:12]}"
            existing_video = await db_service.get_video_by_file_hash(file_hash)
            if existing_video and existing_video.get("processing_status") == "completed":
                payload = await db_service.fetch_complete_video_payload(existing_video["id"], user_id=effective_user_id)
                if payload and not is_incomplete_payload(payload):
                    tracker.cache_hit = True
                    if effective_user_id:
                        await db_service.create_history_record(effective_user_id, existing_video["id"])
                    for s_id in range(1, 9):
                        yield f"data: {json.dumps({'type': 'progress', 'step_id': s_id, 'status': 'completed', 'progress': int((s_id / 8) * 100), 'message': 'Loaded from cache'})}\n\n"
                    perf_metrics = tracker.finalize("completed")
                    tracker.log_summary()
                    payload["performance"] = perf_metrics
                    yield f"data: {json.dumps({'type': 'complete', 'progress': 100, 'data': payload, 'performance': perf_metrics})}\n\n"
                    return
                else:
                    logger.info(f"[FILE STREAM CACHE INVALIDATED] Stale payload detected for hash {file_hash[:12]}. Purging...")
                    await db_service.delete_video_by_file_hash(file_hash)

            yield f"data: {json.dumps({'type': 'progress', 'step_id': 1, 'status': 'completed', 'progress': 15, 'message': f'Loaded file: {filename}'})}\n\n"

            # STEP 2: Extracting Audio
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 2, 'status': 'in_progress', 'progress': 20, 'message': 'Extracting audio stream from media file...'})}\n\n"
            probed_duration_sec = whisper_service.get_media_duration_seconds(tmp_path)
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 2, 'status': 'completed', 'progress': 30, 'message': 'Audio stream ready'})}\n\n"

            # STEP 3: Generating Transcript (with SSE keepalives during ASR)
            pool = GroqKeyPoolManager([groq_api_key]) if groq_api_key else groq_key_manager
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 3, 'status': 'in_progress', 'progress': 35, 'message': 'Running Whisper speech acoustic tokenization...'})}\n\n"
            try:
                asr_task = asyncio.create_task(whisper_service.transcribe_audio_file(tmp_path, groq_pool=pool))
                while not asr_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(asr_task), timeout=8.0)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                transcript = await asr_task
            except RuntimeError as rte:
                tracker.finalize("failed", "WhisperRuntimeError")
                tracker.log_summary()
                yield f"data: {json.dumps({'type': 'error', 'step_id': 3, 'message': str(rte)})}\n\n"
                return

            if not transcript or not whisper_service.validate_transcript(transcript):
                yield f"data: {json.dumps({'type': 'error', 'step_id': 3, 'message': 'Unable to transcribe uploaded video file: insufficient speech content.'})}\n\n"
                return

            whisper_dur = int(whisper_service.last_transcript_metrics.get("audio_duration_s") or 0)
            duration_sec = probed_duration_sec or whisper_dur
            if duration_sec <= 0:
                yield f"data: {json.dumps({'type': 'error', 'step_id': 3, 'message': 'Unable to determine real media duration for uploaded file.'})}\n\n"
                return
            duration_str = whisper_service.format_duration(duration_sec)
            tracker.video_duration_seconds = duration_sec

            word_count = len(transcript.split())
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 3, 'status': 'completed', 'progress': 45, 'message': f'Transcribed {word_count} words'})}\n\n"

            # STEP 4: Token-Aware Smart Chunking
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 4, 'status': 'in_progress', 'progress': 50, 'message': 'Splitting into token-aware semantic windows (~3,500 tokens/chunk)...'})}\n\n"
            from services.groq_service import TokenManager
            chunks_preview = TokenManager.create_token_aware_chunks(transcript, duration_sec)
            total_sections = max(1, len(chunks_preview))
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 4, 'status': 'completed', 'progress': 58, 'message': f'Prepared {total_sections} section(s)'})}\n\n"

            # STEP 5: Generating Summary
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 5, 'status': 'in_progress', 'progress': 60, 'message': f'Processing {total_sections} section(s) with Groq AI...'})}\n\n"
            service = GroqOpenAIService(pool_manager=pool)
            
            progress_queue = asyncio.Queue()
            async def progress_hook(stage: str, curr: int, total: int, msg: str):
                await progress_queue.put((stage, curr, total, msg))

            gen_task = asyncio.create_task(
                service.generate_all_learning_materials(
                    transcript,
                    filename or "Uploaded MP4 Video",
                    video_duration_seconds=duration_sec,
                    on_progress=progress_hook
                )
            )

            idle_ticks = 0
            while not gen_task.done():
                try:
                    stage, curr, total, msg = await asyncio.wait_for(progress_queue.get(), timeout=0.25)
                    idle_ticks = 0
                    if stage == "processing_chunks":
                        pct = int(60 + (curr / total) * 18)
                        yield f"data: {json.dumps({'type': 'progress', 'step_id': 5, 'status': 'in_progress', 'progress': pct, 'message': msg})}\n\n"
                    elif stage in ["section_synthesis", "final_synthesis"]:
                        yield f"data: {json.dumps({'type': 'progress', 'step_id': 5, 'status': 'in_progress', 'progress': 79, 'message': msg})}\n\n"
                    elif stage == "qna_generation":
                        yield f"data: {json.dumps({'type': 'progress', 'step_id': 6, 'status': 'in_progress', 'progress': 84, 'message': msg})}\n\n"
                except asyncio.TimeoutError:
                    idle_ticks += 1
                    if idle_ticks >= 32:
                        idle_ticks = 0
                        yield ": keepalive\n\n"

            llm_output = await gen_task
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 5, 'status': 'completed', 'progress': 80, 'message': 'Executive summary generated'})}\n\n"

            # STEP 6: Creating Questions
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 6, 'status': 'in_progress', 'progress': 82, 'message': 'Generating adaptive multi-level questions...'})}\n\n"
            all_questions = (
                llm_output.get("mcqs", []) +
                llm_output.get("short_answer_questions", []) +
                llm_output.get("long_answer_questions", []) +
                llm_output.get("fill_in_the_blanks", []) +
                llm_output.get("true_false_questions", [])
            )
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 6, 'status': 'completed', 'progress': 90, 'message': f'Generated {len(all_questions)} questions with timestamps'})}\n\n"

            # STEP 7: Creating Flashcards
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 7, 'status': 'in_progress', 'progress': 92, 'message': 'Building active recall flashcards...'})}\n\n"
            flashcards = llm_output.get("flashcards", [])
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 7, 'status': 'completed', 'progress': 95, 'message': f'Created {len(flashcards)} flashcards'})}\n\n"

            # STEP 8: Saving Results
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 8, 'status': 'in_progress', 'progress': 96, 'message': 'Persisting to database & indexing RAG chunks...'})}\n\n"
            video_data = {
                "file_hash": file_hash,
                "title": filename or "Uploaded Video",
                "duration": duration_str,
                "duration_seconds": duration_sec,
                "channel": "Uploaded MP4 File",
                "thumbnail_url": "https://images.unsplash.com/photo-1516321318423-f06f85e504b3?q=80&w=800&auto=format&fit=crop",
                "processing_status": "completed",
                "pipeline_version": "v2_hierarchical"
            }
            saved_video = await db_service.save_complete_video_payload(video_data, transcript, llm_output, effective_user_id)
            chunks = RAGService.chunk_transcript(transcript, duration_sec)
            video_id = saved_video.get("id", "temp_vid")
            await db_service.save_transcript_chunks(video_id, chunks)

            yield f"data: {json.dumps({'type': 'progress', 'step_id': 8, 'status': 'completed', 'progress': 100, 'message': 'Knowledge base indexed'})}\n\n"

            perf_metrics = tracker.finalize("completed")
            tracker.log_summary()

            final_payload = {
                "video": saved_video,
                "summary": {
                    "executive_summary": llm_output.get("executive_summary", ""),
                    "tldr": llm_output.get("tldr", ""),
                    "detailed_notes": llm_output.get("detailed_notes", []),
                    "key_takeaways": llm_output.get("key_takeaways", []),
                    "important_concepts": llm_output.get("important_concepts", []),
                    "chapter_timeline": llm_output.get("chapter_timeline", [])
                },
                "questions": all_questions,
                "flashcards": flashcards,
                "performance": perf_metrics
            }

            yield f"data: {json.dumps({'type': 'complete', 'progress': 100, 'payload': final_payload, 'data': final_payload, 'performance': perf_metrics})}\n\n"

        except Exception as e:
            tracker.finalize("failed", type(e).__name__)
            tracker.log_summary()
            logger.error(f"[FILE STREAM ERROR] {e}")
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            clear_tracker()

    return StreamingResponse(file_event_generator(), media_type="text/event-stream", headers=SSE_HEADERS)

@app.post("/api/process-file", status_code=status.HTTP_200_OK)
async def process_mp4_file(
    file: UploadFile = File(...),
    user_id: Optional[str] = Form(None),
    groq_api_key: Optional[str] = Form(None),
    authorization: Optional[str] = Header(None),
):
    effective_user_id = await resolve_request_user_id(authorization, user_id)
    tmp_path, file_hash, filename = await _save_validated_upload_to_tempfile(file)
    tracker = start_tracker("process_file", (filename or "upload")[:64])
    try:
        tracker.video_ref = f"sha256:{file_hash[:12]}"

        # 1. SMART CACHING CHECK (SHA-256 Hash)
        existing_video = await db_service.get_video_by_file_hash(file_hash)
        if existing_video and existing_video.get("processing_status") == "completed":
            payload = await db_service.fetch_complete_video_payload(existing_video["id"], user_id=effective_user_id)
            if payload and not is_incomplete_payload(payload):
                logger.info(f"[CACHE HIT] Reusing cached MP4 file hash: {file_hash[:12]}...")
                tracker.cache_hit = True
                if effective_user_id:
                    await db_service.create_history_record(effective_user_id, existing_video["id"])
                perf_metrics = tracker.finalize("completed")
                tracker.log_summary()
                payload["performance"] = perf_metrics
                return payload
            else:
                logger.info(f"[FILE CACHE INVALIDATED] Stale payload detected for hash {file_hash[:12]}. Purging...")
                await db_service.delete_video_by_file_hash(file_hash)

        probed_duration_sec = whisper_service.get_media_duration_seconds(tmp_path)
        pool = GroqKeyPoolManager([groq_api_key]) if groq_api_key else groq_key_manager
        try:
            transcript = await whisper_service.transcribe_audio_file(tmp_path, groq_pool=pool)
        except RuntimeError as rte:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(rte),
            )

        if not transcript or not whisper_service.validate_transcript(transcript):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Unable to transcribe uploaded video file: insufficient speech content.",
            )

        whisper_dur = int(whisper_service.last_transcript_metrics.get("audio_duration_s") or 0)
        duration_sec = probed_duration_sec or whisper_dur
        if duration_sec <= 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Unable to determine real media duration for uploaded file.",
            )
        duration_str = whisper_service.format_duration(duration_sec)
        tracker.video_duration_seconds = duration_sec

        service = GroqOpenAIService(pool_manager=pool)
        
        # HIERARCHICAL LLM REQUEST
        llm_output = await service.generate_all_learning_materials(transcript, file.filename or "Uploaded MP4 Video", video_duration_seconds=duration_sec)

        video_data = {
            "file_hash": file_hash,
            "title": file.filename or "Uploaded Video",
            "duration": duration_str,
            "duration_seconds": duration_sec,
            "channel": "Uploaded MP4 File",
            "thumbnail_url": "https://images.unsplash.com/photo-1516321318423-f06f85e504b3?q=80&w=800&auto=format&fit=crop",
            "processing_status": "completed",
            "pipeline_version": "v2_hierarchical"
        }

        # 2. SAVE TO SUPABASE POSTGRESQL DATABASE
        saved_video = await db_service.save_complete_video_payload(video_data, transcript, llm_output, effective_user_id)

        # 3. CHUNK TRANSCRIPT & SAVE FOR RAG
        chunks = RAGService.chunk_transcript(transcript, duration_sec)
        video_id = saved_video.get("id", "temp_vid")
        await db_service.save_transcript_chunks(video_id, chunks)
        perf_metrics = tracker.finalize("completed")
        tracker.log_summary()

        return {
            "video": saved_video,
            "summary": {
                "executive_summary": llm_output.get("executive_summary", ""),
                "tldr": llm_output.get("tldr", ""),
                "detailed_notes": llm_output.get("detailed_notes", []),
                "key_takeaways": llm_output.get("key_takeaways", []),
                "important_concepts": llm_output.get("important_concepts", []),
                "chapter_timeline": llm_output.get("chapter_timeline", [])
            },
            "questions": (
                llm_output.get("mcqs", []) +
                llm_output.get("short_answer_questions", []) +
                llm_output.get("long_answer_questions", []) +
                llm_output.get("fill_in_the_blanks", []) +
                llm_output.get("true_false_questions", [])
            ),
            "flashcards": llm_output.get("flashcards", []),
            "performance": perf_metrics
        }
    except HTTPException as he:
        tracker.finalize("failed", f"HTTP_{he.status_code}")
        tracker.log_summary()
        raise
    except Exception as e:
        tracker.finalize("failed", type(e).__name__)
        tracker.log_summary()
        logger.error(f"Error processing MP4 file upload: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"An error occurred while processing the MP4 video file: {str(e)}"
        )
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        clear_tracker()


async def _prepare_pasted_transcript_inputs(req: ProcessTranscriptRequest) -> Dict[str, Any]:
    normalized_transcript, duration_sec = whisper_service.normalize_pasted_transcript(req.transcript)
    if not normalized_transcript or not whisper_service.validate_transcript(normalized_transcript):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Pasted transcript is too short. Please provide at least 15 words of real transcript content.",
        )

    duration_sec = max(15, int(duration_sec or 30))
    duration_str = whisper_service.format_duration(duration_sec)
    transcript_hash = f"tr_{hashlib.sha256(normalized_transcript.encode('utf-8')).hexdigest()}"

    title = (req.title or "").strip()
    channel = "Pasted Transcript"
    thumbnail_url = "https://images.unsplash.com/photo-1456513080510-7bf3a84b82f8?q=80&w=800&auto=format&fit=crop"
    clean_yt_url = (req.youtube_url or "").strip()
    yt_id = SmartCacheService.extract_youtube_id(clean_yt_url) if clean_yt_url else None

    if yt_id:
        thumbnail_url = f"https://img.youtube.com/vi/{yt_id}/maxresdefault.jpg"
        if not title:
            try:
                meta = await whisper_service.fetch_youtube_metadata(yt_id)
                if meta.get("title") and "YouTube Video (" not in str(meta["title"]):
                    title = str(meta["title"])
                if meta.get("channel"):
                    channel = str(meta["channel"])
            except Exception:
                pass

    if not title:
        title = "Pasted Transcript Study Guide"

    return {
        "transcript": normalized_transcript,
        "duration_sec": duration_sec,
        "duration_str": duration_str,
        "transcript_hash": transcript_hash,
        "title": title,
        "channel": channel,
        "thumbnail_url": thumbnail_url,
        "youtube_url": clean_yt_url or None,
    }


def _build_transcript_video_payload(
    saved_video: Dict[str, Any],
    llm_output: Dict[str, Any],
    perf_metrics: Dict[str, Any],
) -> Dict[str, Any]:
    all_questions = (
        llm_output.get("mcqs", [])
        + llm_output.get("short_answer_questions", [])
        + llm_output.get("long_answer_questions", [])
        + llm_output.get("fill_in_the_blanks", [])
        + llm_output.get("true_false_questions", [])
    )
    return {
        "video": saved_video,
        "summary": {
            "executive_summary": llm_output.get("executive_summary", ""),
            "tldr": llm_output.get("tldr", ""),
            "detailed_notes": llm_output.get("detailed_notes", []),
            "key_takeaways": llm_output.get("key_takeaways", []),
            "important_concepts": llm_output.get("important_concepts", []),
            "chapter_timeline": llm_output.get("chapter_timeline", []),
        },
        "questions": all_questions,
        "flashcards": llm_output.get("flashcards", []),
        "performance": perf_metrics,
    }


@app.post("/api/process-transcript-stream")
async def process_transcript_stream_endpoint(
    req: ProcessTranscriptRequest,
    authorization: Optional[str] = Header(None),
):
    effective_user_id = await resolve_request_user_id(authorization, req.user_id)
    prep = await _prepare_pasted_transcript_inputs(req)

    async def transcript_event_generator():
        tracker = start_tracker("process_transcript_stream", prep["title"][:64])
        try:
            transcript = prep["transcript"]
            duration_sec = prep["duration_sec"]
            duration_str = prep["duration_str"]
            transcript_hash = prep["transcript_hash"]
            tracker.video_ref = f"sha256:{transcript_hash[:12]}"
            tracker.video_duration_seconds = duration_sec
            tracker.transcript_source = "user_pasted_transcript"
            tracker.transcript_word_count = len(transcript.split())
            tracker.transcript_char_count = len(transcript)

            yield f"data: {json.dumps({'type': 'progress', 'step_id': 1, 'status': 'in_progress', 'progress': 10, 'message': 'Checking pasted transcript cache...'})}\n\n"
            existing_video = await db_service.get_video_by_file_hash(transcript_hash)
            if existing_video and existing_video.get("processing_status") == "completed":
                payload = await db_service.fetch_complete_video_payload(existing_video["id"], user_id=effective_user_id)
                if payload and not is_incomplete_payload(payload):
                    tracker.cache_hit = True
                    if effective_user_id:
                        await db_service.create_history_record(effective_user_id, existing_video["id"])
                    for s_id in range(1, 9):
                        yield f"data: {json.dumps({'type': 'progress', 'step_id': s_id, 'status': 'completed', 'progress': int((s_id / 8) * 100), 'message': 'Loaded from cache'})}\n\n"
                    perf_metrics = tracker.finalize("completed")
                    tracker.log_summary()
                    payload["performance"] = perf_metrics
                    yield f"data: {json.dumps({'type': 'complete', 'progress': 100, 'payload': payload, 'data': payload, 'performance': perf_metrics})}\n\n"
                    return
                await db_service.delete_video_by_file_hash(transcript_hash)

            yield f"data: {json.dumps({'type': 'progress', 'step_id': 1, 'status': 'completed', 'progress': 18, 'message': 'Transcript accepted'})}\n\n"
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 2, 'status': 'completed', 'progress': 30, 'message': 'Skipped media download (pasted transcript)'})}\n\n"
            word_count = len(transcript.split())
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 3, 'status': 'completed', 'progress': 45, 'message': f'Normalized {word_count} words'})}\n\n"

            from services.groq_service import TokenManager
            chunks_preview = TokenManager.create_token_aware_chunks(transcript, duration_sec)
            total_sections = max(1, len(chunks_preview))
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 4, 'status': 'completed', 'progress': 58, 'message': f'Prepared {total_sections} section(s)'})}\n\n"

            yield f"data: {json.dumps({'type': 'progress', 'step_id': 5, 'status': 'in_progress', 'progress': 60, 'message': f'Processing {total_sections} section(s) with Groq AI...'})}\n\n"
            pool = GroqKeyPoolManager([req.groq_api_key]) if req.groq_api_key else groq_key_manager
            service = GroqOpenAIService(pool_manager=pool)
            progress_queue: asyncio.Queue = asyncio.Queue()

            async def progress_hook(stage: str, curr: int, total: int, msg: str):
                await progress_queue.put((stage, curr, total, msg))

            gen_task = asyncio.create_task(
                service.generate_all_learning_materials(
                    transcript,
                    prep["title"],
                    video_duration_seconds=duration_sec,
                    on_progress=progress_hook,
                )
            )

            idle_ticks = 0
            while not gen_task.done():
                try:
                    stage, curr, total, msg = await asyncio.wait_for(progress_queue.get(), timeout=0.25)
                    idle_ticks = 0
                    if stage == "processing_chunks":
                        pct = int(60 + (curr / max(1, total)) * 18)
                        yield f"data: {json.dumps({'type': 'progress', 'step_id': 5, 'status': 'in_progress', 'progress': pct, 'message': msg})}\n\n"
                    elif stage in ("section_synthesis", "final_synthesis"):
                        yield f"data: {json.dumps({'type': 'progress', 'step_id': 5, 'status': 'in_progress', 'progress': 79, 'message': msg})}\n\n"
                    elif stage == "qna_generation":
                        yield f"data: {json.dumps({'type': 'progress', 'step_id': 6, 'status': 'in_progress', 'progress': 84, 'message': msg})}\n\n"
                except asyncio.TimeoutError:
                    idle_ticks += 1
                    if idle_ticks >= 32:
                        idle_ticks = 0
                        yield ": keepalive\n\n"

            llm_output = await gen_task
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 5, 'status': 'completed', 'progress': 80, 'message': 'Executive summary generated'})}\n\n"

            all_questions = (
                llm_output.get("mcqs", [])
                + llm_output.get("short_answer_questions", [])
                + llm_output.get("long_answer_questions", [])
                + llm_output.get("fill_in_the_blanks", [])
                + llm_output.get("true_false_questions", [])
            )
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 6, 'status': 'completed', 'progress': 90, 'message': f'Generated {len(all_questions)} questions'})}\n\n"
            flashcards = llm_output.get("flashcards", [])
            yield f"data: {json.dumps({'type': 'progress', 'step_id': 7, 'status': 'completed', 'progress': 95, 'message': f'Created {len(flashcards)} flashcards'})}\n\n"

            yield f"data: {json.dumps({'type': 'progress', 'step_id': 8, 'status': 'in_progress', 'progress': 96, 'message': 'Persisting to database & indexing RAG chunks...'})}\n\n"
            video_data = {
                "file_hash": transcript_hash,
                "title": prep["title"],
                "youtube_url": prep["youtube_url"],
                "duration": duration_str,
                "duration_seconds": duration_sec,
                "channel": prep["channel"],
                "thumbnail_url": prep["thumbnail_url"],
                "processing_status": "completed",
                "pipeline_version": PIPELINE_VERSION,
            }
            saved_video = await db_service.save_complete_video_payload(video_data, transcript, llm_output, effective_user_id)
            chunks = RAGService.chunk_transcript(transcript, duration_sec)
            video_id = saved_video.get("id", "temp_vid")
            await db_service.save_transcript_chunks(video_id, chunks)

            yield f"data: {json.dumps({'type': 'progress', 'step_id': 8, 'status': 'completed', 'progress': 100, 'message': 'Knowledge base indexed'})}\n\n"
            perf_metrics = tracker.finalize("completed")
            tracker.log_summary()
            final_payload = _build_transcript_video_payload(saved_video, llm_output, perf_metrics)
            yield f"data: {json.dumps({'type': 'complete', 'progress': 100, 'payload': final_payload, 'data': final_payload, 'performance': perf_metrics})}\n\n"
        except Exception as e:
            tracker.finalize("failed", type(e).__name__)
            tracker.log_summary()
            logger.error(f"[TRANSCRIPT STREAM ERROR] {e}")
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"
        finally:
            clear_tracker()

    return StreamingResponse(transcript_event_generator(), media_type="text/event-stream", headers=SSE_HEADERS)


@app.post("/api/process-transcript", status_code=status.HTTP_200_OK)
async def process_transcript_endpoint(
    req: ProcessTranscriptRequest,
    authorization: Optional[str] = Header(None),
):
    effective_user_id = await resolve_request_user_id(authorization, req.user_id)
    prep = await _prepare_pasted_transcript_inputs(req)
    tracker = start_tracker("process_transcript", prep["title"][:64])
    try:
        transcript = prep["transcript"]
        duration_sec = prep["duration_sec"]
        transcript_hash = prep["transcript_hash"]
        tracker.video_ref = f"sha256:{transcript_hash[:12]}"
        tracker.video_duration_seconds = duration_sec
        tracker.transcript_source = "user_pasted_transcript"

        existing_video = await db_service.get_video_by_file_hash(transcript_hash)
        if existing_video and existing_video.get("processing_status") == "completed":
            payload = await db_service.fetch_complete_video_payload(existing_video["id"], user_id=effective_user_id)
            if payload and not is_incomplete_payload(payload):
                tracker.cache_hit = True
                if effective_user_id:
                    await db_service.create_history_record(effective_user_id, existing_video["id"])
                perf_metrics = tracker.finalize("completed")
                tracker.log_summary()
                payload["performance"] = perf_metrics
                return payload
            await db_service.delete_video_by_file_hash(transcript_hash)

        pool = GroqKeyPoolManager([req.groq_api_key]) if req.groq_api_key else groq_key_manager
        service = GroqOpenAIService(pool_manager=pool)
        llm_output = await service.generate_all_learning_materials(
            transcript, prep["title"], video_duration_seconds=duration_sec
        )

        video_data = {
            "file_hash": transcript_hash,
            "title": prep["title"],
            "youtube_url": prep["youtube_url"],
            "duration": prep["duration_str"],
            "duration_seconds": duration_sec,
            "channel": prep["channel"],
            "thumbnail_url": prep["thumbnail_url"],
            "processing_status": "completed",
            "pipeline_version": PIPELINE_VERSION,
        }
        saved_video = await db_service.save_complete_video_payload(video_data, transcript, llm_output, effective_user_id)
        chunks = RAGService.chunk_transcript(transcript, duration_sec)
        await db_service.save_transcript_chunks(saved_video.get("id", "temp_vid"), chunks)

        perf_metrics = tracker.finalize("completed")
        tracker.log_summary()
        return _build_transcript_video_payload(saved_video, llm_output, perf_metrics)
    except HTTPException as he:
        tracker.finalize("failed", f"HTTP_{he.status_code}")
        tracker.log_summary()
        raise
    except Exception as e:
        tracker.finalize("failed", type(e).__name__)
        tracker.log_summary()
        logger.error(f"Error processing pasted transcript: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"An error occurred while processing the pasted transcript: {str(e)}",
        )
    finally:
        clear_tracker()

@app.post("/api/quiz-attempt", status_code=status.HTTP_200_OK)
async def record_quiz_attempt(
    req: QuizAttemptRequest,
    authorization: Optional[str] = Header(None),
):
    effective_user_id = await resolve_request_user_id(authorization, req.user_id)
    if not effective_user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication or valid user_id is required to save quiz attempts.",
        )
    attempt_payload = {
        "video_id": req.video_id,
        "user_id": effective_user_id,
        "score": req.score,
        "total_questions": req.total_questions,
        "accuracy": req.accuracy,
        "difficulty": req.difficulty,
        "answers_json": req.answers_json
    }
    result = await db_service.save_quiz_attempt(attempt_payload)
    return {"status": "success" if result else "error", "attempt": result}

@app.get("/api/quiz-attempts/{video_id}", status_code=status.HTTP_200_OK)
async def get_quiz_attempts(
    video_id: str,
    user_id: Optional[str] = None,
    authorization: Optional[str] = Header(None),
):
    effective_user_id = await resolve_request_user_id(authorization, user_id)
    if not effective_user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication or valid user_id is required to read quiz attempts.",
        )
    attempts = await db_service.get_quiz_attempts(video_id, effective_user_id)
    return {"attempts": attempts}

@app.post("/api/chat-with-video", status_code=status.HTTP_200_OK)
async def chat_with_video(
    req: RAGChatRequest,
    authorization: Optional[str] = Header(None),
):
    if not req.query or not req.query.strip():
        raise HTTPException(status_code=400, detail="Query string is required.")

    effective_user_id = await resolve_request_user_id(authorization, req.user_id)

    # 1. Fetch video_chunks or transcript_chunks, full transcript & video metadata from database
    video_record = await db_service.get_video_record(req.video_id) or {}
    full_transcript = await db_service.get_video_transcript(req.video_id)
    raw_v_chunks = await db_service.get_video_chunks(req.video_id)
    
    # Real duration seconds (never hardcode 765)
    dur_sec = int(video_record.get("duration_seconds") or 0)
    chunks = []
    
    if raw_v_chunks:
        for c in raw_v_chunks:
            chunk_content = c.get("transcript") or c.get("chunk_summary") or ""
            chunks.append({
                "sequence_number": c.get("sequence_number", 0),
                "chunk_index": c.get("sequence_number", 0),
                "start_seconds": c.get("start_seconds", 0),
                "end_seconds": c.get("end_seconds", 0),
                "start_time": c.get("start_time", "00:00"),
                "end_time": c.get("end_time", "00:00"),
                "content": chunk_content,
                "keywords": [re.sub(r'[^\w]', '', w).lower() for w in chunk_content.split() if len(w) > 3][:20]
            })
    else:
        chunks = await db_service.get_transcript_chunks(req.video_id)
    
    if not chunks:
        if full_transcript and len(full_transcript.strip()) > 50:
            chunks = RAGService.chunk_transcript(full_transcript, dur_sec)
        elif req.context_hint and len(req.context_hint.strip()) > 50:
            chunks = RAGService.chunk_transcript(req.context_hint, dur_sec)
        else:
            payload = await db_service.fetch_complete_video_payload(req.video_id, user_id=effective_user_id)
            if payload and payload.get("summary"):
                s = payload["summary"]
                notes_str = " ".join(s.get("detailed_notes", []))
                takeaways_str = " ".join(s.get("key_takeaways", []))
                concepts_str = " ".join([f"{c.get('term')}: {c.get('definition')}" for c in s.get("important_concepts", [])])
                full_context = f"{s.get('executive_summary', '')} {s.get('tldr', '')} {notes_str} {takeaways_str} {concepts_str}"
                chunks = RAGService.chunk_transcript(full_context, dur_sec)
            else:
                return {
                    "answer": "I don't have an indexed transcript or summary for this video yet, so I cannot answer without inventing details. Please process the video first.",
                    "sources": [],
                    "debug_info": {"intent": "missing_context", "chunks_found": 0},
                }

    # Save user question to chat history strictly for authenticated/scoped user
    if effective_user_id:
        try:
            await db_service.save_chat_message(req.video_id, "user", req.query, effective_user_id)
        except Exception as e:
            logger.warning(f"Error saving user message to history: {e}")

    # 2. Perform Hybrid Temporal + Semantic RAG query
    rag_result = await RAGService.answer_question(
        query=req.query,
        video_title=video_record.get("title") or req.video_title or "Educational Video",
        chunks=chunks,
        pool_manager=groq_key_manager,
        full_transcript=full_transcript,
        video_metadata=video_record
    )

    # Save assistant response to chat history strictly for authenticated/scoped user
    if effective_user_id:
        try:
            await db_service.save_chat_message(
                req.video_id,
                "assistant",
                rag_result.get("answer", ""),
                effective_user_id,
                rag_result.get("sources", [])
            )
        except Exception as e:
            logger.warning(f"Error saving assistant message to history: {e}")

    return rag_result

@app.get("/api/chat-history/{video_id}", status_code=status.HTTP_200_OK)
async def get_chat_history(
    video_id: str,
    user_id: Optional[str] = None,
    authorization: Optional[str] = Header(None),
):
    effective_user_id = await resolve_request_user_id(authorization, user_id)
    if not effective_user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication or valid user_id is required to read chat history.",
        )
    history = await db_service.get_chat_history(video_id, effective_user_id)
    return {"history": history}

@app.post("/api/translate", status_code=status.HTTP_200_OK)
@app.post("/api/translate-summary", status_code=status.HTTP_200_OK)
async def translate_summary_endpoint(req: TranslationRequest):
    if req.target_language == "en":
        return {"summary": req.summary_data, "cached": True}

    # 1. Check DB Cache
    cached = await db_service.get_translation(req.video_id, req.target_language)
    if cached:
        logger.info(f"[TRANSLATION CACHE HIT] Language: {req.target_language}")
        return {"summary": cached, "cached": True}

    # 2. Translate via LLM
    translated = await TranslationService.translate_summary(
        req.summary_data,
        req.target_language,
        groq_key_manager
    )

    # 3. Cache result ONLY if translation actually succeeded
    did_translate = translated is not req.summary_data and translated != req.summary_data
    if did_translate:
        await db_service.save_translation(req.video_id, req.target_language, translated)

    return {"summary": translated, "cached": False, "translated": did_translate}

@app.get("/api/video-status/{video_id}", status_code=status.HTTP_200_OK)
async def check_video_status(
    video_id: str,
    user_id: Optional[str] = None,
    authorization: Optional[str] = Header(None),
):
    effective_user_id = await resolve_request_user_id(authorization, user_id)
    active_job = await job_manager.get_job_by_video_id(video_id)
    if not active_job:
        active_job = await job_manager.get_job(f"yt:{video_id}")
    if active_job:
        return {
            "video_id": active_job.video_id or video_id,
            "status": active_job.status,
            "stage": active_job.stage,
            "completed_chunks": active_job.completed_chunks,
            "total_chunks": active_job.total_chunks,
            "message": active_job.message,
        }

    resolved_id = video_id
    payload = await db_service.fetch_complete_video_payload(resolved_id, user_id=effective_user_id)
    if not payload:
        by_yt = await db_service.get_video_by_youtube_id(video_id)
        if by_yt and by_yt.get("id"):
            resolved_id = by_yt["id"]
            payload = await db_service.fetch_complete_video_payload(resolved_id, user_id=effective_user_id)

    if payload and payload.get("video"):
        proc_status = payload["video"].get("processing_status", "completed")
        if proc_status == "completed":
            if effective_user_id:
                await db_service.create_history_record(effective_user_id, resolved_id)
            return {
                "video_id": resolved_id,
                "status": "completed",
                "payload": payload,
            }
        v_chunks = await db_service.get_video_chunks(resolved_id)
        done_chunks = sum(1 for c in v_chunks if c.get("processing_status") == "completed")
        return {
            "video_id": resolved_id,
            "status": proc_status,
            "completed_chunks": done_chunks,
            "total_chunks": len(v_chunks),
        }

    recent = await job_manager.get_recent_terminal(f"yt:{video_id}") or await job_manager.get_recent_terminal(video_id)
    if recent:
        return {
            "video_id": recent.get("video_id") or video_id,
            "status": recent.get("status", "failed"),
            "stage": recent.get("stage", "failed"),
            "error": recent.get("error"),
            "message": recent.get("message"),
        }
    return {"video_id": video_id, "status": "processing"}

@app.get("/api/videos", status_code=status.HTTP_200_OK)
@app.get("/api/history", status_code=status.HTTP_200_OK)
async def get_all_videos_endpoint(
    user_id: Optional[str] = None,
    authorization: Optional[str] = Header(None),
):
    """Returns completed video summaries belonging strictly to the authenticated/requested user."""
    effective_user_id = await resolve_request_user_id(authorization, user_id)
    if not effective_user_id:
        return {"videos": []}
    videos = await db_service.fetch_all_videos(effective_user_id)
    return {"videos": videos}

@app.delete("/api/videos/{video_id}", status_code=status.HTTP_200_OK)
async def delete_video_endpoint(
    video_id: str,
    user_id: Optional[str] = None,
    authorization: Optional[str] = Header(None),
):
    """Deletes a video from the requesting user's history/data after verifying ownership."""
    effective_user_id = await resolve_request_user_id(authorization, user_id)
    if not effective_user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication or valid user_id is required to delete a video from history.",
        )
    res = await db_service.delete_video_for_user(video_id, effective_user_id)
    if not res.get("deleted"):
        if res.get("reason") == "not_found_or_forbidden":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Video not found in your history or access forbidden.",
            )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to delete video: {res.get('reason')}",
        )
    return {"status": "success", "message": f"Video {video_id} removed from your history."}

@app.post("/api/save-note", status_code=status.HTTP_200_OK)
async def save_note_endpoint(
    req: SaveNoteRequest,
    authorization: Optional[str] = Header(None),
):
    """Saves user personal study notes for a video into Supabase strictly scoped to user_id."""
    effective_user_id = await resolve_request_user_id(authorization, req.user_id)
    if not effective_user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication or valid user_id is required to save notes.",
        )
    success = await db_service.save_user_note(req.video_id, req.content, effective_user_id)
    return {"status": "success" if success else "error"}

@app.get("/api/cron/keepalive", status_code=status.HTTP_200_OK)
@app.get("/api/health", status_code=status.HTTP_200_OK)
async def keepalive_cron_endpoint(authorization: Optional[str] = Header(None)):
    """Keepalive ping endpoint for Vercel / external cron to keep Supabase & Render active."""
    cron_secret = os.environ.get("CRON_SECRET")
    if cron_secret and authorization != f"Bearer {cron_secret}":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: Invalid or missing CRON_SECRET header"
        )

    db_connected = False
    try:
        client = db_service._get_client()
        if client:
            client.table("videos").select("id").limit(1).execute()
            db_connected = True
    except Exception as e:
        logger.warning(f"Keepalive database check error: {e}")

    return {
        "status": "ok",
        "service": "ReadInstead Backend API",
        "database_connected": db_connected,
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat()
    }

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)

