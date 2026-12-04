"""HTTP server for the Telegram Mini App control panel.

Every /api request must carry Telegram WebApp initData (header X-Init-Data).
It is verified with the bot token (HMAC, per Telegram docs) and only the
owner (TG_CHAT_ID) is let in, so the panel URL alone gives no access.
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


def verify_init_data(init_data: str, bot_token: str, owner_id: str,
                     max_age: int = MAX_AGE, now: float | None = None) -> dict | None:
    """Return the Telegram user if initData is genuine, fresh and from the owner."""
    if not (init_data and bot_token and owner_id):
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
    return user if str(user.get("id")) == str(owner_id).strip() else None


def public_url() -> str:
    if os.environ.get("PUBLIC_URL"):
        return os.environ["PUBLIC_URL"].rstrip("/")
    if os.environ.get("RAILWAY_PUBLIC_DOMAIN"):
        return "https://" + os.environ["RAILWAY_PUBLIC_DOMAIN"]
    return ""


def make_handler(sniper):
    token = sniper.notify.token
    owner = sniper.notify.chat_id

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

        def _authed(self) -> bool:
            if not (token and owner):
                self._json(503, {"error": "На сервере не заданы TG_BOT_TOKEN и TG_CHAT_ID"})
                return False
            if not verify_init_data(self.headers.get("X-Init-Data", ""), token, owner):
                self._json(403, {"error": "Доступ только для владельца. Откройте панель из своего бота."})
                return False
            return True

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
            if path == "/health":
                return self._json(200, {"ok": True})
            if path == "/api/state":
                if self._authed():
                    q = dict(parse_qsl(self.path.split("?", 1)[1])) if "?" in self.path else {}
                    if q.get("tz", "").lstrip("-").isdigit():
                        sniper.set_tz(int(q["tz"]))  # viewer's UTC offset, for the daily report
                    self._json(200, sniper.snapshot())
                return
            self._json(404, {"error": "not found"})

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if not path.startswith("/api/") or not self._authed():
                if not path.startswith("/api/"):
                    self._json(404, {"error": "not found"})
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


def setup_menu_button(sniper):
    """Set the «Панель» button. Telegram refuses it until the owner has pressed
    Start in the bot, so keep retrying for a while instead of giving up."""
    url = public_url()
    if not (url and sniper.notify.token and sniper.notify.chat_id):
        log.warning("Кнопка мини-аппа не настроена: нужен публичный домен (Generate Domain) "
                    "и переменные TG_BOT_TOKEN / TG_CHAT_ID")
        return
    for attempt in range(120):
        r = sniper.notify.api("setChatMenuButton", {
            "chat_id": sniper.notify.chat_id,
            "menu_button": {"type": "web_app", "text": "Панель", "web_app": {"url": url + "/"}}})
        if r and r.get("ok"):
            log.info("кнопка «Панель» в боте → %s", url)
            if attempt:
                sniper.notify.send("✅ Бот на связи. Кнопка «Панель» слева от поля ввода.")
            return
        desc = (r or {}).get("description", r)
        if attempt == 0:
            log.warning("кнопка «Панель» не установлена: %s. Откройте своего бота в Telegram и "
                        "нажмите Start, и проверьте TG_CHAT_ID (ваш Id из @userinfobot). "
                        "Пробую снова каждую минуту.", desc)
        time.sleep(60)
    log.error("кнопку «Панель» так и не удалось установить: %s", desc)


def serve(sniper, port: int):
    import threading
    threading.Thread(target=setup_menu_button, args=(sniper,), daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", port), make_handler(sniper))
    log.info("панель слушает порт %s", port)
    srv.serve_forever()
