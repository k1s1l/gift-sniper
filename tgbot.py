"""Telegram bot side: answers /start with a greeting and an «Открыть панель»
button, sets the menu button, and sends access requests from new people to
the owner with ✅/❌ buttons. The owner's /users lists everyone.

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


def who(user: dict) -> str:
    name = (user.get("first_name") or "").strip() or "Без имени"
    return name + (f" (@{user['username']})" if user.get("username") else "")


def handle(bot: Bot, msg: dict, reg, url: str):
    chat = msg.get("chat") or {}
    user = msg.get("from") or {}
    if chat.get("type") != "private" or not user.get("id"):
        return
    uid = str(user["id"])
    text = (msg.get("text") or "").strip()
    panel = url + "/" if url else ""
    sniper = reg.get(uid)

    if sniper is None:
        st = reg.request(uid, (user.get("first_name") or "").strip(), user.get("username") or "")
        if st == "new":
            bot.send(chat["id"], "🔒 Это приватный бот.\n\nЗапрос на доступ отправлен владельцу. "
                                 "Как только он одобрит, я пришлю сообщение.")
            bot.api("sendMessage", {
                "chat_id": reg.owner,
                "text": f"🔔 Запрос доступа\n\n{who(user)}\nID: {uid}\n\nПустить в бота?",
                "reply_markup": {"inline_keyboard": [[
                    {"text": "✅ Пустить", "callback_data": f"ok:{uid}"},
                    {"text": "❌ Отказать", "callback_data": f"no:{uid}"}]]}})
        elif st == "pending":
            bot.send(chat["id"], "⏳ Запрос уже у владельца, ждём ответа.")
        else:
            bot.send(chat["id"], "🔒 Доступ к боту закрыт.")
        return

    if panel:
        bot.menu_button(chat["id"], panel)
    if text.startswith("/users") and uid == reg.owner:
        return send_users(bot, reg, chat["id"])
    if text.startswith("/start"):
        bot.send(chat["id"], greeting(user.get("first_name", ""), sniper, bool(panel)), panel)
    else:
        bot.send(chat["id"], "Управление ботом в панели 👇" if panel else
                 "Панель пока недоступна: нужен домен на Railway.", panel)


def send_users(bot: Bot, reg, chat_id):
    rows, lines = [], ["👥 Пользователи бота:", ""]
    for u in reg.users():
        tag = "владелец" if u["owner"] else ("из ALLOWED_USERS" if u["fixed"] else "одобрен")
        key = "ключ есть" if u["has_key"] else "без ключа"
        mode = "пробный" if u["dry_run"] else "боевой"
        nick = f" @{u['username']}" if u["username"] else ""
        lines.append(f"• {u['name'] or 'Без имени'}{nick} — {tag}, {key}, {mode}")
        if not u["fixed"]:
            rows.append([{"text": f"❌ Убрать {u['name'] or u['id']}", "callback_data": f"rm:{u['id']}"}])
    pend = reg.access["pending"]
    if pend:
        lines += ["", "⏳ Ждут ответа:"]
        for uid, info in pend.items():
            lines.append(f"• {info.get('name') or 'Без имени'} (ID {uid})")
            rows.append([{"text": f"✅ {info.get('name') or uid}", "callback_data": f"ok:{uid}"},
                         {"text": "❌ Отказать", "callback_data": f"no:{uid}"}])
    payload = {"chat_id": chat_id, "text": "\n".join(lines)}
    if rows:
        payload["reply_markup"] = {"inline_keyboard": rows}
    bot.api("sendMessage", payload)


def handle_callback(bot: Bot, cq: dict, reg, url: str):
    data = cq.get("data") or ""
    presser = str((cq.get("from") or {}).get("id", ""))
    msg = cq.get("message") or {}
    if presser != reg.owner:
        return bot.api("answerCallbackQuery", {"callback_query_id": cq["id"],
                                               "text": "Это может только владелец"})
    action, _, uid = data.partition(":")
    note = ""
    if action == "ok":
        info = reg.access["pending"].get(uid) or reg.access["approved"].get(uid) or {}
        sn = reg.approve(uid)
        if sn is None:
            note = "Запрос уже обработан"
        else:
            name = info.get("name") or uid
            result = f"✅ {name} получил доступ"
            panel = url + "/" if url else ""
            if panel:
                bot.menu_button(uid, panel)
            bot.send(uid, "🎉 Владелец открыл вам доступ!\n\n" +
                     greeting(info.get("name", ""), sn, bool(panel)), panel)
    elif action == "no":
        info = reg.deny(uid)
        if info is None:
            note = "Запрос уже обработан"
        else:
            result = f"❌ {info.get('name') or uid}: отказано"
            bot.send(uid, "🔒 Владелец отклонил запрос на доступ.")
    elif action == "rm":
        sn = reg.get(uid)
        if reg.remove(uid):
            result = f"🗑 {(sn.name if sn else '') or uid} больше не имеет доступа (данные сохранены)"
            bot.send(uid, "🔒 Владелец закрыл вам доступ к боту.")
        else:
            note = "Этого пользователя нельзя убрать отсюда"
    else:
        note = "Неизвестная кнопка"
    bot.api("answerCallbackQuery", {"callback_query_id": cq["id"], "text": note or "Готово"})
    if not note and msg.get("message_id"):
        bot.api("editMessageText", {"chat_id": msg["chat"]["id"], "message_id": msg["message_id"],
                                    "text": (msg.get("text") or "") + "\n\n" + result})


def poll(reg, token: str, url: str):
    if not token:
        log.warning("TG_BOT_TOKEN не задан: бот не отвечает на /start")
        return
    bot = Bot(token)
    bot.api("deleteWebhook")
    if url:  # menu button for everyone who already has access
        for uid in list(reg.snipers):
            if uid != "local":
                bot.menu_button(uid, url + "/")
    offset, conflicts = 0, 0
    log.info("бот слушает сообщения (/start, /users)")
    while True:
        r = bot.api("getUpdates", {"offset": offset, "timeout": 25,
                                   "allowed_updates": ["message", "callback_query"]}, timeout=40)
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
            try:
                if "message" in upd:
                    handle(bot, upd["message"], reg, url)
                elif "callback_query" in upd:
                    handle_callback(bot, upd["callback_query"], reg, url)
            except Exception as e:
                log.error("ошибка обработки обновления: %s", e)
