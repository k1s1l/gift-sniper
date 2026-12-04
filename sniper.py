"""Telegram gift sniper for Portals Marketplace.

Watches new listings, buys gifts priced well below comparable listings,
lists them slightly under the market, lowers the price of gifts that
don't sell, and tracks sales so the budget is reused. When PORT is set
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
from datetime import datetime, timedelta, timezone
from pathlib import Path

from curl_cffi import requests

from portals import AuthExpired, PortalsClient, PortalsError, RateLimited, fetch_auth_via_telegram
import portfolio as pf
from strategy import RiskState, Settings, evaluate

log = logging.getLogger("sniper")
HERE = Path(__file__).parent
# On hosting (Railway) mount a volume and set STATE_DIR=/data, otherwise
# the spent budget, trade log and panel settings are lost on every redeploy.
STATE_DIR = Path(os.environ.get("STATE_DIR") or HERE)
STATE_DIR.mkdir(parents=True, exist_ok=True)
USERS_DIR = STATE_DIR / "users"   # one folder per Telegram user: state, settings, trades


class UserLog(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        return f"[{self.extra['u']}] {msg}", kwargs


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
    def __init__(self, token: str = "", chat_id: str = "", logger=None):
        self.token, self.chat_id = token, chat_id
        self.log = logger or log

    def api(self, method: str, payload: dict):
        if not self.token:
            return None
        try:
            return requests.post(f"https://api.telegram.org/bot{self.token}/{method}",
                                 json=payload, timeout=10).json()
        except Exception as e:
            log.warning("telegram %s failed: %s", method, e)

    def send(self, text: str):
        self.log.info(text.replace("\n", " | "))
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


# Allowed ranges for values editable from the panel.
LIMITS = {
    "min_discount": (0.0, 0.9), "min_profit_ton": (0.0, 1000.0), "sell_fee": (0.0, 0.5),
    "undercut": (0.0, 0.5), "min_comparables": (1, 20), "reference_rank": (1, 5),
    "max_price_per_gift": (0.1, 100000.0), "budget_ton": (0.0, 1000000.0),
    "max_buys_per_hour": (0, 100), "min_price": (0.0, 100000.0),
    "reprice_after_hours": (0.5, 720.0), "reprice_step": (0.0, 0.3), "max_loss": (0.0, 0.5),
}
SYNC_EVERY = 120
# «Быстрый режим»: new lots are checked every FAST_POLL seconds, market prices
# for recently seen models are kept warm in the background, and a buy goes out
# without a second price lookup when the cached price is fresh enough.
FAST_POLL = float(os.environ.get("FAST_POLL_SEC") or 2.5)
FAST_TRUST_SEC = 45     # a cached market price younger than this is trusted for a buy
FAST_WARM_AGE = 90      # re-fetch prices of seen models older than this in idle time        # seconds between sale/reprice checks
MARKET_CHECK_EVERY = 600  # per collection/model, for dry-run sale simulation


class Sniper:
    """One trading bot for one Telegram user, with its own Portals key,
    settings, budget and history in its own folder."""

    def __init__(self, cfg: dict, user_id: str = "", data_dir: Path | None = None,
                 static_auth: str | None = None, name: str = ""):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.wake = threading.Event()
        tg = cfg.get("telegram", {})
        self.user = str(user_id or tg.get("chat_id", "") or "local")
        self.name = name
        self.log = UserLog(log, {"u": self.user})
        self.dir = data_dir or STATE_DIR
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.dir / "state.json"
        self.panel_file = self.dir / "panel.json"   # settings changed from the Mini App
        self.trades_file = self.dir / "trades.csv"
        self._static = (static_auth if static_auth is not None else
                        os.environ.get("PORTALS_AUTH") or cfg.get("auth", {}).get("auth_data", ""))
        self.notify = Notifier(tg.get("bot_token", ""),
                               self.user if self.user != "local" else "", self.log)
        self.poll = float(cfg.get("poll_interval_sec", 5))

        panel = read_json(self.panel_file, {})
        self.s = self._make_settings({**cfg.get("strategy", {}), **panel.get("strategy", {})})
        self.dry_run = panel.get("dry_run", cfg.get("dry_run", True))
        self.auto_list = panel.get("auto_list", cfg.get("auto_list", True))
        self.collections = panel.get("collections", cfg.get("collections", []))
        self.paused = panel.get("paused", False)
        self.fast = bool(panel.get("fast", False))
        self.report_hour = int(panel.get("report_hour", 21))
        self.tz_min = int(panel.get("tz_min", 0))
        self.auth_data = panel.get("auth_data") or self._static_auth()

        self.state = read_json(self.state_file, {})
        for k, v in {"buy_times": [], "dry_buy_times": [], "seen": [], "positions": [],
                     "last_report": ""}.items():
            self.state.setdefault(k, v)
        for pos in self.state["positions"]:  # positions from older versions
            pos.setdefault("status", "holding")
            pos.setdefault("price_t", pos.get("t", 0))
            pos.setdefault("listed", bool(pos.get("list")) or bool(pos.get("dry")))
            pos.setdefault("min_sell", pf.min_sell_price(pos["buy"], self.s.sell_fee, self.s.max_loss))
            pos.setdefault("reprices", 0)
        self.seen = set(self.state["seen"])

        problem = key_problem(self.auth_data)
        self.client = None if problem else PortalsClient(self.auth_data)
        self.status = "no_auth" if problem else "running"
        self.last_error = problem
        if problem:
            self.log.warning(problem)
        self.last_scan = 0.0
        self.last_sync = 0.0
        self.market_checked: dict[tuple, float] = {}
        self.logged_sale_sample = False
        self.scans = 0
        self.stopped = False  # set when the owner removes this user
        self.started = time.time()
        self.feed: deque[dict] = deque(maxlen=60)
        self.comps_cache: dict[tuple, tuple[float, list]] = {}
        self.backoff = 0.0

    # ---- risk: budget = money currently tied up in unsold gifts ----
    # Dry-run and live positions are counted separately, so switching to live
    # mode starts with the real budget untouched.
    def _tk(self) -> str:
        return "dry_buy_times" if self.dry_run else "buy_times"

    def _risk(self) -> RiskState:
        exposure = pf.summary(self.state["positions"], self.dry_run)["exposure"]
        return RiskState(exposure, self.state[self._tk()])

    # ---- settings / persistence ----
    @staticmethod
    def _make_settings(d: dict) -> Settings:
        names = {f.name for f in fields(Settings)}
        return Settings(**{k: v for k, v in d.items() if k in names})

    def _save_panel(self):
        write_json(self.panel_file, {"strategy": asdict(self.s), "dry_run": self.dry_run,
                                "auto_list": self.auto_list, "collections": self.collections,
                                "paused": self.paused, "fast": self.fast,
                                "report_hour": self.report_hour,
                                "tz_min": self.tz_min, "auth_data": self.auth_data
                                if self.auth_data != self._static_auth() else ""})

    def _save_state(self):
        self.state["seen"] = self.state["seen"][-5000:]
        self.state["positions"] = self.state["positions"][-1000:]
        write_json(self.state_file, self.state)

    def log_trade(self, row: dict):
        new = not self.trades_file.exists()
        with self.trades_file.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(row))
            if new:
                w.writeheader()
            w.writerow(row)

    # ---- auth ----
    def _static_auth(self) -> str:
        return self._static

    def _refresh_auth(self) -> bool:
        a = self.cfg.get("auth", {})
        if a.get("api_id") and a.get("api_hash"):
            try:
                self.log.info("получаю authData через Telegram-аккаунт…")
                self.set_auth(asyncio.run(fetch_auth_via_telegram(int(a["api_id"]), a["api_hash"])))
                return True
            except Exception as e:
                self.log.error("автообновление ключа не удалось: %s", e)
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

    def set_fast(self, fast: bool):
        with self.lock:
            self.fast = fast
            self._save_panel()
        self.wake.set()

    def clear_dry(self):
        """Forget dry-run history (pretend purchases). Real positions are never touched."""
        with self.lock:
            self.state["positions"] = [p for p in self.state["positions"] if not p.get("dry")]
            self.state["dry_buy_times"] = []
            self._save_state()

    def set_tz(self, tz_min: int):
        if -720 <= tz_min <= 840 and tz_min != self.tz_min:
            with self.lock:
                self.tz_min = tz_min
                self._save_panel()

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
                if v != v or not lo <= v <= hi:
                    raise ValueError(f"{k}: допустимо от {lo} до {hi}")
                cur[k] = v
            if "collections" in patch:
                cols = patch["collections"]
                if not isinstance(cols, list) or not all(isinstance(c, str) for c in cols):
                    raise ValueError("collections: список названий")
                self.collections = [c.strip() for c in cols if c.strip()][:50]
            if "auto_list" in patch:
                self.auto_list = bool(patch["auto_list"])
            if "report_hour" in patch:
                h = patch["report_hour"]
                if not isinstance(h, int) or not -1 <= h <= 23:
                    raise ValueError("report_hour: от 0 до 23, или -1 чтобы выключить")
                self.report_hour = h
            new = self._make_settings(cur)
            if new.sell_fee != self.s.sell_fee or new.max_loss != self.s.max_loss:
                for p in self.state["positions"]:
                    if pf.is_open(p):
                        p["min_sell"] = pf.min_sell_price(p["buy"], new.sell_fee, new.max_loss)
            self.s = new
            self._save_panel()

    def snapshot(self) -> dict:
        with self.lock:
            now = time.time()
            risk = self._risk()
            summ = pf.summary(self.state["positions"], self.dry_run)
            status = "paused" if self.paused and self.status == "running" else self.status
            return {
                "status": status, "error": self.last_error, "dry_run": self.dry_run,
                "auto_list": self.auto_list, "paused": self.paused, "fast": self.fast,
                "last_scan_ago": round(now - self.last_scan) if self.last_scan else None,
                "uptime": round(now - self.started), "scans": self.scans,
                "buys_hour": risk.buys_last_hour(now), **summ,
                "budget_free": round(max(0.0, self.s.budget_ton - summ["exposure"]), 2),
                "strategy": asdict(self.s), "collections": self.collections,
                "report_hour": self.report_hour,
                "auth_set": bool(self.auth_data) and not key_problem(self.auth_data),
                "auth_hint": ("…" + self.auth_data[-6:]) if self.auth_data else "",
                "feed": list(self.feed)[::-1],
                "positions": self.state["positions"][::-1][:300],
            }

    # ---- buying ----
    COMPS_TTL = 120  # seconds a market snapshot per collection/model is reused

    def comparables(self, lst, fresh: bool = False):
        model = lst.model if self.s.match_by == "model" and lst.model else None
        key = (lst.name, model)
        hit = self.comps_cache.get(key)
        ttl = 300 if self.fast else self.COMPS_TTL
        if not fresh and hit and time.time() - hit[0] < ttl:
            return hit[1]
        comps = self.client.search(collections=lst.name, model=model, sort="price_asc", limit=10)
        self.comps_cache[key] = (time.time(), comps)
        if len(self.comps_cache) > 500:
            self.comps_cache.clear()
        return comps

    def scan(self):
        fresh = self.client.search(collections=self.collections or None, sort="latest",
                                   limit=20, max_price=self.s.max_price_per_gift)
        t_seen = time.monotonic()
        own = {p["id"] for p in self.state["positions"]}
        for lst in fresh:
            if lst.id in self.seen or self.paused:
                continue
            if (lst.id in own or lst.price > self.s.max_price_per_gift
                    or lst.price < self.s.min_price):
                self.seen.add(lst.id)
                self.state["seen"].append(lst.id)
                continue
            comps = self.comparables(lst)  # may raise RateLimited: the lot is retried next scan
            self.seen.add(lst.id)
            self.state["seen"].append(lst.id)
            with self.lock:
                risk = self._risk()
                d = evaluate(lst, comps, self.s, risk, time.time())
                self.log.info("%-60s %6.2f TON  ref=%s  → %s %s", lst.title()[:60], lst.price,
                         d.reference, "BUY" if d.buy else "skip", d.reason)
                self.feed.append({"t": int(time.time()), "title": lst.title(), "name": lst.name,
                                  "number": lst.number, "price": lst.price, "ref": d.reference,
                                  "discount": d.discount, "buy": d.buy, "reason": d.reason,
                                  "url": lst.url(), "photo": lst.raw.get("photo_url")})
            key = (lst.name, lst.model if self.s.match_by == "model" and lst.model else None)
            age = time.time() - self.comps_cache.get(key, (0, None))[0]
            if d.buy and not self.dry_run and age >= (FAST_TRUST_SEC if self.fast else 10):
                # cached prices may be minutes old: re-check the market before real money
                comps = self.comparables(lst, fresh=True)
                with self.lock:
                    risk = self._risk()
                    d = evaluate(lst, comps, self.s, risk, time.time())
                if not d.buy:
                    self.log.info("перепроверка: %s уже не выгоден (%s)", lst.title()[:50], d.reason)
            if d.buy:  # network calls happen outside the lock so the panel never freezes
                self.execute(lst, d, risk)
                self.log.info("от обнаружения до покупки: %.1f сек", time.monotonic() - t_seen)
        with self.lock:
            self._save_state()
            self.last_scan = time.time()
            self.scans += 1

    def warm_prices(self, until: float):
        """Fast mode: in the pause between scans, refresh market prices of the
        models seen most recently, so a new cheap lot can be bought at once."""
        now = time.time()
        stale = sorted((t, k) for k, (t, _) in self.comps_cache.items() if now - t > FAST_WARM_AGE)
        for _, (name, model) in stale[:3]:
            if time.monotonic() + 1.5 > until or self.paused or self.stopped:
                return
            comps = self.client.search(collections=name, model=model, sort="price_asc", limit=10)
            self.comps_cache[(name, model)] = (time.time(), comps)

    def execute(self, lst, d, risk: RiskState):
        dry = self.dry_run
        tag = "[ПРОБНЫЙ] " if dry else ""
        if not dry:
            try:
                self.client.buy(lst)
            except PortalsError as e:
                self.notify.send(f"❌ Не удалось купить {lst.title()}: {e}")
                return
        now = time.time()
        listed = dry  # in dry run the gift is "listed" right away
        if self.auto_list and not dry:
            time.sleep(2)
            try:
                self.client.list_for_sale(lst.id, d.sell_price)
                listed = True
            except PortalsError as e:
                self.notify.send(f"⚠️ Куплено, но не выставлено: {e}. Попробую ещё раз позже.")
        with self.lock:
            risk.buy_times.append(now)
            self.state[self._tk()] = risk.buy_times[-50:]
            self.state["positions"].append({
                "t": int(now), "id": lst.id, "title": lst.title(), "name": lst.name,
                "number": lst.number, "model": lst.model, "buy": lst.price, "ref": d.reference,
                "sell": d.sell_price, "profit": d.profit, "dry": dry, "url": lst.url(),
                "photo": lst.raw.get("photo_url"), "status": "holding", "listed": listed,
                "min_sell": pf.min_sell_price(lst.price, self.s.sell_fee, self.s.max_loss),
                "price_t": int(now), "reprices": 0, "miss": 0})
        self.log_trade({"time": datetime.now().isoformat(timespec="seconds"), "event": "buy",
                   "dry_run": dry, "gift": lst.title(), "id": lst.id, "price": lst.price,
                   "reference": d.reference, "ask": d.sell_price, "profit": d.profit})
        exposure = risk.spent + lst.price
        self.notify.send(
            f"{tag}🎁 Куплен {lst.title()}\nЦена: {lst.price} TON (рынок ≈ {d.reference})\n"
            f"Продажа: {d.sell_price} TON → прибыль ≈ {d.profit} TON\n"
            f"В подарках: {exposure:.2f}/{self.s.budget_ton} TON\n{lst.url()}")

    # ---- selling: detect sales, (re)list, lower stale prices ----
    def sync(self):
        now = time.time()
        fee = self.s.sell_fee
        positions = self.state["positions"]
        open_live = [p for p in positions if not p.get("dry") and pf.is_open(p)]
        open_dry = [p for p in positions if p.get("dry") and pf.is_open(p)]
        sold: list[dict] = []

        if open_live:
            owned = self.client.owned_ids()
            with self.lock:
                sold += pf.apply_owned(positions, owned, fee, now)
            for p in open_live:
                if pf.is_open(p) and not p.get("listed") and p["id"] in owned and self.auto_list:
                    try:
                        self.client.list_for_sale(p["id"], p["sell"])
                        p["listed"], p["price_t"] = True, int(now)
                    except PortalsError as e:
                        self.log.warning("не удалось выставить %s: %s", p["title"], e)

        groups = {(p["name"], p.get("model")) for p in open_dry}
        for name, model in groups:
            if now - self.market_checked.get((name, model), 0) < MARKET_CHECK_EVERY:
                continue
            self.market_checked[(name, model)] = now
            actions = self.client.market_sales(name, model)
            if actions and not self.logged_sale_sample:
                self.log.info("пример продажи с Portals (для отладки): %s",
                         json.dumps(actions[0], ensure_ascii=False)[:500])
                self.logged_sale_sample = True
            sales = [x for x in map(pf.parse_sale, actions) if x]
            with self.lock:
                sold += pf.simulate_dry_sales(positions, sales, name, model, fee, now)
            time.sleep(0.3)

        for p in sold:
            self.log_trade({"time": datetime.now().isoformat(timespec="seconds"), "event": "sold",
                       "dry_run": p.get("dry"), "gift": p["title"], "id": p["id"],
                       "price": p["sold_price"], "reference": p.get("ref"), "ask": p["sell"],
                       "profit": p["realized"]})
            hours = (p["sold_t"] - p["t"]) / 3600
            self.notify.send(
                f"{'[ПРОБНЫЙ] ' if p.get('dry') else ''}✅ Продан {p['title']}\n"
                f"{p['buy']} → {p['sold_price']} TON, прибыль {p['realized']:+.2f} TON "
                f"(за {hours:.1f} ч)")

        self.reprice(now)
        with self.lock:
            self._save_state()
        self.last_sync = now

    def reprice(self, now: float):
        s = self.s
        for p in list(self.state["positions"]):
            if not pf.is_open(p) or not p.get("listed") or s.reprice_step <= 0:
                continue
            if now - p.get("price_t", p["t"]) < s.reprice_after_hours * 3600:
                continue
            if p["sell"] <= p["min_sell"]:
                continue
            try:
                comps = self.client.search(collections=p["name"], model=p.get("model"),
                                           sort="price_asc", limit=5)
            except PortalsError as e:
                self.log.warning("переоценка %s: %s", p["title"], e)
                continue
            others = [c.price for c in comps if c.id != p["id"]]
            new = pf.next_price(p["sell"], min(others) if others else None,
                                p["min_sell"], s.reprice_step, s.undercut)
            if new >= p["sell"] - 0.009:
                p["price_t"] = int(now)  # nothing to lower now; check again later
                continue
            if not p.get("dry"):
                try:
                    self.client.change_price(p["id"], new)
                except PortalsError as e:
                    self.log.warning("не удалось снизить цену %s: %s", p["title"], e)
                    continue
            with self.lock:
                old = p["sell"]
                p.update(sell=new, price_t=int(now), reprices=p.get("reprices", 0) + 1,
                         profit=round(new * (1 - s.sell_fee) - p["buy"], 3))
            self.log.info("цена снижена: %s %.2f → %.2f", p["title"], old, new)
            time.sleep(0.3)

    # ---- daily report ----
    def maybe_report(self):
        if self.report_hour < 0:
            return
        local = datetime.now(timezone.utc) + timedelta(minutes=self.tz_min)
        today = local.strftime("%Y-%m-%d")
        if local.hour != self.report_hour or self.state.get("last_report") == today:
            return
        self.state["last_report"] = today
        day_ago = time.time() - 86400
        lines = []
        for dry in (False, True):
            mine = [p for p in self.state["positions"] if bool(p.get("dry")) == dry]
            if not mine:
                continue
            bought = [p for p in mine if p["t"] >= day_ago]
            sold = [p for p in mine if not pf.is_open(p) and p.get("sold_t", 0) >= day_ago]
            summ = pf.summary(self.state["positions"], dry)
            lines.append(
                f"{'🧪 Пробный режим' if dry else '💰 Боевой режим'}\n"
                f"За сутки: куплено {len(bought)}, продано {len(sold)}, "
                f"прибыль {sum(p['realized'] for p in sold):+.2f} TON\n"
                f"Всего заработано: {summ['realized_profit']:+.2f} TON\n"
                f"Сейчас в подарках: {summ['exposure']:.2f} TON ({summ['holding']} шт.)")
        if lines:
            self.notify.send("📊 Отчёт за сутки\n\n" + "\n\n".join(lines))

    # ---- main loop ----
    def _sleep(self, sec: float):
        self.wake.wait(sec)
        self.wake.clear()

    def run(self, once: bool = False):
        mode = "пробный режим (ничего не покупается)" if self.dry_run else "БОЕВОЙ РЕЖИМ"
        if self.client is not None:
            self.notify.send(f"Снайпер запущен: {mode}. Коллекции: "
                             f"{', '.join(self.collections) or 'все'}. Бюджет {self.s.budget_ton} TON.")
        errors = 0
        while not self.stopped:
            try:
                self.maybe_report()
            except Exception as e:
                self.log.warning("отчёт не отправлен: %s", e)
            if self.client is None or self.paused:
                if once:
                    return
                self._sleep(2)
                continue
            try:
                self.scan()
                if once or time.time() - self.last_sync >= SYNC_EVERY:
                    self.sync()
                errors, self.status, self.last_error, self.backoff = 0, "running", "", 0.0
            except RateLimited as e:
                self.backoff = min(600.0, max(30.0, self.backoff * 2, e.retry_after or 0))
                self.status = "slow"
                self.last_error = (f"Portals попросил запрашивать реже. Бот притормозил на "
                                   f"{int(self.backoff)} сек и продолжит сам.")
                self.log.warning("Portals 429, пауза %s сек", int(self.backoff))
                self._sleep(self.backoff)
                continue
            except AuthExpired as e:
                self.log.warning("Portals отклонил ключ: %s", e)
                if not self._refresh_auth():
                    with self.lock:
                        self.client, self.status = None, "no_auth"
                        self.last_error = "Ключ Portals истёк, вставьте новый"
                    self.notify.send("🔑 Ключ авторизации Portals истёк, бот на паузе. "
                                     "Вставьте новый ключ в панели (мини-апп).")
            except Exception as e:
                errors += 1
                msg = str(e)
                if "resolve host" in msg or "Could not resolve" in msg:
                    msg = ("Не найден сервер Portals: адрес API изменился. Владельцу нужно указать "
                           "актуальный адрес в переменной PORTALS_API_URL на Railway. " + msg[:120])
                self.status, self.last_error = "error", msg[:300]
                self.log.error("ошибка: %s", e)
                if errors == 10:
                    self.notify.send(f"⚠️ 10 ошибок подряд, продолжаю пробовать: {e}")
                self._sleep(min(60, 5 * errors))
            if once:
                return
            if self.fast and self.status == "running" and self.client is not None:
                until = time.monotonic() + FAST_POLL
                try:
                    self.warm_prices(until)
                except RateLimited:
                    pass  # the next scan hits it too and backs off properly
                except Exception as e:
                    self.log.warning("прогрев цен: %s", e)
                self._sleep(max(0.2, until - time.monotonic()))
            else:
                self._sleep(self.poll)


def allowed_users(cfg: dict) -> list[str]:
    """Owner (TG_CHAT_ID) first, then ALLOWED_USERS (comma-separated Telegram IDs)."""
    owner = str(cfg.get("telegram", {}).get("chat_id", "")).strip()
    extra = [x.strip() for x in os.environ.get("ALLOWED_USERS", "").replace(";", ",").split(",")]
    out = []
    for u in [owner, *extra]:
        if u and u.lstrip("-").isdigit() and u not in out:
            out.append(u)
    return out


def migrate_single_user(owner: str):
    """Older versions kept the owner's files directly in STATE_DIR."""
    dest = USERS_DIR / owner
    olds = [STATE_DIR / n for n in ("state.json", "panel.json", "trades.csv")]
    if owner and any(f.exists() for f in olds) and not dest.exists():
        dest.mkdir(parents=True)
        for f in olds:
            if f.exists():
                f.replace(dest / f.name)
        log.info("данные владельца перенесены в %s", dest)


class Registry:
    """Who may use the bot and their running Sniper instances.

    Access = owner (TG_CHAT_ID) + ALLOWED_USERS + people the owner approved with
    the ✅ button in Telegram (kept in STATE_DIR/access.json)."""

    DENY_COOLDOWN = 24 * 3600

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.file = STATE_DIR / "access.json"
        self.access = read_json(self.file, {})
        for k in ("approved", "pending", "denied"):
            self.access.setdefault(k, {})
        base = allowed_users(cfg)
        self.owner = base[0] if base else ""
        self.static = set(base)
        self.snipers: dict[str, Sniper] = {}
        self.threads = False
        if not base:
            self.snipers["local"] = Sniper(cfg)
            return
        migrate_single_user(self.owner)
        for u in [*base, *self.access["approved"]]:
            self._add(u, self.access["approved"].get(u, {}).get("name", ""))

    def _save(self):
        write_json(self.file, self.access)

    def _add(self, uid: str, name: str = "") -> Sniper:
        if uid not in self.snipers:
            sn = Sniper(self.cfg, uid, USERS_DIR / uid, name=name,
                        static_auth=None if uid == self.owner else "")
            self.snipers[uid] = sn
            if self.threads:
                threading.Thread(target=sn.run, daemon=True, name=f"sniper-{uid}").start()
        return self.snipers[uid]

    def start_all(self):
        self.threads = True
        for sn in list(self.snipers.values()):
            threading.Thread(target=sn.run, daemon=True, name=f"sniper-{sn.user}").start()

    def get(self, uid) -> Sniper | None:
        return self.snipers.get(str(uid))

    # ---- access requests ----
    def request(self, uid: str, name: str, username: str = "") -> str:
        """'allowed' | 'new' (owner must be asked) | 'pending' | 'denied'."""
        with self.lock:
            if uid in self.snipers:
                return "allowed"
            if uid in self.access["pending"]:
                return "pending"
            if time.time() - self.access["denied"].get(uid, 0) < self.DENY_COOLDOWN:
                return "denied"
            self.access["denied"].pop(uid, None)
            self.access["pending"][uid] = {"name": name, "username": username, "t": int(time.time())}
            self._save()
            return "new"

    def approve(self, uid: str) -> Sniper | None:
        with self.lock:
            info = self.access["pending"].pop(uid, None)
            if info is None and uid not in self.access["approved"]:
                return None
            info = info or self.access["approved"][uid]
            self.access["approved"][uid] = {"name": info.get("name", ""),
                                            "username": info.get("username", "")}
            self.access["denied"].pop(uid, None)
            self._save()
            return self._add(uid, info.get("name", ""))

    def deny(self, uid: str) -> dict | None:
        with self.lock:
            info = self.access["pending"].pop(uid, None)
            if info is not None:
                self.access["denied"][uid] = int(time.time())
                self._save()
            return info

    def remove(self, uid: str) -> bool:
        """Take access away from an approved user. Their data folder is kept."""
        with self.lock:
            if uid in self.static or uid not in self.access["approved"]:
                return False
            self.access["approved"].pop(uid)
            self._save()
            sn = self.snipers.pop(uid, None)
            if sn:
                sn.stopped = True
                sn.wake.set()
            return True

    def users(self) -> list[dict]:
        out = []
        for uid, sn in self.snipers.items():
            info = self.access["approved"].get(uid, {})
            out.append({"id": uid, "name": sn.name or info.get("name", ""),
                        "username": info.get("username", ""), "owner": uid == self.owner,
                        "fixed": uid in self.static, "has_key": sn.client is not None,
                        "dry_run": sn.dry_run})
        return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-c", "--config", default=str(HERE / "config.toml"))
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        datefmt="%H:%M:%S", stream=sys.stdout)
    cfg = load_config(args.config)
    reg = Registry(cfg)
    first = next(iter(reg.snipers.values()))
    if args.once:
        if first.client is None:
            sys.exit(first.last_error)
        return first.run(once=True)
    if os.environ.get("PORT"):
        import web
        reg.start_all()
        web.serve(reg, cfg.get("telegram", {}).get("bot_token", ""), int(os.environ["PORT"]))
    else:
        first.run()


if __name__ == "__main__":
    main()
