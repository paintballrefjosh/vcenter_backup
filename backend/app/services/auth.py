import asyncio
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from jose import JWTError, jwt
from passlib.context import CryptContext
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.config import settings
from app.database import get_db
from app.models.user import User

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)


def _create_token(user: User, kind: str, lifetime: timedelta) -> str:
    return jwt.encode(
        {
            "sub": user.username,
            "type": kind,
            "ver": user.token_version,
            "exp": datetime.now(timezone.utc) + lifetime,
        },
        settings.SECRET_KEY, algorithm=settings.ALGORITHM,
    )


def create_access_token(user: User) -> str:
    return _create_token(user, "access", timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES))


def create_refresh_token(user: User) -> str:
    return _create_token(user, "refresh", timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS))


async def user_from_token(db: AsyncSession, token: str, kind: str) -> Optional[User]:
    """The active user a token belongs to, or None if it isn't valid for this use."""
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
    except JWTError:
        return None
    if payload.get("type") != kind or not payload.get("sub"):
        return None
    result = await db.execute(select(User).where(User.username == payload["sub"]))
    user = result.scalar_one_or_none()
    # Tokens issued before versions existed count as version 0
    if not user or not user.is_active or payload.get("ver", 0) != user.token_version:
        return None
    return user


async def get_current_user(
    token: str = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    user = await user_from_token(db, token, "access")
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def get_current_admin(current_user: User = Depends(get_current_user)) -> User:
    if not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can do this",
        )
    return current_user


# Checked when the username is unknown, so that takes as long as a wrong password
_DUMMY_HASH = pwd_context.hash("no such user")


async def authenticate_user(db: AsyncSession, username: str, password: str) -> Optional[User]:
    result = await db.execute(select(User).where(User.username == username))
    user = result.scalar_one_or_none()
    hashed = user.hashed_password if user else _DUMMY_HASH
    # bcrypt is slow on purpose; keep it off the event loop
    ok = await asyncio.get_running_loop().run_in_executor(None, verify_password, password, hashed)
    return user if user and ok and user.is_active else None


class LoginLimiter:
    """
    Blocks sign-ins after repeated failures: per address and username, plus a
    higher limit per address to stop one password being tried on many users.
    Kept in memory, so a restart clears it.
    """
    WINDOW = 15 * 60
    MAX_PER_USER = 5
    MAX_PER_ADDRESS = 20

    def __init__(self):
        self._failures: dict[tuple, list[float]] = {}

    @classmethod
    def _limits(cls, address: str, username: str) -> dict[tuple, int]:
        return {(address, username.lower()): cls.MAX_PER_USER, (address,): cls.MAX_PER_ADDRESS}

    def seconds_blocked(self, address: str, username: str) -> int:
        now, wait = time.monotonic(), 0.0
        for key, limit in self._limits(address, username).items():
            recent = [t for t in self._failures.get(key, []) if now - t < self.WINDOW]
            if len(recent) >= limit:
                wait = max(wait, recent[-limit] + self.WINDOW - now)
        return math.ceil(wait)

    def record_failure(self, address: str, username: str) -> None:
        now = time.monotonic()
        if len(self._failures) > 10_000:  # don't let made-up usernames use up memory
            self._failures = {k: v for k, v in self._failures.items() if now - v[-1] < self.WINDOW}
        for key in self._limits(address, username):
            self._failures[key] = [
                t for t in self._failures.get(key, []) if now - t < self.WINDOW] + [now]

    def record_success(self, address: str, username: str) -> None:
        self._failures.pop((address, username.lower()), None)


login_limiter = LoginLimiter()
