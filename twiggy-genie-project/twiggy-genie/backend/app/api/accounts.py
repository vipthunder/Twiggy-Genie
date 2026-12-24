from fastapi import APIRouter, Depends, HTTPException

from app.api.deps import CallerDep, ServicesDep, limit_auth
from app.schemas import (
    AuthOut,
    EvalProfileIn,
    LoginIn,
    ProfileIn,
    ProfileOut,
    SignupIn,
    TokenCreateIn,
    TokenInfo,
    TokenOut,
)

router = APIRouter(prefix="/api", tags=["accounts"])


@router.post("/auth/signup", status_code=201, dependencies=[Depends(limit_auth)])
def signup(body: SignupIn, services: ServicesDep) -> AuthOut:
    token, profile = services.accounts.signup(body)
    return AuthOut(token=token, profile=profile)


@router.post("/auth/login", dependencies=[Depends(limit_auth)])
def login(body: LoginIn, services: ServicesDep) -> AuthOut:
    token, profile = services.accounts.login(body.email, body.password)
    return AuthOut(token=token, profile=profile)


@router.post("/auth/logout", status_code=204)
def logout(caller: CallerDep, services: ServicesDep) -> None:
    services.accounts.logout(caller.token)


@router.get("/profile")
def get_profile(caller: CallerDep, services: ServicesDep) -> ProfileOut:
    return services.accounts.profile(caller.user_id)


@router.put("/profile")
def update_profile(body: ProfileIn, caller: CallerDep, services: ServicesDep) -> ProfileOut:
    return services.accounts.update_profile(caller.user_id, body)


@router.get("/tokens")
def list_tokens(caller: CallerDep, services: ServicesDep) -> list[TokenInfo]:
    return services.accounts.list_tokens(caller.user_id)


@router.post("/tokens", status_code=201)
def create_token(body: TokenCreateIn, caller: CallerDep, services: ServicesDep) -> TokenOut:
    return TokenOut(token=services.accounts.create_mcp_token(caller.user_id, body.label))


@router.delete("/tokens/{token_id}", status_code=204)
def revoke_token(token_id: str, caller: CallerDep, services: ServicesDep) -> None:
    if not services.accounts.revoke_token(caller.user_id, token_id):
        raise HTTPException(404, "You have no token with that ID.")


@router.post("/eval/token")
def eval_token(body: EvalProfileIn, services: ServicesDep) -> TokenOut:
    """Create a fresh user with this profile and return a bearer token for /mcp and the API."""
    if not services.settings.enable_eval_token:
        raise HTTPException(404, "Eval tokens are turned off on this server.")
    return TokenOut(token=services.accounts.create_eval_user(body))
