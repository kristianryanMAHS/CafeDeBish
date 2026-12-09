import http.server
import json
import os
import socketserver
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone

PORT = int(os.environ.get("PORT", 8000))
ORDERS_FILE = os.environ.get("ORDERS_FILE", "orders.json")
JSONBLOB_ID = os.environ.get("JSONBLOB_ID", "").strip()
JSONBLOB_BASE = "https://jsonblob.com/api/jsonBlob"
FILE_LOCK = threading.Lock()
ACTIVE_BLOB_ID = JSONBLOB_ID


def build_default_state():
    return {
        "cafeOpen": True,
        "lastUpdated": datetime.now(timezone.utc).isoformat(),
        "orders": [],
        "products": [],
    }


def _normalize_state_dict(raw):
    state = build_default_state()
    if isinstance(raw, list):
        state["orders"] = raw
        return state
    if isinstance(raw, dict):
        if "cafeOpen" in raw:
            state["cafeOpen"] = bool(raw["cafeOpen"])
        elif "isOpen" in raw:
            state["cafeOpen"] = bool(raw["isOpen"])
        elif "paused" in raw:
            state["cafeOpen"] = not bool(raw["paused"])
        if raw.get("lastUpdated"):
            state["lastUpdated"] = str(raw["lastUpdated"])
        state["orders"] = raw.get("orders", []) if isinstance(raw.get("orders"), list) else []
        state["products"] = raw.get("products", []) if isinstance(raw.get("products"), list) else []
    return state


def _read_local_state_unlocked():
    if not os.path.exists(ORDERS_FILE):
        return None
    try:
        with open(ORDERS_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return _normalize_state_dict(raw)
    except Exception as e:
        print(f"Warning: {ORDERS_FILE} could not be read ({e}).")
        return None


def _write_local_state_unlocked(state):
    tmp_file = f"{ORDERS_FILE}.tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=4)
    os.replace(tmp_file, ORDERS_FILE)


def _fetch_jsonblob_state(blob_id):
    if not blob_id:
        return None
    url = f"{JSONBLOB_BASE}/{blob_id}"
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "CafeDeBish-Server/1.0"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            body = resp.read().decode("utf-8")
            parsed = json.loads(body) if body else {}
            return _normalize_state_dict(parsed)
    except urllib.error.HTTPError as e:
        print(f"Warning: JSONBlob GET failed ({e.code}) for ID {blob_id}.")
        return None
    except Exception as e:
        print(f"Warning: JSONBlob GET error for ID {blob_id}: {e}")
        return None


def _create_jsonblob(initial_state):
    body = json.dumps(initial_state).encode("utf-8")
    req = urllib.request.Request(
        JSONBLOB_BASE,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "CafeDeBish-Server/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            location = resp.headers.get("Location", "")
            blob_id = resp.headers.get("X-Jsonblob-Id", "").strip()
            if not blob_id and location:
                blob_id = location.rstrip("/").split("/")[-1].strip()
            if blob_id:
                print(f"Created new JSONBlob ID: {blob_id}")
                print(f"Set Render Environment Variable -> JSONBLOB_ID={blob_id}")
            return blob_id
    except Exception as e:
        print(f"Warning: Could not create JSONBlob on startup: {e}")
        return ""


def _push_jsonblob_state(blob_id, state):
    if not blob_id:
        return False
    url = f"{JSONBLOB_BASE}/{blob_id}"
    body = json.dumps(state).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "CafeDeBish-Server/1.0",
        },
        method="PUT",
    )
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            return 200 <= resp.status < 300
    except Exception as e:
        print(f"Warning: JSONBlob PUT failed for ID {blob_id}: {e}")
        return False


def _read_state_unlocked():
    global ACTIVE_BLOB_ID

    remote_state = _fetch_jsonblob_state(ACTIVE_BLOB_ID)
    local_state = _read_local_state_unlocked()

    if remote_state is not None:
        _write_local_state_unlocked(remote_state)
        return remote_state

    if local_state is not None:
        return local_state

    initial = build_default_state()
    _write_local_state_unlocked(initial)
    if not ACTIVE_BLOB_ID:
        created_id = _create_jsonblob(initial)
        if created_id:
            ACTIVE_BLOB_ID = created_id
    return initial


def _write_state_unlocked(state):
    global ACTIVE_BLOB_ID
    state["lastUpdated"] = datetime.now(timezone.utc).isoformat()
    _write_local_state_unlocked(state)

    if ACTIVE_BLOB_ID:
        _push_jsonblob_state(ACTIVE_BLOB_ID, state)
    else:
        created_id = _create_jsonblob(state)
        if created_id:
            ACTIVE_BLOB_ID = created_id
            _push_jsonblob_state(ACTIVE_BLOB_ID, state)


def load_state():
    with FILE_LOCK:
        return _read_state_unlocked()


def save_state(state):
    with FILE_LOCK:
        _write_state_unlocked(state)


class ThreadingTCPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class CafeHandler(http.server.SimpleHTTPRequestHandler):
    def _send_json(self, status_code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        clean_path = self.path.split("?", 1)[0]
        if clean_path in ("/api/orders", "/api/state"):
            try:
                self._send_json(200, load_state())
            except Exception as e:
                self._send_json(500, {"error": str(e)})
        elif clean_path == "/api/poll":
            try:
                state = load_state()
                self._send_json(200, {
                    "cafeOpen": bool(state.get("cafeOpen", True)),
                    "lastUpdated": state.get("lastUpdated", ""),
                })
            except Exception as e:
                self._send_json(500, {"error": str(e)})
        elif clean_path == "/health":
            self._send_json(200, {"status": "ok"})
        elif clean_path == "/":
            self.path = "/POSpad.html"
            super().do_GET()
        else:
            super().do_GET()

    def do_POST(self):
        clean_path = self.path.split("?", 1)[0]
        content_length = int(self.headers.get("Content-Length", 0))
        raw_body = self.rfile.read(content_length)

        try:
            payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except Exception as e:
            self._send_json(400, {"error": f"Invalid JSON: {e}"})
            return

        if clean_path == "/api/status":
            with FILE_LOCK:
                state = _read_state_unlocked()
                if "cafeOpen" in payload:
                    state["cafeOpen"] = bool(payload["cafeOpen"])
                elif "isOpen" in payload:
                    state["cafeOpen"] = bool(payload["isOpen"])
                else:
                    state["cafeOpen"] = not bool(state.get("cafeOpen", True))
                _write_state_unlocked(state)
            self._send_json(200, {"status": "success", "cafeOpen": state["cafeOpen"], "state": state})
            return

        if clean_path in ("/api/orders", "/api/state"):
            with FILE_LOCK:
                current = _read_state_unlocked()
                is_open = bool(current.get("cafeOpen", True))

                if isinstance(payload, dict):
                    if "cafeOpen" in payload:
                        current["cafeOpen"] = bool(payload["cafeOpen"])
                        is_open = current["cafeOpen"]
                    elif "isOpen" in payload:
                        current["cafeOpen"] = bool(payload["isOpen"])
                        is_open = current["cafeOpen"]

                    if "newOrder" in payload and isinstance(payload["newOrder"], dict):
                        if not is_open:
                            self._send_json(409, {
                                "status": "closed",
                                "error": "Cafe is currently closed. Open the cafe to accept new orders."
                            })
                            return
                        current["orders"].append(payload["newOrder"])

                    if "orders" in payload and isinstance(payload["orders"], list):
                        incoming_orders = payload["orders"]
                        existing_ids = {
                            o.get("id") for o in current.get("orders", []) if isinstance(o, dict)
                        }
                        has_new_order = any(
                            isinstance(o, dict) and o.get("id") not in existing_ids
                            for o in incoming_orders
                        )
                        if not is_open and has_new_order:
                            self._send_json(409, {
                                "status": "closed",
                                "error": "Cafe is currently closed. New orders cannot be placed while closed."
                            })
                            return
                        current["orders"] = incoming_orders

                    if "products" in payload and isinstance(payload["products"], list):
                        current["products"] = payload["products"]

                elif isinstance(payload, list):
                    if not is_open:
                        self._send_json(409, {
                            "status": "closed",
                            "error": "Cafe is currently closed. New orders cannot be placed while closed."
                        })
                        return
                    current["orders"] = payload

                _write_state_unlocked(current)
            self._send_json(200, {"status": "success", "state": current})
            return

        self._send_json(404, {"error": "Endpoint not found"})


if __name__ == "__main__":
    load_state()
    if ACTIVE_BLOB_ID:
        print(f"Using JSONBLOB_ID: {ACTIVE_BLOB_ID}")
    print(f"Starting Cafe de Bish Server on 0.0.0.0:{PORT}...")
    with ThreadingTCPServer(("0.0.0.0", PORT), CafeHandler) as httpd:
        httpd.serve_forever()
