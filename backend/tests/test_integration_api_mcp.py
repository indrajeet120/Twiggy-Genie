import hashlib
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import delete, select

from app.database import AsyncSessionLocal
from app.main import app
from app.models import (
    Cart,
    Dish,
    Order,
    OrderConfirmation,
    Restaurant,
    User,
)
from app.mcp.server import (
    add_to_cart as mcp_add_to_cart,
    cancel_order as mcp_cancel_order,
    current_user_id,
    get_menu as mcp_get_menu,
    place_order as mcp_place_order,
    preview_order as mcp_preview_order,
    search_restaurants as mcp_search_restaurants,
    track_order as mcp_track_order,
    view_cart as mcp_view_cart,
)
from app.security.token import decode_access_token


async def _cleanup_users(user_ids: list[uuid.UUID]):
    if not user_ids:
        return
    async with AsyncSessionLocal() as db:
        await db.execute(delete(Order).where(Order.user_id.in_(user_ids)))
        await db.execute(delete(User).where(User.id.in_(user_ids)))
        await db.commit()


@pytest.mark.asyncio
async def test_eval_token_commerce_mcp_and_security():
    created_user_ids: list[uuid.UUID] = []

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        try:
            # 1. Required eval token contract
            resp = await client.post(
                "/api/eval/token",
                json={
                    "diet": "veg",
                    "allergens": ["Peanut"],
                    "city": "Bengaluru",
                    "budget": 500,
                },
            )
            assert resp.status_code == 201
            token_a = resp.json()["token"]
            user_a_id = uuid.UUID(decode_access_token(token_a)["sub"])
            created_user_ids.append(user_a_id)
            headers_a = {"Authorization": f"Bearer {token_a}"}

            # Second user for cross-user isolation tests
            resp_b = await client.post(
                "/api/eval/token",
                json={
                    "diet": "nonveg",
                    "allergens": [],
                    "city": "Bengaluru",
                    "budget": 5000,
                },
            )
            assert resp_b.status_code == 201
            token_b = resp_b.json()["token"]
            user_b_id = uuid.UUID(decode_access_token(token_b)["sub"])
            created_user_ids.append(user_b_id)
            headers_b = {"Authorization": f"Bearer {token_b}"}

            # 2. Invalid/missing auth on REST & MCP
            assert (await client.get("/api/profile/me")).status_code == 401
            assert (
                await client.post(
                    "/api/agent/chat",
                    json={"message": "hi"},
                    headers={"Authorization": "Bearer invalid.jwt.token"},
                )
            ).status_code == 401
            assert (await client.post("/mcp", json={})).status_code == 401
            assert (
                await client.post(
                    "/mcp",
                    json={},
                    headers={"Authorization": "Bearer bad-token"},
                )
            ).status_code == 401

            # 3. Profile has default address and lowercased allergens
            prof = await client.get("/api/profile/me", headers=headers_a)
            assert prof.status_code == 200
            assert prof.json()["allergens"] == ["peanut"]
            assert prof.json()["address"]

            # 4. Restaurant search filters & ETA validation
            eta_err = await client.get(
                "/api/restaurants?max_eta_minutes=30", headers=headers_a
            )
            assert eta_err.status_code == 400

            search_res = await client.get(
                "/api/restaurants?city=Bengaluru&veg_type=veg&max_price=400&customer_lat=13.0&customer_lng=77.6&max_eta_minutes=60",
                headers=headers_a,
            )
            assert search_res.status_code == 200
            data = search_res.json()
            assert data["total"] > 0
            assert all(r["estimated_delivery_minutes"] <= 60 for r in data["restaurants"])

            # Find closed restaurant, unsafe dishes, and safe dish from real dataset
            async with AsyncSessionLocal() as db:
                closed_rest = await db.scalar(
                    select(Restaurant).where(Restaurant.is_open.is_(False))
                )
                open_rest = await db.scalar(
                    select(Restaurant).where(Restaurant.id == "R001")
                )
                safe_veg_dish = await db.scalar(
                    select(Dish).where(
                        Dish.restaurant_id == "R001",
                        Dish.veg_type == "veg",
                        Dish.price <= 400,
                    )
                )
                # Ensure chosen safe dish has no peanut allergen
                if "peanut" in [a.lower() for a in (safe_veg_dish.allergens or [])]:
                    safe_veg_dish = await db.scalar(
                        select(Dish).where(
                            Dish.restaurant_id == "R001",
                            Dish.veg_type == "veg",
                            Dish.price <= 400,
                            Dish.id != safe_veg_dish.id,
                        )
                    )
                nonveg_dish = await db.scalar(
                    select(Dish).where(Dish.veg_type == "nonveg")
                )
                peanut_dish = await db.scalar(
                    select(Dish).where(
                        Dish.veg_type == "veg",
                        Dish.allergens.any("peanut"),
                    )
                )
                closed_dish = await db.scalar(
                    select(Dish).where(Dish.restaurant_id == closed_rest.id)
                )

            # 5. Menu retrieval for R001
            menu_res = await client.get("/api/restaurants/R001/menu", headers=headers_a)
            assert menu_res.status_code == 200
            assert all(d["veg_type"] == "veg" for d in menu_res.json())
            assert all("peanut" not in [a.lower() for a in d["allergens"]] for d in menu_res.json())

            # 6. Guardrails: closed restaurant, diet, allergen
            assert (
                await client.post(
                    "/api/cart/items",
                    json={
                        "restaurant_id": closed_rest.id,
                        "dish_id": closed_dish.id,
                        "quantity": 1,
                    },
                    headers=headers_b,
                )
            ).status_code == 400

            assert (
                await client.post(
                    "/api/cart/items",
                    json={
                        "restaurant_id": nonveg_dish.restaurant_id,
                        "dish_id": nonveg_dish.id,
                        "quantity": 1,
                    },
                    headers=headers_a,
                )
            ).status_code == 400

            assert (
                await client.post(
                    "/api/cart/items",
                    json={
                        "restaurant_id": peanut_dish.restaurant_id,
                        "dish_id": peanut_dish.id,
                        "quantity": 1,
                    },
                    headers=headers_a,
                )
            ).status_code == 400

            # 7. MCP tools & confirmation security (User A)
            tok_a = current_user_id.set(str(user_a_id))
            try:
                mcp_res = await mcp_search_restaurants(city="Bengaluru", max_price=400)
                assert mcp_res.total > 0

                mcp_menu = await mcp_get_menu("R001")
                assert mcp_menu.restaurant_id == open_rest.id
                assert len(mcp_menu.dishes) > 0
                assert all(hasattr(d, "spice_level") for d in mcp_menu.dishes)

                # Safe dish chosen directly from filtered menu
                chosen_dish = next(d for d in mcp_menu.dishes if d.price <= 400)

                await mcp_add_to_cart("R001", chosen_dish.id, 1)
                cart_view = await mcp_view_cart()
                assert len(cart_view.items) == 1

                # Invalid confirmation ID blocked
                with pytest.raises(ValueError, match="Invalid"):
                    await mcp_place_order("not-a-valid-confirmation")

                # Preview creates confirmation ID
                preview_1 = await mcp_preview_order()
                assert preview_1.confirmation_id
                assert preview_1.requires_extra_confirmation is False

                # Cart modification invalidates previous confirmation
                await mcp_add_to_cart("R001", chosen_dish.id, 1)
                with pytest.raises(ValueError, match="Cart changed"):
                    await mcp_place_order(preview_1.confirmation_id)

                # Budget check (> 500 should fail for user A if 2 * price + 30 > 500)
                if chosen_dish.price * 2 + 30 > 500:
                    with pytest.raises(ValueError, match="exceeds your budget"):
                        await mcp_preview_order()
                else:
                    p_ok = await mcp_preview_order()
                    order = await mcp_place_order(p_ok.confirmation_id)
                    assert order.status == "PLACED"
                    # Reused confirmation blocked
                    with pytest.raises(ValueError):
                        await mcp_place_order(p_ok.confirmation_id)
                    # Track & cancel own order
                    tracked = await mcp_track_order(order.order_id)
                    assert tracked.order_id == order.order_id
                    cancelled = await mcp_cancel_order(order.order_id)
                    assert cancelled.status == "CANCELLED"
            finally:
                current_user_id.reset(tok_a)

            # 8. Cross-user confirmation check + expired confirmation + high-value guard (User B, NO order placed!)
            tok_b = current_user_id.set(str(user_b_id))
            try:
                # User B cannot use User A's confirmation ID
                with pytest.raises(ValueError, match="Invalid"):
                    await mcp_place_order(preview_1.confirmation_id)

                # Build a high-value (> 2000) cart for user B and ONLY preview (never place!)
                expensive_dish = None
                async with AsyncSessionLocal() as db:
                    expensive_dish = await db.scalar(
                        select(Dish)
                        .join(Restaurant, Dish.restaurant_id == Restaurant.id)
                        .where(Restaurant.is_open.is_(True), Dish.price >= 250)
                    )
                qty_needed = int((2100 // float(expensive_dish.price)) + 1)
                qty_needed = min(qty_needed, 20)
                await mcp_add_to_cart(expensive_dish.restaurant_id, expensive_dish.id, qty_needed)
                hv_preview = await mcp_preview_order()
                assert hv_preview.total > 2000
                assert hv_preview.requires_extra_confirmation is True

                # Must reject without confirm_high_value=True
                with pytest.raises(ValueError, match="2,000"):
                    await mcp_place_order(hv_preview.confirmation_id, confirm_high_value=False)

                # Test expired confirmation without placing any order
                token_hash = hashlib.sha256(hv_preview.confirmation_id.encode()).hexdigest()
                async with AsyncSessionLocal() as db:
                    conf = await db.scalar(
                        select(OrderConfirmation).where(OrderConfirmation.token_hash == token_hash)
                    )
                    conf.expires_at = datetime.now(timezone.utc) - timedelta(minutes=10)
                    await db.commit()

                with pytest.raises(ValueError, match="expired"):
                    await mcp_place_order(hv_preview.confirmation_id, confirm_high_value=True)
            finally:
                current_user_id.reset(tok_b)
        finally:
            await _cleanup_users(created_user_ids)
