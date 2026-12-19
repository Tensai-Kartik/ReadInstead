import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

logger = logging.getLogger("ReadInstead.JobManager")


@dataclass
class InFlightJob:
    job_key: str
    task: asyncio.Task
    video_id: Optional[str] = None
    status: str = "processing"
    stage: str = "initializing"
    completed_chunks: int = 0
    total_chunks: int = 0
    message: str = "Starting processing..."
    error: Optional[str] = None


class VideoJobManager:
    """
    Prevents duplicate concurrent processing of the same video (YouTube ID or SHA-256 hash)
    and supports non-blocking background execution with status polling.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._jobs: Dict[str, InFlightJob] = {}
        self._jobs_by_video_id: Dict[str, InFlightJob] = {}

    async def get_job(self, job_key: str) -> Optional[InFlightJob]:
        async with self._lock:
            job = self._jobs.get(job_key)
            if job and job.task.done():
                self._cleanup_locked(job_key)
                return None
            return job

    async def get_job_by_video_id(self, video_id: str) -> Optional[InFlightJob]:
        async with self._lock:
            job = self._jobs_by_video_id.get(video_id)
            if job and job.task.done():
                self._cleanup_locked(job.job_key)
                return None
            return job

    def _cleanup_locked(self, job_key: str) -> None:
        job = self._jobs.pop(job_key, None)
        if job and job.video_id and self._jobs_by_video_id.get(job.video_id) is job:
            self._jobs_by_video_id.pop(job.video_id, None)

    async def bind_video_id(self, job_key: str, video_id: str) -> None:
        if not video_id:
            return
        async with self._lock:
            job = self._jobs.get(job_key)
            if job:
                job.video_id = video_id
                self._jobs_by_video_id[video_id] = job

    async def update_progress(
        self,
        job_key: str,
        *,
        stage: Optional[str] = None,
        completed_chunks: Optional[int] = None,
        total_chunks: Optional[int] = None,
        message: Optional[str] = None,
        status: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        async with self._lock:
            job = self._jobs.get(job_key)
            if not job:
                return
            if stage is not None:
                job.stage = stage
            if completed_chunks is not None:
                job.completed_chunks = completed_chunks
            if total_chunks is not None:
                job.total_chunks = total_chunks
            if message is not None:
                job.message = message
            if status is not None:
                job.status = status
            if error is not None:
                job.error = error

    async def get_or_start_job(
        self,
        job_key: str,
        coro_factory: Callable[[], Awaitable[Dict[str, Any]]],
    ) -> Tuple[InFlightJob, bool]:
        """
        Atomically returns an existing running InFlightJob for job_key (joined=True),
        or starts a new background asyncio.Task (joined=False).
        """
        async with self._lock:
            existing = self._jobs.get(job_key)
            if existing and not existing.task.done():
                logger.info(f"[JOB DEDUP] Joining existing in-flight job for '{job_key}'")
                return existing, True

            async def _runner() -> Dict[str, Any]:
                try:
                    res = await coro_factory()
                    await self.update_progress(job_key, status="completed", stage="completed", message="Completed")
                    return res
                except Exception as e:
                    await self.update_progress(job_key, status="failed", stage="failed", error=str(e), message=str(e))
                    raise
                finally:
                    async with self._lock:
                        self._cleanup_locked(job_key)

            task = asyncio.create_task(_runner())
            job = InFlightJob(job_key=job_key, task=task)
            self._jobs[job_key] = job
            return job, False
