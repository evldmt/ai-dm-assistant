import os
from dotenv import load_dotenv

load_dotenv()


def _list(name: str) -> list[str]:
    return [x.strip() for x in os.getenv(name, "").split(",") if x.strip()]


VERIFY_TOKEN = os.environ["META_VERIFY_TOKEN"]
APP_SECRET = os.getenv("META_APP_SECRET", "")  # empty = signature check off (dev only)
IG_ACCESS_TOKEN = os.environ["IG_ACCESS_TOKEN"]
GRAPH_BASE = os.getenv("GRAPH_BASE", "https://graph.instagram.com/v21.0")
# The long-lived IG token lives 60 days. The bot extends it every N days and keeps the fresh one in the DB.
IG_TOKEN_REFRESH_DAYS = float(os.getenv("IG_TOKEN_REFRESH_DAYS", "7"))

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
# Free tier (Dec 2026): Flash models get only 20 requests/day, Flash-Lite ~500/day each (per model).
# So the free chain uses only Flash-Lite models. With billing on, put gemini-3.8-flash first.
GEMINI_MODELS = [m.strip() for m in os.getenv(
    "GEMINI_MODELS", "gemini-3.5-flash-lite,gemini-flash-lite-latest,gemini-3.1-flash-lite"
).split(",") if m.strip()]
GEMINI_TIMEOUT_SEC = float(os.getenv("GEMINI_TIMEOUT_SEC", "12"))

# Optional main model with an OpenAI-compatible API (Azure OpenAI from Azure for Students, Groq, OpenRouter...).
# Set all three to use it; Gemini stays as the fallback. Empty = Gemini only.
#   Azure: LLM_BASE_URL=https://<resource>.openai.azure.com/openai/v1  LLM_MODEL=<deployment name>
#   Groq:  LLM_BASE_URL=https://api.groq.com/openai/v1                 LLM_MODEL=<model id>
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "").rstrip("/")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "")
LLM_TIMEOUT_SEC = float(os.getenv("LLM_TIMEOUT_SEC", "20"))


def _normalize_db_url(url: str) -> str:
    # Supabase/Heroku give postgres:// or postgresql:// -> use psycopg3 driver
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


DATABASE_URL = _normalize_db_url(os.getenv("DATABASE_URL", "sqlite:///data/bot.db"))

SYSTEM_PROMPT_PATH = os.getenv("SYSTEM_PROMPT_PATH", "prompts/system_prompt.md")
DEBOUNCE_SECONDS = float(os.getenv("DEBOUNCE_SECONDS", "6"))
HANDOFF_PAUSE_HOURS = float(os.getenv("HANDOFF_PAUSE_HOURS", "12"))  # after mom wrote by hand
# After the bot itself handed a client over ([МАСТЕР]): short, because nobody is notified -
# if mom hasn't answered by then, the bot answers simple questions again
BOT_HANDOFF_PAUSE_HOURS = float(os.getenv("BOT_HANDOFF_PAUSE_HOURS", "2"))
# Mom shared a reel/post in the chat: a personal chat, or she leads this client herself
PERSONAL_PAUSE_HOURS = float(os.getenv("PERSONAL_PAUSE_HOURS", "72"))
# Human-like pause before the bot's reply (random, seconds); 0/0 = instant (tests)
REPLY_DELAY_MIN = float(os.getenv("REPLY_DELAY_MIN", "30"))
REPLY_DELAY_MAX = float(os.getenv("REPLY_DELAY_MAX", "90"))
FOLLOWUP_DELAY_HOURS = float(os.getenv("FOLLOWUP_DELAY_HOURS", "20"))
# The old same-text follow-up to every silent client (off: the nightly Claude review plans personal follow-ups
# only for clients who were close to booking, table followups). TEMPLATE_FOLLOWUP=1 brings the old one back.
TEMPLATE_FOLLOWUP = os.getenv("TEMPLATE_FOLLOWUP", "0") == "1"
# Planned follow-ups: not earlier than N hours of client silence; not at night (Tashkent time)
PLANNED_MIN_SILENCE_HOURS = float(os.getenv("PLANNED_MIN_SILENCE_HOURS", "2"))
QUIET_HOURS = (22, 9)  # local hours [22:00, 09:00) — nothing is sent, unless the 24h window closes before 09:30
LOCAL_UTC_OFFSET_HOURS = 5  # Tashkent, no DST
# FOLLOWUP_TEXT is not used any more: the follow-up is written in the client's language (app/lang.py)
# Echo arriving within N sec after client's message = automation (IG auto-reply / saved template), not mom
AUTO_REPLY_WINDOW_SEC = float(os.getenv("AUTO_REPLY_WINDOW_SEC", "15"))
# template_wins: template answered -> bot stays silent for this batch
# llm_only:      ignore templates, bot always answers (turn IG auto-replies OFF in this mode)
TEMPLATE_MODE = os.getenv("TEMPLATE_MODE", "llm_only")
WINDOW_HOURS = 24  # Instagram standard messaging window
# Unanswered client messages (service restarted while waiting to reply) are answered by a sweep every 2 min:
# older than RECOVER_MIN_AGE_SEC (longer than debounce + human-like pause), younger than RECOVER_MAX_AGE_HOURS
RECOVER_MIN_AGE_SEC = float(os.getenv("RECOVER_MIN_AGE_SEC", "180"))
RECOVER_MAX_AGE_HOURS = float(os.getenv("RECOVER_MAX_AGE_HOURS", "6"))
RECOVER_FIRST_SEC = float(os.getenv("RECOVER_FIRST_SEC", "45"))

# Telegram: mom gets a message when the bot hands a client over ([МАСТЕР]); admins get technical alerts.
# Several chat ids can be listed comma-separated.
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "")
# Public address of this service (Render sets RENDER_EXTERNAL_URL itself): Telegram sends button presses here
PUBLIC_URL = (os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL", "")).rstrip("/")

MOM_TG_CHAT_ID = os.getenv("OWNER_TG_CHAT_ID", "100000002")  # studio owner (demo default)
VADIM_TG_CHAT_ID = os.getenv("DEV_TG_CHAT_ID", "100000001")  # developer (demo default)
# Who gets "client needs the master" messages and reminders: always Vadim and mom, plus anyone in TG_CHAT_ID
TG_CHAT_IDS = list(dict.fromkeys(_list("TG_CHAT_ID") + [VADIM_TG_CHAT_ID, MOM_TG_CHAT_ID]))
TG_ADMIN_CHAT_IDS = _list("TG_ADMIN_CHAT_ID")
HANDOFF_MARKER = "[МАСТЕР]"
# If mom hasn't answered a handed-over client in Direct after N minutes, Telegram reminds her (0 = off)
HANDOFF_REMIND_MINUTES = float(os.getenv("HANDOFF_REMIND_MINUTES", "30"))

# Personal contacts (Instagram-scoped ids from the logs): the bot never answers them
IGNORE_IGSIDS = set(_list("IGNORE_IGSIDS"))

# Lead ads (instant form) -> Telegram. System user token never expires.
META_SYSTEM_TOKEN = os.getenv("META_SYSTEM_TOKEN", "")
LEADS_PAGE_ID = os.getenv("LEADS_PAGE_ID", "")  # Facebook page (demo page)
TG_LEADS_CHAT_IDS = _list("TG_LEADS_CHAT_ID") or [VADIM_TG_CHAT_ID, MOM_TG_CHAT_ID]  # Vadim, mom (owner)
LEADS_POLL_MINUTES = float(os.getenv("LEADS_POLL_MINUTES", "15"))
