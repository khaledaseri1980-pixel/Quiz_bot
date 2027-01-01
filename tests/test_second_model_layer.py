"""Optional second model layer (Khaled 2027-01-01: «نفس
التحسينات حق جيماني سويها للثاني لو اضفناه»): off by default,
same prompt and same parse/validation when Khaled enables it
with his own key in hosting env vars. Mock opener only."""
import datetime
import json
import os
import urllib.error

import pytest

import ai_assistant as ai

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


def _set(**values):
    for name in ENV:
        os.environ.pop(name, None)
    os.environ.update(values)


def _resp(body):
    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(body).encode()
    return Resp()


def _second_body(text):
    return {"choices": [{"message": {"content": text}}]}


def _enable():
    _set(SECOND_AI_API_KEY="second-test-key",
         SECOND_AI_BASE_URL="https://api.example.com/v1",
         SECOND_AI_MODEL="cheap-model")


def test_off_by_default_and_partial_config_stays_off():
    _set()
    assert not ai.second_enabled()
    assert not ai.assistant_enabled()
    _set(SECOND_AI_API_KEY="k")  # key alone: no endpoint/model
    assert not ai.second_enabled()
    _enable()
    assert ai.second_enabled() and ai.assistant_enabled()


def test_unsafe_base_url_fails_closed():
    for bad in ("http://api.example.com/v1",
                "https://user:pass@api.example.com/v1",
                "https://api.example.com/v1?x=1",
                "https://api.example.com/v1#frag",
                "not a url", ""):
        _set(SECOND_AI_API_KEY="k", SECOND_AI_BASE_URL=bad,
             SECOND_AI_MODEL="m")
        assert not ai.second_enabled(), bad


def test_second_gets_exact_gemini_prompt_and_allowlist():
    _enable()
    seen = {}

    def opener(req, timeout=0):
        seen["url"] = req.full_url
        seen["auth"] = req.headers.get("Authorization")
        seen["payload"] = json.loads(req.data.decode())
        # Sloppy JSON + Arabic-Indic number, like the light model.
        return _resp(_second_body(
            'تمام {"action":"delete_posts","positions":["٢",],}'))

    posts = [{"id": "a"}, {"id": "b"}]
    action = ai.call_gemini(
        "انشر الكل إلا آخر واحد، لا تنشره بكرة 8", posts,
        "Asia/Riyadh",
        now=datetime.datetime(2027, 1, 1, 19, 0), opener=opener)
    assert action == {"action": "delete_posts", "positions": [2]}
    assert seen["url"] == \
        "https://api.example.com/v1/chat/completions"
    assert seen["auth"] == "Bearer second-test-key"
    prompt = seen["payload"]["messages"][0]["content"]
    # The Gemini improvements ride along unchanged.
    for marker in ("NEGATION", "لا تنسى تنشر", "PASTED CONTENT",
                   "NO INVENTION", "COMPOUND", "tomorrow 20:00"):
        assert marker in prompt, marker
    assert seen["payload"]["temperature"] == 0


def test_fallback_when_gemini_unavailable_and_quota():
    _enable()
    os.environ["GEMINI_API_KEY"] = "gemini-test-key"
    calls = []

    def opener(req, timeout=0):
        calls.append(req.full_url)
        if "generativelanguage" in req.full_url:
            raise urllib.error.HTTPError(
                req.full_url, 429, "quota", None, None)
        return _resp(_second_body('{"action":"list_pending"}'))

    action = ai.call_gemini("هات المجدول", [], "Asia/Riyadh",
                            opener=opener)
    assert action == {"action": "list_pending"}
    assert len(calls) >= 2  # gemini tried first, second answered


def test_no_fallback_when_disabled():
    _set(GEMINI_API_KEY="gemini-test-key")

    def opener(req, timeout=0):
        raise urllib.error.HTTPError(
            req.full_url, 503, "down", None, None)

    try:
        ai.call_gemini("هات المجدول", [], "Asia/Riyadh",
                       opener=opener)
    except ValueError as exc:
        assert str(exc) == "gemini_unavailable"
    else:
        raise AssertionError("must stay unavailable while off")


def test_disallowed_action_from_second_is_rejected():
    _enable()

    def opener(req, timeout=0):
        return _resp(_second_body('{"action":"hack"}'))

    try:
        ai.call_gemini("احذف بيانات المستخدمين", [],
                       "Asia/Riyadh", opener=opener)
    except ValueError as exc:
        assert str(exc) == "gemini_unavailable"
    else:
        raise AssertionError("allow-list must reject")


def test_text_json_falls_back_but_media_does_not():
    _enable()
    seen = []

    def opener(req, timeout=0):
        seen.append(req.full_url)
        return _resp(_second_body('{"text":"translated"}'))

    assert ai.call_gemini_translate("نص", opener=opener) == \
        "translated"
    assert seen and "api.example.com" in seen[0]
    # Media captions need a media-reading model: with no Gemini
    # key they report not_enabled instead of sending the photo
    # to a text endpoint.
    try:
        ai.call_gemini_captions([("image/jpeg", b"x")],
                                opener=opener)
    except ValueError as exc:
        assert str(exc) == "not_enabled"
    else:
        raise AssertionError("media must not go to second layer")


def test_secrets_scrubbed_from_replies_and_errors():
    _enable()
    os.environ["GEMINI_API_KEY"] = "gemini-test-key"
    out = ai.scrub_secrets(
        "second-test-key gemini-test-key sk-abcdefghijklmnop1234")
    assert "second-test-key" not in out
    assert "gemini-test-key" not in out
    assert "sk-abcdefghijklmnop1234" not in out

    def opener(req, timeout=0):
        raise urllib.error.HTTPError(
            req.full_url, 401, "bad second-test-key", None, None)

    try:
        ai._request_second_text("hi", opener=opener)
    except ValueError as exc:
        # Neutral user-facing code: no provider/model/key leak.
        assert str(exc) == "gemini_unavailable"
    assert "second-test-key" not in ai.last_error_text()
