from pydantic import BaseModel


class OrderPreviewResponse(BaseModel):
    confirmation_id: str
    restaurant_id: str
    items: list[dict]
    subtotal: float
    delivery_fee: float
    total: float
    delivery_address: str
    expires_in_seconds: int
    requires_extra_confirmation: bool = False


class PlaceOrderRequest(BaseModel):
    confirmation_id: str
    confirm_high_value: bool = False


class OrderResponse(BaseModel):
    order_id: str
    status: str
    total_amount: float
    delivery_address: str
    message: str


class OrderItemResponse(BaseModel):
    dish_id: str
    dish_name: str
    quantity: int
    unit_price: float
    subtotal: float


class OrderDetailResponse(BaseModel):
    order_id: str
    restaurant_id: str
    status: str
    total_amount: float
    delivery_address: str
    items: list[OrderItemResponse]
