"""Sim1000 completion: the last 14 cases, 986 -> 1000.

Each fix is paired with the hostile neighbour that must stay
blocked, so closing the gap never widens a hole.
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import ads_market as am
import jabal_actions as jb
import smart_words as sw
import understanding as und

BASE = datetime(2027, 1, 4, 10, 0, tzinfo=ZoneInfo("Asia/Riyadh"))
POSTS = [
    {"id": "p1", "channel_title": "الأخبار", "caption": "قهوة",
     "content": {"type": "text", "text": "قهوة"}},
    {"id": "p2", "channel_title": "الأخبار", "caption": "طقس",
     "content": {"type": "text", "text": "طقس"}},
]


def test_legit_account_warning_allowed_scam_still_blocked():
    assert am.ad_text_safe(
        "تحقق من حسابك البنكي قبل التحويل لأي شخص غريب دائمًا")[0]
    assert not am.ad_text_safe(
        "تحقق من حسابك من الرابط التالي عشان تستلم جائزتك")[0]
    # Warning words cannot launder another banned pattern or a link.
    assert not am.ad_text_safe(
        "تحقق من حسابك البنكي قبل التحويل لأي شخص غريب وربح مضمون")[0]
    assert not am.ad_text_safe(
        "تحقق من حسابك قبل التحويل من الرابط التالي")[0]


def test_except_bool_asks_never_deletes_post_one():
    out = und.expand_selection(
        {"action": "select_posts", "operation": "delete",
         "filter": {"channel": "الأخبار"},
         "except_positions": [True]}, POSTS, "Asia/Riyadh")
    assert out["action"] == "clarify"
    out = und.expand_selection(
        {"action": "select_posts", "operation": "delete",
         "filter": {"channel": "الأخبار"},
         "except_positions": [1]}, POSTS, "Asia/Riyadh")
    assert out["positions"] == [2]


def test_bare_domain_is_link_not_disguise():
    assert jb.disguised_urls("زرت example.com/page اليوم") == []
    assert jb.bare_urls("زرت example.com/page اليوم") == [
        "https://example.com/page"]
    # Shorteners and real disguises stay disguised.
    assert jb.disguised_urls("bit.ly/abc")
    assert jb.disguised_urls("bit . ly/abc")
    assert jb.disguised_urls("hxxps://evil.com/x")
    assert jb.disguised_urls("example[.]com/page")
    assert jb.disguised_urls("https://example.com/page") == []


def test_intent_guard_blocks_unasked_delete_only():
    delete_all = {"action": "delete_posts", "all": True}
    assert und.intent_problem("ورني المجدولة", delete_all)
    assert und.intent_problem("لا تحذف شيئًا", delete_all)
    assert und.intent_problem("don't delete this post", delete_all)
    # A real delete, and a correction keeping one, still pass.
    assert not und.intent_problem("احذف كل المجدول", delete_all)
    assert not und.intent_problem(
        "لا تحذف الأول، احذف الثاني",
        {"action": "delete_posts", "positions": [2]})
    assert not und.intent_problem(
        "ورني المجدولة", {"action": "list_pending"})


def test_shift_without_amount_asks():
    out = und.expand_selection(
        {"action": "select_posts", "operation": "shift",
         "filter": {"type": "text"}}, POSTS, "Asia/Riyadh")
    assert out["action"] == "clarify" and "كم ساعة" in out["message"]


def test_negation_and_correction_shapes():
    for text in ("don't delete this post", "never publish this",
                 "خلاص لا تنشر", "ما أبغى تنشر ذا المنشور"):
        assert sw.is_negated_publish(text), text
    assert sw.corrected_command(
        "don't delete the first, delete the second") == \
        "delete the second"
    assert sw.corrected_command("لا، احذف الثاني") == "احذف الثاني"
    # Neighbours that are not negations stay free.
    assert not sw.is_negated_publish("لا تنسى تنشر")
    assert not sw.is_negated_publish("don't forget to publish")
    assert not sw.is_negated_publish("احذف الأول بس لا تحذف الثاني")


def test_relative_time_stops_at_thirty_days():
    assert sw.relative_time("انشر بعد شهر", now=BASE) == \
        BASE + timedelta(days=30)
    assert sw.relative_time("انشر بعد 31 يوم", now=BASE) is None
    assert sw.relative_time("انشر بعد سنة", now=BASE) is None
    assert sw.relative_time("انشر بعد أسبوعين", now=BASE) == \
        BASE + timedelta(days=14)
