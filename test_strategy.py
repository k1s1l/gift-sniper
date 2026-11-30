import unittest

from portals import Listing
from strategy import RiskState, Settings, evaluate


def L(i, price):
    return Listing(id=str(i), name="Lol Pop", number=i, price=price, model="M",
                   backdrop="B", symbol="S", floor_price=None, raw={"price": str(price)})


class T(unittest.TestCase):
    def setUp(self):
        self.s = Settings()
        self.comps = [L(2, 10), L(3, 10.5), L(4, 11)]

    def test_buys_good_deal(self):
        d = evaluate(L(1, 7), self.comps + [L(1, 7)], self.s, RiskState(), 0)
        self.assertTrue(d.buy, d.reason)
        self.assertEqual(d.reference, 10)
        self.assertEqual(d.sell_price, 9.9)
        self.assertAlmostEqual(d.profit, 9.9 * 0.95 - 7, places=3)

    def test_small_discount(self):
        self.assertFalse(evaluate(L(1, 9.5), self.comps, self.s, RiskState(), 0).buy)

    def test_profit_eaten_by_fee(self):
        s = Settings(min_discount=0.05, min_profit_ton=0.5)
        self.assertFalse(evaluate(L(1, 9.0), self.comps, s, RiskState(), 0).buy)

    def test_illiquid(self):
        self.assertFalse(evaluate(L(1, 5), self.comps[:2], self.s, RiskState(), 0).buy)

    def test_budget(self):
        self.assertFalse(evaluate(L(1, 7), self.comps, self.s, RiskState(spent=55), 0).buy)

    def test_hourly_limit(self):
        r = RiskState(buy_times=[100, 200, 300])
        self.assertFalse(evaluate(L(1, 7), self.comps, self.s, r, 400).buy)
        self.assertTrue(evaluate(L(1, 7), self.comps, self.s, r, 4000).buy)

    def test_max_price(self):
        comps = [L(2, 40), L(3, 41), L(4, 42)]
        self.assertFalse(evaluate(L(1, 20), comps, self.s, RiskState(), 0).buy)

    def test_api_parsing(self):
        raw = {"id": "x", "name": "Lol Pop", "external_collection_number": 5, "price": "3.2",
               "floor_price": "3", "attributes": [{"type": "model", "value": "Neon"},
                                                  {"type": "backdrop", "value": "Black"}]}
        l = Listing.from_api(raw)
        self.assertEqual((l.price, l.model, l.symbol), (3.2, "Neon", None))
        self.assertEqual(l.url(), "https://t.me/nft/LolPop-5")


if __name__ == "__main__":
    unittest.main()
