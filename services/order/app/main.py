# order service – ShopMesh
# Checkout: read the user's cart, then in ONE database transaction reduce stock
# and store the order; finally empty the cart.
# Called by: frontend. Calls: cart (HTTP) + postgres (shared DB with product).

import logging
import os
from datetime import datetime

import httpx
import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

# Config from env vars (no defaults → fail fast)
DATABASE_URL = os.environ["DATABASE_URL"]   # same Postgres as product (shared database)
CART_URL = os.environ["CART_URL"]           # local: http://localhost:8002 · compose: http://cart:8002

# Reuse uvicorn's logger so our warnings show up in `docker compose logs order`
log = logging.getLogger("uvicorn.error")

app = FastAPI(title="order-service", version="0.1.0")

# --- Trace header propagation (Day 26) ---
# Envoy creates the spans, but only the app knows which outgoing call belongs to which incoming request.
# Copy these headers from the incoming request to every outgoing call, so Jaeger joins all spans into one trace.
import contextvars
from fastapi import Request as _TraceRequest

TRACE_HEADERS = ("x-request-id", "traceparent", "tracestate", "x-b3-traceid", "x-b3-spanid",
                 "x-b3-parentspanid", "x-b3-sampled", "x-b3-flags", "b3")
_incoming_trace = contextvars.ContextVar("incoming_trace_headers", default={})  # one value per request


@app.middleware("http")
async def keep_trace_headers(request: _TraceRequest, call_next):
    """Remember the trace headers of the request being handled (runs before the endpoint)."""
    _incoming_trace.set({k: v for k, v in request.headers.items() if k in TRACE_HEADERS})
    return await call_next(request)


def trace_headers() -> dict:
    """Trace headers to attach to an outgoing call made while handling the current request."""
    return dict(_incoming_trace.get())
# --- end trace header propagation ---



# ---------- Data models ----------

class OrderItem(BaseModel):
    product_id: int
    name: str
    quantity: int
    unit_price: float        # price AT CHECKOUT time (copied from products)


class Order(BaseModel):
    id: int
    user_id: str
    total: float
    created_at: datetime     # filled by Postgres (DEFAULT now())
    items: list[OrderItem]


# ---------- Helpers ----------

def get_conn():
    """New Postgres connection; rows come back as dicts. Give up after 3 s."""
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=3)


def fetch_cart(user_id: str) -> list[dict]:
    """GET {CART_URL}/cart/{user_id} → list of cart lines.

    cart unreachable → 503; cart answers an error (e.g. its own 503
    because product is down) → 502 Bad Gateway.
    """
    try:
        resp = httpx.get(f"{CART_URL}/cart/{user_id}", headers=trace_headers(), timeout=5.0)
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="cart service unavailable")
    if resp.status_code != 200:
        raise HTTPException(status_code=502, detail="cart service error")
    return resp.json()["items"]   # [{"product_id": 1, "name": ..., "quantity": 2, ...}]


def clear_cart(user_id: str) -> None:
    """Best effort: the order is already saved, so a failure here must NOT fail
    the checkout. We only log a warning (the user can empty the cart later)."""
    try:
        httpx.delete(f"{CART_URL}/cart/{user_id}", headers=trace_headers(), timeout=5.0)
    except httpx.RequestError:
        log.warning("order placed but could not clear cart of %s", user_id)


# ---------- Endpoints ----------

@app.get("/health")
def health():
    """Liveness: the process is running."""
    return {"status": "ok"}


@app.get("/ready")
def ready():
    """Readiness: our own data store (Postgres) is reachable. Does NOT check cart."""
    try:
        with get_conn() as conn:
            conn.execute("SELECT 1")
    except psycopg.OperationalError:
        raise HTTPException(status_code=503, detail="database unavailable")
    return {"status": "ready"}


@app.post("/orders/{user_id}", response_model=Order, status_code=201)
def checkout(user_id: str):
    """POST /orders/duy → place an order from duy's cart.

    201 order created · 400 empty cart · 409 not enough stock (nothing changed)
    """
    items = fetch_cart(user_id)
    if not items:
        # 400 Bad Request: the request makes no sense in the current state
        raise HTTPException(status_code=400, detail="cart is empty")

    with get_conn() as conn:
        # BEGIN … COMMIT. Any exception inside this block → ROLLBACK:
        # every UPDATE/INSERT done so far is undone, as if nothing happened.
        with conn.transaction():
            lines = []
            for item in items:
                # Reduce stock ONLY IF there is enough, in one atomic statement.
                # Two customers checking out at the same time cannot both take
                # the last item: Postgres locks the row while it updates it.
                row = conn.execute(
                    """
                    UPDATE products
                       SET stock = stock - %s
                     WHERE id = %s AND stock >= %s
                 RETURNING id, name, price
                    """,
                    (item["quantity"], item["product_id"], item["quantity"]),
                ).fetchone()   # RETURNING → we get the updated row back (or None)
                if row is None:
                    # No row updated → not enough stock.
                    # 409 Conflict: valid request, but it clashes with the current data.
                    # Raising here also triggers the ROLLBACK above.
                    raise HTTPException(status_code=409, detail=f"out of stock: {item['name']}")
                lines.append({
                    "product_id": row["id"],
                    "name": row["name"],
                    "quantity": item["quantity"],
                    "unit_price": row["price"],   # price from the DB, not from the cart
                })

            total = sum(line["unit_price"] * line["quantity"] for line in lines)

            # Header of the "receipt" → one row in orders
            order = conn.execute(
                "INSERT INTO orders (user_id, total) VALUES (%s, %s) "
                "RETURNING id, user_id, total, created_at",
                (user_id, total),
            ).fetchone()

            # Lines of the "receipt" → one row per product in order_items
            for line in lines:
                conn.execute(
                    "INSERT INTO order_items (order_id, product_id, quantity, unit_price) "
                    "VALUES (%s, %s, %s, %s)",
                    (order["id"], line["product_id"], line["quantity"], line["unit_price"]),
                )
        # ← leaving the `with conn.transaction()` block without error = COMMIT

    clear_cart(user_id)   # only after the order is safely stored
    return {**order, "items": lines}


@app.get("/orders/{order_id}", response_model=Order)
def get_order(order_id: int):
    """GET /orders/1 → the order with its lines (JOIN order_items + products)."""
    with get_conn() as conn:
        order = conn.execute(
            "SELECT id, user_id, total, created_at FROM orders WHERE id = %s",
            (order_id,),
        ).fetchone()
        if order is None:
            raise HTTPException(status_code=404, detail="order not found")
        items = conn.execute(
            """
            SELECT oi.product_id, p.name, oi.quantity, oi.unit_price
              FROM order_items oi
              JOIN products p ON p.id = oi.product_id   -- add the product name
             WHERE oi.order_id = %s
             ORDER BY oi.id
            """,
            (order_id,),
        ).fetchall()
    return {**order, "items": items}