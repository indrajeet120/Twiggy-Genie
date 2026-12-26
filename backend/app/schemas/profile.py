
from pydantic import BaseModel, Field
from typing import Literal


class ProfileUpdate(BaseModel):
    city: str | None = Field(default=None, min_length=2, max_length=100)
    address: str | None = None
    diet: Literal["veg", "jain", "eggetarian", "nonveg"] | None = None
    allergens: list[str] | None = None
    budget: float | None = Field(default=None, gt=0, le=100000)


class ProfileResponse(BaseModel):
    email: str
    city: str
    address: str | None
    diet: str
    allergens: list[str]
    budget: float
