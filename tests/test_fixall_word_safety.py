"""Word-route safety (integration stage 3): executive confirm
buttons are visible-only.

Typing an executive button's name from anywhere must never
press it -- the user has to be on its screen, where the
warning/cost/context was shown, and there the exact label
still presses it (match_visible). Ordinary navigation by
name keeps working, and ambiguous names never guess.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import word_all  # noqa: E402

# (spoken label, callback) for executive buttons that must
# not be reachable globally, Arabic and English doors alike.
EXECUTIVE = [
    ("نشر الكل الآن", "pending_action:publish:all"),
    ("Publish all now", "pending_action:publish:all"),
    ("إلغاء الكل", "pending_action:cancel:all"),
    ("تأكيد الجدولة", "batch_confirm"),
    ("تأكيد الجدولة", "btn:confirm"),
    ("متابعة رغم التحذير", "btn:confirm"),
    ("فرّغ ونفّذ طلبي", "smart_voice_confirm"),
    ("Transcribe my request", "smart_voice_confirm"),
    ("إرسال للمالك", "jb:support_do"),
    ("Send to owner", "jb:support_do"),
    ("إيقاف التسجيلات", "ownc:confirm:registrations"),
    ("فتح التسجيلات", "ownc:confirm:registrations"),
    ("إيقاف النشر مؤقتًا", "ownc:confirm:publishing"),
    ("تفعيل وضع الصيانة", "ownc:confirm:maintenance"),
    ("تأكيد", "copy_confirm"),
    ("Confirm", "copy_confirm"),
    ("تأكيد هذا الموعد", "dtp:confirm"),
    ("تم، جدولها", "batch_done"),
    ("تم، اكتب الأوصاف", "ai_cap_done"),
    ("تم، التالي", "owner_code_plans_done"),
    ("إكمال", "bd:recurtimesdone"),
    ("Continue", "bd:recurtimesdone"),
    ("تأكيد التنفيذ", "bd:groupdo:tok"),
    ("تأكيد التنفيذ", "ownc:do:publishing"),
    ("تأكيد طلب السحب", "adwd:do"),
    ("Confirm withdrawal request", "adwd:do"),
]


def test_executive_labels_never_press_globally():
    for label, _callback in EXECUTIVE:
        assert word_all.match_global(label) == (), label
        assert word_all.match_global("اضغط " + label) == (), label
    # A natural request is not the button name either: it
    # keeps going to the assistant and its own confirmation.
    assert word_all.match_global("انشر الكل الآن") == ()
    assert word_all.match_global(
        "نشر الكل الآن في قنواتي") == ()


def test_executive_labels_still_press_when_visible():
    for label, callback in EXECUTIVE:
        buttons = [
            {"text": "الرجوع", "callback_data": "home"},
            {"text": label, "callback_data": callback},
        ]
        hits = word_all.match_visible(label, buttons)
        assert [b["callback_data"] for b in hits] == [callback], \
            label
        hits = word_all.match_visible("اضغط " + label, buttons)
        assert [b["callback_data"] for b in hits] == [callback], \
            label


def test_confirm_only_bases_and_token_variants():
    for base in ("pending_action:publish:all", "batch_confirm",
                 "btn:confirm", "smart_voice_confirm",
                 "jb:support_do", "ownc:confirm", "ownc:do",
                 "copy_confirm", "dtp:confirm", "batch_done",
                 "batch_media_done", "ai_cap_done",
                 "owner_code_plans_done", "bd:recurtimesdone"):
        assert base in word_all.CONFIRM_ONLY, base
        assert word_all._is_confirm_only(base), base
    for variant in ("ownc:confirm:registrations",
                    "ownc:do:publishing", "jb:gcmd_do:tok",
                    "bd:groupdo:tok", "jb:emergency_do:tok",
                    "pending_action:publish:selected"):
        assert word_all._is_confirm_only(variant), variant
    # Navigation / screen openers are not confirm-only.
    for target in ("home", "channels", "bd:waiting",
                   "bd:cancel:bd:multi", "jb:multi_action:resume",
                   "ownl:winback_confirm", "bd:owner_miss_search",
                   "bd:story_alt", "bd:selact:redist"):
        assert not word_all._is_confirm_only(target), target


def test_no_global_route_leaks_an_executive_target():
    for label in word_all.STATIC:
        for target in word_all.match_global(label):
            assert not word_all._is_confirm_only(target), \
                (label, target)


def test_every_confirm_done_do_static_target_classified():
    # A future *_confirm / *_done / *_do button must be
    # classified here: confirm-only, or a named opener whose
    # own next screen carries the real confirmation.
    openers = {"ownl:winback_confirm"}  # shows تأكيد الإرسال
    for label, targets in word_all.STATIC.items():
        for target in targets:
            segment = target.rsplit(":", 1)[-1]
            if segment.endswith(("_confirm", "_done", "_do")) \
                    or segment in ("confirm", "do") \
                    or segment.endswith("timesdone"):
                assert target in openers or \
                    word_all._is_confirm_only(target), \
                    (label, target)


def test_normal_navigation_by_words_unchanged():
    assert word_all.match_global("لوحة اليوم") == \
        ("owner_group:today",)
    assert word_all.match_global("الإعلانات") == ("features:ads",)
    assert word_all.match_global("شراء باقة") == ("addons",)
    # New button doors open by name.
    assert word_all.match_global("بحث في الجمل") == \
        ("bd:owner_miss_search",)
    assert word_all.match_global("منشور نصي لعدة قنوات") == \
        ("bd:multitext",)
    assert word_all.match_global(
        "البديل: منشور في القناة يثبت فوق") == ("bd:story_alt",)
    # Mixed label: the navigation target stays, the owner
    # wide-control confirm target is filtered out.
    assert word_all.match_global("استئناف النشر") == \
        ("jb:multi_action:resume",)
    # Ambiguous context names still never guess, and the
    # wizard «done» target is gone from «الرجوع».
    back = word_all.match_global("الرجوع")
    assert len(back) > 1 and "batch_done" not in back
    assert len(word_all.match_global("إلغاء")) > 1
    assert set(word_all.match_global("بحث عن قناة")) == \
        {"bd:cmpsearch", "bd:multisearch"}
    assert set(word_all.match_global("كل المجدولة")) == \
        {"bd:shiftall:all", "bd:redistscope:all"}
    # The winback opener (its confirm screen follows) is a
    # normal door; only its executor is visible-only.
    assert word_all.match_global(
        "رسالة استرجاع (بتأكيدك قبل الإرسال)") == \
        ("ownl:winback_confirm",)
    assert word_all.match_global("تأكيد الإرسال") == ()


def test_new_button_doors_have_word_routes():
    assert word_all.CONSTRUCTIONS >= 1228
    for label, callback in (
            ("البديل: منشور في القناة يثبت فوق", "bd:story_alt"),
            ("بحث في الجمل", "bd:owner_miss_search"),
            ("إعادة توزيع المطابق", "bd:selact:redist"),
            ("وسائط واحدة لعدة قنوات بوصف ووقت مختلفين",
             "bd:multimedia"),
            ("إلغاء البحث", "bd:cmpclearq")):
        assert callback in word_all.STATIC[label], label
    for pair in (("تأكيد التنفيذ", "bd:groupdo:{}"),
                 ("Confirm", "bd:groupdo:{}"),
                 ("", "bd:waititem:{}:{}"),
                 ("", "bd:storychan:{}"),
                 ("نعم، ألغِه نهائيًا", "bd:waitcancel:{}"),
                 ("ينتهي بعد {} أيام", "bd:waitexpdo:{}:{}:{}"),
                 ("(@{})", "bd:grouptarget:{}:{}"),
                 ("بحث عن قناة", "bd:wsearch:{}")):
        assert pair in word_all.DYNAMIC_TEMPLATES, pair
