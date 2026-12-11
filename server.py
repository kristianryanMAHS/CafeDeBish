import http.server
import json
import os
import socketserver
import sys
import threading
from datetime import datetime, timezone
from urllib.parse import unquote

import external_store

sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

PORT = int(os.environ.get("PORT", 8000))
STATE_LOCK = threading.Lock()


def load_state(force_remote=False):
    with STATE_LOCK:
        return external_store.get_state(force_remote=force_remote)


def save_state(state):
    with STATE_LOCK:
        return external_store.commit_state(state)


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
        elif clean_path == "/api/vouchers":
            try:
                state = load_state()
                vouchers = list(state.get("vouchers", []))
                self._send_json(200, {
                    "vouchers": vouchers,
                    "lastUpdated": state.get("lastUpdated", ""),
                })
            except Exception as e:
                self._send_json(500, {"error": str(e)})
        elif clean_path.startswith("/api/vouchers/"):
            lookup = unquote(clean_path[len("/api/vouchers/"):]).strip()
            try:
                state = load_state()
                voucher = external_store.find_voucher_by_code_or_id(
                    state.get("vouchers", []),
                    lookup,
                )
                if not voucher:
                    self._send_json(404, {"error": "Card or voucher not found."})
                    return
                self._send_json(200, {"voucher": voucher})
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
            with STATE_LOCK:
                state = dict(external_store.get_state())
                if "cafeOpen" in payload:
                    state["cafeOpen"] = bool(payload["cafeOpen"])
                elif "isOpen" in payload:
                    state["cafeOpen"] = bool(payload["isOpen"])
                else:
                    state["cafeOpen"] = not bool(state.get("cafeOpen", True))
                state["lastUpdated"] = datetime.now(timezone.utc).isoformat()
                saved = external_store.commit_state(state)
            self._send_json(200, {"status": "success", "cafeOpen": saved["cafeOpen"], "state": saved})
            return

        if clean_path == "/api/vouchers/create":
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "Payload must be a JSON object."})
                return
            with STATE_LOCK:
                current = dict(external_store.get_state())
                vouchers_copy = external_store.normalize_vouchers_list(current.get("vouchers", []))
                created, err = external_store.create_vouchers_batch(
                    vouchers_copy,
                    voucher_type=payload.get("type", "citation"),
                    amount=payload.get("amount", 5.0),
                    count=payload.get("count", 1),
                    holder=payload.get("holder", ""),
                    note=payload.get("note", ""),
                )
                if err:
                    self._send_json(400, {"error": err})
                    return
                current["vouchers"] = vouchers_copy
                current["lastUpdated"] = datetime.now(timezone.utc).isoformat()
                saved = external_store.commit_state(current)
            self._send_json(200, {
                "status": "success",
                "created": created,
                "vouchers": saved.get("vouchers", []),
                "state": saved,
            })
            return

        if clean_path == "/api/vouchers/topup":
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "Payload must be a JSON object."})
                return
            lookup = payload.get("code") or payload.get("id") or ""
            amount = payload.get("amount")
            note = payload.get("note", "")
            holder = payload.get("holder")
            with STATE_LOCK:
                current = dict(external_store.get_state())
                vouchers_copy = external_store.normalize_vouchers_list(current.get("vouchers", []))
                updated, err = external_store.topup_voucher_balance(
                    vouchers_copy,
                    lookup,
                    amount,
                    note=note,
                    holder=holder,
                )
                if err:
                    self._send_json(400, {"error": err})
                    return
                current["vouchers"] = vouchers_copy
                current["lastUpdated"] = datetime.now(timezone.utc).isoformat()
                saved = external_store.commit_state(current)
            self._send_json(200, {
                "status": "success",
                "voucher": updated,
                "vouchers": saved.get("vouchers", []),
                "state": saved,
            })
            return

        if clean_path == "/api/vouchers/redeem":
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "Payload must be a JSON object."})
                return
            lookup = payload.get("code") or payload.get("id") or ""
            amount = payload.get("amount")
            order_id = payload.get("orderId", "")
            note = payload.get("note", "")
            with STATE_LOCK:
                current = dict(external_store.get_state())
                vouchers_copy = external_store.normalize_vouchers_list(current.get("vouchers", []))
                result, err = external_store.redeem_voucher_balance(
                    vouchers_copy,
                    lookup,
                    amount,
                    order_id=order_id,
                    note=note,
                )
                if err:
                    self._send_json(400, {"error": err})
                    return
                current["vouchers"] = vouchers_copy
                current["lastUpdated"] = datetime.now(timezone.utc).isoformat()
                saved = external_store.commit_state(current)
            self._send_json(200, {
                "status": "success",
                "voucher": result["voucher"],
                "appliedAmount": result["appliedAmount"],
                "remainingDue": result["remainingDue"],
                "newBalance": result["newBalance"],
                "vouchers": saved.get("vouchers", []),
                "state": saved,
            })
            return

        if clean_path in ("/api/orders", "/api/state"):
            with STATE_LOCK:
                current = dict(external_store.get_state())
                current["orders"] = list(current.get("orders", []))
                current["products"] = list(current.get("products", []))
                current["extrasStock"] = dict(
                    external_store.normalize_extras_stock(current.get("extrasStock"))
                )
                current["vouchers"] = list(
                    external_store.normalize_vouchers_list(current.get("vouchers", []))
                )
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

                    if "extrasStock" in payload and isinstance(payload["extrasStock"], dict):
                        current["extrasStock"] = external_store.normalize_extras_stock(
                            payload["extrasStock"]
                        )

                    if "vouchers" in payload and isinstance(payload["vouchers"], list):
                        current["vouchers"] = external_store.normalize_vouchers_list(
                            payload["vouchers"]
                        )

                elif isinstance(payload, list):
                    if not is_open:
                        self._send_json(409, {
                            "status": "closed",
                            "error": "Cafe is currently closed. New orders cannot be placed while closed."
                        })
                        return
                    current["orders"] = payload

                current["lastUpdated"] = datetime.now(timezone.utc).isoformat()
                saved = external_store.commit_state(current)
            self._send_json(200, {"status": "success", "state": saved})
            return

        self._send_json(404, {"error": "Endpoint not found"})


def _run_warm():
    with STATE_LOCK:
        external_store.warm_store_once()


if __name__ == "__main__":
    print(f"Starting Cafe de Bish Server on 0.0.0.0:{PORT}...", flush=True)
    with ThreadingTCPServer(("0.0.0.0", PORT), CafeHandler) as httpd:
        threading.Thread(target=_run_warm, daemon=True).start()
        httpd.serve_forever()
