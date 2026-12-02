"""
Month-end station overspend risk.

Key business rules implemented here:

* Paid receipts are fixed facts.  Only tickets whose ``status`` is ``未结`` are
  estimated.
* Tickets in the same ``batch`` share a multiplicative shock, so their external
  fees rise and fall together.
* A station is never required to have a large history.  Station effects are
  partially pooled towards the global model; a station with one or two batches
  simply inherits most of the global estimate.
* Backtests are point-in-time: only receipts visible at the historical close
  (``recorded_at`` <= cutoff) and the subsidy limit in force for that period are
  used.  A paid receipt of zero yuan is a real observation and is kept.
* When a historical period still had unsettled fees, the realised total is
  between ``paid`` and ``paid + pending_cap``.  The backtest therefore reports
  an overspend-rate interval rather than pretending to know the final number.
* Every alert is computed from an immutable input snapshot and a fixed seed, so
  replaying an old alert reproduces the exact numbers that were shown then.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Iterable

import numpy as np
from sklearn.linear_model import TweedieRegressor
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

FEATURES = ("books", "spine_damage", "volunteer_hours")
POWER = 1.5
# Shrinkage expressed in *batches*: a station with k batches has weight k/(k+3).
SHRINK_BATCHES = 3.0
DEFAULT_BATCH_SIGMA = 0.30
MIN_ABS_SIGMA = 0.05
MAX_ABS_SIGMA = 0.80
PAID = "已付"
PENDING = "未结"
ALERT_THRESHOLD = 0.5


# ---------------------------------------------------------------------------
# Point-in-time visibility
# ---------------------------------------------------------------------------
def period_cutoff(period: str) -> datetime:
    """Return the first instant *after* ``period`` closes.

    ``YYYY-MM`` closes at the end of the month; ``YYYY-MM-DD`` closes at the
    end of that day.  The last day of a month therefore shares the monthly
    cutoff.
    """
    text = str(period).strip()
    try:
        if len(text) == 7:  # YYYY-MM
            year, month = int(text[:4]), int(text[5:7])
            if not 1 <= month <= 12:
                raise ValueError
            start = datetime(year, month, 1)
            return start + _month_length(start)
        if len(text) == 10:  # YYYY-MM-DD
            return datetime.fromisoformat(text) + timedelta(days=1)
    except ValueError:
        pass
    raise ValueError(f"账期「{period}」应为 YYYY-MM 或 YYYY-MM-DD。")


def _month_length(start: datetime):
    if start.month == 12:
        next_month = datetime(start.year + 1, 1, 1)
    else:
        next_month = datetime(start.year, start.month + 1, 1)
    return next_month - start


def _recorded_at(row) -> datetime | None:
    value = row.get("recorded_at")
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).replace(tzinfo=None)
    except ValueError:
        raise ValueError(f"票号 {row.get('ticket_id')} 的登记时间无法解析：{value}")


def visible_rows(rows: Iterable[dict], cutoff: datetime, point_in_time: bool = True) -> list[dict]:
    """Rows a cashier could actually see at ``cutoff``.

    A row without ``recorded_at`` is assumed visible at its period close, which
    keeps CSVs authored before the field existed usable.  With
    ``point_in_time=False`` (a later review) late receipts are allowed in.
    """
    if not point_in_time:
        return list(rows)
    kept = []
    for row in rows:
        stamp = _recorded_at(row)
        if stamp is None or stamp <= cutoff:
            kept.append(row)
    return kept


# ---------------------------------------------------------------------------
# Realised cost and model fitting
# ---------------------------------------------------------------------------
def settled_amount(row) -> float:
    """Money already disbursed for a ticket.

    ``amount`` wins when present, because a late settlement may revise the
    provisional ``paid_cost``.  A zero-yuan receipt is kept as ``0.0``.
    """
    if row.get("amount") is not None:
        return float(row["amount"])
    return float(row.get("paid_cost") or 0.0)


def pending_cap(row) -> float:
    """Upper bound on the still-unsettled part of a ticket.

    A ticket whose final ``amount`` is known is settled even if its status was
    never updated, so it contributes no open amount.
    """
    if row.get("status") == PENDING and row.get("amount") is None:
        return max(float(row.get("pending_cap") or 0.0), 0.0)
    return 0.0


def realized_cost(row) -> float | None:
    """Final cost known for a historical ticket, or None when still open."""
    if row.get("status") == PAID:
        return settled_amount(row)
    if row.get("amount") is not None:
        return float(row["amount"])
    return None


def _feature_matrix(rows):
    return [[float(row[key]) for key in FEATURES] for row in rows]


class Fit:
    """A global Tweedie model plus the values a fallback would need."""

    __slots__ = ("model", "constant", "train_rows", "positive_rows")

    def __init__(self, model=None, constant=0.0, train_rows=0, positive_rows=0):
        self.model = model
        self.constant = constant
        self.train_rows = train_rows
        self.positive_rows = positive_rows

    def predict(self, rows) -> np.ndarray:
        if self.model is None:
            return np.full(len(rows), self.constant, dtype=float)
        values = np.asarray(self.model.predict(_feature_matrix(rows)), dtype=float)
        return np.clip(values, 1e-6, None)


def fit_global(history: list[dict]) -> Fit:
    """Fit on every realised historical ticket, zeros included.

    Too little history is not an error: the request explicitly needs stations
    with one or two batches to remain estimable.  In that case a constant
    prior (the observed mean) stands in for the regression.
    """
    labelled = [row for row in history if realized_cost(row) is not None]
    if not labelled:
        return Fit(constant=0.0, train_rows=0, positive_rows=0)
    y = np.array([realized_cost(row) for row in labelled], dtype=float)
    constant = float(y.mean()) if y.size else 0.0
    positive = int(np.count_nonzero(y > 0))
    if len(labelled) < 6 or positive < 2:
        return Fit(constant=max(constant, 1e-6), train_rows=len(labelled), positive_rows=positive)
    try:
        model = make_pipeline(
            StandardScaler(),
            TweedieRegressor(power=POWER, alpha=0.06, max_iter=400),
        )
        model.fit(_feature_matrix(labelled), y)
        return Fit(model=model, constant=max(constant, 1e-6), train_rows=len(labelled), positive_rows=positive)
    except Exception:
        return Fit(constant=max(constant, 1e-6), train_rows=len(labelled), positive_rows=positive)


def station_multipliers(history: list[dict], fit: Fit) -> dict[str, float]:
    """Partially pooled station multipliers.

    ``mult = w * (station_mean / model_mean) + (1 - w) * 1`` with
    ``w = batches / (batches + SHRINK_BATCHES)``.  One or two batches therefore
    leave the estimate close to the global model while a long history earns
    its own level.
    """
    labelled = [row for row in history if realized_cost(row) is not None]
    if not labelled:
        return {}
    predicted = fit.predict(labelled)
    stats = defaultdict(lambda: {"actual": 0.0, "predicted": 0.0, "batches": set()})
    for row, expected in zip(labelled, predicted):
        group = stats[str(row.get("station", ""))]
        group["actual"] += realized_cost(row)
        group["predicted"] += float(expected)
        group["batches"].add(str(row.get("batch", "")))
    multipliers = {}
    for station, group in stats.items():
        if group["predicted"] <= 1e-9:
            raw = 1.0
        else:
            raw = group["actual"] / group["predicted"]
        raw = min(max(raw, 0.02), 50.0)
        batches = max(len(group["batches"]), 1)
        weight = batches / (batches + SHRINK_BATCHES)
        multipliers[station] = weight * raw + (1.0 - weight)
    return multipliers


def expected_cost(row, fit: Fit, multipliers: dict[str, float]) -> float:
    base = float(fit.predict([row])[0])
    return max(base * multipliers.get(str(row.get("station", "")), 1.0), 1e-6)


def batch_sigma(history: list[dict], fit: Fit, multipliers, override: float | None = None) -> float:
    """Estimate the shared batch volatility from realised history.

    Residuals are taken on the log scale after removing the pooled station
    level.  The between-batch component is the part that all tickets of a
    batch share; when history is too thin a documented default is used.
    """
    if override is not None:
        return float(min(max(override, MIN_ABS_SIGMA), MAX_ABS_SIGMA))
    groups = defaultdict(list)
    for row in history:
        actual = realized_cost(row)
        if actual is None or actual <= 0:
            continue
        base = expected_cost(row, fit, multipliers)
        groups[str(row.get("batch", ""))].append(math.log((actual + 1.0) / (base + 1.0)))
    usable = [values for values in groups.values() if len(values) >= 2]
    if len(usable) < 4:
        return DEFAULT_BATCH_SIGMA
    batch_means = np.array([np.mean(values) for values in usable], dtype=float)
    within = np.mean([np.var(values, ddof=1) for values in usable])
    mean_size = np.mean([len(values) for values in usable])
    between = float(np.var(batch_means, ddof=1)) - within / max(mean_size, 1.0)
    if between <= 0:
        return MIN_ABS_SIGMA
    return float(min(max(math.sqrt(between), MIN_ABS_SIGMA), MAX_ABS_SIGMA))


# ---------------------------------------------------------------------------
# Monte Carlo for the open period
# ---------------------------------------------------------------------------
def _sample_compound_gamma(rng, means: np.ndarray) -> np.ndarray:
    """Sample Tweedie power 1.5 (compound Poisson–Gamma) with mean ``means``.

    Poisson rate ``2 sqrt(mu)``, gamma shape 1, scale ``0.5 sqrt(mu)`` gives
    E[Y] = mu and Var[Y] = mu^1.5.
    """
    means = np.clip(means, 1e-9, None)
    rates = 2.0 * np.sqrt(means)
    counts = rng.poisson(rates)
    scales = 0.5 * np.sqrt(means)
    draws = np.where(counts > 0, rng.gamma(np.maximum(counts, 1), np.maximum(scales, 1e-9)), 0.0)
    return draws


def simulate_current(
    rows: list[dict],
    period: str,
    fit: Fit,
    multipliers: dict[str, float],
    sigma: float,
    limits: dict[str, float],
    draws: int,
    seed: int,
) -> dict:
    """Probability that each station's month-end total exceeds its limit.

    Totals are ``sum(paid) + sum(simulated unsettled)``.  Batch shocks are
    sampled once per batch and shared by every ticket in that batch, across
    stations, which is exactly the linkage the cashier asked about.
    """
    open_rows = [row for row in rows if row.get("period") == period]
    stations = sorted({str(row.get("station", "")) for row in open_rows})
    if not stations:
        raise ValueError("该账期没有票据，无法估计超支概率。")

    paid = {station: 0.0 for station in stations}
    pending = {station: [] for station in stations}
    for row in open_rows:
        station = str(row.get("station", ""))
        if row.get("status") not in (PAID, PENDING):
            raise ValueError(f"票号 {row.get('ticket_id')} 的结算状态应为 已付 / 未结。")
        # Any disbursed money is a fact, whether or not the ticket is still open.
        paid[station] += settled_amount(row)
        if row.get("status") == PENDING:
            pending[station].append(row)

    unresolved = [row for row in open_rows if row.get("status") == PENDING and row.get("amount") is None]
    # Expected remaining fee = predicted full fee less what is already paid.
    bases = np.array(
        [max(expected_cost(row, fit, multipliers) - settled_amount(row), 1e-6) for row in unresolved],
        dtype=float,
    )
    caps = np.array([pending_cap(row) for row in unresolved], dtype=float)
    batch_names = sorted({str(row.get("batch", "")) for row in unresolved})
    batch_index = {name: index for index, name in enumerate(batch_names)}
    ticket_batch = np.array([batch_index[str(row.get("batch", ""))] for row in unresolved], dtype=int)
    station_names = sorted({str(row.get("station", "")) for row in unresolved})
    station_index = {name: index for index, name in enumerate(station_names)}
    ticket_station = np.array([station_index[str(row.get("station", ""))] for row in unresolved], dtype=int)

    totals = np.array([[paid[station] for station in stations] for _ in range(draws)], dtype=float)
    if unresolved:
        rng = np.random.default_rng(seed)
        for draw in range(draws):
            shocks = np.exp(sigma * rng.standard_normal(len(batch_names)) - 0.5 * sigma * sigma)
            effective = bases * shocks[ticket_batch]
            sampled = _sample_compound_gamma(rng, effective)
            sampled = np.minimum(sampled, caps)
            for station in station_names:
                totals[draw, stations.index(station)] += sampled[ticket_station == station_index[station]].sum()

    report = {}
    for column, station in enumerate(stations):
        limit = float(limits.get(station, 0.0))
        values = totals[:, column]
        report[station] = {
            "station": station,
            "limit": limit,
            "paid": round(float(paid[station]), 2),
            "pending_tickets": sum(1 for row in pending[station] if pending_cap(row) > 0),
            "pending_cap": round(sum(pending_cap(row) for row in pending[station]), 2),
            "expected_total": round(float(values.mean()), 2),
            "p50": round(float(np.quantile(values, 0.50)), 2),
            "p90": round(float(np.quantile(values, 0.90)), 2),
            "overspend_probability": round(float(np.mean(values > limit)), 4),
            "expected_excess": round(float(np.maximum(values - limit, 0.0).mean()), 2),
        }
    return {"draws": draws, "seed": seed, "batch_sigma": round(float(sigma), 6), "stations": report}


# ---------------------------------------------------------------------------
# Point-in-time backtest
# ---------------------------------------------------------------------------
def backtest(
    rows: list[dict],
    limits_by_period: dict[str, dict[str, float]],
    default_limit: float,
    point_in_time: bool = True,
) -> dict:
    """Historical overspend rate, bracketed when closed periods had open fees.

    Each station-period cell is classified as:

    * ``over``  — even treating every unsettled fee as zero, ``paid > limit``;
    * ``safe``  — ``paid + pending_cap <= limit``;
    * ``indet`` — the outcome depends on how the open fees actually settle.

    The rate interval is ``[(over) / n, (over + indet) / n]``.  A zero-yuan
    paid receipt is counted like any other paid receipt.
    """
    periods = sorted({str(row.get("period", "")) for row in rows if row.get("period")})
    stations = sorted({str(row.get("station", "")) for row in rows})
    cells = []
    for period in periods:
        cutoff = period_cutoff(period)
        period_rows = [row for row in rows if row.get("period") == period]
        if point_in_time:
            period_rows = visible_rows(period_rows, cutoff, point_in_time=True)
        if not period_rows:
            continue
        for station in stations:
            station_rows = [row for row in period_rows if str(row.get("station", "")) == station]
            if not station_rows:
                continue
            limit = float(limits_by_period.get(period, {}).get(station, default_limit))
            paid = sum(settled_amount(row) for row in station_rows)
            cap = sum(pending_cap(row) for row in station_rows)
            low, high = paid, paid + cap
            if low > limit:
                outcome = "over"
            elif high <= limit:
                outcome = "safe"
            else:
                outcome = "indet"
            cells.append({
                "period": period,
                "station": station,
                "limit": limit,
                "paid": round(paid, 2),
                "pending_cap": round(cap, 2),
                "low_total": round(low, 2),
                "high_total": round(high, 2),
                "outcome": outcome,
            })

    def interval(items):
        total = len(items)
        if total == 0:
            return {"periods": 0, "low": None, "high": None}
        over = sum(cell["outcome"] == "over" for cell in items)
        indet = sum(cell["outcome"] == "indet" for cell in items)
        return {"periods": total, "low": round(over / total, 4), "high": round((over + indet) / total, 4)}

    stations_report = {}
    for station in stations:
        station_cells = [cell for cell in cells if cell["station"] == station]
        if station_cells:
            stations_report[station] = interval(station_cells)
    return {
        "point_in_time": point_in_time,
        "periods": periods,
        "overall": interval(cells),
        "stations": stations_report,
        "cells": cells,
    }


def _seed_for(seed: int, period: str) -> int:
    payload = f"{int(seed)}:{period}".encode()
    return int.from_bytes(hashlib.sha256(payload).digest()[:8], "big") % (2**63 - 1)


def run_alert(
    rows: list[dict],
    limits_by_period: dict[str, dict[str, float]],
    period: str,
    subsidy_limit: float,
    draws: int = 2000,
    seed: int = 20260101,
    batch_sigma_override: float | None = None,
    point_in_time: bool = True,
    mode: str = "strict",
) -> dict:
    """Compute the open-period probabilities and the point-in-time backtest.

    ``rows`` is the caller's frozen snapshot.  In ``strict`` mode (alert
    creation and replay) the current period is judged only with tickets
    visible at its close, so a late actual cannot change what the cashier was
    shown.  In ``reconcile`` mode (refresh after late receipts) the latest
    actual payments are allowed in, updating the forecast.  The historical
    backtest is always point-in-time: each period is judged with the tickets
    visible at *its* close, never with later settlements.
    """
    if draws < 1:
        raise ValueError("模拟次数至少为 1。")
    if mode not in ("strict", "reconcile"):
        raise ValueError("预警模式应为 strict 或 reconcile。")
    cutoff = period_cutoff(period)
    visible = rows if mode == "reconcile" else visible_rows(rows, cutoff, point_in_time=True)

    history = [row for row in visible if realized_cost(row) is not None]
    fit = fit_global(history)
    multipliers = station_multipliers(history, fit)
    sigma = batch_sigma(history, fit, multipliers, batch_sigma_override)

    current_limits = {
        station: limits_by_period.get(period, {}).get(station, float(subsidy_limit))
        for station in {str(row.get("station", "")) for row in visible if row.get("period") == period}
    }
    current = simulate_current(
        visible, period, fit, multipliers, sigma, current_limits, draws, _seed_for(seed, period)
    )

    historical_periods = [
        candidate
        for candidate in sorted({str(row.get("period", "")) for row in visible if row.get("period")})
        if candidate < period
    ]
    history_rows = [row for row in visible if str(row.get("period", "")) in historical_periods]
    review = backtest(history_rows, limits_by_period, float(subsidy_limit), point_in_time=True)

    return {
        "period": period,
        "mode": mode,
        "subsidy_limit": float(subsidy_limit),
        "model": {
            "name": "Tweedie p=1.5 with partially pooled station multipliers",
            "train_rows": fit.train_rows,
            "positive_rows": fit.positive_rows,
            "station_multipliers": {key: round(value, 6) for key, value in sorted(multipliers.items())},
            "batch_sigma": round(float(sigma), 6),
        },
        "current": current,
        "backtest": review,
        "notes": [
            "已付金额按票据实付固定计入，仅对未结票据做蒙特卡洛估计。",
            "同批次票据共享对数正态冲击，外请费用同涨同跌。",
            "小站按批次数向全局估计收缩，一两批历史亦可估计。",
            "回测只使用账期关账时可见的票据与当期限额；未结费用给出 [已付, 已付+待结上限] 的比率区间。",
        ],
    }


def fingerprint(result: dict) -> str:
    payload = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Input validation and export rows
# ---------------------------------------------------------------------------
def validate(rows: list[dict]) -> None:
    """Reject inputs that would make the risk estimate meaningless."""
    if not rows:
        raise ValueError("票据清单至少需要一条记录。")
    periods = {str(row.get("period", "")).strip() for row in rows}
    if "" in periods or None in periods:
        raise ValueError("每条票据都需要填写账期。")
    for row in rows:
        if row.get("status") not in (PAID, PENDING):
            raise ValueError(f"票号 {row.get('ticket_id')} 的结算状态应为 已付 / 未结。")
        if row.get("status") == PENDING and row.get("amount") is None and row.get("pending_cap") is None:
            raise ValueError(f"未结票号 {row.get('ticket_id')} 必须填写待结上限。")
        if row.get("status") == PENDING and row.get("pending_cap") is not None and row.get("pending_cap") < 0:
            raise ValueError(f"未结票号 {row.get('ticket_id')} 的待结上限不能为负。")
        if row.get("status") == PAID and (row.get("paid_cost") is None or row.get("paid_cost") < 0):
            raise ValueError(f"已付票号 {row.get('ticket_id')} 需要非负实付金额（零元照算）。")
    for period in periods:
        period_cutoff(period)


def limit_rows(result: dict) -> list[dict]:
    """One row per station, ready for CSV export and the endorsement form."""
    rows = []
    for station, item in sorted(result["current"]["stations"].items()):
        rows.append({
            "station": station,
            "limit": item["limit"],
            "paid": item["paid"],
            "pending_cap": item["pending_cap"],
            "expected_total": item["expected_total"],
            "p90": item["p90"],
            "overspend_probability": item["overspend_probability"],
            "expected_excess": item["expected_excess"],
            "decision": "超支预警" if item["overspend_probability"] >= ALERT_THRESHOLD else "额度可守",
        })
    return rows


def review_rows(result: dict) -> list[dict]:
    """Backtest cells plus the per-station rate interval."""
    rows = []
    for cell in result["backtest"]["cells"]:
        rows.append({
            "period": cell["period"],
            "station": cell["station"],
            "limit": cell["limit"],
            "paid": cell["paid"],
            "pending_cap": cell["pending_cap"],
            "low_total": cell["low_total"],
            "high_total": cell["high_total"],
            "outcome": {"over": "超支", "safe": "未超支", "indet": "待定"}[cell["outcome"]],
        })
    return rows
