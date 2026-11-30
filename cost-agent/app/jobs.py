"""세션 시작을 백그라운드 작업으로 (스캔 PDF OCR이 프록시 대기 시간 300초를 넘지 않게).

POST /v1/agent/jobs 는 크기만 확인하고 바로 202로 작업 id를 돌려준다. 문서 읽기(OCR)와 에이전트 시작은 작업 스레드에서 하고,
화면은 GET /v1/agent/jobs/{id} 를 몇 초마다 불러 진행률(파일·쪽)을 보여 준다. 끝나면 같은 응답에 세션이 들어 있다.

- 작업은 한 번에 하나씩 돈다 (OCR은 CPU를 다 쓴다. Pod CPU 상한 1코어). 뒤에 온 작업은 '대기'로 순서를 보여 준다.
- 작업 상태는 메모리에 둔다: Pod가 다시 시작되면 사라진다 (세션과 같음). 끝난 작업은 1시간 뒤 지운다.
"""

from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

KEEP_SECONDS = 3600


@dataclass
class Job:
    id: str
    total: int  # 파일 수
    status: str = "queued"  # queued → reading → analyzing → done | error
    done: int = 0  # 다 읽은 파일 수
    current: str | None = None  # 지금 읽는 파일
    page: int = 0
    pages: int = 0
    session: dict | None = None
    error: dict | None = None  # {code, message}
    created: float = field(default_factory=time.time)
    finished: float | None = None

    def view(self, ahead: int = 0) -> dict:
        out = {"jobId": self.id, "status": self.status, "total": self.total, "done": self.done,
               "current": self.current, "page": self.page, "pages": self.pages}
        if self.status == "queued":
            out["ahead"] = ahead  # 앞에서 기다리는 작업 수
        if self.session is not None:
            out["session"] = self.session
        if self.error is not None:
            out["error"] = self.error
        return out


class JobRunner:
    def __init__(self, workers: int = 1):
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="agent-job")
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def submit(self, total: int, work: Callable[[Job], dict]) -> Job:
        """work(job)은 세션(dict)을 돌려주거나 JobFailed를 던진다. 진행 상황은 job의 칸을 바꿔 알린다."""
        self._prune()
        job = Job(id=uuid.uuid4().hex[:12], total=total)
        with self._lock:
            self._jobs[job.id] = job
        self._pool.submit(self._run, job, work)
        return job

    def get(self, job_id: str) -> dict:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            ahead = sum(1 for j in self._jobs.values() if j.status == "queued" and j.created < job.created)
            return job.view(ahead)

    def _run(self, job: Job, work: Callable[[Job], dict]) -> None:
        job.status = "reading"
        try:
            job.session = work(job)
            job.status = "done"
        except JobFailed as exc:
            job.error, job.status = {"code": exc.code, "message": exc.message}, "error"
        except Exception:  # noqa: BLE001 - 예상 못 한 오류: 내부 내용은 감춘다
            job.error = {"code": "INTERNAL_ERROR", "message": "일시적인 오류가 발생했어요. 잠시 후 다시 시도해 주세요."}
            job.status = "error"
        finally:
            job.finished = time.time()

    def _prune(self) -> None:
        cut = time.time() - KEEP_SECONDS
        with self._lock:
            for k in [k for k, j in self._jobs.items() if j.finished and j.finished < cut]:
                del self._jobs[k]


class JobFailed(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message
