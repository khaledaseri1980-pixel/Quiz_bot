import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core


def test_every_addon_pack_payload_parses():
    # ai500 was missing from the payload regex, so its Stars payment
    # could never validate.
    for key in core.ADDONS:
        parsed = core.parse_addon_payload(core.sign_invoice_payload(f"addon:{key}:12345"))
        assert parsed and parsed["addon"] == key


def test_features_screen_covers_pack5_and_no_stale_claims():
    ar = "\n".join(cat[3] for cat in bot.FEATURE_CATEGORIES)
    en = "\n".join(cat[4] for cat in bot.FEATURE_CATEGORIES)
    for phrase in ("ملخص أسبوعي", "احتمالين", "حول حدث",
                   "نسختا مقال", "ترجمة كل المجدول في مكانه",
                   "تصنيف المكتبة", "إنذار صمت", "رد تعليق ينشر"):
        assert phrase in ar
    for phrase in ("Weekly summary", "Two outcome posts",
                   "Translate all scheduled posts in place",
                   "silence alarm", "Comment reply published"):
        assert phrase in en
    assert "الأكثر اختيارًا" not in ar
    assert "Most popular" not in en
    assert "/ai" not in ar and "/ai" not in en


def test_plan_copy_matches_gates_and_invite_reward():
    free_ar = str(bot.PLAN_COPY["free"])
    basic_ar = str(bot.PLAN_COPY["basic"])
    assert "إنذار صمت" in free_ar
    assert "وسعة جدولة إضافية" in free_ar
    for phrase in ("ملخص أسبوعي", "احتمالين", "نسخة مختصرة وطويلة"):
        assert phrase in basic_ar
    assert bot.INVITE_REWARD == 20
    assert bot.INVITE_POSTS_REWARD == 15


def test_help_and_privacy_current():
    assert "/features" in bot.HELP_GUIDE_TEXT
    assert "/features" in bot.HELP_GUIDE_TEXT_EN
    assert "المشاهدات" in bot.PRIVACY_TEXT
    assert "views" in bot.PRIVACY_TEXT_EN
    assert "الباقات الإضافية" in bot.TERMS_TEXT
