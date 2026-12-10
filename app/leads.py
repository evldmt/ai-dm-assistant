"""Lead ads (instant form) -> Telegram.

Two paths, both deduplicated through the kv table:
- webhook: Page object, field "leadgen" -> POST /webhook/leads (instant);
- polling: every LEADS_POLL_MINUTES the bot reads the page's forms (catches leads missed while Render slept).
Needs META_SYSTEM_TOKEN (system user token with leads_retrieval + pages_* scopes).
"""
import logging
import time

from . import config, db, meta_api

log = logging.getLogger(__name__)
FB_GRAPH = "https://graph.facebook.com/v21.0"
_page_token: dict[str, float | str] = {"value": "", "at": 0.0}

FIELD_LABELS = {"full_name": "Имя", "phone_number": "Телефон", "email": "Email"}


def enabled() -> bool:
    return bool(config.META_SYSTEM_TOKEN and config.LEADS_PAGE_ID)


async def _page_access_token() -> str:
    """Page token derived from the system user token (cached 12 h)."""
    if _page_token["value"] and time.time() - float(_page_token["at"]) < 12 * 3600:
        return str(_page_token["value"])
    async with meta_api._http(timeout=15) as c:
        r = await c.get(f"{FB_GRAPH}/{config.LEADS_PAGE_ID}",
                        params={"fields": "access_token", "access_token": config.META_SYSTEM_TOKEN})
    tok = r.json().get("access_token") if r.status_code == 200 else None
    if not tok:
        log.error("Leads: no page token (%s): %s", r.status_code, r.text[:300])
        tok = config.META_SYSTEM_TOKEN  # system token may work directly
    _page_token.update(value=tok, at=time.time())
    return tok


async def subscribe_page() -> None:
    """Subscribe the page to this app's leadgen webhook (idempotent)."""
    if not enabled():
        return
    tok = await _page_access_token()
    async with meta_api._http(timeout=15) as c:
        r = await c.post(f"{FB_GRAPH}/{config.LEADS_PAGE_ID}/subscribed_apps",
                         params={"subscribed_fields": "leadgen", "access_token": tok})
    log.info("Leads: page subscribe -> %s %s", r.status_code, r.text[:200])


def format_lead(lead: dict) -> str:
    lines = ["📝 Новая заявка с формы (реклама)"]
    for f in lead.get("field_data", []):
        name = f.get("name", "")
        label = FIELD_LABELS.get(name, name.replace("_", " ").strip().capitalize())
        values = [str(v).replace("_", " ") for v in (f.get("values") or [])]
        lines.append(f"{label}: {', '.join(values)}")
    if lead.get("ad_name"):
        lines.append(f"Объявление: {lead['ad_name']}")
    lines.append("Перезвонить или написать в течение часа!")
    return "\n".join(lines)


async def process_lead(leadgen_id: str) -> bool:
    """Fetch one lead and send it to Telegram once. Returns True if sent."""
    key = f"lead:{leadgen_id}"
    if db.get_kv(key):
        return False
    tok = await _page_access_token()
    async with meta_api._http(timeout=15) as c:
        r = await c.get(f"{FB_GRAPH}/{leadgen_id}",
                        params={"fields": "created_time,field_data,ad_name,form_id", "access_token": tok})
    if r.status_code != 200:
        log.error("Leads: fetch %s failed %s: %s", leadgen_id, r.status_code, r.text[:300])
        await meta_api.notify_admin("leads", "не удалось прочитать заявку с формы. Проверь META_SYSTEM_TOKEN.")
        return False
    if await meta_api._tg_send(config.TG_LEADS_CHAT_IDS, format_lead(r.json())):
        db.set_kv(key, str(time.time()))
        log.info("Lead %s sent to Telegram", leadgen_id)
        return True
    log.error("Lead %s NOT sent: Telegram not configured or failed", leadgen_id)
    return False


def parse_leadgen_ids(payload: dict) -> list[str]:
    ids = []
    for entry in payload.get("entry", []):
        for ch in entry.get("changes", []):
            if ch.get("field") == "leadgen":
                lid = (ch.get("value") or {}).get("leadgen_id")
                if lid:
                    ids.append(str(lid))
    return ids


async def poll() -> int:
    """Read leads of all page forms created after the last poll (first run: last 3 days)."""
    if not enabled():
        return 0
    since = int(float(db.get_kv("leads:since") or time.time() - 3 * 86400))
    started = int(time.time())
    tok = await _page_access_token()
    sent = 0
    async with meta_api._http(timeout=20) as c:
        r = await c.get(f"{FB_GRAPH}/{config.LEADS_PAGE_ID}/leadgen_forms",
                        params={"fields": "id,name,status", "limit": 100, "access_token": tok})
        if r.status_code != 200:
            log.error("Leads poll: forms failed %s: %s", r.status_code, r.text[:300])
            await meta_api.notify_admin("leads", "не удалось получить формы заявок. Проверь META_SYSTEM_TOKEN.")
            return 0
        forms = r.json().get("data", [])
        for form in forms:
            flt = f'[{{"field":"time_created","operator":"GREATER_THAN","value":{since - 60}}}]'
            r2 = await c.get(f"{FB_GRAPH}/{form['id']}/leads",
                             params={"fields": "id", "filtering": flt, "limit": 100, "access_token": tok})
            for lead in (r2.json().get("data", []) if r2.status_code == 200 else []):
                if await process_lead(str(lead["id"])):
                    sent += 1
    db.set_kv("leads:since", str(started))
    log.info("Leads poll: %d form(s), %d new lead(s) sent", len(forms), sent)
    return sent
