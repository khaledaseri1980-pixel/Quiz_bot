"""Keep-awake health endpoint + GitHub Actions ping workflow."""
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
import bot  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def test_health_payload_is_secret_free():
    payload = bot.health_payload()
    assert payload["ok"] is True
    assert payload["service"] == "telegram-automation-bot"
    assert "store" in payload
    assert not any("token" in k.lower() or "secret" in k.lower()
                   for k in payload)


def test_health_endpoint_get_head_and_404():
    server, _thread = bot.start_health_server(port=0)
    port = server.server_address[1]
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/health", timeout=5) as resp:
            assert resp.status == 200
            assert resp.headers["Cache-Control"] == "no-store"
            assert json.loads(resp.read())["ok"] is True

        head = urllib.request.Request(
            f"http://127.0.0.1:{port}/health", method="HEAD")
        with urllib.request.urlopen(head, timeout=5) as resp:
            assert resp.status == 200
            assert resp.read() == b""

        try:
            urllib.request.urlopen(
                f"http://127.0.0.1:{port}/nope", timeout=5)
            raise AssertionError("unknown path must 404")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
    finally:
        server.shutdown()
        server.server_close()


def test_keep_awake_workflow_pings_every_5_minutes():
    workflow = (ROOT / ".github" / "workflows" /
                "keep-awake.yml").read_text(encoding="utf-8")
    assert 'cron: "2-59/5 * * * *"' in workflow
    assert "workflow_dispatch:" in workflow
    assert "vars.RENDER_SERVICE_URL" in workflow
    assert "secrets.RENDER_SERVICE_URL" in workflow
    assert "/health" in workflow
    assert "--max-time 120" in workflow  # allow cold-start wake-up


def test_render_health_check_path_and_readme_setup():
    assert "healthCheckPath: /health" in (
        ROOT / "render.yaml").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "RENDER_SERVICE_URL" in readme
    assert "750 ساعة" in readme
    assert "60 يوم" in readme
