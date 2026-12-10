import json
import os
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone

MENU_SEED_FILE = os.environ.get("MENU_SEED_FILE", "menu.json")
LOCAL_CACHE_FILE = os.environ.get("ORDERS_FILE", "orders.json")
BLOB_ID_CACHE_FILE = ".jsonblob_id"
JSONBLOB_API_BASE = "https://jsonblob.com/api/jsonBlob"

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://jsonblob.com/",
    "Origin": "https://jsonblob.com",
}

CATEGORY_GENERIC_IMAGES = {
    "coffee": "images/gencoffee.jpg",
    "drinks": "images/gendrinks.jpg",
    "food": "images/genfood.jpg",
    "snacks": "images/gensnacks.jpg",
}

_STORE_LOCK = threading.Lock()
_MEMORY_STATE = None
_ACTIVE_BLOB_ID = None


def load_seed_menu():
    """Load default products and generic category images from menu.json."""
    category_images = dict(CATEGORY_GENERIC_IMAGES)
    products = []

    if os.path.exists(MENU_SEED_FILE):
        try:
            with open(MENU_SEED_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                if isinstance(raw.get("categoryImages"), dict):
                    category_images.update(raw["categoryImages"])
                if isinstance(raw.get("products"), list):
                    products = raw["products"]
            elif isinstance(raw, list):
                products = raw
        except Exception as e:
            print(f"[external_store] Warning: Could not read {MENU_SEED_FILE}: {e}", flush=True)

    normalized = [normalize_product(p, category_images) for p in products if isinstance(p, dict)]
    return normalized, category_images


def normalize_product(prod, category_images=None):
    """Ensure every product has valid fields, drink size pricing, and a generic category fallback image."""
    cat_map = category_images or CATEGORY_GENERIC_IMAGES
    cat = str(prod.get("category", "food")).strip().lower()
    if cat not in cat_map:
        cat = "food"

    base_price = round(float(prod.get("price", 0) or 0), 2)
    raw_img = str(prod.get("image", "") or "").strip()
    if not raw_img or raw_img.startswith("data:image/"):
        raw_img = cat_map.get(cat, "images/genfood.jpg")

    item = {
        "id": str(prod.get("id") or f"item_{int(datetime.now(timezone.utc).timestamp() * 1000)}"),
        "name": str(prod.get("name") or "Menu Item").strip(),
        "category": cat,
        "price": base_price,
        "isCoffee": bool(prod.get("isCoffee", cat == "coffee")),
        "inStock": prod.get("inStock", True) is not False,
        "image": raw_img,
    }

    if cat in ("coffee", "drinks"):
        raw_sizes = prod.get("sizes") if isinstance(prod.get("sizes"), dict) else {}
        small_p = round(float(raw_sizes.get("small", base_price) or base_price), 2)
        med_p = round(float(raw_sizes.get("medium", small_p + 1.00) or (small_p + 1.00)), 2)
        lg_p = round(float(raw_sizes.get("large", small_p + 2.00) or (small_p + 2.00)), 2)
        item["sizes"] = {
            "small": small_p,
            "medium": med_p,
            "large": lg_p,
        }
        item["price"] = small_p

    return item


def build_initial_state():
    seed_products, _ = load_seed_menu()
    local_raw = _read_local_backup()
    initial_orders = local_raw.get("orders", []) if isinstance(local_raw, dict) and isinstance(local_raw.get("orders"), list) else []
    initial_open = bool(local_raw.get("cafeOpen", True)) if isinstance(local_raw, dict) else True
    return {
        "cafeOpen": initial_open,
        "lastUpdated": datetime.now(timezone.utc).isoformat(),
        "orders": initial_orders,
        "products": seed_products,
    }


def _resolve_blob_id():
    global _ACTIVE_BLOB_ID
    if _ACTIVE_BLOB_ID:
        return _ACTIVE_BLOB_ID

    env_id = str(os.environ.get("JSONBLOB_ID", "")).strip()
    if env_id:
        _ACTIVE_BLOB_ID = env_id
        return _ACTIVE_BLOB_ID

    if os.path.exists(BLOB_ID_CACHE_FILE):
        try:
            with open(BLOB_ID_CACHE_FILE, "r", encoding="utf-8") as f:
                cached = f.read().strip()
            if cached:
                _ACTIVE_BLOB_ID = cached
                return _ACTIVE_BLOB_ID
        except Exception:
            pass

    return None


def _persist_blob_id(blob_id):
    global _ACTIVE_BLOB_ID
    _ACTIVE_BLOB_ID = blob_id
    try:
        with open(BLOB_ID_CACHE_FILE, "w", encoding="utf-8") as f:
            f.write(blob_id)
    except Exception:
        pass


def _remote_create_blob(state):
    body = json.dumps(state).encode("utf-8")
    headers = {
        **BROWSER_HEADERS,
        "Content-Type": "application/json",
    }
    req = urllib.request.Request(
        JSONBLOB_API_BASE,
        data=body,
        method="POST",
        headers=headers,
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        blob_id = (
            resp.headers.get("X-Jsonblob-Id")
            or resp.headers.get("X-jsonblob")
            or ""
        ).strip()
        if not blob_id:
            location = resp.headers.get("Location") or ""
            blob_id = location.rstrip("/").split("/")[-1].strip()
        if blob_id:
            _persist_blob_id(blob_id)
            print("============================================================", flush=True)
            print(f"[external_store] Created JSONBlob ID: {blob_id}", flush=True)
            print(f"[external_store] Add JSONBLOB_ID={blob_id} in Render Environment Variables to keep this store across redeploys.", flush=True)
            print("============================================================", flush=True)
        return blob_id


def _remote_get_blob(blob_id):
    url = f"{JSONBLOB_API_BASE}/{blob_id}"
    req = urllib.request.Request(
        url,
        method="GET",
        headers=BROWSER_HEADERS,
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _remote_put_blob(blob_id, state):
    url = f"{JSONBLOB_API_BASE}/{blob_id}"
    body = json.dumps(state).encode("utf-8")
    headers = {
        **BROWSER_HEADERS,
        "Content-Type": "application/json",
    }
    req = urllib.request.Request(
        url,
        data=body,
        method="PUT",
        headers=headers,
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        return resp.status in (200, 201, 204)


def _write_local_backup(state):
    try:
        tmp_file = f"{LOCAL_CACHE_FILE}.tmp"
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp_file, LOCAL_CACHE_FILE)
    except Exception as e:
        print(f"[external_store] Local backup write skipped: {e}", flush=True)


def _read_local_backup():
    if not os.path.exists(LOCAL_CACHE_FILE):
        return None
    try:
        with open(LOCAL_CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _coerce_state(raw):
    seed_products, cat_images = load_seed_menu()
    state = {
        "cafeOpen": True,
        "lastUpdated": datetime.now(timezone.utc).isoformat(),
        "orders": [],
        "products": seed_products,
    }
    if not isinstance(raw, dict):
        return state

    if "cafeOpen" in raw:
        state["cafeOpen"] = bool(raw["cafeOpen"])
    elif "isOpen" in raw:
        state["cafeOpen"] = bool(raw["isOpen"])

    if raw.get("lastUpdated"):
        state["lastUpdated"] = str(raw["lastUpdated"])

    if isinstance(raw.get("orders"), list):
        state["orders"] = raw["orders"]

    raw_products = raw.get("products")
    if isinstance(raw_products, list) and len(raw_products) > 0:
        state["products"] = [normalize_product(p, cat_images) for p in raw_products if isinstance(p, dict)]

    return state


def get_state(force_remote=False):
    """Return current cafe state from memory, syncing with JSONBlob on startup or when requested."""
    global _MEMORY_STATE
    with _STORE_LOCK:
        if _MEMORY_STATE is not None and not force_remote:
            return _MEMORY_STATE

        blob_id = _resolve_blob_id()
        if blob_id:
            try:
                remote_raw = _remote_get_blob(blob_id)
                _MEMORY_STATE = _coerce_state(remote_raw)
                _write_local_backup(_MEMORY_STATE)
                return _MEMORY_STATE
            except Exception as e:
                print(f"[external_store] Remote GET failed ({e}), falling back to local cache.", flush=True)

        local_raw = _read_local_backup()
        if local_raw:
            _MEMORY_STATE = _coerce_state(local_raw)
        else:
            _MEMORY_STATE = build_initial_state()

        try:
            if not blob_id:
                _remote_create_blob(_MEMORY_STATE)
            else:
                _remote_put_blob(blob_id, _MEMORY_STATE)
        except Exception as e:
            print(f"[external_store] Remote init skipped ({e}); running with local cache.", flush=True)

        _write_local_backup(_MEMORY_STATE)
        return _MEMORY_STATE


def commit_state(next_state):
    """Save updated state to memory, local backup, and JSONBlob."""
    global _MEMORY_STATE
    with _STORE_LOCK:
        coerced = _coerce_state(next_state)
        coerced["lastUpdated"] = datetime.now(timezone.utc).isoformat()
        _MEMORY_STATE = coerced
        _write_local_backup(coerced)

        blob_id = _resolve_blob_id()
        try:
            if blob_id:
                _remote_put_blob(blob_id, coerced)
            else:
                _remote_create_blob(coerced)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                try:
                    _remote_create_blob(coerced)
                except Exception as inner_e:
                    print(f"[external_store] Recreate blob failed: {inner_e}", flush=True)
            else:
                print(f"[external_store] Remote PUT HTTP error: {e}", flush=True)
        except Exception as e:
            print(f"[external_store] Remote PUT failed: {e}", flush=True)

        return _MEMORY_STATE


def reset_products_to_seed():
    """Restore products to menu.json defaults while keeping current orders and cafeOpen state."""
    current = get_state()
    seed_products, _ = load_seed_menu()
    updated = {
        "cafeOpen": current.get("cafeOpen", True),
        "orders": current.get("orders", []),
        "products": seed_products,
    }
    return commit_state(updated)
