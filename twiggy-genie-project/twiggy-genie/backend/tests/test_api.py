import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

SIGNUP = {
    "email": "asha@example.com",
    "password": "correct horse",
    "city": "Bengaluru",
    "diet": "veg",
    "allergens": ["peanut"],
}


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_signup_login_logout(client) -> None:
    created = client.post("/api/auth/signup", json=SIGNUP)
    assert created.status_code == 201
    assert "password" not in created.text
    assert client.post("/api/auth/signup", json=SIGNUP).status_code == 409

    wrong = {"email": SIGNUP["email"], "password": "wrong"}
    unknown = {"email": "nobody@example.com", "password": "wrong"}
    responses = [client.post("/api/auth/login", json=body) for body in (wrong, unknown)]
    assert [r.status_code for r in responses] == [401, 401]
    assert responses[0].json() == responses[1].json()

    login = client.post(
        "/api/auth/login", json={"email": "ASHA@example.com", "password": SIGNUP["password"]}
    )
    headers = bearer(login.json()["token"])
    assert client.get("/api/profile", headers=headers).json()["allergens"] == ["peanut"]
    assert client.post("/api/auth/logout", headers=headers).status_code == 204
    assert client.get("/api/profile", headers=headers).status_code == 401


def test_signup_validation(client) -> None:
    for change in ({"diet": "keto"}, {"city": "Paris"}, {"allergens": ["sesame"]}, {"lat": 12.9},
                   {"password": "short"}, {"lat": 28.6, "lng": 77.2}):  # fmt: skip
        assert client.post("/api/auth/signup", json=SIGNUP | change).status_code == 422, change


def test_everything_needs_a_token(client) -> None:
    for method, path in [
        ("GET", "/api/profile"),
        ("GET", "/api/restaurants"),
        ("GET", "/api/cart"),
        ("POST", "/api/orders/preview"),
        ("POST", "/api/orders"),
        ("GET", "/api/orders/ORD-1/stream"),
        ("POST", "/api/chat"),
        ("GET", "/api/chat/history"),
    ]:
        assert client.request(method, path).status_code == 401, path
        assert client.request(method, path, headers=bearer("nope")).status_code == 401, path


def test_eval_token_contract(client) -> None:
    body = {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 300}
    first, second = (client.post("/api/eval/token", json=body) for _ in range(2))
    assert first.status_code == 200 and list(first.json()) == ["token"]
    assert first.json() != second.json()
    profile = client.get("/api/profile", headers=bearer(first.json()["token"])).json()
    assert (profile["diet"], profile["allergens"], profile["default_budget"]) == (
        "veg",
        ["peanut"],
        300,
    )
    bare = client.post("/api/eval/token", json={"diet": "nonveg", "city": "Pune"})
    assert bare.status_code == 200
    assert client.post("/api/eval/token", json=body | {"diet": "x"}).status_code == 422


def test_eval_token_can_be_turned_off(settings: Settings) -> None:
    settings.enable_eval_token = False
    with TestClient(create_app(settings)) as client:
        response = client.post("/api/eval/token", json={"diet": "veg", "city": "Pune"})
        assert response.status_code == 404


def test_mcp_tokens_can_be_revoked(client, login) -> None:
    headers = login()
    token = client.post("/api/tokens", json={"label": "Inspector"}, headers=headers).json()["token"]
    listed = client.get("/api/tokens", headers=headers)
    assert token not in listed.text and listed.json()[0]["label"] == "Inspector"
    assert client.get("/api/cart", headers=bearer(token)).status_code == 200
    token_id = listed.json()[0]["id"]
    assert client.delete(f"/api/tokens/{token_id}", headers=login()).status_code == 404
    assert client.delete(f"/api/tokens/{token_id}", headers=headers).status_code == 204
    assert client.get("/api/cart", headers=bearer(token)).status_code == 401


def test_order_over_rest(client, login) -> None:
    headers = login()
    assert client.get("/api/restaurants?query=dosa", headers=headers).json()["total_dishes"] > 0
    assert client.get("/api/restaurants/R999/menu", headers=headers).status_code == 404
    item = {"dish_id": "D0001", "quantity": 1}
    assert client.put("/api/cart/items", json=item, headers=headers).status_code == 200
    preview = client.post("/api/orders/preview", json={}, headers=headers).json()
    body = {"confirmation_id": preview["confirmation_id"]}
    placed = client.post("/api/orders", json=body, headers=headers)
    assert placed.status_code == 201
    repeat = client.post("/api/orders", json=body, headers=headers)
    assert (repeat.status_code, repeat.json()["reason"]) == (409, "invalid_confirmation")
    order_id = placed.json()["order_id"]
    assert client.get(f"/api/orders/{order_id}", headers=login()).status_code == 404
    assert len(client.get("/api/orders", headers=headers).json()) == 1
    assert client.post(f"/api/orders/{order_id}/cancel", headers=headers).json()["status"] == (
        "CANCELLED"
    )


def events(body: str) -> list[tuple[str, str]]:
    """(id, event name) for each named SSE event."""
    out = []
    for block in body.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if "event" in fields:
            out.append((fields.get("id", ""), fields["event"]))
    return out


def place(client, headers) -> str:  # type: ignore[no-untyped-def]
    client.put("/api/cart/items", json={"dish_id": "D0001"}, headers=headers)
    preview = client.post("/api/orders/preview", json={}, headers=headers).json()
    body = {"confirmation_id": preview["confirmation_id"]}
    return client.post("/api/orders", json=body, headers=headers).json()["order_id"]


def test_tracking_stream_replays_and_resumes(client, login, clock) -> None:
    headers = login()
    url = f"/api/orders/{place(client, headers)}/stream"
    clock.advance(1000)
    full = client.get(url, headers=headers)
    assert full.headers["content-type"].startswith("text/event-stream")
    assert events(full.text) == [*((str(i), "status") for i in range(1, 6)), ("", "end")]
    resumed = client.get(url, headers=headers | {"Last-Event-ID": "3"})
    assert events(resumed.text) == [("4", "status"), ("5", "status"), ("", "end")]
    assert client.get(url, headers=login()).status_code == 404


def test_tracking_stream_sends_heartbeats_while_quiet(client, login, settings) -> None:
    settings.sse_heartbeat_seconds, settings.sse_max_seconds = 0.03, 0.3
    headers = login()
    url = f"/api/orders/{place(client, headers)}/stream"
    body = client.get(url, headers=headers).text
    assert events(body) == [("1", "status")] and body.count(": heartbeat") >= 2


def test_cors_allows_only_configured_origins(client) -> None:
    def preflight(origin: str):  # type: ignore[no-untyped-def]
        return client.options(
            "/api/chat",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,last-event-id",
            },
        )

    allowed = preflight("http://localhost:5173")
    assert allowed.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "access-control-allow-origin" not in preflight("https://evil.example").headers


def test_login_is_rate_limited(settings: Settings) -> None:
    settings.auth_attempts_per_minute = 3
    with TestClient(create_app(settings)) as client:
        body = {"email": "a@example.com", "password": "x"}
        codes = [client.post("/api/auth/login", json=body).status_code for _ in range(4)]
    assert codes == [401, 401, 401, 429]


def test_health_and_meta(client) -> None:
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/api/meta").json()["genie_ready"] is False


@pytest.mark.parametrize("prefix", ["postgres://", "postgresql://"])
def test_hosted_postgres_urls_use_psycopg(prefix: str) -> None:
    settings = Settings(_env_file=None, database_url=f"{prefix}u:p@host/db?sslmode=require")
    assert settings.database_url == "postgresql+psycopg://u:p@host/db?sslmode=require"
