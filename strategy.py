"""Deal evaluation: pure logic, no network. Covered by test_strategy.py."""
from __future__ import annotations

from dataclasses import dataclass, field

from portals import Listing


@dataclass
class Settings:
    min_discount: float = 0.15        # buy only if ≥15% below reference price
    min_profit_ton: float = 0.5       # and expected net profit ≥ 0.5 TON
    sell_fee: float = 0.05            # marketplace fee taken from the seller
    undercut: float = 0.01            # relist 1% below the reference price
    min_comparables: int = 3          # other listings needed to trust the price
    reference_rank: int = 1           # 1 = cheapest other listing, 2 = 2nd cheapest…
    match_by: str = "model"           # "model" or "collection"
    max_price_per_gift: float = 15.0
    budget_ton: float = 60.0
    max_buys_per_hour: int = 3
    min_price: float = 0.0
    # selling / repricing
    reprice_after_hours: float = 12.0  # lower the ask if not sold within this time
    reprice_step: float = 0.03         # by 3% each time
    max_loss: float = 0.0              # 0 = never sell below break-even; 0.1 = accept −10%


@dataclass
class Decision:
    buy: bool
    reason: str
    reference: float | None = None
    sell_price: float | None = None
    profit: float | None = None
    discount: float | None = None


@dataclass
class RiskState:
    spent: float = 0.0
    buy_times: list[float] = field(default_factory=list)

    def buys_last_hour(self, now: float) -> int:
        return sum(1 for t in self.buy_times if now - t < 3600)


def evaluate(listing: Listing, comparables: list[Listing], s: Settings,
             risk: RiskState, now: float) -> Decision:
    p = listing.price
    if p < s.min_price:
        return Decision(False, f"цена {p} ниже min_price")
    if p > s.max_price_per_gift:
        return Decision(False, f"цена {p} > max_price_per_gift")

    others = sorted((c for c in comparables if c.id != listing.id), key=lambda c: c.price)
    if len(others) < s.min_comparables:
        return Decision(False, f"мало похожих лотов ({len(others)}), цена ненадёжна")

    reference = others[s.reference_rank - 1].price
    discount = 1 - p / reference
    sell_price = round(reference * (1 - s.undercut), 2)
    profit = round(sell_price * (1 - s.sell_fee) - p, 3)
    d = Decision(False, "", reference, sell_price, profit, round(discount, 3))

    if discount < s.min_discount:
        d.reason = (f"дороже рынка на {-discount:.0%}" if discount < 0 else
                    f"скидка {discount:.0%}, нужно от {s.min_discount:.0%}")
    elif profit < s.min_profit_ton:
        d.reason = f"прибыль {profit} < {s.min_profit_ton} TON"
    elif risk.spent + p > s.budget_ton:
        d.reason = f"не хватает бюджета: в подарках {risk.spent:.2f}, лимит {s.budget_ton}"
    elif risk.buys_last_hour(now) >= s.max_buys_per_hour:
        d.reason = "лимит покупок в час"
    else:
        d.buy = True
        d.reason = f"скидка {discount:.0%}, ожидаемая прибыль {profit} TON"
    return d
