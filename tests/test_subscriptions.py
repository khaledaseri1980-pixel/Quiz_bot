import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core

NOW = datetime(2026, 12, 30, tzinfo=timezone.utc)


def test_plan_prices_and_limits():
    assert core.PLANS["free"] == {"name": "المجانية", "stars": 0,
                                  "channels": 1, "posts": 10,
                                  "templates": 1}
    assert [core.PLANS[k]["templates"] for k in
            ("free", "basic", "pro", "teams")] == [1, 20, 100, 500]
    assert (core.PLANS["basic"]["stars"], core.PLANS["basic"]["channels"],
            core.PLANS["basic"]["posts"]) == (150, 3, 100)
    assert (core.PLANS["pro"]["stars"], core.PLANS["pro"]["channels"],
            core.PLANS["pro"]["posts"]) == (400, 10, 1000)
    assert core.PLANS["teams"]["stars"] == 1000
    assert core.PLANS["teams"]["channels"] > core.PLANS["pro"]["channels"]
    assert core.PLANS["teams"]["posts"] > core.PLANS["pro"]["posts"]


def test_expiry_falls_back_to_free():
    active = {"plan": "pro", "expires_at": core.iso(NOW + timedelta(days=1))}
    expired = {"plan": "pro", "expires_at": core.iso(NOW - timedelta(seconds=1))}
    assert core.effective_plan(active, NOW) == "pro"
    assert core.effective_plan(expired, NOW) == "free"
    assert core.effective_plan(None, NOW) == "free"


def test_renewal_stacks_and_expired_restarts():
    active = {"plan": "basic",
              "expires_at": core.iso(NOW + timedelta(days=10))}
    sub = core.apply_payment(active, "basic", "charge1", NOW)
    assert core.parse_iso(sub["expires_at"]) == NOW + timedelta(days=40)
    expired = {"plan": "basic",
               "expires_at": core.iso(NOW - timedelta(days=5))}
    sub = core.apply_payment(expired, "pro", "charge2", NOW)
    assert sub["plan"] == "pro"
    assert core.parse_iso(sub["expires_at"]) == NOW + timedelta(days=30)


def test_limits_and_owner_unlimited():
    assert core.within_limit(9, 10)
    assert not core.within_limit(10, 10)
    assert not core.within_limit(8, 10, adding=3)  # batch rejected whole
    assert core.within_limit(999999, None)  # owner


def test_invoice_payload_and_stars_wiring():
    assert core.parse_invoice_payload(core.sign_invoice_payload("sub:pro:123")) == ("pro", 123)
    assert core.parse_invoice_payload(core.sign_invoice_payload("sub:free:123")) is None
    assert core.parse_invoice_payload("junk") is None
    src = open(os.path.join(os.path.dirname(__file__), "..", "bot.py"),
               encoding="utf-8").read()
    for needle in ('currency="XTR"', "PreCheckoutQueryHandler",
                   "filters.SUCCESSFUL_PAYMENT", '"plans"',
                   "limit_hit(update, context, \"channels\")",
                   "limit_hit(update, context, \"posts\""):
        assert needle in src
    # plan buttons carry no emojis
    for info in core.PLANS.values():
        assert core.strip_emojis(info["name"]) == info["name"]


def _capture(monkeypatch):
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))
    monkeypatch.setattr(bot, "render", fake_render)
    return seen


def _update(uid=7):
    return SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                           effective_chat=SimpleNamespace(id=99),
                           callback_query=None)


def _labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def _callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def _no_emoji(markup):
    return all(core.strip_emojis(x) == x for x in _labels(markup))


def test_plans_screen_comparison_current_and_neat_buttons(monkeypatch):
    seen = _capture(monkeypatch)
    monkeypatch.setattr(bot, "user_role", lambda uid: None)
    monkeypatch.setattr(bot, "subscription", lambda uid: None)
    monkeypatch.setattr(bot, "channel_count", lambda uid: 1)
    monkeypatch.setattr(bot, "pending_count", lambda uid: 4)
    asyncio.run(bot.show_plans(_update(), SimpleNamespace(user_data={})))
    text, markup = seen[-1]
    assert "خطتك الحالية\n\nالمجانية" in text
    assert "القنوات: 1 من 1" in text and "المنشورات المجدولة: 4 من 10" in text
    for needle in ("مقارنة الخطط", "الأساسية - 150 نجمة",
                   "الاحترافية - 400 نجمة",
                   "الفرق - 1000 نجمة", "لماذا الترقية؟",
                   "التفعيل مباشرة بعد الدفع"):
        assert needle in text
    assert [[b.text for b in row] for row in markup.inline_keyboard] == [
        ["مزايا المجانية", "الأساسية - 150 نجمة"],
        ["الاحترافية - 400 نجمة", "الفرق - 1000 نجمة"],
        ["الوكالات - 2500 نجمة"],
        ["خطتي الحالية"],
        ["إهداء اشتراك لغيري", "استبدال كود هدية"],
        ["نقاط الولاء"],
        ["الباقات الإضافية", "رابط دعوتي"],
        ["الرجوع"],
    ]
    assert _callbacks(markup) == [
        "plan_detail:free", "plan_detail:basic", "plan_detail:pro",
        "plan_detail:teams", "plan_detail:agency",
        "plan_detail:current", "gift_buy", "gift_redeem",
        "loyalty", "addons",
        "invite:plans", "home"]
    assert "الأكثر اختيارًا" not in text
    assert _no_emoji(markup)


def test_plans_screen_paid_current_has_renew_button(monkeypatch):
    seen = _capture(monkeypatch)
    monkeypatch.setattr(bot, "user_role", lambda uid: None)
    monkeypatch.setattr(bot, "subscription", lambda uid: {
        "plan": "pro", "expires_at": core.iso(NOW + timedelta(days=20))})
    monkeypatch.setattr(bot, "channel_count", lambda uid: 3)
    monkeypatch.setattr(bot, "pending_count", lambda uid: 80)
    asyncio.run(bot.show_plans(_update(), SimpleNamespace(user_data={})))
    text, markup = seen[-1]
    assert "خطتك الحالية\n\nالاحترافية" in text and "تنتهي:" in text
    assert _labels(markup)[0] == "تجديد خطتي الحالية - 400 نجمة"
    assert _callbacks(markup)[0] == "plan_buy:pro"
    assert "خطتك الحالية: الاحترافية - 400 نجمة" in _labels(markup)
    assert _no_emoji(markup)


def test_plan_detail_buy_renew_and_back(monkeypatch):
    seen = _capture(monkeypatch)
    monkeypatch.setattr(bot, "user_role", lambda uid: None)
    monkeypatch.setattr(bot, "subscription", lambda uid: None)
    asyncio.run(bot.show_plan_detail(
        _update(), SimpleNamespace(user_data={}), "pro"))
    text, markup = seen[-1]
    assert "الخطة الاحترافية" in text and "الأكثر اختيارًا" not in text
    assert "10 قنوات" in text and "1000 منشور مجدول" in text
    assert _labels(markup) == ["اشترك الآن - 400 نجمة",
                               "سنوي مخفض - 4000 نجمة (يعادل 10 شهور بدل 12)",
                               "لديّ رمز خصم",
                               "الرجوع لمقارنة الخطط"]
    assert _callbacks(markup) == ["plan_buy:pro", "plan_buy_year:pro",
                                   "discount_enter:pro", "plans"]
    assert _no_emoji(markup)

    monkeypatch.setattr(bot, "subscription", lambda uid: {
        "plan": "basic", "expires_at": core.iso(NOW + timedelta(days=5))})
    asyncio.run(bot.show_plan_detail(
        _update(), SimpleNamespace(user_data={}), "basic"))
    text, markup = seen[-1]
    assert "هذه خطتك الحالية" in text
    assert _labels(markup)[0] == "جدد الآن - 150 نجمة"
    assert _callbacks(markup) == ["plan_buy:basic",
                                   "plan_buy_year:basic",
                                   "discount_enter:basic", "plans"]


def test_owner_and_admin_all_features_unlimited(monkeypatch):
    roles = {1: "owner", 2: "admin", 3: "editor", 4: "viewer"}
    monkeypatch.setattr(bot, "user_role", lambda uid: roles.get(uid))
    monkeypatch.setattr(bot, "subscription", lambda uid: None)
    actions = ("view", "schedule", "publish_now", "manage_media",
               "manage_templates", "manage_channels", "manage_roles",
               "backup", "restore", "delete_post", "future_feature")
    for uid in (1, 2):
        assert bot.is_unlimited(uid)
        assert bot.user_plan(uid) == "owner"
        assert bot.plan_limit(uid, "channels") is None
        assert bot.plan_limit(uid, "posts") is None
        assert all(core.role_can(roles[uid], action) for action in actions)
    assert all(bot.allowed(1, action) for action in actions)
    # Security audit 2027-01-01: full backup, restore, and global
    # role management are owner-only; admin keeps everything else.
    owner_only = ("manage_roles", "backup", "restore")
    assert all(bot.allowed(2, a) for a in actions if a not in owner_only)
    assert not any(bot.allowed(2, a) for a in owner_only)
    assert not bot.is_unlimited(3)
    assert not bot.allowed(3, "manage_roles")
    assert not bot.allowed(4, "schedule")

    seen = _capture(monkeypatch)
    asyncio.run(bot.show_plans(_update(2), SimpleNamespace(user_data={})))
    text, markup = seen[-1]
    assert "مسؤول البوت - كل الميزات بدون حدود" in text
    assert not any(c.startswith("plan_buy:") for c in _callbacks(markup))
    assert _no_emoji(markup)


def test_each_plan_detail_lists_benefits_in_sections(monkeypatch):
    seen = _capture(monkeypatch)
    monkeypatch.setattr(bot, "user_role", lambda uid: None)
    monkeypatch.setattr(bot, "subscription", lambda uid: None)
    expected = {
        "free": ("ما تشمله خطتك", "قناة واحدة", "قنواتنا"),
        "basic": ("ما تشمله خطتك", "3 قنوات", "كل مزايا الخطة المجانية"),
        "pro": ("ما تشمله خطتك", "10 قنوات", "إحصائيات القناة جداول"),
        "teams": ("ما تشمله خطتك", "25 قناة", "كل مزايا الاحترافية"),
    }
    for key, needles in expected.items():
        asyncio.run(bot.show_plan_detail(
            _update(), SimpleNamespace(user_data={}), key))
        text, markup = seen[-1]
        assert "مزايا الخطة بالتفصيل:" in text
        for needle in needles:
            assert needle in text
        assert "الأكثر اختيارًا" not in text
        assert len(text) < 4096
        assert "plans" in _callbacks(markup)


def test_setup_service_hidden_temporarily(monkeypatch):
    assert core.SETUP_SERVICE_VISIBLE is False
    seen = _capture(monkeypatch)
    monkeypatch.setattr(bot, "user_role", lambda uid: None)
    monkeypatch.setattr(bot, "subscription", lambda uid: None)
    monkeypatch.setattr(bot, "channel_count", lambda uid: 0)
    monkeypatch.setattr(bot, "pending_count", lambda uid: 0)
    asyncio.run(bot.show_plans(_update(), SimpleNamespace(user_data={})))
    text, markup = seen[-1]
    assert "إعداد قناة كاملة" not in text
    assert "setup_service" not in _callbacks(markup)
    # An old invoice cannot be paid while hidden.
    answers = []

    class Query:
        invoice_payload = core.sign_invoice_payload(
            f"setup:7:{core.SETUP_SERVICE_STARS}")
        from_user = SimpleNamespace(id=7)
        total_amount = core.SETUP_SERVICE_STARS
        currency = "XTR"

        async def answer(self, ok, error_message=None):
            answers.append(ok)

    monkeypatch.setattr(bot, "is_banned", lambda uid: False)
    asyncio.run(bot.on_pre_checkout(
        SimpleNamespace(pre_checkout_query=Query()),
        SimpleNamespace(user_data={})))
    assert answers == [False]
    # Code and old-request storage stay for re-showing later.
    assert core.SETUP_SERVICE_STARS == 500
    import store
    assert "setup_requests" in store.COLLECTIONS
