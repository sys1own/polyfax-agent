"""Long planner requests run beside the HTTP request that asked for them.

A reasoning planner can take minutes, longer than a reverse proxy holds one request open. The browser asks for the
work, is told a job id at once, and collects the answer with short requests.
"""

from __future__ import annotations

import logging
import secrets
import threading
from collections.abc import Callable
from typing import Any

log = logging.getLogger("polyfax.plan")
KEPT_JOBS = 64


class PlanJob:
    def __init__(self, project_id: str | None = None) -> None:
        self.project_id = project_id
        self.finished = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None
        self.thread: threading.Thread | None = None


class PlanJobs:
    def __init__(self) -> None:
        self._jobs: dict[str, PlanJob] = {}
        self._guard = threading.Lock()

    def start(self, work: Callable[[], Any], *, project_id: str | None = None) -> str:
        job_id, job = secrets.token_hex(12), PlanJob(project_id)

        def run() -> None:
            try:
                job.result = work()
            except BaseException as exc:  # handed to whoever collects the job
                job.error = exc
                log.info("planner request ended in %s", type(exc).__name__)
            finally:
                job.finished.set()

        job.thread = threading.Thread(target=run, name=f"polyfax-plan-{job_id[:8]}", daemon=True)
        with self._guard:
            done = [k for k, v in self._jobs.items() if v.finished.is_set()]
            for old in done[:max(len(done) - KEPT_JOBS, 0)]:
                del self._jobs[old]
            self._jobs[job_id] = job
        job.thread.start()
        return job_id

    def get(self, job_id: str) -> PlanJob | None:
        with self._guard:
            return self._jobs.get(job_id)

    def join(self, seconds: float) -> None:
        """Give running jobs a moment to end, so their budget holds are released before the process goes."""
        with self._guard:
            running = [j for j in self._jobs.values() if not j.finished.is_set()]
        for job in running:
            job.finished.wait(seconds)
