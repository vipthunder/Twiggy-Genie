import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import Engine

from app.accounts import AccountService
from app.clock import Clock
from app.commerce.service import CommerceService
from app.config import Settings
from app.genie.agent import Genie


class RateLimiter:
    """Sliding one-minute window, per process. Enough to blunt password guessing and model spend."""

    def __init__(self, per_minute: int) -> None:
        self._limit = per_minute
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str) -> None:
        now = time.monotonic()
        if len(self._hits) > 10_000:
            self._hits = defaultdict(
                deque, {k: h for k, h in self._hits.items() if h and h[-1] > now - 60}
            )
        hits = self._hits[key]
        while hits and hits[0] <= now - 60:
            hits.popleft()
        if len(hits) >= self._limit:
            raise HTTPException(429, "Too many requests. Wait a minute and try again.")
        hits.append(now)


@dataclass(frozen=True)
class Services:
    settings: Settings
    clock: Clock
    engine: Engine
    commerce: CommerceService
    accounts: AccountService
    genie: Genie
    auth_limiter: RateLimiter
    chat_limiter: RateLimiter


@dataclass(frozen=True)
class Caller:
    user_id: str
    token: str


def get_services(request: Request) -> Services:
    return request.app.state.services


ServicesDep = Annotated[Services, Depends(get_services)]
_bearer = HTTPBearer(auto_error=False, description="Token from login, signup, or /api/eval/token")


def get_caller(
    services: ServicesDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Caller:
    user_id = services.accounts.authenticate(credentials.credentials) if credentials else None
    if credentials is None or user_id is None:
        raise HTTPException(401, "Sign in to continue.", headers={"WWW-Authenticate": "Bearer"})
    return Caller(user_id, credentials.credentials)


CallerDep = Annotated[Caller, Depends(get_caller)]


def limit_auth(request: Request, services: ServicesDep) -> None:
    services.auth_limiter.check(request.client.host if request.client else "unknown")
