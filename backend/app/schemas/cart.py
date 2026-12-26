from pydantic import BaseModel, Field


class AddToCartRequest(BaseModel):
    restaurant_id: str
    dish_id: str
    quantity: int = Field(default=1, ge=1, le=20)


class CartItemResponse(BaseModel):
    id: str
    dish_id: str
    dish_name: str
    quantity: int
    unit_price: float
    subtotal: float


class CartResponse(BaseModel):
    id: str
    restaurant_id: str | None
    items: list[CartItemResponse]
    total: float