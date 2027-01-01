import os, sys
from datetime import datetime, timedelta, timezone
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot, core

NOW = datetime(2026, 12, 30, tzinfo=timezone.utc)

def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]

def test_forced_join_free_only_paid_owner_exempt():
    assert [c["username"] for c in core.FORCED_JOIN_CHANNELS] == \
        ["EnglishIdiomDaily", "Kahrabidia"]
    assert core.needs_forced_join("free") is True
    for plan in ("basic", "pro", "teams", "owner"):
        assert core.needs_forced_join(plan) is False
        assert core.ads_visible(plan) is False
    assert core.ads_visible("free") is True

def test_forced_markup_and_paid_exemption_copy():
    labs = labels(bot.forced_join_markup(list(core.FORCED_JOIN_CHANNELS)))
    assert "تحققت من الاشتراك" in labs
    assert "الاشتراك المدفوع يعفيني" in labs
    assert all(core.strip_emojis(x) == x for x in labs)
    assert "تعفيك من الانضمام إلى قنواتنا" in core.PAID_EXEMPTION_NOTE
    for plan in ("basic", "pro", "teams"):
        assert any("إعفاء من الانضمام إلى قنواتنا" in item
                   for _h, items in bot.PLAN_COPY[plan]["sections"]
                   for item in items)
    assert any("EnglishIdiomDaily" in item
               for _h, items in bot.PLAN_COPY["free"]["sections"]
               for item in items)

def test_help_contains_help_and_explanation():
    labs = labels(bot.help_menu())
    assert "شرح الاستخدام" in labs and "تواصل معنا" in labs
    assert "شرح الاستخدام" in bot.HELP_GUIDE_TEXT

def test_owner_dashboard_in_settings_not_main(tmp_path, monkeypatch):
    import store as store_module
    monkeypatch.setattr(bot, "store",
                        store_module.JsonStore(str(tmp_path / "d.json")))
    for role in ("owner", "admin", None):
        assert "لوحة المالك" not in labels(bot.main_menu(role))
        assert "المسؤولون والرتب" not in labels(bot.main_menu(role))
    owner_id = next(iter(bot.OWNER_IDS), 424242)
    monkeypatch.setattr(bot, "OWNER_IDS", {owner_id})
    labs = labels(bot.settings_menu(owner_id,
                                    bot.get_user_settings(owner_id)))
    assert "لوحة المالك" in labs and "المسؤولون والرتب" in labs
    regular = labels(bot.settings_menu(987654,
                                       bot.get_user_settings(987654)))
    assert "لوحة المالك" not in regular
    assert "المسؤولون والرتب" not in regular

def test_rate_limiter_and_fair_limits():
    rl = core.RateLimiter()
    assert all(rl.allow(1, 3, base=NOW) for _ in range(3))
    assert rl.allow(1, 3, base=NOW) is False
    assert rl.allow(1, 3, base=NOW + timedelta(seconds=61)) is True
    assert core.fair_limit("free", "actions_per_minute") < \
        core.fair_limit("pro", "actions_per_minute")

def test_owner_dashboard_and_export():
    users = [{"user_id": 1, "first_seen": core.iso(NOW)},
             {"user_id": 2, "first_seen": core.iso(NOW - timedelta(days=40))}]
    subs = [{"user_id": 1, "plan": "pro",
             "expires_at": core.iso(NOW + timedelta(days=10))},
            {"user_id": 2, "plan": "basic",
             "expires_at": core.iso(NOW - timedelta(days=1))}]
    payments = [{"id": "c1", "user_id": 1, "plan": "pro", "stars": 400,
                 "paid_at": core.iso(NOW - timedelta(days=2))},
                {"id": "c2", "user_id": 2, "plan": "basic", "stars": 150,
                 "paid_at": core.iso(NOW - timedelta(days=60))}]
    d = core.owner_dashboard(users, subs, payments,
                             [{"added_by": 1}],
                             [{"created_by": 1, "status": "pending"},
                              {"created_by": 2, "status": "published"}],
                             [{"status": "published"}, {"status": "failed"}],
                             base=NOW)
    assert d["total_users"] == 2 and d["new_users_7d"] == 1
    assert d["active_paid"] == 1 and d["by_plan"]["pro"] == 1
    assert d["by_plan"]["free"] == 1
    assert d["revenue_stars_total"] == 550
    assert d["revenue_stars_30d"] == 400
    csv_text = core.stats_export_csv(d, payments)
    assert "summary,total_users,2" in csv_text
    assert "c1,1,pro,400" in csv_text

def test_auto_backup_due_daily():
    assert core.auto_backup_due(None, "2026-12-30") is True
    assert core.auto_backup_due("2026-12-29", "2026-12-30") is True
    assert core.auto_backup_due("2026-12-30", "2026-12-30") is False


def test_help_terms_privacy_updates():
    labs = labels(bot.help_menu())
    for label in ("شرح الاستخدام", "تواصل معنا", "قناة الشرح والتحديثات",
                  "الرجوع"):
        assert label in labs
    for label in ("الإعدادات", "تغيير اللغة"):
        assert label not in labs
    # Terms/Privacy live in their own "/" commands, not in Help.
    assert "الشروط والأحكام" not in labs and "الخصوصية" not in labs
    main = labels(bot.main_menu(None))
    for moved in ("الشروط والخصوصية", "الإعدادات", "تغيير اللغة",
                  "المساعدة", "سجل النشر", "الإحصائيات"):
        assert moved not in main
    commands = [c.command for c in bot.bot_commands("ar")]
    for command in ("help", "terms", "privacy", "settings",
                    "language", "log", "stats"):
        assert command in commands
    legal = labels(bot.legal_menu())
    assert "الشروط والأحكام" in legal and "الخصوصية" in legal
    assert "تعفيك من الانضمام إلى قنواتنا" in bot.TERMS_TEXT
    assert "Firestore" in bot.PRIVACY_TEXT
    assert all(core.strip_emojis(x) == x for x in labs)
