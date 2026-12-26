
from pydantic import BaseModel, EmailStr, Field
from typing import Literal


class SignupRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    city: str = Field(min_length=2, max_length=100)
    diet: Literal["veg", "jain", "eggetarian", "nonveg"] = "veg"
    allergens: list[str] = Field(default_factory=list)
    budget: float = Field(default=500, gt=0, le=100000)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class UserResponse(BaseModel):
    id: str
    email: EmailStr
    city: str
    diet: str
    allergens: list[str]
    budget: float


class AuthResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserResponse


class EvalTokenRequest(BaseModel):
    diet: Literal["veg", "jain", "eggetarian", "nonveg"] = "veg"
    allergens: list[str] = Field(default_factory=list)
    city: str = Field(min_length=2, max_length=100)
    budget: float = Field(default=500, gt=0, le=100000)
    address: str | None = None


class EvalTokenResponse(BaseModel):
    token: str
