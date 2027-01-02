"""Sim 2027-01-02 00:58: understanding / pending_state / glossary."""
import json
import time

import glossary
import pending_state
import understanding as u

POSTS = [
    {"id": "a", "channel_title": "أخبار الرياضة", "caption": "مباراة",
     "content": {"type": "photo"},
     "scheduled_at": "2027-01-08T17:00:00+00:00"},
    {"id": "b", "channel_title": "مطبخ", "caption": "قهوة",
     "content": "نص خام", "scheduled_at": "2027-01-09T17:00:00+00:00"},
]


class FakeStore:
    def __init__(self, rec=None):
        self.rec = rec or {}
        self.puts = []

    def get(self, c, i):
        return self.rec

    def put(self, c, i, d):
        self.puts.append(d)
        self.rec = d


def test_channel_match_ignores_definite_article():
    out = u.expand_selection(
        {"action": "select_posts", "operation": "delete",
         "filter": {"channel": "الأخبار", "type": "photo"}},
        POSTS, "Asia/Riyadh")
    assert out == {"action": "delete_posts", "positions": [1]}


def test_malformed_posts_and_actions_never_crash():
    assert u.post_text(POSTS[1]) == "قهوة"
    assert u.post_text({"content": "نص"}) == "نص"
    assert u.weekday(12345, "Asia/Riyadh") == "-"
    assert u.summary_line({"action": "delete_posts", "post_ids": ["a"]},
                          [{"caption": "x"}], "Asia/Riyadh") == ""
    from datetime import datetime, timezone
    assert u.problem_with({"action": "compound", "steps": ["x"]}, POSTS,
                          datetime.now(timezone.utc), "Asia/Riyadh")
    out = u.expand_selection(
        {"action": "select_posts", "operation": "delete",
         "filter": {"channel": "الأخبار"}, "except_positions": [True]},
        POSTS, "Asia/Riyadh")
    # except=[True] is junk (True == 1): ask, never delete post 1.
    assert out["action"] == "clarify"


def test_alias_empty_and_chained_never_expand():
    assert "مسربة" not in u.apply_aliases(
        "انشر في قناة  الآن", {"": "-1"}, {"-1": "قناة مسربة"})
    out = u.apply_aliases("انشر في قناة أ الآن",
                          {"أ": "-1", "ب": "-2"},
                          {"-1": "قناة ب", "-2": "قناة الهدف"})
    assert "الهدف" not in out
    assert u.apply_aliases("انشر في قناة ع الآن", {"ع": "-9"},
                           {"-1": "قناتي"}) == "انشر في قناة ع الآن"


def test_corrupt_pending_record_never_sticks_user():
    pending_state._seen.pop(8, None)
    store = FakeStore({"data": "{ليس json", "saved_at": time.time()})
    assert pending_state.begin(store, 8, {}) is True
    pending_state._seen.pop(20, None)
    store = FakeStore({"data": json.dumps(
        {"ai_plan": {"a": 1}, "_plan_age": "قديم"}), "saved_at": "أمس"})
    ud = {}
    assert pending_state.begin(store, 20, ud) is True
    # Unknown plan age restores already expired, never immortal.
    assert ud["ai_plan"] == {"a": 1}
    assert time.monotonic() - ud["ai_plan_at"] > 600


def test_pending_save_scrubs_secret_named_keys():
    store = FakeStore()
    pending_state.end(store, 15, {"ai_plan": {"a": 1},
                                  "api_key": "SECRET",
                                  "nested": {"bot_token": "SECRET2"}})
    assert "SECRET" not in store.puts[-1]["data"]


def test_glossary_hints_do_not_conflict():
    hints = glossary.hints("انشر آخر الليل")
    assert "23:30" in hints and "21:00" not in hints
    hints = glossary.hints("drop it now please")
    assert "publish now" in hints and "= delete" not in hints
    assert u.is_harder("مو كل منشورات الجمعة إلا الأول") is False
