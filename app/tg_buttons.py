"""Telegram bot (TG_BOT_TOKEN): presses of «Ответила» under «client needs the master» messages arrive here."""
import hashlib
import logging
import time

from . import config, db, meta_api

log = logging.getLogger(__name__)
WEBHOOK_PATH = "/telegram/buttons"


def secret() -> str:
    """Telegram repeats it in X-Telegram-Bot-Api-Secret-Token: only Telegram can press mom's buttons."""
    return hashlib.sha256(f"lokon:{config.TG_BOT_TOKEN}".encode()).hexdigest()[:48]


def allowed_chat(chat_id) -> bool:
    return str(chat_id) in set(config.TG_CHAT_IDS) | set(config.TG_LEADS_CHAT_IDS) | set(config.TG_ADMIN_CHAT_IDS)


async def set_webhook() -> None:
    if not (config.TG_BOT_TOKEN and config.PUBLIC_URL):
        log.warning("Mom's Telegram buttons off: no TG_BOT_TOKEN or PUBLIC_URL")
        return
    r = await meta_api.tg_call("setWebhook", {
        "url": config.PUBLIC_URL + WEBHOOK_PATH, "secret_token": secret(),
        "allowed_updates": ["callback_query", "message"]})
    log.info("Mom's Telegram webhook: %s", "set" if r and r.get("ok") else "FAILED")
    base = [{"command": "start", "description": "Начать / показать кнопки"},
            {"command": "help", "description": "Помощь"}]
    await meta_api.tg_call("setMyCommands", {"commands": base})
    for cid in config.TG_ADMIN_CHAT_IDS:
        await meta_api.tg_call("setMyCommands", {"scope": {"type": "chat", "chat_id": cid}, "commands": base + [
            {"command": "facts", "description": "Что бот выучил"},
            {"command": "new", "description": "Новые предложения"}]})


BTN_FACTS, BTN_NEW, BTN_HELP = "📚 Знания", "🆕 Новые", "❓ Помощь"
BUTTON_COMMANDS = {BTN_FACTS.lower(): "/знания", BTN_NEW.lower(): "/новые", BTN_HELP.lower(): "/help"}


def keyboard(chat_id) -> dict:
    rows = [[{"text": BTN_FACTS}, {"text": BTN_NEW}], [{"text": BTN_HELP}]] if is_admin(chat_id) \
        else [[{"text": BTN_HELP}]]
    return {"keyboard": rows, "resize_keyboard": True, "is_persistent": True}


def is_admin(chat_id) -> bool:
    """Vadim: approves what the bot learns."""
    return str(chat_id) in set(config.TG_ADMIN_CHAT_IDS)


def fact_buttons(fact_id: int) -> dict:
    return {"inline_keyboard": [[{"text": "✅ Добавить", "callback_data": f"fact_ok:{fact_id}"},
                                 {"text": "❌ Не надо", "callback_data": f"fact_no:{fact_id}"}]]}


async def send_pending_facts(chat_ids: list[str] | None = None) -> int:
    """New proposals from the nightly review -> Vadim, one message per proposal with buttons."""
    targets = chat_ids or config.TG_ADMIN_CHAT_IDS
    if not (config.TG_BOT_TOKEN and targets):
        return 0
    report = db.get_kv("learning:report")
    if report and report != db.get_kv("learning:report_sent"):
        for cid in targets:
            await _send(cid, report[:3500])
        db.set_kv("learning:report_sent", report)
    n = 0
    for fid, text, evidence in db.unsent_pending_facts():
        body = f"💡 Предложение №{fid} — чему научить бота:\n{text}"
        if evidence:
            body += f"\n\nОткуда: {evidence}"
        for cid in targets:
            await meta_api.tg_call("sendMessage", {"chat_id": cid, "text": body, "reply_markup": fact_buttons(fid),
                                                   "disable_web_page_preview": True})
        db.mark_fact_notified(fid)
        n += 1
    return n


async def _send(chat_id, text: str, markup: dict | None = None) -> None:
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if markup:
        payload["reply_markup"] = markup
    await meta_api.tg_call("sendMessage", payload)


async def _list_facts(chat_id) -> None:
    active = db.facts("active")
    if not active:
        await _send(chat_id, "Бот пока ничего не выучил. Предложения приходят каждый вечер после разбора переписок.")
        return
    await _send(chat_id, f"📚 Бот выучил ({len(active)} из 50). Нажмите на номер, чтобы удалить пункт:\n\n"
                + "\n".join(f"{fid}. {t}" for fid, t in active),
                {"inline_keyboard": [[{"text": f"🗑 {fid}", "callback_data": f"fact_del:{fid}"}
                                      for fid, _ in active[i:i + 5]] for i in range(0, len(active), 5)]})


async def _handle_fact_button(cq: dict, action: str, arg: str, chat_id, m: dict) -> None:
    fid = int(arg) if arg.isdigit() else 0
    if action == "fact_ok":
        if len(db.facts("active")) >= 50:
            toast, status = "Уже 50 пунктов — сначала удалите старые (/знания)", None
        else:
            text = db.set_fact_status(fid, "active")
            toast, status = ("Добавлено 👍", "✅ Добавлено: бот учитывает это со следующего сообщения") if text \
                else ("Не найдено", None)
    elif action == "fact_no":
        db.set_fact_status(fid, "rejected")
        toast, status = "Понял, не добавляю", "❌ Не добавлено"
    else:  # fact_del
        text = db.set_fact_status(fid, "deleted")
        toast, status = (f"Удалено: {text[:60]}" if text else "Не найдено"), None
    await meta_api.tg_call("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": toast})
    if status:
        await meta_api.tg_call("editMessageText", {
            "chat_id": chat_id, "message_id": m.get("message_id"),
            "text": f"{m.get('text', '')}\n\n{status}", "disable_web_page_preview": True})
    elif action == "fact_del":
        await _list_facts(chat_id)


MOM_HELP = ("Сюда приходят клиентки из Instagram, которым нужен ваш ответ, и заявки с рекламы.\n"
            "Ответили клиентке — нажмите «✅ Ответила» под сообщением, и напоминаний больше не будет.")
HELP = ("Команды:\n/знания — что бот выучил (можно удалить)\n/новые — предложения, которые ждут вашего ответа")


async def handle_update(upd: dict) -> None:
    if msg := upd.get("message"):
        chat_id = msg.get("chat", {}).get("id")
        text = (msg.get("text") or "").strip().lower()
        text = BUTTON_COMMANDS.get(text, text)
        if text.startswith("/start"):
            await _send(chat_id, "Здравствуйте! Сюда будут приходить заявки с рекламы и клиентки из Instagram, которым "
                                 f"нужен ваш ответ.\n\nВаш номер чата: {chat_id}"
                                 + (f"\n\n{HELP}" if is_admin(chat_id) else ""), keyboard(chat_id))
        elif is_admin(chat_id) and text.startswith(("/знания", "/facts")):
            await _list_facts(chat_id)
        elif is_admin(chat_id) and text.startswith(("/новые", "/new")):
            pending = db.facts("pending")
            if not pending:
                await _send(chat_id, "Новых предложений нет ✅")
            for fid, t in pending[:10]:
                await _send(chat_id, f"💡 Предложение №{fid}:\n{t}", fact_buttons(fid))
        elif text.startswith(("/help", "/помощь")):
            await _send(chat_id, HELP if is_admin(chat_id) else MOM_HELP, keyboard(chat_id))
        return

    cq = upd.get("callback_query")
    if not cq:
        return
    action, _, client_id = (cq.get("data") or "").partition(":")
    m = cq.get("message") or {}
    chat_id = m.get("chat", {}).get("id")
    if action in ("fact_ok", "fact_no", "fact_del") and is_admin(chat_id):
        await _handle_fact_button(cq, action, client_id, chat_id, m)
        return
    if not allowed_chat(chat_id) or action != "done" or not client_id:
        await meta_api.tg_call("answerCallbackQuery", {"callback_query_id": cq.get("id")})
        return

    db.set_kv(f"handoff_closed:{client_id}", str(time.time()))  # no more reminders
    await meta_api.tg_call("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": "Отлично 👍"})
    await meta_api.tg_call("editMessageText", {
        "chat_id": chat_id, "message_id": m.get("message_id"),
        "text": f"{m.get('text', '')}\n\n✅ Отмечено: ответила", "disable_web_page_preview": True})
