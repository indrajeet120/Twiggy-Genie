
import hashlib
import json
import logging
import re
import ssl
import uuid
from typing import Any

import httpx
from groq import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncGroq,
    BadRequestError,
    RateLimitError,
)

from app.config import settings
from app.agent.prompts import SYSTEM_PROMPT
from app.agent.mcp_client import (
    connect_mcp,
    get_tool_schemas,
    list_mcp_tools,
    execute_mcp_tool,
)

logger = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = getattr(settings, "AGENT_MAX_TOOL_ROUNDS", 4)

groq_client: AsyncGroq | None = None


def get_groq_client() -> AsyncGroq:
    global groq_client
    if groq_client is None:
        http_client = httpx.AsyncClient(
            verify=ssl.create_default_context(),
            timeout=60.0,
        )
        groq_client = AsyncGroq(
            api_key=settings.GROQ_API_KEY,
            http_client=http_client,
        )
    return groq_client

SESSIONS: dict[str, dict[str, Any]] = {}


def token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def normalize_message(message: str) -> str:
    message = message.lower().strip()
    message = re.sub(r"[.!?,;:]+", "", message)
    message = re.sub(r"\s+", " ", message)
    return message


def is_explicit_confirmation(message: str) -> bool:
    normalized = normalize_message(message)

    allowed = {
        "yes",
        "yes confirm",
        "yes confirm order",
        "yes confirm the order",
        "yes please",
        "yes place order",
        "yes place the order",
        "yes place it",
        "yes proceed",
        "confirm",
        "confirm order",
        "place order",
        "i confirm",
        "haan",
        "ha",
        "haan confirm",
        "haan confirm karo",
        "haan kar do",
        "haan order place karo",
        "haan order kar do",
        "order place karo",
        "ji haan",
        "जी हाँ",
        "हाँ",
        "हाँ कर दो",
        "ऑर्डर कर दो",
    }

    return normalized in allowed


def clear_pending_confirmation(state: dict[str, Any]) -> None:
    state["pending_confirmation_id"] = None
    state["pending_total"] = None
    state["preview_turn"] = None
    state["awaiting_high_value_confirmation"] = False


def extract_confirmation_id(data: Any) -> str | None:
    if isinstance(data, str):
        try:
            parsed = json.loads(data)
            return extract_confirmation_id(parsed)
        except (json.JSONDecodeError, TypeError):
            return None

    if isinstance(data, dict):
        for key in (
            "confirmation_id",
            "confirmationId",
            "preview_confirmation_id",
        ):
            value = data.get(key)
            if value:
                return str(value)

        for value in data.values():
            found = extract_confirmation_id(value)
            if found:
                return found

    if isinstance(data, list):
        for item in data:
            found = extract_confirmation_id(item)
            if found:
                return found

    return None


def extract_total(data: Any) -> float | None:
    if isinstance(data, str):
        try:
            return extract_total(json.loads(data))
        except (json.JSONDecodeError, TypeError):
            return None

    if isinstance(data, dict):
        for key in ("total", "total_amount", "grand_total"):
            value = data.get(key)
            if isinstance(value, (int, float)):
                return float(value)

            if isinstance(value, str):
                cleaned = value.replace("₹", "").replace(",", "").strip()
                try:
                    return float(cleaned)
                except ValueError:
                    pass

        for value in data.values():
            found = extract_total(value)
            if found is not None:
                return found

    if isinstance(data, list):
        for item in data:
            found = extract_total(item)
            if found is not None:
                return found

    return None


def serialize_tool_result(result: Any) -> Any:
    if hasattr(result, "model_dump"):
        return result.model_dump(mode="json")

    if isinstance(result, (dict, list, str, int, float, bool)) or result is None:
        return result

    return str(result)


def compact_conversation(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    system_messages = [
        message for message in messages
        if message.get("role") == "system"
    ]

    conversation_messages = [
        message for message in messages
        if message.get("role") in ("user", "assistant")
        and not message.get("tool_calls")
    ]

    return system_messages + conversation_messages[-14:]


def tool_result_is_error(result: Any) -> bool:
    if isinstance(result, dict):
        if result.get("isError") is True:
            return True
        if result.get("error"):
            return True

    return False


def format_tool_result(result: Any) -> str:
    result = serialize_tool_result(result)

    if isinstance(result, str):
        return result

    return json.dumps(result, ensure_ascii=False, default=str)


def build_response(
    answer: str,
    session_id: str,
    trace: list[dict[str, Any]] | None = None,
    state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "answer": answer,
        "session_id": session_id,
        "trace": trace or [],
        "pending_confirmation": bool(
            state and state.get("pending_confirmation_id")
        ),
    }


def extract_catalog_from_tool(
    tool_name: str, result: Any
) -> list[dict[str, Any]]:
    """Extract (restaurant_id, dish_id, metadata) entries from search/menu results."""
    if not isinstance(result, dict) or tool_result_is_error(result):
        return []

    entries: list[dict[str, Any]] = []
    if tool_name == "search_restaurants":
        for rest in result.get("restaurants") or []:
            rid = rest.get("id")
            rname = rest.get("name", rid)
            for dish in rest.get("matching_dishes") or []:
                did = dish.get("id")
                if rid and did:
                    entries.append({
                        "restaurant_id": str(rid),
                        "restaurant_name": str(rname),
                        "dish_id": str(did),
                        "dish_name": str(dish.get("name", did)),
                        "price": float(dish.get("price", 0)),
                        "veg_type": str(dish.get("veg_type", "")),
                        "jain_friendly": bool(dish.get("jain_friendly", False)),
                    })
    elif tool_name == "get_menu":
        rid = result.get("restaurant_id")
        rname = result.get("restaurant_name", rid)
        for dish in result.get("dishes") or []:
            did = dish.get("id")
            if rid and did:
                entries.append({
                    "restaurant_id": str(rid),
                    "restaurant_name": str(rname),
                    "dish_id": str(did),
                    "dish_name": str(dish.get("name", did)),
                    "price": float(dish.get("price", 0)),
                    "veg_type": str(dish.get("veg_type", "")),
                    "jain_friendly": bool(dish.get("jain_friendly", False)),
                })

    for idx, item in enumerate(entries, start=1):
        item["number"] = idx
    return entries


def align_catalog_with_answer(
    catalog: list[dict[str, Any]], answer: str
) -> list[dict[str, Any]]:
    """Reorder catalog numbering to match any numbered list shown in the reply."""
    if not catalog or not answer:
        return catalog

    numbered_lines = re.findall(
        r"^\s*(\d+)[\.\)]\s+(.+)$", answer, flags=re.MULTILINE
    )
    if not numbered_lines:
        return catalog

    reordered: list[dict[str, Any]] = []
    used_ids: set[tuple[str, str]] = set()
    for _, line_text in numbered_lines:
        line_lower = line_text.lower()
        for item in catalog:
            key = (item["restaurant_id"], item["dish_id"])
            if key in used_ids:
                continue
            if (
                item["dish_id"].lower() in line_lower
                or item["dish_name"].lower() in line_lower
            ):
                entry = dict(item)
                entry["number"] = len(reordered) + 1
                reordered.append(entry)
                used_ids.add(key)
                break

    if not reordered:
        return catalog

    # Preserve remaining dishes after the matched numbered items so follow-ups still work.
    for item in catalog:
        key = (item["restaurant_id"], item["dish_id"])
        if key not in used_ids:
            entry = dict(item)
            entry["number"] = len(reordered) + 1
            reordered.append(entry)
    return reordered


def sanitize_assistant_message(assistant_message: Any) -> dict[str, Any]:
    """Build a Groq/OpenAI-safe assistant message without extra reasoning fields."""
    payload: dict[str, Any] = {
        "role": "assistant",
        "content": assistant_message.content or "",
    }
    tool_calls = getattr(assistant_message, "tool_calls", None)
    if tool_calls:
        payload["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.function.name,
                    "arguments": tc.function.arguments or "{}",
                },
            }
            for tc in tool_calls
        ]
    return payload


def format_safe_error_message(exc: Exception) -> str:
    """Return an honest, user-safe message without leaking secrets."""
    if isinstance(exc, RateLimitError):
        return (
            "Groq API rate limit reached (HTTP 429). "
            "Please wait a bit or switch GROQ_MODEL, then try again."
        )
    if isinstance(exc, BadRequestError):
        return (
            f"Groq rejected the tool/chat request (HTTP 400): {exc.message or type(exc).__name__}"
        )
    if isinstance(exc, (APITimeoutError, TimeoutError)):
        return "The request timed out while contacting the AI or MCP server. Please try again."
    if isinstance(exc, APIConnectionError):
        return "Could not reach the Groq API right now. Please check your network/TLS setup and retry."
    if isinstance(exc, APIStatusError):
        return f"Groq API returned HTTP {exc.status_code}. Please try again shortly."
    return f"Genie hit an unexpected error ({type(exc).__name__}). Check server logs for details."


def build_system_prompt(
    user_profile: dict[str, Any] | None = None,
    last_catalog: list[dict[str, Any]] | None = None,
) -> str:
    parts = [SYSTEM_PROMPT]
    if user_profile:
        allergens = ", ".join(user_profile.get("allergens") or []) or "none"
        parts.append(
            "AUTHENTICATED USER PROFILE (saved defaults — do NOT ask for these again):\n"
            f"- city: {user_profile.get('city', 'unknown')}\n"
            f"- diet: {user_profile.get('diet', 'veg')}\n"
            f"- allergens: {allergens}\n"
            f"- budget: ₹{float(user_profile.get('budget', 500)):.2f}\n"
        )
    if last_catalog:
        lines = [
            "LAST SHOWN NUMBERED DISHES (use these exact restaurant_id and dish_id values for numbered references like 'add 1', 'add 1 to 5', 'add 6 and 7 also'):"
        ]
        for item in last_catalog[:30]:
            lines.append(
                f"{item['number']}. {item['dish_name']} "
                f"[restaurant_id={item['restaurant_id']}, dish_id={item['dish_id']}, "
                f"restaurant={item['restaurant_name']}, price=₹{item['price']:.2f}, "
                f"veg_type={item['veg_type']}]"
            )
        parts.append("\n".join(lines) + "\n")
    return "\n".join(parts)


async def chat_with_genie(
    access_token: str,
    user_message: str,
    session_id: str | None = None,
    user_id: str | None = None,
    user_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:

    if not access_token:
        raise ValueError("Authentication token is required.")

    if not user_message or not user_message.strip():
        raise ValueError("Message cannot be empty.")

    session_id = session_id or str(uuid.uuid4())
    owner_key = user_id or token_fingerprint(access_token)

    state = SESSIONS.get(session_id)

    if state and state["owner_key"] != owner_key:
        raise PermissionError(
            "This conversation belongs to another authenticated user."
        )

    if not state:
        state = {
            "owner_key": owner_key,
            "messages": [
                {"role": "system", "content": build_system_prompt(user_profile, [])}
            ],
            "turn_number": 0,
            "pending_confirmation_id": None,
            "pending_total": None,
            "preview_turn": None,
            "awaiting_high_value_confirmation": False,
            "user_profile": user_profile,
            "last_catalog": [],
        }
        SESSIONS[session_id] = state
    else:
        if user_profile is not None:
            state["user_profile"] = user_profile
        system_content = build_system_prompt(
            state.get("user_profile"), state.get("last_catalog")
        )
        if state["messages"] and state["messages"][0].get("role") == "system":
            state["messages"][0]["content"] = system_content

    state["turn_number"] += 1
    current_turn = state["turn_number"]

    state["messages"].append({
        "role": "user",
        "content": user_message.strip(),
    })

    explicit_yes = is_explicit_confirmation(user_message)

    pending_id = state.get("pending_confirmation_id")
    pending_total = state.get("pending_total")
    preview_turn = state.get("preview_turn")

    has_valid_session_preview = (
        bool(pending_id)
        and preview_turn is not None
        and preview_turn < current_turn
    )

    is_high_value = (
        pending_total is not None
        and pending_total > 2000
    )

    # ---------------------------------------------------------
    # HIGH-VALUE ORDER: FIRST CONFIRMATION
    # ---------------------------------------------------------
    # First "yes" only records the first approval.
    # It must never call place_order.
    if has_valid_session_preview and is_high_value:
        if explicit_yes and not state.get(
            "awaiting_high_value_confirmation"
        ):
            state["awaiting_high_value_confirmation"] = True

            answer = (
                f"Your order total is ₹{pending_total:,.2f}, "
                "which is above ₹2,000. "
                "I need one additional explicit confirmation before "
                "placing this order. No order has been placed yet. "
                "Reply 'yes, confirm order' only if you want to proceed."
            )

            state["messages"].append({
                "role": "assistant",
                "content": answer,
            })

            state["messages"] = compact_conversation(
                state["messages"]
            )

            return build_response(answer, session_id, [], state)

        # -----------------------------------------------------
        # HIGH-VALUE ORDER: SECOND CONFIRMATION
        # -----------------------------------------------------
        if (
            explicit_yes
            and state.get("awaiting_high_value_confirmation")
        ):
            trace = []

            try:
                async with connect_mcp(access_token) as mcp_session:
                    available_tools = await list_mcp_tools(mcp_session)

                    if not any(
                        getattr(tool, "name", None) == "place_order"
                        for tool in available_tools
                    ):
                        raise RuntimeError(
                            "place_order MCP tool is unavailable."
                        )

                    arguments = {
                        "confirmation_id": pending_id,
                        "confirm_high_value": True,
                    }

                    result = await execute_mcp_tool(
                        mcp_session,
                        "place_order",
                        arguments,
                    )

                    serialized_result = serialize_tool_result(result)

                    trace.append({
                        "tool": "place_order",
                        "arguments": {"confirmation_id": "<redacted>", "confirm_high_value": True},
                        "result": serialized_result,
                    })

                    if tool_result_is_error(serialized_result):
                        clear_pending_confirmation(state)
                        answer = (
                            "Order place nahi ho saka. Confirmation "
                            "expire ho sakta hai ya cart change hua ho. "
                            "Please cart dobara check karke fresh preview lo."
                        )
                    else:
                        clear_pending_confirmation(state)
                        answer = (
                            "Your order has been placed successfully. "
                            "Here are the order details:\n"
                            + format_tool_result(serialized_result)
                        )

            except Exception:
                logger.exception("High-value order confirmation failed")
                clear_pending_confirmation(state)
                answer = (
                    "Order place nahi ho saka. Please cart check karke "
                    "fresh order preview generate karo."
                )

            state["messages"].append({
                "role": "assistant",
                "content": answer,
            })

            state["messages"] = compact_conversation(
                state["messages"]
            )

            return build_response(
                answer, session_id, trace, state
            )

    # ---------------------------------------------------------
    # NORMAL ORDER: ONE EXPLICIT CONFIRMATION
    # ---------------------------------------------------------
    if (
        has_valid_session_preview
        and not is_high_value
        and explicit_yes
    ):
        trace = []

        try:
            async with connect_mcp(access_token) as mcp_session:
                available_tools = await list_mcp_tools(mcp_session)

                if not any(
                    getattr(tool, "name", None) == "place_order"
                    for tool in available_tools
                ):
                    raise RuntimeError(
                        "place_order MCP tool is unavailable."
                    )

                arguments = {
                    "confirmation_id": pending_id,
                    "confirm_high_value": False,
                }

                result = await execute_mcp_tool(
                    mcp_session,
                    "place_order",
                    arguments,
                )

                serialized_result = serialize_tool_result(result)

                trace.append({
                    "tool": "place_order",
                    "arguments": {"confirmation_id": "<redacted>", "confirm_high_value": False},
                    "result": serialized_result,
                })

                if tool_result_is_error(serialized_result):
                    clear_pending_confirmation(state)
                    answer = (
                        "Order place nahi ho saka. Please cart check "
                        "karke fresh preview generate karo."
                    )
                else:
                    clear_pending_confirmation(state)
                    answer = (
                        "Your order has been placed successfully. "
                        "Here are the order details:\n"
                        + format_tool_result(serialized_result)
                    )

        except Exception:
            logger.exception("Order confirmation failed")
            clear_pending_confirmation(state)
            answer = (
                "Order place nahi ho saka. Please cart check karke "
                "fresh preview generate karo."
            )

        state["messages"].append({
            "role": "assistant",
            "content": answer,
        })

        state["messages"] = compact_conversation(
            state["messages"]
        )

        return build_response(answer, session_id, trace, state)

    # ---------------------------------------------------------
    # NORMAL GENIE + MCP TOOL EXECUTION
    # ---------------------------------------------------------
    trace: list[dict[str, Any]] = []
    called_signatures: set[str] = set()
    turn_catalog: list[dict[str, Any]] = []
    added_any_this_turn = False
    viewed_cart_after_add = False

    try:
        async with connect_mcp(access_token) as mcp_session:
            available_tools = await list_mcp_tools(mcp_session)
            tool_schemas = get_tool_schemas(available_tools)

            available_tool_names = {
                getattr(tool, "name", None)
                for tool in available_tools
            }

            for _ in range(MAX_TOOL_ROUNDS):
                completion = await get_groq_client().chat.completions.create(
                    model=settings.GROQ_MODEL,
                    messages=state["messages"],
                    tools=tool_schemas,
                    tool_choice="auto",
                    temperature=0.2,
                )

                assistant_message = completion.choices[0].message

                if not assistant_message.tool_calls:
                    answer = assistant_message.content or (
                        "I couldn't generate a response. Please try again."
                    )

                    # Auto-fetch cart if items were added this turn and view_cart wasn't called yet.
                    if added_any_this_turn and not viewed_cart_after_add and "view_cart" in available_tool_names:
                        try:
                            cart_res = await execute_mcp_tool(mcp_session, "view_cart", {})
                            cart_ser = serialize_tool_result(cart_res)
                            trace.append({
                                "tool": "view_cart",
                                "arguments": {},
                                "result": cart_ser,
                            })
                            if isinstance(cart_ser, dict) and not tool_result_is_error(cart_ser):
                                items = cart_ser.get("items") or []
                                if items:
                                    lines = [
                                        f"- {i['dish_name']} x{i['quantity']} (₹{float(i['subtotal']):.2f})"
                                        for i in items
                                    ]
                                    answer = (
                                        answer.rstrip()
                                        + "\n\nUpdated Cart:\n"
                                        + "\n".join(lines)
                                        + f"\nTotal (incl. ₹{float(cart_ser.get('delivery_fee', 0)):.2f} delivery): "
                                        f"₹{float(cart_ser.get('total', 0)):.2f}"
                                    )
                        except Exception as cart_exc:
                            logger.warning("Auto view_cart failed: %s", cart_exc)

                    if turn_catalog:
                        state["last_catalog"] = align_catalog_with_answer(
                            turn_catalog, answer
                        )

                    state["messages"].append({
                        "role": "assistant",
                        "content": answer,
                    })

                    state["messages"] = compact_conversation(
                        state["messages"]
                    )
                    if state["messages"] and state["messages"][0].get("role") == "system":
                        state["messages"][0]["content"] = build_system_prompt(
                            state.get("user_profile"), state.get("last_catalog")
                        )

                    return build_response(
                        answer, session_id, trace, state
                    )

                state["messages"].append(
                    sanitize_assistant_message(assistant_message)
                )

                for tool_call in assistant_message.tool_calls:
                    tool_name = tool_call.function.name

                    try:
                        arguments = json.loads(
                            tool_call.function.arguments or "{}"
                        )
                        if not isinstance(arguments, dict):
                            arguments = {}
                    except json.JSONDecodeError:
                        arguments = {}

                    signature = json.dumps(
                        {
                            "tool": tool_name,
                            "arguments": arguments,
                        },
                        sort_keys=True,
                        ensure_ascii=False,
                    )

                    if signature in called_signatures:
                        tool_result = {
                            "error": (
                                "Duplicate tool call blocked. "
                                "Do not repeat the same call."
                            ),
                            "isError": True,
                        }

                    elif tool_name not in available_tool_names:
                        tool_result = {
                            "error": f"Requested MCP tool '{tool_name}' is unavailable.",
                            "isError": True,
                        }

                    # Never allow the LLM to bypass confirmation.
                    elif tool_name == "place_order":
                        can_place = (
                            has_valid_session_preview
                            and explicit_yes
                            and bool(state.get("pending_confirmation_id"))
                        )

                        if is_high_value:
                            can_place = (
                                can_place
                                and state.get(
                                    "awaiting_high_value_confirmation"
                                )
                            )

                        if not can_place:
                            tool_result = {
                                "error": (
                                    "Order placement blocked. A valid "
                                    "preview and the required explicit "
                                    "confirmation are mandatory."
                                ),
                                "isError": True,
                            }
                        else:
                            tool_result = {
                                "error": (
                                    "Please confirm the order in a separate "
                                    "message before placing it."
                                ),
                                "isError": True,
                            }

                    else:
                        called_signatures.add(signature)
                        try:
                            tool_result = await execute_mcp_tool(
                                mcp_session,
                                tool_name,
                                arguments,
                            )
                        except Exception as tool_exc:
                            logger.exception(
                                "MCP tool '%s' raised an exception", tool_name
                            )
                            tool_result = {
                                "error": f"{tool_name} failed: {tool_exc}",
                                "isError": True,
                            }

                        serialized = serialize_tool_result(tool_result)

                        trace.append({
                            "tool": tool_name,
                            "arguments": arguments,
                            "result": serialized,
                        })

                        if tool_name in ("search_restaurants", "get_menu") and not tool_result_is_error(serialized):
                            extracted = extract_catalog_from_tool(tool_name, serialized)
                            if extracted:
                                turn_catalog = extracted
                                state["last_catalog"] = extracted

                        if tool_name == "add_to_cart" and not tool_result_is_error(serialized):
                            clear_pending_confirmation(state)
                            added_any_this_turn = True
                            viewed_cart_after_add = False

                        if tool_name == "view_cart" and not tool_result_is_error(serialized):
                            viewed_cart_after_add = True

                        # Save the latest preview confirmation.
                        if (
                            tool_name == "preview_order"
                            and not tool_result_is_error(serialized)
                        ):
                            new_confirmation_id = (
                                extract_confirmation_id(serialized)
                            )
                            new_total = extract_total(serialized)

                            if new_confirmation_id:
                                state["pending_confirmation_id"] = (
                                    new_confirmation_id
                                )
                                state["pending_total"] = new_total
                                state["preview_turn"] = current_turn
                                state[
                                    "awaiting_high_value_confirmation"
                                ] = False

                    state["messages"].append({
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "content": format_tool_result(tool_result),
                    })

            # Tool-round limit reached.
            if added_any_this_turn and not viewed_cart_after_add and "view_cart" in available_tool_names:
                try:
                    cart_res = await execute_mcp_tool(mcp_session, "view_cart", {})
                    cart_ser = serialize_tool_result(cart_res)
                    trace.append({
                        "tool": "view_cart",
                        "arguments": {},
                        "result": cart_ser,
                    })
                    state["messages"].append({
                        "role": "system",
                        "content": f"Current verified cart: {format_tool_result(cart_ser)}",
                    })
                except Exception as cart_exc:
                    logger.warning("Final view_cart failed: %s", cart_exc)

            final_completion = (
                await get_groq_client().chat.completions.create(
                    model=settings.GROQ_MODEL,
                    messages=state["messages"],
                    temperature=0.2,
                )
            )

            answer = (
                final_completion.choices[0].message.content
                or "I completed the available steps. Please check the details."
            )

            if turn_catalog:
                state["last_catalog"] = align_catalog_with_answer(
                    turn_catalog, answer
                )

            state["messages"].append({
                "role": "assistant",
                "content": answer,
            })

            state["messages"] = compact_conversation(
                state["messages"]
            )
            if state["messages"] and state["messages"][0].get("role") == "system":
                state["messages"][0]["content"] = build_system_prompt(
                    state.get("user_profile"), state.get("last_catalog")
                )

            return build_response(
                answer, session_id, trace, state
            )

    except Exception as exc:
        logger.exception("Genie chat request failed: %s", exc)
        answer = format_safe_error_message(exc)

        state["messages"] = compact_conversation(state["messages"])
        state["messages"].append({
            "role": "assistant",
            "content": answer,
        })
        state["messages"] = compact_conversation(state["messages"])
        if state["messages"] and state["messages"][0].get("role") == "system":
            state["messages"][0]["content"] = build_system_prompt(
                state.get("user_profile"), state.get("last_catalog")
            )

        return build_response(answer, session_id, trace, state)
