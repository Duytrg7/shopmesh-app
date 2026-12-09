# frontend service – ShopMesh
# The only entry point for customers. Renders HTML on the server (Jinja2) and
# calls product / cart / order INSIDE the network (BFF = Backend For Frontend).
# The browser never talks to the other services directly.

import os

import httpx
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from urllib.parse import urlencode   # safely encode values for a URL query string

# Where the other services live (compose: service names · local: localhost ports)
PRODUCT_URL = os.environ["PRODUCT_URL"]   # http://product:8001
CART_URL = os.environ["CART_URL"]         # http://cart:8002
ORDER_URL = os.environ["ORDER_URL"]       # http://order:8003

USER_ID = "duy"   # demo shop: no login, one fixed customer

app = FastAPI(title="frontend", version="0.1.0")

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

# Jinja2 reads HTML files from this folder and fills in {{ variables }}
templates = Jinja2Templates(directory="app/templates")


def call(method: str, url: str, **kwargs):
    """Call another service. Returns the httpx Response, or None if unreachable
    (so a dead service shows an error banner instead of crashing the page)."""
    try:
        kwargs["headers"] = {**trace_headers(), **kwargs.get("headers", {})}  # Day 26: keep the trace
        return httpx.request(method, url, timeout=5.0, **kwargs)
    except httpx.RequestError:
        return None


def back_home(msg: str = "", err: str = "") -> RedirectResponse:
    """Post/Redirect/Get: after every POST, send the browser back to GET /.
    303 See Other = "now GET this URL"; F5 then repeats the harmless GET.

    urlencode() turns special characters into %XX codes: without it
    "Order #3" breaks, because "#" starts the URL fragment and the browser
    never sends the rest to the server.
    """
    query = urlencode({"msg": msg, "err": err})   # msg=Order+%233+placed+...
    return RedirectResponse(url=f"/?{query}", status_code=303)


@app.get("/health")
def health():
    """Liveness. frontend has no data store, so there is no /ready check."""
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def home(request: Request, msg: str = "", err: str = ""):
    """The shop page: product list + cart. msg/err come from back_home()."""
    products, cart = [], {"items": [], "total": 0}

    r = call("GET", f"{PRODUCT_URL}/products")
    if r is not None and r.status_code == 200:
        products = r.json()
    else:
        err = err or "product service unavailable"

    r = call("GET", f"{CART_URL}/cart/{USER_ID}")
    if r is not None and r.status_code == 200:
        cart = r.json()
    else:
        err = err or "cart service unavailable"

    # Render templates/index.html with these variables
    return templates.TemplateResponse(
        request, "index.html",
        {"products": products, "cart": cart, "user": USER_ID, "msg": msg, "err": err},
    )


@app.post("/cart/add")
def add_to_cart(product_id: int = Form(...), quantity: int = Form(1)):
    """HTML form → POST cart:8002/cart/{user}/items → back to the shop page."""
    r = call("POST", f"{CART_URL}/cart/{USER_ID}/items",
             json={"product_id": product_id, "quantity": quantity})
    if r is None:
        return back_home(err="cart service unavailable")
    if r.status_code != 201:
        return back_home(err=r.json().get("detail", "could not add item"))
    return back_home(msg="Added to cart")


@app.post("/cart/clear")
def clear_cart():
    """Empty the cart (DELETE cart:8002/cart/{user})."""
    call("DELETE", f"{CART_URL}/cart/{USER_ID}")
    return back_home(msg="Cart emptied")


@app.post("/checkout")
def checkout():
    """POST order:8003/orders/{user}. Shows order id + total, or the reason
    it failed (400 empty cart, 409 out of stock, 502/503 service problems)."""
    r = call("POST", f"{ORDER_URL}/orders/{USER_ID}")
    if r is None:
        return back_home(err="order service unavailable")
    if r.status_code != 201:
        return back_home(err=r.json().get("detail", "checkout failed"))
    order = r.json()
    return back_home(msg=f"Order #{order['id']} placed – total {order['total']:.2f}")