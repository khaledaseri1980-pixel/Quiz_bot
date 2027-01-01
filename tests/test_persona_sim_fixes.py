"""Found by the 50-person simulation (2027-01-01)."""
import pytest

import ai_assistant
import bot
import core


@pytest.mark.parametrize("sentence", [
    "delete the first post", "delete post 2", "امسح منشورات قناتي",
    "احذف المنشور — الثاني", "احذف المنشور الأول", "احذف آخر منشور",
    "شيل منشور قناة العروض", "احذف منشورين",
    "احذف المنشور اللي قبل الأخير"])
def test_not_mistaken_for_a_keyword_search(sentence):
    assert bot.parse_pending_word_request(sentence) is None


def test_keyword_search_still_works():
    assert bot.parse_pending_word_request("احذف منشور القهوة") \
        == ("delete", "القهوة")


@pytest.mark.parametrize("value,code", [
    ("2020-01-01 10:00", "past_time"), ("2999-01-01 10:00", "bad_time")])
def test_model_time_errors_keep_their_meaning(value, code):
    with pytest.raises(ValueError, match=code):
        ai_assistant._parse_model_time(value, core.DEFAULT_TZ)
