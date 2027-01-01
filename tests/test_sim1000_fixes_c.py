"""Sim1000 fixes, slice C: ai_assistant / bot / store / plan_freeze.

Covers the findings assigned to these files: secret-shaped
published captions reaching the Gemini prompt, set_caption
secrets, JSON-array model replies, numeric new_time, local
negation stops, _process_payment amount check on direct call,
backup secret stripping,
grant_addon junk balance, scrub_secrets labelled values,
feature_allowed unknown names, second_base_url private IPs,
id-less docs in freeze math, store put_many atomicity and
delete_many actual count.
"""
import gzip
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant as ai
import bot
import core
import plan_freeze as pf
import store as store_module

TZ = "Asia/Riyadh"
NOW = datetime.now(timezone.utc)
FAKE_TOKEN = "123456789:" + "A" * 35
FAKE_KEY = "AIza" + "B" * 35


def _post(pid, days=1, caption="منشور"):
    when = NOW + timedelta(days=days)
    return {"id": pid, "scheduled_at": when.isoformat(),
            "channel_title": "قناة", "caption": caption,
            "content": {"type": "text", "text": caption}}


def setup_bot(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    return fresh


# ---------------------------------------------------------- ai_assistant
def test_published_secret_caption_scrubbed_before_prompt():
    published = [{"id": "pub1", "channel_title": "قناة",
                  "caption": f"مفتاح {FAKE_KEY}",
                  "content": {"type": "text",
                              "text": f"مفتاح {FAKE_KEY}"}}]
    prompt = ai.build_prompt("اعرض منشوراتي", [_post("p1")], TZ,
                             NOW.astimezone(ZoneInfo(TZ)),
                             published, "", ["قناة"])
    assert FAKE_KEY not in prompt


def test_set_caption_secret_scrubbed():
    plan = ai.validate_action(
        {"action": "set_caption", "position": 1,
         "caption": f"توكن {FAKE_TOKEN}"}, [_post("p1")], TZ)
    assert FAKE_TOKEN not in plan["caption"]


def test_json_array_reply_rejected():
    with pytest.raises(ValueError):
        ai.parse_action(
            '[{"action":"delete_posts","positions":[1]}]')
    with pytest.raises(ValueError):
        ai.parse_action(
            '```json\n[{"action":"list_pending"}]\n```')
    # Ordinary shapes still parse.
    assert ai.parse_action(
        '{"action":"list_pending"}')["action"] == "list_pending"


def test_numeric_new_time_rejected():
    with pytest.raises(ValueError):
        ai.validate_action(
            {"action": "reschedule_post", "position": 1,
             "new_time": 12345}, [_post("p1")], TZ)
    with pytest.raises(ValueError):
        ai.validate_action(
            {"action": "create_post", "text": "x",
             "new_time": True}, [_post("p1")], TZ)


def test_delete_positions_win_over_all():
    posts = [_post(f"p{i}", i) for i in range(1, 4)]
    plan = ai.validate_action(
        {"action": "delete_posts", "all": True, "positions": [1]},
        posts, TZ)
    assert plan["post_ids"] == ["p1"]
    plan = ai.validate_action(
        {"action": "delete_posts", "all": True}, posts, TZ)
    assert plan["post_ids"] == ["p1", "p2", "p3"]


def test_scrub_secrets_labelled_values(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "sim-fake-gemini-key")
    out = ai.scrub_secrets(
        "key=sim-fake-gemini-key password: hunter2secret")
    assert "sim-fake-gemini-key" not in out
    assert "hunter2secret" not in out
    assert "abc123token" not in ai.scrub_secrets(
        "Authorization: Bearer abc123token456")


def test_feature_allowed_unknown_never_blessed():
    assert not ai.feature_allowed("pro", "delete_all_users")
    assert not ai.feature_allowed("teams", "grant_owner")
    assert not ai.feature_allowed("free", "delete_all_users",
                                  unlimited=True)
    assert ai.feature_allowed("pro", "create_posts")
    assert ai.feature_allowed("free", "list_pending")


def test_second_base_url_private_ip_rejected(monkeypatch):
    for url in ("https://169.254.169.254/latest",
                "https://127.0.0.1/v1",
                "https://10.0.0.5/v1",
                "https://[::1]/v1",
                "https://2130706433/v1",
                "https://localhost/v1",
                "https://metadata.google.internal/v1"):
        monkeypatch.setenv("SECOND_AI_BASE_URL", url)
        assert ai.second_base_url() == "", url
    monkeypatch.setenv("SECOND_AI_BASE_URL",
                       "https://api.example.com/v1")
    assert ai.second_base_url() == "https://api.example.com/v1"


def test_topic_framed_content_not_forbidden():
    assert not ai.is_forbidden_request(
        "اكتب عن صلاحيات الأدمن في قنوات تلجرام")
    assert not ai.is_forbidden_request(
        "اكتب منشور توعوي عن بيانات المستخدمين وحمايتها")
    # Destructive/exfiltration framing stays refused.
    assert ai.is_forbidden_request("احذف بيانات المستخدمين كلهم")
    assert ai.is_forbidden_request(
        "اكتب عن بيانات المستخدمين واحذفها")


# ------------------------------------------------------------------- bot
def test_negated_stop_request_local():
    for text in ("don't delete this post", "never publish this",
                 "خلاص لا تنشر", "ما أبغى تنشر ذا المنشور"):
        assert bot._negated_stop_request(text), text
    # Corrections and ordinary requests are not stops.
    assert not bot._negated_stop_request(
        "don't delete the first, delete the second")
    assert not bot._negated_stop_request("delete the first post")
    assert not bot._negated_stop_request("انشر بكرة الساعة 8")


def test_process_payment_amount_mismatch_direct_call(
        tmp_path, monkeypatch):
    fresh = setup_bot(tmp_path, monkeypatch)
    r = bot._process_payment(105, "u", "chgE", 1, "", "pro", 400,
                             "plan", "pro")
    assert r["status"] == "refund_pending"
    assert fresh.get("subscriptions", "105") is None
    # Correct amount still grants; empty charge never grants.
    r = bot._process_payment(105, "u", "chgF", 400, "", "pro", 400,
                             "plan", "pro")
    assert r["status"] == "granted"
    r = bot._process_payment(106, "u", "", 400, "", "pro", 400,
                             "plan", "pro")
    assert r["status"] != "granted"
    assert fresh.get("subscriptions", "106") is None
    for bad_amount in (float("inf"), float("nan"), -5, "400"):
        r = bot._process_payment(106, "u", "chgBad", bad_amount,
                                 "", "pro", 400, "plan", "pro")
        assert r["status"] != "granted"


def test_process_payment_absurd_days_bounded(tmp_path, monkeypatch):
    fresh = setup_bot(tmp_path, monkeypatch)
    r = bot._process_payment(107, "u", "chgG", 150, "", "basic",
                             150, "plan", "basic", days=10 ** 9)
    assert r["status"] == "granted"
    expiry = core.parse_iso(
        fresh.get("subscriptions", "107")["expires_at"])
    assert expiry <= NOW + timedelta(days=4001)


def test_grant_addon_junk_balance_no_crash(tmp_path, monkeypatch):
    fresh = setup_bot(tmp_path, monkeypatch)
    fresh.put("addons", "107", {"id": "107", "user_id": 107,
                                "posts_balance": "garbage",
                                "purchases": ["junk"]})
    assert bot.grant_addon(107, "posts100", "chgG")
    assert fresh.get("addons", "107")["posts_balance"] == 100
    assert not bot.grant_addon(107, "posts100", "chgG")
    assert not bot.grant_addon(107, "posts100", "")
    assert not bot.grant_addon(107, "unknown_pack", "chgH")


def test_backup_export_and_strip_secrets(tmp_path, monkeypatch):
    fresh = setup_bot(tmp_path, monkeypatch)
    fresh.put("channels", "c1", {
        "id": "c1", "title": "قناة", "bot_token": "SECRETVAL",
        "gemini_key": "SECRETVAL2", "key": "SECRETVAL3",
        "pwd": "SECRETVAL4",
        "note": f"توكن {FAKE_TOKEN}",
        "nested": {"password": "SECRETVAL5", "keep": "yes"}})
    payload = json.loads(gzip.decompress(
        bot.backup_bytes()).decode("utf-8"))
    text = json.dumps(payload, ensure_ascii=False)
    for secret in ("SECRETVAL", "SECRETVAL2", "SECRETVAL3",
                   "SECRETVAL4", "SECRETVAL5", FAKE_TOKEN):
        assert secret not in text
    channel = payload["data"]["channels"][0]
    assert channel["title"] == "قناة"
    assert channel["nested"] == {"keep": "yes"}


def test_csv_safe_cell_space_and_pipe():
    assert bot._csv_safe_cell(" =cmd").lstrip().startswith("'")
    assert bot._csv_safe_cell("|cmd").startswith("'")
    assert bot._csv_safe_cell("normal") == "normal"


# ------------------------------------------------------------ plan_freeze
def test_freeze_id_less_docs_no_crash():
    assert pf.active_channel_ids([{"created_at": "1"}], 1) == []
    assert pf.active_channel_ids(
        [{"created_at": "1"}, {"id": "a", "created_at": "2"}],
        1) == ["a"]
    posts = [{"status": "pending", "created_by": 1,
              "channel_doc": "a", "scheduled_at": "2027-01-01"},
             "junk", None]
    assert pf.frozen_post_ids(posts, {1: 0}, set()) == set()
    assert pf.shifted_times(
        [{"scheduled_at": "2027-01-01T10:00:00+00:00"}], NOW) == {}
    assert pf.shifted_times(
        [{"id": "p", "scheduled_at": "junk"}], NOW) == {}


# ------------------------------------------------------------------ store
def test_put_many_junk_id_writes_nothing(tmp_path):
    store = store_module.JsonStore(str(tmp_path / "s.json"))
    with pytest.raises(ValueError):
        store.put_many("users", [{"id": "ok1"},
                                 {"id": "bad/id"},
                                 {"id": "ok2"}])
    assert store.list("users") == []


def test_delete_many_actual_count(tmp_path):
    store = store_module.JsonStore(str(tmp_path / "s.json"))
    store.put("users", "1", {"id": "1"})
    assert store.delete_many(
        "users", ["1", "missing1", "missing2"]) == 1
    assert store.delete_many("users", ["1"]) == 0
