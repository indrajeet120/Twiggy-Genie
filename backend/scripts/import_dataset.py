
import asyncio
import json
from pathlib import Path

from sqlalchemy.dialects.postgresql import insert

from app.database import engine, AsyncSessionLocal, Base
from app.models import Restaurant, Dish


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "dataset" / "twiggy_genie_v1"


def load_json(filename):
    file_path = DATA_DIR / filename

    if not file_path.exists():
        raise FileNotFoundError(
            f"Dataset file not found: {file_path}"
        )

    with file_path.open("r", encoding="utf-8") as file:
        return json.load(file)


async def import_restaurants(session, records):
    for start in range(0, len(records), 100):
        batch = records[start:start + 100]

        statement = insert(Restaurant).values(batch)

        statement = statement.on_conflict_do_update(
            index_elements=["id"],
            set_={
                "name": statement.excluded.name,
                "city": statement.excluded.city,
                "cuisine": statement.excluded.cuisine,
                "description": statement.excluded.description,
                "lat": statement.excluded.lat,
                "lng": statement.excluded.lng,
                "rating": statement.excluded.rating,
                "open_hours": statement.excluded.open_hours,
                "is_open": statement.excluded.is_open,
                "price_band": statement.excluded.price_band,
            }
        )

        await session.execute(statement)

    print(f"Imported {len(records)} restaurants")


async def import_dishes(session, records):
    for start in range(0, len(records), 200):
        batch = records[start:start + 200]

        statement = insert(Dish).values(batch)

        statement = statement.on_conflict_do_update(
            index_elements=["id"],
            set_={
                "restaurant_id": statement.excluded.restaurant_id,
                "name": statement.excluded.name,
                "veg_type": statement.excluded.veg_type,
                "jain_friendly": statement.excluded.jain_friendly,
                "spice_level": statement.excluded.spice_level,
                "allergens": statement.excluded.allergens,
                "price": statement.excluded.price,
                "prep_minutes": statement.excluded.prep_minutes,
                "rating": statement.excluded.rating,
            }
        )

        await session.execute(statement)

    print(f"Imported {len(records)} dishes")


async def main():
    restaurants = load_json("restaurants.json")
    dishes = load_json("dishes.json")

    print("Dataset loaded")
    print("Restaurants:", len(restaurants))
    print("Dishes:", len(dishes))

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    async with AsyncSessionLocal() as session:
        try:
            await import_restaurants(session, restaurants)
            await import_dishes(session, dishes)
            await session.commit()
            print("Dataset import completed successfully!")

        except Exception:
            await session.rollback()
            raise

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
