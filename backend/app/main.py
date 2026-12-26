from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from app.config import settings
from app.mcp.server import mcp, mcp_http_app
from app.routers.agent import router as agent_router
from app.routers.auth import eval_router, router as auth_router
from app.routers.cart import router as cart_router
from app.routers.orders import router as orders_router
from app.routers.profile import router as profile_router
from app.routers.restaurants import router as restaurants_router

GENIE_HTML_PATH = Path(__file__).resolve().parent / "static" / "genie.html"


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with mcp.session_manager.run():
        yield


app = FastAPI(
    title=settings.APP_NAME,
    version="1.0.0",
    description="AI-powered food ordering platform",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Mcp-Session-Id"],
)


app.include_router(auth_router)
app.include_router(eval_router)
app.include_router(profile_router)
app.include_router(restaurants_router)
app.include_router(cart_router)
app.include_router(orders_router)
app.include_router(agent_router)


@app.get("/")
async def home():
    return {
        "message": "Twiggy Genie API is running!"
    }


@app.get("/genie", include_in_schema=False)
async def genie_page():
    return FileResponse(GENIE_HTML_PATH)


@app.get("/health")
async def health():
    return {
        "status": "healthy"
    }


# Mount MCP last so existing API routes remain available.
app.mount("/", mcp_http_app)
