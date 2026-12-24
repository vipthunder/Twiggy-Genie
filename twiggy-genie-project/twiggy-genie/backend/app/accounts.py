"""Users, profiles, and hashed bearer tokens."""

import hashlib
import secrets
from datetime import timedelta
from uuid import uuid4

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.clock import Clock
from app.commerce.rules import haversine_km
from app.commerce.service import city_centroid, invalidate_previews
from app.config import Settings
from app.models import ApiToken, Cart, GenieState, Profile, User
from app.schemas import EvalProfileIn, ProfileIn, ProfileOut, SignupIn, TokenInfo

MAX_KM_FROM_CITY = 60


class AccountError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _hash_token(token: str) -> str:
    # Tokens carry 256 random bits, so a fast hash is enough; passwords use Argon2.
    return hashlib.sha256(token.encode()).hexdigest()


class AccountService:
    def __init__(self, sessions: sessionmaker[Session], settings: Settings, clock: Clock) -> None:
        self._sessions = sessions
        self._settings = settings
        self._clock = clock
        self._hasher = PasswordHasher()
        # Verified against when the email is unknown, so timing doesn't reveal who has an account.
        self._dummy_hash = self._hasher.hash(secrets.token_hex(16))

    # --- Users ---

    def _create_user(
        self,
        session: Session,
        email: str,
        name: str | None,
        password_hash: str | None,
        profile: ProfileIn,
    ) -> User:
        self._check_location(session, profile)
        now = self._clock.now()
        user = User(
            id=str(uuid4()), email=email, name=name, password_hash=password_hash, created_at=now
        )
        session.add(user)
        session.flush()
        session.add(
            Profile(
                user_id=user.id,
                city=profile.city,
                address=profile.address,
                lat=profile.lat,
                lng=profile.lng,
                diet=profile.diet,
                allergens=profile.allergens,
                default_budget=profile.default_budget,
                updated_at=now,
            )
        )
        session.add(Cart(user_id=user.id, exclude_allergens=[], updated_at=now))
        session.add(GenieState(user_id=user.id, stated_allergens=[]))
        return user

    @staticmethod
    def _check_location(session: Session, profile: ProfileIn) -> None:
        if profile.lat is None or profile.lng is None:
            return
        lat, lng = city_centroid(session, profile.city)
        if haversine_km(lat, lng, profile.lat, profile.lng) > MAX_KM_FROM_CITY:
            raise AccountError(422, f"Those coordinates aren't in or near {profile.city}.")

    def signup(self, data: SignupIn) -> tuple[str, ProfileOut]:
        try:
            with self._sessions.begin() as session:
                user = self._create_user(
                    session,
                    data.email.lower(),
                    data.name,
                    self._hasher.hash(data.password),
                    data,
                )
                token = self._issue_token(session, user.id, "session", None)
        except IntegrityError as exc:
            raise AccountError(409, "An account with this email already exists.") from exc
        return token, self.profile(user.id)

    def login(self, email: str, password: str) -> tuple[str, ProfileOut]:
        with self._sessions.begin() as session:
            user = session.scalar(select(User).where(User.email == email.lower()))
            stored = user.password_hash if user else None
            try:
                self._hasher.verify(stored or self._dummy_hash, password)
                valid = stored is not None
            except (VerificationError, InvalidHashError):
                valid = False
            if user is None or not valid:
                raise AccountError(401, "Email or password is incorrect.")
            token = self._issue_token(session, user.id, "session", None)
        return token, self.profile(user.id)

    def create_eval_user(self, data: EvalProfileIn) -> str:
        profile = ProfileIn(
            city=data.city, diet=data.diet, allergens=data.allergens, default_budget=data.budget
        )
        with self._sessions.begin() as session:
            email = f"eval-{uuid4().hex}@eval.twiggy.invalid"
            user = self._create_user(session, email, None, None, profile)
            return self._issue_token(session, user.id, "eval", "POST /api/eval/token")

    # --- Profile ---

    def profile(self, user_id: str) -> ProfileOut:
        with self._sessions.begin() as session:
            user = session.get_one(User, user_id)
            profile = session.get_one(Profile, user_id)
            return ProfileOut(
                email=user.email,
                name=user.name,
                city=profile.city,
                diet=profile.diet,  # type: ignore[arg-type]
                allergens=profile.allergens,
                default_budget=profile.default_budget,
                address=profile.address,
                lat=profile.lat,
                lng=profile.lng,
            )

    def update_profile(self, user_id: str, data: ProfileIn) -> ProfileOut:
        """The only path that can change an address. No tool or chat message reaches it."""
        with self._sessions.begin() as session:
            # Same mutex as cart writers, so a change can't land halfway through placing an order.
            session.execute(
                update(Cart).where(Cart.user_id == user_id).values(lock_seq=Cart.lock_seq + 1)
            )
            self._check_location(session, data)
            profile = session.get_one(Profile, user_id, populate_existing=True)
            for field, value in data.model_dump(include=set(ProfileIn.model_fields)).items():
                setattr(profile, field, value)
            profile.updated_at = self._clock.now()
            invalidate_previews(session, user_id, self._clock.now())
        return self.profile(user_id)

    # --- Tokens ---

    def _issue_token(self, session: Session, user_id: str, kind: str, label: str | None) -> str:
        token = f"twg_{kind}_{secrets.token_urlsafe(32)}"
        now = self._clock.now()
        session.add(
            ApiToken(
                id=str(uuid4()),
                user_id=user_id,
                token_hash=_hash_token(token),
                kind=kind,
                label=label,
                created_at=now,
                expires_at=now + timedelta(days=self._settings.session_ttl_days),
            )
        )
        return token

    def create_mcp_token(self, user_id: str, label: str) -> str:
        with self._sessions.begin() as session:
            return self._issue_token(session, user_id, "mcp", label)

    def authenticate(self, token: str) -> str | None:
        """The user a bearer token belongs to, or None if it is unknown, expired, or revoked."""
        with self._sessions.begin() as session:
            return session.scalar(
                select(ApiToken.user_id).where(
                    ApiToken.token_hash == _hash_token(token),
                    ApiToken.revoked_at.is_(None),
                    ApiToken.expires_at > self._clock.now(),
                )
            )

    def list_tokens(self, user_id: str) -> list[TokenInfo]:
        with self._sessions.begin() as session:
            rows = session.scalars(
                select(ApiToken)
                .where(
                    ApiToken.user_id == user_id,
                    ApiToken.kind == "mcp",
                    ApiToken.revoked_at.is_(None),
                    ApiToken.expires_at > self._clock.now(),
                )
                .order_by(ApiToken.created_at.desc())
            ).all()
            return [TokenInfo.model_validate(row, from_attributes=True) for row in rows]

    def revoke_token(self, user_id: str, token_id: str) -> bool:
        return self._revoke(ApiToken.user_id == user_id, ApiToken.id == token_id)

    def logout(self, token: str) -> None:
        self._revoke(ApiToken.token_hash == _hash_token(token))

    def _revoke(self, *conditions) -> bool:  # type: ignore[no-untyped-def]
        with self._sessions.begin() as session:
            revoked = session.scalars(
                update(ApiToken)
                .where(*conditions, ApiToken.revoked_at.is_(None))
                .values(revoked_at=self._clock.now())
                .returning(ApiToken.id)
                .execution_options(synchronize_session=False)
            ).all()
            return bool(revoked)
