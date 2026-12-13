"""ИИ-модератор (внешняя языковая модель, OpenAI-совместимый API)."""
import pytest

from tests import helpers as H

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest.fixture()
def ai(monkeypatch):
    """Полный автопилот + «подключённый» ИИ, ответ которого задаёт тест."""
    from app import ai_learning, config, llm
    from app.runtime_settings import SETTINGS
    monkeypatch.setitem(SETTINGS, "AUTOPILOT_FULL", 1)
    monkeypatch.setitem(SETTINGS, "LLM_MODERATION", 1)
    monkeypatch.setattr(config, "LLM_API_URL", "http://llm.test/v1")
    monkeypatch.setattr(config, "LLM_API_KEY", "sk-test")
    monkeypatch.setattr(ai_learning, "predict", lambda text: None)
    holder = {"answer": None, "calls": []}

    async def fake_chat(messages, vision=False, quiet=False):
        holder["calls"].append(messages)
        if vision:
            return holder.get("vision")
        return holder["answer"]

    monkeypatch.setattr(llm, "_chat", fake_chat)
    return holder


async def _route(uid, text):
    from app.database import create_post, get_post_status, register_user
    from app.services import route_new_post
    await register_user(H.user(uid))
    pid = await create_post(uid, text, None)
    await route_new_post(pid)
    return pid, await get_post_status(pid)


async def test_parse_answers():
    from app.llm import _parse
    assert _parse('{"verdict": "ok", "reason": ""}') == ("ok", "")
    assert _parse('Вот ответ:\n```json\n{"verdict":"REJECT","rule":"insult","reason":"травля"}\n```') == ("reject", "травля")
    # Отказ без кода правила не принимается — решит человек
    assert _parse('{"verdict":"reject","reason":"непонятно о ком"}') == ("unsure", "непонятно о ком")
    assert _parse('{"verdict":"reject","rule":"vague","reason":"x"}') == ("unsure", "x")
    assert _parse("не знаю") is None
    assert _parse('{"verdict": "maybe"}') is None


async def test_ai_rejects_with_its_reason(app_ready, fake, ai):
    ai["answer"] = '{"verdict": "reject", "rule": "insult", "reason": "В посте есть оскорбления."}'
    pid, status = await _route(9601, "🧑 кто знает этого парня, он странный какой-то")
    assert status == "rejected"
    note = [c for c in fake.of("SendMessage") if int(c.chat_id) == 9601][-1]
    assert "оскорбления" in note.text


async def test_ai_ok_approves(app_ready, fake, ai):
    ai["answer"] = '{"verdict": "ok", "reason": ""}'
    _, status = await _route(9602, "🧑 кто знает парня в синей куртке")
    assert status == "approved"
    assert "кто знает парня" in ai["calls"][-1][1]["content"]


async def test_ai_unsure_goes_to_moderator(app_ready, fake, ai):
    ai["answer"] = '{"verdict": "unsure", "reason": "непонятно, о ком речь"}'
    _, status = await _route(9603, "🧑 кто знает того самого человека")
    assert status == "moderation"
    card = [c for c in fake.of("SendMessage") if int(c.chat_id) == -1001000000002][-1]
    assert "сомневается" in card.text


async def test_ai_down_does_not_block(app_ready, fake, ai):
    ai["answer"] = None  # сеть упала / таймаут
    _, status = await _route(9604, "🧑 кто знает девушку в красной куртке")
    assert status == "approved"


async def test_rules_reject_before_ai_call(app_ready, fake, ai):
    ai["answer"] = '{"verdict": "ok", "reason": ""}'
    before = len(ai["calls"])
    _, status = await _route(9605, "🧑 у кого есть закладки, подскажите")
    assert status == "rejected" and len(ai["calls"]) == before  # ИИ не тратится


async def test_not_configured_means_off(monkeypatch):
    from app import config, llm
    monkeypatch.setattr(config, "LLM_API_KEY", "")
    assert not llm.is_configured()
    assert await llm.moderate("🧑 текст") is None


async def test_admin_ai_command(app_ready, fake, ai):
    from tests.conftest import ADMIN_ID
    ai["answer"] = '{"verdict": "ok", "reason": ""}'
    await app_ready.feed_update(__import__("app.loader", fromlist=["bot"]).bot, H.message_update(ADMIN_ID, "/ai"))
    assert "работает" in fake.of("EditMessageText")[-1].text


_HASHES = iter(range(10_000))  # у каждого фото свой хэш — иначе «повтор фото»


@pytest.fixture()
def photo_env(monkeypatch, ai):
    """Фото: скачивание/OCR подменены, NudeNet недоступен, vision-модель подключена."""
    import io
    from PIL import Image
    from app import config, services
    buf = io.BytesIO()
    Image.new("RGB", (40, 40), "white").save(buf, "PNG")
    png = buf.getvalue()

    async def fake_download(*a, **k):
        return io.BytesIO(png)

    async def fake_analyze(data):
        import hashlib
        return hashlib.md5(str(next(_HASHES)).encode() + b"salt-llm").hexdigest()[:16], "", True, ""

    monkeypatch.setattr(services.bot, "download", fake_download)
    monkeypatch.setattr(services, "analyze_media", fake_analyze)
    monkeypatch.setattr(services, "photo_detector_available", lambda: False)
    monkeypatch.setattr(config, "LLM_VISION_MODEL", "vision-test")
    monkeypatch.setattr(config, "LLM_VISION_URL", "http://llm.test/v1")
    monkeypatch.setattr(config, "LLM_VISION_KEY", "sk-test")
    ai["answer"] = '{"verdict": "ok", "reason": ""}'
    return ai


async def _route_photo(uid, text="👩 кто знает девушку на фото"):
    from app.database import create_post, get_post_status, register_user
    from app.services import route_new_post
    await register_user(H.user(uid))
    pid = await create_post(uid, text, f"ph_{uid}")
    await route_new_post(pid, photo_checked=True)
    status = await get_post_status(pid)
    return status


async def test_vision_rejects_photo(app_ready, fake, photo_env):
    photo_env["vision"] = '{"verdict": "reject", "rule": "minor", "reason": "На фото ребёнок младше 14 лет."}'
    assert await _route_photo(9611) == "rejected"
    note = [c for c in fake.of("SendMessage") if int(c.chat_id) == 9611][-1]
    assert "младше 14" in note.text
    img = photo_env["calls"][-1][1]["content"][1]["image_url"]["url"]
    assert img.startswith("data:image/jpeg;base64,")


async def test_vision_ok_approves_even_without_nudenet(app_ready, fake, photo_env):
    photo_env["vision"] = '{"verdict": "ok", "reason": ""}'
    assert await _route_photo(9612) == "approved"


async def test_vision_unsure_goes_to_human(app_ready, fake, photo_env):
    photo_env["vision"] = '{"verdict": "unsure", "reason": "плохо видно"}'
    assert await _route_photo(9613) == "moderation"


async def test_vision_off_photo_without_nudenet_waits_for_human(app_ready, fake, photo_env, monkeypatch):
    from app import config
    monkeypatch.setattr(config, "LLM_VISION_MODEL", "")
    assert await _route_photo(9614) == "moderation"


async def test_vision_ping(app_ready, fake, photo_env):
    from app import llm
    photo_env["vision"] = "Зелёный"
    assert (await llm.ping_vision())[0] is True
    photo_env["vision"] = None  # модель ответила ошибкой — например, не принимает фото
    ok, info = await llm.ping_vision()
    assert ok is False and "не принимает" in info


async def test_vision_ping_detects_blind_model(app_ready, fake, photo_env):
    """API принял картинку, но модель её не видит и отвечает вслепую —
    это НЕ считается зрением."""
    from app import llm
    photo_env["vision"] = '{"verdict": "ok", "reason": ""}'
    ok, info = await llm.ping_vision()
    assert ok is False and "не видит" in info



async def test_startup_check_enables_vision_automatically(app_ready, fake, ai, monkeypatch):
    from app import config, llm
    monkeypatch.setattr(config, "LLM_VISION_MODEL", "")
    monkeypatch.setattr(config, "LLM_VISION_URL", config.LLM_API_URL)
    monkeypatch.setattr(config, "LLM_VISION_KEY", config.LLM_API_KEY)
    monkeypatch.setattr(llm, "_auto_vision_model", None)
    ai["answer"] = '{"verdict": "ok", "reason": ""}'
    ai["vision"] = "зелёный"
    report = await llm.startup_check()
    assert "видит фото" in report and llm.vision_enabled()

    ai["vision"] = '{"verdict": "ok", "reason": ""}'  # принимает, но не видит
    report = await llm.startup_check()
    assert "не видит" in report and not llm.vision_enabled()

    ai["vision"] = None  # модель фото не принимает
    report = await llm.startup_check()
    assert "не принимает фото" in report and not llm.vision_enabled()


async def test_ai_command_matches_startup_report(app_ready, fake, ai, monkeypatch):
    """/ai и отчёт при запуске говорят одно и то же про фото."""
    from app import config, llm
    from tests.conftest import ADMIN_ID
    from app.loader import bot
    monkeypatch.setattr(config, "LLM_VISION_MODEL", "")
    monkeypatch.setattr(config, "LLM_VISION_URL", config.LLM_API_URL)
    monkeypatch.setattr(config, "LLM_VISION_KEY", config.LLM_API_KEY)
    monkeypatch.setattr(llm, "_auto_vision_model", None)
    ai["answer"] = '{"verdict": "ok", "reason": ""}'

    async def fake_ping():
        return True, "работает, ответ за 0.1 с"
    monkeypatch.setattr(llm, "ping", fake_ping)
    ai["vision"] = "зелёный"
    await app_ready.feed_update(bot, H.message_update(ADMIN_ID, "/ai"))
    assert "✅ Фото: ИИ видит фото" in fake.of("EditMessageText")[-1].text
    ai["vision"] = '{"verdict": "ok", "reason": ""}'
    await app_ready.feed_update(bot, H.message_update(ADMIN_ID, "/ai"))
    assert "не видит" in fake.of("EditMessageText")[-1].text


async def test_startup_check_reports_dead_ai(app_ready, fake, ai):
    from app import llm
    ai["answer"] = None
    report = await llm.startup_check()
    assert report.startswith("❌")


async def test_daily_limit(monkeypatch):
    from app import llm
    from app.runtime_settings import SETTINGS
    monkeypatch.setitem(SETTINGS, "LLM_DAILY_LIMIT", 2)
    monkeypatch.setitem(llm._usage, "day", "")
    assert llm._take_quota() and llm._take_quota()
    assert not llm._take_quota()


async def test_http_402_alerts_admins(app_ready, fake, monkeypatch):
    """Настоящий HTTP-запрос: сервер отвечает 402 — админы узнают про баланс."""
    from aiohttp import web
    from app import alerts, config, llm
    from app.runtime_settings import SETTINGS

    async def handler(request):
        assert request.headers["Authorization"] == "Bearer sk-test"
        return web.json_response({"error": {"message": "Insufficient Balance"}}, status=402)

    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        monkeypatch.setattr(config, "LLM_API_URL", f"http://127.0.0.1:{port}/v1")
        monkeypatch.setattr(config, "LLM_API_KEY", "sk-test")
        monkeypatch.setitem(SETTINGS, "LLM_MODERATION", 1)
        monkeypatch.setitem(llm._down_until, "text", 0.0)
        sent = []

        async def fake_notify(text, key=None, cooldown=0):
            sent.append(text)
            return True

        monkeypatch.setattr(alerts, "notify_admins", fake_notify)
        assert await llm.moderate("🧑 кто знает парня") is None
        assert sent and "баланс" in sent[-1]
    finally:
        await runner.cleanup()


@pytest.mark.parametrize("text", [
    "👩 Что за тип @cheettas ?\nУвидела в комментах",
    "👩 Расскажите про Алину Старшинскую\nХочу познакомиться",
    "👩 работает завтра каток в мамоново?",
    "🧑\nпонравился мальчик, дайте юз!!",
])
async def test_reallife_posts_not_rejected_without_rule(app_ready, fake, ai, text):
    """Посты, которые ИИ раньше отклонял «по своему мнению»: без правила
    отказ не засчитывается."""
    ai["answer"] = '{"verdict": "reject", "reason": "Непонятно, о ком речь."}'
    _, status = await _route(9700 + len(text), text)
    assert status != "rejected"


async def test_admin_can_force_publish_rejected(app_ready, fake, ai):
    from app.database import get_post_status
    from app.loader import bot
    from tests.conftest import ADMIN_ID
    ai["answer"] = '{"verdict": "reject", "rule": "insult", "reason": "оскорбление"}'
    pid, status = await _route(9690, "🧑 кто знает этого парня, он странный какой-то")
    assert status == "rejected"
    await app_ready.feed_update(bot, H.callback_update(ADMIN_ID, f"force_pub_{pid}"))
    assert await get_post_status(pid) == "published"
    # Повторное нажатие ничего не ломает
    await app_ready.feed_update(bot, H.callback_update(ADMIN_ID, f"force_pub_{pid}"))
    assert await get_post_status(pid) == "published"
    # Обычный пользователь не может
    pid2, _ = await _route(9691, "🧑 кто знает этого парня, он странный какой-то тоже")
    await app_ready.feed_update(bot, H.callback_update(9691, f"force_pub_{pid2}"))
    assert await get_post_status(pid2) == "rejected"


async def test_publish_command_for_old_rejections(app_ready, fake, ai):
    from app.database import get_post_status
    from app.loader import bot
    from tests.conftest import ADMIN_ID
    ai["answer"] = '{"verdict": "reject", "rule": "insult", "reason": "оскорбление"}'
    pid, _ = await _route(9692, "🧑 расскажите про парня с автобусной остановки")
    await app_ready.feed_update(bot, H.message_update(ADMIN_ID, f"/publish {pid} 999999"))
    assert await get_post_status(pid) == "published"
    reply = fake.of("SendMessage")[-1].text
    assert f"#{pid} опубликован" in reply and "999999" in reply
    # Пользователю команда не видна
    await app_ready.feed_update(bot, H.message_update(9693, "/start"))
    await app_ready.feed_update(bot, H.message_update(9693, f"/publish {pid}"))
    assert "Не совсем понял" in fake.of("SendMessage")[-1].text


async def test_local_doubts_do_not_reject_when_ai_approves(app_ready, fake, ai, monkeypatch):
    """Раньше «сомнение» локальной модели сразу отклоняло пост. Теперь, если
    ИИ одобрил, пост публикуется."""
    from app import decision_engine, services
    real = decision_engine.evaluate

    async def doubtful(*a, **k):
        import dataclasses
        d = await real(*a, **k)
        return dataclasses.replace(d, blocked=True, learned=0.01)
    monkeypatch.setattr(services, "evaluate", doubtful)
    ai["answer"] = '{"verdict": "ok", "rule": "", "reason": ""}'
    _, status = await _route(9720, "👩 работает завтра каток в мамоново?")
    assert status == "approved"


async def test_recheck_restores_wrongly_rejected(app_ready, fake, ai):
    from app.database import get_post_status
    from app.loader import bot
    from tests.conftest import ADMIN_ID
    ai["answer"] = '{"verdict": "reject", "rule": "insult", "reason": "плохо"}'
    good, s1 = await _route(9721, "👩 Расскажите про Алину Старшинскую")
    bad, s2 = await _route(9722, "🧑 кто знает этого урода с остановки")
    assert s1 == s2 == "rejected"

    answers = {good: '{"verdict": "ok", "rule": "", "reason": ""}',
               bad: '{"verdict": "reject", "rule": "insult", "reason": "оскорбление"}'}

    async def per_post(messages, vision=False, quiet=False):
        text = messages[-1]["content"]
        return answers[good] if "Алину" in text else answers[bad]
    from app import llm
    llm_chat = llm._chat
    llm._chat = per_post
    try:
        before = len([c for c in fake.of("SendMessage") if int(c.chat_id) == 9722])
        await app_ready.feed_update(bot, H.message_update(ADMIN_ID, "/recheck 3"))
    finally:
        llm._chat = llm_chat
    assert await get_post_status(good) in ("approved", "published")
    assert await get_post_status(bad) == "rejected"
    # Повторно отклонённому автору ничего не пришло
    assert len([c for c in fake.of("SendMessage") if int(c.chat_id) == 9722]) == before
    report = fake.of("EditMessageText")[-1].text
    assert "Перепроверка" in report and f"#{good}" in report


async def test_ai_prompt_is_calibrated_by_channel_posts(app_ready, fake, ai):
    """ИИ получает примеры вышедших в канал постов и отказов модераторов."""
    import aiosqlite
    from app import llm
    from app.config import DB_NAME
    from app.database import create_post
    from tests.conftest import ADMIN_ID
    pub = await create_post(9730, "👩 кто катался вчера на горке в красной куртке", None)
    rej = await create_post(9731, "🧑 этот лох опять всех достал", None)
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE posts SET status='published', moderator_id=0 WHERE id=?", (pub,))
        await db.execute("UPDATE posts SET status='rejected', moderator_id=?, reject_reason='оскорбление' WHERE id=?",
                         (ADMIN_ID, rej))
        await db.commit()
    await llm._examples_block(force=True)
    ai["answer"] = '{"verdict": "ok", "rule": "", "reason": ""}'
    await _route(9732, "👩 кто знает девушку из парка вчера вечером")
    system = ai["calls"][-1][0]["content"]
    assert "кто катался вчера на горке" in system
    assert "этот лох опять всех достал → оскорбление" in system
    ok, bad = llm.examples_stats()
    assert ok >= 1 and bad >= 1


async def test_photo_status_line_is_honest(monkeypatch):
    from app import llm, moderation_photo
    monkeypatch.setattr(moderation_photo, "photo_detector_available", lambda: False)
    line = await llm.photo_status_line(False, "модель не принимает фото")
    assert "Фото проверить некому" in line and "ждать модераторов" in line
    monkeypatch.setattr(moderation_photo, "photo_detector_available", lambda: True)
    assert "NudeNet" in await llm.photo_status_line(False, "модель не принимает фото")
    assert "ИИ видит фото" in await llm.photo_status_line(True, "видит фото")
