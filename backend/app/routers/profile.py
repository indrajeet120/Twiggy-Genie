
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import Profile, User
from app.schemas.profile import ProfileUpdate, ProfileResponse
from app.security.dependencies import get_current_user


router = APIRouter(prefix="/api/profile", tags=["Profile"])


@router.get("/me", response_model=ProfileResponse)
async def get_my_profile(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    profile = await db.get(Profile, current_user.id)

    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")

    return ProfileResponse(
        email=current_user.email,
        city=profile.city,
        address=profile.address,
        diet=profile.diet,
        allergens=profile.allergens or [],
        budget=float(profile.budget)
    )


@router.put("/me", response_model=ProfileResponse)
async def update_my_profile(
    data: ProfileUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    profile = await db.get(Profile, current_user.id)

    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")

    updates = data.model_dump(exclude_unset=True)

    if "city" in updates and updates["city"] is not None:
        profile.city = updates["city"].strip()

    if "address" in updates:
        profile.address = (
            updates["address"].strip()
            if updates["address"] else None
        )

    if "diet" in updates and updates["diet"] is not None:
        profile.diet = updates["diet"]

    if "allergens" in updates and updates["allergens"] is not None:
        profile.allergens = sorted(
            set(a.strip().lower() for a in updates["allergens"] if a.strip())
        )

    if "budget" in updates and updates["budget"] is not None:
        profile.budget = Decimal(str(updates["budget"]))

    await db.commit()
    await db.refresh(profile)

    return ProfileResponse(
        email=current_user.email,
        city=profile.city,
        address=profile.address,
        diet=profile.diet,
        allergens=profile.allergens or [],
        budget=float(profile.budget)
    )
