import json
import os
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone

MENU_SEED_FILE = os.environ.get("MENU_SEED_FILE", "menu.json")
LOCAL_CACHE_FILE = os.environ.get("ORDERS_FILE", "orders.json")
BIN_ID_CACHE_FILE = ".jsonbin_id"

JSONBIN_API_BASE = "https://api.jsonbin.io/v3/b"
JSONBIN_BIN_ID = os.environ.get("JSONBIN_BIN_ID", "").strip()
JSONBIN_API_KEY = (
    os.environ.get("JSONBIN_MASTER_KEY", "").strip()
    or os.environ.get("JSONBIN_ACCESS_KEY", "").strip()
    or os.environ.get("JSONBIN_API_KEY", "").strip()
)

CATEGORY_GENERIC_IMAGES = {
    "coffee": "images/gencoffee.jpg",
    "drinks": "images/gendrinks.jpg",
    "food": "images/genfood.jpg",
    "snacks": "images/gensnacks.jpg",
}

DEFAULT_EXTRAS_STOCK = {
    "whippedCream": True,
    "butterscotchShot": True,
    "hazelnutShot": True,
    "vanillaShot": True,
    "caramelShot": True,
}

DEFAULT_VOUCHER_HOLDER = "Mount Austin High"
ALLOWED_TX_KINDS = {"issue", "topup", "redeem", "adjust", "cancel", "reactivate"}

_STORE_LOCK = threading.Lock()
_MEMORY_STATE = None
_ACTIVE_BIN_ID = None
_WARMED = False


def normalize_extras_stock(raw):
    stock = dict(DEFAULT_EXTRAS_STOCK)
    if not isinstance(raw, dict):
        return stock
    for key in DEFAULT_EXTRAS_STOCK:
        if key in raw:
            stock[key] = raw[key] is not False
    return stock


def normalize_voucher(raw):
    if not isinstance(raw, dict):
        return None
    v_type = "coffee_card" if str(raw.get("type", "")).strip().lower() == "coffee_card" else "citation"
    code = str(raw.get("code") or raw.get("id") or "").strip().upper()
    if not code:
        return None

    holder = str(raw.get("holder") or "").strip() or DEFAULT_VOUCHER_HOLDER
    note = str(raw.get("note") or "").strip()
    amount = round(max(0.0, float(raw.get("amount", raw.get("balance", 0)) or 0)), 2)
    balance = round(max(0.0, float(raw.get("balance", amount) or 0)), 2)
    created_at = str(raw.get("createdAt") or datetime.now(timezone.utc).isoformat())
    updated_at = str(raw.get("updatedAt") or created_at)

    is_cancelled = bool(
        raw.get("cancelled") is True
        or str(raw.get("status", "")).strip().lower() == "cancelled"
    )
    status = "cancelled" if is_cancelled else "active"

    raw_txs = raw.get("transactions")
    transactions = []
    if isinstance(raw_txs, list):
        for tx in raw_txs:
            if not isinstance(tx, dict):
                continue
            kind = str(tx.get("kind") or "issue").strip().lower()
            if kind not in ALLOWED_TX_KINDS:
                kind = "issue"
            norm_tx = {
                "id": str(tx.get("id") or f"tx_{int(datetime.now(timezone.utc).timestamp() * 1000)}"),
                "kind": kind,
                "amount": round(max(0.0, float(tx.get("amount", 0) or 0)), 2),
                "balanceAfter": round(max(0.0, float(tx.get("balanceAfter", balance) or 0)), 2),
                "note": str(tx.get("note") or "").strip(),
                "createdAt": str(tx.get("createdAt") or created_at),
            }
            if "delta" in tx and tx.get("delta") is not None:
                try:
                    norm_tx["delta"] = round(float(tx.get("delta")), 2)
                except (TypeError, ValueError):
                    pass
            transactions.append(norm_tx)

    return {
        "id": str(raw.get("id") or code),
        "code": code,
        "type": v_type,
        "holder": holder,
        "note": note,
        "amount": amount,
        "balance": balance,
        "status": status,
        "cancelled": is_cancelled,
        "createdAt": created_at,
        "updatedAt": updated_at,
        "transactions": transactions,
    }


def normalize_vouchers(raw_list):
    if not isinstance(raw_list, list):
        return []
    result = []
    for item in raw_list:
        norm = normalize_voucher(item)
        if norm:
            result.append(norm)
    return result


def _jsonbin_headers(include_json_type=False):
    headers = {
        "Accept": "application/json",
        "User-Agent": "CafeDeBish-Store/1.0",
        "X-Bin-Meta": "false",
    }
    if include_json_type:
        headers["Content-Type"] = "application/json"
    if JSONBIN_API_KEY:
        headers["X-Master-Key"] = JSONBIN_API_KEY
    return headers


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
    initial_orders = (
        local_raw.get("orders", [])
        if isinstance(local_raw, dict) and isinstance(local_raw.get("orders"), list)
        else []
    )
    initial_open = bool(local_raw.get("cafeOpen", True)) if isinstance(local_raw, dict) else True
    initial_extras = (
        normalize_extras_stock(local_raw.get("extrasStock"))
        if isinstance(local_raw, dict)
        else dict(DEFAULT_EXTRAS_STOCK)
    )
    initial_vouchers = (
        normalize_vouchers(local_raw.get("vouchers"))
        if isinstance(local_raw, dict)
        else []
    )
    return {
        "cafeOpen": initial_open,
        "lastUpdated": datetime.now(timezone.utc).isoformat(),
        "orders": initial_orders,
        "products": seed_products,
        "extrasStock": initial_extras,
        "vouchers": initial_vouchers,
    }


def resolve_bin_id():
    global _ACTIVE_BIN_ID
    if _ACTIVE_BIN_ID:
        return _ACTIVE_BIN_ID

    if JSONBIN_BIN_ID:
        _ACTIVE_BIN_ID = JSONBIN_BIN_ID
        return _ACTIVE_BIN_ID

    if os.path.exists(BIN_ID_CACHE_FILE):
        try:
            with open(BIN_ID_CACHE_FILE, "r", encoding="utf-8") as f:
                cached = f.read().strip()
            if cached:
                _ACTIVE_BIN_ID = cached
                return _ACTIVE_BIN_ID
        except Exception:
            pass

    return None


def _persist_bin_id(bin_id):
    global _ACTIVE_BIN_ID
    _ACTIVE_BIN_ID = bin_id
    try:
        with open(BIN_ID_CACHE_FILE, "w", encoding="utf-8") as f:
            f.write(bin_id)
    except Exception:
        pass


def _extract_bin_payload(raw_json):
    if isinstance(raw_json, dict) and isinstance(raw_json.get("record"), dict):
        return raw_json["record"]
    return raw_json


def _remote_create_bin(state):
    if not JSONBIN_API_KEY:
        print("[external_store] JSONBIN_MASTER_KEY not set; using local cache only.", flush=True)
        return None

    body = json.dumps(state).encode("utf-8")
    headers = _jsonbin_headers(include_json_type=True)
    headers["X-Bin-Name"] = "CafeDeBishState"
    headers["X-Bin-Private"] = "true"

    req = urllib.request.Request(
        JSONBIN_API_BASE,
        data=body,
        method="POST",
        headers=headers,
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        meta = data.get("metadata") if isinstance(data, dict) else {}
        bin_id = str((meta or {}).get("id") or data.get("id") or "").strip()
        if bin_id:
            _persist_bin_id(bin_id)
            print("============================================================", flush=True)
            print(f"[external_store] Created JSONBin ID: {bin_id}", flush=True)
            print(f"[external_store] Add JSONBIN_BIN_ID={bin_id} in Render Environment Variables.", flush=True)
            print("============================================================", flush=True)
        return bin_id


def _remote_get_bin(bin_id):
    if not JSONBIN_API_KEY:
        raise RuntimeError("Missing JSONBin API key")
    url = f"{JSONBIN_API_BASE}/{bin_id}/latest"
    req = urllib.request.Request(
        url,
        method="GET",
        headers=_jsonbin_headers(include_json_type=False),
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
        return _extract_bin_payload(raw)


def _remote_put_bin(bin_id, state):
    if not JSONBIN_API_KEY:
        return False
    url = f"{JSONBIN_API_BASE}/{bin_id}"
    body = json.dumps(state).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="PUT",
        headers=_jsonbin_headers(include_json_type=True),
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
        "extrasStock": dict(DEFAULT_EXTRAS_STOCK),
        "vouchers": [],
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

    state["extrasStock"] = normalize_extras_stock(raw.get("extrasStock"))
    state["vouchers"] = normalize_vouchers(raw.get("vouchers"))

    return state


def get_state(force_remote=False):
    """Return current cafe state fast from memory/local cache, syncing with JSONBin when requested."""
    global _MEMORY_STATE
    with _STORE_LOCK:
        if _MEMORY_STATE is not None and not force_remote:
            return _MEMORY_STATE

        if _MEMORY_STATE is None:
            local_raw = _read_local_backup()
            _MEMORY_STATE = _coerce_state(local_raw) if local_raw else build_initial_state()
            _write_local_backup(_MEMORY_STATE)

        if not force_remote and not JSONBIN_API_KEY:
            return _MEMORY_STATE

        bin_id = resolve_bin_id()
        if JSONBIN_API_KEY:
            try:
                if bin_id:
                    remote_raw = _remote_get_bin(bin_id)
                    _MEMORY_STATE = _coerce_state(remote_raw)
                    _write_local_backup(_MEMORY_STATE)
                else:
                    created = _remote_create_bin(_MEMORY_STATE)
                    if created:
                        _write_local_backup(_MEMORY_STATE)
            except urllib.error.HTTPError as e:
                if e.code == 404 and bin_id:
                    try:
                        _remote_create_bin(_MEMORY_STATE)
                        _write_local_backup(_MEMORY_STATE)
                    except Exception as inner_e:
                        print(f"[external_store] Recreate bin failed: {inner_e}", flush=True)
                else:
                    print(f"[external_store] Remote GET HTTP error ({e.code}); using local/memory state.", flush=True)
            except Exception as e:
                print(f"[external_store] Remote GET skipped ({e}); using local/memory state.", flush=True)

        return _MEMORY_STATE


def warm_store_once():
    """Run a single non-blocking startup sync after the HTTP server has bound its port."""
    global _WARMED
    if _WARMED:
        return
    _WARMED = True
    state = get_state(force_remote=True)
    bin_id = resolve_bin_id()
    print(
        f"[external_store] Ready | BIN_ID={bin_id or '(none)'} | "
        f"Products={len(state.get('products', []))} | Orders={len(state.get('orders', []))} | "
        f"Vouchers={len(state.get('vouchers', []))}",
        flush=True,
    )


def commit_state(next_state):
    """Save updated state to memory, local backup, and JSONBin."""
    global _MEMORY_STATE
    with _STORE_LOCK:
        coerced = _coerce_state(next_state)
        coerced["lastUpdated"] = datetime.now(timezone.utc).isoformat()
        _MEMORY_STATE = coerced
        _write_local_backup(coerced)

        if not JSONBIN_API_KEY:
            return _MEMORY_STATE

        bin_id = resolve_bin_id()
        try:
            if bin_id:
                _remote_put_bin(bin_id, coerced)
            else:
                _remote_create_bin(coerced)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                try:
                    _remote_create_bin(coerced)
                except Exception as inner_e:
                    print(f"[external_store] Recreate bin failed: {inner_e}", flush=True)
            else:
                print(f"[external_store] Remote PUT HTTP error: {e}", flush=True)
        except Exception as e:
            print(f"[external_store] Remote PUT failed: {e}", flush=True)

        return _MEMORY_STATE


def reset_products_to_seed():
    """Restore products to menu.json defaults while keeping current orders, extrasStock, vouchers, and cafeOpen state."""
    current = get_state()
    seed_products, _ = load_seed_menu()
    updated = {
        "cafeOpen": current.get("cafeOpen", True),
        "orders": current.get("orders", []),
        "products": seed_products,
        "extrasStock": normalize_extras_stock(current.get("extrasStock")),
        "vouchers": normalize_vouchers(current.get("vouchers")),
    }
    return commit_state(updated)
