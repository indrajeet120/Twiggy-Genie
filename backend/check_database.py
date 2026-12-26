
import asyncio
from sqlalchemy import text
from app.database import engine


async def main():
    async with engine.connect() as connection:

        restaurants = await connection.scalar(
            text("SELECT COUNT(*) FROM restaurants")
        )

        dishes = await connection.scalar(
            text("SELECT COUNT(*) FROM dishes")
        )

        print("Restaurants:", restaurants)
        print("Dishes:", dishes)

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
