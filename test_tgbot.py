import unittest
from types import SimpleNamespace

import tgbot


class FakeBot:
    def __init__(self):
        self.sent, self.menus = [], []

    def send(self, chat_id, text, button_url=""):
        self.sent.append((str(chat_id), text, button_url))

    def menu_button(self, chat_id, url):
        self.menus.append(str(chat_id))


def sn(key=True):
    return SimpleNamespace(auth_data="tma x" if key else "", client=object() if key else None,
                           dry_run=True, paused=False)


def msg(uid, text="/start", name="Никита", username="nik"):
    return {"chat": {"id": uid, "type": "private"}, "text": text,
            "from": {"id": uid, "first_name": name, "username": username}}


class T(unittest.TestCase):
    def setUp(self):
        self.bot = FakeBot()
        self.snipers = {"42": sn(), "7": sn(key=False)}

    def test_start_greets_by_name_with_panel_button(self):
        tgbot.handle(self.bot, msg(42), self.snipers, "https://x.up.railway.app")
        chat, text, btn = self.bot.sent[0]
        self.assertEqual(chat, "42")
        self.assertIn("Привет, Никита!", text)
        self.assertEqual(btn, "https://x.up.railway.app/")
        self.assertEqual(self.bot.menus, ["42"])

    def test_friend_without_key_gets_instructions(self):
        tgbot.handle(self.bot, msg(7, name="Саша"), self.snipers, "https://x")
        self.assertIn("Привет, Саша!", self.bot.sent[0][1])
        self.assertIn("Ключ Portals", self.bot.sent[0][1])

    def test_stranger_refused_and_owner_told(self):
        tgbot.handle(self.bot, msg(99, name="Вася"), self.snipers, "https://x")
        (c1, t1, b1), (c2, t2, _) = self.bot.sent
        self.assertEqual((c1, b1), ("99", ""))  # no panel button for strangers
        self.assertIn("99", t1)
        self.assertEqual(c2, "42")  # owner = first allowed user
        self.assertIn("ALLOWED_USERS", t2)
        self.assertEqual(self.bot.menus, [])

    def test_groups_ignored(self):
        m = msg(42); m["chat"]["type"] = "group"
        tgbot.handle(self.bot, m, self.snipers, "https://x")
        self.assertEqual(self.bot.sent, [])


if __name__ == "__main__":
    unittest.main()
