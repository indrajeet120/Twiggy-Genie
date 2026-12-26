import asyncio
import secrets
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

import jwt
from pydantic import BaseModel
from sqlalchemy import select

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from app.database import AsyncSessionLocal
from app.models import (
    Cart,
    CartItem,
    Dish,
    Order,
    OrderConfirmation,
    OrderItem,
    Profile,
    Restaurant,
    User,
)
from app.routers.orders import (
    CONFIRMATION_EXPIRY_MINUTES,
    DELIVERY_FEE,
    HIGH_VALUE_LIMIT,
    hash_confirmation_token,
)
from app.routers.restaurants import (
    calculate_distance_km,
    dish_matches_preferences,
    dish_matches_veg_filter,
    estimate_eta_minutes,
)
from app.security.token import decode_access_token
from app.services.order_simulator import simulate_order_progress


mcp = FastMCP(
    "Twiggy Genie",
    stateless_http=True,
    json_response=False,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[
            "twiggy-genie-p8i2.onrender.com",
            "twiggy-genie-p8i2.onrender.com:*",
            "127.0.0.1:*",
            "localhost:*",
        ],
        allowed_origins=[
            "https://twiggy-genie-p8i2.onrender.com",
            "http://127.0.0.1:*",
            "http://localhost:*",
        ],
    ),
)

current_user_id = ContextVar("current_user_id", default=None)
_BACKGROUND_TASKS: set[asyncio.Task] = set()
MAX_ITEM_QUANTITY = 20


# --------------------------------------------------
# TYPED OUTPUT SCHEMAS
# --------------------------------------------------

class MatchingDishSummary(BaseModel):
    id: str
    name: str
    price: float
    veg_type: str
    jain_friendly: bool
    spice_level: int
    prep_minutes: int
    rating: float


class RestaurantSummary(BaseModel):
    id: str
    name: str
    city: str
    cuisine: str
    rating: float
    is_open: bool
    price_band: int
    distance_km: Optional[float] = None
    estimated_delivery_minutes: Optional[int] = None
    matching_dishes: list[MatchingDishSummary]


class SearchRestaurantsOutput(BaseModel):
    total: int
    city: str
    max_dish_price: float
    restaurants: list[RestaurantSummary]
    message: str


class MenuDishItem(BaseModel):
    id: str
    name: str
    veg_type: str
    jain_friendly: bool
    spice_level: int
    allergens: list[str]
    price: float
    prep_minutes: int
    rating: float


class GetMenuOutput(BaseModel):
    restaurant_id: str
    restaurant_name: str
    is_open: bool
    dishes: list[MenuDishItem]


class AddToCartOutput(BaseModel):
    message: str
    dish: str
    quantity_added: int
    cart_revision: int


class CartItemSummary(BaseModel):
    dish_id: str
    dish_name: str
    quantity: int
    unit_price: float
    subtotal: float


class ViewCartOutput(BaseModel):
    cart_id: Optional[str] = None
    restaurant_id: Optional[str] = None
    items: list[CartItemSummary]
    subtotal: float
    delivery_fee: float
    total: float
    message: Optional[str] = None


class PreviewOrderOutput(BaseModel):
    confirmation_id: str
    restaurant_id: str
    items: list[CartItemSummary]
    subtotal: float
    delivery_fee: float
    total: float
    delivery_address: str
    expires_in_seconds: int
    requires_extra_confirmation: bool
    message: str


class PlaceOrderOutput(BaseModel):
    order_id: str
    status: str
    total_amount: float
    delivery_address: str
    message: str


class TrackOrderItem(BaseModel):
    dish_id: str
    dish_name: str
    quantity: int
    unit_price: float


class TrackOrderOutput(BaseModel):
    order_id: str
    restaurant_id: str
    status: str
    total_amount: float
    delivery_address: str
    items: list[TrackOrderItem]


class CancelOrderOutput(BaseModel):
    order_id: str
    status: str
    message: str


# --------------------------------------------------
# SHARED HELPERS
# --------------------------------------------------

def get_authenticated_user_id() -> UUID:
    user_id = current_user_id.get()
    if not user_id:
        raise ValueError("Authentication required")
    return UUID(user_id)


async def get_profile(db, user_id):
    profile = await db.scalar(
        select(Profile).where(Profile.user_id == user_id)
    )
    if profile is None:
        raise ValueError("User profile not found")
    return profile


async def get_active_cart(db, user_id, for_update: bool = False):
    query = select(Cart).where(
        Cart.user_id == user_id,
        Cart.status == "ACTIVE",
    )
    if for_update:
        query = query.with_for_update()
    return await db.scalar(query)


async def get_cart_rows(db, cart_id):
    result = await db.execute(
        select(CartItem, Dish)
        .join(Dish, CartItem.dish_id == Dish.id)
        .where(CartItem.cart_id == cart_id)
    )
    return result.all()


def validate_dish(dish, profile):
    if not dish_matches_preferences(dish, profile):
        raise ValueError(
            f"{dish.name} does not match your diet or allergen preferences."
        )


async def validate_checkout(db, user_id, cart):
    profile = await get_profile(db, user_id)

    if not profile.address:
        raise ValueError("Please add a delivery address first.")

    restaurant = await db.scalar(
        select(Restaurant).where(Restaurant.id == cart.restaurant_id)
    )
    if restaurant is None:
        raise ValueError("Restaurant not found.")

    if not restaurant.is_open:
        raise ValueError("Restaurant is currently closed.")

    rows = await get_cart_rows(db, cart.id)
    if not rows:
        raise ValueError("Your cart is empty.")

    subtotal = 0.0
    items: list[CartItemSummary] = []

    for cart_item, dish in rows:
        validate_dish(dish, profile)
        price = float(dish.price)
        item_total = price * cart_item.quantity
        subtotal += item_total
        items.append(
            CartItemSummary(
                dish_id=dish.id,
                dish_name=dish.name,
                quantity=cart_item.quantity,
                unit_price=price,
                subtotal=round(item_total, 2),
            )
        )

    subtotal = round(subtotal, 2)
    total = round(subtotal + DELIVERY_FEE, 2)

    if total > float(profile.budget):
        raise ValueError(
            f"Order total ₹{total:.2f} exceeds your "
            f"budget ₹{float(profile.budget):.2f}."
        )

    return profile, restaurant, rows, items, subtotal, total


# --------------------------------------------------
# TOOL 1: SEARCH RESTAURANTS
# --------------------------------------------------

@mcp.tool()
async def search_restaurants(
    city: str = "",
    cuisine: str = "",
    veg_type: str = "",
    max_price: float = 0,
    min_rating: float = 0,
    min_spice_level: int = 0,
    max_eta_minutes: int = 0,
    customer_lat: Optional[float] = None,
    customer_lng: Optional[float] = None,
    open_only: bool = True,
) -> SearchRestaurantsOutput:
    """Find restaurants and return matching safe dishes with actual prices, spice level, and prep time."""

    user_id = get_authenticated_user_id()

    if (customer_lat is None) != (customer_lng is None):
        raise ValueError("Provide both customer_lat and customer_lng.")

    normalized_veg_type = veg_type.strip().lower() or None
    if normalized_veg_type and normalized_veg_type not in {"veg", "egg", "nonveg", "jain"}:
        raise ValueError("veg_type must be one of: veg, egg, nonveg, jain.")

    async with AsyncSessionLocal() as db:
        profile = await get_profile(db, user_id)
        selected_city = city.strip() or profile.city
        effective_max_price = (
            max_price if max_price > 0 else float(profile.budget)
        )

        query = select(Restaurant)
        if selected_city:
            query = query.where(Restaurant.city.ilike(selected_city))
        if cuisine.strip():
            query = query.where(Restaurant.cuisine.ilike(f"%{cuisine.strip()}%"))
        if min_rating > 0:
            query = query.where(Restaurant.rating >= min_rating)
        if open_only:
            query = query.where(Restaurant.is_open.is_(True))

        restaurant_result = await db.scalars(
            query.order_by(Restaurant.rating.desc()).limit(30)
        )
        candidate_restaurants = restaurant_result.all()
        if not candidate_restaurants:
            return SearchRestaurantsOutput(
                total=0,
                city=selected_city,
                max_dish_price=effective_max_price,
                restaurants=[],
                message="No restaurants found for these filters.",
            )

        restaurant_ids = [r.id for r in candidate_restaurants]
        dish_query = select(Dish).where(
            Dish.restaurant_id.in_(restaurant_ids),
            Dish.price <= effective_max_price,
        )
        if min_spice_level > 0:
            dish_query = dish_query.where(Dish.spice_level >= min_spice_level)

        dish_result = await db.scalars(
            dish_query.order_by(Dish.restaurant_id, Dish.rating.desc(), Dish.price.asc())
        )

        dishes_by_restaurant: dict[str, list[Dish]] = {}
        for dish in dish_result.all():
            if dish_matches_preferences(dish, profile) and dish_matches_veg_filter(
                dish, normalized_veg_type
            ):
                dishes_by_restaurant.setdefault(dish.restaurant_id, []).append(dish)

        matches: list[RestaurantSummary] = []
        for restaurant in candidate_restaurants:
            safe_dishes = dishes_by_restaurant.get(restaurant.id, [])
            if not safe_dishes:
                continue

            distance_km = None
            eta_minutes = None
            if customer_lat is not None and customer_lng is not None:
                distance_km = calculate_distance_km(
                    customer_lat, customer_lng, restaurant.lat, restaurant.lng
                )
                min_prep = min(d.prep_minutes for d in safe_dishes)
                eta_minutes = estimate_eta_minutes(distance_km, min_prep)
                if max_eta_minutes > 0 and eta_minutes > max_eta_minutes:
                    continue
            elif max_eta_minutes > 0:
                safe_dishes = [d for d in safe_dishes if d.prep_minutes <= max_eta_minutes]
                if not safe_dishes:
                    continue

            matches.append(
                RestaurantSummary(
                    id=restaurant.id,
                    name=restaurant.name,
                    city=restaurant.city,
                    cuisine=restaurant.cuisine,
                    rating=float(restaurant.rating),
                    is_open=restaurant.is_open,
                    price_band=restaurant.price_band,
                    distance_km=round(distance_km, 2) if distance_km is not None else None,
                    estimated_delivery_minutes=eta_minutes,
                    matching_dishes=[
                        MatchingDishSummary(
                            id=dish.id,
                            name=dish.name,
                            price=float(dish.price),
                            veg_type=dish.veg_type,
                            jain_friendly=dish.jain_friendly,
                            spice_level=dish.spice_level,
                            prep_minutes=dish.prep_minutes,
                            rating=float(dish.rating),
                        )
                        for dish in safe_dishes[:3]
                    ],
                )
            )
            if len(matches) >= 5:
                break

        return SearchRestaurantsOutput(
            total=len(matches),
            city=selected_city,
            max_dish_price=effective_max_price,
            restaurants=matches,
            message=(
                "Only dishes matching the user's saved dietary and "
                "allergen preferences are included."
            ),
        )


# --------------------------------------------------
# TOOL 2: GET MENU
# --------------------------------------------------

@mcp.tool()
async def get_menu(restaurant_id: str) -> GetMenuOutput:
    """Get a restaurant menu filtered by the user's dietary and allergen preferences."""

    user_id = get_authenticated_user_id()

    async with AsyncSessionLocal() as db:
        profile = await get_profile(db, user_id)

        restaurant = await db.scalar(
            select(Restaurant).where(Restaurant.id == restaurant_id)
        )
        if restaurant is None:
            raise ValueError("Restaurant not found.")

        result = await db.scalars(
            select(Dish).where(Dish.restaurant_id == restaurant_id)
        )
        dishes = [
            dish for dish in result.all()
            if dish_matches_preferences(dish, profile)
        ]

        return GetMenuOutput(
            restaurant_id=restaurant.id,
            restaurant_name=restaurant.name,
            is_open=restaurant.is_open,
            dishes=[
                MenuDishItem(
                    id=dish.id,
                    name=dish.name,
                    veg_type=dish.veg_type,
                    jain_friendly=dish.jain_friendly,
                    spice_level=dish.spice_level,
                    allergens=dish.allergens or [],
                    price=float(dish.price),
                    prep_minutes=dish.prep_minutes,
                    rating=float(dish.rating),
                )
                for dish in dishes
            ],
        )


# --------------------------------------------------
# TOOL 3: ADD TO CART
# --------------------------------------------------

@mcp.tool()
async def add_to_cart(
    restaurant_id: str,
    dish_id: str,
    quantity: int = 1,
) -> AddToCartOutput:
    """Add a dish to the authenticated user's cart."""

    user_id = get_authenticated_user_id()

    if quantity < 1 or quantity > MAX_ITEM_QUANTITY:
        raise ValueError(f"Quantity must be between 1 and {MAX_ITEM_QUANTITY}.")

    async with AsyncSessionLocal() as db:
        profile = await get_profile(db, user_id)

        restaurant = await db.scalar(
            select(Restaurant).where(Restaurant.id == restaurant_id)
        )
        if restaurant is None:
            raise ValueError("Restaurant not found.")

        if not restaurant.is_open:
            raise ValueError("Restaurant is currently closed.")

        dish = await db.scalar(
            select(Dish).where(
                Dish.id == dish_id,
                Dish.restaurant_id == restaurant_id,
            )
        )
        if dish is None:
            raise ValueError("Dish not found in this restaurant.")

        validate_dish(dish, profile)

        cart = await get_active_cart(db, user_id, for_update=True)

        if cart and cart.restaurant_id != restaurant_id:
            raise ValueError(
                "Your cart contains another restaurant. "
                "Clear or complete that cart first."
            )

        if cart is None:
            cart = Cart(
                user_id=user_id,
                restaurant_id=restaurant_id,
                status="ACTIVE",
                revision=1,
            )
            db.add(cart)
            await db.flush()

        existing_item = await db.scalar(
            select(CartItem).where(
                CartItem.cart_id == cart.id,
                CartItem.dish_id == dish_id,
            )
        )

        if existing_item:
            new_quantity = existing_item.quantity + quantity
            if new_quantity > MAX_ITEM_QUANTITY:
                raise ValueError(f"Maximum quantity per dish is {MAX_ITEM_QUANTITY}.")
            existing_item.quantity = new_quantity
        else:
            db.add(
                CartItem(
                    cart_id=cart.id,
                    dish_id=dish_id,
                    quantity=quantity,
                )
            )

        cart.revision += 1
        await db.commit()

        return AddToCartOutput(
            message="Item added to cart.",
            dish=dish.name,
            quantity_added=quantity,
            cart_revision=cart.revision,
        )


# --------------------------------------------------
# TOOL 4: VIEW CART
# --------------------------------------------------

@mcp.tool()
async def view_cart() -> ViewCartOutput:
    """View the authenticated user's active cart."""

    user_id = get_authenticated_user_id()

    async with AsyncSessionLocal() as db:
        cart = await get_active_cart(db, user_id)

        if cart is None:
            return ViewCartOutput(
                items=[],
                subtotal=0.0,
                delivery_fee=0.0,
                total=0.0,
                message="Your cart is empty.",
            )

        rows = await get_cart_rows(db, cart.id)
        items: list[CartItemSummary] = []
        subtotal = 0.0

        for cart_item, dish in rows:
            unit_price = float(dish.price)
            item_total = unit_price * cart_item.quantity
            subtotal += item_total
            items.append(
                CartItemSummary(
                    dish_id=dish.id,
                    dish_name=dish.name,
                    quantity=cart_item.quantity,
                    unit_price=unit_price,
                    subtotal=round(item_total, 2),
                )
            )

        subtotal = round(subtotal, 2)
        fee = DELIVERY_FEE if items else 0.0
        return ViewCartOutput(
            cart_id=str(cart.id),
            restaurant_id=cart.restaurant_id,
            items=items,
            subtotal=subtotal,
            delivery_fee=fee,
            total=round(subtotal + fee, 2) if items else 0.0,
        )


# --------------------------------------------------
# TOOL 5: PREVIEW ORDER
# --------------------------------------------------

@mcp.tool()
async def preview_order() -> PreviewOrderOutput:
    """Preview the cart and generate a short-lived confirmation ID. Does not place an order."""

    user_id = get_authenticated_user_id()

    async with AsyncSessionLocal() as db:
        cart = await get_active_cart(db, user_id, for_update=True)
        if cart is None:
            raise ValueError("Your cart is empty.")

        profile, restaurant, _rows, items, subtotal, total = await validate_checkout(
            db, user_id, cart
        )

        confirmation_token = secrets.token_urlsafe(32)
        confirmation = OrderConfirmation(
            user_id=user_id,
            cart_id=cart.id,
            cart_revision=cart.revision,
            token_hash=hash_confirmation_token(confirmation_token),
            expires_at=datetime.now(timezone.utc)
            + timedelta(minutes=CONFIRMATION_EXPIRY_MINUTES),
        )
        db.add(confirmation)
        await db.commit()

        return PreviewOrderOutput(
            confirmation_id=confirmation_token,
            restaurant_id=restaurant.id,
            items=items,
            subtotal=subtotal,
            delivery_fee=DELIVERY_FEE,
            total=total,
            delivery_address=profile.address,
            expires_in_seconds=CONFIRMATION_EXPIRY_MINUTES * 60,
            requires_extra_confirmation=total > HIGH_VALUE_LIMIT,
            message="Review this order. Do not place it until the user explicitly confirms.",
        )


# --------------------------------------------------
# TOOL 6: PLACE ORDER
# --------------------------------------------------

@mcp.tool()
async def place_order(
    confirmation_id: str,
    confirm_high_value: bool = False,
) -> PlaceOrderOutput:
    """Place an order only with a valid, unused, unexpired preview confirmation ID and explicit user approval."""

    user_id = get_authenticated_user_id()

    async with AsyncSessionLocal() as db:
        confirmation = await db.scalar(
            select(OrderConfirmation)
            .where(
                OrderConfirmation.user_id == user_id,
                OrderConfirmation.token_hash == hash_confirmation_token(confirmation_id),
            )
            .with_for_update()
        )
        if confirmation is None:
            raise ValueError("Invalid confirmation ID.")

        now = datetime.now(timezone.utc)
        expiry = confirmation.expires_at
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)

        if confirmation.consumed_at is not None:
            raise ValueError("Confirmation already used.")

        if expiry <= now:
            raise ValueError("Confirmation has expired. Preview again.")

        cart = await db.scalar(
            select(Cart)
            .where(
                Cart.id == confirmation.cart_id,
                Cart.user_id == user_id,
            )
            .with_for_update()
        )
        if cart is None or cart.status != "ACTIVE":
            raise ValueError("Active cart not found.")

        if cart.revision != confirmation.cart_revision:
            raise ValueError("Cart changed. Preview the order again.")

        profile, restaurant, rows, _items, _subtotal, total = await validate_checkout(
            db, user_id, cart
        )

        if total > HIGH_VALUE_LIMIT and not confirm_high_value:
            raise ValueError(
                "Order exceeds ₹2,000. Obtain explicit additional user confirmation."
            )

        order = Order(
            user_id=user_id,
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
        order_id = str(order.id)
        await db.commit()

        task = asyncio.create_task(simulate_order_progress(order_id))
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)

        return PlaceOrderOutput(
            order_id=order_id,
            status="PLACED",
            total_amount=total,
            delivery_address=profile.address,
            message="Order placed successfully.",
        )


# --------------------------------------------------
# TOOL 7: TRACK ORDER
# --------------------------------------------------

@mcp.tool()
async def track_order(order_id: str) -> TrackOrderOutput:
    """Track an order belonging to the authenticated user."""

    user_id = get_authenticated_user_id()

    try:
        order_uuid = UUID(order_id)
    except ValueError:
        raise ValueError("Invalid order ID.")

    async with AsyncSessionLocal() as db:
        order = await db.scalar(
            select(Order).where(
                Order.id == order_uuid,
                Order.user_id == user_id,
            )
        )
        if order is None:
            raise ValueError("Order not found.")

        result = await db.scalars(
            select(OrderItem).where(OrderItem.order_id == order.id)
        )
        items = result.all()

        return TrackOrderOutput(
            order_id=str(order.id),
            restaurant_id=order.restaurant_id,
            status=order.status,
            total_amount=float(order.total_amount),
            delivery_address=order.delivery_address,
            items=[
                TrackOrderItem(
                    dish_id=item.dish_id,
                    dish_name=item.dish_name,
                    quantity=item.quantity,
                    unit_price=float(item.unit_price),
                )
                for item in items
            ],
        )


# --------------------------------------------------
# TOOL 8: CANCEL ORDER
# --------------------------------------------------

@mcp.tool()
async def cancel_order(order_id: str) -> CancelOrderOutput:
    """Cancel an eligible order belonging to the authenticated user."""

    user_id = get_authenticated_user_id()

    try:
        order_uuid = UUID(order_id)
    except ValueError:
        raise ValueError("Invalid order ID.")

    async with AsyncSessionLocal() as db:
        order = await db.scalar(
            select(Order)
            .where(
                Order.id == order_uuid,
                Order.user_id == user_id,
            )
            .with_for_update()
        )
        if order is None:
            raise ValueError("Order not found.")

        if order.status not in ["PLACED", "ACCEPTED"]:
            raise ValueError("Order cannot be cancelled at this stage.")

        order.status = "CANCELLED"
        order.status_updated_at = datetime.now(timezone.utc)
        await db.commit()

        return CancelOrderOutput(
            order_id=str(order.id),
            status="CANCELLED",
            message="Order cancelled successfully.",
        )


# --------------------------------------------------
# AUTHENTICATION MIDDLEWARE
# --------------------------------------------------

class BearerAuthMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        authorization = headers.get(b"authorization", b"").decode()

        if not authorization.startswith("Bearer "):
            await self.send_unauthorized(send)
            return

        token = authorization.split(" ", 1)[1].strip()

        try:
            payload = decode_access_token(token)
            user_id = UUID(payload["sub"])
        except (jwt.InvalidTokenError, ValueError, KeyError, TypeError):
            await self.send_unauthorized(send)
            return

        async with AsyncSessionLocal() as db:
            user = await db.scalar(select(User).where(User.id == user_id))
            if user is None:
                await self.send_unauthorized(send)
                return

        context_token = current_user_id.set(str(user_id))
        try:
            await self.app(scope, receive, send)
        finally:
            current_user_id.reset(context_token)

    async def send_unauthorized(self, send):
        body = b'{"detail":"Invalid or missing Bearer token"}'
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"www-authenticate", b"Bearer"),
            ],
        })
        await send({
            "type": "http.response.body",
            "body": body,
        })


# mcp_http_app = BearerAuthMiddleware(mcp.streamable_http_app())
transport_security = TransportSecuritySettings(
    allowed_hosts=[
        "twiggy-genie-p8i2.onrender.com",
        "twiggy-genie-p8i2.onrender.com:*",
        "127.0.0.1:*",
        "localhost:*",
    ],
    allowed_origins=[
        "https://twiggy-genie-p8i2.onrender.com",
        "http://127.0.0.1:*",
        "http://localhost:*",
    ],
)

mcp_http_app = BearerAuthMiddleware(
    mcp.streamable_http_app()
)
