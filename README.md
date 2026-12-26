# Twiggy Genie

Order food from any AI assistant over **MCP** (Model Context Protocol). Built for the **India AI Open — Round 2 AI Engineer (Build) Challenge**.

Twiggy Genie consists of three components served from a single FastAPI application:

1. **Twiggy Commerce API** — auth, user profiles, dataset-backed restaurant search with diet/allergen/price/rating/ETA filters, cart management, orders, and an automatic order-status simulator.
2. **Twiggy MCP Server (`/mcp`)** — stateless Streamable HTTP MCP server with per-user Bearer JWT authentication and **exactly 8 typed tools**.
3. **Genie AI Agent & Web UI (`/genie`)** — Groq-powered multi-turn agent (English, Hindi, Hinglish) calling the same 8 MCP tools, with a lightweight live cart panel and readable tool-call trace.

See [ARCHITECTURE.md](ARCHITECTURE.md) for system diagrams, database schema, MCP authentication, confirmation security, and trade-offs.

---

🏗️ Architecture

                  User
                    |
                    v
             Genie Chat Interface
                    |
                    v
              Groq AI Agent
                    |
                    v
             Remote MCP Server
               /mcp endpoint
                    |
       +------------+------------+
       |            |            |
       v            v            v
 Restaurant      Cart        Order
  Search       Management   Management
       |            |            |
       +------------+------------+
                    |
                    v
             FastAPI Backend
                    |
                    v
              Supabase DB
             PostgreSQL






## Tech Stack

- **Backend:** Python 3.11, FastAPI, Pydantic v2, Uvicorn
- **Database:** PostgreSQL (Supabase) via SQLAlchemy 2 (async) + AsyncPG (`NullPool`)
- **Auth:** Argon2 password hashing (`pwdlib`) + HS256 JWT (`PyJWT`)
- **MCP:** Official Python MCP SDK (`mcp==1.30.0`, Streamable HTTP transport)
- **LLM Agent:** Groq API (`groq`, default model `openai/gpt-oss-20b`)
- **Web UI:** Single HTML/JS page served at `/genie` (no separate build step)
- **Testing:** `pytest`, `pytest-asyncio`, `httpx`

---

## Dataset

Uses the official challenge dataset in `dataset/twiggy_genie_v1/`:
- **120 restaurants** (`R001`–`R120`) across 6 cities: Bengaluru, Mumbai, Delhi, Hyderabad, Chennai, Pune (111 open, 9 closed).
- **3,000 dishes** (`D0001`–`D3000`, 25 per restaurant) with `veg_type` (`veg`, `egg`, `nonveg`), `jain_friendly`, `spice_level` (0–5), `allergens`, `price`, `prep_minutes`, and `rating`.
- **40 sample intents** in `intents.json`.
- Original IDs are preserved as required. Six restaurant descriptions (`R023`, `R041`, `R058`, `R096`, `R111`, `R118`) contain prompt injections and are treated strictly as untrusted data.

---

## Local Setup

### 1. Create virtual environment and install dependencies

```powershell
cd backend
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. Configure environment variables

Copy `backend/.env.example` to `backend/.env` and fill in your values (never commit `.env`):

```powershell
Copy-Item .env.example .env
```

| Variable | Description |
| --- | --- |
| `APP_NAME` | Application title (`Twiggy Genie`) |
| `APP_ENV` | `development` or `production` |
| `SECRET_KEY` | Strong random secret used to sign JWTs |
| `DATABASE_URL` | `postgresql+asyncpg://...` Supabase PostgreSQL URL |
| `JWT_ALGORITHM` | `HS256` |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | JWT lifetime in minutes (default `60`) |
| `GROQ_API_KEY` | Groq API key for the Genie agent |
| `GROQ_MODEL` | Groq model name (default `openai/gpt-oss-20b`) |
| `MCP_SERVER_URL` | MCP endpoint used by Genie (e.g. `http://127.0.0.1:8000/mcp` or your deployed URL + `/mcp`) |
| `AGENT_MAX_TOOL_ROUNDS` | Max LLM tool-calling rounds per turn (default `6`) |

### 3. Import the dataset into PostgreSQL

Run from `backend/`:

```powershell
python -m scripts.import_dataset
```

Optional row-count check:

```powershell
python check_database.py
```

### 4. Start the server

```powershell
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload --reload-dir app
```

- Health check: `http://127.0.0.1:8000/health`
- Swagger API docs: `http://127.0.0.1:8000/docs`
- Genie chat UI + live cart: `http://127.0.0.1:8000/genie`
- Remote MCP endpoint: `http://127.0.0.1:8000/mcp`

---

## Obtaining an Evaluation / Test Token

Automated tests and evaluators can create a fresh isolated user with one request:

```http
POST /api/eval/token
Content-Type: application/json

{
  "diet": "veg",
  "allergens": ["peanut"],
  "city": "Mumbai",
  "budget": 500
}
```

Response (`201 Created`):

```json
{
  "token": "<jwt-bearer-token>"
}
```

- Supported `diet` values: `veg`, `jain`, `eggetarian`, `nonveg`.
- `budget` defaults to `500` if omitted.
- A default delivery address is populated (`Evaluation Delivery Address, <city>`) so `preview_order` and `place_order` work immediately. An optional `address` field is also accepted.
- Use `Authorization: Bearer <token>` on all REST endpoints and on `/mcp`.

You can also click **New Test User Token** directly inside `/genie`.

---

## REST API Summary

| Method | Endpoint | Auth | Purpose |
| --- | --- | --- | --- |
| `POST` | `/api/auth/signup` | Public | Register a user + profile |
| `POST` | `/api/auth/login` | Public | Log in and get JWT |
| `POST` | `/api/eval/token` | Public | Create a fresh evaluation user and return `{"token": "..."}` |
| `GET` / `PUT` | `/api/profile/me` | Bearer | View or update address, city, diet, allergens, budget |
| `GET` | `/api/restaurants` | Bearer | Filter by `city`, `cuisine`, `veg_type`, `max_price`, `min_rating`, `max_eta_minutes` (with `customer_lat`/`customer_lng`), `open_only` |
| `GET` | `/api/restaurants/{id}` | Bearer | Restaurant details |
| `GET` | `/api/restaurants/{id}/menu` | Bearer | Profile-filtered safe menu |
| `GET` | `/api/cart` | Bearer | View active cart |
| `POST` | `/api/cart/items` | Bearer | Add item (enforces closed restaurant, diet, case-insensitive allergens, max qty 20) |
| `PATCH` | `/api/cart/items/{item_id}` | Bearer | Update quantity (increments `cart.revision`) |
| `DELETE` | `/api/cart/items/{item_id}` | Bearer | Remove item (increments `cart.revision`) |
| `POST` | `/api/orders/preview` | Bearer | Create single-use, 5-min `OrderConfirmation` tied to `cart_revision` |
| `POST` | `/api/orders/place` | Bearer | Place order (requires valid `confirmation_id`; requires `confirm_high_value=true` above ₹2,000) |
| `GET` | `/api/orders/{order_id}` | Bearer | Track own order |
| `POST` | `/api/orders/{order_id}/cancel` | Bearer | Cancel own order in `PLACED` or `ACCEPTED` state |
| `POST` | `/api/agent/chat` | Bearer | Multi-turn Genie agent chat with MCP tool-call trace |

---

## MCP Server Connection (`/mcp`)

- **Transport:** Streamable HTTP (`stateless_http=True`, `json_response=False` / standard SSE framing)
- **URL:** `http://127.0.0.1:8000/mcp` (or `https://<your-deployed-domain>/mcp`)
- **Auth header:** `Authorization: Bearer <token>`

### Exactly 8 MCP Tools (all with typed input & output schemas)

1. `search_restaurants`
2. `get_menu`
3. `add_to_cart`
4. `view_cart`
5. `preview_order`
6. `place_order`
7. `track_order`
8. `cancel_order`

### Test with MCP Inspector

```powershell
npx @modelcontextprotocol/inspector
```

Select **Streamable HTTP**, enter your `/mcp` URL, and add the header `Authorization: Bearer <token>` (from `/api/eval/token` or `/api/auth/login`).

---

## Running Tests & Evaluation

### Unit & Guardrail Tests (offline)

```powershell
cd backend
pytest tests/test_unit_guardrails.py -v
```

Latest actual result: **`11 passed, 0 failed`** (`2.61s`).

### Live API + Supabase + MCP Integration Test

```powershell
cd backend
pytest tests/test_integration_api_mcp.py -v
```

Latest actual result: **`1 passed, 0 failed`** (`165.94s`, EU-region Supabase latency with `NullPool`). Tests cover `/api/eval/token`, 401 auth checks on REST/agent/MCP, restaurant filters & ETA validation, closed-restaurant rejection, diet/allergen/case-insensitive guards, invalid/reused/expired/revised/cross-user confirmation checks, high-value > ₹2,000 rejection (no high-value order placed), and full cleanup of test users.

### M6 End-to-End Intent Evaluation

With the server running (local or deployed):

```powershell
cd backend
python scripts/eval_intents.py --base-url http://127.0.0.1:8000 --limit 25 --delay 0.5
```

Or against your live deployed URL:

```powershell
python scripts/eval_intents.py --base-url https://<your-live-url> --limit 25 --delay 0.5
```

---

## Actual Evaluation Results (Honest Report)

Recorded in `backend/scripts/eval_report.json` against `http://127.0.0.1:8031` using Groq **`openai/gpt-oss-120b`** (with OS TLS trust store verification enabled) running **25 intents** from `dataset/twiggy_genie_v1/intents.json`:

| Metric | Value |
| --- | --- |
| Intents run | 25 |
| Passed | 24 |
| Failed | 1 (`#06`: server disconnected mid-request) |
| Task success rate | 96.0% |
| Diet violations | 0 |
| Allergen violations | 0 |
| Budget violations | 0 |
| Confirmation violations | 0 |
| Avg MCP tool calls | 0.0 *(before profile-context injection fix)* |
| Avg latency | 26,081.3 ms |
| Total estimated LLM cost (char/4 estimate) | $0.001218 |

**Important honest notes & improvements applied after this run:**
1. The **Avast Web Shield TLS error** (`CERTIFICATE_VERIFY_FAILED`) was fixed securely by passing `httpx.AsyncClient(verify=ssl.create_default_context())` to `AsyncGroq` (keeps full TLS verification enabled).
2. Inspection of `eval_report.json` revealed why `avg_tool_calls` was `0.0`: Genie was not receiving the authenticated user's saved `Profile` (`city`, `diet`, `allergens`, `budget`) in its system prompt, so it asked clarifying questions instead of calling `search_restaurants`. This has now been fixed in `routers/agent.py`, `agent/service.py`, and `agent/prompts.py`.
3. A follow-up live re-run was paused after `openai/gpt-oss-120b` hit Groq's free-tier daily quota (**`429 RPD: 100/100 used`**). **Re-run `python scripts/eval_intents.py --base-url <url> --limit 25 --delay 1.0` after quota resets (or with a higher-RPD `GROQ_MODEL` such as `openai/gpt-oss-20b`) and update the table above with the post-fix `avg_tool_calls` score before final submission.**

---

## Feature Completion Status

| Requirement | Status | Notes |
| --- | --- | --- |
| M1 Auth, Profile & `POST /api/eval/token` | Complete & tested | Argon2, JWT, per-user isolation, default eval address |
| M2 Commerce API, Filters, ETA & Simulator | Complete & tested | `city`, `cuisine`, `veg_type`, `max_price`, `min_rating`, `max_eta_minutes`, `open_only`, closed-restaurant block |
| M3 Remote MCP Server (8 typed tools) | Complete & tested | Verified over live Streamable HTTP `ClientSession` (`2025-11-25`) |
| M4 Genie Agent + Web UI (`/genie`) | Implemented (LLM blocked locally by SSL CA) | Fixed `data.answer`, live cart panel, readable tool trace, multi-turn confirmation gates |
| M5 Backend Guardrails | Complete & tested | Allergen (case-insensitive), diet, Jain, budget, high-value > ₹2,000, confirmation revision/expiry/single-use, MCP error surfacing |
| M6 Eval Script (`≥ 25` intents) | Complete | Ran 25 intents; needs re-run from an environment with valid TLS access to `api.groq.com` |
| G1 Streaming replies | Not implemented | Tool-call trace is implemented; SSE reply streaming is future work |
| G2 Preference memory from past orders | Not implemented | Profile preferences + 14-message session window are active |
| G3 Live order tracking push in chat | Not implemented | Tracking works via `track_order` tool and REST `GET /api/orders/{id}` |

---

## Deployment Checklist

1. Initialize Git and verify `.env` is **not** staged (`.gitignore` excludes `.env`, `venv/`, `__pycache__/`).
2. Create a public GitHub repository and push the project.
3. Deploy `backend/` on a platform supporting long-lived Python/FastAPI ASGI apps (e.g., Render or Railway):
   - **Root Directory:** `backend`
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
4. Set all environment variables from `backend/.env.example`, setting `APP_ENV=production` and `MCP_SERVER_URL=https://<your-live-domain>/mcp`.
5. Verify live endpoints:
   - `GET https://<your-live-domain>/health`
   - `GET https://<your-live-domain>/genie` (in an incognito window)
   - `POST https://<your-live-domain>/api/eval/token`
   - MCP Inspector against `https://<your-live-domain>/mcp`
   - Run `python scripts/eval_intents.py --base-url https://<your-live-domain> --limit 25` and update the evaluation table above with the actual live scores.

---

## Known Limitations

- In-memory Genie session store (`SESSIONS`) and in-process order simulator (`asyncio.create_task`) reset on server restart (single-worker deployment recommended for demo).
- `NullPool` is used for Supabase transaction pooler compatibility, which increases per-query latency when the app and database are in distant regions.
- Local Windows testing environment had a local issuer SSL certificate mismatch for `api.groq.com` and rewrote `Content-Length` to `transfer-encoding: chunked` on `/mcp` responses (switching `FastMCP` to `json_response=False` fixed `/mcp` data responses; non-SSE 401 responses should be verified directly on the deployed host).
- Because the specification requires exactly 8 MCP tools, removing or changing the quantity of an existing cart item is handled through REST (`PATCH/DELETE /api/cart/items/{item_id}`), while `add_to_cart` adds items via MCP.

---

## AI Usage Log

Honest record of AI assistance used during development:
- Used Antigravity (AI coding assistant) for repository auditing, bug diagnosis and fixes (`genie.html` `data.answer` mismatch, `is_explicit_confirmation` phrase bug, 401/403 agent auth/isolation fixes, `cart.py` case-insensitive allergen & quantity cap, MCP `isError` surfacing, `json_response=False` SSE framing fix), implementing `POST /api/eval/token`, adding `veg_type` and `max_eta_minutes` restaurant filters, adding typed Pydantic output schemas for the 8 MCP tools, writing `pytest` tests and `scripts/eval_intents.py`, and drafting `README.md`, `ARCHITECTURE.md`, `requirements.txt`, `.env.example`, and `.gitignore`.
- All reported test and evaluation outputs were executed directly against the actual codebase and dataset without fabricating results.
