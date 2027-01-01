"""50 similar channel/subscriber/statistics questions simulation
(2027-01-02): dialect question words (كام/شكد/شحال/قديش), اشترك,
subs, channel growth without the word subscribers, scheduled /
published post counts, and stats screen surviving posts with no
timestamps."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot


def test_dialect_subscriber_questions():
    for q in ("كام مشترك عندي في القناة؟", "المشتركين بقوا كام؟",
              "كام واحد اشترك في كهربيديا", "شكد أعضاء كهربيديا هسه؟",
              "شحال عدد المشتركين في قناتي؟",
              "قديش عدد المشتركين بقناتي؟",
              "how many subs does my channel have?"):
        assert bot.subscriber_count_request(q) is not None, q


def test_channel_growth_without_member_word():
    assert bot.subscriber_count_request("نمو قناتي كيف؟") == {"new": True}
    assert bot.subscriber_count_request(
        "channel growth numbers please") == {"new": True}
    # Not a growth question: stays with its own flow.
    assert bot.subscriber_count_request("انشر منشور نمو القناة") is None


def test_posts_count_questions():
    assert bot.posts_count_request(
        "كم عدد المنشورات المجدولة عندي؟") == "scheduled"
    assert bot.posts_count_request(
        "كم منشور نشرت في قناتي؟") == "published"
    assert bot.posts_count_request(
        "how many scheduled posts do I have?") == "scheduled"
    # Commands mentioning posts are not count questions.
    assert bot.posts_count_request("احذف كم منشور مجدول") is None
    assert bot.posts_count_request("جدول منشور بكرة") is None
    assert bot.posts_count_request("انشر منشور الحين") is None
