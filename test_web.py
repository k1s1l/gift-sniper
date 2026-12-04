import hashlib
import hmac
import json
import unittest
from urllib.parse import urlencode

from web import verify_init_data

TOKEN = "123456:TEST"


def make_init(user_id, auth_date=1_000_000, token=TOKEN, extra=None):
    data = {"auth_date": str(auth_date), "query_id": "AAA",
            "user": json.dumps({"id": user_id, "first_name": "Test"}), **(extra or {})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    data["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(data)


class T(unittest.TestCase):
    def test_owner_ok(self):
        u = verify_init_data(make_init(42), TOKEN, "42", now=1_000_100)
        self.assertEqual(u["id"], 42)

    def test_other_user_rejected(self):
        self.assertIsNone(verify_init_data(make_init(7), TOKEN, "42", now=1_000_100))

    def test_wrong_token_rejected(self):
        self.assertIsNone(verify_init_data(make_init(42, token="999:X"), TOKEN, "42", now=1_000_100))

    def test_tampered_rejected(self):
        s = make_init(42).replace("Test", "Evil")
        self.assertIsNone(verify_init_data(s, TOKEN, "42", now=1_000_100))

    def test_expired_rejected(self):
        self.assertIsNone(verify_init_data(make_init(42), TOKEN, "42", now=1_000_000 + 2 * 86400))

    def test_signature_field_kept(self):
        u = verify_init_data(make_init(42, extra={"signature": "abc"}), TOKEN, "42", now=1_000_100)
        self.assertIsNotNone(u)

    def test_missing_config(self):
        self.assertIsNone(verify_init_data(make_init(42), "", "42"))
        self.assertIsNone(verify_init_data("", TOKEN, "42"))



class MultiUser(unittest.TestCase):
    def test_any_allowed_user(self):
        self.assertEqual(verify_init_data(make_init(7), TOKEN, {"42", "7"}, now=1_000_100)["id"], 7)
        self.assertIsNone(verify_init_data(make_init(8), TOKEN, {"42", "7"}, now=1_000_100))
        self.assertIsNone(verify_init_data(make_init(42), TOKEN, set(), now=1_000_100))


if __name__ == "__main__":
    unittest.main()
