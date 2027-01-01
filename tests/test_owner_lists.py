import asyncio, sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
import bot

def test_groups_cover_all_lists():
    flat = str(bot.OWNER_GROUPS)
    assert "لوحة اليوم" in flat
    src = pathlib.Path(bot.__file__).read_text()
    for cb in ("ownl:paid", "ownl:free", "ownl:expiring", "ownl:topai",
               "ownl:new", "ownl:banned", "ownl:revenue",
               "ownl:channels", "ownl:deals", "ownl:errors",
               "ownl:gemini", "ownl:churn", "ownl:inactive",
               "ownl:weekly", "ownl:backup", "ownc:menu"):
        assert cb in src, cb

def test_owner_only_gate():
    class U: effective_user = type("x", (), {"id": 999999})()
    assert bot._is_owner(U()) is False

def test_paid_by_user_excludes_manual_refund():
    out = bot._paid_by_user([
        {"user_id": 5, "stars": 150, "paid_at": "2027-01-01"},
        {"user_id": 5, "stars": 0, "manual": True},
        {"user_id": 5, "stars": -150, "type": "refund"}])
    assert out[5]["total"] == 150

def test_gate_owner_exempt():
    if bot.OWNER_IDS:
        assert bot.gate_message(next(iter(bot.OWNER_IDS))) is None
