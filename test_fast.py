import os
import tempfile
import time
import unittest

os.environ["STATE_DIR"] = tempfile.mkdtemp()
os.environ["PORTALS_MIN_INTERVAL"] = "0"

import sniper  # noqa: E402
from portals import Listing  # noqa: E402


def lot(i, price, model="M"):
    return Listing.from_api({"id": i, "name": "Lol Pop", "external_collection_number": 1,
                             "price": str(price), "attributes": [{"type": "model", "value": model}]})


class FakeClient:
    def __init__(self):
        self.latest, self.calls = [], []

    def search(self, collections=None, model=None, sort="latest", **kw):
        self.calls.append(sort)
        if sort == "latest":
            return self.latest
        return [lot("c1", 10, model), lot("c2", 10.2, model), lot("c3", 10.5, model)]

    def buy(self, lst):
        self.calls.append("BUY")

    def list_for_sale(self, *a):
        self.calls.append("LIST")


class Fast(unittest.TestCase):
    def setUp(self):
        cfg = {"telegram": {}, "strategy": {}, "dry_run": False}
        self.sn = sniper.Sniper(cfg, "1", sniper.Path(tempfile.mkdtemp()), static_auth="")
        self.c = self.sn.client = FakeClient()

    def scan(self, lot_):
        self.c.latest, self.c.calls = [lot_], []
        self.sn.scan()
        return self.c.calls

    def test_fast_buys_from_fresh_cache_without_second_lookup(self):
        self.sn.fast = True
        self.assertEqual(self.scan(lot("a", 8)), ["latest", "price_asc", "BUY", "LIST"])
        self.assertEqual(self.scan(lot("b", 7.9)), ["latest", "BUY", "LIST"])

    def test_old_cache_rechecked_before_real_buy(self):
        self.scan(lot("a", 8))
        key = ("Lol Pop", "M")
        self.sn.comps_cache[key] = (time.time() - 60, self.sn.comps_cache[key][1])
        self.assertEqual(self.scan(lot("d", 7.8)), ["latest", "price_asc", "BUY", "LIST"])

    def test_warm_up_refreshes_stale_prices(self):
        self.sn.fast = True
        self.scan(lot("a", 8))
        key = ("Lol Pop", "M")
        self.sn.comps_cache[key] = (time.time() - 200, [])
        self.sn.warm_prices(time.monotonic() + 3)
        self.assertLess(time.time() - self.sn.comps_cache[key][0], 2)

    def test_fast_setting_saved(self):
        self.sn.set_fast(True)
        again = sniper.Sniper({"telegram": {}, "strategy": {}}, "1", self.sn.dir, static_auth="")
        self.assertTrue(again.fast)
        self.assertTrue(again.snapshot()["fast"])


if __name__ == "__main__":
    unittest.main()
