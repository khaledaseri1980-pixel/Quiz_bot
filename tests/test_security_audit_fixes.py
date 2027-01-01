"""Security-audit fixes (2027-01-01): role minting, backup/restore
gates, visible() isolation, SSRF DNS/redirect guard."""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import store as store_module
import word_actions

OWNER, ATK, VICTIM = 999, 2002, 1001


def setup_bot(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", {OWNER})
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append(text)

    monkeypatch.setattr(bot, "render", fake_render)
    return fresh, seen


def test_stored_owner_role_grants_nothing(tmp_path, monkeypatch):
    fresh, _ = setup_bot(tmp_path, monkeypatch)
    fresh.put("roles", str(ATK), {"user_id": ATK, "role": "owner"})
    assert bot.user_role(ATK) is None
    assert not bot.allowed(ATK, "manage_roles")
    assert bot.user_role(OWNER) == "owner"


def test_backup_restore_roles_owner_only(tmp_path, monkeypatch):
    fresh, _ = setup_bot(tmp_path, monkeypatch)
    for role in ("admin", "manager", "editor", "viewer"):
        fresh.put("roles", str(ATK), {"user_id": ATK, "role": role})
        for action in ("backup", "restore", "manage_roles"):
            assert not bot.allowed(ATK, action), (role, action)
    for action in ("backup", "restore", "manage_roles"):
        assert bot.allowed(OWNER, action)


def test_visible_isolation_for_global_ranks(tmp_path, monkeypatch):
    fresh, _ = setup_bot(tmp_path, monkeypatch)
    doc = {"created_by": VICTIM}
    for role in ("manager", "supervisor", "editor", "vip", "viewer"):
        fresh.put("roles", str(ATK), {"user_id": ATK, "role": role})
        assert not bot.visible(doc, ATK, "created_by"), role
    assert bot.visible(doc, VICTIM, "created_by")
    assert bot.visible(doc, OWNER, "created_by")


def test_stale_users_shared_grants_no_role(tmp_path, monkeypatch):
    fresh, _ = setup_bot(tmp_path, monkeypatch)
    fresh.put("users", str(ATK), {"id": str(ATK), "user_id": ATK,
                                  "welcomed": True,
                                  "settings": {"language": "ar"}})
    sent = []

    class FakeBot:
        async def send_message(self, *a, **k):
            sent.append(a)

        async def get_chat_member(self, chat_id, user_id):
            return SimpleNamespace(status="member")

    update = SimpleNamespace(
        update_id=1, callback_query=None,
        effective_user=SimpleNamespace(
            id=ATK, username="atk", first_name="A", language_code="ar"),
        effective_chat=SimpleNamespace(id=ATK),
        effective_message=SimpleNamespace(message_id=1, chat_id=ATK),
        message=SimpleNamespace(
            text=None, chat_shared=None, forward_origin=None,
            users_shared=SimpleNamespace(users=[SimpleNamespace(
                user_id=ATK)])))
    context = SimpleNamespace(
        user_data={"role_choice": "admin"}, bot=FakeBot(),
        application=None)
    # No live role_pick state: the stale picker button is refused.
    asyncio.run(bot._on_message_inner(update, context))
    assert fresh.get("roles", str(ATK)) is None


def test_restore_never_restores_roles():
    payload = {"app": "telegram-automation-bot", "data": {
        "roles": [{"user_id": ATK, "role": "owner"}],
        "channels": [{"id": "c1", "added_by": VICTIM}]}}
    clean = core.validate_backup(payload)
    assert clean["roles"] == []
    assert clean["channels"]


def test_ssrf_dns_and_redirect_guard(monkeypatch):
    monkeypatch.setattr(
        word_actions.socket, "getaddrinfo",
        lambda host, port: [(2, 1, 6, "", ("169.254.169.254", 0))])
    assert word_actions._url_blocked("https://evil.example/x")
    handler = word_actions._GuardedRedirectHandler()
    req = word_actions.urllib.request.Request("https://ok.example/")
    try:
        handler.redirect_request(
            req, None, 302, "Found", {}, "http://127.0.0.1/admin")
        raise AssertionError("redirect to private allowed")
    except ValueError:
        pass
    monkeypatch.setattr(
        word_actions.socket, "getaddrinfo",
        lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 0))])
    assert not word_actions._url_blocked("https://example.com/a")
