import json
import os
import secrets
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

_STORE_LOCK = threading.Lock()
_MEMORY_STATE = None
_ACTIVE_BIN_ID = None
_WARMED = False


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _round_money(value):
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    if num != num or num in (float("inf"), float("-inf")):
        return 0.0
    return round(num, 2)


def normalize_extras_stock(raw):
    stock = dict(DEFAULT_EXTRAS_STOCK)
    if not isinstance(raw, dict):
        return stock
    for key in DEFAULT_EXTRAS_STOCK:
        if key in raw:
            stock[key] = raw[key] is not False
    return stock


def generate_voucher_code(voucher_type, existing_codes=None):
    used = {str(c or "").strip().upper() for c in (existing_codes or set())}
    prefix = "CC" if str(voucher_type or "").strip().lower() == "coffee_card" else "AC"
    for _ in range(50):
        token = secrets.token_hex(3).upper()  # 6 hex chars, e.g. 9F4A1C
        code = f"CDB-{prefix}-{token}"
        if code not in used:
            return code
    fallback = f"CDB-{prefix}-{int(datetime.now(timezone.utc).timestamp() * 1000)}"
    return fallback


def _normalize_transaction(tx):
    if not isinstance(tx, dict):
        return None
    return {
        "id": str(tx.get("id") or f"tx_{secrets.token_hex(4)}"),
        "kind": str(tx.get("kind") or "update").strip(),
        "amount": _round_money(tx.get("amount", 0)),
        "balanceBefore": _round_money(tx.get("balanceBefore", 0)),
        "balanceAfter": _round_money(tx.get("balanceAfter", 0)),
        "orderId": str(tx.get("orderId") or "").strip(),
        "note": str(tx.get("note") or "").strip(),
        "createdAt": str(tx.get("createdAt") or _now_iso()),
    }


def normalize_voucher(raw, existing_codes=None):
    if not isinstance(raw, dict):
        return None
    v_type = str(raw.get("type") or "citation").strip().lower()
    if v_type not in ("coffee_card", "citation"):
        v_type = "citation"

    raw_code = str(raw.get("code") or "").strip().upper()
    if not raw_code:
        raw_code = generate_voucher_code(v_type, existing_codes)
    if existing_codes is not None:
        existing_codes.add(raw_code)

    balance = max(0.0, _round_money(raw.get("balance", 0)))
    raw_init = raw.get("initialBalance")
    initial_balance = max(
        balance,
        _round_money(raw_init if raw_init is not None else balance),
    )

    tx_list = []
    if isinstance(raw.get("transactions"), list):
        for item in raw["transactions"]:
            norm_tx = _normalize_transaction(item)
            if norm_tx:
                tx_list.append(norm_tx)

    active = raw.get("active")
    if active is None:
        active = True
    else:
        active = bool(active)

    return {
        "id": str(raw.get("id") or f"vch_{secrets.token_hex(5)}"),
        "code": raw_code,
        "type": v_type,
        "holder": str(raw.get("holder") or raw.get("label") or "").strip(),
        "note": str(raw.get("note") or "").strip(),
        "balance": balance,
        "initialBalance": initial_balance,
        "active": active,
        "createdAt": str(raw.get("createdAt") or _now_iso()),
        "updatedAt": str(raw.get("updatedAt") or _now_iso()),
        "transactions": tx_list,
    }


def normalize_vouchers_list(raw_list):
    if not isinstance(raw_list, list):
        return []
    seen_codes = set()
    cleaned = []
    for entry in raw_list:
        norm = normalize_voucher(entry, seen_codes)
        if norm:
            cleaned.append(norm)
    return cleaned


def find_voucher_by_code_or_id(vouchers, lookup_value):
    target = str(lookup_value or "").strip().upper()
    if not target or not isinstance(vouchers, list):
        return None
    for v in vouchers:
        if not isinstance(v, dict):
            continue
        if str(v.get("code") or "").strip().upper() == target:
            return v
        if str(v.get("id") or "").strip().upper() == target:
            return v
    return None


def create_vouchers_batch(
    vouchers_list,
    voucher_type="citation",
    amount=5.0,
    count=1,
    holder="",
    note="",
):
    v_type = str(voucher_type or "citation").strip().lower()
    if v_type not in ("coffee_card", "citation"):
        return None, "Voucher type must be 'coffee_card' or 'citation'."

    clean_amount = _round_money(amount)
    if clean_amount <= 0:
        return None, "Amount must be greater than $0.00."

    try:
        clean_count = int(count)
    except (TypeError, ValueError):
        clean_count = 1
    clean_count = max(1, min(100, clean_count))

    existing_codes = {
        str(v.get("code") or "").strip().upper()
        for v in (vouchers_list or [])
        if isinstance(v, dict)
    }
    now_str = _now_iso()
    created = []

    for idx in range(clean_count):
        code = generate_voucher_code(v_type, existing_codes)
        existing_codes.add(code)
        item_holder = str(holder or "").strip()
        if clean_count > 1 and item_holder:
            item_holder = f"{item_holder} #{idx + 1}"
        tx = {
            "id": f"tx_{secrets.token_hex(4)}",
            "kind": "create",
            "amount": clean_amount,
            "balanceBefore": 0.0,
            "balanceAfter": clean_amount,
            "orderId": "",
            "note": str(note or ("Initial Coffee Card balance" if v_type == "coffee_card" else "Awesome Citation issued")).strip(),
            "createdAt": now_str,
        }
        voucher = {
            "id": f"vch_{secrets.token_hex(5)}",
            "code": code,
            "type": v_type,
            "holder": item_holder,
            "note": str(note or "").strip(),
            "balance": clean_amount,
            "initialBalance": clean_amount,
            "active": True,
            "createdAt": now_str,
            "updatedAt": now_str,
            "transactions": [tx],
        }
        vouchers_list.insert(0, voucher)
        created.append(voucher)

    return created, None


def topup_voucher_balance(vouchers_list, lookup_value, topup_amount, note="", holder=None):
    voucher = find_voucher_by_code_or_id(vouchers_list, lookup_value)
    if not voucher:
        return None, "Card or voucher code not found."

    if str(voucher.get("type") or "").lower() != "coffee_card":
        return None, "Only Coffee Cards can be topped up. Awesome Citation vouchers spend down until $0.00."

    add_amt = _round_money(topup_amount)
    if add_amt <= 0:
        return None, "Top-up amount must be greater than $0.00."

    before = max(0.0, _round_money(voucher.get("balance", 0)))
    after = _round_money(before + add_amt)
    now_str = _now_iso()

    voucher["balance"] = after
    if after > _round_money(voucher.get("initialBalance", 0)):
        voucher["initialBalance"] = after
    voucher["active"] = True
    voucher["updatedAt"] = now_str
    if holder is not None and str(holder).strip():
        voucher["holder"] = str(holder).strip()

    tx_list = voucher.get("transactions")
    if not isinstance(tx_list, list):
        tx_list = []
    tx_list.insert(0, {
        "id": f"tx_{secrets.token_hex(4)}",
        "kind": "top_up",
        "amount": add_amt,
        "balanceBefore": before,
        "balanceAfter": after,
        "orderId": "",
        "note": str(note or "Coffee Card top-up").strip(),
        "createdAt": now_str,
    })
    voucher["transactions"] = tx_list[:100]
    return voucher, None


def redeem_voucher_balance(vouchers_list, lookup_value, requested_amount, order_id="", note=""):
    voucher = find_voucher_by_code_or_id(vouchers_list, lookup_value)
    if not voucher:
        return None, "Card or voucher code not found."

    if voucher.get("active") is False:
        return None, "This card or voucher is inactive."

    req_amt = _round_money(requested_amount)
    if req_amt <= 0:
        return None, "Redemption amount must be greater than $0.00."

    before = max(0.0, _round_money(voucher.get("balance", 0)))
    if before <= 0:
        return None, "Balance is already $0.00."

    applied = min(before, req_amt)
    after = max(0.0, _round_money(before - applied))
    remaining_due = max(0.0, _round_money(req_amt - applied))
    now_str = _now_iso()

    voucher["balance"] = after
    voucher["updatedAt"] = now_str

    tx_list = voucher.get("transactions")
    if not isinstance(tx_list, list):
        tx_list = []
    tx_list.insert(0, {
        "id": f"tx_{secrets.token_hex(4)}",
        "kind": "redeem",
        "amount": applied,
        "balanceBefore": before,
        "balanceAfter": after,
        "orderId": str(order_id or "").strip(),
        "note": str(note or ("Order payment" if not order_id else f"Order #{order_id}")).strip(),
        "createdAt": now_str,
    })
    voucher["transactions"] = tx_list[:100]

    return {
        "voucher": voucher,
        "appliedAmount": applied,
        "remainingDue": remaining_due,
        "newBalance": after,
    }, None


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

    base_price = _round_money(prod.get("price", 0))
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
        small_p = _round_money(raw_sizes.get("small", base_price) or base_price)
        med_p = _round_money(raw_sizes.get("medium", small_p + 1.00) or (small_p + 1.00))
        lg_p = _round_money(raw_sizes.get("large", small_p + 2.00) or (small_p + 2.00))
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
        normalize_vouchers_list(local_raw.get("vouchers"))
        if isinstance(local_raw, dict)
        else []
    )
    return {
        "cafeOpen": initial_open,
        "lastUpdated": _now_iso(),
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
        "lastUpdated": _now_iso(),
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
    state["vouchers"] = normalize_vouchers_list(raw.get("vouchers"))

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
        coerced["lastUpdated"] = _now_iso()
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
    """Restore products to menu.json defaults while keeping orders, extrasStock, vouchers, and cafeOpen state."""
    current = get_state()
    seed_products, _ = load_seed_menu()
    updated = {
        "cafeOpen": current.get("cafeOpen", True),
        "orders": current.get("orders", []),
        "products": seed_products,
        "extrasStock": normalize_extras_stock(current.get("extrasStock")),
        "vouchers": external_store_vouchers if (external_store_vouchers := normalize_vouchers_list(current.get("vouchers"))) else [],
    }
    return commit_state(updated)
