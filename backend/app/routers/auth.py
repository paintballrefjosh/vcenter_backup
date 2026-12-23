from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_db
from app.schemas.user import Token, LoginRequest, UserRead, RefreshRequest
from app.services.auth import (
    authenticate_user, create_access_token, create_refresh_token, get_current_user,
    login_limiter, user_from_token,
)
from app.models.user import User

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _tokens(user: User) -> dict:
    return {
        "access_token": create_access_token(user),
        "refresh_token": create_refresh_token(user),
        "token_type": "bearer",
    }


@router.post("/login", response_model=Token)
async def login(body: LoginRequest, request: Request, db: AsyncSession = Depends(get_db)):
    # nginx overwrites X-Real-IP, and the backend is only reachable through nginx
    address = request.headers.get("x-real-ip") or (request.client.host if request.client else "")
    wait = login_limiter.seconds_blocked(address, body.username)
    if wait:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed sign-ins. Try again in {-(-wait // 60)} minute(s).",
            headers={"Retry-After": str(wait)},
        )
    user = await authenticate_user(db, body.username, body.password)
    if not user:
        login_limiter.record_failure(address, body.username)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    login_limiter.record_success(address, body.username)
    return _tokens(user)


@router.post("/refresh", response_model=Token)
async def refresh_token(body: RefreshRequest, db: AsyncSession = Depends(get_db)):
    user = await user_from_token(db, body.refresh_token, "refresh")
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token",
        )
    return _tokens(user)


@router.get("/me", response_model=UserRead)
async def get_me(current_user: User = Depends(get_current_user)):
    return current_user
