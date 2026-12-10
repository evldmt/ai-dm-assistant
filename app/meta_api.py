import hashlib
import hmac
import logging
import re
import time
from dataclasses import dataclass, field

import httpx

from . import config, db

log = logging.getLogger(__name__)
IG_TEXT_LIMIT = 1000


def _http(**kw) -> httpx.AsyncClient:
    """Single place to create HTTP clients (tests swap it for a mock transport)."""
    return httpx.AsyncClient(**kw)


@dataclass
class IncomingEvent:
    kind: str            # "client" (message from customer) | "manual" (echo: sent from the studio account)
    client_id: str       # always the customer's IGSID
    text: str | None
    mid: str | None
    shares: list[dict] = field(default_factory=list)  # shared posts/reels: {"caption", "media_id"}, resolved later
    att_types: list[str] = field(default_factory=list)  # attachment types of a studio echo


SHARE_TYPES = {"ig_post", "share", "ig_reel", "reel"}
ATTACHMENT_LABELS = {"image": "[фото]", "video": "[видео]", "audio": "[голосовое сообщение]", "file": "[файл]"}
CAPTION_LIMIT = 400


def _label(typ: str | None) -> str:
    if typ in SHARE_TYPES:
        return "[публикация]"
    return ATTACHMENT_LABELS.get(typ or "", "[вложение]")


def parse_webhook(data: dict) -> list[IncomingEvent]:
    """Normalises Meta payload. Echoes (is_echo or sender == our account) become kind='manual'."""
    events: list[IncomingEvent] = []
    if data.get("object") != "instagram":
        return events
    for entry in data.get("entry", []):
        own_id = entry.get("id")
        for ev in entry.get("messaging", []):
            msg = ev.get("message")
            if not msg or msg.get("is_deleted") or msg.get("is_unsupported"):
                continue
            sender = ev.get("sender", {}).get("id")
            recipient = ev.get("recipient", {}).get("id")
            if msg.get("is_echo") or (own_id and sender == own_id):
                types = [a.get("type") for a in msg.get("attachments") or []]
                text = msg.get("text") or (" ".join(_label(t) for t in types) if types else None)
                events.append(IncomingEvent("manual", recipient, text, msg.get("mid"), att_types=types))
                continue
            text, shares = describe_client_message(msg, ev)
            if sender and (text or shares):
                events.append(IncomingEvent("client", sender, text, msg.get("mid"), shares))
    return events


def clean_caption(caption: str | None) -> str:
    """Drops hashtags and extra whitespace, keeps the descriptive part of a caption."""
    if not caption:
        return ""
    caption = re.sub(r"#\S+", "", caption)
    caption = re.sub(r"\s+", " ", caption).strip()
    return caption[:CAPTION_LIMIT]


def post_context(caption: str, own: bool | None = True) -> str:
    """own=True: the studio's post; False: someone else's; None: could not tell."""
    if own:
        return f"[Клиентка переслала пост студии. Подпись поста: «{caption}»]" if caption else \
            "[Клиентка переслала пост студии без подписи]"
    if own is False:
        return f"[Клиентка переслала чужую публикацию, не студии. Подпись: «{caption}»]" if caption else \
            "[Клиентка переслала чужую публикацию, не студии]"
    return f"[Клиентка переслала публикацию. Подпись: «{caption}»]" if caption else \
        "[Клиентка переслала публикацию без подписи]"


def describe_client_message(msg: dict, ev: dict) -> tuple[str | None, list[dict]]:
    """Turns text + non-share attachments + ad referral into one text for the LLM.
    Shared posts/reels are returned separately ({"caption", "media_id"}): whose post it is gets checked
    against the Graph API later (describe_shares), so a forwarded meme is not called «пост студии»."""
    parts: list[str] = []
    shares: list[dict] = []
    referral = msg.get("referral") or ev.get("referral") or {}
    ads = referral.get("ads_context_data") or {}
    if ads.get("ad_title"):
        parts.append(f"[Клиентка пришла с рекламы. Текст рекламы: «{clean_caption(ads['ad_title'])}»]")
    if (msg.get("reply_to") or {}).get("story"):
        parts.append("[ответ на историю студии]")
    for att in msg.get("attachments") or []:
        typ = att.get("type")
        payload = att.get("payload") or {}
        if typ in SHARE_TYPES:
            mid = payload.get("ig_post_media_id") or payload.get("reel_video_id") or payload.get("id")
            shares.append({"caption": clean_caption(payload.get("title")), "media_id": str(mid) if mid else None})
        elif typ == "story_mention":
            parts.append("[клиентка отметила студию в своей истории]")
        else:
            parts.append(ATTACHMENT_LABELS.get(typ or "", "[вложение]"))
    if msg.get("text"):
        parts.append(msg["text"])
    return ("\n".join(parts) or None), shares


_PRICE_RE = re.compile(r"\d[\d\s.,]{2,}\d\s*(?:сум|сўм|so'm|som|uzs)", re.I)


def looks_like_automation(text: str | None) -> bool:
    """Instagram's comment -> DM automation (RU/UZ/EN) sends a 💛 price list; mom writes short messages."""
    if not text:
        return False
    low = text.lower()
    if "💛" in text or "спасибо за интерес" in low or "thank you for your interest" in low or "qiziqish" in low:
        return True
    bullets = sum(1 for line in text.splitlines() if line.strip().startswith("•"))
    return bullets >= 3 or len(_PRICE_RE.findall(text)) >= 3 or is_ad_greeting(text)


# Greetings of the click-to-Direct ad templates (Ads Manager -> "Переписки"). If Meta echoes one into the
# chat, it is automation, not mom: keep it as context and don't pause. Keep in sync with AD_TEMPLATE.md.
AD_GREETINGS = (
    "здравствуйте! чем мы можем вам помочь",
    "здравствуйте! афролоконы ариэль — от 1 300 000",
    "здравствуйте! детские косички, работа + материал",
    "здравствуйте! assalomu alaykum!",
    # Re-engagement broadcast (29.10): sent by hand from the studio account, but the bot must keep
    # answering the replies (otherwise the echo would pause it for 12 h as "mom wrote").
    "здравствуйте! вы спрашивали про афролоконы ариэль",
    "assalomu alaykum! ariel afrolokonlari haqida so",
    # «Sorry we didn't answer» broadcast to unanswered chats (29.10), three variants per language
    "здравствуйте! извините, что не ответили",
    "здравствуйте! простите, ваше сообщение осталось без ответа",
    "здравствуйте! извините за задержку с ответом",
    "assalomu alaykum! xabaringizga javob bermaganimiz",
    "assalomu alaykum! kechikib javob berayotganimiz",
    "assalomu alaykum! ariel afrolokonlari narxi",
    "здравствуйте! 😊 хотите узнать, какая длина",
    "assalomu alaykum! xabaringiz javobsiz qolgani",
)


def is_ad_greeting(text: str | None) -> bool:
    low = " ".join((text or "").lower().split())
    return any(low.startswith(g) for g in AD_GREETINGS)


# ---------- access token ----------
_token_cache: dict = {"value": None, "at": 0.0}


def _env_fingerprint() -> str:
    return hashlib.sha256(config.IG_ACCESS_TOKEN.encode()).hexdigest()[:16]


def access_token() -> str:
    """Refreshed token from the DB; the env token if nothing was refreshed yet or env was changed by hand."""
    now = time.time()
    if _token_cache["value"] and now - _token_cache["at"] < 600:
        return _token_cache["value"]
    token = config.IG_ACCESS_TOKEN
    try:
        stored = db.get_kv("ig_token")
        if stored and db.get_kv("ig_token_env") == _env_fingerprint():
            token = stored
    except Exception:
        log.exception("Token lookup failed, using env token")
    _token_cache.update(value=token, at=now)
    return token


def _drop_refreshed_token() -> None:
    db.set_kv("ig_token", "")
    _token_cache.update(value=None, at=0.0)


async def refresh_access_token() -> int | None:
    """Extends the long-lived token by ~60 days. Returns days of validity, or None on failure."""
    base = re.sub(r"/v\d+(\.\d+)?/?$", "", config.GRAPH_BASE)
    try:
        async with _http(timeout=15) as client:
            r = await client.get(f"{base}/refresh_access_token",
                                 params={"grant_type": "ig_refresh_token", "access_token": access_token()})
        if r.status_code >= 400:
            log.error("IG token refresh failed %s: %s", r.status_code, r.text[:300])
            return None
        data = r.json()
        new, expires_in = data.get("access_token"), float(data.get("expires_in") or 0)
        if not new:
            log.error("IG token refresh: no token in response")
            return None
        db.set_kv("ig_token", new)
        db.set_kv("ig_token_env", _env_fingerprint())
        db.set_kv("ig_token_refreshed_at", str(time.time()))
        db.set_kv("ig_token_expires_at", str(time.time() + expires_in))
        _token_cache.update(value=new, at=time.time())
        days = int(expires_in // 86400)
        log.info("IG token refreshed, valid ~%d days", days)
        return days
    except Exception as e:
        log.error("IG token refresh error: %s", type(e).__name__)
        return None


def token_days_left() -> int | None:
    try:
        exp = db.get_kv("ig_token_expires_at")
        return int((float(exp) - time.time()) // 86400) if exp else None
    except Exception:
        return None


def _auth() -> dict:
    return {"Authorization": f"Bearer {access_token()}"}


# ---------- Graph API ----------
# Captions of the studio's latest posts: a share whose payload has no media id is matched by caption
_own_captions: dict = {"at": 0.0, "keys": None}
OWN_CAPTIONS_TTL = 6 * 3600


def _caption_key(caption: str | None) -> str:
    return re.sub(r"\W+", "", (caption or "").lower())[:60]


async def media_info(media_id: str) -> tuple[bool | None, str]:
    """(own, caption) of a shared post. The studio token reads only the studio's own media: success = own,
    Meta's 'does not exist / no permission' error = someone else's, anything else = unknown (None)."""
    try:
        async with _http(timeout=10) as client:
            r = await client.get(f"{config.GRAPH_BASE}/{media_id}", params={"fields": "caption"}, headers=_auth())
        if r.status_code < 400:
            return True, clean_caption(r.json().get("caption"))
        code = ((r.json() if r.content else {}).get("error") or {}).get("code")
        log.info("Shared media %s is not the studio's (%s %s)", media_id, r.status_code, code)
        return (False if r.status_code in (400, 403, 404) and code in (10, 100, 200) else None), ""
    except Exception:
        log.exception("Shared media lookup error for %s", media_id)
        return None, ""


async def own_caption_keys() -> set[str] | None:
    if _own_captions["keys"] is not None and time.time() - _own_captions["at"] < OWN_CAPTIONS_TTL:
        return _own_captions["keys"]
    try:
        async with _http(timeout=10) as client:
            r = await client.get(f"{config.GRAPH_BASE}/me/media", params={"fields": "caption", "limit": 100},
                                 headers=_auth())
        if r.status_code >= 400:
            log.warning("Own media list failed %s: %s", r.status_code, r.text[:200])
            return None
        keys = {_caption_key(clean_caption(m.get("caption"))) for m in r.json().get("data", []) if m.get("caption")}
        _own_captions.update(at=time.time(), keys=keys - {""})
        return _own_captions["keys"]
    except Exception:
        log.exception("Own media list error")
        return None


async def describe_shares(shares: list[dict]) -> list[str]:
    lines = []
    for sh in shares:
        caption, own = sh.get("caption") or "", None
        if sh.get("media_id"):
            own, fetched = await media_info(sh["media_id"])
            caption = caption or fetched
        if own is None and caption:
            keys = await own_caption_keys()
            if keys is not None:
                own = _caption_key(caption) in keys
        lines.append(post_context(caption, own))
    return lines


async def enrich_text(text: str | None, shares: list[dict]) -> str | None:
    """Puts the shared posts (studio's or someone else's, with caption) in front of the client's text."""
    lines = await describe_shares(shares)
    return "\n".join(lines + ([text] if text else [])) or None


def _is_token_error(r: httpx.Response) -> bool:
    try:
        return r.status_code in (400, 401) and (r.json().get("error") or {}).get("code") == 190
    except Exception:
        return False


async def send_text(recipient_id: str, text: str) -> str | None:
    """Sends DM, returns Meta message_id (used to recognise our own echoes)."""
    payload = {"recipient": {"id": recipient_id}, "message": {"text": text[:IG_TEXT_LIMIT]}}
    for attempt in range(2):
        token = access_token()
        async with _http(timeout=15) as client:
            r = await client.post(f"{config.GRAPH_BASE}/me/messages", json=payload,
                                  headers={"Authorization": f"Bearer {token}"})
        if r.status_code < 400:
            return r.json().get("message_id")
        if attempt == 0 and _is_token_error(r) and token != config.IG_ACCESS_TOKEN:
            log.error("Refreshed IG token rejected, falling back to the env token")
            _drop_refreshed_token()
            continue
        log.error("Meta send failed %s: %s", r.status_code, r.text)
        r.raise_for_status()
    return None


async def fetch_username(igsid: str) -> str | None:
    try:
        async with _http(timeout=6) as client:
            r = await client.get(f"{config.GRAPH_BASE}/{igsid}", params={"fields": "username"}, headers=_auth())
        return r.json().get("username") if r.status_code < 400 else None
    except Exception:
        return None


# ---------- Telegram ----------
async def tg_call(method: str, payload: dict) -> dict | None:
    """One Telegram Bot API call; returns the parsed answer or None. The token is part of the URL
    (httpx request logging is off, see main.py)."""
    token = config.TG_BOT_TOKEN
    if not token:
        return None
    try:
        async with _http(timeout=10) as client:
            r = await client.post(f"https://api.telegram.org/bot{token}/{method}", json=payload)
        if r.status_code >= 400:
            log.error("Telegram %s failed %s: %s", method, r.status_code, r.text[:200])
            return None
        return r.json()
    except Exception as e:
        log.error("Telegram %s error: %s", method, type(e).__name__)
        return None


async def _tg_send(chat_ids: list[str], text: str, markup: dict | None = None) -> bool:
    if not (config.TG_BOT_TOKEN and chat_ids):
        return False
    ok = False
    for cid in chat_ids:
        payload = {"chat_id": cid, "text": text, "disable_web_page_preview": True}
        if markup:
            payload["reply_markup"] = markup
        if await tg_call("sendMessage", payload) is not None:
            ok = True
    return ok


def handoff_buttons(client_id: str) -> dict:
    return {"inline_keyboard": [[{"text": "✅ Ответила", "callback_data": f"done:{client_id}"}]]}


NOTIFY_TITLES = {
    "booking": "🟢 Клиентка хочет записаться",
    "handoff": "🔴 Клиентке нужен ответ мастера",
    "error": "🟠 Бот не смог ответить",
    "reminder": "⏰ Напоминание: клиентка всё ещё ждёт ответа",
}


async def notify_master(client_id: str, client_text: str, bot_reply: str = "", kind: str = "handoff",
                        summary: str | None = None) -> None:
    """Telegram message to mom: a client needs her personally. No-op if not configured."""
    if not (config.TG_BOT_TOKEN and config.TG_CHAT_IDS):
        log.warning("HANDOFF for %s (Telegram notify not configured)", client_id)
        return
    username = await fetch_username(client_id)
    lines = [f"{NOTIFY_TITLES.get(kind, NOTIFY_TITLES['handoff'])} (директ Instagram)"]
    if username:
        lines.append(f"@{username} — открыть чат: https://ig.me/m/{username}")
    lines.append(f"\nКлиентка: {client_text[:600]}")
    if bot_reply:
        lines.append(f"\nБот ответил: {bot_reply[:400]}")
    if summary:
        lines.append(f"\n📝 Подсказка:\n{summary}")
    lines.append("\nБот в этом чате замолчал — ответьте, пожалуйста, сами.")
    lines.append("В Instagram этот чат может не выделяться как непрочитанный (бот уже ответил) — "
                 "откройте его по ссылке выше (проверьте, что в Instagram открыт аккаунт студии).")
    if await _tg_send(config.TG_CHAT_IDS, "\n".join(lines), handoff_buttons(client_id)):
        log.info("Mom notified in Telegram about %s (%s)", client_id, kind)


async def notify_mom_followup(client_id: str, text: str) -> None:
    """Mom leads a warm client who went silent: the bot doesn't write there, so mom gets a ready text."""
    username = await fetch_username(client_id)
    lines = ["💬 Клиентка была готова записаться и замолчала"]
    if username:
        lines.append(f"@{username} — открыть чат: https://ig.me/m/{username}")
    lines.append(f"\nМожно написать ей, например:\n{text}")
    if await _tg_send([config.MOM_TG_CHAT_ID], "\n".join(lines)):
        log.info("Mom got a follow-up suggestion for %s", client_id)


_admin_last: dict[str, float] = {}


async def notify_admin(key: str, text: str) -> None:
    """Technical alert for Vadim, at most once an hour per kind of problem."""
    log.error("ALERT [%s]: %s", key, text)
    now = time.time()
    if now - _admin_last.get(key, 0) < 3600:
        return
    _admin_last[key] = now
    await _tg_send(config.TG_ADMIN_CHAT_IDS, f"⚠️ ai-dm-assistant: {text}")


def verify_signature(body: bytes, header: str | None) -> bool:
    if not config.APP_SECRET:
        return True
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(config.APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))
