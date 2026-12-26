import logging

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.service import chat_with_genie
from app.database import get_db
from app.models import Profile, User
from app.security.dependencies import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/agent",
    tags=["Genie AI Agent"]
)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=3000)
    session_id: str | None = None


@router.post("/chat")
async def agent_chat(
    request: ChatRequest,
    authorization: str | None = Header(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="Bearer token is required."
        )

    access_token = authorization.split(" ", 1)[1].strip()

    profile = await db.get(Profile, current_user.id)
    user_profile = None
    if profile is not None:
        user_profile = {
            "city": profile.city,
            "diet": profile.diet,
            "allergens": profile.allergens or [],
            "budget": float(profile.budget),
        }

    try:
        return await chat_with_genie(
            access_token=access_token,
            user_message=request.message,
            session_id=request.session_id,
            user_id=str(current_user.id),
            user_profile=user_profile,
        )

    except PermissionError as exc:
        raise HTTPException(
            status_code=403,
            detail=str(exc)
        )

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc)
        )

    except Exception:
        logger.exception("Genie Agent endpoint error")
        raise HTTPException(
            status_code=500,
            detail="Genie Agent request failed."
        )