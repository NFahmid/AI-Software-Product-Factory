"""A tiny reading schedule tracker used as a demo target for the AI Product Factory."""

from dataclasses import dataclass
from datetime import date


@dataclass
class ReadingSession:
    title: str
    scheduled_for: date
    pages: int
    completed: bool = False


class ReadingSchedule:
    def __init__(self) -> None:
        self._sessions: list[ReadingSession] = []

    def add_session(self, title: str, scheduled_for: date, pages: int) -> ReadingSession:
        if not title.strip():
            raise ValueError("title must not be empty")
        if pages <= 0:
            raise ValueError("pages must be positive")
        session = ReadingSession(title=title.strip(), scheduled_for=scheduled_for, pages=pages)
        self._sessions.append(session)
        return session

    def list_sessions(self) -> list[ReadingSession]:
        return sorted(self._sessions, key=lambda s: s.scheduled_for)

    def mark_completed(self, session: ReadingSession) -> None:
        session.completed = True

    def missed_sessions(self, today: date) -> list[ReadingSession]:
        return [s for s in self.list_sessions() if not s.completed and s.scheduled_for < today]
