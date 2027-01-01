import os, sys
from datetime import datetime, timedelta, timezone
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("AUTOMATION_CONTACT_USERNAME", "@ownername")
import bot, core

BASE = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)

def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]

def no_emoji(texts):
    return all(not any(ord(c) > 0x2500 for c in x) for x in texts)

# ---------------------------------------------------------------- templates
def test_templates_help_explains_everything():
    text = bot.TEMPLATES_HELP_TEXT
    for needle in ("وش فكرتها؟", "مثال", "كيف يعمل المحرك؟",
                   "منشور 3 من 15 في كهربيديا",
                   "[العنوان]", "[القناة]", "[التاريخ]", "[الرقم]",
                   "[العدد]", "ما تحتاج تكتب أقواسًا",
                   "متى يفيدك؟", "كيف تنشئ قالبًا؟", "كيف تستخدمه؟",
                   "تطبيق قالب", "اختر قالبًا للدفعة",
                   "استخدام في منشور جديد"):
        assert needle in text, needle
    for brace in ("{title}", "{channel}", "{date}", "{n}", "{total}"):
        assert brace not in text, brace
    assert len(text) < 3500

def test_example_template_created_once(monkeypatch):
    saved = {}
    monkeypatch.setattr(bot.store, "list",
                        lambda name: list(saved.values()))
    monkeypatch.setattr(bot.store, "put",
                        lambda name, key, doc: saved.__setitem__(key, doc))
    doc, created = bot.create_example_template(7)
    assert created and doc["body"] == bot.TEMPLATE_EXAMPLE_BODY
    again, created2 = bot.create_example_template(7)
    assert not created2 and again["id"] == doc["id"] and len(saved) == 1
    rendered = core.render_template(doc["body"], {
        "title": "درس", "channel": "كهربيديا", "date": "2027-01-05",
        "n": 3, "total": 15})
    assert "منشور 3 من 15 في كهربيديا" in rendered

# ---------------------------------------------------------------- log
def make_logs(n=25):
    logs = []
    for i in range(n):
        logs.append({
            "channel_id": -1001 if i % 2 == 0 else -1002,
            "channel_title": "كهربيديا" if i % 2 == 0 else "Idioms",
            "type": "photo" if i % 3 else "video",
            "status": "failed" if i % 5 == 0 else "published",
            "error": "boom" if i % 5 == 0 else "",
            "published_at": core.iso(BASE - timedelta(days=i % 3, hours=i)),
            "created_by": 7})
    return logs

def test_log_grouped_filtered_paginated():
    logs = make_logs()
    page1 = bot.format_log_page(logs, "all", "", 1, now=BASE)
    assert page1["pages"] == 3 and page1["total"] == 25
    assert "سجل النشر" in page1["text"]
    assert "الإجمالي: 25 | ناجح: 20 | فاشل: 5" in page1["text"]
    assert "صفحة 1 من 3" in page1["text"]
    assert "اليوم" in page1["text"] or "أمس" in page1["text"]
    failed = bot.format_log_page(logs, "failed", "", 1, now=BASE)
    assert failed["total"] == 5 and "الفاشل فقط" in failed["text"]
    assert "سبب الفشل: boom" in failed["text"]
    assert not any(line.endswith("| ناجح")
                   for line in failed["text"].splitlines())
    channel = bot.format_log_page(logs, "all", "-1001", 1, now=BASE)
    assert channel["total"] == 13 and "القناة: كهربيديا" in channel["text"]
    assert "Idioms" not in channel["text"]
    last = bot.format_log_page(logs, "all", "", 99, now=BASE)
    assert last["page"] == 3
    empty = bot.format_log_page(logs, "failed", "-9999", 1, now=BASE)
    assert "لا توجد نتائج" in empty["text"]

def test_log_markup_filters_and_pagination_no_emoji():
    labs = labels(bot.log_markup("failed", 2, 3))
    for needle in ("الكل", "الناجح", "الحالي: الفاشل", "حسب القناة",
                   "تصفير الفلاتر", "السابق", "صفحة 2 من 3", "التالي",
                   "الرجوع"):
        assert needle in labs, needle
    assert no_emoji(labs)
    first = labels(bot.log_markup("all", 1, 1))
    assert "السابق" not in first and "التالي" not in first

# ---------------------------------------------------------------- stats
def test_stats_neat_totals_and_per_channel():
    channels = [{"chat_id": -1, "title": "كهربيديا"},
                {"chat_id": -2, "title": "Idioms", "paused": True}]
    posts = [
        {"channel_id": -1, "status": "pending",
         "scheduled_at": core.iso(BASE + timedelta(days=2))},
        {"channel_id": -1, "status": "pending",
         "scheduled_at": core.iso(BASE + timedelta(days=1))},
        {"channel_id": -1, "status": "published",
         "scheduled_at": core.iso(BASE)},
        {"channel_id": -1, "status": "failed",
         "scheduled_at": core.iso(BASE)},
        {"channel_id": -1, "status": "skipped_duplicate",
         "scheduled_at": core.iso(BASE)},
        {"channel_id": -2, "status": "published",
         "scheduled_at": core.iso(BASE)},
    ]
    logs = [{"channel_id": -1, "status": "published",
             "published_at": core.iso(BASE)}]
    stats = core.compute_stats(posts, logs, channels)
    assert stats["totals"] == {"pending": 2, "published": 2, "failed": 1}
    text = bot.format_stats(stats, channels, {"-1": 1234})
    for needle in ("الإحصائيات", "الإجمالي (2 قناة)", "مجدول قادم: 2",
                   "منشور: 2", "فاشل: 1", "مكرر تم تخطيه: 1",
                   "نسبة نجاح النشر: 66%", "حسب القناة",
                   "1. كهربيديا", "المشتركون: 1234",
                   "2. Idioms (موقوفة مؤقتًا)", "المشتركون: غير متاح",
                   "آخر نشر:", "أقرب منشور قادم:"):
        assert needle in text, needle
    assert text.index("الإجمالي") < text.index("حسب القناة")
    empty = bot.format_stats(core.compute_stats([], [], []), [])
    assert "ما عندك قنوات بعد" in empty

# ---------------------------------------------------------------- media
def make_media():
    items = []
    for i in range(10):
        items.append({"id": f"m{i}", "caption": f"درس المحرك {i}",
                      "content": {"type": "photo"},
                      "created_at": core.iso(BASE + timedelta(hours=i)),
                      "added_by": 7})
    items.append({"id": "v1", "caption": "مقطع الثلاجة",
                  "content": {"type": "video"},
                  "created_at": core.iso(BASE), "added_by": 7})
    items.append({"id": "d1", "caption": "",
                  "content": {"type": "document",
                              "file_name": "catalog.pdf"},
                  "created_at": core.iso(BASE), "added_by": 7})
    return items

def test_media_help_explains_everything():
    text = bot.MEDIA_HELP_TEXT
    for needle in ("وش فكرتها؟", "مثال:", "كيف تضيف؟", "رفع للمكتبة",
                   "كيف تستخدم عنصرًا؟", "جدولة من المكتبة", "بحث",
                   "معرف الملف في تلجرام", "احتفظ بملفاتك الأصلية"):
        assert needle in text, needle
    assert len(text) < 3500

def test_media_filter_search_pagination():
    items = make_media()
    all_page = bot.filter_media(items, "all", "", 1)
    assert all_page["total"] == 12 and all_page["pages"] == 2
    assert all_page["counts"] == {"all": 12, "photo": 10, "video": 1,
                                  "animation": 0, "document": 1}
    # grouped by type: photos first, newest photo first
    assert all_page["items"][0]["id"] == "m9"
    assert all(m["content"]["type"] == "photo"
               for m in all_page["items"])
    page2 = bot.filter_media(items, "all", "", 2)
    assert [m["id"] for m in page2["items"]] == ["m1", "m0", "v1", "d1"]
    videos = bot.filter_media(items, "video", "", 1)
    assert [m["id"] for m in videos["items"]] == ["v1"]
    search = bot.filter_media(items, "all", "المحرك 3", 1)
    assert [m["id"] for m in search["items"]] == ["m3"]
    by_name = bot.filter_media(items, "document", "catalog", 1)
    assert [m["id"] for m in by_name["items"]] == ["d1"]
    none = bot.filter_media(items, "photo", "ثلاجة", 1)
    assert none["total"] == 0 and none["items"] == []
    label = bot.media_label(items[0])
    assert label.startswith("صورة | درس المحرك 0 |")
    assert no_emoji([label])
