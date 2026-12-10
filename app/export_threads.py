"""One-off export of Instagram Direct conversations into the `ig_threads` table (read it with SQL).

Goal: find clients who wrote to the studio and never got an answer. Server-side, Graph API only (the bot's own
token, no browser scraping). Idempotent: every conversation is upserted as soon as it is processed.
Logs never contain client texts, tokens or URLs (paging.next carries the token).
"""
import asyncio
import base64
import json
import logging
import re
import time
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

from . import config, db, meta_api

log = logging.getLogger(__name__)

DONE_KEY = "export_threads:done"
PACE_SEC = 0.6                 # pause before every request
RETRIES, BACKOFF_SEC = 3, 2.0  # 429 / 5xx / rate-limit codes: retry after 2, 4, 8 s
MAX_PAGES = 200                # 50 conversations each; guard against endless paging
HISTORY_LEN, HISTORY_TEXT, LAST_TEXT = 10, 300, 1000
RATE_LIMIT_CODES = {4, 17, 32, 613, 80002, 80006}  # Graph throttling often comes as HTTP 400 + code

# The API may not offer unread_count / participants / nested limit / attachments: simpler variants are tried
LIST_FIELDS = ("id,updated_time,participants,unread_count", "id,updated_time,participants", "id,updated_time")
MSG_FIELDS = (
    "messages.limit(10){id,created_time,from,message,attachments}",
    "messages{id,created_time,from,message,attachments}",  # no nested limit: the newest 10 are kept here
    "messages{id,created_time,from,message}",
)
_MARKER_RE = re.compile(r"ZA[A-Za-z0-9]")
_THREAD_NUM_RE = re.compile(r":(\d{30,45})(?!\d)")
_AUDIO_EXT = (".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav")


class ExportError(Exception):
    """A Graph call failed. The text never contains a URL or a token."""


# ---------- HTTP ----------
def _json(r: httpx.Response) -> dict:
    try:
        data = r.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _error(r: httpx.Response) -> dict:
    err = _json(r).get("error")
    return err if isinstance(err, dict) else {}


def _describe(r: httpx.Response) -> str:
    err = _error(r)
    return f"HTTP {r.status_code} code={err.get('code')} {str(err.get('message', ''))[:120]}".strip()


def _transient(r: httpx.Response) -> bool:
    if r.status_code < 400:
        return False
    code = _error(r).get("code")
    return r.status_code == 429 or r.status_code >= 500 or (isinstance(code, int) and code in RATE_LIMIT_CODES)


async def _get(client: httpx.AsyncClient, url: str, params: dict | None = None) -> httpx.Response:
    """Paced GET. Transient answers and network errors are retried with backoff; the last response is returned
    (callers look at 4xx). Exceptions are re-raised without the original text, which may contain the URL."""
    for attempt in range(RETRIES + 1):
        await asyncio.sleep(PACE_SEC)
        try:
            r = await client.get(url, params=params, headers=meta_api._auth())
        except httpx.HTTPError as e:
            if attempt == RETRIES:
                raise ExportError(f"network error {type(e).__name__}") from None
        else:
            if attempt == RETRIES or not _transient(r):
                return r
        await asyncio.sleep(BACKOFF_SEC * 2 ** attempt)
    raise ExportError("unreachable")  # pragma: no cover


# ---------- parsing ----------
def parse_time(value) -> float | None:
    """Meta times: '2026-10-28T14:03:11+0000' (also '+00:00', 'Z', fractions; needs Python 3.11+, Render
    runs 3.12). None if unreadable."""
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def web_thread_id(conversation_id: str) -> str | None:
    """Best effort: the number of instagram.com/direct/t/<id>/ hidden in the base64-like API id. Meta inserts
    marker sequences (ZA?) into these ids: strip them first, else try the plain decode."""
    for candidate in (_MARKER_RE.sub("", conversation_id), conversation_id):
        try:
            raw = base64.urlsafe_b64decode(candidate + "=" * (-len(candidate) % 4))
            found = _THREAD_NUM_RE.search(raw.decode("latin-1"))
        except Exception:
            continue
        if found:
            return found.group(1)
    return None


def attachment_label(a: dict) -> str:
    """Label for a message without text. Works on Graph shape (image_data / video_data / file_url) and on
    webhook-like `type`s."""
    kind = str(a.get("type") or a.get("mime_type") or "").lower()
    name = str(a.get("name") or "").lower()
    if "story" in kind:
        return "[история]"
    if any(t in kind for t in ("share", "post", "reel")):
        return "[пост]"
    if kind.startswith("audio") or name.startswith("audioclip") or name.endswith(_AUDIO_EXT):
        return "[голосовое сообщение]"
    if kind.startswith("video") or a.get("video_data"):
        return "[видео]"
    if kind.startswith("image") or a.get("image_data"):
        return "[фото]"
    if kind == "file" or a.get("file_url"):
        return "[файл]"
    return "[вложение]"


def _message_text(m: dict) -> str:
    text = " ".join(str(m.get("message") or "").split())
    if text:
        return text
    atts = m.get("attachments")
    atts = atts.get("data") if isinstance(atts, dict) else atts
    labels = [attachment_label(a) for a in atts or [] if isinstance(a, dict)]
    return " ".join(dict.fromkeys(labels)) or "[вложение]"


def clean_text(text: str, limit: int) -> str:
    """One line, card numbers masked (before cutting, so a number is never half visible), at most `limit` chars."""
    text = db.mask_cards(" ".join(text.replace("\x00", "").split())) or ""  # Postgres rejects NUL
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


class _Me:
    """The studio account: /me gives two ids (app-scoped `id` and `user_id`); either may show up in the data."""

    def __init__(self, data: dict):
        self.ids = {str(data[k]) for k in ("id", "user_id") if data.get(k)}
        self.username = str(data.get("username") or "").lower()

    def owns(self, party) -> bool:
        if not isinstance(party, dict):
            return False
        pid, name = str(party.get("id") or ""), str(party.get("username") or "").lower()
        return (bool(pid) and pid in self.ids) or (bool(name) and name == self.username)


def _participants(conv: dict) -> list[dict]:
    p = conv.get("participants")
    p = p.get("data") if isinstance(p, dict) else p
    return [x for x in p or [] if isinstance(x, dict)]


def _build_row(conv: dict, raw: list[dict], me: _Me, now: float) -> dict | None:
    """Row of ig_threads; None if there are no messages or no client could be identified."""
    msgs = [{"mine": me.owns(m["from"]), "who": m["from"], "text": _message_text(m),
             "time": parse_time(m.get("created_time"))}
            for m in raw if isinstance(m.get("from"), dict) and m["from"]]
    if all(m["time"] is not None for m in msgs):
        msgs.sort(key=lambda m: m["time"], reverse=True)  # stable: API order is kept within one second
    msgs = msgs[:HISTORY_LEN]
    client = next((p for p in _participants(conv) + [m["who"] for m in msgs]
                   if p.get("id") and not me.owns(p)), None)
    if not msgs or client is None:
        return None
    newest = msgs[0]
    newest_client = next((m for m in msgs if not m["mine"]), None)
    unread = conv.get("unread_count")
    history = [{"from": "studio" if m["mine"] else "client", "text": clean_text(m["text"], HISTORY_TEXT),
                "time": int(m["time"]) if m["time"] else None} for m in reversed(msgs)]
    return {
        "thread_id": conv["id"], "web_thread_id": web_thread_id(conv["id"]),
        "client_id": str(client["id"]), "client_username": client.get("username") or None,
        "last_from": "studio" if newest["mine"] else "client",
        "last_time": newest["time"] or parse_time(conv.get("updated_time")) or now,
        "last_text": clean_text(newest["text"], LAST_TEXT),
        "last_client_time": newest_client["time"] if newest_client else None,
        "last_client_text": clean_text(newest_client["text"], LAST_TEXT) if newest_client else None,
        "studio_replied": any(m["mine"] for m in msgs),
        "unread_count": int(unread) if str(unread).isdigit() else None,
        "history": json.dumps(history, ensure_ascii=False),
        "exported_at": now,
    }


# ---------- Graph calls ----------
async def _whoami(client: httpx.AsyncClient) -> _Me:
    r = await _get(client, f"{config.GRAPH_BASE}/me", {"fields": "user_id,username"})
    if r.status_code >= 400:
        raise ExportError(f"/me: {_describe(r)}")
    me = _Me(_json(r))
    if not (me.ids or me.username):
        raise ExportError("/me returned neither id nor username")
    return me


async def _list_conversations(client: httpx.AsyncClient, cutoff: float) -> list[dict]:
    """Conversations updated since `cutoff` (newest first). Follows paging.next until one older than the cutoff
    shows up; a rejected optional field (HTTP 400 on the first page) makes the listing retry without it."""
    url, r = f"{config.GRAPH_BASE}/me/conversations", None
    for fields in LIST_FIELDS:
        r = await _get(client, url, {"platform": "instagram", "fields": fields, "limit": 50})
        if r.status_code != 400 or _transient(r):  # throttling is not a rejected field
            break
    found: dict[str, dict] = {}  # by id: a conversation can move between pages while we page
    for _ in range(MAX_PAGES):
        if r.status_code >= 400:
            raise ExportError(f"conversation list: {_describe(r)}")
        body = _json(r)
        for conv in body.get("data") or []:
            updated = parse_time(conv.get("updated_time"))
            if updated is not None and updated < cutoff:
                return list(found.values())
            if conv.get("id"):
                found.setdefault(str(conv["id"]), conv)
        nxt = (body.get("paging") or {}).get("next")
        if not nxt:
            return list(found.values())
        host = httpx.URL(nxt).host  # paging.next is fetched with our token: Meta hosts only
        if host != httpx.URL(config.GRAPH_BASE).host and not host.endswith((".instagram.com", ".facebook.com")):
            raise ExportError("paging.next points to a foreign host")
        r = await _get(client, nxt)
    raise ExportError(f"conversation list is longer than {MAX_PAGES} pages")


async def _fetch_messages(client: httpx.AsyncClient, conv_id: str, state: dict) -> list[dict]:
    """Raw messages of one conversation, newest first. If the API rejects a `fields` variant (HTTP 400) the next
    simpler one is tried; a simpler variant that worked is kept for the following conversations."""
    r = None
    for i in range(state["msg_variant"], len(MSG_FIELDS)):
        r = await _get(client, f"{config.GRAPH_BASE}/{quote(str(conv_id), safe='')}", {"fields": MSG_FIELDS[i]})
        if r.status_code < 400:
            state["msg_variant"] = i
            box = _json(r).get("messages")
            data = box.get("data") if isinstance(box, dict) else None
            return [m for m in data or [] if isinstance(m, dict)]
        if r.status_code != 400 or _transient(r):
            break
    raise ExportError(_describe(r))


async def export_threads(days: int = 180) -> dict:
    """Stores every conversation updated in the last `days` days in ig_threads and marks the export as done."""
    started = time.time()
    state = {"msg_variant": 0}
    stored = client_last = skipped = errors = 0
    async with meta_api._http(timeout=20) as client:
        me = await _whoami(client)
        convs = await _list_conversations(client, started - days * 86400)
        log.info("Threads export: %d conversations updated in the last %d days", len(convs), days)
        for conv in convs:
            try:
                row = _build_row(conv, await _fetch_messages(client, conv["id"], state), me, time.time())
                if row:
                    await asyncio.to_thread(db.upsert_ig_thread, row)  # saved at once: a restart keeps the progress
            except ExportError as e:
                errors += 1
                log.error("Threads export: conversation %s…: %s", str(conv["id"])[:10], e)
            except Exception:
                errors += 1
                log.exception("Threads export: conversation %s… not stored", str(conv["id"])[:10])
            else:
                if row is None:
                    skipped += 1
                else:
                    stored += 1
                    client_last += row["last_from"] == "client"
    summary = {"days": days, "conversations": stored, "client_last": client_last, "errors": errors,
               "started": int(started), "finished": int(time.time())}
    db.set_kv(DONE_KEY, json.dumps(summary))
    log.info("Threads export done: days=%d conversations=%d client_last=%d errors=%d skipped=%d",
             days, stored, client_last, errors, skipped)
    return summary
