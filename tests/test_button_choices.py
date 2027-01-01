"""Buttons instead of typing تم / كل يوم 1 / times; panel moves down."""
import asyncio, os, sys
from types import SimpleNamespace
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot

def capture(monkeypatch):
    seen=[]
    async def fake(update, context, text, reply_markup=None, fresh=False):
        seen.append((text, reply_markup))
    monkeypatch.setattr(bot, "render", fake)
    return seen

def labels(m): return [b.text for r in m.inline_keyboard for b in r]
def cbs(m): return [b.callback_data for r in m.inline_keyboard for b in r if b.callback_data]
def no_emoji(m): return all(not any(ord(c)>0x2500 for c in x) for x in labels(m))
def upd(): return SimpleNamespace(effective_user=SimpleNamespace(id=1), callback_query=None)

def test_when_and_recurrence_are_buttons(monkeypatch):
    seen=capture(monkeypatch); ctx=SimpleNamespace(user_data={})
    asyncio.run(bot.show_when(upd(), ctx))
    assert {"بعد ساعة","اليوم 8 مساءً","بكرة 8 مساءً"} <= set(labels(seen[-1][1]))
    assert "when:preset:tom20" in cbs(seen[-1][1]) and no_emoji(seen[-1][1])
    asyncio.run(bot.ask_recurrence(upd(), ctx))
    assert {"كل يوم","كل يومين","كل 3 أيام","كل أسبوع"} <= set(labels(seen[-1][1]))
    assert "rec:interval:3" in cbs(seen[-1][1]) and no_emoji(seen[-1][1])

def test_batch_start_interval_confirm_buttons(monkeypatch):
    seen=capture(monkeypatch)
    ctx=SimpleNamespace(user_data={"batch_items":[{},{}],"channel":{"title":"قناة"}})
    asyncio.run(bot.batch_ask_config(upd(), ctx))
    assert "batch_start:tom20" in cbs(seen[-1][1])
    assert "اكتب" not in seen[-1][0]
    ctx.user_data["batch_start"]=bot.preset_when("tom20")
    asyncio.run(bot.batch_ask_interval(upd(), ctx))
    assert {"كل يوم","كل يومين","كل أسبوع"} <= set(labels(seen[-1][1]))
    assert "batch_interval:1" in cbs(seen[-1][1])
    ctx.user_data["batch_interval"]=1
    asyncio.run(bot.batch_confirm_screen(upd(), ctx))
    assert "تأكيد الجدولة" in labels(seen[-1][1])
    assert "batch_confirm" in cbs(seen[-1][1]) and no_emoji(seen[-1][1])

def test_preset_when_future():
    from datetime import datetime, timezone
    for k in ("1h","3h","today20","tom9","tom20","d2_20"):
        assert bot.preset_when(k) > datetime.now(timezone.utc)

def test_post_detail_has_reschedule_third_button(monkeypatch):
    seen=capture(monkeypatch)
    monkeypatch.setattr(bot.store, "get", lambda c,i: {
        "id":"p1","created_by":1,"scheduled_at":"2027-01-05T17:00:00+00:00",
        "channel_title":"قناة","content":{"type":"text","text":"منشور"}})
    monkeypatch.setattr(bot, "visible", lambda *a, **k: True)
    asyncio.run(bot.post_detail(upd(), SimpleNamespace(user_data={}), "p1"))
    row=seen[-1][1].inline_keyboard[0]
    assert [b.text for b in row]==["انشر الآن","تغيير موعد النشر","حذف"]
    assert row[1].callback_data=="post_resched:p1" and no_emoji(seen[-1][1])

def test_reschedule_screen_preset_buttons(monkeypatch):
    seen=capture(monkeypatch)
    monkeypatch.setattr(bot.store, "get", lambda c,i: {
        "id":"p1","created_by":1,"scheduled_at":"2027-01-05T17:00:00+00:00"})
    monkeypatch.setattr(bot, "visible", lambda *a, **k: True)
    asyncio.run(bot.post_reschedule_screen(
        upd(), SimpleNamespace(user_data={}), "p1"))
    assert "post_when:p1:tom20" in cbs(seen[-1][1])
    assert "بكرة 8 مساءً" in labels(seen[-1][1]) and no_emoji(seen[-1][1])
