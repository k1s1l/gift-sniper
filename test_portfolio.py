import unittest

import portfolio as pf


def pos(i, buy=7.0, sell=9.9, dry=False, listed=True, name="Lol Pop", model="Neon", t=100):
    return {"id": str(i), "t": t, "price_t": t, "title": f"{name} #{i}", "name": name,
            "model": model, "buy": buy, "sell": sell, "profit": 2.0, "dry": dry,
            "status": "holding", "listed": listed, "miss": 0,
            "min_sell": pf.min_sell_price(buy, 0.05, 0.0)}


class Prices(unittest.TestCase):
    def test_break_even(self):
        self.assertEqual(pf.min_sell_price(7, 0.05, 0), 7.37)  # 7 / 0.95 = 7.368 → up
        self.assertLess(pf.min_sell_price(7, 0.05, 0.1), 7.37)

    def test_next_price_steps_down(self):
        self.assertEqual(pf.next_price(10, None, 7.37, 0.03, 0.01), 9.7)

    def test_next_price_follows_cheaper_market(self):
        self.assertEqual(pf.next_price(10, 9.0, 7.37, 0.03, 0.01), 8.91)

    def test_next_price_never_below_floor(self):
        self.assertEqual(pf.next_price(7.5, 6.0, 7.37, 0.03, 0.01), 7.37)

    def test_realized(self):
        self.assertAlmostEqual(pf.realized_profit(9.9, 7, 0.05), 2.405)


class LiveSync(unittest.TestCase):
    def test_sold_only_after_two_misses(self):
        ps = [pos(1), pos(2)]
        self.assertEqual(pf.apply_owned(ps, {"2"}, 0.05, 1000), [])
        self.assertTrue(pf.is_open(ps[0]))
        sold = pf.apply_owned(ps, {"2"}, 0.05, 1100)
        self.assertEqual([p["id"] for p in sold], ["1"])
        self.assertEqual(ps[0]["sold_price"], 9.9)
        self.assertAlmostEqual(ps[0]["realized"], 2.405)
        self.assertTrue(pf.is_open(ps[1]))

    def test_glitch_does_not_sell(self):
        ps = [pos(1)]
        pf.apply_owned(ps, set(), 0.05, 1000)   # one bad response
        pf.apply_owned(ps, {"1"}, 0.05, 1100)   # back again → counter reset
        pf.apply_owned(ps, set(), 0.05, 1200)
        self.assertTrue(pf.is_open(ps[0]))

    def test_unlisted_never_sold(self):
        ps = [pos(1, listed=False)]
        pf.apply_owned(ps, set(), 0.05, 1); pf.apply_owned(ps, set(), 0.05, 2)
        self.assertTrue(pf.is_open(ps[0]))

    def test_dry_ignored(self):
        ps = [pos(1, dry=True)]
        pf.apply_owned(ps, set(), 0.05, 1); pf.apply_owned(ps, set(), 0.05, 2)
        self.assertTrue(pf.is_open(ps[0]))


class DrySim(unittest.TestCase):
    def test_sale_at_or_above_ask_after_listing(self):
        ps = [pos(1, dry=True, sell=9.9, t=100)]
        self.assertEqual(pf.simulate_dry_sales(ps, [(9.5, 200), (9.9, 50)], "Lol Pop", "Neon", 0.05, 300), [])
        sold = pf.simulate_dry_sales(ps, [(10.2, 200)], "Lol Pop", "Neon", 0.05, 300)
        self.assertEqual(len(sold), 1)
        self.assertEqual(ps[0]["sold_price"], 9.9)  # we sell at our ask, not the buyer's price

    def test_each_sale_used_once(self):
        ps = [pos(1, dry=True), pos(2, dry=True)]
        sold = pf.simulate_dry_sales(ps, [(10, 200)], "Lol Pop", "Neon", 0.05, 300)
        self.assertEqual(len(sold), 1)

    def test_other_model_ignored(self):
        ps = [pos(1, dry=True)]
        self.assertEqual(pf.simulate_dry_sales(ps, [(10, 200)], "Lol Pop", "Gold", 0.05, 300), [])

    def test_parse_sale_formats(self):
        self.assertEqual(pf.parse_sale({"amount": "9.5", "created_at": "2026-12-01T10:00:00Z"})[0], 9.5)
        self.assertEqual(pf.parse_sale({"nft": {"price": "8"}, "created_at": 1764583200000})[1], 1764583200.0)
        self.assertIsNone(pf.parse_sale({"amount": "x"}))
        self.assertIsNone(pf.parse_sale("junk"))


class Summary(unittest.TestCase):
    def test_budget_freed_after_sale(self):
        ps = [pos(1, buy=7), pos(2, buy=5)]
        self.assertEqual(pf.summary(ps, False)["exposure"], 12)
        pf.mark_sold(ps[0], 9.9, 0.05, 1000)
        s = pf.summary(ps, False)
        self.assertEqual((s["exposure"], s["holding"], s["sold"]), (5, 1, 1))
        self.assertAlmostEqual(s["realized_profit"], 2.4, places=1)
        self.assertEqual(pf.summary(ps, True)["holding"], 0)


if __name__ == "__main__":
    unittest.main()
