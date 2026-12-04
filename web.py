"""HTTP server for the Telegram Mini App control panel.

Every /api request must carry Telegram WebApp initData (header X-Init-Data).
It is verified with the bot token (HMAC, per Telegram docs) and only allowed
users (TG_CHAT_ID + ALLOWED_USERS) are let in, each to their own bot only,
so the panel URL alone gives no access.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl

log = logging.getLogger("web")
STATIC = Path(__file__).parent / "static"
MAX_AGE = 24 * 3600  # initData older than this is rejected


def verify_init_data(init_data: str, bot_token: str, allowed,
                     max_age: int = MAX_AGE, now: float | None = None) -> dict | None:
    """Return the Telegram user if initData is genuine, fresh and from an allowed
    user. `allowed` is one ID or a collection of IDs."""
    allowed = {str(allowed).strip()} if isinstance(allowed, (str, int)) else {str(a) for a in allowed}
    allowed.discard("")
    if not (init_data and bot_token and allowed):
        return None
    data = dict(parse_qsl(init_data, keep_blank_values=True))
    got = data.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, got):
        return None
    try:
        if (now or time.time()) - int(data.get("auth_date", 0)) > max_age:
            return None
        user = json.loads(data.get("user", "{}"))
    except ValueError:
        return None
    return user if str(user.get("id")) in allowed else None


def public_url() -> str:
    if os.environ.get("PUBLIC_URL"):
        return os.environ["PUBLIC_URL"].rstrip("/")
    if os.environ.get("RAILWAY_PUBLIC_DOMAIN"):
        return "https://" + os.environ["RAILWAY_PUBLIC_DOMAIN"]
    return ""


def make_handler(reg, token: str):

    class H(BaseHTTPRequestHandler):
        server_version = "panel"

        def log_message(self, *a):  # keep Railway logs clean
            pass

        def _send(self, code: int, body: bytes, ctype="application/json; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode())

        def _sniper(self):
            """The caller's own bot, or None after sending an error."""
            allowed = set(reg.snipers)  # read live: people can be approved while running
            if not (token and allowed - {"local"}):
                self._json(503, {"error": "На сервере не заданы TG_BOT_TOKEN и TG_CHAT_ID"})
                return None
            user = verify_init_data(self.headers.get("X-Init-Data", ""), token, allowed)
            if not user:
                self._json(403, {"error": "Это приватный бот. Попросите владельца добавить ваш Telegram ID."})
                return None
            sn = reg.get(user["id"])
            if sn is None:
                self._json(403, {"error": "Доступ закрыт."})
            return sn

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
            if path == "/health":
                return self._json(200, {"ok": True})
            if path == "/api/state":
                if sniper := self._sniper():
                    q = dict(parse_qsl(self.path.split("?", 1)[1])) if "?" in self.path else {}
                    if q.get("tz", "").lstrip("-").isdigit():
                        sniper.set_tz(int(q["tz"]))  # viewer's UTC offset, for the daily report
                    self._json(200, sniper.snapshot())
                return
            self._json(404, {"error": "not found"})

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if not path.startswith("/api/"):
                return self._json(404, {"error": "not found"})
            sniper = self._sniper()
            if not sniper:
                return
            n = int(self.headers.get("Content-Length") or 0)
            if n > 65536:
                return self._json(413, {"error": "too large"})
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
                if path == "/api/control":
                    act = body.get("action")
                    if act == "pause":
                        sniper.set_paused(True)
                    elif act == "resume":
                        sniper.set_paused(False)
                    elif act == "dry_on":
                        sniper.set_dry_run(True)
                    elif act == "dry_off":
                        sniper.set_dry_run(False)
                    elif act in ("fast_on", "fast_off"):
                        sniper.set_fast(act == "fast_on")
                    elif act == "clear_dry":
                        sniper.clear_dry()
                    else:
                        raise ValueError("неизвестное действие")
                elif path == "/api/settings":
                    sniper.update_settings(body)
                elif path == "/api/auth":
                    sniper.set_auth(str(body.get("auth_data", "")))
                else:
                    return self._json(404, {"error": "not found"})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            self._json(200, sniper.snapshot())

    return H


def serve(reg, token: str, port: int):
    import threading
    import tgbot
    threading.Thread(target=tgbot.poll, args=(reg, token, public_url()),
                     daemon=True, name="tgbot").start()
    srv = ThreadingHTTPServer(("0.0.0.0", port), make_handler(reg, token))
    log.info("панель слушает порт %s, пользователей: %s", port, len(reg.snipers))
    srv.serve_forever()
