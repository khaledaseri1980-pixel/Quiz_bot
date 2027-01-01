import asyncio, os, sys
from types import SimpleNamespace
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot, core

def test_missing_text_lists_each_missing_channel():
    missing = list(core.FORCED_JOIN_CHANNELS)
    text = bot.forced_join_text(missing, "ar", just_checked=True)
    assert "باقي ما اشتركت" not in text
    assert ("لم تشترك في: Daily English Idioms | تعبير إنجليزي يومي "
            "(@EnglishIdiomDaily)") in text
    assert "لم تشترك في: كهربيديا | موسوعة الكهرباء (@Kahrabidia)" in text
    # Only missing channels are listed as not joined.
    one = bot.forced_join_missing_text([core.FORCED_JOIN_CHANNELS[1]], "ar")
    assert one == "- لم تشترك في: كهربيديا | موسوعة الكهرباء (@Kahrabidia)"
    assert "@EnglishIdiomDaily" not in one
    en = bot.forced_join_text(missing, "en", just_checked=True)
    assert "You have not joined: كهربيديا | موسوعة الكهرباء (@Kahrabidia)" in en

class FakeMember:
    def __init__(self, status): self.status = status; self.is_member = status == "member"

class FakeBot:
    def __init__(self, joined): self.joined = joined
    async def get_chat_member(self, chat, uid):
        return FakeMember("member" if chat[1:] in self.joined else "left")

def _missing(joined):
    ctx = SimpleNamespace(bot=FakeBot(joined), application=None)
    return asyncio.run(bot.missing_forced_channels(ctx, 999001))

def test_missing_channels_detection():
    assert [c["username"] for c in _missing(set())] == \
        ["EnglishIdiomDaily", "Kahrabidia"]
    assert [c["username"] for c in _missing({"Kahrabidia"})] == \
        ["EnglishIdiomDaily"]
    assert _missing({"EnglishIdiomDaily", "Kahrabidia"}) == []
