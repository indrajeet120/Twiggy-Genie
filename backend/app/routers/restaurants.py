
import math
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import Restaurant, Dish, Profile
from app.schemas.restaurant import (
    RestaurantResponse,
    RestaurantSearchResponse,
    DishResponse,
)
from app.security.dependencies import get_current_user


router = APIRouter(
    prefix="/api/restaurants",
    tags=["Restaurants"]
)


def dish_matches_preferences(dish: Dish, profile: Profile) -> bool:

    if profile.diet == "veg":
        if dish.veg_type != "veg":
            return False

    elif profile.diet == "jain":
        if dish.veg_type != "veg" or not dish.jain_friendly:
            return False

    elif profile.diet == "eggetarian":
        if dish.veg_type not in ["veg", "egg"]:
            return False

    user_allergens = {
        str(x).strip().lower() for x in (profile.allergens or [])
    }

    dish_allergens = {
        str(x).strip().lower() for x in (dish.allergens or [])
    }

    if user_allergens.intersection(dish_allergens):
        return False

    return True


def dish_matches_veg_filter(dish: Dish, veg_type: str | None) -> bool:
    if veg_type is None:
        return True
    if veg_type == "jain":
        return dish.veg_type == "veg" and bool(dish.jain_friendly)
    return dish.veg_type == veg_type


def calculate_distance_km(lat1, lon1, lat2, lon2):

    earth_radius = 6371

    lat1 = math.radians(float(lat1))
    lon1 = math.radians(float(lon1))
    lat2 = math.radians(float(lat2))
    lon2 = math.radians(float(lon2))

    dlat = lat2 - lat1
    dlon = lon2 - lon1

    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1)
        * math.cos(lat2)
        * math.sin(dlon / 2) ** 2
    )

    return earth_radius * 2 * math.atan2(
        math.sqrt(a),
        math.sqrt(1 - a)
    )


def estimate_eta_minutes(distance_km: float, prep_minutes: int) -> int:
    # Assumed average delivery speed: 20 km/hour.
    travel_minutes = math.ceil((distance_km / 20) * 60)
    return prep_minutes + travel_minutes


@router.get("", response_model=RestaurantSearchResponse)
async def search_restaurants(
    city: str | None = None,
    cuisine: str | None = None,
    veg_type: Literal["veg", "egg", "nonveg", "jain"] | None = None,
    max_price: float | None = Query(default=None, gt=0),
    min_rating: float | None = Query(default=None, ge=0, le=5),
    max_eta_minutes: int | None = Query(default=None, gt=0),
    open_only: bool = True,

    customer_lat: float | None = Query(default=None, ge=-90, le=90),
    customer_lng: float | None = Query(default=None, ge=-180, le=180),

    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):

    if (customer_lat is None) != (customer_lng is None):
        raise HTTPException(
            400,
            "Provide both customer_lat and customer_lng."
        )

    if max_eta_minutes is not None and customer_lat is None:
        raise HTTPException(
            400,
            "Provide customer_lat and customer_lng when filtering by max_eta_minutes."
        )

    profile = await db.scalar(
        select(Profile).where(Profile.user_id == current_user.id)
    )

    if profile is None:
        raise HTTPException(404, "Profile not found")

    query = select(Restaurant)

    if city:
        query = query.where(Restaurant.city.ilike(city))

    if cuisine:
        query = query.where(
            Restaurant.cuisine.ilike(f"%{cuisine}%")
        )

    if min_rating is not None:
        query = query.where(Restaurant.rating >= min_rating)

    if open_only:
        query = query.where(Restaurant.is_open.is_(True))

    result = await db.scalars(
        query.order_by(Restaurant.rating.desc())
    )

    restaurants = result.all()
    if not restaurants:
        return {"total": 0, "restaurants": []}

    restaurant_ids = [r.id for r in restaurants]
    dish_query = select(Dish).where(Dish.restaurant_id.in_(restaurant_ids))

    if max_price is not None:
        dish_query = dish_query.where(Dish.price <= max_price)

    dish_result = await db.scalars(dish_query)
    dishes_by_restaurant: dict[str, list[Dish]] = {}
    for dish in dish_result.all():
        if dish_matches_preferences(dish, profile) and dish_matches_veg_filter(dish, veg_type):
            dishes_by_restaurant.setdefault(dish.restaurant_id, []).append(dish)

    matched_restaurants = []

    for restaurant in restaurants:
        safe_dishes = dishes_by_restaurant.get(restaurant.id, [])
        if not safe_dishes:
            continue

        distance_km = None
        eta_minutes = None

        if customer_lat is not None and customer_lng is not None:
            distance_km = calculate_distance_km(
                customer_lat,
                customer_lng,
                restaurant.lat,
                restaurant.lng
            )
            prep_minutes = min(dish.prep_minutes for dish in safe_dishes)
            eta_minutes = estimate_eta_minutes(distance_km, prep_minutes)

            if max_eta_minutes is not None and eta_minutes > max_eta_minutes:
                continue

        matched_restaurants.append({
            "id": restaurant.id,
            "name": restaurant.name,
            "city": restaurant.city,
            "cuisine": restaurant.cuisine,
            "description": restaurant.description,
            "rating": restaurant.rating,
            "is_open": restaurant.is_open,
            "price_band": restaurant.price_band,
            "distance_km": (
                round(distance_km, 2)
                if distance_km is not None else None
            ),
            "estimated_delivery_minutes": eta_minutes,
        })

    return {
        "total": len(matched_restaurants),
        "restaurants": matched_restaurants,
    }


@router.get("/{restaurant_id}", response_model=RestaurantResponse)
async def get_restaurant(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):

    restaurant = await db.scalar(
        select(Restaurant).where(
            Restaurant.id == restaurant_id
        )
    )

    if restaurant is None:
        raise HTTPException(404, "Restaurant not found")

    return restaurant


@router.get("/{restaurant_id}/menu", response_model=list[DishResponse])
async def get_restaurant_menu(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):

    profile = await db.scalar(
        select(Profile).where(Profile.user_id == current_user.id)
    )

    if profile is None:
        raise HTTPException(404, "Profile not found")

    restaurant = await db.scalar(
        select(Restaurant).where(
            Restaurant.id == restaurant_id
        )
    )

    if restaurant is None:
        raise HTTPException(404, "Restaurant not found")

    result = await db.scalars(
        select(Dish).where(
            Dish.restaurant_id == restaurant_id
        )
    )

    dishes = result.all()

    return [
        dish for dish in dishes
        if dish_matches_preferences(dish, profile)
    ]
