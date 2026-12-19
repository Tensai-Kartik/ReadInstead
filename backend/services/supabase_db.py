import os
import time
import uuid
import logging
from typing import Optional, Dict, Any, List
from dotenv import load_dotenv

from services.perf_logger import get_current_tracker

# Configure robust logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("ReadInstead.SupabaseDB")

load_dotenv()

def normalize_user_id(user_id: Optional[str]) -> Optional[str]:
    """
    Normalizes an explicit user_id into canonical UUID string format.
    Returns None when user_id is missing/blank so unauthenticated callers
    never collapse onto a shared default user UUID.
    """
    if user_id is None:
        return None
    raw = str(user_id).strip()
    if not raw or raw.lower() in ("none", "null", "undefined"):
        return None
    try:
        return str(uuid.UUID(raw))
    except ValueError:
        return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"readinstead-user:{raw}"))


def _clean_user_id(user_id: Optional[str]) -> Optional[str]:
    return normalize_user_id(user_id)


def sanitize_uuid(val: Optional[str]) -> Optional[str]:
    return normalize_user_id(val)

class SupabaseDatabaseService:
    """
    Production-grade database service for ReadInstead.
    Handles normalized PostgreSQL table persistence, SHA-256 / YouTube ID deduplication,
    user history mapping, and resilient fallback handling.
    """
    def __init__(self):
        self.url = os.environ.get("SUPABASE_URL", "").strip()
        self.key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", os.environ.get("SUPABASE_ANON_KEY", "")).strip()
        self.db_url = os.environ.get("DATABASE_URL", "").strip()
        self._client = None

    def _get_client(self):
        if self._client is None and self.url and self.key:
            try:
                from supabase import create_client
                self._client = create_client(self.url, self.key)
                logger.info("Successfully connected to Supabase REST client.")
            except Exception as e:
                logger.error(f"Failed to initialize Supabase client: {e}")
                self._client = None
        return self._client

    async def verify_jwt_user(self, token: str) -> Optional[str]:
        """Verifies a Supabase Bearer JWT off the event loop and returns the authenticated user's UUID."""
        client = self._get_client()
        if not client or not token:
            return None
        try:
            import asyncio
            user_resp = await asyncio.to_thread(client.auth.get_user, token)
            user_obj = getattr(user_resp, "user", None)
            uid = getattr(user_obj, "id", None) if user_obj else None
            return normalize_user_id(uid)
        except Exception as e:
            logger.warning(f"JWT verification failed: {type(e).__name__}")
            return None

    async def _ensure_user_exists(self, client, user_id: str) -> bool:
        """
        Verifies whether user_id exists in profiles / auth.users before FK-dependent writes.
        Never raises so callers can handle FK constraints gracefully.
        """
        if not client or not user_id:
            return False
        try:
            prof = client.table("profiles").select("id").eq("id", user_id).limit(1).execute()
            if prof.data and len(prof.data) > 0:
                return True
        except Exception:
            pass
        try:
            admin = getattr(client.auth, "admin", None)
            if admin and hasattr(admin, "get_user_by_id"):
                resp = admin.get_user_by_id(user_id)
                if getattr(resp, "user", None):
                    return True
        except Exception:
            pass
        return False

    async def get_video_by_youtube_id(self, youtube_id: str) -> Optional[Dict[str, Any]]:
        """Queries videos table for existing YouTube ID cache hit."""
        if not youtube_id:
            return None
        client = self._get_client()
        if not client:
            return None
        t0 = time.perf_counter()
        tracker = get_current_tracker()
        try:
            res = client.table("videos").select("*").eq("youtube_id", youtube_id).execute()
            if res.data and len(res.data) > 0:
                logger.info(f"[CACHE HIT] Found YouTube video ID: {youtube_id}")
                return res.data[0]
        except Exception as e:
            logger.warning(f"Error querying YouTube ID cache: {e}")
        finally:
            if tracker:
                tracker.db_cache_lookup_time_s += time.perf_counter() - t0
        return None

    async def delete_video_by_youtube_id(self, youtube_id: str):
        """Purges video and associated child tables from Supabase PostgreSQL database."""
        if not youtube_id:
            return
        client = self._get_client()
        if not client:
            return
        try:
            res = client.table("videos").select("id").eq("youtube_id", youtube_id).execute()
            if res.data:
                for row in res.data:
                    vid = row["id"]
                    try:
                        client.table("summaries").delete().eq("video_id", vid).execute()
                        client.table("questions").delete().eq("video_id", vid).execute()
                        client.table("flashcards").delete().eq("video_id", vid).execute()
                        client.table("transcripts").delete().eq("video_id", vid).execute()
                        client.table("transcript_chunks").delete().eq("video_id", vid).execute()
                        client.table("video_chunks").delete().eq("video_id", vid).execute()
                    except Exception as del_err:
                        logger.warning(f"Error purging child tables for video {vid}: {del_err}")
                client.table("videos").delete().eq("youtube_id", youtube_id).execute()
                logger.info(f"Purged stale video records for YouTube ID: {youtube_id}")
        except Exception as e:
            logger.warning(f"Error purging video record for YouTube ID {youtube_id}: {e}")

    async def get_video_by_file_hash(self, file_hash: str) -> Optional[Dict[str, Any]]:
        """Queries videos table for existing SHA-256 file hash cache hit."""
        if not file_hash:
            return None
        client = self._get_client()
        if not client:
            return None
        t0 = time.perf_counter()
        tracker = get_current_tracker()
        try:
            res = client.table("videos").select("*").eq("file_hash", file_hash).execute()
            if res.data and len(res.data) > 0:
                logger.info(f"[CACHE HIT] Found SHA-256 file hash: {file_hash}")
                return res.data[0]
        except Exception as e:
            logger.warning(f"Error querying SHA-256 file hash cache: {e}")
        finally:
            if tracker:
                tracker.db_cache_lookup_time_s += time.perf_counter() - t0
        return None

    async def delete_video_by_file_hash(self, file_hash: str):
        """Purges stale video records matching a SHA-256 file hash before re-insert."""
        if not file_hash:
            return
        client = self._get_client()
        if not client:
            return
        try:
            res = client.table("videos").select("id").eq("file_hash", file_hash).execute()
            if res.data:
                for row in res.data:
                    await self.delete_video(row["id"])
                logger.info(f"Purged stale video records for file_hash: {file_hash[:12]}...")
        except Exception as e:
            logger.warning(f"Error purging video record for file_hash: {e}")

    async def upsert_processing_video_placeholder(
        self,
        video_data: Dict[str, Any],
        transcript_text: str,
    ) -> Dict[str, Any]:
        """
        Creates or reuses a 'processing' video row + transcript record so chunk checkpoints
        can be persisted incrementally during long-video processing.
        """
        client = self._get_client()
        if not client:
            return video_data
        try:
            yt_id = video_data.get("youtube_id")
            f_hash = video_data.get("file_hash")
            existing = None
            if yt_id:
                existing = await self.get_video_by_youtube_id(yt_id)
            elif f_hash:
                existing = await self.get_video_by_file_hash(f_hash)

            if existing and existing.get("id"):
                vid = existing["id"]
                try:
                    client.table("videos").update({
                        "title": video_data.get("title", existing.get("title", "Educational Content")),
                        "duration": video_data.get("duration") or existing.get("duration") or "00:00",
                        "duration_seconds": int(video_data.get("duration_seconds") or existing.get("duration_seconds") or 0),
                        "channel": video_data.get("channel") or existing.get("channel", "Educational Channel"),
                        "thumbnail_url": video_data.get("thumbnail_url") or existing.get("thumbnail_url", ""),
                        "processing_status": "processing",
                        "pipeline_version": "v2_hierarchical",
                    }).eq("id", vid).execute()
                except Exception as ue:
                    logger.warning(f"Video placeholder update note: {ue}")
                try:
                    client.table("transcripts").upsert({
                        "video_id": vid,
                        "raw_text": transcript_text or "",
                        "clean_text": transcript_text or "",
                    }, on_conflict="video_id").execute()
                except Exception as te:
                    logger.warning(f"Transcript placeholder upsert note: {te}")
                existing["processing_status"] = "processing"
                return existing

            video_payload = {
                "youtube_id": yt_id,
                "file_hash": f_hash,
                "title": video_data.get("title", "Educational Content"),
                "youtube_url": video_data.get("youtube_url", ""),
                "duration": video_data.get("duration") or "00:00",
                "duration_seconds": int(video_data.get("duration_seconds") or 0),
                "channel": video_data.get("channel", "Educational Channel"),
                "thumbnail_url": video_data.get("thumbnail_url", ""),
                "processing_status": "processing",
                "pipeline_version": "v2_hierarchical",
            }
            ins = client.table("videos").insert(video_payload).execute()
            rec = ins.data[0] if ins.data else video_payload
            vid = rec.get("id")
            if vid:
                try:
                    client.table("transcripts").upsert({
                        "video_id": vid,
                        "raw_text": transcript_text or "",
                        "clean_text": transcript_text or "",
                    }, on_conflict="video_id").execute()
                except Exception as te:
                    logger.warning(f"Transcript insert note: {te}")
            return rec
        except Exception as e:
            logger.warning(f"Failed to upsert processing placeholder: {e}")
            return video_data

    async def update_video_status(self, video_id: Optional[str], status_str: str) -> None:
        client = self._get_client()
        if not client or not video_id:
            return
        try:
            client.table("videos").update({"processing_status": status_str}).eq("id", video_id).execute()
        except Exception as e:
            logger.warning(f"Error updating video {video_id} status to {status_str}: {e}")

    async def save_single_video_chunk(self, video_id: Optional[str], chunk: Dict[str, Any]) -> None:
        if not video_id or not chunk:
            return
        await self.save_video_chunks(video_id, [chunk])

    async def finalize_video_payload(
        self,
        video_id: Optional[str],
        video_data: Dict[str, Any],
        transcript_text: str,
        llm_output: Dict[str, Any],
        user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Finalizes an in-progress checkpointed video (or falls back to save_complete_video_payload
        if no placeholder video_id was created).
        """
        client = self._get_client()
        if not client or not video_id:
            return await self.save_complete_video_payload(video_data, transcript_text, llm_output, user_id)

        t0 = time.perf_counter()
        tracker = get_current_tracker()
        try:
            # Update video metadata & mark completed
            client.table("videos").update({
                "title": video_data.get("title", "Educational Content"),
                "youtube_url": video_data.get("youtube_url", ""),
                "duration": video_data.get("duration") or "00:00",
                "duration_seconds": int(video_data.get("duration_seconds") or 0),
                "channel": video_data.get("channel", "Educational Channel"),
                "thumbnail_url": video_data.get("thumbnail_url", ""),
                "processing_status": "completed",
                "pipeline_version": "v2_hierarchical",
            }).eq("id", video_id).execute()

            # Replace summaries/questions/flashcards cleanly for idempotency
            for tbl in ("summaries", "questions", "flashcards"):
                try:
                    client.table(tbl).delete().eq("video_id", video_id).execute()
                except Exception:
                    pass

            client.table("summaries").insert({
                "video_id": video_id,
                "executive_summary": llm_output.get("executive_summary", "Summary content."),
                "tldr": llm_output.get("tldr", "TL;DR summary."),
                "detailed_notes": llm_output.get("detailed_notes", []),
                "key_takeaways": llm_output.get("key_takeaways", []),
                "important_concepts": llm_output.get("important_concepts", []),
                "chapter_timeline": llm_output.get("chapter_timeline", [])
            }).execute()

            all_questions = []
            for qtype, qlist in [
                ("MCQs", llm_output.get("mcqs", [])),
                ("Short Answer", llm_output.get("short_answer_questions", [])),
                ("Long Answer", llm_output.get("long_answer_questions", [])),
                ("Fill in the Blanks", llm_output.get("fill_in_the_blanks", [])),
                ("True False", llm_output.get("true_false_questions", []))
            ]:
                for q in qlist:
                    all_questions.append({
                        "video_id": video_id,
                        "question_text": q.get("question_text", "Question?"),
                        "question_type": q.get("question_type", qtype),
                        "difficulty": q.get("difficulty", "Easy"),
                        "options": q.get("options"),
                        "correct_answer": q.get("correct_answer", ""),
                        "explanation": q.get("explanation", ""),
                        "start_seconds": q.get("start_seconds", 0),
                        "end_seconds": q.get("end_seconds", 0),
                        "timestamp": q.get("timestamp", "00:00"),
                        "chunk_id": q.get("chunk_id")
                    })
            if all_questions:
                client.table("questions").insert(all_questions).execute()

            flashcards = []
            for fc in llm_output.get("flashcards", []):
                flashcards.append({
                    "video_id": video_id,
                    "front": fc.get("front", "Front prompt?"),
                    "back": fc.get("back", "Back answer."),
                    "mastery_level": fc.get("mastery_level", "new"),
                    "start_seconds": fc.get("start_seconds", 0),
                    "end_seconds": fc.get("end_seconds", 0),
                    "timestamp": fc.get("timestamp", "00:00"),
                    "chunk_id": fc.get("chunk_id")
                })
            if flashcards:
                client.table("flashcards").insert(flashcards).execute()

            chunks_data = llm_output.get("video_chunks_data")
            if chunks_data and isinstance(chunks_data, list):
                await self.save_video_chunks(video_id, chunks_data)

            if user_id:
                await self.create_history_record(user_id, video_id)

            rec_res = client.table("videos").select("*").eq("id", video_id).limit(1).execute()
            return rec_res.data[0] if rec_res.data else {**video_data, "id": video_id, "processing_status": "completed"}
        except Exception as e:
            logger.error(f"Error finalizing video payload {video_id}: {e}")
            return await self.save_complete_video_payload(video_data, transcript_text, llm_output, user_id)
        finally:
            if tracker:
                tracker.db_write_time_s += time.perf_counter() - t0

    async def save_complete_video_payload(
        self,
        video_data: Dict[str, Any],
        transcript_text: str,
        llm_output: Dict[str, Any],
        user_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Atomically persists newly processed video, transcript, summary, Q&As, 
        and flashcards into normalized Supabase tables.
        """
        client = self._get_client()
        if not client:
            logger.warning("Supabase client unconfigured. Returning raw in-memory video payload.")
            return video_data

        t0 = time.perf_counter()
        tracker = get_current_tracker()
        try:
            # First purge existing video with same youtube_id or file_hash if present
            yt_id = video_data.get("youtube_id")
            f_hash = video_data.get("file_hash")
            if yt_id:
                await self.delete_video_by_youtube_id(yt_id)
            elif f_hash:
                await self.delete_video_by_file_hash(f_hash)

            # 1. Insert Video record
            video_payload = {
                "youtube_id": video_data.get("youtube_id"),
                "file_hash": video_data.get("file_hash"),
                "title": video_data.get("title", "Educational Content"),
                "youtube_url": video_data.get("youtube_url", ""),
                "duration": video_data.get("duration") or "00:00",
                "duration_seconds": int(video_data.get("duration_seconds") or 0),
                "channel": video_data.get("channel", "Educational Channel"),
                "thumbnail_url": video_data.get("thumbnail_url", ""),
                "processing_status": "completed",
                "pipeline_version": "v2_hierarchical"
            }
            video_insert = client.table("videos").insert(video_payload).execute()

            video_record = video_insert.data[0] if video_insert.data else video_data
            video_id = video_record.get("id")

            if video_id:
                # 2. Insert Transcript
                try:
                    client.table("transcripts").insert({
                        "video_id": video_id,
                        "raw_text": transcript_text or "Transcript text.",
                        "clean_text": transcript_text or "Clean transcript text."
                    }).execute()
                except Exception as te:
                    logger.warning(f"Transcript insertion note: {te}")

                # 3. Insert Summary
                try:
                    client.table("summaries").insert({
                        "video_id": video_id,
                        "executive_summary": llm_output.get("executive_summary", "Summary content."),
                        "tldr": llm_output.get("tldr", "TL;DR summary."),
                        "detailed_notes": llm_output.get("detailed_notes", []),
                        "key_takeaways": llm_output.get("key_takeaways", []),
                        "important_concepts": llm_output.get("important_concepts", []),
                        "chapter_timeline": llm_output.get("chapter_timeline", [])
                    }).execute()
                except Exception as se:
                    logger.error(f"Failed to insert summary: {se}")

                # 4. Insert Questions (MCQs, Short Answer, Long Answer, Fill Blanks, True/False) with timestamps
                try:
                    all_questions = []
                    for qtype, qlist in [
                        ("MCQs", llm_output.get("mcqs", [])),
                        ("Short Answer", llm_output.get("short_answer_questions", [])),
                        ("Long Answer", llm_output.get("long_answer_questions", [])),
                        ("Fill in the Blanks", llm_output.get("fill_in_the_blanks", [])),
                        ("True False", llm_output.get("true_false_questions", []))
                    ]:
                        for q in qlist:
                            all_questions.append({
                                "video_id": video_id,
                                "question_text": q.get("question_text", "Question?"),
                                "question_type": q.get("question_type", qtype),
                                "difficulty": q.get("difficulty", "Easy"),
                                "options": q.get("options"),
                                "correct_answer": q.get("correct_answer", ""),
                                "explanation": q.get("explanation", ""),
                                "start_seconds": q.get("start_seconds", 0),
                                "end_seconds": q.get("end_seconds", 0),
                                "timestamp": q.get("timestamp", "00:00"),
                                "chunk_id": q.get("chunk_id")
                            })

                    if all_questions:
                        client.table("questions").insert(all_questions).execute()
                except Exception as qe:
                    logger.error(f"Failed to insert questions: {qe}")

                # 5. Insert Flashcards with timestamps
                try:
                    flashcards = []
                    for fc in llm_output.get("flashcards", []):
                        flashcards.append({
                            "video_id": video_id,
                            "front": fc.get("front", "Front prompt?"),
                            "back": fc.get("back", "Back answer."),
                            "mastery_level": fc.get("mastery_level", "new"),
                            "start_seconds": fc.get("start_seconds", 0),
                            "end_seconds": fc.get("end_seconds", 0),
                            "timestamp": fc.get("timestamp", "00:00"),
                            "chunk_id": fc.get("chunk_id")
                        })
                    if flashcards:
                        client.table("flashcards").insert(flashcards).execute()
                except Exception as fe:
                    logger.error(f"Failed to insert flashcards: {fe}")

                # 6. Insert video_chunks if generated
                chunks_data = llm_output.get("video_chunks_data")
                if chunks_data and isinstance(chunks_data, list):
                    await self.save_video_chunks(video_id, chunks_data)

                # 7. Map User History
                if user_id:
                    await self.create_history_record(user_id, video_id)

            logger.info(f"Successfully saved video payload for video_id: {video_id}")
            return video_record

        except Exception as e:
            logger.error(f"Critical error saving complete payload to Supabase: {e}")
            return video_data
        finally:
            if tracker:
                tracker.db_write_time_s += time.perf_counter() - t0

    @staticmethod
    def _assemble_video_payload(
        video: Dict[str, Any],
        summary_data: Dict[str, Any],
        questions_data: List[Dict[str, Any]],
        flashcards_data: List[Dict[str, Any]],
        personal_note: str = "",
        completion_percentage: int = 10,
    ) -> Dict[str, Any]:
        """Formats raw DB video, summary, Q&A, flashcards, and user note rows into the API response shape."""
        video_id = video.get("id", "")
        created_at_raw = video.get("created_at")
        processed_at = "Recent"
        if created_at_raw:
            try:
                from datetime import datetime
                dt = datetime.fromisoformat(created_at_raw.replace("Z", "+00:00"))
                processed_at = dt.strftime("%d %b %Y")
            except Exception:
                processed_at = "Recent"

        dur_sec = int(video.get("duration_seconds") or 0)
        dur_str = video.get("duration") or "00:00"
        if dur_sec > 0 and (not dur_str or dur_str == "00:00"):
            m, s = divmod(dur_sec, 60)
            h, m = divmod(m, 60)
            dur_str = f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"
            video["duration"] = dur_str

        summary_content = {
            "executive_summary": summary_data.get("executive_summary", ""),
            "tldr": summary_data.get("tldr", ""),
            "detailed_notes": summary_data.get("detailed_notes", []),
            "key_takeaways": summary_data.get("key_takeaways", []),
            "important_concepts": summary_data.get("important_concepts", []),
            "chapter_timeline": summary_data.get("chapter_timeline", [])
        }

        formatted_questions = [
            {
                "id": q.get("id", f"q_{video_id}_{idx}"),
                "video_id": video_id,
                "question_text": q.get("question_text", ""),
                "question_type": q.get("question_type", "MCQs"),
                "difficulty": q.get("difficulty", "Easy"),
                "options": q.get("options") or [],
                "correct_answer": q.get("correct_answer", ""),
                "explanation": q.get("explanation", ""),
                "start_seconds": q.get("start_seconds", 0),
                "end_seconds": q.get("end_seconds", 0),
                "timestamp": q.get("timestamp", "00:00"),
                "chunk_id": q.get("chunk_id")
            }
            for idx, q in enumerate(questions_data or [])
        ]

        formatted_flashcards = [
            {
                "id": f.get("id", f"fc_{video_id}_{idx}"),
                "video_id": video_id,
                "front": f.get("front", ""),
                "back": f.get("back", ""),
                "mastery_level": f.get("mastery_level", "new"),
                "start_seconds": f.get("start_seconds", 0),
                "end_seconds": f.get("end_seconds", 0),
                "timestamp": f.get("timestamp", "00:00"),
                "chunk_id": f.get("chunk_id")
            }
            for idx, f in enumerate(flashcards_data or [])
        ]

        return {
            "id": video_id,
            "title": video.get("title", "Educational Video"),
            "youtube_url": video.get("youtube_url", ""),
            "duration": dur_str,
            "duration_seconds": dur_sec,
            "channel": video.get("channel", "Educational Channel"),
            "thumbnail_url": video.get("thumbnail_url", ""),
            "processed_at": processed_at,
            "summary": summary_content,
            "original_summary": summary_content,
            "questions": formatted_questions,
            "flashcards": formatted_flashcards,
            "personal_note": personal_note,
            "completion_percentage": completion_percentage,
            "video": video
        }

    async def fetch_complete_video_payload(self, video_id: str, user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Retrieves full nested video, summary, Q&As, flashcards, and user-scoped notes from database."""
        client = self._get_client()
        if not client:
            return None
        clean_user_id = normalize_user_id(user_id)
        t0 = time.perf_counter()
        tracker = get_current_tracker()
        try:
            video_res = client.table("videos").select("*").eq("id", video_id).execute()
            if not video_res.data:
                return None
            video = video_res.data[0]

            summary_res = client.table("summaries").select("*").eq("video_id", video_id).execute()
            questions_res = client.table("questions").select("*").eq("video_id", video_id).execute()
            flashcards_res = client.table("flashcards").select("*").eq("video_id", video_id).execute()

            personal_note = ""
            if clean_user_id:
                notes_res = (
                    client.table("notes")
                    .select("content")
                    .eq("video_id", video_id)
                    .eq("user_id", clean_user_id)
                    .limit(1)
                    .execute()
                )
                if notes_res.data and len(notes_res.data) > 0:
                    personal_note = notes_res.data[0].get("content", "")

            return self._assemble_video_payload(
                video=video,
                summary_data=summary_res.data[0] if summary_res.data else {},
                questions_data=questions_res.data or [],
                flashcards_data=flashcards_res.data or [],
                personal_note=personal_note,
            )
        except Exception as e:
            logger.error(f"Error fetching complete video payload for ID {video_id}: {e}")
            return None
        finally:
            if tracker:
                tracker.db_read_time_s += time.perf_counter() - t0

    async def fetch_all_videos(self, user_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        """
        Fetches completed videos belonging strictly to the specified user_id via the history table
        using batched `.in_()` queries (6 queries total instead of 1 + 5*N N+1 round-trips).
        Returns [] if user_id is missing/invalid to prevent cross-user data leakage.
        """
        client = self._get_client()
        clean_user_id = normalize_user_id(user_id)
        if not client or not clean_user_id:
            return []
        try:
            hist_res = (
                client.table("history")
                .select("video_id, last_opened_at, completion_percentage")
                .eq("user_id", clean_user_id)
                .order("last_opened_at", desc=True)
                .limit(limit)
                .execute()
            )
            if not hist_res.data:
                return []

            ordered_vids: List[str] = []
            completion_by_vid: Dict[str, int] = {}
            seen_vids = set()
            for row in hist_res.data:
                vid_id = row.get("video_id")
                if not vid_id or vid_id in seen_vids:
                    continue
                seen_vids.add(vid_id)
                ordered_vids.append(vid_id)
                completion_by_vid[vid_id] = row.get("completion_percentage", 10)

            if not ordered_vids:
                return []

            sample_q = client.table("videos").select("*")
            if hasattr(sample_q, "in_"):
                videos_res = client.table("videos").select("*").in_("id", ordered_vids).execute()
                summaries_res = client.table("summaries").select("*").in_("video_id", ordered_vids).execute()
                questions_res = client.table("questions").select("*").in_("video_id", ordered_vids).execute()
                flashcards_res = client.table("flashcards").select("*").in_("video_id", ordered_vids).execute()
                notes_res = (
                    client.table("notes")
                    .select("video_id, content")
                    .eq("user_id", clean_user_id)
                    .in_("video_id", ordered_vids)
                    .execute()
                )

                videos_map = {v.get("id"): v for v in (videos_res.data or []) if v.get("id")}
                summaries_map = {s.get("video_id"): s for s in (summaries_res.data or []) if s.get("video_id")}
                questions_map: Dict[str, List[Dict[str, Any]]] = {}
                for q in (questions_res.data or []):
                    questions_map.setdefault(q.get("video_id", ""), []).append(q)
                flashcards_map: Dict[str, List[Dict[str, Any]]] = {}
                for f in (flashcards_res.data or []):
                    flashcards_map.setdefault(f.get("video_id", ""), []).append(f)
                notes_map = {n.get("video_id"): n.get("content", "") for n in (notes_res.data or []) if n.get("video_id")}

                results = []
                for vid_id in ordered_vids:
                    vid_row = videos_map.get(vid_id)
                    if not vid_row or vid_row.get("processing_status") != "completed":
                        continue
                    sum_row = summaries_map.get(vid_id) or {}
                    if not sum_row.get("executive_summary"):
                        continue
                    results.append(
                        self._assemble_video_payload(
                            video=vid_row,
                            summary_data=sum_row,
                            questions_data=questions_map.get(vid_id, []),
                            flashcards_data=flashcards_map.get(vid_id, []),
                            personal_note=notes_map.get(vid_id, ""),
                            completion_percentage=completion_by_vid.get(vid_id, 10),
                        )
                    )
                logger.info(f"Retrieved {len(results)} user-scoped completed videos from Supabase (batched).")
                return results

            # Legacy fallback for minimal mock clients without `.in_`
            results = []
            for vid_id in ordered_vids:
                payload = await self.fetch_complete_video_payload(vid_id, user_id=clean_user_id)
                if payload and payload.get("video", {}).get("processing_status") == "completed":
                    if payload.get("summary") and payload.get("summary", {}).get("executive_summary"):
                        payload["completion_percentage"] = completion_by_vid.get(vid_id, payload.get("completion_percentage", 10))
                        results.append(payload)
            logger.info(f"Retrieved {len(results)} user-scoped completed videos from Supabase.")
            return results
        except Exception as e:
            logger.error(f"Error fetching user videos from Supabase: {e}")
            return []

    async def user_owns_video(self, user_id: Optional[str], video_id: str) -> bool:
        """Verifies whether the specified user has a history link to video_id."""
        client = self._get_client()
        clean_user_id = normalize_user_id(user_id)
        if not client or not clean_user_id or not video_id:
            return False
        try:
            res = (
                client.table("history")
                .select("id")
                .eq("user_id", clean_user_id)
                .eq("video_id", video_id)
                .limit(1)
                .execute()
            )
            return bool(res.data and len(res.data) > 0)
        except Exception as e:
            logger.warning(f"Ownership check failed for video {video_id}: {e}")
            return False

    async def delete_video_for_user(self, video_id: str, user_id: Optional[str]) -> Dict[str, Any]:
        """
        Removes a video from the user's own history and deletes that user's notes,
        chat_messages, and quiz_attempts for the video. Only deletes the shared video
        record if no other user references it in history.
        """
        client = self._get_client()
        clean_user_id = normalize_user_id(user_id)
        if not client or not video_id or not clean_user_id:
            return {"deleted": False, "reason": "user_id_required"}
        try:
            owns = await self.user_owns_video(clean_user_id, video_id)
            if not owns:
                return {"deleted": False, "reason": "not_found_or_forbidden"}

            for table in ["history", "notes", "chat_messages", "quiz_attempts"]:
                try:
                    client.table(table).delete().eq("video_id", video_id).eq("user_id", clean_user_id).execute()
                except Exception as te:
                    logger.warning(f"Error deleting user rows from {table}: {te}")

            remaining = client.table("history").select("id").eq("video_id", video_id).limit(1).execute()
            global_deleted = False
            if not remaining.data:
                global_deleted = await self.delete_video(video_id)

            return {"deleted": True, "global_deleted": global_deleted}
        except Exception as e:
            logger.error(f"Error deleting video {video_id} for user: {e}")
            return {"deleted": False, "reason": str(e)}

    async def delete_video(self, video_id: str) -> bool:
        """Purges a video and all cascaded records from Supabase."""
        client = self._get_client()
        if not client or not video_id:
            return False
        try:
            for table in ["summaries", "questions", "flashcards", "transcripts", "transcript_chunks", "video_chunks", "translations", "chat_messages", "quiz_attempts", "history", "notes"]:
                try:
                    client.table(table).delete().eq("video_id", video_id).execute()
                except Exception:
                    pass
            client.table("videos").delete().eq("id", video_id).execute()
            logger.info(f"Successfully deleted video {video_id} and all child tables from Supabase.")
            return True
        except Exception as e:
            logger.error(f"Error deleting video {video_id}: {e}")
            return False

    async def save_user_note(self, video_id: str, content: str, user_id: Optional[str] = None) -> bool:
        """Saves user note into Supabase notes table (requires valid user_id)."""
        client = self._get_client()
        clean_user_id = normalize_user_id(user_id)
        if not client or not video_id or not clean_user_id:
            return False
        try:
            client.table("notes").upsert({
                "video_id": video_id,
                "user_id": clean_user_id,
                "content": content,
            }, on_conflict="video_id,user_id").execute()
            logger.info(f"Saved note for video {video_id}")
            return True
        except Exception as e:
            logger.warning(f"Error saving note to Supabase: {e}")
            return False

    async def create_history_record(self, user_id: Optional[str], video_id: str):
        """Creates or updates user study history entry (requires valid user_id)."""
        client = self._get_client()
        clean_user_id = normalize_user_id(user_id)
        if not client or not clean_user_id or not video_id:
            return
        try:
            client.table("history").upsert({
                "user_id": clean_user_id,
                "video_id": video_id,
                "completion_percentage": 10
            }, on_conflict="user_id,video_id").execute()
            logger.info(f"History updated for video {video_id}")
        except Exception as e:
            # Foreign key or policy note (safe non-blocking)
            logger.debug(f"History upsert note: {e}")

    async def save_quiz_attempt(self, attempt_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Saves user quiz result into quiz_attempts table (requires valid user_id)."""
        client = self._get_client()
        clean_user_id = normalize_user_id(attempt_data.get("user_id"))
        if not client or not clean_user_id:
            return None
        try:
            payload = dict(attempt_data)
            payload["user_id"] = clean_user_id
            res = client.table("quiz_attempts").insert(payload).execute()
            if res.data:
                logger.info(f"Saved quiz attempt for video {payload.get('video_id')}")
                return res.data[0]
        except Exception as e:
            logger.error(f"Error saving quiz attempt: {e}")
        return None

    async def get_quiz_attempts(self, video_id: str, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Fetches past quiz attempts strictly scoped to user_id."""
        client = self._get_client()
        clean_user_id = normalize_user_id(user_id)
        if not client or not clean_user_id:
            return []
        try:
            res = (
                client.table("quiz_attempts")
                .select("*")
                .eq("video_id", video_id)
                .eq("user_id", clean_user_id)
                .order("created_at", desc=True)
                .execute()
            )
            return res.data or []
        except Exception as e:
            logger.error(f"Error fetching quiz attempts: {e}")
            return []

    async def save_transcript_chunks(self, video_id: str, chunks: List[Dict[str, Any]]):
        """Persists chunked transcript data for RAG retrieval."""
        client = self._get_client()
        if not client or not chunks:
            return
        t0 = time.perf_counter()
        tracker = get_current_tracker()
        try:
            payloads = []
            for idx, c in enumerate(chunks):
                payloads.append({
                    "video_id": video_id,
                    "chunk_index": idx,
                    "start_seconds": c.get("start_seconds", 0),
                    "end_seconds": c.get("end_seconds", 0),
                    "start_time": c.get("start_time", "00:00"),
                    "content": c.get("content", ""),
                    "keywords": c.get("keywords", [])
                })
            client.table("transcript_chunks").upsert(payloads, on_conflict="video_id,chunk_index").execute()
            logger.info(f"Persisted {len(chunks)} transcript chunks for video {video_id}")
        except Exception as e:
            logger.error(f"Error saving transcript chunks: {e}")
        finally:
            if tracker:
                tracker.db_rag_write_time_s += time.perf_counter() - t0

    async def get_transcript_chunks(self, video_id: str) -> List[Dict[str, Any]]:
        """Fetches stored transcript chunks for a video."""
        client = self._get_client()
        if not client:
            return []
        try:
            res = client.table("transcript_chunks").select("*").eq("video_id", video_id).order("chunk_index").execute()
            return res.data or []
        except Exception as e:
            logger.error(f"Error fetching transcript chunks: {e}")
            return []

    async def save_video_chunks(self, video_id: str, chunks: List[Dict[str, Any]]):
        """Persists token-aware knowledge chunks into video_chunks table."""
        client = self._get_client()
        if not client or not chunks:
            return
        try:
            payloads = []
            for idx, c in enumerate(chunks):
                payloads.append({
                    "video_id": video_id,
                    "sequence_number": c.get("sequence_number", idx),
                    "start_seconds": c.get("start_seconds", 0),
                    "end_seconds": c.get("end_seconds", 0),
                    "start_time": c.get("start_time", "00:00"),
                    "end_time": c.get("end_time", "00:00"),
                    "transcript": c.get("transcript", ""),
                    "chunk_summary": c.get("chunk_summary", ""),
                    "key_points": c.get("key_points", []),
                    "important_concepts": c.get("important_concepts", []),
                    "examples": c.get("examples", []),
                    "processing_status": c.get("processing_status", "completed")
                })
            client.table("video_chunks").upsert(payloads, on_conflict="video_id,sequence_number").execute()
            logger.info(f"Persisted {len(chunks)} video_chunks for video {video_id}")
        except Exception as e:
            logger.error(f"Error saving video_chunks: {e}")

    async def get_video_chunks(self, video_id: str) -> List[Dict[str, Any]]:
        """Fetches stored token-aware video chunks for a video."""
        client = self._get_client()
        if not client:
            return []
        try:
            res = client.table("video_chunks").select("*").eq("video_id", video_id).order("sequence_number").execute()
            return res.data or []
        except Exception as e:
            logger.error(f"Error fetching video_chunks: {e}")
            return []

    async def get_video_transcript(self, video_id: str) -> Optional[str]:
        """Fetches full clean transcript text for a video."""
        client = self._get_client()
        if not client:
            return None
        try:
            res = client.table("transcripts").select("clean_text,raw_text").eq("video_id", video_id).limit(1).execute()
            if res.data and len(res.data) > 0:
                return res.data[0].get("clean_text") or res.data[0].get("raw_text")
        except Exception as e:
            logger.error(f"Error fetching video transcript: {e}")
        return None

    async def get_video_record(self, video_id: str) -> Optional[Dict[str, Any]]:
        """Fetches basic video record including duration, channel, title, and timestamp metadata."""
        client = self._get_client()
        if not client:
            return None
        try:
            res = client.table("videos").select("*").eq("id", video_id).limit(1).execute()
            if res.data and len(res.data) > 0:
                return res.data[0]
        except Exception as e:
            logger.error(f"Error fetching video record: {e}")
        return None

    async def save_translation(self, video_id: str, target_lang: str, summary: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Caches translated summary in translations table."""
        client = self._get_client()
        if not client:
            return None
        try:
            payload = {
                "video_id": video_id,
                "target_language": target_lang,
                "translated_summary": summary
            }
            res = client.table("translations").upsert(payload, on_conflict="video_id,target_language").execute()
            if res.data:
                return res.data[0]
        except Exception as e:
            logger.error(f"Error saving translation: {e}")
        return None

    async def get_translation(self, video_id: str, target_lang: str) -> Optional[Dict[str, Any]]:
        """Retrieves cached translation if available."""
        client = self._get_client()
        if not client:
            return None
        try:
            res = client.table("translations").select("*").eq("video_id", video_id).eq("target_language", target_lang).execute()
            if res.data and len(res.data) > 0:
                return res.data[0].get("translated_summary")
        except Exception as e:
            logger.error(f"Error fetching translation: {e}")
        return None

    async def save_chat_message(self, video_id: str, sender: str, content: str, user_id: Optional[str] = None, sources: List[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """Persists chat message into database strictly scoped to authenticated user_id."""
        client = self._get_client()
        clean_user_id = normalize_user_id(user_id)
        if not client or not video_id or not clean_user_id:
            return None
        await self._ensure_user_exists(client, clean_user_id)
        try:
            payload = {
                "video_id": video_id,
                "user_id": clean_user_id,
                "sender": sender,
                "content": content,
                "sources": sources or []
            }
            res = client.table("chat_messages").insert(payload).execute()
            if res.data:
                return res.data[0]
        except Exception as e:
            logger.error(f"Error saving chat message: {e}")
        return None

    async def get_chat_history(self, video_id: str, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Fetches video chat history strictly scoped to user_id."""
        client = self._get_client()
        clean_user_id = normalize_user_id(user_id)
        if not client or not video_id or not clean_user_id:
            return []
        try:
            res = (
                client.table("chat_messages")
                .select("*")
                .eq("video_id", video_id)
                .eq("user_id", clean_user_id)
                .order("created_at")
                .execute()
            )
            return res.data or []
        except Exception as e:
            logger.error(f"Error fetching chat history: {e}")
            return []

