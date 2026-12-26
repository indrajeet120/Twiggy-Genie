
import asyncio
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models import Order, Restaurant


# Demo timings. Change these values whenever needed.
STATUS_STEPS = [
    ("ACCEPTED", 10),
    ("PREPARING", 15),
    ("OUT_FOR_DELIVERY", 20),
    ("DELIVERED", 20),
]


async def simulate_order_progress(order_id: str):
    """
    Automatically progresses an order through its lifecycle.
    Uses a fresh database session for each status update.
    """

    try:
        order_uuid = UUID(order_id)

        for next_status, delay_seconds in STATUS_STEPS:
            await asyncio.sleep(delay_seconds)

            async with AsyncSessionLocal() as db:
                order = await db.scalar(
                    select(Order)
                    .where(Order.id == order_uuid)
                    .with_for_update()
                )

                if order is None:
                    return

                # Stop if the user has cancelled or status changed.
                if order.status != "PLACED" and next_status == "ACCEPTED":
                    return

                expected_previous = {
                    "ACCEPTED": "PLACED",
                    "PREPARING": "ACCEPTED",
                    "OUT_FOR_DELIVERY": "PREPARING",
                    "DELIVERED": "OUT_FOR_DELIVERY",
                }

                if order.status != expected_previous[next_status]:
                    return

                # A closed restaurant cannot accept an order.
                if next_status == "ACCEPTED":
                    restaurant = await db.scalar(
                        select(Restaurant).where(
                            Restaurant.id == order.restaurant_id
                        )
                    )

                    if restaurant is None or not restaurant.is_open:
                        order.status = "CANCELLED"
                        order.status_updated_at = datetime.now(timezone.utc)
                        await db.commit()
                        return

                order.status = next_status
                order.status_updated_at = datetime.now(timezone.utc)

                await db.commit()

    except Exception as exc:
        # Log errors without crashing the API server.
        print(f"Order simulator error for {order_id}: {exc}")
