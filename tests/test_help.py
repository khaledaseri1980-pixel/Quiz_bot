import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("AUTOMATION_CONTACT_USERNAME", "@ownername")
import bot

def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]

def test_main_menu_core_only_help_in_commands_no_emoji():
    labs = labels(bot.main_menu("owner"))
    assert "المساعدة" not in labs and "للإعلانات" in labs
    assert "help" in [c.command for c in bot.bot_commands("ar")]
    assert all(not any(ord(c) > 0x2500 for c in x) for x in labs)

def test_help_menu_guide_and_contact():
    labs = labels(bot.help_menu())
    assert "شرح الاستخدام" in labs and "تواصل معنا" in labs
    urls = [b.url for row in bot.help_menu().inline_keyboard for b in row if b.url]
    assert "https://t.me/ownername" in urls

def test_normalize_contact_url_usernames():
    n = bot.normalize_contact_url
    assert n("ownername") == "https://t.me/ownername"
    assert n("@ownername") == "https://t.me/ownername"
    assert n("  @Owner_Name1 ") == "https://t.me/Owner_Name1"
    assert n("https://t.me/ownername") == "https://t.me/ownername"
    assert n("http://telegram.me/@ownername") == "https://t.me/ownername"
    assert n("t.me/ownername") == "https://t.me/ownername"
    assert n("tg://resolve?domain=ownername") == "https://t.me/ownername"

def test_normalize_contact_url_numeric_id_link():
    n = bot.normalize_contact_url
    assert n("tg://user?id=123456789") == "tg://user?id=123456789"
    assert n("tg://user?id=abc") == ""
    assert n("tg://user?id=") == ""

def test_normalize_contact_url_rejects_numbers_and_junk():
    n = bot.normalize_contact_url
    # Bare numeric id / phone must never become https://t.me/<number>
    assert n("123456789") == ""
    assert n("+966500000000") == ""
    assert n("0500000000") == ""
    assert n("https://t.me/123456789") == ""
    assert n("@ab") == ""            # too short for a username
    assert n("owner name") == ""     # spaces
    assert n("") == "" and n("   ") == ""

def test_contact_env_number_falls_back(monkeypatch):
    monkeypatch.delenv("AUTOMATION_CONTACT_URL", raising=False)
    monkeypatch.delenv("AUTOMATION_ADS_URL", raising=False)
    monkeypatch.delenv("AUTOMATION_ADS_USERNAME", raising=False)
    monkeypatch.setenv("AUTOMATION_CONTACT_USERNAME", "123456789")
    assert bot.contact_url() == ""
    assert bot.ads_url() == ""
    monkeypatch.setenv("AUTOMATION_CONTACT_USERNAME", "@ownername")
    assert bot.contact_url() == "https://t.me/ownername"
    assert bot.ads_url() == "https://t.me/ownername"
    monkeypatch.setenv("AUTOMATION_ADS_USERNAME", "tg://user?id=987654321")
    assert bot.ads_url() == "tg://user?id=987654321"

def test_help_image_in_package():
    assert os.path.isfile(bot.HELP_IMAGE)
    assert os.path.getsize(bot.HELP_IMAGE) > 10000
    with open(bot.HELP_IMAGE, "rb") as fh:
        head = fh.read(12)
    assert head[:4] == b"RIFF" and head[8:12] == b"WEBP"

def test_help_guide_sends_image_with_text_steps():
    import asyncio
    sent = {}
    class Msg:
        message_id = 7
        chat_id = 42
    class Query:
        message = Msg()
        async def edit_message_media(self, media, reply_markup=None):
            sent["media"] = media
            sent["head"] = media.media.input_file_content[:12]
            sent["markup"] = reply_markup
            return Msg()
    class Update:
        callback_query = Query()
    class Context:
        user_data = {}
    asyncio.run(bot.show_help_guide(Update(), Context()))
    media = sent["media"]
    assert sent["head"][:4] == b"RIFF"  # the help image itself
    caption = media.caption
    assert caption == bot.HELP_GUIDE_TEXT
    assert len(caption) <= 1024  # Telegram photo caption limit
    for step in ("1.", "2.", "3.", "4.", "5.", "6.", "7.", "8."):
        assert step in caption
    assert "أدمن" in caption and "تأكيد الجدولة" in caption
    labs = labels(sent["markup"])
    assert "تواصل معنا" in labs and "الرجوع للمساعدة" in labs
