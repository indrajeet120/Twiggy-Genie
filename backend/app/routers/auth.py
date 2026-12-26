
import secrets
import uuid
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import User, Profile
from app.schemas.auth import (
    SignupRequest,
    LoginRequest,
    AuthResponse,
    UserResponse,
    EvalTokenRequest,
    EvalTokenResponse,
)
from app.security.password import hash_password, verify_password
from app.security.token import create_access_token


router = APIRouter(prefix="/api/auth", tags=["Authentication"])
eval_router = APIRouter(prefix="/api/eval", tags=["Evaluation"])


@router.post(
    "/signup",
    response_model=AuthResponse,
    status_code=status.HTTP_201_CREATED
)
async def signup(
    data: SignupRequest,
    db: AsyncSession = Depends(get_db)
):
    email = str(data.email).lower().strip()

    existing_user = await db.scalar(
        select(User).where(User.email == email)
    )

    if existing_user:
        raise HTTPException(
            status_code=409,
            detail="Email already registered"
        )

    user = User(
        email=email,
        password_hash=hash_password(data.password)
    )

    profile = Profile(
        user=user,
        city=data.city.strip(),
        diet=data.diet,
        allergens=sorted(set(a.strip().lower() for a in data.allergens if a.strip())),
        budget=Decimal(str(data.budget))
    )

    db.add(user)
    db.add(profile)

    try:
        await db.commit()
        await db.refresh(user)
        await db.refresh(profile)
    except Exception:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Could not create account. Email may already exist."
        )

    token = create_access_token(str(user.id))

    return AuthResponse(
        access_token=token,
        user=UserResponse(
            id=str(user.id),
            email=user.email,
            city=profile.city,
            diet=profile.diet,
            allergens=profile.allergens or [],
            budget=float(profile.budget)
        )
    )


@router.post("/login", response_model=AuthResponse)
async def login(
    data: LoginRequest,
    db: AsyncSession = Depends(get_db)
):
    email = str(data.email).lower().strip()

    user = await db.scalar(
        select(User).where(User.email == email)
    )

    if not user or not verify_password(
        data.password,
        user.password_hash
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid email or password"
        )

    profile = await db.scalar(
        select(Profile).where(Profile.user_id == user.id)
    )

    if not profile:
        raise HTTPException(
            status_code=500,
            detail="User profile not found"
        )

    token = create_access_token(str(user.id))

    return AuthResponse(
        access_token=token,
        user=UserResponse(
            id=str(user.id),
            email=user.email,
            city=profile.city,
            diet=profile.diet,
            allergens=profile.allergens or [],
            budget=float(profile.budget)
        )
    )


@eval_router.post(
    "/token",
    response_model=EvalTokenResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_eval_token(
    data: EvalTokenRequest,
    db: AsyncSession = Depends(get_db),
):
    city = data.city.strip()
    address = (
        data.address.strip()
        if data.address and data.address.strip()
        else f"Evaluation Delivery Address, {city}"
    )

    user = User(
        email=f"eval-{uuid.uuid4().hex}@eval.twiggy.local",
        password_hash=hash_password(secrets.token_urlsafe(24)),
    )
    profile = Profile(
        user=user,
        city=city,
        address=address,
        diet=data.diet,
        allergens=sorted(
            set(a.strip().lower() for a in data.allergens if a.strip())
        ),
        budget=Decimal(str(data.budget)),
    )

    db.add(user)
    db.add(profile)
    await db.commit()
    await db.refresh(user)

    return EvalTokenResponse(token=create_access_token(str(user.id)))
