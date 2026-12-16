import os
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest

from ukrainian_llm_eval import spending_ledger
from ukrainian_llm_eval.core import digest
from ukrainian_llm_eval.spending_ledger import (
    LEDGER_SCHEMA,
    RESERVATION_SCHEMA,
    USAGE_BOUND_RESERVATION_SCHEMA,
    SharedSpendingLedger,
    SpendingCapExceeded,
    SpendingLedgerError,
)


def _reserve(path, reservation_id, amount):
    ledger = SharedSpendingLedger(path, ledger_id="issue5-public-evaluator", cap_micro_usd=100)
    return ledger.reserve(
        reservation_id,
        {"attempt_id": reservation_id},
        maximum_micro_usd=amount,
        funding_kind="metered",
        account_sha256="a" * 64,
    )


class _TrackedConnection:
    """Proxy that makes deterministic close observable without changing SQLite behavior."""

    def __init__(self, connection):
        object.__setattr__(self, "connection", connection)
        object.__setattr__(self, "closed", False)

    def __getattr__(self, name):
        return getattr(self.connection, name)

    def __setattr__(self, name, value):
        if name in {"connection", "closed"}:
            object.__setattr__(self, name, value)
        else:
            setattr(self.connection, name, value)

    def __enter__(self):
        self.connection.__enter__()
        return self

    def __exit__(self, *args):
        return self.connection.__exit__(*args)

    def close(self):
        self.closed = True
        self.connection.close()


def test_connections_close_after_success_and_reservation_error(monkeypatch, tmp_path):
    ledger = SharedSpendingLedger(
        tmp_path / "spending.sqlite3", ledger_id="issue5-public-evaluator", cap_micro_usd=100
    )
    opened = []
    real_connect = ledger._connect

    def tracked_connect():
        tracked = _TrackedConnection(real_connect())
        opened.append(tracked)
        return tracked

    monkeypatch.setattr(ledger, "_connect", tracked_connect)
    assert ledger.snapshot()["reservation_count"] == 0
    with pytest.raises(SpendingCapExceeded):
        ledger.reserve(
            "over-cap", {"attempt_id": "over-cap"}, maximum_micro_usd=101,
            funding_kind="metered", account_sha256="a" * 64,
        )
    assert len(opened) == 2
    assert all(connection.closed for connection in opened)


def test_initialize_error_closes_connection_without_gc(monkeypatch, tmp_path):
    path = tmp_path / "spending.sqlite3"
    SharedSpendingLedger(path, ledger_id="issue5-public-evaluator", cap_micro_usd=100)
    opened = []
    real_connect = spending_ledger.sqlite3.connect

    def tracked_connect(*args, **kwargs):
        tracked = _TrackedConnection(real_connect(*args, **kwargs))
        opened.append(tracked)
        return tracked

    monkeypatch.setattr(spending_ledger.sqlite3, "connect", tracked_connect)
    with pytest.raises(SpendingLedgerError, match="identity or cap drift"):
        SharedSpendingLedger(path, ledger_id="issue5-public-evaluator", cap_micro_usd=101)
    assert len(opened) == 1
    assert opened[0].closed is True


def test_connect_setup_error_closes_connection_before_context_ownership(monkeypatch, tmp_path):
    ledger = SharedSpendingLedger(
        tmp_path / "spending.sqlite3", ledger_id="issue5-public-evaluator", cap_micro_usd=100
    )
    opened = []
    real_connect = spending_ledger.sqlite3.connect

    class PragmaFailureConnection(_TrackedConnection):
        def execute(self, statement, *args, **kwargs):
            if statement == "PRAGMA busy_timeout = 30000":
                raise sqlite3.OperationalError("fixture PRAGMA failure")
            return self.connection.execute(statement, *args, **kwargs)

    def failing_connect(*args, **kwargs):
        tracked = PragmaFailureConnection(real_connect(*args, **kwargs))
        opened.append(tracked)
        return tracked

    monkeypatch.setattr(spending_ledger.sqlite3, "connect", failing_connect)
    with pytest.raises(sqlite3.OperationalError, match="PRAGMA failure"):
        ledger._connect()
    assert len(opened) == 1
    assert opened[0].closed is True


def test_concurrent_execution_roots_share_one_atomic_cap(tmp_path):
    path = tmp_path / "shared" / "spending.sqlite3"
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_reserve, path, f"reserve-{index}", 60) for index in range(2)]
    outcomes = []
    for future in futures:
        try:
            outcomes.append(future.result()["state"])
        except SpendingCapExceeded:
            outcomes.append("cap_exceeded")
    assert sorted(outcomes) == ["cap_exceeded", "unresolved"]
    snapshot = SharedSpendingLedger(
        path, ledger_id="issue5-public-evaluator", cap_micro_usd=100
    ).snapshot()
    assert snapshot["unresolved_new_spend_micro_usd"] == 60
    assert snapshot["remaining_new_spend_micro_usd"] == 40


def test_database_and_trusted_parent_are_owner_only_under_permissive_umask(tmp_path):
    path = tmp_path / "shared-private" / "spending.sqlite3"
    previous = os.umask(0)
    try:
        SharedSpendingLedger(path, ledger_id="issue5-public-evaluator", cap_micro_usd=100)
    finally:
        os.umask(previous)
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_timeout_retains_full_reservation_until_authoritative_settlement(tmp_path):
    path = tmp_path / "spending.sqlite3"
    _reserve(path, "reserve-timeout", 80)
    restarted = SharedSpendingLedger(path, ledger_id="issue5-public-evaluator", cap_micro_usd=100)
    with pytest.raises(SpendingCapExceeded):
        restarted.reserve(
            "reserve-next",
            {"attempt_id": "next"},
            maximum_micro_usd=21,
            funding_kind="metered",
            account_sha256="a" * 64,
        )
    assert restarted.get("reserve-timeout")["state"] == "unresolved"


def test_authoritative_settlement_releases_only_unused_and_replays_exactly(tmp_path):
    path = tmp_path / "spending.sqlite3"
    ledger = SharedSpendingLedger(path, ledger_id="issue5-public-evaluator", cap_micro_usd=100)
    reservation = _reserve(path, "reserve-one", 80)
    settled = ledger.settle("reserve-one", charged_micro_usd=25, evidence_sha256="b" * 64)
    assert settled["state"] == "settled"
    assert ledger.snapshot()["remaining_new_spend_micro_usd"] == 75
    replay = ledger.settle("reserve-one", charged_micro_usd=25, evidence_sha256="b" * 64)
    assert replay["replayed"] is True
    with pytest.raises(SpendingLedgerError, match="settlement drift"):
        ledger.settle("reserve-one", charged_micro_usd=24, evidence_sha256="b" * 64)
    assert reservation["reservation_sha256"] != settled["reservation_sha256"]


def test_usage_upper_bound_settlement_preserves_atomic_new_spend_invariant(tmp_path):
    path = tmp_path / "spending.sqlite3"
    ledger = SharedSpendingLedger(path, ledger_id="issue5-public-evaluator", cap_micro_usd=100)
    _reserve(path, "reserve-upper", 80)
    settled = ledger.settle(
        "reserve-upper",
        charged_micro_usd=30,
        evidence_sha256="f" * 64,
        settlement_kind="conservative_final_usage_upper_bound",
    )
    assert settled["schema"] == USAGE_BOUND_RESERVATION_SCHEMA
    assert settled["settlement_kind"] == "conservative_final_usage_upper_bound"
    assert ledger.snapshot()["settled_new_spend_upper_bounds_micro_usd"] == 30
    with pytest.raises(SpendingCapExceeded):
        _reserve(path, "reserve-over", 71)
    assert _reserve(path, "reserve-fit", 70)["state"] == "unresolved"


def test_v1_ledger_migrates_without_reinterpreting_account_charge_receipt(tmp_path):
    path = tmp_path / "legacy" / "spending.sqlite3"
    path.parent.mkdir(mode=0o700)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE ledger (singleton INTEGER PRIMARY KEY, schema TEXT NOT NULL, "
            "ledger_id TEXT NOT NULL, cap_micro_usd INTEGER NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE reservations (reservation_id TEXT PRIMARY KEY, binding_sha256 TEXT NOT NULL, "
            "funding_kind TEXT NOT NULL, account_sha256 TEXT NOT NULL, maximum_micro_usd INTEGER NOT NULL, "
            "state TEXT NOT NULL, settled_micro_usd INTEGER, settlement_evidence_sha256 TEXT, "
            "credit_reconciliation_sha256 TEXT)"
        )
        connection.execute(
            "INSERT INTO ledger VALUES(1, ?, ?, ?)",
            ("ukrainian-llm-eval.shared-spending-ledger.v1", "issue5-public-evaluator", 100),
        )
        connection.execute(
            "INSERT INTO reservations VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("legacy-charge", "a" * 64, "metered", "b" * 64, 80, "settled", 25, "c" * 64, None),
        )
    os.chmod(path, 0o600)

    ledger = SharedSpendingLedger(path, ledger_id="issue5-public-evaluator", cap_micro_usd=100)
    receipt = ledger.settle("legacy-charge", charged_micro_usd=25, evidence_sha256="c" * 64)
    body = {
        "schema": RESERVATION_SCHEMA,
        "ledger_id": "issue5-public-evaluator",
        "reservation_id": "legacy-charge",
        "binding_sha256": "a" * 64,
        "funding_kind": "metered",
        "account_sha256": "b" * 64,
        "maximum_micro_usd": 80,
        "state": "settled",
        "settled_micro_usd": 25,
        "settlement_evidence_sha256": "c" * 64,
        "credit_reconciliation_sha256": None,
    }
    assert receipt == body | {"reservation_sha256": digest(body), "replayed": True}
    assert ledger.snapshot()["schema"] == LEDGER_SCHEMA


def test_ledger_identity_and_cap_cannot_reset_at_new_execution_root(tmp_path):
    path = tmp_path / "spending.sqlite3"
    SharedSpendingLedger(path, ledger_id="issue5-public-evaluator", cap_micro_usd=100)
    with pytest.raises(SpendingLedgerError, match="identity or cap drift"):
        SharedSpendingLedger(path, ledger_id="issue5-public-evaluator", cap_micro_usd=101)
    with pytest.raises(SpendingLedgerError, match="identity or cap drift"):
        SharedSpendingLedger(path, ledger_id="other-experiment", cap_micro_usd=100)


def test_existing_credit_stays_retained_until_balance_reconciliation(tmp_path):
    ledger = SharedSpendingLedger(
        tmp_path / "spending.sqlite3", ledger_id="issue5-public-evaluator", cap_micro_usd=100
    )
    ledger.reserve(
        "credit-one", {"attempt_id": "one"}, maximum_micro_usd=80,
        funding_kind="existing_credit", account_sha256="c" * 64,
        credit_available_micro_usd=100,
    )
    ledger.settle("credit-one", charged_micro_usd=30, evidence_sha256="d" * 64)
    with pytest.raises(SpendingCapExceeded, match="existing-credit"):
        ledger.reserve(
            "credit-two", {"attempt_id": "two"}, maximum_micro_usd=71,
            funding_kind="existing_credit", account_sha256="c" * 64,
            credit_available_micro_usd=100,
        )
    ledger.reconcile_existing_credit("credit-one", evidence_sha256="e" * 64)
    assert ledger.reserve(
        "credit-two", {"attempt_id": "two"}, maximum_micro_usd=71,
        funding_kind="existing_credit", account_sha256="c" * 64,
        credit_available_micro_usd=100,
    )["state"] == "unresolved"


def test_usage_upper_bound_existing_credit_stays_counted_until_reconciliation(tmp_path):
    ledger = SharedSpendingLedger(
        tmp_path / "spending.sqlite3", ledger_id="issue5-public-evaluator", cap_micro_usd=100
    )
    ledger.reserve(
        "credit-upper", {"attempt_id": "one"}, maximum_micro_usd=80,
        funding_kind="existing_credit", account_sha256="c" * 64,
        credit_available_micro_usd=100,
    )
    ledger.settle(
        "credit-upper", charged_micro_usd=30, evidence_sha256="d" * 64,
        settlement_kind="conservative_final_usage_upper_bound",
    )
    with pytest.raises(SpendingCapExceeded, match="existing-credit"):
        ledger.reserve(
            "credit-next", {"attempt_id": "two"}, maximum_micro_usd=71,
            funding_kind="existing_credit", account_sha256="c" * 64,
            credit_available_micro_usd=100,
        )
    ledger.reconcile_existing_credit("credit-upper", evidence_sha256="e" * 64)
    assert ledger.reserve(
        "credit-next", {"attempt_id": "two"}, maximum_micro_usd=71,
        funding_kind="existing_credit", account_sha256="c" * 64,
        credit_available_micro_usd=100,
    )["state"] == "unresolved"


def test_gross_cap_counts_credit_even_after_reconciliation_and_cannot_be_downgraded(tmp_path):
    path = tmp_path / "pilot" / "shared.db"
    policy = {"ledger_id": "pilot", "cap_micro_usd": 25_000_000}
    ledger = SharedSpendingLedger(path, **policy, gross_cap_micro_usd=25_000_000)
    ledger.reserve("first", {}, maximum_micro_usd=16_000_000, funding_kind="existing_credit",
                   account_sha256="b" * 64, credit_available_micro_usd=16_000_000)
    for gross in (None, 26_000_000):
        with pytest.raises(SpendingLedgerError, match="drift"):
            SharedSpendingLedger(path, **policy, gross_cap_micro_usd=gross)
    metered = {"funding_kind": "metered", "account_sha256": "a" * 64}
    with pytest.raises(SpendingCapExceeded, match="gross"):
        ledger.reserve("next", {}, maximum_micro_usd=10_000_000, **metered)
    ledger.settle("first", charged_micro_usd=16_000_000, evidence_sha256="c" * 64)
    ledger.reconcile_existing_credit("first", evidence_sha256="d" * 64)
    with pytest.raises(SpendingCapExceeded, match="gross"):
        ledger.reserve("next", {}, maximum_micro_usd=10_000_000, **metered)
    ledger.reserve("fits", {}, maximum_micro_usd=9_000_000, **metered)
    assert ledger.snapshot()["remaining_gross_micro_usd"] == 0
    ledger.settle("fits", charged_micro_usd=4_000_000, evidence_sha256="e" * 64,
                  settlement_kind="conservative_final_usage_upper_bound")
    snapshot = ledger.inspect_readiness(path, **policy, gross_cap_micro_usd=25_000_000)
    assert snapshot["authoritative_charges_micro_usd"] == 16_000_000
    assert snapshot["usage_upper_bounds_micro_usd"] == 4_000_000
    assert snapshot["remaining_gross_micro_usd"] == 5_000_000
    assert snapshot["remaining_new_spend_micro_usd"] == 21_000_000
    legacy = SharedSpendingLedger(tmp_path / "legacy.db", **policy)
    legacy.reserve("first", {}, maximum_micro_usd=16_000_000, funding_kind="existing_credit",
                   account_sha256="b" * 64, credit_available_micro_usd=16_000_000)
    legacy.reserve("next", {}, maximum_micro_usd=10_000_000, **metered)
    assert "remaining_gross_micro_usd" not in legacy.snapshot()
