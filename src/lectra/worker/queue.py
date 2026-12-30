"""Non-blocking background job queue with cancellation support."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from lectra.worker.pipeline import (
    LecturePipeline,
    PipelineJobInput,
    PipelineJobResult,
    StatusCallback,
)

logger = logging.getLogger(__name__)

ResultCallback = Callable[[PipelineJobInput, PipelineJobResult], Awaitable[None]]


class JobQueue:
    def __init__(
        self,
        pipeline: LecturePipeline,
        *,
        worker_count: int = 2,
        max_queue_size: int = 64,
        on_result: ResultCallback | None = None,
        status_factory: Callable[[PipelineJobInput], StatusCallback] | None = None,
    ) -> None:
        self.pipeline = pipeline
        self.worker_count = max(1, worker_count)
        self._queue: asyncio.Queue[PipelineJobInput] = asyncio.Queue(maxsize=max_queue_size)
        self._workers: list[asyncio.Task[None]] = []
        self._active_tasks: dict[int, asyncio.Task[PipelineJobResult]] = {}
        self._cancelled_pending: set[int] = set()
        self._cancelled_ids: set[int] = set()
        self._on_result = on_result
        self._status_factory = status_factory

    def start(self) -> None:
        for idx in range(self.worker_count):
            self._workers.append(asyncio.create_task(self._worker_loop(idx), name=f"lectra-worker-{idx}"))

    async def stop(self) -> None:
        for task in list(self._active_tasks.values()):
            task.cancel()
        for w in self._workers:
            w.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    def enqueue(self, item: PipelineJobInput) -> bool:
        try:
            self._queue.put_nowait(item)
            return True
        except asyncio.QueueFull:
            return False

    def is_cancelled(self, job_id: int) -> bool:
        return job_id in self._cancelled_ids

    def cancel_job(self, job_id: int) -> bool:
        self._cancelled_ids.add(job_id)
        task = self._active_tasks.get(job_id)
        if task is not None and not task.done():
            task.cancel()
            return True
        self._cancelled_pending.add(job_id)
        return True

    async def _worker_loop(self, _worker_idx: int) -> None:
        while True:
            item = await self._queue.get()
            try:
                if item.job_id in self._cancelled_pending or self.is_cancelled(item.job_id):
                    self._cancelled_pending.discard(item.job_id)
                    await self.pipeline.repo.cancel_job_atomic(item.job_id, item.user_id)
                    continue
                status_cb = self._status_factory(item) if self._status_factory else None
                task = asyncio.create_task(
                    self.pipeline.run_job(
                        item,
                        on_status=status_cb,
                        is_cancelled=lambda jid=item.job_id: self.is_cancelled(jid),
                    )
                )
                self._active_tasks[item.job_id] = task
                try:
                    result = await task
                    if (
                        self._on_result is not None
                        and not self.is_cancelled(item.job_id)
                        and result.state != "CANCELLED"
                    ):
                        await self._on_result(item, result)
                except asyncio.CancelledError:
                    logger.info("Job %s cancelled", item.job_id)
                finally:
                    self._active_tasks.pop(item.job_id, None)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Worker loop failed handling job %s", item.job_id)
            finally:
                self._queue.task_done()
