# cart service – ShopMesh
# Keeps each user's shopping cart in Redis and asks the product service for
# names/prices. Called by: frontend (view / add), order (read + clear at checkout).

import os

import httpx   # HTTP client: lets cart call another service (product) over HTTP
import redis   # Redis client: HSET / HGETALL / HINCRBY ... as Python methods
from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field

# Config from environment variables, no defaults → fail fast if missing
REDIS_URL = os.environ["REDIS_URL"]      # local: redis://localhost:6379/0 · compose: redis://redis:6379/0
PRODUCT_URL = os.environ["PRODUCT_URL"]  # local: http://localhost:8001    · compose: http://product:8001

# decode_responses=True → Redis returns "3" (str) instead of b"3" (bytes)
r = redis.Redis.from_url(REDIS_URL, decode_responses=True)

app = FastAPI(title="cart-service", version="0.1.0")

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



# ---------- Data models (the API "contract") ----------

class AddItem(BaseModel):
    """Body of POST /cart/{user_id}/items, e.g. {"product_id": 1, "quantity": 2}"""
    product_id: int
    # default 1; gt=0 → quantity must be > 0, otherwise FastAPI answers 422
    quantity: int = Field(default=1, gt=0)


class CartLine(BaseModel):
    """One line of the cart, enriched with data from the product service."""
    product_id: int
    name: str
    price: float
    quantity: int
    subtotal: float          # price × quantity


class Cart(BaseModel):
    user_id: str
    items: list[CartLine]
    total: float             # sum of all subtotals


# ---------- Helpers ----------

def cart_key(user_id: str) -> str:
    """Redis key convention "type:id" → cart:duy"""
    return f"cart:{user_id}"


def fetch_product(product_id: int) -> dict:
    """Service-to-service call: GET {PRODUCT_URL}/products/{id}.

    Translates product's answer into errors that make sense for OUR caller:
      product says 404       → 404 (that product does not exist)
      product unreachable    → 503 (dependency down, try again later)
      product answers 5xx    → 502 (Bad Gateway: the service behind us failed)
    """
    try:
        # timeout=3 → never wait forever for another service
        resp = httpx.get(f"{PRODUCT_URL}/products/{product_id}", headers=trace_headers(), timeout=3.0)
    except httpx.RequestError:
        # connection refused / DNS failure / timeout
        raise HTTPException(status_code=503, detail="product service unavailable")
    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail=f"product {product_id} not found")
    if resp.status_code != 200:
        raise HTTPException(status_code=502, detail="product service error")
    return resp.json()       # {"id": 1, "name": "...", "price": 59.0, "stock": 20}


def build_cart(user_id: str) -> Cart:
    """Read the hash from Redis and enrich each line with product data."""
    raw = r.hgetall(cart_key(user_id))   # {"1": "3", "2": "1"} → everything is a string
    items = []
    for pid, qty in raw.items():
        product = fetch_product(int(pid))   # name + current price come from product
        quantity = int(qty)                 # "3" → 3
        items.append(CartLine(
            product_id=product["id"],
            name=product["name"],
            price=product["price"],
            quantity=quantity,
            subtotal=round(product["price"] * quantity, 2),
        ))
    items.sort(key=lambda line: line.product_id)   # stable order for the frontend
    total = round(sum(line.subtotal for line in items), 2)
    return Cart(user_id=user_id, items=items, total=total)


# ---------- Endpoints ----------

@app.get("/health")
def health():
    """Liveness: process is running (does not check Redis/product)."""
    return {"status": "ok"}


@app.get("/ready")
def ready():
    """Readiness: can we reach Redis? 503 if not."""
    try:
        r.ping()                     # same as redis-cli PING → PONG
    except redis.RedisError:
        raise HTTPException(status_code=503, detail="redis unavailable")
    return {"status": "ready"}


@app.get("/cart/{user_id}", response_model=Cart)
def get_cart(user_id: str):
    """GET /cart/duy → the cart with names, prices, subtotals and total."""
    return build_cart(user_id)


@app.post("/cart/{user_id}/items", response_model=Cart, status_code=201)
def add_item(user_id: str, item: AddItem):
    """POST /cart/duy/items → add a product (201 Created = something was added)."""
    fetch_product(item.product_id)   # validate FIRST: never store an unknown product
    # HINCRBY: add quantity to this product's field (creates it if missing)
    r.hincrby(cart_key(user_id), item.product_id, item.quantity)
    return build_cart(user_id)


@app.delete("/cart/{user_id}", status_code=204)
def clear_cart(user_id: str):
    """DELETE /cart/duy → empty the cart (204 No Content = done, nothing to return)."""
    r.delete(cart_key(user_id))
    return Response(status_code=204)