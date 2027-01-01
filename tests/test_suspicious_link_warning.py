"""Suspicious button-link warning (2027-01-01).

Owner decision: post button links stay allowed as they are, with a
warning only. A link that looks like phishing shows a clear warning
in the buttons preview, before scheduling/publishing, with continue
or edit choices; it is never blocked. Clean links pass silently.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core

UID = 970002


def test_suspicious_links_flagged():
    cases = [
        "https://alrajhi-login-verify.xyz/secure",   # brand lookalike
        "https://g00gle-accounts.com/login",          # leetspeak brand
        "https://bit.ly/3xYzAbc",                     # shortener
        "https://185.220.10.4/login",                 # IP host
        "http://example.com/offer",                   # unencrypted
        "https://paypal.com@evil-host.net/",          # userinfo trick
        "https://xn--pypal-4ve.com/",                 # punycode
        "https://login.secure.account.example.com/",  # many subdomains
    ]
    for url in cases:
        assert core.suspicious_link_reasons(url), url


def test_clean_links_pass_without_warning():
    cases = [
        "https://kahrabidia.com",
        "https://t.me/Kahrabidia",
        "tg://resolve?domain=Kahrabidia",
        "https://www.google.com/search?q=kahrabidia",
        "https://youtube.com/@KahrabidiaOfficial",
        "https://www.alrajhibank.com.sa/personal",
        "https://lafzo.app/pricing.html",
        "https://example.com/some-page",
    ]
    for url in cases:
        assert core.suspicious_link_reasons(url) == [], url


def _preview(monkeypatch, rows):
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))

    monkeypatch.setattr(bot, "render", fake_render)
    ctx = SimpleNamespace(user_data={"buttons": rows})
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=UID))
    asyncio.run(bot.preview_buttons(update, ctx))
    text, markup = seen[-1]
    labels = [b.text for row in markup.inline_keyboard for b in row]
    callbacks = [b.callback_data for row in markup.inline_keyboard
                 for b in row]
    return text, labels, callbacks


def test_preview_warns_and_offers_continue_or_edit(monkeypatch):
    rows = [[{"text": "اشترك",
              "url": "https://alrajhi-login-verify.xyz/secure"}]]
    text, labels, callbacks = _preview(monkeypatch, rows)
    assert "تنبيه: رابط يبدو مريبًا" in text
    assert "alrajhi-login-verify.xyz" in text
    # warning only: continuing stays possible, editing is offered
    assert "متابعة رغم التحذير" in labels
    assert "btn:confirm" in callbacks
    assert "تعديل الأزرار" in labels
    assert "btn:edit" in callbacks


def test_preview_clean_link_has_no_warning(monkeypatch):
    rows = [[{"text": "الموقع", "url": "https://kahrabidia.com"}]]
    text, labels, callbacks = _preview(monkeypatch, rows)
    assert "مريب" not in text
    assert "تأكيد الجدولة" in labels
    assert "btn:confirm" in callbacks
