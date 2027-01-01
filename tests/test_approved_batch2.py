"""Approved items 4 and 5."""
import ai_assistant
import bot


def test_all_channels_spelling_variants():
    for text in ("انشر في الكل", "انشر بكل القنوات", "لجميع قنواتى",
                 "كل القَنَوات", "كل قنواتي"):
        assert ai_assistant.wants_all_channels(text), text
    assert not ai_assistant.wants_all_channels("انشر في قناة الأخبار")
    assert ai_assistant._channel_negated("الا قناه الاخبار", "قناة الأخبار")


def test_privacy_names_the_ai_provider():
    assert "Google Gemini" in bot.PRIVACY_TEXT
    assert "Google Gemini" in bot.PRIVACY_TEXT_EN
    assert len(bot.PRIVACY_TEXT) < 4096 and len(bot.PRIVACY_TEXT_EN) < 4096


def test_owner_snapshot_never_serves_another_store(tmp_path, monkeypatch):
    import asyncio
    import store as store_module
    first = store_module.JsonStore(str(tmp_path / "a.json"))
    monkeypatch.setattr(bot, "store", first)
    asyncio.run(bot.owner_snapshot(force=True))
    assert bot._OWNER_SNAPSHOT["store"] is first
    second = store_module.JsonStore(str(tmp_path / "b.json"))
    second.put("payments", "c1", {"id": "c1", "stars": 5})
    monkeypatch.setattr(bot, "store", second)
    data = asyncio.run(bot.owner_snapshot())
    assert len(data["collections"]["payments"]) == 1
