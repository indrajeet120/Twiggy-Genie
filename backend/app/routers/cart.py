

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import Cart, CartItem, Dish, Restaurant, Profile
from app.schemas.cart import (
    AddToCartRequest,
    CartResponse,
)
from app.routers.restaurants import dish_matches_preferences
from app.security.dependencies import get_current_user

from pydantic import BaseModel, Field

MAX_ITEM_QUANTITY = 20


class UpdateCartItemRequest(BaseModel):
    quantity: int = Field(gt=0, le=MAX_ITEM_QUANTITY)

router = APIRouter(prefix="/api/cart", tags=["Cart"])


async def build_cart_response(db: AsyncSession, cart: Cart):
    result = await db.execute(
        select(CartItem, Dish)
        .join(Dish, CartItem.dish_id == Dish.id)
        .where(CartItem.cart_id == cart.id)
    )

    items = []
    total = 0.0

    for cart_item, dish in result.all():
        unit_price = float(dish.price)
        subtotal = unit_price * cart_item.quantity
        total += subtotal

        items.append({
            "id": str(cart_item.id),
            "dish_id": dish.id,
            "dish_name": dish.name,
            "quantity": cart_item.quantity,
            "unit_price": unit_price,
            "subtotal": subtotal,
        })

    return {
        "id": str(cart.id),
        "restaurant_id": cart.restaurant_id,
        "items": items,
        "total": total,
    }


@router.post("/items", response_model=CartResponse)
async def add_to_cart(
    data: AddToCartRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    profile = await db.scalar(
        select(Profile).where(Profile.user_id == current_user.id)
    )

    if profile is None:
        raise HTTPException(404, "Profile not found")

    restaurant = await db.scalar(
        select(Restaurant).where(Restaurant.id == data.restaurant_id)
    )

    if restaurant is None:
        raise HTTPException(404, "Restaurant not found")

    if not restaurant.is_open:
        raise HTTPException(400, "Restaurant is currently closed")

    dish = await db.scalar(
        select(Dish).where(
            Dish.id == data.dish_id,
            Dish.restaurant_id == data.restaurant_id,
        )
    )

    if dish is None:
        raise HTTPException(404, "Dish not found in this restaurant")

    if profile.diet == "veg" and dish.veg_type != "veg":
        raise HTTPException(400, "Dish does not match vegetarian diet")

    if profile.diet == "jain" and (
        dish.veg_type != "veg" or not dish.jain_friendly
    ):
        raise HTTPException(400, "Dish is not Jain-friendly")

    if profile.diet == "eggetarian" and dish.veg_type not in ["veg", "egg"]:
        raise HTTPException(400, "Dish does not match eggetarian diet")

    if not dish_matches_preferences(dish, profile):
        raise HTTPException(400, "Dish contains an allergen from your profile")

    cart = await db.scalar(
        select(Cart).where(
            Cart.user_id == current_user.id,
            Cart.status == "ACTIVE",
        )
    )

    if cart is None:
        cart = Cart(
            user_id=current_user.id,
            restaurant_id=data.restaurant_id,
            status="ACTIVE",
            revision=1,
        )
        db.add(cart)
        await db.flush()

    elif cart.restaurant_id != data.restaurant_id:
        raise HTTPException(
            400,
            "Your cart contains items from another restaurant."
        )

    cart_item = await db.scalar(
        select(CartItem).where(
            CartItem.cart_id == cart.id,
            CartItem.dish_id == dish.id,
        )
    )

    if cart_item:
        new_quantity = cart_item.quantity + data.quantity
        if new_quantity > MAX_ITEM_QUANTITY:
            raise HTTPException(
                400,
                f"Maximum quantity per dish is {MAX_ITEM_QUANTITY}.",
            )
        cart_item.quantity = new_quantity
    else:
        db.add(
            CartItem(
                cart_id=cart.id,
                dish_id=dish.id,
                quantity=data.quantity,
            )
        )

    cart.revision += 1

    await db.commit()
    await db.refresh(cart)

    return await build_cart_response(db, cart)


@router.get("", response_model=CartResponse)
async def view_cart(
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    cart = await db.scalar(
        select(Cart).where(
            Cart.user_id == current_user.id,
            Cart.status == "ACTIVE",
        )
    )

    if cart is None:
        return {
            "id": str(UUID(int=0)),
            "restaurant_id": None,
            "items": [],
            "total": 0,
        }

    return await build_cart_response(db, cart)


@router.patch("/items/{item_id}", response_model=CartResponse)
async def update_cart_item(
    item_id: UUID,
    data: UpdateCartItemRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    # Find active cart
    cart = await db.scalar(
        select(Cart).where(
            Cart.user_id == current_user.id,
            Cart.status == "ACTIVE",
        )
    )

    if cart is None:
        raise HTTPException(404, "Active cart not found")

    # Find item belonging to this user's cart
    item = await db.scalar(
        select(CartItem).where(
            CartItem.id == item_id,
            CartItem.cart_id == cart.id,
        )
    )

    if item is None:
        raise HTTPException(404, "Cart item not found")

    # Update quantity
    item.quantity = data.quantity

    # Increment revision to invalidate old cart previews
    cart.revision += 1

    await db.commit()
    await db.refresh(cart)

    return await build_cart_response(db, cart)


@router.delete("/items/{item_id}")
async def remove_cart_item(
    item_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    cart = await db.scalar(
        select(Cart).where(
            Cart.user_id == current_user.id,
            Cart.status == "ACTIVE",
        )
    )

    if cart is None:
        raise HTTPException(404, "Cart not found")

    item = await db.scalar(
        select(CartItem).where(
            CartItem.id == item_id,
            CartItem.cart_id == cart.id,
        )
    )

    if item is None:
        raise HTTPException(404, "Cart item not found")

    await db.delete(item)
    cart.revision += 1

    await db.commit()

    return {"message": "Item removed from cart"}
