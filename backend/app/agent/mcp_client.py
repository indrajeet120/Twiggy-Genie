
import logging
from contextlib import asynccontextmanager

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from app.config import settings

logger = logging.getLogger(__name__)

MCP_SERVER_URL = settings.MCP_SERVER_URL

@asynccontextmanager
async def connect_mcp(access_token: str):
    headers = {
        "Authorization": f"Bearer {access_token}"
    }

    logger.info("Connecting to MCP server: %s", MCP_SERVER_URL)

    async with streamablehttp_client(
        url=MCP_SERVER_URL,
        headers=headers,
        timeout=30,
        sse_read_timeout=300,
    ) as (read_stream, write_stream, _):

        async with ClientSession(
            read_stream,
            write_stream
        ) as session:

            logger.info("Initializing MCP session")
            await session.initialize()
            logger.info("MCP session initialized successfully")

            yield session

def get_tool_schemas(mcp_tools):
    groq_tools = []

    for tool in mcp_tools:
        groq_tools.append({
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description or tool.name,
                "parameters": tool.inputSchema or {
                    "type": "object",
                    "properties": {}
                }
            }
        })

    logger.info("Prepared %s Groq tool schemas", len(groq_tools))
    return groq_tools

async def list_mcp_tools(session):
    logger.info("Requesting MCP tool list")

    result = await session.list_tools()

    logger.info(
        "MCP tools received: %s",
        [tool.name for tool in result.tools]
    )

    return result.tools

async def execute_mcp_tool(session, name, arguments):
    safe_args = {
        k: ("<redacted>" if k == "confirmation_id" else v)
        for k, v in (arguments or {}).items()
    }
    logger.info(
        "Executing MCP tool: %s | arguments: %s",
        name,
        safe_args,
    )

    result = await session.call_tool(
        name=name,
        arguments=arguments
    )

    is_error = bool(getattr(result, "isError", False))
    logger.info(
        "MCP tool response received: %s | isError: %s",
        name,
        is_error,
    )

    structured = getattr(result, "structuredContent", None)

    if structured is not None and not is_error:
        return structured

    output = []

    for item in getattr(result, "content", []):
        if getattr(item, "text", None):
            output.append(item.text)

    text = "\n".join(output)

    if is_error:
        return {
            "error": text or f"Tool {name} failed.",
            "isError": True,
        }

    if structured is not None:
        return structured

    return text if text else {
        "message": "Tool executed",
        "isError": False,
    }