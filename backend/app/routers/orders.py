
import hashlib
import secrets

from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    BackgroundTasks,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import (
    Cart,
    CartItem,
    Dish,
    Restaurant,
    Profile,
    Order,
    OrderItem,
    OrderConfirmation,
)
from app.schemas.order import (
    OrderPreviewResponse,
    PlaceOrderRequest,
    OrderResponse,
    OrderDetailResponse,
)
from app.security.dependencies import get_current_user
from app.services.order_simulator import simulate_order_progress


router = APIRouter(prefix="/api/orders", tags=["Orders"])

DELIVERY_FEE = 30.0
CONFIRMATION_EXPIRY_MINUTES = 5
HIGH_VALUE_LIMIT = 2000.0


def hash_confirmation_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def validate_dish_preferences(dish: Dish, profile: Profile):

    if profile.diet == "veg" and dish.veg_type != "veg":
        raise HTTPException(
            400,
            f"{dish.name} does not match your vegetarian preference."
        )

    if profile.diet == "jain":
        if dish.veg_type != "veg" or not dish.jain_friendly:
            raise HTTPException(
                400,
                f"{dish.name} is not suitable for your Jain preference."
            )

    if profile.diet == "eggetarian":
        if dish.veg_type not in ["veg", "egg"]:
            raise HTTPException(
                400,
                f"{dish.name} does not match your eggetarian preference."
            )

    user_allergens = {
        str(x).lower() for x in (profile.allergens or [])
    }

    dish_allergens = {
        str(x).lower() for x in (dish.allergens or [])
    }

    unsafe = user_allergens.intersection(dish_allergens)

    if unsafe:
        raise HTTPException(
            400,
            f"{dish.name} contains your allergen(s): "
            + ", ".join(sorted(unsafe))
        )


def validate_budget(total: float, profile: Profile):

    if total > float(profile.budget):
        raise HTTPException(
            400,
            f"Order total ₹{total:.2f} exceeds your profile budget "
            f"of ₹{float(profile.budget):.2f}."
        )


async def get_checkout_data(db, current_user):

    profile = await db.scalar(
        select(Profile).where(Profile.user_id == current_user.id)
    )

    if profile is None:
        raise HTTPException(404, "Profile not found")

    if not profile.address:
        raise HTTPException(
            400,
            "Please add your delivery address in your profile first."
        )

    cart = await db.scalar(
        select(Cart).where(
            Cart.user_id == current_user.id,
            Cart.status == "ACTIVE",
        ).with_for_update()
    )

    if cart is None:
        raise HTTPException(400, "Your cart is empty")

    restaurant = await db.scalar(
        select(Restaurant).where(
            Restaurant.id == cart.restaurant_id
        )
    )

    if restaurant is None:
        raise HTTPException(404, "Restaurant not found")

    if not restaurant.is_open:
        raise HTTPException(
            400,
            "Restaurant is currently closed and cannot accept orders."
        )

    result = await db.execute(
        select(CartItem, Dish)
        .join(Dish, CartItem.dish_id == Dish.id)
        .where(CartItem.cart_id == cart.id)
    )

    rows = result.all()

    if not rows:
        raise HTTPException(400, "Your cart is empty")

    subtotal = 0.0
    items = []

    for cart_item, dish in rows:

        validate_dish_preferences(dish, profile)

        unit_price = float(dish.price)
        item_total = unit_price * cart_item.quantity

        subtotal += item_total

        items.append({
            "dish_id": dish.id,
            "dish_name": dish.name,
            "quantity": cart_item.quantity,
            "unit_price": unit_price,
            "subtotal": round(item_total, 2),
        })

    subtotal = round(subtotal, 2)
    total = round(subtotal + DELIVERY_FEE, 2)

    validate_budget(total, profile)

    return profile, cart, restaurant, rows, items, subtotal, total


# 1. PREVIEW ORDER
@router.post(
    "/preview",
    response_model=OrderPreviewResponse
)
async def preview_order(
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):

    (
        profile,
        cart,
        restaurant,
        rows,
        items,
        subtotal,
        total,
    ) = await get_checkout_data(db, current_user)

    confirmation_token = secrets.token_urlsafe(32)

    confirmation = OrderConfirmation(
        user_id=current_user.id,
        cart_id=cart.id,
        cart_revision=cart.revision,
        token_hash=hash_confirmation_token(confirmation_token),
        expires_at=datetime.now(timezone.utc)
        + timedelta(minutes=CONFIRMATION_EXPIRY_MINUTES),
    )

    db.add(confirmation)
    await db.commit()

    return {
        "confirmation_id": confirmation_token,
        "restaurant_id": restaurant.id,
        "items": items,
        "subtotal": subtotal,
        "delivery_fee": DELIVERY_FEE,
        "total": total,
        "delivery_address": profile.address,
        "expires_in_seconds": CONFIRMATION_EXPIRY_MINUTES * 60,
        "requires_extra_confirmation": total > HIGH_VALUE_LIMIT,
    }


# 2. PLACE ORDER
@router.post(
    "/place",
    response_model=OrderResponse
)
async def place_order(
    data: PlaceOrderRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):

    token_hash = hash_confirmation_token(data.confirmation_id)

    confirmation = await db.scalar(
        select(OrderConfirmation)
        .where(
            OrderConfirmation.token_hash == token_hash,
            OrderConfirmation.user_id == current_user.id,
        )
        .with_for_update()
    )

    if confirmation is None:
        raise HTTPException(400, "Invalid confirmation ID")

    if confirmation.consumed_at is not None:
        raise HTTPException(400, "Confirmation already used")

    now = datetime.now(timezone.utc)

    expires_at = confirmation.expires_at

    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    if expires_at <= now:
        raise HTTPException(400, "Confirmation has expired")

    (
        profile,
        cart,
        restaurant,
        rows,
        items,
        subtotal,
        total,
    ) = await get_checkout_data(db, current_user)

    if cart.id != confirmation.cart_id:
        raise HTTPException(
            400,
            "Cart has changed. Please preview your order again."
        )

    if cart.revision != confirmation.cart_revision:
        raise HTTPException(
            400,
            "Cart has changed. Please preview your order again."
        )

    if total > HIGH_VALUE_LIMIT and not data.confirm_high_value:
        raise HTTPException(
            400,
            "This order exceeds ₹2,000. Please provide explicit "
            "high-value order confirmation."
        )

    order = Order(
        user_id=current_user.id,
        restaurant_id=restaurant.id,
        status="PLACED",
        total_amount=total,
        delivery_address=profile.address,
    )

    db.add(order)
    await db.flush()

    for cart_item, dish in rows:

        db.add(
            OrderItem(
                order_id=order.id,
                dish_id=dish.id,
                dish_name=dish.name,
                unit_price=float(dish.price),
                quantity=cart_item.quantity,
            )
        )

    confirmation.consumed_at = now
    cart.status = "ORDERED"

    await db.commit()
    await db.refresh(order)

    # Automatically progress the order in the background.
    background_tasks.add_task(
        simulate_order_progress,
        str(order.id)
    )

    return {
        "order_id": str(order.id),
        "status": order.status,
        "total_amount": float(order.total_amount),
        "delivery_address": order.delivery_address,
        "message": "Order placed successfully",
    }


# 3. TRACK ORDER
@router.get(
    "/{order_id}",
    response_model=OrderDetailResponse
)
async def track_order(
    order_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):

    order = await db.scalar(
        select(Order).where(
            Order.id == order_id,
            Order.user_id == current_user.id,
        )
    )

    if order is None:
        raise HTTPException(404, "Order not found")

    result = await db.scalars(
        select(OrderItem).where(
            OrderItem.order_id == order.id
        )
    )

    items = result.all()

    return {
        "order_id": str(order.id),
        "restaurant_id": order.restaurant_id,
        "status": order.status,
        "total_amount": float(order.total_amount),
        "delivery_address": order.delivery_address,
        "items": [
            {
                "dish_id": item.dish_id,
                "dish_name": item.dish_name,
                "quantity": item.quantity,
                "unit_price": float(item.unit_price),
                "subtotal": round(
                    float(item.unit_price) * item.quantity, 2
                ),
            }
            for item in items
        ],
    }


# 4. CANCEL ORDER
@router.post("/{order_id}/cancel")
async def cancel_order(
    order_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):

    order = await db.scalar(
        select(Order)
        .where(
            Order.id == order_id,
            Order.user_id == current_user.id,
        )
        .with_for_update()
    )

    if order is None:
        raise HTTPException(404, "Order not found")

    if order.status not in ["PLACED", "ACCEPTED"]:
        raise HTTPException(
            400,
            "Order cannot be cancelled at this stage."
        )

    order.status = "CANCELLED"
    order.status_updated_at = datetime.now(timezone.utc)

    await db.commit()

    return {
        "message": "Order cancelled successfully",
        "order_id": str(order.id),
        "status": order.status,
    }
