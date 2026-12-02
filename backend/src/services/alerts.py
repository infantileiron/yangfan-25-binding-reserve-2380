"""Service layer for month-end station overspend alerts.

Two invariants drive this module:

* **Immutable alerts.**  Creating an alert freezes the exact receipts and
  subsidy limits used.  ``replay`` recomputes from that snapshot and must
  reproduce the stored payload bit-for-bit.
* **Reviews move forward, alerts do not.**  ``refresh`` recomputes a new alert
  from the latest dataset (so late actual-payment records flow into the
  reconciliation), while the old alert keeps its original numbers.
"""
import json
from collections import defaultdict

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.business import risk
from src.business.risk_profile import PROFILE as RISK_PROFILE
from src.config.settings import Session
from src.constants.workflow import Decision
from src.models.alert import Alert, AlertReview
from src.schemas.resources import alert_review_view, alert_view, utc
from src.services import datasets
from src.services.audit import record
from src.utils.csv_data import digest, parse_csv


def _risk_columns():
    return RISK_PROFILE["columns"]


def ingest(name, contents, author):
    try:
        rows = parse_csv(contents, _risk_columns(), id_key="ticket_id")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    with Session.begin() as db:
        item, created = datasets.save_in(db, name, rows, author)
        return {**datasets.dataset_view(item), "created": created}


def _check_dataset(db, dataset_id):
    dataset = datasets.require(db, dataset_id)
    columns = {field["key"] for field in _risk_columns()}
    if not dataset.rows:
        raise HTTPException(422, "该数据版本没有票据。")
    if any(set(row) != columns for row in dataset.rows):
        raise HTTPException(422, "该数据版本不是关账票据清单，请用票据导入接口登记。")
    return dataset


def _normalise_limits(limits):
    """Coerce ``{period: {station: amount}}`` into plain floats."""
    if limits is None:
        return {}
    result = defaultdict(dict)
    for period, by_station in limits.items():
        if not isinstance(by_station, dict):
            raise ValueError("补贴限额需按账期和站点给出。")
        for station, amount in by_station.items():
            if amount is None:
                continue
            result[str(period)][str(station)] = float(amount)
    return {period: dict(values) for period, values in result.items()}


def _snapshot(rows):
    """Freeze the receipts known when the alert is computed.

    The full submitted dataset is stored, not a filtered view: the backtest
    applies point-in-time visibility per period itself, and a later refresh
    (which the cashier runs after late actuals arrive) reads the live dataset
    instead of this snapshot.
    """
    return list(rows)


def _payload(snapshot, limits, period, subsidy_limit, draws, seed, mode):
    return risk.run_alert(
        snapshot, limits, period, subsidy_limit, draws=draws, seed=seed, mode=mode
    )


def _create_alert(db, dataset, rows, limits, period, subsidy_limit, draws, seed, label, actor, mode):
    result = _payload(rows, limits, period, subsidy_limit, draws, seed, mode)
    alert = Alert(
        dataset_id=dataset.id,
        label=label,
        period=period,
        subsidy_limit=float(subsidy_limit),
        draws=draws,
        seed=seed,
        mode=mode,
        snapshot_checksum=digest(rows),
        snapshot=rows,
        limits=limits,
        result=result,
        fingerprint=risk.fingerprint(result),
        actor=actor,
    )
    db.add(alert)
    db.flush()
    record(db, actor, f"alert_{mode}", alert.id)
    return alert


def create(body, actor):
    with Session.begin() as db:
        dataset = _check_dataset(db, body.dataset_id)
        try:
            risk.validate(dataset.rows)
            limits = _normalise_limits(body.limits)
            snapshot = _snapshot(dataset.rows)
            if not any(row.get("period") == body.period for row in
                       risk.visible_rows(snapshot, risk.period_cutoff(body.period))):
                raise ValueError("该账期在关账时没有可见票据，无法建立预警。")
            alert = _create_alert(db, dataset, snapshot, limits, body.period, body.subsidy_limit,
                                  body.draws, body.seed, body.label, actor, mode="strict")
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return alert_view(alert)


def refresh(alert_id, actor, dataset_id=None):
    """Recompute from the latest dataset, leaving the original alert frozen.

    ``dataset_id`` lets the cashier reconcile against a newer ticket import that
    carries late actual payments; without it the alert's own version is used.
    """
    with Session.begin() as db:
        alert = _require(db, alert_id)
        dataset = datasets.require(db, dataset_id or alert.dataset_id)
        _check_dataset(db, dataset.id)
        try:
            limits = _normalise_limits(alert.limits)
            snapshot = _snapshot(dataset.rows)
            fresh = _create_alert(db, dataset, snapshot, limits, alert.period, alert.subsidy_limit,
                                  alert.draws, alert.seed, alert.label, actor, mode="reconcile")
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {
            "alert": alert_view(fresh),
            "supersedes": alert.id,
            "changed": fresh.fingerprint != alert.fingerprint,
        }


def replay(alert_id):
    """Recompute an alert from its frozen snapshot and prove it is unchanged."""
    with Session() as db:
        alert = _require(db, alert_id)
        try:
            result = _payload(alert.snapshot, _normalise_limits(alert.limits), alert.period,
                              alert.subsidy_limit, alert.draws, alert.seed, alert.mode)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        current = risk.fingerprint(result)
        if current != alert.fingerprint:
            raise HTTPException(500, "重跑结果与存档不一致，请检查依赖版本。")
        return {"alert_id": alert.id, "identical": True, "fingerprint": current, "result": result}


def _require(db, alert_id):
    alert = db.get(Alert, alert_id)
    if alert is None:
        raise HTTPException(404, "预警不存在。")
    return alert


def list_alerts():
    with Session() as db:
        return [alert_view(alert) for alert in db.scalars(
            select(Alert).order_by(Alert.created_at.desc(), Alert.id.desc())
        )]


def details(alert_id):
    with Session() as db:
        alert = _require(db, alert_id)
        view = alert_view(alert, include_result=True)
        view["review"] = alert_review_view(review_of(db, alert_id))
        return view


def review_of(db, alert_id):
    return db.scalar(select(AlertReview).where(AlertReview.alert_id == alert_id))


def sign(alert_id, body, reviewer):
    with Session.begin() as db:
        alert = _require(db, alert_id)
        if review_of(db, alert_id) is not None:
            raise HTTPException(409, "此预警已有复核决定。")
        valid = {row["station"] for row in risk.limit_rows(alert.result)}
        samples = list(dict.fromkeys(body.samples))
        if set(samples) - valid:
            raise HTTPException(422, "复核站点不属于这次预警。")
        if body.decision == Decision.APPROVE and not samples:
            raise HTTPException(422, "签发至少需要勾选一个站点。")
        review = AlertReview(
            alert_id=alert_id, decision=body.decision.value, samples=samples, note=body.note, reviewer=reviewer
        )
        db.add(review)
        record(db, reviewer, f"alert_{body.decision.value}", alert_id)
        try:
            db.flush()
        except IntegrityError as exc:
            raise HTTPException(409, "此预警已有复核决定。") from exc
        return alert_review_view(review)
