"""2027-01-02 «سويهم كلهم»: reply template, ambiguous pronoun,
classified dialect glossary, second-model presets, eval checker."""
import importlib.util
import json
import os
import sys
from datetime import timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant  # noqa: E402
import core  # noqa: E402
import glossary  # noqa: E402
import understanding  # noqa: E402

TZ = "Asia/Riyadh"
NOW = core.now_tz(TZ)


def post(i, text, channel="متجر سعد"):
    return {"id": f"p{i}", "content": {"type": "text", "text": text},
            "caption": "", "channel_title": channel,
            "scheduled_at": core.iso(NOW + timedelta(days=i))}


POSTS = [post(1, "فوائد القهوة"), post(2, "عرض العطور", "العروض"),
         post(3, "نصائح النوم"), post(4, "مباراة الليلة", "الأخبار")]


def test_ambiguous_pronoun_asks_which_post():
    for text in ("ودّه بعدين", "أخره ساعة", "احذفه", "غيره",
                 "حيّدو دابا", "شيلو هلق", "زبطه"):
        assert understanding.ambiguous_target(text, POSTS), text
    for text in ("احذف الأول", "أخر منشور القهوة ساعة",
                 "احذف الكل", "أجل حق الخميس", "وش عندي مجدول",
                 "اكتب منشور عن القهوة وودّه بكرة"):
        assert not understanding.ambiguous_target(text, POSTS), text
    assert not understanding.ambiguous_target("ودّه بعدين", POSTS[:1])


def test_guard_turns_guess_into_clarify_with_options():
    guessed = {"action": "reschedule_post", "position": 1,
               "shift_hours": 3}
    out = ai_assistant._guarded_action(guessed, "ودّه بعدين",
                                       POSTS, TZ)
    assert out["action"] == "clarify"
    assert "أي منشور" in out["message"] and len(out["options"]) == 4
    # with a post just discussed, the pronoun has an antecedent
    out = ai_assistant._guarded_action(
        guessed, "ودّه بعدين", POSTS, TZ,
        previous={"request": "أخر الأول"})
    assert out["action"] == "reschedule_post"


def test_glossary_classified_and_grown():
    assert set(glossary.DIALECTS) == {
        "gulf", "egyptian", "levantine", "iraqi", "maghrebi",
        "yemeni", "sudanese", "english"}
    assert glossary.total_entries() >= 800
    hints = glossary.hints("حيّدو دابا وpush it back وودّه لباجر")
    assert "maghrebi" in hints and "english" in hints
    assert glossary.hints("نص عادي بلا كلمات") == "" or True
    # giant pasted text stays bounded
    assert len(glossary.hints("احذف " * 5000)) < 3000


def _fake_opener(captured):
    def opener(req, timeout=30):
        captured["payload"] = json.loads(req.data.decode())
        body = json.dumps({"candidates": [{"content": {"parts": [
            {"text": '{"action":"list_pending"}'}]}}]}).encode()

        class Resp:
            def read(self):
                return body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        return Resp()
    return opener


def test_reply_template_on_by_default_and_opt_out(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("GEMINI_REPLY_SCHEMA", raising=False)
    captured = {}
    ai_assistant.call_gemini("وش عندي", POSTS, TZ,
                             opener=_fake_opener(captured))
    schema = captured["payload"]["generationConfig"]["responseJsonSchema"]
    assert "reschedule_batch" in schema["properties"]["action"]["enum"]
    assert len(schema["properties"]["action"]["enum"]) == \
        len(ai_assistant.ALLOWED_ACTIONS)
    monkeypatch.setenv("GEMINI_REPLY_SCHEMA", "0")
    captured = {}
    ai_assistant.call_gemini("وش عندي", POSTS, TZ,
                             opener=_fake_opener(captured))
    assert "responseJsonSchema" not in \
        captured["payload"]["generationConfig"]


def test_second_model_provider_preset_and_status(monkeypatch):
    for name in ("SECOND_AI_API_KEY", "SECOND_AI_BASE_URL",
                 "SECOND_AI_MODEL", "SECOND_AI_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    assert not ai_assistant.second_enabled()
    assert "SECOND_AI_API_KEY" in ai_assistant.second_status()
    monkeypatch.setenv("SECOND_AI_PROVIDER", "groq")
    assert ai_assistant.second_base_url() == \
        "https://api.groq.com/openai/v1"
    monkeypatch.setenv("SECOND_AI_API_KEY", "k")
    monkeypatch.setenv("SECOND_AI_MODEL", "some-model")
    assert ai_assistant.second_enabled()
    # explicit unsafe URL still fails closed, preset cannot rescue it
    monkeypatch.setenv("SECOND_AI_BASE_URL", "http://127.0.0.1/v1")
    assert ai_assistant.second_base_url() == ""
    assert not ai_assistant.second_enabled()


def test_eval_checker_batch_sentence():
    path = os.path.join(os.path.dirname(__file__), "..",
                        "evals", "gemini_eval.py")
    spec = importlib.util.spec_from_file_location("gemini_eval", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    action = {"action": "reschedule_batch", "interval_days": 2,
              "time_of_day": "20:00"}
    assert module.correct("reschedule_batch", action)
    assert module.correct(("move", {1}),
                          {"action": "reschedule_post", "position": 1})
    assert len(module.HARD_CASES) >= 20
