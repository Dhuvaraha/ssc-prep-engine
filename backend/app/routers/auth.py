from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.login_throttle import account_key, get_login_throttle, resolve_client_ip
from app.core.security import create_access_token, hash_password, verify_password
from app.db import get_db
from app.deps import get_current_user
from app.models import User
from app.schemas import (
    AuthResponse,
    LoginRequest,
    PasswordChangeRequest,
    ProfileUpdateRequest,
    RegisterRequest,
    UserOut,
)

router = APIRouter(prefix="/auth", tags=["auth"])
settings = get_settings()


@router.post("/register", response_model=AuthResponse, status_code=201)
def register(payload: RegisterRequest, db: Session = Depends(get_db)):
    if not settings.registration_enabled:
        raise HTTPException(status_code=403, detail="Registration is disabled")
    existing = db.scalar(select(User).where(User.email == payload.email.lower()))
    if existing:
        raise HTTPException(status_code=409, detail="Email already registered")

    user = User(
        email=payload.email.lower(),
        password_hash=hash_password(payload.password),
        display_name=payload.display_name.strip() or None if payload.display_name else None,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return AuthResponse(
        access_token=create_access_token(str(user.id)),
        user=UserOut.model_validate(user),
    )


@router.post("/login", response_model=AuthResponse)
def login(payload: LoginRequest, request: Request, db: Session = Depends(get_db)):
    throttle = get_login_throttle(settings) if settings.login_throttle_enabled else None
    account = account_key(payload.email)
    client_ip = resolve_client_ip(
        request.client.host if request.client else None,
        request.headers.get("x-forwarded-for"),
        settings.trusted_proxy_hops,
    )
    reservation = None
    if throttle is not None:
        # One atomic check-and-count before any password hashing: simultaneous
        # attempts cannot exceed the limit, and a rejected request is not
        # counted again, so the block always lifts after one window.
        reservation, wait = throttle.acquire(account, client_ip)
        if reservation is None:
            raise HTTPException(
                status_code=429,
                detail="Too many failed sign-in attempts. Try again later.",
                headers={"Retry-After": str(wait)},
            )

    wrong_credentials = False
    try:
        user = db.scalar(select(User).where(User.email == payload.email.lower()))
        if not user or not user.is_active or not verify_password(payload.password, user.password_hash):
            wrong_credentials = True
            raise HTTPException(status_code=401, detail="Invalid email or password")
        return AuthResponse(
            access_token=create_access_token(str(user.id)),
            user=UserOut.model_validate(user),
        )
    finally:
        # The slot stays counted only for a wrong password. A correct password
        # or an infrastructure error (for example a database fault) hands it back.
        if reservation is not None and not wrong_credentials:
            throttle.release(reservation)


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)):
    return user



@router.patch("/me", response_model=UserOut)
def update_me(
    payload: ProfileUpdateRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    display_name = payload.display_name.strip() if payload.display_name else None
    user.display_name = display_name or None
    db.commit()
    db.refresh(user)
    return user


@router.post("/change-password", status_code=204)
def change_password(
    payload: PasswordChangeRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not verify_password(payload.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    if payload.current_password == payload.new_password:
        raise HTTPException(status_code=400, detail="New password must be different")
    user.password_hash = hash_password(payload.new_password)
    db.commit()
