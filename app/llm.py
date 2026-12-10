import asyncio
import logging
import re
import time
from pathlib import Path

import httpx
from google import genai
from google.genai import errors, types

from . import config, db, lang

log = logging.getLogger(__name__)
client = genai.Client(api_key=config.GEMINI_API_KEY)

# A model that failed is skipped for a while, so the next client doesn't wait for it again.
# 429 = free-tier quota, 503 = overloaded, timeout = model is slow right now.
COOLDOWN_SEC = {429: 30 * 60, 500: 5 * 60, 503: 5 * 60, 504: 5 * 60, 404: 24 * 3600,
                "timeout": 10 * 60, "other": 10 * 60}
_cooldown_until: dict[str, float] = {}

# How studio messages written outside the bot look to the model
ROLE_PREFIX = {"master": "(Мастер написала лично) ", "auto": "(Автоответ Instagram) "}


def load_system_prompt() -> str:
    p = Path(config.SYSTEM_PROMPT_PATH)
    base = p.read_text(encoding="utf-8") if p.exists() else "Ты — вежливый администратор салона."
    try:
        learned = db.facts("active")
    except Exception:
        log.exception("Learned facts unavailable")
        learned = []
    if not learned:
        return base
    return base + ("\n\nВЫУЧЕНО ИЗ ПЕРЕПИСОК (студия проверила и одобрила; если противоречит фактам выше — "
                   "верь этому разделу):\n" + "\n".join(f"- {t}" for _, t in learned))


PROMPT_KV_KEY = "prompt:base"


def publish_prompt_snapshot() -> None:
    """Copy of the base instruction in the kv table: the nightly review (a Claude scheduled task) reads it from
    the database to avoid proposing facts the bot already knows. Refreshed at every start, i.e. every deploy."""
    p = Path(config.SYSTEM_PROMPT_PATH)
    if p.exists():
        db.set_kv(PROMPT_KV_KEY, p.read_text(encoding="utf-8"))


def asked_questions(history: list[dict], limit: int = 6) -> list[str]:
    """Questions the studio (bot or mom) already asked in this chat, newest last, without repeats."""
    out: list[str] = []
    for m in history:
        if m["role"] == "user":
            continue
        for q in re.findall(r"[^.!?\n]*\?", m["content"]):
            q = q.strip(" )»\"")
            if len(q) > 8 and q not in out:
                out.append(q)
    return out[-limit:]


def _memory_note(history: list[dict]) -> str:
    """System note appended to the client's new message, so the model doesn't ask the same thing again."""
    qs = asked_questions(history)
    if not qs:
        return ""
    return ("\n\n[Пометка системы: в этом чате студия уже спрашивала: " + "; ".join(f"«{q}»" for q in qs)
            + ". Не задавай эти вопросы снова. Если клиентка уже ответила на них выше — используй её ответ "
              "и переходи к следующему шагу.]")


_LANG_NOTES = {
    "uz_lat": "\n\n[Пометка системы: клиентка пишет по-узбекски ЛАТИНИЦЕЙ. Отвечай по-узбекски латиницей "
              "(o'zbek lotin yozuvida), не кириллицей и не по-русски. О себе — в первом лице.]",
    "uz_cyr": "\n\n[Пометка системы: клиентка пишет по-узбекски КИРИЛЛИЦЕЙ. Отвечай по-узбекски кириллицей, "
              "не по-русски и не латиницей. О себе — в первом лице.]",
}


def _lang_note(history: list[dict], new_text: str) -> str:
    """Which script to answer in, decided by code: the model mixed up Uzbek Latin and Cyrillic."""
    texts = [new_text] + [m["content"] for m in reversed(history) if m["role"] == "user"][:3]
    for t in texts:
        plain = re.sub(r"\[[^\]]*\]", " ", t or "")
        if re.search(r"[A-Za-zА-Яа-яЁёЎўҚқҒғҲҳ]{2,}", plain):
            return _LANG_NOTES.get(lang.detect_lang(plain), "")
    return ""


def _to_contents(history: list[dict], new_text: str) -> list[dict]:
    """user -> user; bot, mom and automation -> model. Neighbouring turns of one side are merged."""
    contents: list[dict] = []
    for m in history + [{"role": "user", "content": new_text + _memory_note(history) + _lang_note(history, new_text)}]:
        role = "user" if m["role"] == "user" else "model"
        text = ROLE_PREFIX.get(m["role"], "") + m["content"]
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"][0]["text"] += "\n" + text
        else:
            contents.append({"role": role, "parts": [{"text": text}]})
    if contents[0]["role"] == "model":
        contents.insert(0, {"role": "user", "parts": [{"text": "(начало переписки)"}]})
    return contents


def _config_for(model: str) -> types.GenerateContentConfig:
    cfg = types.GenerateContentConfig(
        system_instruction=load_system_prompt(),
        temperature=0.4,
        max_output_tokens=2048,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )
    if model.startswith("gemini-2.5-flash"):
        cfg.thinking_config = types.ThinkingConfig(thinking_budget=0)
    return cfg


def _http(**kw) -> httpx.AsyncClient:
    """Single place to create HTTP clients (tests swap it for a mock transport)."""
    return httpx.AsyncClient(**kw)


def compat_enabled() -> bool:
    return bool(config.LLM_BASE_URL and config.LLM_API_KEY and config.LLM_MODEL)


def _compat_messages(contents: list[dict], system: str | None) -> list[dict]:
    msgs = [{"role": "system", "content": system}] if system else []
    for c in contents:
        msgs.append({"role": "user" if c["role"] == "user" else "assistant", "content": c["parts"][0]["text"]})
    return msgs


async def _compat_complete(messages: list[dict], max_tokens: int, temperature: float) -> str | None:
    """Chat completion on the OpenAI-compatible endpoint, or None (the caller falls back to Gemini)."""
    if not compat_enabled() or _cooldown_until.get("compat", 0) > time.time():
        return None
    azure = ".azure.com" in config.LLM_BASE_URL
    headers = {"api-key": config.LLM_API_KEY} if azure else {"Authorization": f"Bearer {config.LLM_API_KEY}"}
    body = {"model": config.LLM_MODEL, "messages": messages, "temperature": temperature,
            ("max_completion_tokens" if azure else "max_tokens"): max_tokens}
    try:
        async with _http(timeout=config.LLM_TIMEOUT_SEC) as h:
            r = await h.post(f"{config.LLM_BASE_URL}/chat/completions", json=body, headers=headers)
        if r.status_code >= 400:
            log.warning("LLM %s %s -> Gemini: %s", config.LLM_MODEL, r.status_code, r.text[:200])
            _cool("compat", r.status_code if r.status_code in COOLDOWN_SEC else "other")
            return None
        text = (r.json()["choices"][0]["message"].get("content") or "").strip()
        return text or None
    except Exception as e:
        log.warning("LLM %s error -> Gemini: %s", config.LLM_MODEL, type(e).__name__)
        _cool("compat", "timeout" if isinstance(e, httpx.TimeoutException) else "other")
        return None


def _cool(model: str, reason) -> None:
    _cooldown_until[model] = time.time() + COOLDOWN_SEC.get(reason, COOLDOWN_SEC["other"])


def models_in_order() -> list[str]:
    """Configured order, but models that recently failed go last."""
    now = time.time()
    ready = [m for m in config.GEMINI_MODELS if _cooldown_until.get(m, 0) <= now]
    return ready + [m for m in config.GEMINI_MODELS if m not in ready]


async def generate_reply(history: list[dict], new_text: str) -> str | None:
    """Reply text, or None if every model failed (the caller sends a fallback and hands over to mom).
    The chain is tried twice with a short pause; failed models get a cooldown."""
    contents = _to_contents(history, new_text)
    text = await _compat_complete(_compat_messages(contents, load_system_prompt()), 2048, 0.4)
    if text:
        return text
    for round_no in range(2):
        for model in models_in_order():
            if round_no and _cooldown_until.get(model, 0) > time.time():
                continue  # failed a moment ago (quota, timeout): a second try only burns the daily limit
            try:
                resp = await asyncio.wait_for(
                    client.aio.models.generate_content(model=model, contents=contents, config=_config_for(model)),
                    timeout=config.GEMINI_TIMEOUT_SEC,
                )
                text = (resp.text or "").strip()
                if text:
                    _cooldown_until.pop(model, None)
                    if model != config.GEMINI_MODELS[0]:
                        log.info("Answered by fallback model %s", model)
                    return text
                log.warning("Empty answer from %s", model)
            except errors.APIError as e:
                log.warning("Gemini %s on %s -> next model: %s", e.code, model, str(e.message or "")[:200])
                _cool(model, e.code if e.code in COOLDOWN_SEC else "other")
            except asyncio.TimeoutError:
                log.warning("Gemini timeout on %s -> next model", model)
                _cool(model, "timeout")
            except Exception:
                log.exception("Gemini error on %s", model)
                _cool(model, "other")
        if round_no == 0:
            await asyncio.sleep(2)
    return None


SUMMARY_PROMPT = """Ты помогаешь мастеру Лейле (студия плетения кос и афролоконов Demo Curl Studio, Ташкент) быстро ответить клиентке.
Ниже переписка клиентки со студией (бот, Лейла). Бот передал клиентку Лейле. Напиши для Лейлы по-русски, без markdown, ровно три строки:
Суть: что клиентка хочет и что уже известно (услуга, длина, цвет, возраст ребёнка, день/время, фото) — одним предложением.
Ответить: готовый короткий ответ клиентке от лица Лейлы, на языке клиентки, на её последний вопрос; не повторяй то, что уже сказано. Не пиши, что день или время свободны: свой график Лейла знает сама — вместо этого спроси, какое время удобно.
Совет: один короткий практический совет Лейле: что уточнить у клиентки или что ей предложить, чтобы она записалась (например, прислать фото волос, назвать время, внести предоплату).
Цены и факты бери только из переписки и прайса ниже. Никогда не придумывай контакты, ники, телефоны, ссылки, адреса, скидки и свободное время.

Прайс и факты студии (для справки):
"""


def _dialogue_text(history: list[dict]) -> str:
    who = {"user": "Клиентка", "assistant": "Бот", "master": "Лейла", "auto": "Автоответ"}
    return "\n".join(f"{who.get(m['role'], m['role'])}: {m['content']}" for m in history)[-6000:]


async def summarize_for_master(history: list[dict]) -> str | None:
    """Three short lines for mom's Telegram notification (summary, ready reply, tip), or None.
    history already holds the client's latest messages and the bot's handoff reply."""
    prompt = SUMMARY_PROMPT + load_system_prompt()[:6000] + "\n\nПЕРЕПИСКА:\n" + _dialogue_text(history)
    text = await _compat_complete([{"role": "user", "content": prompt}], 600, 0.3)
    if text:
        return text.replace("*", "").strip()[:900]
    cfg = types.GenerateContentConfig(temperature=0.3, max_output_tokens=600,
                                      automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True))
    for model in models_in_order():
        if _cooldown_until.get(model, 0) > time.time():
            continue
        try:
            resp = await asyncio.wait_for(
                client.aio.models.generate_content(model=model, contents=prompt, config=cfg),
                timeout=config.GEMINI_TIMEOUT_SEC)
            text = (resp.text or "").replace("*", "").strip()
            if text:
                return text[:900]
        except errors.APIError as e:
            log.warning("Summary: Gemini %s on %s: %s", e.code, model, str(e.message or "")[:200])
            _cool(model, e.code if e.code in COOLDOWN_SEC else "other")
        except Exception as e:
            log.warning("Summary failed on %s: %s", model, type(e).__name__)
    return None
