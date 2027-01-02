"""Sim 2027-01-02 07:58: pending secrets/ages/crashes, glossary nouns."""
import json
import math
import time

import glossary
import pending_state as ps


class FakeStore:
    def __init__(self, rec=None, fail_get=False):
        self.rec = rec or {}
        self.puts = []
        self.fail_get = fail_get

    def get(self, coll, doc_id):
        if self.fail_get:
            raise RuntimeError("storage down")
        return self.rec

    def put(self, coll, doc_id, doc):
        self.puts.append(doc)
        self.rec = doc


def seed(uid, payload):
    ps._seen.pop(uid, None)
    return FakeStore({"data": payload if isinstance(payload, str)
                      else json.dumps(payload), "saved_at": time.time()})


def test_secret_named_keys_never_persist():
    store = FakeStore()
    ps.end(store, 101, {"ai_plan": {"action": "publish", "otp_code": "123456",
                                    "api-key": "sk-x",
                                    "card_number": "4111111111111111"},
                        "ai_charge_receipt": {"pin": "9876",
                                              "verification_code": "555111"}})
    saved = store.puts[-1]["data"]
    for secret in ("123456", "sk-x", "4111111111111111", "9876", "555111"):
        assert secret not in saved


def test_bad_plan_age_never_immortalises_plan():
    for uid, payload in (
            (102, {"ai_plan": {"a": 1}, "_plan_age": -999999}),
            (103, '{"ai_plan": {"a": 1}, "_plan_age": NaN}'),
            (104, {"ai_plan": {"a": 1}, "ai_plan_at": "أمس"})):
        ud = {}
        assert ps.begin(seed(uid, payload), uid, ud) is True
        at = ud["ai_plan_at"]
        assert isinstance(at, float) and math.isfinite(at)
        assert at <= time.monotonic() + 1
        ps.end(FakeStore(), uid, ud)  # must not crash


def test_unserializable_value_does_not_lose_pending():
    store = FakeStore()
    ps.end(store, 105, {"ai_plan": {"action": "publish", "text": "تشكيلة"},
                        "batch_order": {"a", "b"}, "ratio": float("inf")})
    saved = json.loads(store.puts[-1]["data"])
    assert saved["ai_plan"]["text"] == "تشكيلة"
    assert sorted(saved["batch_order"]) == ["a", "b"]
    assert saved["ratio"] is None


def test_storage_read_failure_refuses_instead_of_crashing():
    ps._seen.pop(106, None)
    assert ps.begin(FakeStore(fail_get=True), 106, {}) is False


def test_glossary_noun_forms_and_wadi():
    hints = glossary.hints("جدولة المنشور وحذف القديم")
    assert "= schedule" in hints and "= delete" in hints
    assert "= delete" in glossary.hints("إلغاء نشر العرض")
    hints = glossary.hints("ودي أحذف صورة القطة")
    assert "= delete" in hints and "= publish now" not in hints


def test_glossary_giant_text_stays_fast():
    t0 = time.time()
    hints = glossary.hints("انشر إعلان سيارة " * 20000)
    assert time.time() - t0 < 2.0 and "= publish now" in hints
