import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("AUTOMATION_CONTACT_USERNAME", "@ownername")
import bot, core

BASE = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


def same_day_photos():
    # Khaled's screenshot: two same-day photos, no caption, identical
    # buttons. One has a topic, times differ by minutes.
    return [
        {"id": "p1", "caption": "", "topic": "كهرباء",
         "content": {"type": "photo", "file_id": "file1"},
         "created_at": core.iso(BASE), "added_by": 7},
        {"id": "p2", "caption": "",
         "content": {"type": "photo", "file_id": "file2"},
         "created_at": core.iso(BASE + timedelta(minutes=7)),
         "added_by": 7},
        {"id": "p3", "caption": "درس المحرك الكهربائي الكبير",
         "topic": "كهرباء",
         "content": {"type": "photo", "file_id": "file3"},
         "created_at": core.iso(BASE + timedelta(minutes=7)),
         "added_by": 7},
    ]


def test_same_day_no_caption_labels_are_distinct():
    labels = bot.media_labels(same_day_photos(), "Asia/Riyadh", "ar")
    assert len(set(labels)) == 3, labels
    assert labels[0].startswith("صورة 1 | بدون وصف (كهرباء) | 30-12 ")
    assert labels[1].startswith("صورة 2 | بدون وصف | 30-12 ")
    # hour separates same-day items (15:00 vs 15:07 Riyadh)
    assert "3:00 مساءً" in labels[0] and "3:07 مساءً" in labels[1]
    assert labels[2].startswith("صورة 3 | درس المحرك")
    assert "(كهرباء)" in labels[2]


def test_media_labels_english():
    labels = bot.media_labels(same_day_photos(), "Asia/Riyadh", "en")
    assert labels[0].startswith("Photo 1 | no caption")
    assert "3:00 pm" in labels[0]
    assert len(set(labels)) == 3


def test_single_label_keeps_old_shape_with_time():
    label = bot.media_label(same_day_photos()[2])
    assert label.startswith("صورة | درس المحرك")
    assert "30-12" in label and "مساءً" in label


def _fake_context(items, monkeypatch):
    monkeypatch.setattr(bot.store, "list", lambda name: list(items))
    monkeypatch.setattr(bot, "visible", lambda doc, uid, key: True)
    monkeypatch.setattr(bot, "user_language", lambda uid: "ar")
    monkeypatch.setattr(bot, "user_timezone", lambda uid: "Asia/Riyadh")
    sent = []

    async def send_photo(chat_id, file_id, caption=None,
                         reply_markup=None):
        sent.append((chat_id, file_id, caption, reply_markup))
        return SimpleNamespace(message_id=len(sent), chat_id=chat_id)

    context = SimpleNamespace(
        user_data={"batch_media_selected": ["p2"]},
        bot=SimpleNamespace(send_photo=send_photo))
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=7),
        effective_chat=SimpleNamespace(id=99))
    return update, context, sent


def test_picker_buttons_numbered_with_preview_and_done(monkeypatch):
    items = same_day_photos()
    _update, context, _sent = _fake_context(items, monkeypatch)
    text, markup = bot.library_picker_screen(context, 7, "batch")
    buttons = [(b.text, b.callback_data)
               for row in markup.inline_keyboard for b in row]
    texts = [t for t, _ in buttons]
    # newest first: p2 (selected) is صورة 1, oldest p1 is صورة 3
    assert any(t.startswith("[x] صورة 1 | بدون وصف |") for t in texts), texts
    assert any(t.startswith("[ ] صورة 3 | بدون وصف (كهرباء) |")
               for t in texts), texts
    assert ("معاينة العناصر بصورها", "media_preview:batch") in buttons
    assert any(t.startswith("تم، أضف المحدد (1)") for t in texts)
    assert texts[-1] == "الرجوع"
    assert "صورة 1" in text


def test_previews_send_each_photo_with_select_button(monkeypatch):
    items = same_day_photos()
    update, context, sent = _fake_context(items, monkeypatch)
    shown = {}

    async def fake_picker(update, context, mode, notice="",
                          fresh=False):
        shown.update(mode=mode, notice=notice, fresh=fresh)

    monkeypatch.setattr(bot, "show_library_picker", fake_picker)
    asyncio.run(bot.send_library_previews(update, context, "batch"))
    # newest first, each photo itself with numbered caption + button
    assert [s[1] for s in sent] == ["file2", "file3", "file1"], sent
    for _chat, _file, caption, markup in sent:
        assert caption.startswith("صورة "), caption
        button = markup.inline_keyboard[0][0]
        assert "اختيار صورة" in button.text
        assert button.callback_data.startswith(
            "batch_media_toggle_preview:")
    selected_button = [s[3].inline_keyboard[0][0].text for s in sent
                       if s[1] == "file2"][0]
    assert selected_button.startswith("[x]"), selected_button
    assert shown["mode"] == "batch" and shown["fresh"] is True
    assert "3 عنصر" in shown["notice"]
