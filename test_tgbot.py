import os
import tempfile
import unittest

os.environ["STATE_DIR"] = tempfile.mkdtemp()
os.environ.pop("PORTALS_AUTH", None)
os.environ.pop("ALLOWED_USERS", None)

import sniper  # noqa: E402
import tgbot  # noqa: E402

URL = "https://x.up.railway.app"


class FakeBot:
    def __init__(self):
        self.calls = []

    def api(self, method, payload=None, timeout=15):
        self.calls.append((method, payload or {}))
        return {"ok": True}

    def send(self, chat_id, text, button_url=""):
        self.calls.append(("send", {"chat_id": str(chat_id), "text": text, "button": button_url}))

    def menu_button(self, chat_id, url):
        self.calls.append(("menu", {"chat_id": str(chat_id)}))

    def sent_to(self, uid):
        return [p for m, p in self.calls if m in ("send", "sendMessage") and str(p.get("chat_id")) == uid]


def msg(uid, text="/start", name="Никита", username="nik"):
    return {"chat": {"id": uid, "type": "private"}, "text": text,
            "from": {"id": uid, "first_name": name, "username": username}}


def press(uid, data):
    return {"id": "cq1", "data": data, "from": {"id": uid},
            "message": {"message_id": 5, "chat": {"id": uid}, "text": "🔔 Запрос доступа"}}


class T(unittest.TestCase):
    def setUp(self):
        sniper.STATE_DIR = sniper.Path(tempfile.mkdtemp())
        sniper.USERS_DIR = sniper.STATE_DIR / "users"
        cfg = {"telegram": {"bot_token": "", "chat_id": "42"}, "strategy": {}}
        self.reg = sniper.Registry(cfg)
        self.bot = FakeBot()

    def test_owner_start_greets_with_panel(self):
        tgbot.handle(self.bot, msg(42), self.reg, URL)
        out = self.bot.sent_to("42")[0]
        self.assertIn("Привет, Никита!", out["text"])
        self.assertEqual(out["button"], URL + "/")

    def test_stranger_request_goes_to_owner_with_buttons(self):
        tgbot.handle(self.bot, msg(7, name="Саша"), self.reg, URL)
        self.assertIn("Запрос на доступ отправлен", self.bot.sent_to("7")[0]["text"])
        req = self.bot.sent_to("42")[0]
        self.assertIn("Саша", req["text"])
        btns = req["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([b["callback_data"] for b in btns], ["ok:7", "no:7"])
        self.assertNotIn(("menu", {"chat_id": "7"}), self.bot.calls)  # no panel yet
        tgbot.handle(self.bot, msg(7), self.reg, URL)
        self.assertIn("уже у владельца", self.bot.sent_to("7")[-1]["text"])
        self.assertEqual(len(self.bot.sent_to("42")), 1)  # owner not spammed

    def test_only_owner_can_press(self):
        tgbot.handle(self.bot, msg(7), self.reg, URL)
        tgbot.handle_callback(self.bot, press(7, "ok:7"), self.reg, URL)
        self.assertIsNone(self.reg.get(7))

    def test_approve(self):
        tgbot.handle(self.bot, msg(7, name="Саша"), self.reg, URL)
        tgbot.handle_callback(self.bot, press(42, "ok:7"), self.reg, URL)
        self.assertIsNotNone(self.reg.get(7))
        welcome = self.bot.sent_to("7")[-1]
        self.assertIn("открыл вам доступ", welcome["text"])
        self.assertIn("Привет, Саша!", welcome["text"])
        self.assertEqual(welcome["button"], URL + "/")
        edited = [p for m, p in self.bot.calls if m == "editMessageText"][0]
        self.assertIn("получил доступ", edited["text"])
        # survives a restart
        reg2 = sniper.Registry({"telegram": {"chat_id": "42"}, "strategy": {}})
        self.assertIsNotNone(reg2.get(7))
        # second press on the same request does nothing harmful
        tgbot.handle_callback(self.bot, press(42, "ok:7"), self.reg, URL)

    def test_deny_and_cooldown(self):
        tgbot.handle(self.bot, msg(7), self.reg, URL)
        tgbot.handle_callback(self.bot, press(42, "no:7"), self.reg, URL)
        self.assertIsNone(self.reg.get(7))
        self.assertIn("отклонил", self.bot.sent_to("7")[-1]["text"])
        n_owner = len(self.bot.sent_to("42"))
        tgbot.handle(self.bot, msg(7), self.reg, URL)
        self.assertIn("закрыт", self.bot.sent_to("7")[-1]["text"])
        self.assertEqual(len(self.bot.sent_to("42")), n_owner)
        self.reg.access["denied"]["7"] -= 25 * 3600  # a day later they may ask again
        tgbot.handle(self.bot, msg(7), self.reg, URL)
        self.assertEqual(len(self.bot.sent_to("42")), n_owner + 1)

    def test_users_list_and_remove(self):
        tgbot.handle(self.bot, msg(7, name="Саша"), self.reg, URL)
        tgbot.handle_callback(self.bot, press(42, "ok:7"), self.reg, URL)
        sn7 = self.reg.get(7)
        tgbot.handle(self.bot, msg(42, "/users"), self.reg, URL)
        lst = [p for m, p in self.bot.calls if m == "sendMessage" and "Пользователи" in p.get("text", "")][0]
        self.assertIn("Саша", lst["text"])
        self.assertEqual(lst["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "rm:7")
        tgbot.handle_callback(self.bot, press(42, "rm:7"), self.reg, URL)
        self.assertIsNone(self.reg.get(7))
        self.assertTrue(sn7.stopped)
        self.assertTrue((sniper.USERS_DIR / "7").exists())  # data kept
        tgbot.handle_callback(self.bot, press(42, "rm:42"), self.reg, URL)  # owner can't be removed
        self.assertIsNotNone(self.reg.get(42))

    def test_users_command_only_for_owner(self):
        tgbot.handle(self.bot, msg(7), self.reg, URL)
        tgbot.handle_callback(self.bot, press(42, "ok:7"), self.reg, URL)
        tgbot.handle(self.bot, msg(7, "/users"), self.reg, URL)
        self.assertNotIn("Пользователи", self.bot.sent_to("7")[-1]["text"])

    def test_groups_ignored(self):
        m = msg(9); m["chat"]["type"] = "group"
        tgbot.handle(self.bot, m, self.reg, URL)
        self.assertEqual(self.bot.calls, [])


if __name__ == "__main__":
    unittest.main()
