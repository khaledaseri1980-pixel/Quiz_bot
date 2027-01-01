"""Regression tests: audit remainder + duplicates, 2027-01-01."""
import asyncio
import os
import pathlib
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("AUTOMATION_CONTACT_USERNAME", "@ownername")
import bot
import media_caption
import store as store_module

ROOT = pathlib.Path(__file__).resolve().parents[1]


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard
            for b in row if b.callback_data]


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(
        bot, "store", store_module.JsonStore(str(tmp_path / "d.json")))


def test_settings_split_and_duplicates_removed(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    settings = bot.get_user_settings(111)
    menu = bot.settings_menu(111, settings)
    assert callbacks(menu) == [
        "settings:sec:general", "settings:sec:publishing",
        "settings:sec:data", "home"]
    for dup in ("invite:settings", "guide_search", "diagnose",
                "tour", "service_status"):
        assert dup not in callbacks(menu)
    general = bot.settings_menu(111, settings, "general")
    assert "language" in callbacks(general)
    assert "appearance" in callbacks(general)
    assert callbacks(general)[-1] == "settings"
    # English doors
    settings["language"] = "en"
    assert labels(bot.settings_menu(111, settings))[:3] == [
        "General", "Publishing", "My data"]


def test_templates_pagination_and_english(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    for i in range(20):
        bot.store.put("templates", f"t{i}", {
            "id": f"t{i}", "name": f"قالب {i}", "body": "x",
            "added_by": 222})
    captured = {}

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        captured["text"] = text
        captured["markup"] = reply_markup

    monkeypatch.setattr(bot, "render", fake_render)

    class User:
        id = 222

    class Update:
        effective_user = User()
        callback_query = None

    class Context:
        user_data = {}

    asyncio.run(bot.show_templates(Update(), Context(), page=1))
    cbs = callbacks(captured["markup"])
    assert "templates:page:0" in cbs
    assert "templates:page:2" in cbs
    assert len([c for c in cbs if c.startswith("tpl:")]) == 8
    assert "TEMPLATES_HELP_TEXT_EN" in (ROOT / "bot.py").read_text()


def test_truncation_notice_and_no_pretruncate():
    src = (ROOT / "bot.py").read_text()
    assert "يعرض أول" in src
    assert "Showing the first" in src
    assert 'render(update, context, "\\n".join(lines)[:3500]' not in src


def test_fair_use_disclosure():
    for plan in ("free", "basic", "pro", "teams", "agency"):
        lines = bot.fair_use_lines(plan, "ar")
        assert any("يوميًا" in x for x in lines)
        assert any("مكتبة الوسائط" in x for x in lines)
    src = (ROOT / "bot.py").read_text()
    assert "سعات الاستخدام العادل" in src
    assert "Fair-use caps" in src


def test_health_scheduler_stopped(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    monkeypatch.setattr(bot, "_LAST_SCHEDULER_TICK", None)
    monkeypatch.setattr(
        bot, "STARTED_AT",
        datetime.now(timezone.utc) - timedelta(hours=1))
    payload = bot.health_payload()
    assert payload["ok"] is False
    assert payload["scheduler_ok"] is False


def test_media_unknown_duration_and_photo_document():
    cost, kind = media_caption.estimate_cost({
        "type": "document", "file_name": "v.mp4",
        "mime_type": "video/mp4", "file_size": 1000})
    assert (cost, kind) == (11, "video")
    cost, kind = media_caption.estimate_cost({
        "type": "document", "file_name": "a.mp3",
        "mime_type": "audio/mpeg", "file_size": 1000})
    assert (cost, kind) == (10, "audio")
    cost, kind = media_caption.estimate_cost({
        "type": "document", "file_name": "p.jpg",
        "mime_type": "image/jpeg",
        "file_size": 12 * 1024 * 1024})
    assert kind == "photo" and cost == 3
    assert "unknown duration" in media_caption.cost_explanation(
        "video", 11, "en")


def test_batch_caption_cap_constants():
    assert bot.AI_CAPTION_BATCH_MAX == 20
    assert bot.AI_CAPTION_CHUNK == 5
    src = (ROOT / "bot.py").read_text()
    assert "_caption_items_chunked" in src
    assert "وصلت سقف الدفعة 20 صورة" in src


def test_daily_reserve_atomic_and_refund_receipt(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    uid = 333
    bot.store.put("users", str(uid), {
        "id": str(uid), "user_id": uid, "plan": "free"})
    # free daily cap 5
    results = [bot.ai_reserve_daily(uid) for _ in range(7)]
    assert results == [True] * 5 + [False] * 2
    receipt = bot.ai_charge_request(uid, 3, "test")
    assert bot.ai_refund_request(uid, receipt) == 3
    # second refund of same receipt does nothing
    assert bot.ai_refund_request(uid, receipt) == 0


def test_marketplace_refund_resume_and_delete_decision():
    src = (ROOT / "bot.py").read_text()
    assert 'deal.get("status") == "refund_failed"' in src
    assert "last_refund_attempt_at" in src
    assert "بصمات المحذوف وأكواد الخصم العامة" in src
    assert '"impersonation_alerts"' in src
    assert '"group_cmd_pending"' in src


def test_protection_split_doors():
    src = (ROOT / "jabal_actions.py").read_text()
    assert "jb:protect_sec:" in src
    assert 'head == "protect_sec"' in src
