

from pydantic import BaseModel
from typing import Optional


class DishResponse(BaseModel):
    id: str
    name: str
    veg_type: str
    jain_friendly: bool
    spice_level: int
    allergens: list[str]
    price: float
    prep_minutes: int
    rating: float

    class Config:
        from_attributes = True


class RestaurantResponse(BaseModel):
    id: str
    name: str
    city: str
    cuisine: str
    description: Optional[str] = None
    rating: float
    is_open: bool
    price_band: int

    # Optional delivery information
    distance_km: Optional[float] = None
    estimated_delivery_minutes: Optional[int] = None

    class Config:
        from_attributes = True


class RestaurantSearchResponse(BaseModel):
    total: int
    restaurants: list[RestaurantResponse]
