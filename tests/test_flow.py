"""Offline tests: Meta & Gemini are faked. Run: pytest -q"""
import os, time, importlib, threading, asyncio, logging, json, base64
import httpx
import pytest

os.environ.update(META_VERIFY_TOKEN="tok", IG_ACCESS_TOKEN="x", GEMINI_API_KEY="x", META_APP_SECRET="",
                  DEBOUNCE_SECONDS="2", FOLLOWUP_DELAY_HOURS="0.002", TEMPLATE_FOLLOWUP="1", RECOVER_FIRST_SEC="3600", AUTO_REPLY_WINDOW_SEC="15",
                  HANDOFF_PAUSE_HOURS="12", TG_BOT_TOKEN="", TG_CHAT_ID="", TG_ADMIN_CHAT_ID="", IGNORE_IGSIDS="", REPLY_DELAY_MIN="0", REPLY_DELAY_MAX="0")

AUTOMATION_TEXT = ("Здравствуйте! Спасибо за интерес 💛\nЦены (работа + материал):\n• Ариэль на каркасе 60–80 см — "
                   "1 300 000 сум\n• Ариэль 90 см — 1 600 000 сум\n• Анна на каркасе — 1 300 000 сум")


def _reload(tmp_path, mode):
    os.environ["DATABASE_URL"] = f"sqlite:///{tmp_path}/t.db"
    os.environ["TEMPLATE_MODE"] = mode
    import app.config, app.db, app.lang, app.meta_api, app.meta_capi, app.llm, app.export_threads, app.tg_buttons, app.scheduler, app.main
    mods = (app.config, app.db, app.lang, app.meta_api, app.llm, app.export_threads, app.tg_buttons, app.scheduler, app.main)
    for m in mods:
        importlib.reload(m)
    return app


@pytest.fixture()
def bot(tmp_path, monkeypatch):
    app = _reload(tmp_path, getattr(bot, "mode", "template_wins"))
    sent, calls, n = [], [], [0]

    async def fake_send(rid, text):
        n[0] += 1; sent.append((rid, text)); return f"out{n[0]}"

    async def fake_llm(history, new):
        calls.append(new); return f"BOT:{new}"

    async def no_summary(history):
        return None

    monkeypatch.setattr(app.llm, "summarize_for_master", no_summary)
    monkeypatch.setattr(app.meta_api, "send_text", fake_send)
    monkeypatch.setattr(app.llm, "generate_reply", fake_llm)
    from fastapi.testclient import TestClient
    with TestClient(app.main.app) as c:
        yield c, sent, calls, app.db


@pytest.fixture()
def bot_llm(monkeypatch, tmp_path):
    bot.mode = "llm_only"
    try:
        yield from bot.__wrapped__(tmp_path, monkeypatch)
    finally:
        bot.mode = "template_wins"


@pytest.fixture()
def mods(tmp_path):
    """Reloaded modules with a fresh DB, nothing faked (for unit tests of meta_api / llm)."""
    app = _reload(tmp_path, "llm_only")
    app.db.init_db()
    return app


def post(c, payload):
    """TestClient blocks until BackgroundTasks finish; real Meta doesn't wait. Fire in a thread."""
    t = threading.Thread(target=c.post, args=("/webhook",), kwargs={"json": payload})
    t.start()
    time.sleep(0.05)
    return t


def msg(u, mid, t, **extra):
    m = {"mid": mid, **extra}
    if t is not None:
        m["text"] = t
    return {"object": "instagram", "entry": [{"id": "PAGE", "messaging": [
        {"sender": {"id": u}, "recipient": {"id": "PAGE"}, "message": m}]}]}


def echo(u, mid, t, attachments=None):
    m = {"mid": mid, "is_echo": True}
    if t is not None:
        m["text"] = t
    if attachments:
        m["attachments"] = attachments
    return {"object": "instagram", "entry": [{"id": "PAGE", "messaging": [
        {"sender": {"id": "PAGE"}, "recipient": {"id": u}, "message": m}]}]}


def to(sent, u):
    return [s[1] for s in sent if s[0] == u]


# ---------------------------------------------------------------- webhook basics
def test_verify(bot):
    c, *_ = bot
    assert c.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "tok", "hub.challenge": "42"}).text == "42"
    assert c.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "no", "hub.challenge": "1"}).status_code == 403


def test_health_reports_telegram_and_token(bot):
    c, *_ = bot
    assert c.get("/health").json() == {"ok": True}
    h = c.get("/status").json()
    assert h["ok"] and h["telegram"] is False and h["token_days_left"] is None


def test_debounce_and_dedup(bot):
    c, sent, calls, _ = bot
    post(c, msg("A", "a1", "Привет"))
    c.post("/webhook", json=msg("A", "a1", "Привет"))  # Meta retry
    post(c, msg("A", "a2", "сколько стоит"))
    time.sleep(3)
    assert calls == ["Привет\nсколько стоит"]
    assert len(to(sent, "A")) == 1


def test_bot_own_echo_does_not_pause(bot):
    c, sent, _, db = bot
    post(c, msg("A", "a1", "цена?"))
    time.sleep(3)
    post(c, echo("A", "other-mid", sent[0][1]))  # echo with unknown mid, same text
    time.sleep(3)
    assert not db.is_paused("A")


def test_mom_reply_pauses(bot):
    c, sent, _, db = bot
    post(c, msg("B", "b1", "здравствуйте"))
    time.sleep(3)
    # simulate mom answering later than the auto-reply window
    with db.session() as s:
        s.get(db.Client, "B").last_inbound_at = time.time() - 60
    post(c, echo("B", "m1", "Это мастер, сейчас отвечу"))
    time.sleep(3)
    assert db.is_paused("B")
    post(c, msg("B", "b2", "ок"))
    time.sleep(3)
    assert to(sent, "B") == ["BOT:здравствуйте"]


def test_template_wins(bot):
    c, sent, calls, db = bot
    post(c, msg("C", "c1", "прайс"))
    post(c, echo("C", "t1", "Наш прайс: ..."))  # IG auto-reply right away
    time.sleep(3)
    assert calls == [] and sent == []
    assert not db.is_paused("C")


def test_ignored_contact_gets_no_reply(bot, monkeypatch):
    c, sent, calls, _ = bot
    import app.config
    monkeypatch.setattr(app.config, "IGNORE_IGSIDS", {"Z"})
    post(c, msg("Z", "z1", "как дела?"))
    time.sleep(3)
    assert calls == [] and sent == []


# ---------------------------------------------------------------- client message labels
def _own_media(monkeypatch, captions=("Афролоконы Ариэль 🔥 #афролоконы",), own_ids=("123",)):
    """Graph API: the studio's media list and media lookups (foreign ids -> Meta error 100)."""
    import app.meta_api
    app.meta_api._own_captions.update(at=0.0, keys=None)

    def handler(req):
        if req.url.path.endswith("/me/media"):
            return httpx.Response(200, json={"data": [{"caption": c} for c in captions]})
        mid = req.url.path.rsplit("/", 1)[-1]
        if mid in own_ids:
            return httpx.Response(200, json={"caption": "Бохо косы #косы"})
        return httpx.Response(400, json={"error": {"code": 100, "message": "Unsupported get request"}})
    _mock_http(monkeypatch, app.meta_api, handler)


def test_shared_post_caption_reaches_llm(bot, monkeypatch):
    c, sent, calls, _ = bot
    _own_media(monkeypatch)
    post(c, msg("G", "g1", "сколько стоит?",
                attachments=[{"type": "ig_reel", "payload": {"title": "Афролоконы Ариэль 🔥 #афролоконы #зизи"}}]))
    time.sleep(3)
    assert len(calls) == 1
    assert "Подпись поста: «Афролоконы Ариэль 🔥»" in calls[0] and "сколько стоит?" in calls[0]
    assert "#" not in calls[0]


def test_shared_post_without_caption_fetches_it(bot, monkeypatch):
    c, sent, calls, _ = bot
    _own_media(monkeypatch)
    post(c, msg("H", "h1", None, attachments=[{"type": "ig_post", "payload": {"ig_post_media_id": "123"}}]))
    time.sleep(3)
    assert calls == ["[Клиентка переслала пост студии. Подпись поста: «Бохо косы»]"]


def test_voice_photo_video_are_labelled(bot):
    c, sent, calls, _ = bot
    post(c, msg("V1", "v1", None, attachments=[{"type": "audio", "payload": {"url": "u"}}]))
    post(c, msg("V2", "v2", "вот такие хочу", attachments=[{"type": "image", "payload": {"url": "u"}}]))
    post(c, msg("V3", "v3", None, attachments=[{"type": "video", "payload": {"url": "u"}}]))
    time.sleep(3)
    assert sorted(calls) == sorted(["[голосовое сообщение]", "[фото]\nвот такие хочу", "[видео]"])


def test_story_reply_and_mention_are_labelled(bot):
    c, sent, calls, _ = bot
    post(c, msg("S1", "s1", "🔥", reply_to={"story": {"id": "1", "url": "u"}}))
    post(c, msg("S2", "s2", None, attachments=[{"type": "story_mention", "payload": {"url": "u"}}]))
    time.sleep(3)
    assert sorted(calls) == sorted(["[ответ на историю студии]\n🔥", "[клиентка отметила студию в своей истории]"])


def test_card_numbers_are_masked(bot):
    c, sent, calls, _ = bot
    post(c, msg("N", "n1", "перевела на 9860 0000 0000 0001, цена 1 300 000 1 600 000, тел +998 90 000 00 00"))
    time.sleep(3)
    assert "[номер карты]" in calls[0] and "9860" not in calls[0]
    assert "1 300 000 1 600 000" in calls[0] and "+998 90 000 00 00" in calls[0]


def test_webhook_log_hides_card_numbers(mods):
    p = {"entry": [{"messaging": [{"sender": {"id": "1000000000000001"},
                                   "message": {"mid": "m", "text": "карта 9860000000000001"}}]}]}
    out = mods.main._masked(p)
    assert out["entry"][0]["messaging"][0]["message"]["text"] == "карта [номер карты]"
    assert out["entry"][0]["messaging"][0]["sender"]["id"] == "1000000000000001"


# ---------------------------------------------------------------- handoff to mom
def test_bot_handoff_marker_pauses_hides_and_notifies(bot, monkeypatch):
    c, sent, calls, db = bot
    import app.llm, app.meta_api
    notified = []

    async def fake_llm(history, new):
        return "Передам ваш вопрос мастеру, она подскажет 🙏 [Мастер]"

    async def fake_notify(cid, txt, reply="", kind="handoff", summary=None):
        notified.append((cid, kind))
    monkeypatch.setattr(app.llm, "generate_reply", fake_llm)
    monkeypatch.setattr(app.meta_api, "notify_master", fake_notify)
    post(c, msg("K", "k1", "а такое делаете?"))
    time.sleep(3)
    assert to(sent, "K") == ["Передам ваш вопрос мастеру, она подскажет 🙏"]
    assert db.is_paused("K") and notified == [("K", "handoff")]


def test_named_day_notifies_as_booking(bot, monkeypatch):
    c, sent, calls, db = bot
    import app.llm, app.meta_api
    notified = []

    async def fake_llm(history, new):
        return "Отлично! Передам мастеру — она сверит график 🙏 [МАСТЕР]"

    async def fake_notify(cid, txt, reply="", kind="handoff", summary=None):
        notified.append(kind)
    monkeypatch.setattr(app.llm, "generate_reply", fake_llm)
    monkeypatch.setattr(app.meta_api, "notify_master", fake_notify)
    post(c, msg("K2", "k2", "давайте в субботу утром"))
    time.sleep(3)
    assert notified == ["booking"]


def test_llm_failure_sends_fallback_in_client_language_and_hands_off(bot, monkeypatch):
    c, sent, calls, db = bot
    import app.llm, app.meta_api
    notified = []

    async def dead_llm(history, new):
        return None

    async def fake_notify(cid, txt, reply="", kind="handoff", summary=None):
        notified.append(kind)
    monkeypatch.setattr(app.llm, "generate_reply", dead_llm)
    monkeypatch.setattr(app.meta_api, "notify_master", fake_notify)
    post(c, msg("Q", "q1", "Ariel narxi qancha?"))
    time.sleep(3)
    assert to(sent, "Q") == ["Xabaringiz uchun rahmat! Usta tez orada o'zi javob beradi 🙏"]
    assert db.is_paused("Q") and notified == ["error"]


# ---------------------------------------------------------------- llm_only: who wrote the echo
def test_llm_only_fast_mom_reply_pauses(bot_llm):
    c, sent, calls, db = bot_llm
    post(c, msg("E", "e1", "сколько стоит"))
    post(c, echo("E", "q1", "Цена 1 300 000"))  # mom's quick reply within seconds
    time.sleep(3)
    assert db.is_paused("E")
    post(c, msg("E", "e2", "а где вы?"))
    time.sleep(3)
    assert to(sent, "E") == []


def test_llm_only_automation_echo_is_context_not_pause(bot_llm, monkeypatch):
    c, sent, calls, db = bot_llm
    import app.llm
    seen = []

    async def spy_llm(history, new):
        seen.append(history); return "Зизи — готовые тонкие косички."
    monkeypatch.setattr(app.llm, "generate_reply", spy_llm)
    post(c, echo("F", "x1", AUTOMATION_TEXT))  # comment -> DM automation, client never wrote
    time.sleep(2)
    assert not db.is_paused("F")
    post(c, msg("F", "f1", "Что такое зизи?"))
    time.sleep(3)
    assert to(sent, "F") == ["Зизи — готовые тонкие косички."]
    assert seen[0][0]["role"] == "auto" and "Спасибо за интерес" in seen[0][0]["content"]


def test_llm_only_ad_greeting_echo_never_pauses(bot_llm, monkeypatch):
    c, sent, calls, db = bot_llm
    import app.llm

    async def fake_llm(history, new):
        return "Ариэль — 1 300 000 сум."
    monkeypatch.setattr(app.llm, "generate_reply", fake_llm)
    post(c, msg("G", "g1", "Как записаться?"))  # ad button tapped
    post(c, echo("G", "ga", "Здравствуйте! Афролоконы Ариэль — от 1 300 000 сум, работа + материал. "
                            "Напишите удобный день — мастер сверит график и подберёт время 🙂"))
    time.sleep(3)
    assert not db.is_paused("G")
    assert to(sent, "G") == ["Ариэль — 1 300 000 сум."]


def test_llm_only_mom_message_without_recent_inbound_pauses(bot_llm):
    c, sent, calls, db = bot_llm
    post(c, echo("M", "m1", "Здравствуйте! вас все еще интересует услуга?☺️"))  # mom's own nudge
    time.sleep(2)
    assert db.is_paused("M")
    post(c, msg("M", "m2", "да, интересует"))
    time.sleep(3)
    assert to(sent, "M") == []


def test_llm_only_mom_shares_reel_long_pause(bot_llm):
    c, sent, calls, db = bot_llm
    post(c, echo("P", "p1", None, attachments=[{"type": "ig_reel", "payload": {"reel_video_id": "1"}}]))
    time.sleep(2)
    cl = db.get_client("P")
    assert cl["is_paused_until"] - time.time() > 70 * 3600
    post(c, msg("P", "p2", "Да зай видела этот рилс 👍"))
    time.sleep(3)
    assert to(sent, "P") == [] and calls == []


def test_mom_messages_reach_the_model_as_context(bot_llm, monkeypatch):
    c, sent, calls, db = bot_llm
    import app.llm, app.config
    seen = []

    async def spy_llm(history, new):
        seen.append(history); return "BOT"
    monkeypatch.setattr(app.llm, "generate_reply", spy_llm)
    monkeypatch.setattr(app.config, "HANDOFF_PAUSE_HOURS", 0.0003)  # ~1 s
    post(c, msg("R", "r1", "здравствуйте"))
    time.sleep(3)
    post(c, echo("R", "r2", "Для вашей длины будет 1 300 000"))
    time.sleep(3)  # pause is over
    post(c, msg("R", "r3", "а когда можно?"))
    time.sleep(3)
    roles = [h["role"] for h in seen[-1]]
    assert roles[-1] == "master" and "1 300 000" in seen[-1][-1]["content"]


# ---------------------------------------------------------------- follow-up
def test_followup_sent_once(bot):
    c, sent, _, _ = bot
    post(c, msg("D", "d1", "думаю"))
    time.sleep(10)
    replies = to(sent, "D")
    assert len(replies) == 2  # reply + one follow-up
    assert "получилось выбрать день" in replies[1] and "свободные окна" not in replies[1]


def test_followup_survives_postgres_float_rounding(bot):
    c, sent, _, db = bot
    post(c, msg("D2", "d1", "думаю"))
    time.sleep(3)  # bot replied
    with db.session() as s:  # Supabase returns last_inbound_at with ~15 significant digits
        cl = s.get(db.Client, "D2")
        cl.last_inbound_at = float(f"{cl.last_inbound_at:.15g}") + 0.000004
    time.sleep(7)
    assert len(to(sent, "D2")) == 2


def test_followup_in_uzbek(bot):
    c, sent, _, _ = bot
    post(c, msg("U", "u1", "Ariel narxi qancha?"))
    time.sleep(10)
    assert to(sent, "U")[1].startswith("Assalomu alaykum! Qaysi kun sizga qulay?")


def test_no_followup_when_client_waits_for_master(bot, monkeypatch):
    c, sent, calls, db = bot
    import app.llm, app.meta_api, app.config

    async def fake_llm(history, new):
        return "Спасибо за фото! Мастер посмотрит 🙏 [МАСТЕР]"

    async def fake_notify(*a, **k):
        pass
    monkeypatch.setattr(app.llm, "generate_reply", fake_llm)
    monkeypatch.setattr(app.meta_api, "notify_master", fake_notify)
    monkeypatch.setattr(app.config, "HANDOFF_PAUSE_HOURS", 0.0005)  # pause ends before the follow-up is due
    post(c, msg("W", "w1", None, attachments=[{"type": "image", "payload": {"url": "u"}}]))
    time.sleep(10)
    assert len(to(sent, "W")) == 1


def test_no_followup_after_mom_wrote(bot_llm, monkeypatch):
    c, sent, calls, db = bot_llm
    import app.config
    monkeypatch.setattr(app.config, "HANDOFF_PAUSE_HOURS", 0.0005)
    post(c, msg("X", "x1", "сколько стоит"))
    time.sleep(3)
    post(c, echo("X", "x2", "Жду вас в субботу в 10:00"))
    time.sleep(8)
    assert to(sent, "X") == ["BOT:сколько стоит"]


def test_no_followup_when_client_declined(bot):
    c, sent, _, _ = bot
    post(c, msg("Y", "y1", "Спасибо не надо"))
    time.sleep(10)
    assert len(to(sent, "Y")) == 1


# ---------------------------------------------------------------- recovery after restart
def test_unanswered_message_is_answered_after_restart(bot):
    c, sent, calls, db = bot
    import app.main, app.config
    _, ts = db.save_inbound("R1", "Сколько стоит Ариэль?", "r1")  # saved, then the service restarted
    db.save_inbound("R2", "Свежий вопрос", "r2")  # still within its reply delay: not touched
    db.save_inbound("R3", "Старый вопрос", "r3")
    with db.session() as s:
        for m in s.query(db.Message).filter(db.Message.mid.in_(["r1", "r3"])):
            m.created_at -= 600 if m.mid == "r1" else 8 * 3600
    assert asyncio.run(app.main.recover_unanswered()) == 1
    assert to(sent, "R1") == ["BOT:Сколько стоит Ариэль?"] and not to(sent, "R2") and not to(sent, "R3")
    assert asyncio.run(app.main.recover_unanswered()) == 0  # answered once


def test_recovery_stays_silent_when_mom_leads(bot):
    c, sent, calls, db = bot
    import app.main
    db.save_inbound("R4", "Здравствуйте", "r4")
    db.set_pause("R4", 1)
    with db.session() as s:
        s.query(db.Message).filter(db.Message.mid == "r4").one().created_at -= 600
    asyncio.run(app.main.recover_unanswered())
    assert not to(sent, "R4") and not db.fetch_unprocessed("R4")


# ---------------------------------------------------------------- planned follow-ups (nightly Claude review)
def _planned(mods, monkeypatch, uid, silence_h, last_role="assistant", client_text="Хочу Ариэль 70 см",
             paused=False):
    """A client who wrote silence_h hours ago, then the bot (or mom) answered; Claude planned a follow-up."""
    db, sch = mods.db, mods.scheduler
    sent, mom = [], []

    async def fake_send(rid, text):
        sent.append((rid, text)); return "m1"

    async def fake_mom(rid, text):
        mom.append((rid, text))
    monkeypatch.setattr(mods.meta_api, "send_text", fake_send)
    monkeypatch.setattr(mods.meta_api, "notify_mom_followup", fake_mom)
    _, ts = db.save_inbound(uid, client_text, f"{uid}-in")
    ts -= silence_h * 3600
    with db.session() as s:
        s.get(db.Client, uid).last_inbound_at = ts
        if paused:
            s.get(db.Client, uid).is_paused_until = time.time() + 3600
    db.mark_processed([m for m, _ in db.fetch_unprocessed(uid)])
    if last_role == "assistant":
        db.save_outbound(uid, "Ариэль 70 см — какой день удобен?")
    elif last_role == "master":
        db.save_studio_message(uid, "master", "Могу в субботу", f"{uid}-m")
    fid = db.add_followup(uid, ts, "Анна, по Ариэль 70 см — какой день вам удобен?", "выбрала услугу")
    return sent, mom, fid


def _status(db, fid):
    with db.session() as s:
        f = s.get(db.Followup, fid)
        return f.status, f.note


def _daytime(monkeypatch, mods):
    monkeypatch.setattr(mods.config, "QUIET_HOURS", (24, 0))  # no night: tests run at any hour


def test_planned_followup_is_sent(mods, monkeypatch):
    _daytime(monkeypatch, mods)
    sent, mom, fid = _planned(mods, monkeypatch, "P1", 5)
    asyncio.run(mods.scheduler.send_planned_followups())
    assert sent == [("P1", "Анна, по Ариэль 70 см — какой день вам удобен?")] and not mom
    assert _status(mods.db, fid)[0] == "sent"
    asyncio.run(mods.scheduler.send_planned_followups())
    assert len(sent) == 1  # only once


def test_planned_followup_waits_for_silence(mods, monkeypatch):
    _daytime(monkeypatch, mods)
    sent, _, fid = _planned(mods, monkeypatch, "P2", 0.5)
    asyncio.run(mods.scheduler.send_planned_followups())
    assert not sent and _status(mods.db, fid)[0] == "pending"


def test_planned_followup_skipped_when_window_closed(mods, monkeypatch):
    _daytime(monkeypatch, mods)
    sent, _, fid = _planned(mods, monkeypatch, "P3", 23.8)
    asyncio.run(mods.scheduler.send_planned_followups())
    assert not sent and _status(mods.db, fid) == ("skipped", "24h window closed")


def test_planned_followup_skipped_after_refusal_earlier_in_chat(mods, monkeypatch):
    _daytime(monkeypatch, mods)
    sent, _, fid = _planned(mods, monkeypatch, "P4", 5, client_text="Нет, спасибо, передумала")
    mods.db.save_inbound("P4", "ок", "P4-in2")  # refusal is not the very last message
    with mods.db.session() as s:
        inbound = s.get(mods.db.Client, "P4").last_inbound_at
        s.get(mods.db.Followup, fid).inbound_at = inbound
    mods.db.mark_processed([m for m, _ in mods.db.fetch_unprocessed("P4")])
    mods.db.save_outbound("P4", "Хорошо!")
    asyncio.run(mods.scheduler.send_planned_followups())
    assert not sent and _status(mods.db, fid) == ("skipped", "client declined")


def test_planned_followup_skipped_when_client_wrote_again(mods, monkeypatch):
    _daytime(monkeypatch, mods)
    sent, _, fid = _planned(mods, monkeypatch, "P5", 5)
    mods.db.save_inbound("P5", "А в субботу можно?", "P5-in2")
    asyncio.run(mods.scheduler.send_planned_followups())
    assert not sent and _status(mods.db, fid)[0] == "skipped"


def test_planned_followup_goes_to_mom_when_she_leads(mods, monkeypatch):
    _daytime(monkeypatch, mods)
    sent, mom, fid = _planned(mods, monkeypatch, "P6", 5, last_role="master", paused=True)
    asyncio.run(mods.scheduler.send_planned_followups())
    assert not sent and mom == [("P6", "Анна, по Ариэль 70 см — какой день вам удобен?")]
    assert _status(mods.db, fid)[0] == "mom"


def test_planned_followup_never_repeats_when_db_fails(mods, monkeypatch):
    _daytime(monkeypatch, mods)
    sent, mom, fid = _planned(mods, monkeypatch, "P7", 5, last_role="master", paused=True)
    real = mods.db.set_followup_status
    calls = []

    def flaky(f, status, note=None):
        calls.append(status)
        if len(calls) > 1:
            raise RuntimeError("db down")
        real(f, status, note)
    monkeypatch.setattr(mods.meta_api, "notify_mom_followup",
                        lambda *a: (_ for _ in ()).throw(RuntimeError("tg down")))
    monkeypatch.setattr(mods.db, "set_followup_status", flaky)
    for _ in range(3):
        asyncio.run(mods.scheduler.send_planned_followups())
    assert _status(mods.db, fid)[0] == "mom"  # claimed once, not retried


def test_planned_send_time_avoids_night(mods):
    sch, off = mods.scheduler, 5 * 3600
    day = 20000 * 86400 - off  # local midnight
    # wrote at 21:00 local, follow-up due at 23:00 -> moved to 09:30 next day (window open till ~20:30)
    assert sch.planned_send_time(day + 21 * 3600, day + 23 * 3600) == day + 86400 + 9.5 * 3600
    # wrote at 08:00, now 22:30: the window closes before 09:30 -> send now
    assert sch.planned_send_time(day + 8 * 3600, day + 22.5 * 3600) == day + 22.5 * 3600
    # daytime: as soon as 2h of silence passed
    assert sch.planned_send_time(day + 12 * 3600, day + 13 * 3600) == day + 14 * 3600


def test_template_followup_off_by_default(mods, monkeypatch):
    monkeypatch.setattr(mods.config, "TEMPLATE_FOLLOWUP", False)
    mods.scheduler.schedule_followup("Z", time.time())
    assert mods.scheduler.scheduler.get_job("followup:Z") is None


# ---------------------------------------------------------------- concurrency
def test_message_during_generation_gives_one_reply(bot, monkeypatch):
    c, sent, calls, db = bot
    import app.llm

    async def slow_llm(history, new):
        calls.append(new); await asyncio.sleep(2); return f"BOT:{new}"
    monkeypatch.setattr(app.llm, "generate_reply", slow_llm)
    post(c, msg("L", "l1", "[пост Ариэль]"))
    time.sleep(2.5)                      # debounce passed, generation in progress
    post(c, msg("L", "l2", "сколько стоит?"))
    time.sleep(6)
    replies = [s for s in to(sent, "L") if s.startswith("BOT:")]
    assert len(replies) == 1 and "сколько стоит?" in replies[0] and "[пост Ариэль]" in replies[0]


def test_message_during_generation_gets_one_combined_reply(bot, monkeypatch):
    c, sent, calls, _ = bot
    import app.llm

    async def slow_llm(history, new):
        calls.append(new)
        await asyncio.sleep(3)  # Gemini overloaded -> slow
        return f"BOT:{new}"
    monkeypatch.setattr(app.llm, "generate_reply", slow_llm)
    post(c, msg("L", "l1", "얼마일까요?"))
    time.sleep(2.5)            # debounce passed, generation started
    post(c, msg("L", "l2", "가격"))
    time.sleep(10)
    replies = [s for s in to(sent, "L") if s.startswith("BOT:")]
    assert replies == ["BOT:얼마일까요?\n가격"]


# ---------------------------------------------------------------- units: language, llm, meta_api
def test_detect_lang(mods):
    d = mods.lang.detect_lang
    assert d("Сколько стоит?") == "ru"
    assert d("skolko stoit ariel") == "ru"
    assert d("Ariel narxi qancha?") == "uz_lat"
    assert d("Salom afralokon qiliw qancha") == "uz_lat"
    assert d("Нархи?") == "uz_cyr"
    assert d("Ариэль канча туради?") == "uz_cyr"
    assert d("how much are zizi braids?") == "en"
    assert d("[Клиентка пришла с рекламы. Текст рекламы: «Ариэль»]\nQancha") == "uz_lat"


def test_contents_merge_roles_and_mark_mom(mods):
    contents = mods.llm._to_contents(
        [{"role": "auto", "content": "Прайс"}, {"role": "user", "content": "а"}, {"role": "user", "content": "б"},
         {"role": "assistant", "content": "ответ"}, {"role": "master", "content": "Жду вас"}], "в")
    assert [x["role"] for x in contents] == ["user", "model", "user", "model", "user"]
    assert contents[1]["parts"][0]["text"] == "(Автоответ Instagram) Прайс"
    assert contents[2]["parts"][0]["text"] == "а\nб"
    assert contents[3]["parts"][0]["text"] == "ответ\n(Мастер написала лично) Жду вас"


def test_failed_model_is_skipped_for_a_while(mods, monkeypatch):
    llm = mods.llm
    from google.genai import errors
    called = []

    class Resp:
        text = "Ответ"

    async def fake_generate(model, contents, config):
        called.append(model)
        if model == "m1":
            raise errors.APIError(429, {"error": {"code": 429, "message": "quota"}})
        return Resp()

    monkeypatch.setattr(mods.config, "GEMINI_MODELS", ["m1", "m2"])
    monkeypatch.setattr(llm.client.aio.models, "generate_content", fake_generate)
    assert asyncio.run(llm.generate_reply([], "привет")) == "Ответ"
    assert asyncio.run(llm.generate_reply([], "привет")) == "Ответ"
    assert called == ["m1", "m2", "m2"]  # second time m1 is cooling down


def test_all_models_failing_returns_none(mods, monkeypatch):
    llm = mods.llm
    from google.genai import errors

    async def fake_generate(model, contents, config):
        raise errors.APIError(503, {"error": {"code": 503, "message": "overloaded"}})

    monkeypatch.setattr(mods.config, "GEMINI_MODELS", ["m1"])
    monkeypatch.setattr(llm.client.aio.models, "generate_content", fake_generate)
    assert asyncio.run(llm.generate_reply([], "привет")) is None


def test_automation_detection(mods):
    la = mods.meta_api.looks_like_automation
    assert la(AUTOMATION_TEXT)
    assert la("Assalomu alaykum!\n• Ariel — 1 300 000 so'm\n• Anna — 1 300 000 so'm\n• Zizi — 1 300 000 so'm")
    assert la("Hi! Thanks 💛 Ariel curls: 1,300,000 UZS")
    assert la("Ariel 60-80 sm — 1 300 000 so'm, 90 sm — 1 600 000 so'm, nuqtali — 1 800 000 so'm")
    assert not la("Здравствуйте! вас все еще интересует услуга?☺️")
    assert not la("Цена на данное плетение 1 млн 300тыс \nРабота + материал")
    assert not la("Для вашей длины 1 300 000 сум, могу в четверг")
    assert la("Здравствуйте! Чем мы можем вам помочь?")
    assert la("Здравствуйте! Assalomu alaykum! 😊 Афролоконы Ариэль — от 1 300 000 сум, материал входит")
    assert la("Здравствуйте! Вы спрашивали про афролоконы Ариэль 🙂 На этой неделе есть свободные окна.")
    assert la("Assalomu alaykum! Ariel afrolokonlari haqida so’ragan edingiz 🙂 Shu hafta bo’sh vaqtlar bor.")
    assert la("Здравствуйте! Извините, что не ответили на ваше сообщение 🙏 Если вопрос ещё актуален — напишите")
    assert la("Assalomu alaykum! Kechikib javob berayotganimiz uchun uzr 🙏")
    assert la("Здравствуйте!  Детские косички, работа + материал: до 6 лет — 700 000 сум")
    assert not la("Здравствуйте! Можем в субботу в 10:00")


def _mock_http(monkeypatch, meta_api, handler):
    monkeypatch.setattr(meta_api, "_http", lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_token_refresh_is_stored_and_used(mods, monkeypatch):
    ma = mods.meta_api

    def handler(req):
        assert req.url.path == "/refresh_access_token" and req.url.params["access_token"] == "x"
        return httpx.Response(200, json={"access_token": "NEW", "token_type": "bearer", "expires_in": 5184000})
    _mock_http(monkeypatch, ma, handler)
    assert asyncio.run(ma.refresh_access_token()) == 60
    assert ma.access_token() == "NEW" and ma.token_days_left() in (59, 60)
    # env token replaced by hand later -> the stored one is ignored
    monkeypatch.setattr(mods.config, "IG_ACCESS_TOKEN", "HAND")
    ma._token_cache.update(value=None, at=0)
    assert ma.access_token() == "HAND"


def test_rejected_refreshed_token_falls_back_to_env(mods, monkeypatch):
    ma = mods.meta_api
    mods.db.set_kv("ig_token", "BAD")
    mods.db.set_kv("ig_token_env", ma._env_fingerprint())

    def handler(req):
        if req.headers["Authorization"] == "Bearer BAD":
            return httpx.Response(400, json={"error": {"code": 190, "message": "expired"}})
        return httpx.Response(200, json={"message_id": "mid1"})
    _mock_http(monkeypatch, ma, handler)
    assert asyncio.run(ma.send_text("C1", "hi")) == "mid1"
    assert mods.db.get_kv("ig_token") == ""


def test_notify_master_message(mods, monkeypatch):
    ma = mods.meta_api
    monkeypatch.setattr(mods.config, "TG_BOT_TOKEN", "MOM")
    monkeypatch.setattr(mods.config, "TG_CHAT_IDS", ["1", "2"])
    tg = []

    def handler(req):
        if req.url.host == "api.telegram.org":
            import json
            tg.append(json.loads(req.content))
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, json={"username": "client1"})
    _mock_http(monkeypatch, ma, handler)
    asyncio.run(ma.notify_master("C1", "давайте в субботу", "Передам мастеру 🙏", "booking"))
    assert [m["chat_id"] for m in tg] == ["1", "2"]
    text = tg[0]["text"]
    assert text.startswith("🟢 Клиентка хочет записаться") and "@client1" in text and "ig.me/m/client1" in text
    assert "давайте в субботу" in text and "Передам мастеру" in text
    asyncio.run(ma.notify_master("C1", "давайте в субботу", "Передам мастеру 🙏", "booking",
                                 "Суть: хочет Ариэль\nОтветить: Какое время удобно?\nСовет: попросить фото"))
    assert "📝 Подсказка:\nСуть: хочет Ариэль" in tg[-1]["text"]
    buttons = tg[0]["reply_markup"]["inline_keyboard"][0]
    assert [b["callback_data"] for b in buttons] == ["done:C1"]


def test_httpx_request_logging_is_off(mods):
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING


def test_bot_handoff_pause_is_short(bot, monkeypatch):
    c, sent, calls, db = bot
    import app.llm, app.meta_api

    async def fake_llm(history, new):
        return "Передам мастеру 🙏 [МАСТЕР]"

    notified = []

    async def fake_notify(*a, **k):
        notified.append(a)

    async def fake_summary(history):
        assert history[-1]["content"] == "Передам мастеру 🙏"  # history already has the handoff reply
        return "Суть: спрашивает про скидку"
    monkeypatch.setattr(app.llm, "summarize_for_master", fake_summary)
    monkeypatch.setattr(app.llm, "generate_reply", fake_llm)
    monkeypatch.setattr(app.meta_api, "notify_master", fake_notify)
    post(c, msg("SH", "sh1", "скидка будет?"))
    time.sleep(3)
    left = db.get_client("SH")["is_paused_until"] - time.time()
    assert 1.9 * 3600 < left <= 2 * 3600
    assert notified and notified[0][-1] == "Суть: спрашивает про скидку"


# ---------------------------------------------------------------- Direct export (ig_threads)
H, DAY = 3600, 86400


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S+0000", time.gmtime(ts))  # the format Meta returns


def _conv(updated, client, *msgs, **extra):
    """msgs: (who, text, ts[, attachments]), NEWEST first; who = 'client' | 'studio'. extra: unread, status."""
    return {"updated": updated, "client": client, "msgs": list(msgs), **extra}


def _direct(convs, page_size=2, reject=(), calls=None):
    """Fake Graph API of the export: /me, /me/conversations (paged via a full paging.next URL with a token) and
    /<conversation id>. `reject`: substrings of `fields` that make the API answer HTTP 400 (unknown field)."""
    calls = [] if calls is None else calls

    def who(c, w):
        return {"id": c["client"], "username": "user_" + c["client"]} if w == "client" else \
            {"id": "STUDIO-APP", "username": "demo.curl.studio"}

    def handler(req):
        p, path = req.url.params, req.url.path
        fields, name = p.get("fields", ""), path.rsplit("/", 1)[-1]
        calls.append((name, fields))
        assert req.headers["Authorization"] == "Bearer x"
        if any(bad in fields for bad in reject):
            return httpx.Response(400, json={"error": {"code": 100, "message": "(#100) nonexisting field"}})
        if name == "me":
            return httpx.Response(200, json={"id": "STUDIO-APP", "user_id": "STUDIO", "username": "demo.curl.studio"})
        if name == "conversations":
            ids, start = list(convs), int(p.get("after", 0))
            data = []
            for cid in ids[start:start + page_size]:
                c = convs[cid]
                d = {"id": cid, "updated_time": _iso(c["updated"])}
                if "participants" in fields:  # the studio shows up with its user_id, messages use the other id
                    d["participants"] = {"data": [{"id": "STUDIO", "username": "demo.curl.studio"}, who(c, "client")]}
                if "unread_count" in fields and "unread" in c:
                    d["unread_count"] = c["unread"]
                data.append(d)
            body = {"data": data}
            if start + page_size < len(ids):
                nxt = httpx.URL(f"https://graph.instagram.com{path}").copy_with(params={
                    "platform": "instagram", "limit": 50, "fields": fields, "after": start + page_size,
                    "access_token": "SECRET"})
                body["paging"] = {"next": str(nxt)}
            return httpx.Response(200, json=body)
        c = convs[name]
        if c.get("status"):  # injected failures: an HTTP status, or (status, Graph error code)
            st, code = (lambda s: s if isinstance(s, tuple) else (s, 1))(c["status"].pop(0))
            return httpx.Response(st, json={"error": {"code": code, "message": "boom"}})
        out = []
        for n, (w, text, ts, *att) in enumerate(c["msgs"][:10] if ".limit(10)" in fields else c["msgs"]):
            m = {"id": f"m{n}", "created_time": _iso(ts), "from": who(c, w), "message": text or ""}
            if att and att[0] and "attachments" in fields:
                m["attachments"] = {"data": att[0]}
            out.append(m)
        return httpx.Response(200, json={"id": name, "messages": {"data": out}})
    return handler


@pytest.fixture()
def exp(mods, monkeypatch):
    """`mods` with the export's pacing and backoff switched off."""
    monkeypatch.setattr(mods.export_threads, "PACE_SEC", 0)
    monkeypatch.setattr(mods.export_threads, "BACKOFF_SEC", 0)
    return mods


def _export(mods, monkeypatch, convs, errors=0, **kw):
    from sqlalchemy import select
    calls = []
    _mock_http(monkeypatch, mods.meta_api, _direct(convs, calls=calls, **kw))
    summary = asyncio.run(mods.export_threads.export_threads())
    assert summary["errors"] == errors
    with mods.db.session() as s:
        return summary, {t.thread_id: t for t in s.scalars(select(mods.db.IgThread))}, calls


def test_export_follows_pages_stops_at_cutoff_and_marks_done(exp, monkeypatch):
    now = time.time()
    c = lambda ts, cid: _conv(ts, cid, ("client", "hi", ts))
    convs = {"A": c(now - DAY, "C1"), "B": c(now - 5 * DAY, "C2"),
             "C": c(now - 100 * DAY, "C3"),                              # outside 90 days, inside the default 180
             "OLD": c(now - 200 * DAY, "C4"), "OLD2": c(now - 300 * DAY, "C5")}
    summary, rows, calls = _export(exp, monkeypatch, convs)              # pages: [A, B] [C, OLD] [OLD2]
    assert set(rows) == {"A", "B", "C"} and rows["C"].client_id == "C3"
    assert len([1 for name, _ in calls if name == "conversations"]) == 2  # page 3 is never requested
    assert summary["days"] == 180 and summary["conversations"] == 3 and summary["client_last"] == 3
    done = json.loads(exp.db.get_kv("export_threads:done"))
    assert done == summary and set(done) == {"days", "conversations", "client_last", "errors", "started", "finished"}
    assert done["started"] <= done["finished"]


def test_export_last_from_history_and_replied(exp, monkeypatch):
    now = time.time()
    convs = {
        "W": _conv(now - H, "C1", ("client", "Сколько стоит?", now - H), ("studio", "Здравствуйте!", now - 2 * H),
                   ("client", "Привет", now - 3 * H)),
        "S": _conv(now - H, "C2", ("studio", "Жду вас в субботу", now - H), ("client", "Хочу записаться", now - 2 * H)),
        "N": _conv(now - H, "C3", ("client", "Добрый день", now - H)),
        "R": _conv(now - H, "C4", ("client", "старое", now - 5 * H), ("studio", "ответ", now - H)),  # oldest first!
    }
    summary, rows, _ = _export(exp, monkeypatch, convs)
    w, s, n = rows["W"], rows["S"], rows["N"]
    assert (w.last_from, w.studio_replied, w.last_text, w.last_client_text) == ("client", True, "Сколько стоит?",
                                                                                "Сколько стоит?")
    assert json.loads(w.history) == [{"from": "client", "text": "Привет", "time": int(now - 3 * H)},
                                     {"from": "studio", "text": "Здравствуйте!", "time": int(now - 2 * H)},
                                     {"from": "client", "text": "Сколько стоит?", "time": int(now - H)}]
    assert abs(w.last_time - (now - H)) < 1 and w.client_username == "user_C1" and w.web_thread_id is None
    assert (s.last_from, s.studio_replied, s.last_text) == ("studio", True, "Жду вас в субботу")
    assert s.last_client_text == "Хочу записаться" and abs(s.last_client_time - (now - 2 * H)) < 1
    assert (n.last_from, n.studio_replied, n.unread_count) == ("client", False, None)
    assert rows["R"].last_from == "studio"                               # sorted by time, API order is not trusted
    assert summary["client_last"] == 2


def test_export_attachment_labels(exp, monkeypatch):
    now = time.time()
    atts = [{"id": "1", "image_data": {"url": "u"}}, {"id": "2", "video_data": {"url": "u"}},
            {"id": "3", "name": "audioclip-1.mp4", "file_url": "u"}, {"id": "4", "name": "price.pdf", "file_url": "u"},
            {"type": "ig_reel"}, {"type": "story_mention"}, {"id": "7"}]
    msgs = [("client", None, now - i, [a]) for i, a in enumerate(atts, start=1)]
    msgs.append(("client", "фото с подписью", now - 9, [{"image_data": {}}]))  # text wins over the label
    _, rows, _ = _export(exp, monkeypatch, {"A": _conv(now, "C1", *msgs)})
    assert [m["text"] for m in json.loads(rows["A"].history)] == [
        "фото с подписью", "[вложение]", "[история]", "[пост]", "[файл]", "[голосовое сообщение]", "[видео]", "[фото]"]
    assert rows["A"].last_text == "[фото]" and rows["A"].last_client_text == "[фото]"


def test_export_masks_card_numbers(exp, monkeypatch):
    now = time.time()
    convs = {"K": _conv(now, "C1", ("client", "перевела на 9860 0000 0000 0001, тел +998 90 000 00 00", now),
                        ("client", "а" * 290 + " 9860 0000 0000 0001", now - 60))}  # the card straddles the 300 limit
    _, rows, _ = _export(exp, monkeypatch, convs)
    t = rows["K"]
    assert t.last_text == "перевела на [номер карты], тел +998 90 000 00 00" == t.last_client_text
    for digits in ("9860", "3501", "4910", "6808"):
        assert digits not in t.last_text + t.history
    # the DB layer masks too, whoever calls it
    row = {"thread_id": "X", "client_id": "C", "last_from": "client", "last_time": 1.0, "exported_at": 1.0,
           "last_text": "карта 9860000000000001"}
    exp.db.upsert_ig_thread(row)
    exp.db.upsert_ig_thread({**row, "last_text": "карта 9860000000000001 снова"})  # upsert: still one row
    with exp.db.session() as s:
        assert s.get(exp.db.IgThread, "X").last_text == "карта [номер карты] снова"
        assert s.query(exp.db.IgThread).filter_by(thread_id="X").count() == 1


def test_export_retries_counts_errors_and_logs_no_secrets(exp, monkeypatch, caplog):
    now = time.time()
    t = "СЕКРЕТНЫЙ ТЕКСТ КЛИЕНТКИ"
    convs = {"A": _conv(now, "C1", ("client", t, now), status=[429]),            # throttled once, then fine
             "BAD": _conv(now - 1, "C2", ("client", t, now - 1), status=[404]),  # 4xx: logged, counted, skipped
             "B": _conv(now - 2, "C3", ("client", t, now - 2))}
    caplog.set_level(logging.DEBUG)
    summary, rows, calls = _export(exp, monkeypatch, convs, errors=1)
    assert set(rows) == {"A", "B"} and summary["conversations"] == 2
    assert [name for name, _ in calls].count("A") == 2 and [name for name, _ in calls].count("BAD") == 1
    assert "export done" in caplog.text
    for secret in ("SECRET", "access_token", "СЕКРЕТНЫЙ", "Bearer"):
        assert secret not in caplog.text


def test_export_throttling_sent_as_http_400_is_retried_not_mistaken_for_a_bad_field(exp, monkeypatch):
    now = time.time()
    convs = {"A": _conv(now, "C1", ("client", "hi", now), status=[(400, 613)]),  # "rate limit exceeded", HTTP 400
             "B": _conv(now - 1, "C2", ("client", "hi", now - 1))}
    _, rows, calls = _export(exp, monkeypatch, convs)
    fields = [f for name, f in calls if name in ("A", "B")]
    assert set(rows) == {"A", "B"} and len(fields) == 3
    assert all(f.startswith("messages.limit(10)") for f in fields)  # no downgrade to a simpler variant


def test_export_unread_count_and_optional_fields(exp, monkeypatch):
    now = time.time()
    convs = {"A": _conv(now, "C1", ("client", "hi", now), unread=3), "B": _conv(now - 1, "C2", ("client", "hi", now - 1)),
             "S": _conv(now - 2, "C3", ("studio", "привет", now - 2))}      # the client never wrote
    _, rows, _ = _export(exp, monkeypatch, convs)                             # API offers unread_count
    assert (rows["A"].unread_count, rows["B"].unread_count, rows["S"].client_id) == (3, None, "C3")
    _, rows, calls = _export(exp, monkeypatch, convs, reject=("unread_count",))  # rejected: retry without it
    listing = [f for name, f in calls if name == "conversations"]
    assert "unread_count" in listing[0] and "unread_count" not in listing[1] and "unread_count" not in listing[-1]
    assert rows["A"].unread_count is None
    summary, rows, _ = _export(exp, monkeypatch, convs, reject=("participants",))  # client taken from messages
    assert rows["A"].client_id == "C1" and rows["A"].client_username == "user_C1"
    assert summary["conversations"] == 2  # "S" has no client message and no participants: skipped, not an error


def test_export_falls_back_when_nested_limit_or_attachments_are_rejected(exp, monkeypatch):
    now = time.time()
    many = [("client" if i % 2 == 0 else "studio", f"m{i}", now - i) for i in range(12)]
    convs = {"A": _conv(now, "C1", *many), "B": _conv(now - 1, "C2", ("client", None, now - 1, [{"image_data": {"url": "u"}}]))}
    _, rows, calls = _export(exp, monkeypatch, convs, reject=(".limit(",))
    hist = json.loads(rows["A"].history)
    assert len(hist) == 10 and hist[-1]["text"] == "m0" and rows["A"].last_text == "m0"  # newest 10 kept
    fields = [f for name, f in calls if name in ("A", "B")]
    assert fields[0].startswith("messages.limit(10)") and fields[1] == fields[2] == fields[1].replace(".limit(10)", "")
    assert rows["B"].last_text == "[фото]"
    _, rows, _ = _export(exp, monkeypatch, convs, reject=(".limit(", "attachments"))  # last resort: no labels
    assert rows["A"].last_text == "m0" and rows["B"].last_text == "[вложение]"


def test_web_thread_id_decoding(exp):
    f = exp.export_threads.web_thread_id
    plain = base64.urlsafe_b64encode(b"ig_thread:1:IGThread:340282366841710300949128123456789012:77").decode().rstrip("=")
    marked = plain[:8] + "ZAG" + plain[8:20] + "ZAU" + plain[20:]               # marker sequences inserted by Meta
    assert f(marked) == f(plain) == "340282366841710300949128123456789012"
    assert f("not base64 !!") is None and f("") is None and f("aGVsbG8") is None and f("Ж") is None


def test_parse_time_accepts_meta_formats(exp):
    p = exp.export_threads.parse_time
    base = p("2026-10-28T14:03:11+0000")
    assert p("2026-10-28T14:03:11+00:00") == p("2026-10-28T14:03:11Z") == base
    assert p("2026-10-28T16:03:11+0200") == base and p("2026-10-28T14:03:11.500+0000") == base + 0.5
    assert p("junk") is None and p(None) is None


def test_schedule_maintenance_schedules_export_until_done(mods):
    from datetime import datetime, timezone
    mods.scheduler.schedule_maintenance()
    job = mods.scheduler.scheduler.get_job("threads_export")
    assert job is not None and job.func is mods.scheduler.run_threads_export
    assert 150 < (job.trigger.run_date - datetime.now(timezone.utc)).total_seconds() <= 181  # ~3 minutes


def test_schedule_maintenance_skips_export_when_done_flag_exists(mods):
    mods.db.set_kv("export_threads:done", "{}")
    mods.scheduler.schedule_maintenance()
    assert mods.scheduler.scheduler.get_job("threads_export") is None
    assert mods.scheduler.scheduler.get_job("ig_token_refresh") is not None


def test_scheduled_export_runs_180_days_and_never_raises(mods, monkeypatch):
    seen = []

    async def boom(days):
        seen.append(days)
        raise RuntimeError("API down")
    monkeypatch.setattr(mods.export_threads, "export_threads", boom)
    asyncio.run(mods.scheduler.run_threads_export())
    assert seen == [180]


# ---------------------------------------------------------------- reply delay / bookings / CAPI
def test_reply_delay_zero_still_replies(bot):
    c, sent, calls, db = bot
    post(c, msg("u1", "m1", "привет")).join()
    assert to(sent, "u1") == ["BOT:привет"]


def test_reply_delay_skips_when_mom_answers_meanwhile(bot_llm, monkeypatch):
    c, sent, calls, db = bot_llm
    import app.config, app.main
    monkeypatch.setattr(app.config, "REPLY_DELAY_MIN", 2.5)
    monkeypatch.setattr(app.config, "REPLY_DELAY_MAX", 2.5)
    t = post(c, msg("u2", "m1", "привет"))
    time.sleep(2.5)  # debounce (2s) passed, now inside the human-like pause
    post(c, echo("u2", "e1", "Здравствуйте, это Лейла")).join()
    t.join()
    assert to(sent, "u2") == []


def _backdate(db, uid):
    """Make the client's last message look old, so mom's echo is not taken for an instant auto-reply."""
    with db.session() as s:
        s.get(db.Client, uid).last_inbound_at -= 600


def test_booking_marker_records_booking_ad_source(bot_llm):
    c, sent, calls, db = bot_llm
    post(c, msg("u3", "m1", "[Клиентка пришла с рекламы. Текст рекламы: «Ариэль»]\nсколько стоит?")).join()
    _backdate(db, "u3")
    post(c, echo("u3", "e1", "Записала вас на субботу #Запись")).join()
    with db.session() as s:
        rows = s.query(db.Booking).all()
        assert len(rows) == 1 and rows[0].source == "ad" and "Ариэль" in rows[0].ad_text
        assert rows[0].note == "Записала вас на субботу #Запись"


def test_booking_marker_organic_and_spellings(bot_llm):
    c, sent, calls, db = bot_llm
    post(c, msg("u4", "m1", "здравствуйте")).join()
    _backdate(db, "u4")
    post(c, echo("u4", "e1", "ok #zapis")).join()
    post(c, echo("u4", "e2", "ok #YOZILDI")).join()
    post(c, echo("u4", "e3", "просто сообщение")).join()
    with db.session() as s:
        rows = s.query(db.Booking).all()
        assert [r.source for r in rows] == ["organic", "organic"]


def test_capi_noop_without_env(mods, monkeypatch):
    monkeypatch.delenv("META_DATASET_ID", raising=False)
    monkeypatch.delenv("META_CAPI_TOKEN", raising=False)

    def boom(*a, **k):
        raise AssertionError("network call")
    monkeypatch.setattr(httpx.AsyncClient, "post", boom)
    assert asyncio.run(mods.meta_capi.send_booking_event("u1")) is False


def test_capi_posts_event_and_never_raises(mods, monkeypatch):
    monkeypatch.setenv("META_DATASET_ID", "123")
    monkeypatch.setenv("META_CAPI_TOKEN", "t")
    seen = {}

    async def fake_post(self, url, **kw):
        seen["url"], seen["json"] = url, kw["json"]
        return httpx.Response(200, json={})
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    assert asyncio.run(mods.meta_capi.send_booking_event("u1")) is True
    ev = seen["json"]["data"][0]
    assert seen["url"].endswith("/v21.0/123/events") and ev["event_name"] == "LeadSubmitted"
    assert ev["user_data"] == {"ig_sid": "u1"} and ev["messaging_channel"] == "instagram"

    async def bad_post(self, url, **kw):
        raise httpx.ConnectError("x")
    monkeypatch.setattr(httpx.AsyncClient, "post", bad_post)
    assert asyncio.run(mods.meta_capi.send_booking_event("u1")) is False


def test_leadgen_parse_and_format():
    from app import leads
    p = {"entry": [{"changes": [{"field": "leadgen", "value": {"leadgen_id": "42"}}, {"field": "feed"}]}]}
    assert leads.parse_leadgen_ids(p) == ["42"]
    txt = leads.format_lead({"field_data": [{"name": "full_name", "values": ["Аня"]},
                                            {"name": "phone_number", "values": ["+998901234567"]},
                                            {"name": "какая_услуга_интересует?", "values": ["Ариэль"]}]})
    assert "Имя: Аня" in txt and "+998901234567" in txt and "Ариэль" in txt


def test_handoff_reminder_only_if_mom_silent(mods, monkeypatch):
    db, sch = mods.db, mods.scheduler
    calls = []

    async def fake_notify(cid, text, bot_reply="", kind="handoff"):
        calls.append((cid, kind))
    monkeypatch.setattr(mods.meta_api, "notify_master", fake_notify)
    t0 = time.time() - 1
    db.save_inbound("R1", "хочу в субботу", "r1")
    db.set_kv("handoff:R1", str(t0))
    asyncio.run(sch.send_handoff_reminder("R1", t0))
    assert calls == [("R1", "reminder")]
    db.save_studio_message("R1", "master", "Здравствуйте! Суббота свободна", "m1")
    asyncio.run(sch.send_handoff_reminder("R1", t0))
    assert len(calls) == 1


def test_handoff_notifies_vadim_and_mom_by_default(mods):
    assert mods.config.TG_CHAT_IDS == ["100000001", "100000002"]


def _mom_tg(mods, monkeypatch):
    monkeypatch.setattr(mods.config, "TG_BOT_TOKEN", "MOM")
    monkeypatch.setattr(mods.config, "TG_CHAT_IDS", ["100000002"])
    calls = []

    def handler(req):
        calls.append((req.url.path.rsplit("/", 1)[-1], json.loads(req.content)))
        assert "/botMOM/" in req.url.path
        return httpx.Response(200, json={"ok": True})
    _mock_http(monkeypatch, mods.meta_api, handler)
    return calls


def _press(data, chat=100000002):
    return {"callback_query": {"id": "q1", "data": data, "message": {
        "message_id": 5, "chat": {"id": chat}, "text": "🔴 Клиентке нужен ответ мастера"}}}


def test_mom_button_done_stops_reminders(mods, monkeypatch):
    calls = _mom_tg(mods, monkeypatch)
    db, tm = mods.db, mods.tg_buttons
    t0 = time.time() - 1
    db.set_kv("handoff:S1", str(t0))
    asyncio.run(tm.handle_update(_press("done:S1")))
    assert [c[0] for c in calls] == ["answerCallbackQuery", "editMessageText"]
    sent = []

    async def fake_notify(*a, **k):
        sent.append(a)
    monkeypatch.setattr(mods.meta_api, "notify_master", fake_notify)
    asyncio.run(mods.scheduler.send_handoff_reminder("S1", t0))
    assert sent == []


def test_mom_button_done_and_strangers_ignored(mods, monkeypatch):
    calls = _mom_tg(mods, monkeypatch)
    db, tm = mods.db, mods.tg_buttons
    asyncio.run(tm.handle_update(_press("done:D1", chat=999)))
    assert db.get_kv("handoff_closed:D1") is None
    asyncio.run(tm.handle_update(_press("done:D1")))
    assert db.get_kv("handoff_closed:D1") is not None
    assert not db.is_paused("D1")
    assert "ответила" in calls[-1][1]["text"]


def test_mom_telegram_webhook_needs_secret(bot):
    c, *_ = bot
    assert c.post("/telegram/buttons", json={}).status_code == 403


def test_memory_note_lists_questions_already_asked(mods):
    llm = mods.llm
    hist = [{"role": "user", "content": "Сколько стоит Ариэль?"},
            {"role": "assistant", "content": "1 300 000 сум. Какую длину вы хотите?"},
            {"role": "master", "content": "Какое плетение вас интересует??"},
            {"role": "user", "content": "до пояса"}]
    assert llm.asked_questions(hist) == ["Какую длину вы хотите?", "Какое плетение вас интересует?"]
    last = llm._to_contents(hist, "а по времени?")[-1]["parts"][0]["text"]
    assert last.startswith("до пояса\nа по времени?") and "Какую длину вы хотите?" in last
    assert "Пометка системы" not in llm._to_contents([], "привет")[-1]["parts"][0]["text"]



def test_openai_compatible_model_first_then_gemini(mods, monkeypatch):
    llm, cfg = mods.llm, mods.config
    monkeypatch.setattr(cfg, "LLM_BASE_URL", "https://x.openai.azure.com/openai/v1")
    monkeypatch.setattr(cfg, "LLM_API_KEY", "K")
    monkeypatch.setattr(cfg, "LLM_MODEL", "gpt-mini")
    seen, status = [], [200]

    def handler(req):
        seen.append((req.url.path, req.headers.get("api-key"), json.loads(req.content)))
        if status[0] != 200:
            return httpx.Response(status[0], json={"error": "quota"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "Ответ GPT"}}]})
    monkeypatch.setattr(llm, "_http", lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert asyncio.run(llm.generate_reply([], "Сколько стоит?")) == "Ответ GPT"
    path, key, body = seen[0]
    assert path == "/openai/v1/chat/completions" and key == "K" and body["model"] == "gpt-mini"
    assert body["messages"][0]["role"] == "system" and body["messages"][-1] == {"role": "user", "content": "Сколько стоит?"}

    status[0] = 429  # quota: falls back to Gemini and the endpoint rests for a while

    class FakeModels:
        async def generate_content(self, **kw):
            return type("R", (), {"text": "Ответ Gemini"})()
    monkeypatch.setattr(llm.client, "_aio", None, raising=False)
    monkeypatch.setattr(type(llm.client), "aio", property(lambda self: type("A", (), {"models": FakeModels()})()))
    assert asyncio.run(llm.generate_reply([], "Сколько стоит?")) == "Ответ Gemini"
    n = len(seen)
    assert asyncio.run(llm.generate_reply([], "А по времени?")) == "Ответ Gemini" and len(seen) == n


def test_learning_cycle_proposal_approve_prompt_delete(mods, monkeypatch):
    calls = _mom_tg(mods, monkeypatch)
    monkeypatch.setattr(mods.config, "TG_ADMIN_CHAT_IDS", ["100000001"])
    db, tb, llm = mods.db, mods.tg_buttons, mods.llm
    fid = db.add_fact("Розовый цвет есть только для длины до 80 см", "мама ответила клиентке 4.12")
    db.set_kv("learning:report", "📊 Разбор дня: 12 клиенток")
    assert asyncio.run(tb.send_pending_facts()) == 1
    assert [c[1]["text"] for c in calls if c[0] == "sendMessage"][0] == "📊 Разбор дня: 12 клиенток"
    sent = [c for c in calls if c[0] == "sendMessage"]
    assert sent[-1][1]["chat_id"] == "100000001" and "Розовый" in sent[-1][1]["text"]
    assert sent[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"fact_ok:{fid}"
    assert asyncio.run(tb.send_pending_facts()) == 0  # not sent twice

    def press(data, chat=100000001):
        return {"callback_query": {"id": "q", "data": data, "message": {
            "message_id": 9, "chat": {"id": chat}, "text": "💡 Предложение"}}}
    asyncio.run(tb.handle_update(press(f"fact_ok:{fid}", chat=100000002)))  # mom is not the approver
    assert "Розовый" not in llm.load_system_prompt()
    asyncio.run(tb.handle_update(press(f"fact_ok:{fid}")))
    assert "ВЫУЧЕНО ИЗ ПЕРЕПИСОК" in llm.load_system_prompt() and "- Розовый цвет" in llm.load_system_prompt()

    asyncio.run(tb.handle_update({"message": {"chat": {"id": 100000001}, "text": "/знания"}}))
    assert "Розовый" in calls[-1][1]["text"] and calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"fact_del:{fid}"
    asyncio.run(tb.handle_update(press(f"fact_del:{fid}")))
    assert "Розовый" not in llm.load_system_prompt()

    no = db.add_fact("Скидка 50% всем", "")
    asyncio.run(tb.handle_update(press(f"fact_no:{no}")))
    assert db.facts("pending") == [] and "Скидка" not in llm.load_system_prompt()


def test_reply_keyboard_buttons(mods, monkeypatch):
    calls = _mom_tg(mods, monkeypatch)
    monkeypatch.setattr(mods.config, "TG_ADMIN_CHAT_IDS", ["100000001"])
    tb = mods.tg_buttons

    def say(text, chat):
        calls.clear()
        asyncio.run(tb.handle_update({"message": {"chat": {"id": chat}, "text": text}}))
        return [c[1] for c in calls if c[0] == "sendMessage"]

    def labels(m):
        return [b["text"] for row in m["reply_markup"]["keyboard"] for b in row]

    admin = say("/start", 100000001)[0]
    assert "📚 Знания" in labels(admin) and "🆕 Новые" in labels(admin)
    mom = say("/start", 100000002)[0]
    assert labels(mom) == ["❓ Помощь"]
    assert "ничего не выучил" in say("📚 Знания", 100000001)[0]["text"]
    assert say("📚 Знания", 100000002) == []
    assert "Ответила" in say("❓ Помощь", 100000002)[0]["text"]
    assert "/знания" in say("❓ Помощь", 100000001)[0]["text"]


def test_someone_elses_post_is_not_called_a_studio_post(bot, monkeypatch):
    c, sent, calls, _ = bot
    _own_media(monkeypatch)
    post(c, msg("F1", "f1", None, attachments=[{"type": "ig_reel", "payload": {
        "reel_video_id": "999", "title": "PUBG MOBILE vs MINECRAFT #games"}}]))
    post(c, msg("F2", "f2", None, attachments=[{"type": "share", "payload": {"title": "Мем про котиков"}}]))
    time.sleep(3)
    assert sorted(calls) == sorted(["[Клиентка переслала чужую публикацию, не студии. Подпись: «Мем про котиков»]",
                                    "[Клиентка переслала чужую публикацию, не студии. Подпись: «PUBG MOBILE vs MINECRAFT»]"])


def test_share_owner_unknown_when_instagram_is_down(bot, monkeypatch):
    c, sent, calls, _ = bot
    import app.meta_api
    app.meta_api._own_captions.update(at=0.0, keys=None)
    _mock_http(monkeypatch, app.meta_api, lambda req: httpx.Response(500, json={}))
    post(c, msg("U1", "u1", None, attachments=[{"type": "share", "payload": {"title": "Косы бохо"}}]))
    time.sleep(3)
    assert calls == ["[Клиентка переслала публикацию. Подпись: «Косы бохо»]"]


def test_model_silence_marker_sends_nothing(bot_llm, monkeypatch):
    c, sent, calls, db = bot_llm
    import app.llm

    async def silent(history, new):
        calls.append(new); return "[ТИШИНА]"
    monkeypatch.setattr(app.llm, "generate_reply", silent)
    post(c, msg("S1", "s1", "ахахах", reply_to={"story": {"id": "1"}}))
    time.sleep(3)
    assert calls and sent == []
    assert db.fetch_unprocessed("S1") == []


def test_no_fallback_template_for_reactions_when_models_fail(bot_llm, monkeypatch):
    c, sent, calls, db = bot_llm
    import app.llm, app.meta_api

    async def down(history, new):
        return None
    alerts = []

    async def admin(kind, text):
        alerts.append(kind)
    monkeypatch.setattr(app.llm, "generate_reply", down)
    monkeypatch.setattr(app.meta_api, "notify_admin", admin)
    post(c, msg("R1", "r1", "АХАХАХАХХА", reply_to={"story": {"id": "1"}}))
    time.sleep(3)
    assert sent == [] and alerts == ["llm"]
    post(c, msg("R2", "r2", "Сколько стоит?"))
    time.sleep(3)
    assert len(sent) == 1 and "Мастер ответит" in sent[0][1]


def test_needs_no_answer(mods):
    f = mods.lang.needs_no_answer
    assert f("[ответ на историю студии]\nАХАХАХАХХА")
    assert f("[Клиентка переслала чужую публикацию, не студии. Подпись: «PUBG»]")
    assert f("[клиентка отметила студию в своей истории]\n😂😂")
    assert not f("[ответ на историю студии]\nа сколько стоит?")
    assert not f("[Клиентка переслала пост студии. Подпись поста: «Ариэль»]")
    assert not f("[фото]")
    assert not f("влад")  # real words: fallback is still sent
    assert not f("[Клиентка пришла с рекламы. Текст рекламы: «Рилс»]")


def test_prompt_snapshot_for_nightly_review(mods):
    mods.llm.publish_prompt_snapshot()
    saved = mods.db.get_kv(mods.llm.PROMPT_KV_KEY)
    assert saved and saved == open(mods.config.SYSTEM_PROMPT_PATH, encoding="utf-8").read()


def test_language_note_for_uzbek_scripts(mods):
    note = mods.llm._lang_note
    assert "ЛАТИНИЦЕЙ" in note([], "Assalom alekum afrolokon nechi pul")
    assert "КИРИЛЛИЦЕЙ" in note([], "Нархи канча?")
    assert note([], "Сколько стоит Ариэль?") == ""
    # a photo without text: the script of her earlier message decides
    assert "ЛАТИНИЦЕЙ" in note([{"role": "user", "content": "Shunaqa faqat qizil rang"}], "[фото]")
    parts = mods.llm._to_contents([], "Assalom alekum afrolokon nechi pul")
    assert "ЛАТИНИЦЕЙ" in parts[-1]["parts"][0]["text"]
