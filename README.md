# AI DM assistant for a small beauty studio

A production Instagram Direct assistant I built for my family's hair-braiding studio in Tashkent.
This is a public, sanitized copy: the studio name, contacts, address, chat IDs and all customer data
are replaced with demo values, and no secrets are included. The production bot runs from a private repo.

## What it does
- Receives Instagram DMs through the Meta Graph API webhook (FastAPI), debounces bursts of messages
  and answers them in one reply in the client's language (Russian, Uzbek Latin/Cyrillic, English).
- Builds the prompt from the studio's price list, rules and learned facts, and asks Gemini
  (with timeouts and fallback between models; optional OpenAI-compatible provider).
- Hands the chat over to the owner with a `[МАСТЕР]` marker: the bot pauses, and the owner gets a Telegram
  notification with a summary, a ready-to-send reply and a tip; inline buttons let her mark it done.
- Notices when the owner writes by hand (message echoes) and stays quiet; ignores automation echoes.
- Scheduler: planned follow-ups inside Instagram's 24 h window, reminders, token refresh, lead-ad polling.
- Masks card numbers in stored text; SQLite locally, Postgres in production.

## Stack
Python 3.12, FastAPI, SQLAlchemy, APScheduler, httpx, google-genai, Telegram Bot API, Render.

## Run
```bash
cp .env.example .env   # fill in tokens
pip install -r requirements.txt
uvicorn app.main:app --port 8000
pytest -q              # 87 tests, no network needed
```

## Changes

See [CHANGELOG.md](CHANGELOG.md).
