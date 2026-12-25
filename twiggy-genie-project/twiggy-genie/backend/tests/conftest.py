"""Each test gets its own database. Set TEST_DATABASE_URL to run the whole suite on Postgres."""

import json
import os
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import models
from app.accounts import AccountService
from app.clock import Clock
from app.commerce.service import CommerceService
from app.config import REPO_ROOT, Settings
from app.db import make_engine, make_session_factory
from app.genie.llm import Failure, LLMError, Step, TextDelta, ToolCall, Usage
from app.main import create_app
from app.schemas import EvalProfileIn, ProfileIn
from app.seed import drop_all, migrate, seed

RAW = REPO_ROOT / "data" / "raw"
CATALOGUE = {"restaurants", "dishes", "alembic_version"}


class ManualClock(Clock):
    def __init__(self) -> None:
        # 13:00 in Kolkata, when every restaurant's listed hours are open.
        super().__init__(frozen_at=datetime(2026, 12, 23, 7, 30, tzinfo=UTC))

    def advance(self, seconds: float) -> None:
        self._frozen_at += timedelta(seconds=seconds)


class ScriptedLLM:
    """Plays back steps, recording what the model would have been sent."""

    configured = True

    def __init__(self) -> None:
        self.script: list[Any] = []
        self.requests: list[dict[str, Any]] = []

    def say(self, words: str) -> "ScriptedLLM":
        self.script.append(Step(text=words))
        return self

    def call(self, name: str, **arguments: Any) -> "ScriptedLLM":
        self.script.append(Step(tool_calls=[ToolCall(f"c{len(self.script)}", name, arguments)]))
        return self

    def fail(self, *failures: Failure) -> "ScriptedLLM":
        error = LLMError("scripted outage")
        error.failures = list(failures)
        self.script.append(error)
        return self

    async def stream(self, system, messages, tools, *, prefer=None):  # type: ignore[no-untyped-def]
        self.requests.append({"system": system, "messages": list(messages), "tools": tools})
        step = self.script.pop(0) if self.script else Step(text="Done.")
        if isinstance(step, LLMError):
            raise step
        step.usage = Usage("gemini-3.5-flash-lite", 100, 10)
        if step.text:
            yield TextDelta(step.text)
        yield step

    async def close(self) -> None:
        pass


@pytest.fixture(scope="session")
def raw() -> SimpleNamespace:
    restaurants = json.loads((RAW / "restaurants.json").read_text())
    dishes = json.loads((RAW / "dishes.json").read_text())
    return SimpleNamespace(
        restaurants={r["id"]: r for r in restaurants},
        dishes={d["id"]: d for d in dishes},
        menu=lambda rid: [d for d in dishes if d["restaurant_id"] == rid],
    )


@pytest.fixture(scope="session")
def template(tmp_path_factory: pytest.TempPathFactory) -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        if "test" not in url.rsplit("/", 1)[-1]:
            pytest.exit(
                "TEST_DATABASE_URL is wiped by the suite; its database name must have 'test'."
            )
    else:
        url = f"sqlite:///{(tmp_path_factory.mktemp('db') / 'template.db').as_posix()}"
    settings = Settings(_env_file=None, database_url=url)
    engine = make_engine(settings.database_url)
    drop_all(engine)
    migrate(engine)
    seed(engine, RAW)
    engine.dispose()
    return settings.database_url


@pytest.fixture
def settings(template: str, tmp_path: Path) -> Settings:
    if template.startswith("sqlite"):
        source = template.removeprefix("sqlite:///")
        copy = tmp_path / "test.db"
        shutil.copy(source, copy)
        url = f"sqlite:///{copy.as_posix()}"
    else:
        url = template
        engine = make_engine(url)
        tables = [t for t in models.Base.metadata.tables if t not in CATALOGUE]
        with engine.begin() as connection:
            connection.execute(text(f"TRUNCATE {', '.join(tables)} CASCADE"))
        engine.dispose()
    return Settings(
        _env_file=None,
        database_url=url,
        gemini_api_key="",
        groq_api_key="",
        openrouter_api_key="",
        auth_attempts_per_minute=1000,
        chat_turns_per_minute=1000,
        sse_poll_seconds=0.01,
        llm_backoff_seconds=0,
    )


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def shop(settings: Settings, clock: ManualClock) -> Iterator[SimpleNamespace]:
    engine = make_engine(settings.database_url)
    sessions = make_session_factory(engine)
    accounts = AccountService(sessions, settings, clock)

    def user(diet="nonveg", allergens=(), city="Bengaluru", budget=None) -> str:  # type: ignore[no-untyped-def]
        token = accounts.create_eval_user(
            EvalProfileIn(diet=diet, allergens=list(allergens), city=city, budget=budget)
        )
        user_id = accounts.authenticate(token)
        assert user_id
        return user_id

    def update(user_id: str, **changes: Any) -> None:
        current = accounts.profile(user_id).model_dump(exclude={"email", "name"})
        accounts.update_profile(user_id, ProfileIn(**(current | changes)))

    yield SimpleNamespace(
        commerce=CommerceService(sessions, settings, clock),
        accounts=accounts,
        sessions=sessions,
        engine=engine,
        user=user,
        update=update,
    )
    engine.dispose()


@pytest.fixture
def llm() -> ScriptedLLM:
    return ScriptedLLM()


@pytest.fixture
def client(settings: Settings, clock: ManualClock, llm: ScriptedLLM) -> Iterator[TestClient]:
    with TestClient(create_app(settings, clock=clock, llm=llm)) as client:  # type: ignore[arg-type]
        yield client


@pytest.fixture
def login(client: TestClient):  # type: ignore[no-untyped-def]
    def _login(diet="nonveg", allergens=(), city="Bengaluru", budget=None) -> dict[str, str]:  # type: ignore[no-untyped-def]
        body = {"diet": diet, "allergens": list(allergens), "city": city, "budget": budget}
        token = client.post("/api/eval/token", json=body).json()["token"]
        return {"Authorization": f"Bearer {token}"}

    return _login
