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

    async def fake_chat(messages):
        holder["calls"].append(messages)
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
    assert _parse('Вот ответ:\n```json\n{"verdict":"REJECT","reason":"травля"}\n```') == ("reject", "травля")
    assert _parse("не знаю") is None
    assert _parse('{"verdict": "maybe"}') is None


async def test_ai_rejects_with_its_reason(app_ready, fake, ai):
    ai["answer"] = '{"verdict": "reject", "reason": "В посте есть оскорбления."}'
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
    _, status = await _route(9605, "🧑 продам велосипед, кто купит")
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
