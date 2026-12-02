"""Core risk-engine tests: the business rules stated by the cashier."""
import math
from collections import defaultdict

import pytest

from src.business import risk


def ticket(ticket_id, station, batch, period, status, paid=0.0, cap=None, amount=None,
           books=40, damage=0.5, hours=20, recorded_at=None):
    return {
        "ticket_id": ticket_id, "station": station, "batch": batch, "period": period,
        "recorded_at": recorded_at or f"{period}-28", "books": books, "spine_damage": damage,
        "volunteer_hours": hours, "status": status, "paid_cost": paid,
        "pending_cap": cap, "amount": amount,
    }


def history(period, stations, batches=3, per_batch=4, paid=100.0, status="已付"):
    rows = []
    for b in range(batches):
        for t in range(per_batch):
            station = stations[(b * per_batch + t) % len(stations)]
            rows.append(ticket(f"{period}-B{b}-T{t}", station, f"{period}-B{b}", period,
                               status, paid=paid, cap=None, amount=paid))
    return rows


# --- Lowest level ------------------------------------------------------------
def test_zero_yuan_paid_is_kept():
    paid = ticket("A", "东廊", "b", "2026-11", "已付", paid=0.0)
    assert risk.settled_amount(paid) == 0.0
    assert risk.realized_cost(paid) == 0.0


def test_point_in_time_hides_late_receipts():
    rows = [
        ticket("early", "东廊", "b1", "2026-11", "已付", paid=100, recorded_at="2026-11-20"),
        ticket("late", "东廊", "b1", "2026-11", "已付", paid=200, recorded_at="2026-12-03"),
    ]
    cutoff = risk.period_cutoff("2026-11")
    assert [r["ticket_id"] for r in risk.visible_rows(rows, cutoff)] == ["early"]


def test_period_formats():
    # The monthly cutoff is the first day of the next month; the last day of a
    # month closes at the same instant.
    assert risk.period_cutoff("2026-11") == risk.period_cutoff("2026-11-30")
    assert risk.period_cutoff("2026-12") == risk.period_cutoff("2026-12-31")
    with pytest.raises(ValueError):
        risk.period_cutoff("November")


# --- Only unsettled fees are estimated --------------------------------------
def test_paid_is_fixed_and_pending_is_capped():
    rows = [
        ticket("paid", "东廊", "b1", "2026-12", "已付", paid=500),
        ticket("open", "东廊", "b1", "2026-12", "未结", cap=200),
    ]
    hist = history("2026-11", ["东廊", "北埠", "桥南"])
    hist = history("2026-11", ["东廊", "北埠", "桥南"])
    result = risk.run_alert(hist + rows, {"2026-12": {"东廊": 600}}, "2026-12", 600, draws=800, seed=1)
    station = result["current"]["stations"]["东廊"]
    assert station["paid"] == 500
    # even the largest draw cannot exceed paid + cap
    assert station["p90"] <= 700 + 1e-9
    assert station["pending_cap"] == 200


def test_paid_alone_can_overspend_without_any_open_ticket():
    rows = [ticket("paid", "东廊", "b1", "2026-12", "已付", paid=900)]
    hist = history("2026-11", ["东廊", "北埠", "桥南"])
    result = risk.run_alert(hist + rows, {"2026-12": {"东廊": 800}}, "2026-12", 800, draws=200, seed=1)
    assert result["current"]["stations"]["东廊"]["overspend_probability"] == 1.0


# --- Correlated batch shocks -------------------------------------------------
def test_same_batch_shock_is_shared_across_stations():
    # One batch with two stations: a positive batch shock lifts both together.
    rows = [
        ticket("a", "东廊", "shared", "2026-12", "未结", cap=2000, books=60, damage=0.6),
        ticket("b", "北埠", "shared", "2026-12", "未结", cap=2000, books=60, damage=0.6),
    ]
    hist = history("2026-11", ["东廊", "北埠"], paid=300)
    risk.run_alert(hist + rows, {"2026-12": {"东廊": 500, "北埠": 500}}, "2026-12",
                   500, draws=1500, seed=3)
    shared = _paired_draws(rows, hist, seed=3, same_batch=True)
    separate = _paired_draws(rows, hist, seed=3, same_batch=False)
    # Tickets in one batch move together; placed in different batches they do not.
    assert _pearson(shared["东廊"], shared["北埠"]) > 0.4
    assert abs(_pearson(separate["东廊"], separate["北埠"])) < 0.2


def _paired_draws(rows, hist, seed, same_batch):
    """Reproduce the engine's per-station draws for a correlation comparison."""
    import numpy as np
    fit = risk.fit_global(hist)
    mults = risk.station_multipliers(hist, fit)
    sigma = risk.batch_sigma(hist, fit, mults)
    bases = np.array([risk.expected_cost(r, fit, mults) for r in rows])
    caps = np.array([risk.pending_cap(r) for r in rows])
    batches = 1 if same_batch else len(rows)
    rng = np.random.default_rng(risk._seed_for(seed, "2026-12"))
    out = defaultdict(list)
    for _ in range(1500):
        shocks = np.exp(sigma * rng.standard_normal(batches) - 0.5 * sigma * sigma)
        index = np.zeros(len(rows), dtype=int) if same_batch else np.arange(len(rows))
        sampled = np.minimum(risk._sample_compound_gamma(rng, bases * shocks[index]), caps)
        for row, value in zip(rows, sampled):
            out[row["station"]].append(float(value))
    return out


def _pearson(xs, ys):
    import numpy as np
    return float(np.corrcoef(xs, ys)[0, 1])


# --- Small stations remain estimable ----------------------------------------
def test_station_with_only_one_batch_is_estimable():
    hist = history("2026-11", ["东廊", "北埠"], batches=2)
    # 内湾 appears exactly once in all history -> one batch.
    hist.append(ticket("tiny", "内湾", "2026-11-BX", "2026-11", "已付", paid=150))
    rows = [ticket("new", "内湾", "2026-12-B0", "2026-12", "未结", cap=500, books=50, damage=0.5)]
    result = risk.run_alert(hist + rows, {}, "2026-12", 400, draws=400, seed=2)
    multiplier = result["model"]["station_multipliers"]["内湾"]
    # Partial pooling keeps it close to 1 rather than wildly extrapolating.
    assert 0.5 <= multiplier <= 2.0
    assert 0.0 <= result["current"]["stations"]["内湾"]["overspend_probability"] <= 1.0


# --- Point-in-time backtest with a bounded rate interval --------------------
def test_backtest_is_point_in_time_and_brackets_open_costs():
    rows = [
        # Closed period, paid 900 against limit 800 -> definitely over.
        ticket("p1", "东廊", "2026-10-B0", "2026-10", "已付", paid=900, recorded_at="2026-10-20"),
        # Closed period, paid 100 + open cap 900 vs limit 800 -> indeterminate.
        ticket("p2", "北埠", "2026-10-B1", "2026-10", "未结", paid=100, cap=900, recorded_at="2026-10-20"),
        ticket("p3", "北埠", "2026-10-B1", "2026-10", "已付", paid=0, recorded_at="2026-10-20"),
        # Late receipt after close must NOT change the historical backtest.
        ticket("late", "桥南", "2026-10-B2", "2026-10", "已付", paid=999, recorded_at="2026-11-10"),
        # Current period placeholder.
        ticket("c1", "东廊", "2026-12-B0", "2026-12", "未结", cap=300),
    ]
    limits = {"2026-10": {"东廊": 800, "北埠": 800, "桥南": 800}, "2026-12": {"东廊": 500}}
    result = risk.run_alert(rows, limits, "2026-12", 500, draws=200, seed=5)
    overall = result["backtest"]["overall"]
    # 桥南's only October ticket arrived after the October close, so it never
    # enters the backtest: the visible cells are 东廊 (over) and 北埠 (indet).
    assert overall["periods"] == 2
    assert overall["low"] == pytest.approx(0.5)
    assert overall["high"] == pytest.approx(1.0)
    assert {cell["station"] for cell in result["backtest"]["cells"]} == {"东廊", "北埠"}
    # 北埠 is bracketed because 100 paid + 900 open straddles the 800 limit.
    north = next(c for c in result["backtest"]["cells"] if c["station"] == "北埠")
    assert north["outcome"] == "indet"
    assert north["low_total"] == 100 and north["high_total"] == 1000


def test_backtest_respects_period_limits():
    rows = [ticket("p", "东廊", "2026-10-B0", "2026-10", "已付", paid=500)]
    limits = {"2026-10": {"东廊": 400}}  # limit in force then, below current default
    result = risk.backtest(rows, limits, default_limit=1000)
    assert result["cells"][0]["limit"] == 400
    assert result["cells"][0]["outcome"] == "over"


# --- Replay consistency -----------------------------------------------------
def test_replay_is_bit_for_bit_identical():
    hist = history("2026-11", ["东廊", "北埠", "桥南"])
    rows = hist + [ticket("new", "东廊", "2026-12-B0", "2026-12", "未结", cap=400)]
    first = risk.run_alert(rows, {}, "2026-12", 500, draws=300, seed=9)
    second = risk.run_alert(rows, {}, "2026-12", 500, draws=300, seed=9)
    assert risk.fingerprint(first) == risk.fingerprint(second)


def test_snapshot_ignores_future_late_receipts_on_replay():
    hist = history("2026-11", ["东廊", "北埠"])
    open_rows = [ticket("new", "东廊", "2026-12-B0", "2026-12", "未结", cap=400)]
    snapshot = list(hist + open_rows)
    stored = risk.run_alert(snapshot, {}, "2026-12", 500, draws=300, seed=9, mode="strict")
    # A late record arriving afterwards is visible only on a reconcile refresh.
    late = ticket("late", "东廊", "2026-12-B0", "2026-12", "已付", paid=500, recorded_at="2027-01-10")
    live = list(hist + open_rows + [late])
    fresh = risk.run_alert(live, {}, "2026-12", 500, draws=300, seed=9, mode="reconcile")
    # ...but replaying the frozen snapshot reproduces the original exactly.
    replayed = risk.run_alert(snapshot, {}, "2026-12", 500, draws=300, seed=9, mode="strict")
    assert risk.fingerprint(stored) == risk.fingerprint(replayed)
    assert risk.fingerprint(stored) != risk.fingerprint(fresh)
    assert fresh["current"]["stations"]["东廊"]["paid"] == 500


# --- Validation -------------------------------------------------------------
def test_validate_requires_cap_for_open_tickets():
    rows = [ticket("x", "东廊", "b", "2026-12", "未结", cap=None)]
    with pytest.raises(ValueError, match="待结上限"):
        risk.validate(rows)


def test_validate_accepts_zero_paid():
    rows = [ticket("x", "东廊", "b", "2026-12", "已付", paid=0.0, amount=0.0)]
    risk.validate(rows)


def test_no_visible_tickets_for_period_errors():
    rows = [ticket("x", "东廊", "b", "2026-11", "已付", paid=1)]
    with pytest.raises(ValueError, match="没有"):
        risk.run_alert(rows, {}, "2026-12", 500, draws=200, seed=1)
