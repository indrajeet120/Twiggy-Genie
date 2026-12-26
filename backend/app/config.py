
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    APP_NAME: str = "Twiggy Genie"
    APP_ENV: str = "development"

    SECRET_KEY: str
    DATABASE_URL: str

    GEMINI_API_KEY: str = ""

    # Groq AI Agent
    GROQ_API_KEY: str = ""
    GROQ_MODEL: str = "openai/gpt-oss-20b"
    MCP_SERVER_URL: str = "http://127.0.0.1:8000/mcp"
    AGENT_MAX_TOOL_ROUNDS: int = 6

    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore"
    )


settings = Settings()
