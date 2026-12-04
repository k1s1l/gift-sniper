"""Telegram bot side: answers /start with a greeting and an «Открыть панель»
button, sets the menu button, and turns away users who are not allowed.

Uses long polling (getUpdates), so no webhook setup is needed. Run only one
copy of the service per bot token, otherwise Telegram returns 409 Conflict.
"""
from __future__ import annotations

import logging
import time

from curl_cffi import requests

log = logging.getLogger("tgbot")


class Bot:
    def __init__(self, token: str):
        self.token = token

    def api(self, method: str, payload: dict | None = None, timeout: float = 15):
        try:
            r = requests.post(f"https://api.telegram.org/bot{self.token}/{method}",
                              json=payload or {}, timeout=timeout)
            return r.json()
        except Exception as e:
            log.warning("telegram %s: %s", method, e)
            return None

    def send(self, chat_id, text: str, button_url: str = ""):
        payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if button_url:
            payload["reply_markup"] = {"inline_keyboard": [[
                {"text": "🎁 Открыть панель", "web_app": {"url": button_url}}]]}
        return self.api("sendMessage", payload)

    def menu_button(self, chat_id, url: str):
        return self.api("setChatMenuButton", {
            "chat_id": chat_id,
            "menu_button": {"type": "web_app", "text": "Панель", "web_app": {"url": url}}})


def greeting(first_name: str, sniper, has_panel: bool) -> str:
    name = (first_name or "").strip() or "друг"
    lines = [f"Привет, {name}! 👋", "",
             "Это Gift Sniper: бот ищет Telegram-подарки на Portals дешевле рынка, "
             "покупает их и перепродаёт. Всё работает автоматически на сервере."]
    if not sniper.auth_data or sniper.client is None:
        lines += ["", "С чего начать:",
                  "1. Откройте панель кнопкой ниже.",
                  "2. ⚙️ → «Ключ Portals» → вставьте свой ключ.",
                  "3. Бот начнёт в пробном режиме: ищет сделки, но ничего не покупает."]
    else:
        mode = "🧪 пробный" if sniper.dry_run else "💰 боевой"
        state = "на паузе" if sniper.paused else "работает"
        lines += ["", f"Сейчас бот {state}, режим: {mode}."]
    if not has_panel:
        lines += ["", "⚠️ Панель пока недоступна: владельцу нужно создать домен на Railway."]
    return "\n".join(lines)


def handle(bot: Bot, msg: dict, snipers: dict, url: str):
    chat = msg.get("chat") or {}
    user = msg.get("from") or {}
    if chat.get("type") != "private" or not user.get("id"):
        return
    uid = str(user["id"])
    text = (msg.get("text") or "").strip()
    panel = url + "/" if url else ""

    if uid not in snipers:
        bot.send(chat["id"], "🔒 Это приватный бот.\n\nЧтобы получить доступ, отправьте владельцу "
                             f"ваш Telegram ID: {uid}")
        if text.startswith("/start"):
            owner = next(iter(snipers))
            who = user.get("first_name", "") + (f" (@{user['username']})" if user.get("username") else "")
            bot.send(owner, f"🔔 {who} нажал /start, но у него нет доступа.\n"
                            f"Чтобы пустить его, добавьте {uid} в ALLOWED_USERS на Railway.")
        return

    sniper = snipers[uid]
    if panel:
        bot.menu_button(chat["id"], panel)
    if text.startswith("/start"):
        bot.send(chat["id"], greeting(user.get("first_name", ""), sniper, bool(panel)), panel)
    else:
        bot.send(chat["id"], "Управление ботом в панели 👇" if panel else
                 "Панель пока недоступна: нужен домен на Railway.", panel)


def poll(snipers: dict, token: str, url: str):
    if not token:
        log.warning("TG_BOT_TOKEN не задан: бот не отвечает на /start")
        return
    bot = Bot(token)
    bot.api("deleteWebhook")
    if url:  # menu button for everyone who already opened the bot
        for uid in snipers:
            if uid != "local":
                bot.menu_button(uid, url + "/")
    offset, conflicts = 0, 0
    log.info("бот слушает сообщения (/start)")
    while True:
        r = bot.api("getUpdates", {"offset": offset, "timeout": 25,
                                   "allowed_updates": ["message"]}, timeout=40)
        if not r or not r.get("ok"):
            if r and r.get("error_code") == 409:
                conflicts += 1
                if conflicts in (1, 30):
                    log.error("Telegram 409: этим токеном уже пользуется другая копия бота. "
                              "Оставьте одну реплику сервиса на Railway.")
            time.sleep(5)
            continue
        conflicts = 0
        for upd in r.get("result", []):
            offset = upd["update_id"] + 1
            if "message" in upd:
                try:
                    handle(bot, upd["message"], snipers, url)
                except Exception as e:
                    log.error("ошибка обработки сообщения: %s", e)
