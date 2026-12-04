"""Position lifecycle: bought → listed → (repriced) → sold. Pure logic, no network.

A position is a dict stored in state.json:
    id, t, title, name, number, model, buy, ref, sell (current ask), profit,
    dry, url, photo, status ("holding" | "sold"), listed (bool),
    min_sell, price_t (when the ask was last set), reprices, miss,
    sold_t, sold_price, realized
"""
from __future__ import annotations

import math
from datetime import datetime

MISSES_TO_CONFIRM = 2  # a gift must be absent from "my gifts" this many syncs in a row


def round_up(x: float) -> float:
    return math.ceil(x * 100 - 1e-9) / 100


def min_sell_price(buy: float, fee: float, max_loss: float) -> float:
    """Lowest ask we accept: break-even after fee, minus the allowed loss share."""
    return round_up(buy * (1 - max_loss) / (1 - fee))


def next_price(current: float, market: float | None, floor: float,
               step: float, undercut: float) -> float:
    """Lower the ask by `step`, follow the market down if it is cheaper,
    never go below `floor`."""
    target = current * (1 - step)
    if market is not None:
        target = min(target, market * (1 - undercut))
    return round(max(floor, target), 2)


def realized_profit(sell_price: float, buy: float, fee: float) -> float:
    return round(sell_price * (1 - fee) - buy, 3)


def is_open(p: dict) -> bool:
    return p.get("status", "holding") == "holding"


def mark_sold(p: dict, price: float, fee: float, now: float):
    p.update(status="sold", sold_t=int(now), sold_price=price,
             realized=realized_profit(price, p["buy"], fee))


def apply_owned(positions: list[dict], owned_ids: set[str], fee: float, now: float) -> list[dict]:
    """Live mode: positions missing from the owned list for MISSES_TO_CONFIRM
    syncs in a row are treated as sold at their current ask. Returns newly sold."""
    sold = []
    for p in positions:
        if p.get("dry") or not is_open(p):
            continue
        if p["id"] in owned_ids:
            p["miss"] = 0
            continue
        if not p.get("listed"):
            continue  # never listed → can't have been sold on the market
        p["miss"] = p.get("miss", 0) + 1
        if p["miss"] >= MISSES_TO_CONFIRM:
            mark_sold(p, p["sell"], fee, now)
            sold.append(p)
    return sold


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _ts(v):
    if isinstance(v, (int, float)):
        return float(v) / (1000 if v > 1e11 else 1)
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def parse_sale(action: dict) -> tuple[float, float] | None:
    """(price, unix time) of a market 'buy' action, tolerant to field names."""
    if not isinstance(action, dict):
        return None
    nft = action.get("nft") if isinstance(action.get("nft"), dict) else {}
    price = next((x for x in (_num(action.get(k)) for k in ("amount", "price", "sale_price"))
                  if x is not None), None) or _num(nft.get("price"))
    ts = next((x for x in (_ts(action.get(k)) for k in ("created_at", "createdAt", "time", "date"))
               if x is not None), None)
    if price is None or ts is None:
        return None
    return price, ts


def simulate_dry_sales(positions: list[dict], sales: list[tuple[float, float]],
                       name: str, model: str | None, fee: float, now: float) -> list[dict]:
    """Dry mode: a pretend position of this collection/model counts as sold when a
    real sale at ≥ our ask happened after our ask was set. Each sale is used once."""
    pool = sorted(sales, key=lambda s: s[1])
    sold = []
    for p in sorted(positions, key=lambda p: p["sell"], reverse=True):
        if not (p.get("dry") and is_open(p) and p["name"] == name and p.get("model") == model):
            continue
        for i, (price, ts) in enumerate(pool):
            if price >= p["sell"] and ts >= p.get("price_t", p["t"]):
                mark_sold(p, p["sell"], fee, now)
                sold.append(p)
                pool.pop(i)
                break
    return sold


def summary(positions: list[dict], dry: bool) -> dict:
    mine = [p for p in positions if bool(p.get("dry")) == dry]
    hold = [p for p in mine if is_open(p)]
    sold = [p for p in mine if not is_open(p)]
    return {
        "holding": len(hold),
        "sold": len(sold),
        "exposure": round(sum(p["buy"] for p in hold), 2),
        "expected_profit": round(sum(p.get("profit") or 0 for p in hold), 2),
        "realized_profit": round(sum(p.get("realized") or 0 for p in sold), 2),
        "revenue": round(sum(p.get("sold_price") or 0 for p in sold), 2),
    }
