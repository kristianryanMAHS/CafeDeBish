import http.server
import json
import os
import socketserver
import threading
from datetime import datetime, timezone

PORT = int(os.environ.get("PORT", 8000))
ORDERS_FILE = os.environ.get("ORDERS_FILE", "orders.json")
FILE_LOCK = threading.Lock()


def build_default_state():
    return {
        "cafeOpen": True,
        "lastUpdated": datetime.now(timezone.utc).isoformat(),
        "orders": [],
        "products": [],
    }


def _read_state_unlocked():
    if not os.path.exists(ORDERS_FILE):
        initial = build_default_state()
        _write_state_unlocked(initial)
        return initial

    try:
        with open(ORDERS_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except json.JSONDecodeError as e:
        print(f"Warning: {ORDERS_FILE} had invalid JSON ({e}). Using fallback state.")
        return build_default_state()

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
        state["lastUpdated"] = raw.get("lastUpdated", state["lastUpdated"])
        state["orders"] = raw.get("orders", []) if isinstance(raw.get("orders"), list) else []
        state["products"] = raw.get("products", []) if isinstance(raw.get("products"), list) else []

    return state


def _write_state_unlocked(state):
    state["lastUpdated"] = datetime.now(timezone.utc).isoformat()
    tmp_file = f"{ORDERS_FILE}.tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=4)
    os.replace(tmp_file, ORDERS_FILE)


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
    print(f"Starting Cafe de Bish Server on 0.0.0.0:{PORT}...")
    with ThreadingTCPServer(("0.0.0.0", PORT), CafeHandler) as httpd:
        httpd.serve_forever()
