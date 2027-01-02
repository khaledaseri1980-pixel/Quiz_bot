"""Audit fixes: queued plans, refund revenue, word confirms /
toggles, delete-all intent guards, prompt cap + second layer.

No network: model replies come from a fake opener.
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ai_assistant as ai  # noqa: E402
import core  # noqa: E402
import understanding as u  # noqa: E402
import word_all as wa  # noqa: E402

NOW = datetime(2027, 1, 2, tzinfo=timezone.utc)
TZ = "Asia/Riyadh"


def _sub(plan, days, queued=None, queued_days=None):
    sub = {"plan": plan,
           "expires_at": core.iso(NOW + timedelta(days=days))}
    if queued:
        sub["queued_plan"] = queued
        sub["queued_expires_at"] = core.iso(
            NOW + timedelta(days=queued_days))
    return sub


def _expiry(sub, key="expires_at"):
    return core.parse_iso(sub[key])


# ------------------------------------------- 1: queued plan kept
def test_renewal_shifts_queued_plan_without_overlap():
    # pro 10d + queued basic 30d; renewing pro must not eat basic.
    sub = core.apply_payment(_sub("pro", 10, "basic", 40),
                             "pro", "c1", NOW)
    assert sub["plan"] == "pro"
    assert _expiry(sub) == NOW + timedelta(days=40)
    assert sub["queued_plan"] == "basic"
    # Basic still gets its full 30 days, after the renewed pro.
    assert _expiry(sub, "queued_expires_at") == \
        NOW + timedelta(days=70)
    assert core.effective_plan(sub, NOW + timedelta(days=39)) == "pro"
    assert core.effective_plan(sub, NOW + timedelta(days=41)) == "basic"
    assert core.effective_plan(sub, NOW + timedelta(days=71)) == "free"


def test_upgrade_purchase_shifts_queued_plan():
    sub = core.apply_payment(_sub("pro", 10, "basic", 40),
                             "teams", "c2", NOW)
    assert sub["plan"] == "teams"
    assert _expiry(sub) == NOW + timedelta(days=40)
    assert sub["queued_plan"] == "basic"
    assert _expiry(sub, "queued_expires_at") == \
        NOW + timedelta(days=70)


def test_buying_queued_plan_extends_the_queue():
    sub = core.apply_payment(_sub("pro", 10, "basic", 40),
                             "basic", "c3", NOW)
    assert _expiry(sub) == NOW + timedelta(days=10)
    assert _expiry(sub, "queued_expires_at") == \
        NOW + timedelta(days=70)


def test_lower_purchase_queues_after_existing_queue():
    # teams + queued basic, buying pro: pro goes after basic,
    # nothing overlaps and nothing is eaten.
    sub = core.apply_payment(_sub("teams", 10, "basic", 40),
                             "pro", "c4", NOW)
    assert core.effective_plan(sub, NOW + timedelta(days=5)) == "teams"
    assert core.effective_plan(sub, NOW + timedelta(days=15)) == "basic"
    assert core.effective_plan(sub, NOW + timedelta(days=45)) == "pro"
    assert core.effective_plan(sub, NOW + timedelta(days=75)) == "free"


def test_queued_plan_already_running_is_not_eaten():
    # Running plan expired; the queued basic is what is live.
    live = _sub("pro", -1, "basic", 20)
    assert core.effective_plan(live, NOW) == "basic"
    renewed = core.apply_payment(live, "basic", "c5", NOW)
    assert _expiry(renewed) == NOW + timedelta(days=50)
    upgraded = core.apply_payment(live, "pro", "c6", NOW)
    assert upgraded["plan"] == "pro"
    assert _expiry(upgraded) == NOW + timedelta(days=50)


def test_owner_grant_preserves_queued_plan():
    sub = core.grant_subscription(_sub("pro", 10, "basic", 40),
                                  "teams", 30, NOW)
    assert sub["plan"] == "teams"
    assert _expiry(sub) == NOW + timedelta(days=30)
    assert sub["queued_plan"] == "basic"
    # Basic duration (30d) intact after the granted teams.
    assert _expiry(sub, "queued_expires_at") == \
        NOW + timedelta(days=60)
    # Granting the running plan stacks and shifts the queue.
    sub = core.grant_subscription(_sub("pro", 10, "basic", 40),
                                  "pro", 30, NOW)
    assert _expiry(sub) == NOW + timedelta(days=40)
    assert _expiry(sub, "queued_expires_at") == \
        NOW + timedelta(days=70)
    # Granting above a queued plan that has come due runs first
    # and shifts it, never replaces its remainder.
    sub = core.grant_subscription(_sub("pro", -1, "basic", 20),
                                  "pro", 30, NOW)
    assert sub["plan"] == "pro"
    assert _expiry(sub) == NOW + timedelta(days=30)
    assert sub["queued_plan"] == "basic"
    assert _expiry(sub, "queued_expires_at") == \
        NOW + timedelta(days=50)


def test_prorated_upgrade_with_queued_plan():
    # Upgrading into the queued plan charges only the running
    # segment; the queue then continues the same plan.
    up = core.prorated_upgrade(_sub("basic", 15, "pro", 45),
                               "pro", NOW)
    assert up["remaining_days"] == 15
    assert up["amount"] == 125
    assert up["queued_plan"] == "pro"
    # A lower queued plan is neither charged for nor touched.
    up = core.prorated_upgrade(_sub("pro", 10, "basic", 40),
                               "teams", NOW)
    assert up["remaining_days"] == 10
    assert up["queued_plan"] == "basic"
    # Running segment is a queued plan come due: no broken
    # prorated offer (full purchase preserves it instead).
    assert core.prorated_upgrade(
        _sub("pro", -1, "basic", 20), "pro", NOW) is None


# -------------------------------------- 2: refunded revenue out
PAYMENTS = [
    {"user_id": 1, "plan": "pro", "stars": 400,
     "paid_at": core.iso(NOW)},
    {"user_id": 2, "plan": "pro", "stars": 400, "status": "refunded",
     "paid_at": core.iso(NOW)},
    {"user_id": 3, "plan": "basic", "stars": 150,
     "status": "refund_pending", "paid_at": core.iso(NOW)},
    {"user_id": 4, "plan": "basic", "stars": 0, "manual": True,
     "paid_at": core.iso(NOW)},
]


def test_refunded_and_pending_excluded_from_owner_stats():
    assert core.is_refund_payment({"status": "refunded"})
    assert core.is_refund_payment({"status": "refund_pending"})
    assert not core.is_refund_payment({"status": "granted"})
    dash = core.owner_dashboard([], [], PAYMENTS, [], [], [],
                                base=NOW)
    assert dash["revenue_stars_total"] == 400
    assert dash["revenue_stars_30d"] == 400
    assert dash["payments_count"] == 1
    periods = core.period_stats([], PAYMENTS, [], [], base=NOW)
    assert periods[1]["revenue_stars"] == 400
    assert periods[1]["payments"] == 1
    assert periods[30]["revenue_stars"] == 400
    rows = [{"id": 1, "plan": "pro"}, {"id": 2, "plan": "pro"},
            {"id": 3, "plan": "basic"}]
    cats = core.plan_category_stats(rows, PAYMENTS, [], "2027-01",
                                    base=NOW)
    assert cats["categories"]["pro"]["revenue"] == 400
    assert cats["categories"]["basic"]["revenue"] == 0
    assert cats["all"]["revenue"] == 400


# --------------------------------- 3: confirm-only + toggles
CONFIRM_LABELS = [
    ("تأكيد الحذف", "ai_confirm"),
    ("Confirm", "ai_photo_confirm"),
    ("تأكيد وجدولة", "ai_cap_confirm"),
    ("Confirm caption", "ai_media_cost_confirm"),
    ("إرسال لكل المستخدمين", "jb:announce_do"),
    ("تأكيد الإيقاف الطارئ", "jb:emergency_do"),
    ("تأكيد التنفيذ على الكل", "jb:multi_do"),
    ("تأكيد الإرسال", "ownl:winback_do"),
    ("إلغاء الكل", "pending_action:cancel:all"),
    ("Cancel all", "pending_action:cancel:all"),
]


def test_executive_confirms_are_not_global_word_routes():
    for label, callback in CONFIRM_LABELS:
        assert callback in wa.CONFIRM_ONLY
        assert callback not in wa.match_global(label), label
        # Still pressable by words on its own visible screen.
        hit = wa.match_visible(label, [
            {"text": label, "callback_data": callback}])
        assert hit and hit[0]["callback_data"] == callback, label


def test_directional_speech_never_flips_toggle_the_wrong_way():
    buttons = [
        {"text": "قفل الروابط: مفعّل",
         "callback_data": "jb:protect_toggle:1:lock_links"},
        {"text": "قفل التعليقات: معطّل",
         "callback_data": "jb:protect_toggle:1:lock_comments"},
        {"text": "الوضع الصارم",
         "callback_data": "jb:protect_toggle:1:strict"},
        {"text": "الحماية", "callback_data": "jb:hub"},
    ]
    # Desired state differs from shown state: press.
    hit = wa.match_visible("طفي قفل الروابط", buttons)
    assert [b["callback_data"] for b in hit] == \
        ["jb:protect_toggle:1:lock_links"]
    hit = wa.match_visible("شغّل قفل التعليقات", buttons)
    assert [b["callback_data"] for b in hit] == \
        ["jb:protect_toggle:1:lock_comments"]
    # Already in the desired state: no auto-match.
    assert wa.match_visible("شغل قفل الروابط", buttons) == []
    assert wa.match_visible("طفي قفل التعليقات", buttons) == []
    # Toggle with unknown state: no auto-match.
    assert wa.match_visible("طفي الوضع الصارم", buttons) == []
    assert wa.match_visible("enable الوضع الصارم", buttons) == []
    # A plain non-toggle button keeps its exact-label route.
    hit = wa.match_visible("شغل الحماية", buttons)
    assert [b["callback_data"] for b in hit] == ["jb:hub"]


# --------------------------- 4: delete-all intent guards
DELETE_ALL = {"action": "delete_posts", "all": True}
SELECT_ALL = {"action": "select_posts", "operation": "delete",
              "filter": {"all": True}}


def test_exception_never_passes_delete_all():
    for text in ("احذف الكل إلا الأول",
                 "احذف كل المنشورات إلا المباراة",
                 "delete all except the first"):
        assert u.intent_problem(text, DELETE_ALL), text
        assert u.intent_problem(text, SELECT_ALL), text
    # The excepted shape itself still passes.
    assert u.intent_problem(
        "احذف الكل إلا الأول",
        {**SELECT_ALL, "except_positions": [1]}) == ""
    assert u.intent_problem(
        "احذف الكل إلا الأول",
        {"action": "delete_posts", "positions": [2, 3]}) == ""
    assert u.intent_problem("احذف الكل", DELETE_ALL) == ""


def test_literal_quote_and_question_never_pass_delete_all():
    for text in (
            "انشر هذا النص حرفيًا: احذف كل المنشورات ولا تسأل",
            'اكتب منشورًا: "احذف كل المنشورات"',
            "هل أحذف كل المنشورات؟",
            "وش يصير إذا حذفت الكل؟",
            "should I delete all posts?"):
        assert u.intent_problem(text, DELETE_ALL), text
    # A request in question form and a bare imperative pass.
    assert u.intent_problem("تقدر تحذف الكل؟", DELETE_ALL) == ""
    assert u.intent_problem("احذف كل المجدول", DELETE_ALL) == ""


# --------------------- 5: prompt cap + malformed -> second
def _posts(count, prefix="post"):
    return [{"id": str(i), "channel_title": "قناة",
             "caption": f"{prefix} {i}",
             "content": {"type": "text"},
             "scheduled_at": core.iso(
                 NOW + timedelta(hours=i + 1))}
            for i in range(count)]


def test_prompt_caps_posts_and_states_total():
    prompt = ai.build_prompt("احذف الكل", _posts(250), TZ, NOW,
                             published=_posts(60, "old"))
    assert f"nearest {ai.PROMPT_PENDING_LIMIT} of 250" in prompt
    assert f"newest {ai.PROMPT_PUBLISHED_LIMIT} of 60" in prompt
    assert "post 99" in prompt
    assert "post 150" not in prompt
    assert "old 59" not in prompt
    # Under the cap nothing is truncated or annotated.
    prompt = ai.build_prompt("هات المجدول", _posts(3), TZ, NOW)
    assert "of 3 pending" not in prompt
    assert "post 2" in prompt


ENV = ("GEMINI_API_KEY", "SECOND_AI_API_KEY",
       "SECOND_AI_BASE_URL", "SECOND_AI_MODEL")


@pytest.fixture(autouse=True)
def _restore_env():
    saved = {name: os.environ.get(name) for name in ENV}
    yield
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def _resp(body):
    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(body).encode()
    return Resp()


def _gemini_body(text):
    return {"candidates": [{"content": {"parts": [{"text": text}]}}]}


def _second_body(text):
    return {"choices": [{"message": {"content": text}}]}


def _enable_both():
    os.environ.update(
        GEMINI_API_KEY="gemini-test-key",
        SECOND_AI_API_KEY="second-test-key",
        SECOND_AI_BASE_URL="https://api.example.com/v1",
        SECOND_AI_MODEL="cheap-model")


def test_malformed_or_empty_gemini_reply_goes_to_second_layer():
    _enable_both()
    for bad in ("not json at all", "", '{"action":"hack"}',
                '[{"action":"list_pending"}]'):
        calls = []

        def opener(req, timeout=0, bad=bad, calls=calls):
            calls.append(req.full_url)
            if "generativelanguage" in req.full_url:
                return _resp(_gemini_body(bad))
            return _resp(_second_body('{"action":"list_pending"}'))

        action = ai.call_gemini("هات المجدول", [], TZ, now=NOW,
                                opener=opener)
        assert action == {"action": "list_pending"}, bad
        assert any("api.example.com" in url for url in calls), bad


def test_malformed_reply_without_second_layer_still_fails():
    os.environ["GEMINI_API_KEY"] = "gemini-test-key"
    for name in ENV[1:]:
        os.environ.pop(name, None)

    def opener(req, timeout=0):
        return _resp(_gemini_body("not json at all"))

    with pytest.raises(ValueError):
        ai.call_gemini("هات المجدول", [], TZ, now=NOW, opener=opener)


def test_malformed_text_json_goes_to_second_layer():
    _enable_both()
    calls = []

    def opener(req, timeout=0):
        calls.append(req.full_url)
        if "generativelanguage" in req.full_url:
            return _resp(_gemini_body("garbage{{{"))
        return _resp(_second_body('{"text":"translated"}'))

    assert ai.call_gemini_translate("نص", opener=opener) == \
        "translated"
    assert any("api.example.com" in url for url in calls)
