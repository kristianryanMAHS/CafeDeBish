import http.server
import json
import os
import secrets
import socketserver
import sys
import threading
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import external_store

sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

PORT = int(os.environ.get("PORT", 8000))
STATE_LOCK = threading.Lock()


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _parse_positive_amount(raw_val):
    try:
        val = round(float(raw_val), 2)
    except (TypeError, ValueError):
        return 0.0
    return val if val > 0 else 0.0


def _parse_non_negative_amount(raw_val):
    try:
        val = round(float(raw_val), 2)
    except (TypeError, ValueError):
        return None
    return val if val >= 0 else None


def _is_voucher_cancelled(voucher):
    if not isinstance(voucher, dict):
        return False
    return bool(
        voucher.get("cancelled") is True
        or str(voucher.get("status", "")).strip().lower() == "cancelled"
    )


def _apply_cancelled_state(voucher, is_cancelled):
    voucher["cancelled"] = bool(is_cancelled)
    voucher["status"] = "cancelled" if is_cancelled else "active"


def load_state(force_remote=False):
    with STATE_LOCK:
        return external_store.get_state(force_remote=force_remote)


def save_state(state):
    with STATE_LOCK:
        return external_store.commit_state(state)


def _generate_unique_code(v_type, existing_codes):
    prefix = "CDB-CC-" if v_type == "coffee_card" else "CDB-V-"
    for _ in range(50):
        token = secrets.token_hex(2).upper()
        code = f"{prefix}{token}"
        if code not in existing_codes:
            existing_codes.add(code)
            return code
    suffix = int(datetime.now(timezone.utc).timestamp() * 1000) % 100000
    code = f"{prefix}{suffix:05d}"
    existing_codes.add(code)
    return code


class ThreadingTCPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class CafeHandler(http.server.SimpleHTTPRequestHandler):
    def _send_json(self, status_code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        if self.path.endswith(".html") or self.path == "/":
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        clean_path = parsed.path
        query = parse_qs(parsed.query)

        if clean_path in ("/api/orders", "/api/state"):
            try:
                self._send_json(200, load_state())
            except Exception as e:
                self._send_json(500, {"error": str(e)})
        elif clean_path == "/api/vouchers":
            try:
                state = load_state()
                vouchers = list(external_store.normalize_vouchers(state.get("vouchers")))
                requested_code = str((query.get("code") or [""])[0]).strip().upper()
                if requested_code:
                    match = next(
                        (v for v in vouchers if str(v.get("code", "")).strip().upper() == requested_code),
                        None,
                    )
                    if not match:
                        self._send_json(404, {"error": f"Voucher or Coffee Card '{requested_code}' not found."})
                        return
                    self._send_json(200, {"voucher": match, "vouchers": vouchers})
                    return
                self._send_json(200, {"vouchers": vouchers})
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
        elif clean_path == "/vouchers":
            self.path = "/CafedeBishVouchers.html"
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
                state["lastUpdated"] = _now_iso()
                saved = external_store.commit_state(state)
            self._send_json(200, {"status": "success", "cafeOpen": saved["cafeOpen"], "state": saved})
            return

        if clean_path == "/api/vouchers/create":
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "Request body must be a JSON object."})
                return

            v_type = "coffee_card" if str(payload.get("type", "")).strip().lower() == "coffee_card" else "citation"
            amount = _parse_positive_amount(payload.get("amount", 0))
            if amount <= 0:
                self._send_json(400, {"error": "Amount must be greater than $0.00."})
                return

            try:
                count = int(payload.get("count", 1))
            except (TypeError, ValueError):
                count = 1
            count = 1 if v_type == "coffee_card" else min(50, max(1, count))

            holder = str(payload.get("holder") or "").strip() or external_store.DEFAULT_VOUCHER_HOLDER
            note = str(payload.get("note") or "").strip()
            now_iso = _now_iso()

            with STATE_LOCK:
                state = dict(external_store.get_state())
                vouchers = list(external_store.normalize_vouchers(state.get("vouchers")))
                existing_codes = {str(v.get("code", "")).strip().upper() for v in vouchers}

                created_items = []
                for idx in range(count):
                    code = _generate_unique_code(v_type, existing_codes)
                    record = {
                        "id": code,
                        "code": code,
                        "type": v_type,
                        "holder": holder,
                        "note": note,
                        "amount": amount,
                        "balance": amount,
                        "status": "active",
                        "cancelled": False,
                        "createdAt": now_iso,
                        "transactions": [
                            {
                                "id": f"tx_{code}_{idx + 1}",
                                "kind": "issue",
                                "amount": amount,
                                "balanceAfter": amount,
                                "note": note or ("Coffee card issued" if v_type == "coffee_card" else "Voucher issued"),
                                "createdAt": now_iso,
                            }
                        ],
                    }
                    vouchers.insert(0, record)
                    created_items.append(record)

                state["vouchers"] = vouchers
                state["lastUpdated"] = now_iso
                saved = external_store.commit_state(state)

            self._send_json(200, {
                "status": "success",
                "created": created_items,
                "vouchers": saved.get("vouchers", []),
            })
            return

        if clean_path == "/api/vouchers/topup":
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "Request body must be a JSON object."})
                return

            code = str(payload.get("code") or "").strip().upper()
            add_amount = _parse_positive_amount(payload.get("amount", 0))
            if not code or add_amount <= 0:
                self._send_json(400, {"error": "Valid card code and top-up amount greater than $0.00 are required."})
                return

            note = str(payload.get("note") or "").strip() or "Coffee card top-up"
            now_iso = _now_iso()

            with STATE_LOCK:
                state = dict(external_store.get_state())
                vouchers = list(external_store.normalize_vouchers(state.get("vouchers")))
                target = next((v for v in vouchers if str(v.get("code", "")).strip().upper() == code), None)
                if not target:
                    self._send_json(404, {"error": f"Coffee Card '{code}' not found."})
                    return
                if _is_voucher_cancelled(target):
                    self._send_json(409, {"error": f"Coffee Card '{code}' is cancelled and cannot be topped up."})
                    return
                if target["type"] != "coffee_card":
                    self._send_json(400, {"error": "Only Coffee Cards can be topped up."})
                    return

                new_balance = round(float(target["balance"]) + add_amount, 2)
                target["balance"] = new_balance
                target["amount"] = max(float(target["amount"]), new_balance)
                txs = list(target.get("transactions") or [])
                txs.insert(0, {
                    "id": f"tx_{code}_{int(datetime.now(timezone.utc).timestamp() * 1000)}",
                    "kind": "topup",
                    "amount": add_amount,
                    "balanceAfter": new_balance,
                    "note": note,
                    "createdAt": now_iso,
                })
                target["transactions"] = txs
                state["vouchers"] = vouchers
                state["lastUpdated"] = now_iso
                saved = external_store.commit_state(state)

            self._send_json(200, {
                "status": "success",
                "voucher": target,
                "vouchers": saved.get("vouchers", []),
            })
            return

        if clean_path == "/api/vouchers/redeem":
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "Request body must be a JSON object."})
                return

            code = str(payload.get("code") or "").strip().upper()
            redeem_amount = _parse_positive_amount(payload.get("amount", 0))
            if not code or redeem_amount <= 0:
                self._send_json(400, {"error": "Valid voucher/card code and redemption amount greater than $0.00 are required."})
                return

            note = str(payload.get("note") or "").strip() or "Redeemed at Cafe de Bish"
            now_iso = _now_iso()

            with STATE_LOCK:
                state = dict(external_store.get_state())
                vouchers = list(external_store.normalize_vouchers(state.get("vouchers")))
                target = next((v for v in vouchers if str(v.get("code", "")).strip().upper() == code), None)
                if not target:
                    self._send_json(404, {"error": f"Voucher or Coffee Card '{code}' not found."})
                    return
                if _is_voucher_cancelled(target):
                    self._send_json(409, {"error": f"Voucher or Coffee Card '{code}' is cancelled."})
                    return

                current_bal = round(float(target["balance"]), 2)
                if current_bal < redeem_amount:
                    self._send_json(409, {
                        "error": f"Insufficient balance on {code} (${current_bal:.2f} available)."
                    })
                    return

                new_balance = round(current_bal - redeem_amount, 2)
                target["balance"] = new_balance
                txs = list(target.get("transactions") or [])
                txs.insert(0, {
                    "id": f"tx_{code}_{int(datetime.now(timezone.utc).timestamp() * 1000)}",
                    "kind": "redeem",
                    "amount": redeem_amount,
                    "balanceAfter": new_balance,
                    "note": note,
                    "createdAt": now_iso,
                })
                target["transactions"] = txs
                state["vouchers"] = vouchers
                state["lastUpdated"] = now_iso
                saved = external_store.commit_state(state)

            self._send_json(200, {
                "status": "success",
                "voucher": target,
                "vouchers": saved.get("vouchers", []),
            })
            return

        if clean_path == "/api/vouchers/update":
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "Request body must be a JSON object."})
                return

            code = str(payload.get("code") or "").strip().upper()
            if not code:
                self._send_json(400, {"error": "Voucher or Coffee Card code is required."})
                return

            reason = str(payload.get("reason") or "").strip() or "Updated in Voucher Manager"
            now_iso = _now_iso()

            with STATE_LOCK:
                state = dict(external_store.get_state())
                vouchers = list(external_store.normalize_vouchers(state.get("vouchers")))
                target = next((v for v in vouchers if str(v.get("code", "")).strip().upper() == code), None)
                if not target:
                    self._send_json(404, {"error": f"Voucher or Coffee Card '{code}' not found."})
                    return

                txs = list(target.get("transactions") or [])
                tx_seq = int(datetime.now(timezone.utc).timestamp() * 1000)

                if "holder" in payload and payload.get("holder") is not None:
                    cleaned_holder = str(payload.get("holder") or "").strip() or external_store.DEFAULT_VOUCHER_HOLDER
                    target["holder"] = cleaned_holder

                if "note" in payload and payload.get("note") is not None:
                    target["note"] = str(payload.get("note") or "").strip()

                if "balance" in payload and payload.get("balance") is not None:
                    new_bal = _parse_non_negative_amount(payload.get("balance"))
                    if new_bal is None:
                        self._send_json(400, {"error": "Balance must be $0.00 or higher."})
                        return
                    old_bal = round(float(target.get("balance", 0)), 2)
                    delta = round(new_bal - old_bal, 2)
                    target["balance"] = new_bal
                    if new_bal > round(float(target.get("amount", 0)), 2):
                        target["amount"] = new_bal
                    if delta != 0:
                        txs.insert(0, {
                            "id": f"tx_{code}_adj_{tx_seq}",
                            "kind": "adjust",
                            "delta": delta,
                            "amount": abs(delta),
                            "balanceAfter": new_bal,
                            "note": reason,
                            "createdAt": now_iso,
                        })

                was_cancelled = _is_voucher_cancelled(target)
                next_cancelled = was_cancelled
                if "cancelled" in payload and payload.get("cancelled") is not None:
                    next_cancelled = bool(payload.get("cancelled"))
                elif "status" in payload and payload.get("status") is not None:
                    next_cancelled = str(payload.get("status") or "").strip().lower() == "cancelled"

                if next_cancelled != was_cancelled:
                    _apply_cancelled_state(target, next_cancelled)
                    txs.insert(0, {
                        "id": f"tx_{code}_st_{tx_seq + 1}",
                        "kind": "cancel" if next_cancelled else "reactivate",
                        "amount": 0.0,
                        "balanceAfter": round(float(target.get("balance", 0)), 2),
                        "note": reason if reason != "Updated in Voucher Manager" else (
                            "Cancelled / voided" if next_cancelled else "Reactivated"
                        ),
                        "createdAt": now_iso,
                    })
                else:
                    _apply_cancelled_state(target, next_cancelled)

                target["updatedAt"] = now_iso
                target["transactions"] = txs
                state["vouchers"] = vouchers
                state["lastUpdated"] = now_iso
                saved = external_store.commit_state(state)

            self._send_json(200, {
                "status": "success",
                "voucher": target,
                "vouchers": saved.get("vouchers", []),
            })
            return

        if clean_path == "/api/vouchers/delete":
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "Request body must be a JSON object."})
                return

            code = str(payload.get("code") or "").strip().upper()
            if not code:
                self._send_json(400, {"error": "Voucher or Coffee Card code is required."})
                return

            now_iso = _now_iso()

            with STATE_LOCK:
                state = dict(external_store.get_state())
                vouchers = list(external_store.normalize_vouchers(state.get("vouchers")))
                remaining = [v for v in vouchers if str(v.get("code", "")).strip().upper() != code]
                if len(remaining) == len(vouchers):
                    self._send_json(404, {"error": f"Voucher or Coffee Card '{code}' not found."})
                    return

                state["vouchers"] = remaining
                state["lastUpdated"] = now_iso
                saved = external_store.commit_state(state)

            self._send_json(200, {
                "status": "success",
                "deletedCode": code,
                "vouchers": saved.get("vouchers", []),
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
                    external_store.normalize_vouchers(current.get("vouchers"))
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
                            str(o.get("id")) for o in current.get("orders", []) if isinstance(o, dict)
                        }
                        has_new_order = any(
                            isinstance(o, dict) and str(o.get("id")) not in existing_ids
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
                        current["vouchers"] = external_store.normalize_vouchers(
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

                current["lastUpdated"] = _now_iso()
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
