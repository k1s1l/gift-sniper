"""Telegram gift sniper for Portals Marketplace.

Watches new listings, buys gifts priced well below comparable listings,
and (optionally) relists them slightly under the market. When PORT is set
(Railway) it also serves the Telegram Mini App control panel (web.py).

    python sniper.py              # bot + panel (if PORT is set)
    python sniper.py --once       # one scan and exit (good for testing)
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import os
import sys
import threading
import time
import tomllib
from collections import deque
from dataclasses import asdict, fields
from datetime import datetime
from pathlib import Path

from curl_cffi import requests

from portals import AuthExpired, PortalsClient, PortalsError, fetch_auth_via_telegram
from strategy import RiskState, Settings, evaluate

log = logging.getLogger("sniper")
HERE = Path(__file__).parent
# On hosting (Railway) mount a volume and set STATE_DIR=/data, otherwise
# the spent budget, trade log and panel settings are lost on every redeploy.
STATE_DIR = Path(os.environ.get("STATE_DIR") or HERE)
STATE_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = STATE_DIR / "state.json"
TRADES_FILE = STATE_DIR / "trades.csv"
PANEL_FILE = STATE_DIR / "panel.json"   # settings changed from the Mini App


def env_bool(name: str):
    v = os.environ.get(name)
    return None if v is None else v.strip().lower() in ("1", "true", "yes", "да")


def load_config(path: str | None) -> dict:
    """config.toml file → BOT_CONFIG env (whole TOML text) → config.example.toml,
    then single-value env overrides (handy on Railway)."""
    if path and Path(path).exists():
        cfg = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    elif os.environ.get("BOT_CONFIG"):
        cfg = tomllib.loads(os.environ["BOT_CONFIG"])
    else:
        cfg = tomllib.loads((HERE / "config.example.toml").read_text(encoding="utf-8"))
    if (dry := env_bool("DRY_RUN")) is not None:
        cfg["dry_run"] = dry
    if os.environ.get("COLLECTIONS"):
        cfg["collections"] = [c.strip() for c in os.environ["COLLECTIONS"].split(",") if c.strip()]
    tg = cfg.setdefault("telegram", {})
    tg["bot_token"] = os.environ.get("TG_BOT_TOKEN", tg.get("bot_token", ""))
    tg["chat_id"] = os.environ.get("TG_CHAT_ID", tg.get("chat_id", ""))
    return cfg


def key_problem(key: str) -> str:
    """Why a Portals key can't be used, or "" if it looks fine."""
    key = (key or "").strip()
    if not key:
        return "Нет ключа авторизации Portals"
    if not key.isascii():
        return ("Ключ Portals неверный: в нём русские буквы (похоже на заглушку). "
                "Вставьте настоящий ключ в панели или в PORTALS_AUTH")
    if len(key) < 20:
        return "Ключ Portals слишком короткий: скопируйте его целиком"
    return ""


class Notifier:
    def __init__(self, token: str = "", chat_id: str = ""):
        self.token, self.chat_id = token, chat_id

    def api(self, method: str, payload: dict):
        if not self.token:
            return None
        try:
            return requests.post(f"https://api.telegram.org/bot{self.token}/{method}",
                                 json=payload, timeout=10).json()
        except Exception as e:
            log.warning("telegram %s failed: %s", method, e)

    def send(self, text: str):
        log.info(text.replace("\n", " | "))
        if self.chat_id:
            self.api("sendMessage", {"chat_id": self.chat_id, "text": text,
                                     "disable_web_page_preview": True})


def read_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return default


def write_json(p: Path, data):
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def log_trade(row: dict):
    new = not TRADES_FILE.exists()
    with TRADES_FILE.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        if new:
            w.writeheader()
        w.writerow(row)


# Allowed ranges for values editable from the panel.
LIMITS = {
    "min_discount": (0.0, 0.9), "min_profit_ton": (0.0, 1000.0), "sell_fee": (0.0, 0.5),
    "undercut": (0.0, 0.5), "min_comparables": (1, 20), "reference_rank": (1, 5),
    "max_price_per_gift": (0.1, 100000.0), "budget_ton": (0.0, 1000000.0),
    "max_buys_per_hour": (0, 100), "min_price": (0.0, 100000.0),
}


class Sniper:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.wake = threading.Event()
        tg = cfg.get("telegram", {})
        self.notify = Notifier(tg.get("bot_token", ""), str(tg.get("chat_id", "")))
        self.poll = float(cfg.get("poll_interval_sec", 5))

        panel = read_json(PANEL_FILE, {})
        self.s = self._make_settings({**cfg.get("strategy", {}), **panel.get("strategy", {})})
        self.dry_run = panel.get("dry_run", cfg.get("dry_run", True))
        self.auto_list = panel.get("auto_list", cfg.get("auto_list", True))
        self.collections = panel.get("collections", cfg.get("collections", []))
        self.paused = panel.get("paused", False)
        self.auth_data = panel.get("auth_data") or self._static_auth()

        self.state = read_json(STATE_FILE, {})
        for k, v in {"spent": 0.0, "buy_times": [], "dry_spent": 0.0, "dry_buy_times": [],
                     "seen": [], "positions": []}.items():
            self.state.setdefault(k, v)
        self.seen = set(self.state["seen"])

        problem = key_problem(self.auth_data)
        self.client = None if problem else PortalsClient(self.auth_data)
        self.status = "no_auth" if problem else "running"
        self.last_error = problem
        if problem:
            log.warning(problem)
        self.last_scan = 0.0
        self.scans = 0
        self.started = time.time()
        self.feed: deque[dict] = deque(maxlen=60)

    # Dry-run "purchases" use their own budget counters, so switching to live
    # mode starts with the real budget untouched.
    def _rk(self) -> tuple[str, str]:
        return ("dry_spent", "dry_buy_times") if self.dry_run else ("spent", "buy_times")

    def _risk(self) -> RiskState:
        sk, tk = self._rk()
        return RiskState(self.state[sk], self.state[tk])

    def _store_risk(self, risk: RiskState):
        sk, tk = self._rk()
        self.state[sk], self.state[tk] = risk.spent, risk.buy_times[-50:]

    # ---- settings / persistence ----
    @staticmethod
    def _make_settings(d: dict) -> Settings:
        names = {f.name for f in fields(Settings)}
        return Settings(**{k: v for k, v in d.items() if k in names})

    def _save_panel(self):
        write_json(PANEL_FILE, {"strategy": asdict(self.s), "dry_run": self.dry_run,
                                "auto_list": self.auto_list, "collections": self.collections,
                                "paused": self.paused, "auth_data": self.auth_data
                                if self.auth_data != self._static_auth() else ""})

    def _save_state(self):
        self.state["seen"] = self.state["seen"][-5000:]
        write_json(STATE_FILE, self.state)

    # ---- auth ----
    def _static_auth(self) -> str:
        return os.environ.get("PORTALS_AUTH") or self.cfg.get("auth", {}).get("auth_data", "")

    def _refresh_auth(self) -> bool:
        a = self.cfg.get("auth", {})
        if a.get("api_id") and a.get("api_hash"):
            try:
                log.info("получаю authData через Telegram-аккаунт…")
                self.set_auth(asyncio.run(fetch_auth_via_telegram(int(a["api_id"]), a["api_hash"])))
                return True
            except Exception as e:
                log.error("автообновление ключа не удалось: %s", e)
        return False

    # ---- control API (used by the Mini App) ----
    def set_auth(self, auth_data: str):
        if problem := key_problem(auth_data):
            raise ValueError(problem)
        with self.lock:
            self.auth_data = auth_data.strip()
            self.client = PortalsClient(self.auth_data)
            self.status, self.last_error = "running", ""
            self._save_panel()
        self.wake.set()

    def set_paused(self, paused: bool):
        with self.lock:
            self.paused = paused
            self._save_panel()
        self.wake.set()

    def set_dry_run(self, dry: bool):
        with self.lock:
            self.dry_run = dry
            self._save_panel()
        self.notify.send("🧪 Включён пробный режим" if dry else
                         "💰 Включён БОЕВОЙ режим: бот покупает за реальные TON")

    def reset_budget(self):
        with self.lock:
            self._store_risk(RiskState())
            self._save_state()

    def update_settings(self, patch: dict):
        """Validate and apply settings from the panel. Raises ValueError."""
        with self.lock:
            cur = asdict(self.s)
            for k, v in (patch.get("strategy") or {}).items():
                if k == "match_by":
                    if v not in ("model", "collection"):
                        raise ValueError("match_by: model или collection")
                    cur[k] = v
                    continue
                if k not in LIMITS:
                    raise ValueError(f"неизвестная настройка {k}")
                lo, hi = LIMITS[k]
                try:
                    v = type(lo)(v)
                except (TypeError, ValueError):
                    raise ValueError(f"{k}: нужно число")
                if not lo <= v <= hi:
                    raise ValueError(f"{k}: допустимо от {lo} до {hi}")
                cur[k] = v
            if "collections" in patch:
                cols = patch["collections"]
                if not isinstance(cols, list) or not all(isinstance(c, str) for c in cols):
                    raise ValueError("collections: список названий")
                self.collections = [c.strip() for c in cols if c.strip()][:50]
            if "auto_list" in patch:
                self.auto_list = bool(patch["auto_list"])
            self.s = self._make_settings(cur)
            self._save_panel()

    def snapshot(self) -> dict:
        with self.lock:
            now = time.time()
            risk = self._risk()
            pos = self.state["positions"]
            mine = [p for p in pos if bool(p.get("dry")) == self.dry_run]
            status = "paused" if self.paused and self.status == "running" else self.status
            return {
                "status": status, "error": self.last_error, "dry_run": self.dry_run,
                "auto_list": self.auto_list, "paused": self.paused,
                "last_scan_ago": round(now - self.last_scan) if self.last_scan else None,
                "uptime": round(now - self.started), "scans": self.scans,
                "spent": round(risk.spent, 2), "buys_hour": risk.buys_last_hour(now),
                "bought": len(mine),
                "expected_profit": round(sum(p.get("profit") or 0 for p in mine), 2),
                "strategy": asdict(self.s), "collections": self.collections,
                "auth_set": bool(self.auth_data) and not key_problem(self.auth_data),
                "auth_hint": ("…" + self.auth_data[-6:]) if self.auth_data else "",
                "feed": list(self.feed)[::-1],
                "positions": pos[::-1][:100],
            }

    # ---- core ----
    def comparables(self, lst):
        if self.s.match_by == "model" and lst.model:
            return self.client.search(collections=lst.name, model=lst.model,
                                      sort="price_asc", limit=10)
        return self.client.search(collections=lst.name, sort="price_asc", limit=10)

    def scan(self):
        fresh = self.client.search(collections=self.collections or None, sort="latest",
                                   limit=20, max_price=self.s.max_price_per_gift)
        for lst in fresh:
            if lst.id in self.seen or self.paused:
                continue
            self.seen.add(lst.id)
            self.state["seen"].append(lst.id)
            if lst.price > self.s.max_price_per_gift or lst.price < self.s.min_price:
                continue
            time.sleep(0.3)  # be gentle with the API
            comps = self.comparables(lst)
            with self.lock:
                risk = self._risk()
                d = evaluate(lst, comps, self.s, risk, time.time())
                log.info("%-60s %6.2f TON  ref=%s  → %s %s", lst.title()[:60], lst.price,
                         d.reference, "BUY" if d.buy else "skip", d.reason)
                self.feed.append({"t": int(time.time()), "title": lst.title(), "name": lst.name,
                                  "number": lst.number, "price": lst.price, "ref": d.reference,
                                  "discount": d.discount, "buy": d.buy, "reason": d.reason,
                                  "url": lst.url(), "photo": lst.raw.get("photo_url")})
                if d.buy:
                    self.execute(lst, d, risk)
                self._store_risk(risk)
        with self.lock:
            self._save_state()
            self.last_scan = time.time()
            self.scans += 1

    def execute(self, lst, d, risk: RiskState):
        dry = self.dry_run
        tag = "[ПРОБНЫЙ] " if dry else ""
        if not dry:
            try:
                self.client.buy(lst)
            except PortalsError as e:
                self.notify.send(f"❌ Не удалось купить {lst.title()}: {e}")
                return
        risk.spent += lst.price
        risk.buy_times.append(time.time())
        listed = None
        if self.auto_list and not dry:
            time.sleep(2)
            try:
                self.client.list_for_sale(lst.id, d.sell_price)
                listed = d.sell_price
            except PortalsError as e:
                self.notify.send(f"⚠️ Куплено, но не выставлено: {e}. Выставьте вручную.")
        self.state["positions"].append({
            "t": int(time.time()), "id": lst.id, "title": lst.title(), "name": lst.name,
            "number": lst.number, "model": lst.model, "buy": lst.price, "ref": d.reference,
            "sell": d.sell_price, "list": listed, "profit": d.profit, "dry": dry,
            "url": lst.url(), "photo": lst.raw.get("photo_url")})
        log_trade({"time": datetime.now().isoformat(timespec="seconds"),
                   "dry_run": dry, "gift": lst.title(), "id": lst.id,
                   "buy_price": lst.price, "reference": d.reference,
                   "sell_price": d.sell_price, "expected_profit": d.profit})
        self.notify.send(
            f"{tag}🎁 Куплен {lst.title()}\nЦена: {lst.price} TON (рынок ≈ {d.reference})\n"
            f"Продажа: {d.sell_price} TON → прибыль ≈ {d.profit} TON\n"
            f"Потрачено: {risk.spent:.2f}/{self.s.budget_ton} TON\n{lst.url()}")

    def _sleep(self, sec: float):
        self.wake.wait(sec)
        self.wake.clear()

    def run(self, once: bool = False):
        mode = "пробный режим (ничего не покупается)" if self.dry_run else "БОЕВОЙ РЕЖИМ"
        self.notify.send(f"Снайпер запущен: {mode}. Коллекции: "
                         f"{', '.join(self.collections) or 'все'}. Бюджет {self.s.budget_ton} TON.")
        errors = 0
        while True:
            if self.client is None or self.paused:
                if once:
                    return
                self._sleep(2)
                continue
            try:
                self.scan()
                errors, self.status, self.last_error = 0, "running", ""
            except AuthExpired:
                log.warning("authData истёк")
                if not self._refresh_auth():
                    with self.lock:
                        self.client, self.status = None, "no_auth"
                        self.last_error = "Ключ Portals истёк, вставьте новый"
                    self.notify.send("🔑 Ключ авторизации Portals истёк, бот на паузе. "
                                     "Вставьте новый ключ в панели (мини-апп).")
            except Exception as e:
                errors += 1
                self.status, self.last_error = "error", str(e)[:300]
                log.error("ошибка: %s", e)
                if errors == 10:
                    self.notify.send(f"⚠️ 10 ошибок подряд, продолжаю пробовать: {e}")
                self._sleep(min(60, 5 * errors))
            if once:
                return
            self._sleep(self.poll)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-c", "--config", default=str(HERE / "config.toml"))
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        datefmt="%H:%M:%S", stream=sys.stdout)
    sniper = Sniper(load_config(args.config))
    if args.once:
        if sniper.client is None:
            sys.exit(sniper.last_error)
        return sniper.run(once=True)
    if os.environ.get("PORT"):
        import web
        threading.Thread(target=sniper.run, daemon=True, name="sniper").start()
        web.serve(sniper, int(os.environ["PORT"]))
    else:
        sniper.run()


if __name__ == "__main__":
    main()
