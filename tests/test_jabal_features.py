

def test_audience_helpers_and_draw_record():
    from jabal_actions import comment_topics
    result = comment_topics(
        ["نبغى شرح المكثفات شكرا", "المكثفات مرة ثانية ممتاز",
         "في مشكلة في المحرك"])
    assert result["topics"][0][0] == "المكثفات"
    assert result["positive"] == 2 and result["negative"] == 1
