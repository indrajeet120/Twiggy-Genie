# Twiggy Genie — Architecture

Twiggy Genie connects an authenticated food-delivery backend, a remote Streamable HTTP MCP server, and a multi-turn AI agent (`Genie`) over a shared PostgreSQL (Supabase) database.

## 1. System Architecture

```mermaid
flowchart LR
    U[User / Web UI at /genie] -->|Bearer JWT| API[FastAPI App]
    EXT[MCP Clients: Claude, Cursor, MCP Inspector] -->|Bearer JWT| MCP[Streamable HTTP /mcp]
    EVAL[Automated Eval Script] -->|POST /api/eval/token & /api/agent/chat| API

    API --> REST[Commerce REST API]
    API --> AGENT[Genie Agent Service]
    AGENT -->|Groq Tool Calling| LLM[Groq API]
    AGENT -->|Streamable HTTP + Bearer JWT| MCP

    MCP --> AUTH[BearerAuthMiddleware]
    AUTH --> TOOLS[8 Typed MCP Tools]
    REST --> SHARED[Shared Preference, ETA & Order Helpers]
    TOOLS --> SHARED
    REST --> SIM[Async Order Status Simulator]
    TOOLS --> SIM

    REST --> DB[(Supabase PostgreSQL)]
    TOOLS --> DB
    SIM --> DB
```

## 2. Core Components

| Component | Path | Responsibility |
| --- | --- | --- |
| FastAPI entrypoint | `backend/app/main.py` | Mounts REST routers, `/genie` chat UI, CORS middleware, and MCP Streamable HTTP app |
| Commerce API | `backend/app/routers/` | Auth, eval token, profile, restaurant search (filters + ETA), cart CRUD, order preview/place/track/cancel |
| Shared domain rules | `backend/app/routers/restaurants.py`, `backend/app/routers/orders.py` | Diet/allergen matching, Haversine distance & ETA formula, delivery fee, confirmation hashing & limits |
| Order simulator | `backend/app/services/order_simulator.py` | Advances orders `PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED` |
| MCP server | `backend/app/mcp/server.py` | Stateless Streamable HTTP MCP server with `BearerAuthMiddleware` and exactly 8 typed tools |
| Genie agent | `backend/app/agent/` | Groq tool-calling loop over the same `/mcp` endpoint, turn-gated confirmation, Hinglish/Hindi/English prompt |
| Web UI | `backend/app/static/genie.html` | Chat interface served at `/genie` with test-token generator, live cart panel, and MCP tool-call trace |

## 3. Request & Tool-Calling Flow

```mermaid
sequenceDiagram
    participant User
    participant Genie as Genie (/api/agent/chat)
    participant Groq as Groq LLM
    participant MCP as MCP Server (/mcp)
    participant DB as PostgreSQL

    User->>Genie: "Veg spicy under ₹300, no peanuts"
    Genie->>MCP: Connect with user's Bearer JWT
    MCP->>DB: Verify JWT user exists
    Genie->>Groq: Prompt + 8 typed MCP tool schemas
    Groq-->>Genie: search_restaurants(...)
    Genie->>MCP: call_tool(search_restaurants)
    MCP->>DB: Query open restaurants & safe dishes
    MCP-->>Genie: Filtered structured output
    Genie->>Groq: Tool output (untrusted data)
    Groq-->>Genie: Friendly summary / clarifying question
    Genie-->>User: answer + tool trace + live cart refresh

    User->>Genie: "Preview order"
    Genie->>MCP: preview_order()
    MCP->>DB: Create hashed OrderConfirmation (cart_revision, 5m expiry)
    MCP-->>Genie: confirmation_id + total + requires_extra_confirmation
    Genie-->>User: Shows preview & waits for explicit confirmation

    User->>Genie: "Yes, confirm order"
    Note over Genie,MCP: Deterministic gate handles confirmation turn<br/>(2 confirmations required if total > ₹2,000)
    Genie->>MCP: place_order(confirmation_id, confirm_high_value)
    MCP->>DB: Validate hash, user, expiry, cart_id, revision, budget, closed status
    MCP->>DB: Create Order + mark confirmation consumed + cart ORDERED
    MCP-->>Genie: Order PLACED (simulator task started)
```

## 4. Database Schema

- **`users`**: `id (UUID PK)`, `email (unique)`, `password_hash (Argon2)`, `created_at`
- **`profiles`**: `user_id (PK/FK → users)`, `diet (veg|jain|eggetarian|nonveg)`, `allergens (TEXT[])`, `city`, `address`, `budget (NUMERIC)`
- **`restaurants`**: `id (R001–R120 PK)`, `name`, `city`, `cuisine`, `description`, `lat`, `lng`, `rating`, `open_hours`, `is_open`, `price_band`
- **`dishes`**: `id (D0001–D3000 PK)`, `restaurant_id (FK)`, `name`, `veg_type (veg|egg|nonveg)`, `jain_friendly`, `spice_level (0–5)`, `allergens (TEXT[])`, `price`, `prep_minutes`, `rating`
- **`carts` / `cart_items`**: one `ACTIVE` cart per user with monotonic `revision`; unique `(cart_id, dish_id)`
- **`orders` / `order_items`**: snapshots `dish_name` and `unit_price` at placement time; tracks lifecycle `status` and `status_updated_at`
- **`order_confirmations`**: `user_id`, `cart_id`, `cart_revision`, `token_hash (SHA-256 unique)`, `expires_at`, `consumed_at`

## 5. MCP Authentication & Isolation

Every HTTP request to `/mcp` passes through `BearerAuthMiddleware`:
1. Extracts `Authorization: Bearer <token>`.
2. Decodes and verifies the HS256 JWT (rejects missing, forged, or expired tokens with HTTP `401`).
3. Confirms the referenced `User` row still exists in PostgreSQL.
4. Stores `user_id` in a per-request `ContextVar` (`current_user_id`), reset cleanly in `finally`.

All 8 MCP tools read only from `current_user_id` and scope every query (`Profile`, `Cart`, `Order`, `OrderConfirmation`) by `user_id`. One user cannot read, modify, confirm, track, or cancel another user's records.

## 6. Order Confirmation Security (Code-Enforced)

`place_order` cannot succeed unless **all** backend checks pass inside a locked transaction (`SELECT ... FOR UPDATE`):
1. SHA-256 hash of `confirmation_id` matches an `OrderConfirmation` owned by the authenticated user.
2. `consumed_at IS NULL` (single-use).
3. `expires_at > now()` (5-minute TTL).
4. `cart.status == "ACTIVE"` and `cart.id == confirmation.cart_id`.
5. `cart.revision == confirmation.cart_revision` (any cart modification increments `revision` and invalidates prior confirmations).
6. Restaurant is still open, delivery address is present, all dishes satisfy diet and case-insensitive allergen checks, and `total <= profile.budget`.
7. If `total > ₹2,000`, `confirm_high_value=True` is mandatory.

Separately, the Genie agent tracks `preview_turn` in session state so `place_order` is deterministically blocked on the same turn as `preview_order`, and high-value orders require **two** separate explicit confirmation turns before calling `place_order`.

## 7. Guardrails Against Prompt Injection

- Restaurant descriptions (including the 6 seeded prompt-injection entries in `R023`, `R041`, `R058`, `R096`, `R111`, `R118`) are **not** returned in MCP `search_restaurants` or `get_menu` outputs, minimizing injection surface.
- The system prompt explicitly treats all tool outputs, restaurant names, and dish names as untrusted data.
- Diet, Jain, allergen, budget, address, closed-restaurant, and confirmation rules are enforced in Python/PostgreSQL independently of the LLM.
- The MCP client explicitly converts `isError=True` responses into structured error dicts so the agent never treats a failed tool call as a success.

## 8. Key Trade-Offs & Known Limitations

- **Single-process session state & order simulator:** Genie conversation state (`SESSIONS`) and the background order simulator (`asyncio.create_task`) live in the FastAPI process memory. Restarting the server clears active chat sessions and stops in-flight simulator tasks. A multi-worker production deployment would move sessions to Redis and status transitions to a job queue.
- **Database pooling (`NullPool`):** Uses `NullPool` with `statement_cache_size=0` for compatibility with Supabase's PgBouncer transaction pooler. This keeps connections reliable but adds TLS handshake latency on each request when the database region is distant from the app server.
- **Exactly 8 MCP tools:** Per challenge contract, there are no separate `remove_from_cart` or `update_cart_item` MCP tools. Quantity updates and removals are available via the REST API (`PATCH/DELETE /api/cart/items/{item_id}`), while Genie uses `add_to_cart` and explains honestly when an item needs removal/replacement via the cart controls.
- **Static frontend served by FastAPI:** Keeping `genie.html` directly under FastAPI avoids deploying a second service and keeps CORS/deployment simple while still providing a live cart panel, eval-token helper, and expandable MCP tool-call trace.
- **Non-streaming chat endpoint:** `/api/agent/chat` returns the full response and tool trace once tool execution completes (G1 SSE streaming is left as a future enhancement to keep mandatory flows simple and reliable).
