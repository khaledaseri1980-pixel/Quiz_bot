"""fixall storage/money: split discount ledgers, ad-balance
withdrawal holds, bounded stale cache."""
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ads_market  # noqa: E402
import core  # noqa: E402
from store import CachedStore, JsonStore  # noqa: E402

NOW = datetime(2027, 1, 2, tzinfo=timezone.utc)


def make_store(tmp_path):
    return CachedStore(JsonStore(str(tmp_path / "data.json")))


def referral_code(**over):
    code = {"id": "PARTNER1", "code": "PARTNER1", "type": "percent",
            "value": 10, "active": True, "referral": True,
            "affiliate_user_id": 999, "affiliate_name": "شريك",
            "commission_type": "percent", "commission_value": 20,
            "used_count": 0, "redemptions": [],
            "referral_sales": [], "commission_payouts": []}
    code.update(over)
    return code


def pay_with_code(store, uid, charge, amount=500, base=NOW):
    """Simulate bot.py's payment transaction using the tx helpers."""
    keys = [("payments", charge)] + core.discount_tx_keys(
        "PARTNER1", charge, uid)

    def fn(current):
        if current[("payments", charge)]:
            return {}, {"consumed": False, "reason": "duplicate"}
        used = core.discount_used_by_user_tx(current, "PARTNER1", uid)
        updates, result = core.apply_discount_tx(
            current, "PARTNER1", uid, f"u{uid}", "pro", 600, amount,
            charge, base=base)
        result = {**result, "used_before": used}
        if result["consumed"]:
            updates[("payments", charge)] = {"id": charge,
                                             "user_id": uid}
        return updates, result

    return store.transact_docs(keys, fn)


# ------------------------------------------------ split ledgers
def test_split_redemption_and_sale_do_not_grow_code_doc(tmp_path):
    store = make_store(tmp_path)
    store.put("discount_codes", "PARTNER1", referral_code())
    for i in range(50):
        result = pay_with_code(store, 1000 + i, f"charge-{i}")
        assert result["consumed"] and result["sale"]
    code = store.get("discount_codes", "PARTNER1")
    assert code["redemptions"] == [] and code["referral_sales"] == []
    assert code["used_count"] == 50
    stats = core.referral_stats(code)
    assert stats == {"paying_users": 50, "sales_count": 50,
                     "gross_stars": 25000, "commission_total": 5000,
                     "commission_paid": 0,
                     "commission_remaining": 5000}
    assert len(store.list_where(
        "discount_redemptions", "code", "PARTNER1")) == 50
    # Isolation: another code's entries are not returned.
    assert store.list_where(
        "discount_redemptions", "code", "OTHER99") == []


def test_split_duplicate_charge_and_per_user_count(tmp_path):
    store = make_store(tmp_path)
    store.put("discount_codes", "PARTNER1", referral_code())
    assert pay_with_code(store, 7, "c1")["used_before"] == 0
    assert pay_with_code(store, 7, "c2")["used_before"] == 1
    again = pay_with_code(store, 7, "c1")
    assert not again["consumed"] and again["reason"] == "duplicate"
    code = store.get("discount_codes", "PARTNER1")
    assert code["used_count"] == 2
    assert core.referral_stats(code)["sales_count"] == 2


def test_split_concurrent_payments_same_and_different_charges(tmp_path):
    store = make_store(tmp_path)
    store.put("discount_codes", "PARTNER1", referral_code())
    results = []

    def worker(i):
        # Half the threads replay the same charge.
        charge = "shared" if i % 2 == 0 else f"charge-{i}"
        results.append(pay_with_code(store, 2000 + i, charge))

    threads = [threading.Thread(target=worker, args=(i,))
               for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    consumed = [r for r in results if r["consumed"]]
    assert len(consumed) == 11  # 1 shared + 10 distinct
    code = store.get("discount_codes", "PARTNER1")
    assert code["used_count"] == 11
    assert core.referral_stats(code)["commission_total"] == 1100


def test_migration_copies_strips_and_is_idempotent(tmp_path):
    store = make_store(tmp_path)
    code = referral_code()
    for i in range(1200):  # thousands-scale legacy lists
        code, consumed = core.redeem_discount(
            code, 3000 + (i % 100), "pro", 600, 500, f"old-{i}",
            base=NOW)
        assert consumed
        code, sale = core.record_referral_sale(
            code, 3000 + (i % 100), "buyer", "pro", 500, f"old-{i}",
            base=NOW)
        assert sale
    code, payout = core.record_commission_payout(
        code, 1000, "pay-1", base=NOW)
    assert payout
    before = core.referral_stats(code)
    store.put("discount_codes", "PARTNER1", code)

    report = core.migrate_discount_code(store, "PARTNER1", chunk=300)
    assert report["ok"] and report["stripped"] == {
        "redemptions": 1200, "sales": 1200, "payouts": 1}
    migrated = store.get("discount_codes", "PARTNER1")
    assert migrated["redemptions"] == []
    assert migrated["referral_sales"] == []
    assert migrated["commission_payouts"] == []
    assert migrated["used_count"] == 1200
    assert core.referral_stats(migrated) == before
    assert len(store.list_where(
        "referral_sales", "code", "PARTNER1")) == 1200

    # Re-run: nothing left to copy/strip, totals unchanged.
    report2 = core.migrate_discount_code(store, "PARTNER1")
    assert report2["stripped"] == {"redemptions": 0, "sales": 0,
                                   "payouts": 0}
    assert core.referral_stats(
        store.get("discount_codes", "PARTNER1")) == before

    # Per-user limit still exact after migration (12 uses each),
    # and an old charge replay is still a duplicate.
    result = pay_with_code(store, 3000, "new-1",
                           base=NOW + timedelta(days=1))
    assert result["used_before"] == 12 and result["consumed"]
    replay = pay_with_code(store, 3001, "old-5")
    assert not replay["consumed"]
    sales = core.list_code_entries(store, "PARTNER1", "sales", 5)
    assert len(sales) == 5
    assert sales[0]["charge_id"] == "new-1"


def test_migration_keeps_malformed_entries_and_concurrent_append(
        tmp_path):
    store = make_store(tmp_path)
    code = referral_code(redemptions=[
        {"user_id": 1, "charge_id": "ok-1", "at": core.iso(NOW)},
        {"user_id": 2, "at": core.iso(NOW)}],  # no charge id
        used_count=2)
    store.put("discount_codes", "PARTNER1", code)
    report = core.migrate_discount_code(store, "PARTNER1")
    assert report["skipped"] == 1
    migrated = store.get("discount_codes", "PARTNER1")
    assert len(migrated["redemptions"]) == 1  # malformed kept
    assert migrated["used_count"] == 2
    # Legacy pure path after migration must not shrink used_count.
    updated, consumed = core.redeem_discount(
        migrated, 9, "pro", 600, 500, "legacy-new", base=NOW)
    assert consumed and updated["used_count"] == 3


def test_payout_tx_duplicate_and_overpay(tmp_path):
    store = make_store(tmp_path)
    store.put("discount_codes", "PARTNER1", referral_code())
    pay_with_code(store, 7, "c1")  # commission 100
    payout, reason = core.record_commission_payout_tx(
        store, "PARTNER1", 60, "payout-1", base=NOW)
    assert payout and payout["amount"] == 60
    again, reason = core.record_commission_payout_tx(
        store, "PARTNER1", 60, "payout-1", base=NOW)
    assert again is None and reason == "duplicate"
    over, reason = core.record_commission_payout_tx(
        store, "PARTNER1", 41, "payout-2", base=NOW)
    assert over is None and reason == "amount"
    code = store.get("discount_codes", "PARTNER1")
    assert code["commission_payouts"] == []
    assert core.referral_stats(code)["commission_remaining"] == 40
    rows = core.list_code_entries(store, "PARTNER1", "payouts")
    assert [r["payout_id"] for r in rows] == ["payout-1"]


def test_delete_code_ledger_removes_only_that_code(tmp_path):
    store = make_store(tmp_path)
    store.put("discount_codes", "PARTNER1", referral_code())
    pay_with_code(store, 7, "c1")
    removed = core.delete_code_ledger(store, "PARTNER1")
    assert removed["discount_redemptions"] == 1
    assert removed["referral_sales"] == 1
    assert store.list_where(
        "discount_redemptions", "code", "PARTNER1") == []


def test_ledger_input_validation_no_injection(tmp_path):
    store = make_store(tmp_path)
    with pytest.raises(ValueError):
        core.discount_tx_keys("../etc", "c1", 7)
    with pytest.raises(ValueError):
        core.discount_tx_keys("PARTNER1", "bad\x00charge", 7)
    with pytest.raises(ValueError):
        core.list_code_entries(store, "PARTNER1", "users")
    with pytest.raises(ValueError):
        store.list_where("users", "id;drop", "1")
    with pytest.raises(ValueError):
        store.list_where("no_such_collection", "id", "1")


# ------------------------------------------------ ad withdrawals
def funded_store(tmp_path, uid=42, balance=5000):
    store = make_store(tmp_path)
    store.put("ad_balances", str(uid),
              {"id": str(uid), "balance": balance})
    return store


def test_withdrawal_hold_settle_exactly_once(tmp_path):
    store = funded_store(tmp_path)
    result = ads_market.request_ad_withdrawal(
        store, 42, 2000, "tap-key-0001", now=NOW)
    assert result["ok"] and result["available"] == 3000
    assert result["held"] == 2000
    wid = result["withdrawal"]["id"]
    # Double-tap / retry with same key: no second deduction.
    again = ads_market.request_ad_withdrawal(
        store, 42, 2000, "tap-key-0001", now=NOW)
    assert again["ok"] and again["reason"] == "duplicate"
    assert again["available"] == 3000 and again["held"] == 2000
    # Same key, different amount: refused.
    conflict = ads_market.request_ad_withdrawal(
        store, 42, 2500, "tap-key-0001", now=NOW)
    assert not conflict["ok"] and conflict["reason"] == "key_conflict"

    settled = ads_market.settle_ad_withdrawal(
        store, wid, 1, external_ref="fragment-ref", now=NOW)
    assert settled["ok"] and settled["held"] == 0
    assert settled["available"] == 3000
    assert settled["withdrawal"]["status"] == "settled"
    # Settling or rejecting again moves nothing.
    for fn in (ads_market.settle_ad_withdrawal,
               ads_market.reject_ad_withdrawal):
        repeat = fn(store, wid, 1, now=NOW)
        assert not repeat["ok"]
        assert repeat["reason"] == "already_finished"
        assert repeat["available"] == 3000 and repeat["held"] == 0
    rows = ads_market.list_ad_withdrawals(store, 42)
    assert len(rows) == 1 and rows[0]["external_ref"] == "fragment-ref"
    assert ads_market.list_ad_withdrawals(store, 43) == []


def test_withdrawal_reject_and_expire_return_money(tmp_path):
    store = funded_store(tmp_path)
    first = ads_market.request_ad_withdrawal(
        store, 42, 1500, "tap-key-0002", now=NOW, hold_hours=1)
    rejected = ads_market.reject_ad_withdrawal(
        store, first["withdrawal"]["id"], 1, now=NOW)
    assert rejected["ok"] and rejected["available"] == 5000
    assert rejected["held"] == 0

    second = ads_market.request_ad_withdrawal(
        store, 42, 1500, "tap-key-0003", now=NOW, hold_hours=1)
    wid = second["withdrawal"]["id"]
    early = ads_market.release_expired_ad_withdrawal(
        store, wid, now=NOW + timedelta(minutes=30))
    assert not early["ok"] and early["reason"] == "not_expired"
    late_settle = ads_market.settle_ad_withdrawal(
        store, wid, 1, now=NOW + timedelta(hours=2))
    assert not late_settle["ok"] and late_settle["reason"] == "expired"
    released = ads_market.release_expired_ad_withdrawal(
        store, wid, now=NOW + timedelta(hours=2))
    assert released["ok"] and released["available"] == 5000
    assert released["held"] == 0
    assert released["withdrawal"]["status"] == "returned"


def test_withdrawal_limits_and_validation(tmp_path):
    store = funded_store(tmp_path, balance=1200)
    below = ads_market.request_ad_withdrawal(
        store, 42, 999, "tap-key-0004", now=NOW)
    assert not below["ok"] and below["reason"] == "below_minimum"
    over = ads_market.request_ad_withdrawal(
        store, 42, 1201, "tap-key-0005", now=NOW)
    assert not over["ok"] and over["reason"] == "insufficient"
    for bad in (lambda: ads_market.request_ad_withdrawal(
                    store, 42, 1000.5, "tap-key-0006"),
                lambda: ads_market.request_ad_withdrawal(
                    store, 42, True, "tap-key-0006"),
                lambda: ads_market.request_ad_withdrawal(
                    store, -1, 1000, "tap-key-0006"),
                lambda: ads_market.request_ad_withdrawal(
                    store, 42, 1000, "short"),
                lambda: ads_market.request_ad_withdrawal(
                    store, 42, 1000, "bad key with spaces!!"),
                lambda: ads_market.settle_ad_withdrawal(
                    store, "../../etc", 1)):
        with pytest.raises(ValueError):
            bad()
    doc = store.get("ad_balances", "42")
    assert doc["balance"] == 1200 and not doc.get("held")


def test_withdrawal_concurrent_full_balance_one_wins(tmp_path):
    store = funded_store(tmp_path, balance=3000)
    results = []

    def worker(i):
        results.append(ads_market.request_ad_withdrawal(
            store, 42, 3000, f"race-key-{i:04d}", now=NOW))

    threads = [threading.Thread(target=worker, args=(i,))
               for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(1 for r in results if r["ok"]) == 1
    doc = store.get("ad_balances", "42")
    assert doc["balance"] == 0 and doc["held"] == 3000
    # Same-key stampede also deducts once.
    store2 = funded_store(tmp_path, uid=43, balance=3000)
    results2 = []
    threads = [threading.Thread(
        target=lambda: results2.append(
            ads_market.request_ad_withdrawal(
                store2, 43, 3000, "same-key-0001", now=NOW)))
        for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(r["ok"] for r in results2)
    doc2 = store2.get("ad_balances", "43")
    assert doc2["balance"] == 0 and doc2["held"] == 3000


# ------------------------------------------------ bounded stale cache
class FlakyStore:
    backend = "flaky"

    def __init__(self):
        self.down = False
        self.data = {
            "roles": {"1": {"id": "1", "role": "owner"}},
            "ad_balances": {"1": {"id": "1", "balance": 900}},
            "posts": {"p1": {"id": "p1", "title": "x"}},
        }

    def get(self, collection, doc_id):
        if self.down:
            raise RuntimeError("storage down")
        doc = self.data.get(collection, {}).get(str(doc_id))
        return dict(doc) if doc else None

    def list(self, collection):
        if self.down:
            raise RuntimeError("storage down")
        return [dict(d) for d in self.data.get(collection, {}).values()]


def test_sensitive_stale_capped_then_fails_closed():
    inner = FlakyStore()
    now = [1000.0]
    cached = CachedStore(inner, ttls={"roles": 10, "ad_balances": 10},
                         clock=lambda: now[0],
                         sensitive_max_stale=60)
    assert cached.get("roles", "1")["role"] == "owner"
    assert cached.get("ad_balances", "1")["balance"] == 900
    inner.down = True
    now[0] += 30  # past TTL, inside stale cap: served
    assert cached.get("roles", "1")["role"] == "owner"
    now[0] += 100  # past TTL + cap: must not serve ancient role
    with pytest.raises(RuntimeError):
        cached.get("roles", "1")
    with pytest.raises(RuntimeError):
        cached.get("ad_balances", "1")
    # peek also stops reporting it.
    assert cached.peek_doc("roles", "1")[0] is False
    # Recovery: fresh data loads again.
    inner.down = False
    inner.data["roles"]["1"] = {"id": "1", "role": "viewer"}
    assert cached.get("roles", "1")["role"] == "viewer"


def test_nonsensitive_stale_has_longer_but_finite_cap():
    inner = FlakyStore()
    now = [1000.0]
    cached = CachedStore(inner, ttls={"posts": 10},
                         clock=lambda: now[0], max_stale=900)
    assert len(cached.list("posts")) == 1
    inner.down = True
    now[0] += 500
    assert len(cached.list("posts")) == 1  # within grace
    now[0] += 500  # past TTL + 900
    with pytest.raises(RuntimeError):
        cached.list("posts")
    assert cached.peek_list("posts")[0] is False


def test_write_through_does_not_renew_whole_list_stale_cap():
    inner = FlakyStore()
    inner.data["roles"]["2"] = {"id": "2", "role": "viewer"}
    # JsonStore-like put for write-through.
    inner.put = lambda c, i, d: inner.data[c].__setitem__(str(i), d)
    now = [1000.0]
    cached = CachedStore(inner, ttls={"roles": 10},
                         clock=lambda: now[0],
                         sensitive_max_stale=60)
    assert len(cached.list("roles")) == 2
    now[0] += 65  # list stale but inside cap
    cached.put("roles", "2", {"id": "2", "role": "editor"})
    now[0] += 10  # list now past cap despite the recent write
    inner.down = True
    with pytest.raises(RuntimeError):
        cached.list("roles")
    # The freshly written doc itself is still within its own cap.
    assert cached.get("roles", "2")["role"] == "editor"
