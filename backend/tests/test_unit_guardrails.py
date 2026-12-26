import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import jwt
import pytest
from fastapi.testclient import TestClient

from app.agent import service as agent_service
from app.agent.mcp_client import execute_mcp_tool
from app.config import settings
from app.main import app
from app.mcp.server import mcp
from app.routers.restaurants import (
    calculate_distance_km,
    dish_matches_preferences,
    dish_matches_veg_filter,
    estimate_eta_minutes,
)
from app.security.password import hash_password, verify_password
from app.security.token import create_access_token, decode_access_token

EXPECTED_MCP_TOOLS = {
    "search_restaurants",
    "get_menu",
    "add_to_cart",
    "view_cart",
    "preview_order",
    "place_order",
    "track_order",
    "cancel_order",
}


def make_dish(**overrides):
    defaults = dict(
        id="D0001",
        name="Test Dish",
        veg_type="veg",
        jain_friendly=False,
        allergens=[],
        spice_level=2,
        price=200.0,
        prep_minutes=15,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def make_profile(**overrides):
    defaults = dict(
        diet="veg",
        allergens=[],
        city="Bengaluru",
        budget=500.0,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_password_hashing():
    hashed = hash_password("TwiggyTest@2026")
    assert hashed != "TwiggyTest@2026"
    assert verify_password("TwiggyTest@2026", hashed) is True
    assert verify_password("WrongPass", hashed) is False


def test_jwt_create_decode_and_expiry():
    token = create_access_token("user-abc-123")
    payload = decode_access_token(token)
    assert payload["sub"] == "user-abc-123"

    expired = jwt.encode(
        {"sub": "user-abc-123", "exp": 1},
        settings.SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )
    with pytest.raises(jwt.ExpiredSignatureError):
        decode_access_token(expired)


def test_diet_and_allergen_guardrails():
    veg_dish = make_dish(veg_type="veg", jain_friendly=False)
    jain_dish = make_dish(veg_type="veg", jain_friendly=True)
    egg_dish = make_dish(veg_type="egg", jain_friendly=False)
    nonveg_dish = make_dish(veg_type="nonveg", jain_friendly=False)
    peanut_dish = make_dish(veg_type="veg", jain_friendly=True, allergens=["Peanut"])

    assert dish_matches_preferences(veg_dish, make_profile(diet="veg")) is True
    assert dish_matches_preferences(egg_dish, make_profile(diet="veg")) is False
    assert dish_matches_preferences(nonveg_dish, make_profile(diet="veg")) is False

    assert dish_matches_preferences(jain_dish, make_profile(diet="jain")) is True
    assert dish_matches_preferences(veg_dish, make_profile(diet="jain")) is False
    assert dish_matches_preferences(egg_dish, make_profile(diet="jain")) is False

    assert dish_matches_preferences(egg_dish, make_profile(diet="eggetarian")) is True
    assert dish_matches_preferences(nonveg_dish, make_profile(diet="eggetarian")) is False

    assert dish_matches_preferences(nonveg_dish, make_profile(diet="nonveg")) is True

    # Case-insensitive allergen check
    assert (
        dish_matches_preferences(
            peanut_dish, make_profile(diet="jain", allergens=["peanut"])
        )
        is False
    )
    assert (
        dish_matches_preferences(
            peanut_dish, make_profile(diet="jain", allergens=["dairy"])
        )
        is True
    )


def test_veg_type_filter():
    assert dish_matches_veg_filter(make_dish(veg_type="veg", jain_friendly=True), "jain") is True
    assert dish_matches_veg_filter(make_dish(veg_type="veg", jain_friendly=False), "jain") is False
    assert dish_matches_veg_filter(make_dish(veg_type="egg"), "egg") is True
    assert dish_matches_veg_filter(make_dish(veg_type="nonveg"), "veg") is False


def test_distance_and_eta_formula():
    assert calculate_distance_km(13.0, 77.6, 13.0, 77.6) == pytest.approx(0.0, abs=1e-6)
    dist = calculate_distance_km(13.0, 77.6, 13.09, 77.6)
    assert 9.5 < dist < 10.5
    # 10 km at 20 km/h = 30 min travel + 15 min prep = 45 min
    assert estimate_eta_minutes(10.0, 15) == 45


def test_mcp_has_exact_eight_typed_tools():
    tools = asyncio.run(mcp.list_tools())
    names = {t.name for t in tools}
    assert len(tools) == 8
    assert names == EXPECTED_MCP_TOOLS
    for tool in tools:
        assert tool.inputSchema is not None
        assert tool.outputSchema is not None


def test_confirmation_phrase_parsing():
    assert agent_service.is_explicit_confirmation("yes") is True
    assert agent_service.is_explicit_confirmation("Yes, confirm order!") is True
    assert agent_service.is_explicit_confirmation("haan kar do") is True
    assert agent_service.is_explicit_confirmation("जी हाँ") is True
    assert agent_service.is_explicit_confirmation("looks nice") is False
    assert agent_service.is_explicit_confirmation("maybe later") is False
    assert agent_service.is_explicit_confirmation("no") is False


def test_mcp_client_surfaces_tool_errors():
    fake_session = AsyncMock()
    fake_session.call_tool.return_value = SimpleNamespace(
        isError=True,
        structuredContent=None,
        content=[SimpleNamespace(text="Restaurant is currently closed.")],
    )
    result = asyncio.run(execute_mcp_tool(fake_session, "add_to_cart", {"dish_id": "D0001"}))
    assert result["isError"] is True
    assert "closed" in result["error"].lower()
    assert agent_service.tool_result_is_error(result) is True


def test_agent_cross_user_session_isolation():
    sid = "unit-test-session-isolation"
    agent_service.SESSIONS.pop(sid, None)
    agent_service.SESSIONS[sid] = {
        "owner_key": "user-1",
        "messages": [],
        "turn_number": 1,
        "pending_confirmation_id": None,
        "pending_total": None,
        "preview_turn": None,
        "awaiting_high_value_confirmation": False,
    }
    try:
        with pytest.raises(PermissionError):
            asyncio.run(
                agent_service.chat_with_genie(
                    access_token="token-2",
                    user_message="show my cart",
                    session_id=sid,
                    user_id="user-2",
                )
            )
    finally:
        agent_service.SESSIONS.pop(sid, None)


def test_agent_high_value_requires_two_confirmations_without_placing():
    sid = "unit-test-high-value"
    agent_service.SESSIONS[sid] = {
        "owner_key": "hv-user",
        "messages": [{"role": "system", "content": "sys"}],
        "turn_number": 1,
        "pending_confirmation_id": "fake-conf-id",
        "pending_total": 2500.0,
        "preview_turn": 1,
        "awaiting_high_value_confirmation": False,
    }
    try:
        with patch.object(agent_service, "connect_mcp") as mock_mcp:
            res = asyncio.run(
                agent_service.chat_with_genie(
                    access_token="hv-token",
                    user_message="yes",
                    session_id=sid,
                    user_id="hv-user",
                )
            )
            # First yes must NOT connect to MCP or call place_order.
            mock_mcp.assert_not_called()
            assert "above ₹2,000" in res["answer"]
            assert res["trace"] == []
            assert agent_service.SESSIONS[sid]["awaiting_high_value_confirmation"] is True
    finally:
        agent_service.SESSIONS.pop(sid, None)


def test_genie_ui_reads_answer_field_and_serves():
    html = (
        Path(__file__).resolve().parents[1] / "app" / "static" / "genie.html"
    ).read_text(encoding="utf-8")
    assert "data.answer" in html
    assert "data.message" not in html

    client = TestClient(app)
    resp = client.get("/genie")
    assert resp.status_code == 200
    assert "Twiggy Genie" in resp.text
    assert client.get("/health").status_code == 200
    assert client.post("/api/agent/chat", json={"message": "hi"}).status_code == 401


def test_sanitize_assistant_message_strips_extra_fields():
    fake_tc = SimpleNamespace(
        id="call_1",
        function=SimpleNamespace(name="add_to_cart", arguments='{"restaurant_id":"R001","dish_id":"D0001","quantity":1}'),
    )
    fake_msg = SimpleNamespace(
        role="assistant",
        content=None,
        reasoning="internal chain of thought",
        executed_tools=[{"x": 1}],
        tool_calls=[fake_tc],
    )
    cleaned = agent_service.sanitize_assistant_message(fake_msg)
    assert set(cleaned.keys()) == {"role", "content", "tool_calls"}
    assert cleaned["tool_calls"][0]["function"]["name"] == "add_to_cart"


def test_catalog_extraction_and_alignment():
    menu_result = {
        "restaurant_id": "R001",
        "restaurant_name": "Chaat Hub 1",
        "is_open": True,
        "dishes": [
            {"id": f"D000{i}", "name": f"Dish {i}", "price": 100 + i * 10, "veg_type": "veg", "jain_friendly": True}
            for i in range(1, 8)
        ],
    }
    catalog = agent_service.extract_catalog_from_tool("get_menu", menu_result)
    assert len(catalog) == 7
    assert catalog[0]["number"] == 1 and catalog[0]["dish_id"] == "D0001"
    assert catalog[6]["number"] == 7 and catalog[6]["dish_id"] == "D0007"

    # Reordered assistant reply should align numbering cleanly
    reply = "1. Dish 3 (₹130)\n2. Dish 1 (₹110)\n"
    aligned = agent_service.align_catalog_with_answer(catalog, reply)
    assert aligned[0]["dish_id"] == "D0003" and aligned[0]["number"] == 1
    assert aligned[1]["dish_id"] == "D0001" and aligned[1]["number"] == 2
    assert len(aligned) == 7


def test_format_safe_error_message_never_hides_rate_limit():
    import httpx
    from groq import APITimeoutError, BadRequestError, RateLimitError

    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    rl = RateLimitError("Rate limit reached", response=httpx.Response(429, request=req), body=None)
    assert "429" in agent_service.format_safe_error_message(rl)
    assert "connection nahi ho pa raha" not in agent_service.format_safe_error_message(rl)

    br = BadRequestError("Unsupported property reasoning", response=httpx.Response(400, request=req), body=None)
    assert "400" in agent_service.format_safe_error_message(br)

    to = APITimeoutError(request=req)
    assert "timed out" in agent_service.format_safe_error_message(to).lower()


def test_multiturn_add_numbered_dishes_preserves_catalog_and_shows_cart():
    sid = "unit-test-multiturn-add"
    agent_service.SESSIONS.pop(sid, None)

    dishes = [
        {"id": f"D000{i}", "name": f"Dish {i}", "price": 100.0, "veg_type": "veg", "jain_friendly": True}
        for i in range(1, 8)
    ]
    cart_state: dict[str, int] = {}

    async def fake_execute(_session, name, args):
        if name == "get_menu":
            return {"restaurant_id": "R001", "restaurant_name": "Chaat Hub 1", "is_open": True, "dishes": dishes}
        if name == "add_to_cart":
            did = args["dish_id"]
            if did == "D0005_BAD":
                raise RuntimeError("Different restaurant in cart")
            qty = int(args.get("quantity", 1))
            cart_state[did] = cart_state.get(did, 0) + qty
            return {"message": "Item added to cart.", "dish": did, "quantity_added": qty, "cart_revision": sum(cart_state.values()) + 1}
        if name == "view_cart":
            items = [
                {"dish_id": did, "dish_name": did, "quantity": q, "unit_price": 100.0, "subtotal": 100.0 * q}
                for did, q in cart_state.items()
            ]
            sub = sum(i["subtotal"] for i in items)
            fee = 30.0 if items else 0.0
            return {"cart_id": "c1", "restaurant_id": "R001", "items": items, "subtotal": sub, "delivery_fee": fee, "total": sub + fee}
        if name == "preview_order":
            return {"confirmation_id": "conf-123", "total": sum(cart_state.values()) * 100.0 + 30.0}
        return {"ok": True}

    def fake_tool(name):
        return SimpleNamespace(name=name, description=name, inputSchema={"type": "object", "properties": {}})

    fake_tools = [fake_tool(n) for n in EXPECTED_MCP_TOOLS]

    class FakeMCPCM:
        async def __aenter__(self):
            return object()
        async def __aexit__(self, *a):
            pass

    def mk_resp(content=None, tool_calls=None):
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(role="assistant", content=content, tool_calls=tool_calls))]
        )

    def mk_tc(idx, name, args):
        import json
        return SimpleNamespace(id=f"tc_{idx}", function=SimpleNamespace(name=name, arguments=json.dumps(args)))

    groq_replies = iter([
        # Turn 1: get_menu then reply with numbered dishes 1..7
        mk_resp(tool_calls=[mk_tc(1, "get_menu", {"restaurant_id": "R001"})]),
        mk_resp(content="\n".join(f"{i}. Dish {i} [R001 / D000{i}]" for i in range(1, 8))),
        # Turn 2: "Add 1 to 5"
        mk_resp(tool_calls=[mk_tc(i, "add_to_cart", {"restaurant_id": "R001", "dish_id": f"D000{i}", "quantity": 1}) for i in range(1, 6)]),
        mk_resp(content="Added dishes 1 to 5 to your cart."),
        # Turn 3: "Add 6 and 7 also" (plus one dish by qty 2)
        mk_resp(tool_calls=[
            mk_tc(10, "add_to_cart", {"restaurant_id": "R001", "dish_id": "D0006", "quantity": 1}),
            mk_tc(11, "add_to_cart", {"restaurant_id": "R001", "dish_id": "D0007", "quantity": 2}),
        ]),
        mk_resp(content="Added dishes 6 and 7 also."),
        # Turn 4: preview_order
        mk_resp(tool_calls=[mk_tc(20, "preview_order", {})]),
        mk_resp(content="Here is your preview. Reply yes to confirm."),
    ])

    fake_groq = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=lambda **kw: next(groq_replies))))
    )

    try:
        with (
            patch.object(agent_service, "connect_mcp", return_value=FakeMCPCM()),
            patch.object(agent_service, "list_mcp_tools", AsyncMock(return_value=fake_tools)),
            patch.object(agent_service, "execute_mcp_tool", side_effect=fake_execute),
            patch.object(agent_service, "get_groq_client", return_value=fake_groq),
        ):
            r1 = asyncio.run(agent_service.chat_with_genie("tok", "Show menu of R001", sid, "u1"))
            assert len(agent_service.SESSIONS[sid]["last_catalog"]) == 7

            r2 = asyncio.run(agent_service.chat_with_genie("tok", "Add 1 to 5", sid, "u1"))
            assert [t["tool"] for t in r2["trace"]].count("add_to_cart") == 5
            assert any(t["tool"] == "view_cart" for t in r2["trace"])
            assert "Updated Cart:" in r2["answer"]
            # Catalog must still be preserved after Turn 2 history compaction!
            assert "D0006" in agent_service.SESSIONS[sid]["messages"][0]["content"]
            assert "D0007" in agent_service.SESSIONS[sid]["messages"][0]["content"]

            r3 = asyncio.run(agent_service.chat_with_genie("tok", "Add 6 and 7 also", sid, "u1"))
            assert cart_state["D0006"] == 1
            assert cart_state["D0007"] == 2
            assert sum(cart_state.values()) == 8
            assert "Updated Cart:" in r3["answer"]

            r4 = asyncio.run(agent_service.chat_with_genie("tok", "Preview order", sid, "u1"))
            assert r4["pending_confirmation"] is True
            assert agent_service.SESSIONS[sid]["pending_confirmation_id"] == "conf-123"
    finally:
        agent_service.SESSIONS.pop(sid, None)


def test_single_tool_exception_does_not_crash_other_items():
    sid = "unit-test-partial-fail"
    agent_service.SESSIONS.pop(sid, None)
    cart_state: dict[str, int] = {}

    async def fake_execute(_session, name, args):
        if name == "add_to_cart":
            if args["dish_id"] == "D_BAD":
                raise RuntimeError("Dish contains peanut allergen")
            cart_state[args["dish_id"]] = args["quantity"]
            return {"message": "Item added to cart.", "dish": args["dish_id"]}
        if name == "view_cart":
            items = [{"dish_id": k, "dish_name": k, "quantity": v, "unit_price": 100.0, "subtotal": 100.0 * v} for k, v in cart_state.items()]
            return {"items": items, "delivery_fee": 30.0, "total": 130.0}
        return {}

    fake_tools = [SimpleNamespace(name=n, description=n, inputSchema={"type": "object", "properties": {}}) for n in EXPECTED_MCP_TOOLS]

    class FakeMCPCM:
        async def __aenter__(self): return object()
        async def __aexit__(self, *a): pass

    import json
    replies = iter([
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(role="assistant", content=None, tool_calls=[
            SimpleNamespace(id="1", function=SimpleNamespace(name="add_to_cart", arguments=json.dumps({"restaurant_id": "R001", "dish_id": "D_BAD", "quantity": 1}))),
            SimpleNamespace(id="2", function=SimpleNamespace(name="add_to_cart", arguments=json.dumps({"restaurant_id": "R001", "dish_id": "D_GOOD", "quantity": 1}))),
        ]))]),
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(role="assistant", content="Skipped D_BAD due to allergen; added D_GOOD.", tool_calls=None))]),
    ])
    fake_groq = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=lambda **kw: next(replies)))))

    try:
        with (
            patch.object(agent_service, "connect_mcp", return_value=FakeMCPCM()),
            patch.object(agent_service, "list_mcp_tools", AsyncMock(return_value=fake_tools)),
            patch.object(agent_service, "execute_mcp_tool", side_effect=fake_execute),
            patch.object(agent_service, "get_groq_client", return_value=fake_groq),
        ):
            res = asyncio.run(agent_service.chat_with_genie("tok", "Add both", sid, "u1"))
            assert "D_GOOD" in cart_state and "D_BAD" not in cart_state
            assert res["trace"][0]["result"]["isError"] is True
            assert "allergen" in res["trace"][0]["result"]["error"].lower()
            assert "Updated Cart:" in res["answer"]
    finally:
        agent_service.SESSIONS.pop(sid, None)
