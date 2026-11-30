"""Telegram gift sniper for Portals Marketplace.

Watches new listings, buys gifts priced well below comparable listings,
and (optionally) relists them slightly under the market.

    python sniper.py              # uses config.toml, DRY RUN unless dry_run = false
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
import time
import tomllib
from datetime import datetime
from pathlib import Path

from curl_cffi import requests

from portals import AuthExpired, PortalsClient, PortalsError, fetch_auth_via_telegram
from strategy import RiskState, Settings, evaluate

log = logging.getLogger("sniper")
HERE = Path(__file__).parent
STATE_FILE = HERE / "state.json"
TRADES_FILE = HERE / "trades.csv"


class Notifier:
    def __init__(self, token: str = "", chat_id: str = ""):
        self.token, self.chat_id = token, chat_id

    def send(self, text: str):
        log.info(text.replace("\n", " | "))
        if not (self.token and self.chat_id):
            return
        try:
            requests.post(f"https://api.telegram.org/bot{self.token}/sendMessage",
                          json={"chat_id": self.chat_id, "text": text,
                                "disable_web_page_preview": True}, timeout=10)
        except Exception as e:
            log.warning("telegram notify failed: %s", e)


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"spent": 0.0, "buy_times": [], "seen": [], "positions": []}


def save_state(st: dict):
    st["seen"] = st["seen"][-5000:]
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1))


def log_trade(row: dict):
    new = not TRADES_FILE.exists()
    with TRADES_FILE.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        if new:
            w.writeheader()
        w.writerow(row)


class Sniper:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.s = Settings(**cfg.get("strategy", {}))
        self.dry_run = cfg.get("dry_run", True)
        self.auto_list = cfg.get("auto_list", True)
        self.collections = cfg.get("collections", [])
        self.poll = float(cfg.get("poll_interval_sec", 5))
        tg = cfg.get("telegram", {})
        self.notify = Notifier(tg.get("bot_token", ""), str(tg.get("chat_id", "")))
        self.client = PortalsClient(self._get_auth())
        self.state = load_state()
        self.seen = set(self.state["seen"])

    # ---- auth ----
    def _get_auth(self, refresh: bool = False) -> str:
        a = self.cfg.get("auth", {})
        if a.get("api_id") and a.get("api_hash") and (refresh or not self._static_auth()):
            log.info("получаю authData через Telegram-аккаунт…")
            return asyncio.run(fetch_auth_via_telegram(int(a["api_id"]), a["api_hash"]))
        if refresh:
            sys.exit("authData истёк. Вставьте новый в config.toml (или PORTALS_AUTH) "
                     "либо укажите api_id/api_hash для автообновления.")
        auth = self._static_auth()
        if not auth:
            sys.exit("Нет authData: заполните [auth] в config.toml или PORTALS_AUTH.")
        return auth

    def _static_auth(self) -> str:
        return os.environ.get("PORTALS_AUTH") or self.cfg.get("auth", {}).get("auth_data", "")

    # ---- core ----
    def comparables(self, lst):
        if self.s.match_by == "model" and lst.model:
            return self.client.search(collections=lst.name, model=lst.model,
                                      sort="price_asc", limit=10)
        return self.client.search(collections=lst.name, sort="price_asc", limit=10)

    def scan(self):
        fresh = self.client.search(collections=self.collections or None, sort="latest",
                                   limit=20, max_price=self.s.max_price_per_gift)
        risk = RiskState(self.state["spent"], self.state["buy_times"])
        for lst in fresh:
            if lst.id in self.seen:
                continue
            self.seen.add(lst.id)
            self.state["seen"].append(lst.id)
            if lst.price > self.s.max_price_per_gift or lst.price < self.s.min_price:
                continue
            time.sleep(0.3)  # be gentle with the API
            d = evaluate(lst, self.comparables(lst), self.s, risk, time.time())
            log.info("%-60s %6.2f TON  ref=%s  → %s %s", lst.title()[:60], lst.price,
                     d.reference, "BUY" if d.buy else "skip", d.reason)
            if d.buy:
                self.execute(lst, d, risk)
        self.state["spent"], self.state["buy_times"] = risk.spent, risk.buy_times[-50:]
        save_state(self.state)

    def execute(self, lst, d, risk: RiskState):
        tag = "[DRY RUN] " if self.dry_run else ""
        if not self.dry_run:
            try:
                self.client.buy(lst)
            except PortalsError as e:
                self.notify.send(f"❌ Не удалось купить {lst.title()}: {e}")
                return
        risk.spent += lst.price
        risk.buy_times.append(time.time())
        listed = None
        if self.auto_list and not self.dry_run:
            time.sleep(2)
            try:
                self.client.list_for_sale(lst.id, d.sell_price)
                listed = d.sell_price
            except PortalsError as e:
                self.notify.send(f"⚠️ Куплено, но не выставлено: {e}. Выставьте вручную.")
        self.state["positions"].append({"id": lst.id, "title": lst.title(),
                                        "buy": lst.price, "list": listed})
        log_trade({"time": datetime.now().isoformat(timespec="seconds"),
                   "dry_run": self.dry_run, "gift": lst.title(), "id": lst.id,
                   "buy_price": lst.price, "reference": d.reference,
                   "sell_price": d.sell_price, "expected_profit": d.profit})
        self.notify.send(
            f"{tag}🎁 Куплен {lst.title()}\nЦена: {lst.price} TON (рынок ≈ {d.reference})\n"
            f"Продажа: {d.sell_price} TON → прибыль ≈ {d.profit} TON\n"
            f"Потрачено: {risk.spent:.2f}/{self.s.budget_ton} TON\n{lst.url()}")

    def run(self, once: bool = False):
        mode = "DRY RUN (ничего не покупается)" if self.dry_run else "БОЕВОЙ РЕЖИМ"
        self.notify.send(f"Снайпер запущен: {mode}. Коллекции: "
                         f"{', '.join(self.collections) or 'все'}. Бюджет {self.s.budget_ton} TON.")
        errors = 0
        while True:
            try:
                self.scan()
                errors = 0
            except AuthExpired:
                log.warning("authData истёк, обновляю")
                self.client.set_auth(self._get_auth(refresh=True))
            except Exception as e:
                errors += 1
                log.error("ошибка: %s", e)
                if errors >= 10:
                    self.notify.send(f"Снайпер остановлен после 10 ошибок подряд: {e}")
                    raise
                time.sleep(min(60, 5 * errors))
            if once:
                return
            time.sleep(self.poll)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-c", "--config", default=str(HERE / "config.toml"))
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    with open(args.config, "rb") as f:
        cfg = tomllib.load(f)
    Sniper(cfg).run(once=args.once)


if __name__ == "__main__":
    main()
