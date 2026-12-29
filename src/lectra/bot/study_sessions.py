"""Lightweight in-memory Q&A session manager (30-min TTL, rolling last 3 turns)."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass
class StudySession:
    user_id: int
    job_id: int
    transcript_id: int
    title: str
    expires_at: float
    turns: deque[tuple[str, str]] = field(default_factory=lambda: deque(maxlen=3))


class StudySessionStore:
    """Per-user active lecture Q&A state with TTL expiry and bounded turn memory."""

    def __init__(
        self,
        *,
        ttl_sec: float = 1800.0,
        max_turns: int = 3,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl_sec = ttl_sec
        self.max_turns = max(1, max_turns)
        self._clock = clock
        self._sessions: dict[int, StudySession] = {}

    def start_session(
        self,
        user_id: int,
        job_id: int,
        transcript_id: int,
        title: str,
    ) -> StudySession:
        session = StudySession(
            user_id=user_id,
            job_id=job_id,
            transcript_id=transcript_id,
            title=title,
            expires_at=self._clock() + self.ttl_sec,
            turns=deque(maxlen=self.max_turns),
        )
        self._sessions[user_id] = session
        return session

    def get_active(self, user_id: int) -> StudySession | None:
        session = self._sessions.get(user_id)
        if session is None:
            return None
        if self._clock() >= session.expires_at:
            self._sessions.pop(user_id, None)
            return None
        return session

    def add_turn(self, user_id: int, question: str, answer: str) -> None:
        session = self.get_active(user_id)
        if session is None:
            return
        session.turns.append((question, answer))
        session.expires_at = self._clock() + self.ttl_sec

    def end_session(self, user_id: int) -> bool:
        return self._sessions.pop(user_id, None) is not None
