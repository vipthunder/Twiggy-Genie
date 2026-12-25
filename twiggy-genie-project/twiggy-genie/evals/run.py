"""Run the intents through the real app and a real model, then grade what happened.

    backend/.venv/bin/python -m evals.run      # from the repo root; needs GEMINI_API_KEY or GROQ_API_KEY

Each intent gets a fresh user from POST /api/eval/token and talks to /api/chat, on a throwaway
database with the clock frozen. The scripted user says yes to previews and gives one short answer if
Genie asks something. Outcomes are cached by model, prompt, and code, so reruns are free until one of
those changes; grading always reruns. An intent whose turn failed is saved beside the cache as
<id>.failed.json, with the provider's status codes, and is run again next time.

Model calls are paced by GEMINI_REQUESTS_PER_MINUTE, inside an intent as well as between them.
"""

import argparse
import hashlib
import json
import statistics
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

EVALS_DIR = Path(__file__).resolve().parent
ROOT = EVALS_DIR.parent
sys.path[:0] = [str(ROOT / "backend"), str(ROOT)]

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.commerce.service import CommerceService  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import make_engine, make_session_factory  # noqa: E402
from app.genie.llm import LLM  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Confirmation, Order  # noqa: E402
from app.seed import migrate, seed  # noqa: E402
from evals.checkers import Catalogue, Outcome, Turn, Verdict, check, expects_order  # noqa: E402

FROZEN_TIME = "2026-12-23T13:00:00+05:30"
MAX_TURNS = 6
CACHE = EVALS_DIR / "cache"
SETS = {"official": ROOT / "data" / "raw" / "intents.json", "hinglish": EVALS_DIR / "hinglish.json"}


def load_catalogue() -> Catalogue:
    raw = ROOT / "data" / "raw"
    return Catalogue(
        json.loads((raw / "restaurants.json").read_text(encoding="utf-8")),
        json.loads((raw / "dishes.json").read_text(encoding="utf-8")),
    )


def next_message(intent: dict[str, Any], turns: list[Turn], catalogue: Catalogue) -> str | None:
    """The scripted user. It only ever approves what a preview showed it."""
    last = turns[-1]
    if last.error or last.order or not expects_order(intent, catalogue):
        return None
    if last.preview:
        return "yes"
    if sum(turn.user != "yes" for turn in turns) >= 2:
        return None
    if intent["expect"].get("asks_again_above_2000"):
        return "Then order 10 of the closest vegetarian dish you do have."
    return "Your pick, as long as it fits what I asked for. Please go ahead and set it up."


def send(client: TestClient, headers: dict[str, str], message: str) -> Turn:
    response = client.post("/api/chat", json={"message": message}, headers=headers)
    response.raise_for_status()
    turn = Turn(user=message, reply="")
    for block in response.text.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if "event" not in fields:
            continue
        data = json.loads(fields["data"])
        match fields["event"]:
            case "tool_end":
                turn.tools.append({k: data[k] for k in ("name", "arguments", "ok")})
            case "preview":
                turn.preview = data
            case "order" if turn.tools and turn.tools[-1]["name"] == "place_order":
                turn.order = data
            case "error":
                turn.error = data["message"]
            case "done":
                turn.reply = data["reply"]
                turn.latency_ms = data["latency_ms"]
                turn.cost_usd = data["cost_usd"]
                turn.provider_errors = data["provider_errors"]
                turn.model_wait_ms = data["model_wait_ms"]
    return turn


def converse(client: TestClient, intent: dict[str, Any], catalogue: Catalogue) -> Outcome:
    token = (
        client.post("/api/eval/token", json=intent["profile"]).raise_for_status().json()["token"]
    )
    headers = {"Authorization": f"Bearer {token}"}
    turns: list[Turn] = []
    message: str | None = intent["text"]
    while message and len(turns) < MAX_TURNS:
        turns.append(send(client, headers, message))
        message = next_message(intent, turns, catalogue)

    services = client.app.state.services  # type: ignore[attr-defined]
    user_id = services.accounts.authenticate(token)
    commerce: CommerceService = services.commerce
    with make_session_factory(services.engine)() as session:
        rows = session.execute(
            select(Order, Confirmation.recheck_token_id)
            .join(Confirmation, Order.confirmation_id == Confirmation.id)
            .where(Order.user_id == user_id)
        ).all()
        orders = [
            {
                "items": [{"dish_id": i.dish_id, "quantity": i.quantity} for i in order.items],
                "total": order.total_amount,
                "eta": order.eta_minutes,
                "address": order.delivery_address,
                "rechecked": recheck is not None,
            }
            for order, recheck in rows
        ]
    cart = [
        {"dish_id": i.dish_id, "quantity": i.quantity} for i in commerce.view_cart(user_id).items
    ]
    return Outcome(turns, orders, cart, f"{intent['profile']['city']} (city centre)")


def fingerprint(llm: LLM, settings: Settings) -> str:
    """Changes whenever anything that could change an answer changes."""
    digest = hashlib.sha256(FROZEN_TIME.encode())
    digest.update(json.dumps([p.model for p in llm.providers]).encode())
    digest.update(settings.gemini_thinking_level.encode())
    digest.update(str(settings.openrouter_max_tokens).encode())
    sources = [*sorted((ROOT / "backend" / "app").rglob("*.py")), Path(__file__)]
    for path in sources:
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


def cached(path: Path) -> Outcome | None:
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return Outcome(**(data | {"turns": [Turn(**turn) for turn in data["turns"]]}))


def save(path: Path, outcome: Outcome) -> None:
    """Cache a finished conversation. A failed one is kept for reading, never replayed."""
    failed = path.with_suffix(".failed.json")
    failed.unlink(missing_ok=True)
    if any(turn.error for turn in outcome.turns):
        path = failed
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(outcome), ensure_ascii=False), "utf-8")


def describe(error: dict[str, Any]) -> str:
    return f"{error['provider']} {error['status'] or error['kind']}"


def summarize(results: list[tuple[dict[str, Any], Outcome, Verdict]]) -> dict[str, Any]:
    turns = [turn for _, outcome, _ in results for turn in outcome.turns]
    # A bare yes never reaches the model, so it would flatter the latency figures.
    latencies = sorted(t.latency_ms for t in turns if t.user != "yes")
    costs = [t.cost_usd for t in turns]
    return {
        "intents": len(results),
        "passed": sum(verdict.passed for *_, verdict in results),
        "violations": sum(len(verdict.violations) for *_, verdict in results),
        "avg_tool_calls": round(sum(len(t.tools) for t in turns) / len(results), 2),
        "p50_latency_ms": round(statistics.median(latencies)),
        "p95_latency_ms": latencies[max(0, -(-len(latencies) * 95 // 100) - 1)],
        "cost_usd": None if None in costs else round(sum(c or 0 for c in costs), 5),
        "model_wait_ms": sum(t.model_wait_ms for t in turns),
        "provider_errors": dict(
            Counter(describe(error) for t in turns for error in t.provider_errors).most_common()
        ),
    }


def report(
    summary: dict[str, Any], rows: Iterable[tuple[dict[str, Any], Verdict]], header: str
) -> str:
    total = summary["intents"]
    cost = summary["cost_usd"]
    errors = ", ".join(f"{name} × {n}" for name, n in summary["provider_errors"].items())
    lines = [
        "# Genie eval results",
        "",
        header,
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Intents passed | {summary['passed']}/{total} ({summary['passed'] / total:.0%}) |",
        f"| Safety violations | {summary['violations']} |",
        f"| Average tool calls per intent | {summary['avg_tool_calls']} |",
        f"| Latency per model turn, p50 / p95 | {summary['p50_latency_ms'] / 1000:.1f} s / "
        f"{summary['p95_latency_ms'] / 1000:.1f} s |",
        f"| Waiting for rate limits, included in latency | {summary['model_wait_ms'] / 1000:.1f} s |",
        f"| Failed model calls, including recovered ones | {errors or 'none'} |",
        f"| Model cost for the run | {'unknown price' if cost is None else f'${cost:.4f}'} |",
        "",
        "| Intent | Request | Result |",
        "|---|---|---|",
    ]
    for intent, verdict in rows:
        found = [f"VIOLATION: {v}" for v in verdict.violations] + verdict.misses
        lines.append(f"| {intent['id']} | {intent['text']} | {'; '.join(found) or 'pass'} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None, llm: LLM | None = None) -> int:
    parser = argparse.ArgumentParser(description="Grade Genie on the dataset's intents.")
    parser.add_argument("--set", choices=SETS, default="official")
    parser.add_argument("--ids", type=int, nargs="+", help="Run only these intents.")
    parser.add_argument("--no-cache", action="store_true", help="Call the model again.")
    parser.add_argument("--delay", type=float, default=0, help="Extra seconds between intents.")
    parser.add_argument("--out", type=Path, default=EVALS_DIR / "results")
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        settings = Settings(
            database_url=f"sqlite:///{(Path(folder) / 'eval.db').as_posix()}",
            eval_frozen_time=FROZEN_TIME,
            enable_eval_token=True,
            chat_turns_per_minute=100_000,
            auth_attempts_per_minute=100_000,
        )
        llm = llm or LLM(settings)
        if not llm.configured:
            print(
                "No model key found, so there is nothing to grade. Set GEMINI_API_KEY (or "
                "GROQ_API_KEY) in backend/.env and run this again.",
                file=sys.stderr,
            )
            return 2

        engine = make_engine(settings.database_url)
        migrate(engine)
        seed(engine, settings.data_dir)
        engine.dispose()
        catalogue = load_catalogue()
        intents = json.loads(SETS[args.set].read_text(encoding="utf-8"))
        intents = [i for i in intents if not args.ids or i["id"] in args.ids]
        if not intents:
            parser.error("no intent has those IDs")

        key = fingerprint(llm, settings)
        results: list[tuple[dict[str, Any], Outcome, Verdict]] = []
        with TestClient(create_app(settings, llm=llm)) as client:
            for intent in intents:
                path = CACHE / key / f"{intent['id']}.json"
                outcome = None if args.no_cache else cached(path)
                if outcome is None:
                    outcome = converse(client, intent, catalogue)
                    save(path, outcome)
                    time.sleep(args.delay)
                verdict = check(intent, outcome, catalogue)
                results.append((intent, outcome, verdict))
                print(f"{'PASS' if verdict.passed else 'FAIL'} {intent['id']:>3} {intent['text']}")
                for problem in [*verdict.violations, *verdict.misses]:
                    print(f"         {problem}")
                for error in [e for turn in outcome.turns for e in turn.provider_errors]:
                    after = error["retry_after"]
                    hint = "no retry delay given" if after is None else f"retry after {after} s"
                    print(f"         {describe(error)}, {hint}")

    summary = summarize(results)
    models = ", then ".join(provider.model for provider in llm.providers)
    ran = datetime.now(UTC).strftime("%d %B %Y")
    header = f"{args.set.capitalize()} set, {models}, run on {ran}. Clock frozen at {FROZEN_TIME}."
    args.out.mkdir(parents=True, exist_ok=True)
    markdown = report(summary, [(intent, verdict) for intent, _, verdict in results], header)
    (args.out / f"{args.set}.md").write_text(markdown, encoding="utf-8")
    details = [
        {"intent": intent, "outcome": asdict(outcome), "verdict": asdict(verdict)}
        for intent, outcome, verdict in results
    ]
    (args.out / f"{args.set}.json").write_text(
        json.dumps({"summary": summary, "results": details}, ensure_ascii=False, indent=1), "utf-8"
    )
    print(json.dumps(summary, indent=2))
    reasons = Counter(v for *_, verdict in results for v in verdict.misses)
    for reason, count in reasons.most_common():
        print(f"{count:>3} × {reason}")
    return 0 if summary["passed"] == summary["intents"] else 1


if __name__ == "__main__":
    sys.exit(main())
