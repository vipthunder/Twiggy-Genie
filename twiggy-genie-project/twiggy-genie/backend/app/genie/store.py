"""Chat history and the pending-preview state, both kept in the database."""

from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from app.clock import Clock
from app.models import ChatMessage, GenieState


class GenieStore:
    def __init__(self, sessions: sessionmaker[Session], clock: Clock) -> None:
        self._sessions = sessions
        self._clock = clock

    def state(self, user_id: str) -> GenieState:
        with self._sessions.begin() as session:
            return session.get_one(GenieState, user_id)

    def update_state(self, user_id: str, **values: Any) -> GenieState:
        with self._sessions.begin() as session:
            state = session.get_one(GenieState, user_id)
            for key, value in values.items():
                setattr(state, key, value)
            return state

    def add_message(
        self,
        user_id: str,
        role: str,
        content: str,
        tool_calls: list[dict[str, Any]] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> int:
        with self._sessions.begin() as session:
            message = ChatMessage(
                user_id=user_id,
                role=role,
                content=content,
                tool_calls=tool_calls or [],
                meta=meta or {},
                created_at=self._clock.now(),
            )
            session.add(message)
            session.flush()
            return message.id

    def history(self, user_id: str, limit: int) -> list[ChatMessage]:
        with self._sessions.begin() as session:
            rows = session.scalars(
                select(ChatMessage)
                .where(ChatMessage.user_id == user_id)
                .order_by(ChatMessage.id.desc())
                .limit(limit)
            ).all()
            return list(reversed(rows))

    def clear(self, user_id: str) -> None:
        with self._sessions.begin() as session:
            session.execute(delete(ChatMessage).where(ChatMessage.user_id == user_id))
            state = session.get_one(GenieState, user_id)
            state.pending_kind = state.pending_id = state.stated_budget = None
            state.stated_allergens = []
