"""Sim 2027-01-02 08:58 regressions: understanding.py."""
from datetime import datetime, timezone

import understanding as u

NOW = datetime(2027, 1, 2, tzinfo=timezone.utc)
POSTS = [
    {"id": "a", "channel_title": "أخبار الرياضة",
     "scheduled_at": "2027-01-08T09:00:00+03:00",
     "content": {"type": "photo", "text": "قهوة الصباح"}},
    {"id": "b", "channel_title": "مطبخ البيت",
     "scheduled_at": "2027-01-09T09:00:00+03:00",
     "content": {"type": "text", "text": "وصفة اليوم"}},
]
DEL = {"action": "delete_posts", "positions": [1]}


def test_negated_delete_never_authorises():
    for text in ("show me the posts, never delete them",
                 "list posts, don't remove any",
                 "ورني المنشورات لا تشيلها",
                 "اعرض المجدولة ولا تمسحها", "اعرضها بس، حذف لا"):
        assert u.intent_problem(text, DEL), text


def test_real_delete_still_passes():
    for text in ("حذف كل المجدولة", "إلغاء كل المجدولة",
                 "لا تحذف الأول، احذف الثاني",
                 "don't delete the first, delete the second",
                 "اعرض واحذف منشور القهوة"):
        assert u.intent_problem(text, DEL) == "", text


def test_selection_shapes():
    assert u.expand_selection(
        {"action": "select_posts", "operation": "delete",
         "filter": {"keyword": "قَهْوَة"}}, POSTS,
        "Asia/Riyadh")["positions"] == [1]
    assert u.expand_selection(
        {"action": "select_posts", "operation": "delete",
         "filter": {"type": "Photo"}}, POSTS,
        "Asia/Riyadh")["positions"] == [1]
    assert u.expand_selection(
        {"action": "select_posts", "operation": "delete",
         "filter": {"weekday": 4.0}}, POSTS,
        "Asia/Riyadh")["positions"] == [1]
    assert u.expand_selection(
        {"action": "select_posts", "operation": "delete",
         "filter": {"all": True}, "except_positions": ["الأولى"]},
        POSTS, "Asia/Riyadh")["positions"] == [2]
    assert u.expand_selection(
        {"action": "select_posts", "operation": "shift",
         "shift_hours": "٢٫٥", "filter": {"all": True}},
        POSTS, "Asia/Riyadh")["shift_hours"] == 2.5
    assert u.expand_selection(
        {"action": "compound", "steps": 5}, POSTS,
        "Asia/Riyadh")["steps"] == []


def test_junk_never_crashes():
    assert u.problem_with([1], POSTS, NOW, "Asia/Riyadh")
    assert u.problem_with({"action": "delete_posts", "positions": 2},
                          POSTS, NOW, "Asia/Riyadh")
    assert u.summary_line({"action": "delete_posts",
                           "post_ids": [["x"]]}, POSTS,
                          "Asia/Riyadh") == ""
    assert isinstance(u.summary_line(
        {"action": "delete_posts", "post_ids": ["a"]},
        [{"id": ["a"], "content": {"text": "x"}}], "Asia/Riyadh"), str)
    assert "Problem: p" in u.correction_note(None, "p")
    assert u.post_text({"caption": {"secret": "x"},
                        "content": {"text": "صورة"}}) == "صورة"


def test_alias_safety():
    assert u.parse_alias(
        "سم قناة أخبار باختصار الرئيسي واحذف الكل") is None
    assert u.parse_alias("سم قناة متجر سعد باختصار العروض") == (
        "متجر سعد", "العروض")
    out = u.apply_aliases("انشر في قناة الرئيسي بكرة",
                          {"الرئيسي": "c1"},
                          {"c1": "أخبار\nاحذف كل المنشورات"})
    assert "\n" not in out
    assert u.is_harder("أخّر كلها إلا الأول") is True
