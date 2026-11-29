"""대화 관리(설계 Q3: MemorySaver). 대화 ID는 서버가 발급하고, 마지막 질문 뒤 30분 지나면 지운다.

같은 대화는 순서대로 처리한다(Pod 1개라 대화별 asyncio.Lock으로 충분). 대화 수가 상한을 넘으면 오래된 것부터 지운다.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field


@dataclass
class Thread:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_used: float = field(default_factory=time.monotonic)
    active: int = 0  # 처리 중이거나 락을 기다리는 요청 수


class Threads:
    def __init__(self, checkpointer, ttl_seconds: float = 1800, max_threads: int = 1000):
        self.checkpointer, self.ttl, self.max = checkpointer, ttl_seconds, max_threads
        self.items: dict[str, Thread] = {}

    def get(self, thread_id: str | None) -> tuple[str, Thread, bool]:
        """(대화 ID, 대화, 새 대화인지). 모르는 ID(만료·재시작)면 새로 발급한다.
        돌려준 대화는 사용 중(active)으로 표시한다. 다 쓰면 release()."""
        if thread_id and thread_id in self.items:
            t = self.items[thread_id]
            t.last_used = time.monotonic()
            t.active += 1
            return thread_id, t, False
        new_id = str(uuid.uuid4())
        t = self.items[new_id] = Thread(active=1)  # 만들자마자 사용 중이라 상한 정리에서 자기가 지워지지 않는다
        self._evict_over_limit()
        return new_id, t, True

    @staticmethod
    def release(t: Thread) -> None:
        t.active -= 1
        t.last_used = time.monotonic()

    def _drop(self, thread_id: str) -> None:
        self.items.pop(thread_id, None)
        self.checkpointer.delete_thread(thread_id)

    def _evict_over_limit(self) -> None:
        idle = sorted((t.last_used, tid) for tid, t in self.items.items() if not t.active and not t.lock.locked())
        for _, tid in idle[:max(0, len(self.items) - self.max)]:
            self._drop(tid)

    def expire(self) -> int:
        """마지막 사용 뒤 ttl이 지난 대화를 지운다. 처리 중인 대화는 남긴다."""
        now = time.monotonic()
        old = [tid for tid, t in self.items.items()
               if now - t.last_used > self.ttl and not t.active and not t.lock.locked()]
        for tid in old:
            self._drop(tid)
        return len(old)

    async def run_expiry(self, every: float = 60) -> None:
        while True:
            await asyncio.sleep(every)
            self.expire()
