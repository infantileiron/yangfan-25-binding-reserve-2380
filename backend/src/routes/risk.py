from fastapi import APIRouter, Depends, HTTPException, Response

from src.business import risk
from src.business.risk_profile import PROFILE as RISK_PROFILE
from src.config.settings import Session
from src.constants.workflow import Decision
from src.schemas.requests import AlertRefresh, AlertRequest, Import, ReviewRequest
from src.routes.dependencies import analyst, current_account, reviewer
from src.services import alerts, datasets
from src.utils.csv_data import render_csv

router = APIRouter(prefix="/risk")


@router.get("/profile")
def profile():
    return RISK_PROFILE


@router.post("/datasets", status_code=201)
def import_dataset(body: Import, account=Depends(analyst)):
    return alerts.ingest(body.name, body.csv, account.email)


@router.get("/datasets/{dataset_id}/csv")
def dataset_csv(dataset_id: str):
    with Session() as db:
        dataset = datasets.require(db, dataset_id)
        keys = [field["key"] for field in RISK_PROFILE["columns"]]
        return Response(render_csv(dataset.rows, keys), media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="{dataset_id}-tickets.csv"',
        })


@router.post("/alerts", status_code=201)
def create_alert(body: AlertRequest, account=Depends(analyst)):
    return alerts.create(body, account.email)


@router.get("/alerts")
def list_alerts():
    return alerts.list_alerts()


@router.get("/alerts/{alert_id}")
def alert_details(alert_id: str):
    return alerts.details(alert_id)


@router.get("/alerts/{alert_id}/csv")
def alert_csv(alert_id: str):
    with Session() as db:
        alert = alerts._require(db, alert_id)
        rows = risk.limit_rows(alert.result)
        keys = ["station", "limit", "paid", "pending_cap", "expected_total", "p90",
                "overspend_probability", "expected_excess", "decision"]
        return Response("﻿" + render_csv(rows, keys, protect=True), media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="{alert_id}-alerts.csv"',
        })


@router.get("/alerts/{alert_id}/backtest.csv")
def backtest_csv(alert_id: str):
    with Session() as db:
        alert = alerts._require(db, alert_id)
        rows = risk.review_rows(alert.result)
        keys = ["period", "station", "limit", "paid", "pending_cap", "low_total", "high_total", "outcome"]
        return Response("﻿" + render_csv(rows, keys, protect=True), media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="{alert_id}-backtest.csv"',
        })


@router.post("/alerts/{alert_id}/replay")
def replay(alert_id: str):
    return alerts.replay(alert_id)


@router.post("/alerts/{alert_id}/refresh", status_code=201)
def refresh(alert_id: str, body: AlertRefresh | None = None, account=Depends(analyst)):
    return alerts.refresh(alert_id, account.email, body.dataset_id if body else None)


@router.post("/alerts/{alert_id}/review", status_code=201)
def sign(alert_id: str, body: ReviewRequest, account=Depends(reviewer)):
    return alerts.sign(alert_id, body, account.email)


@router.get("/alerts/{alert_id}/handoff.csv")
def handoff_csv(alert_id: str):
    with Session() as db:
        alert = alerts._require(db, alert_id)
        review = alerts.review_of(db, alert_id)
        if review is None or review.decision != Decision.APPROVE.value:
            raise HTTPException(409, "复核员签发后才能下载预警清单。")
        selected = set(review.samples)
        rows = [
            {**row, "reviewer": review.reviewer, "review_note": review.note}
            for row in risk.limit_rows(alert.result) if row["station"] in selected
        ]
        keys = ["station", "limit", "paid", "pending_cap", "expected_total", "p90",
                "overspend_probability", "expected_excess", "decision", "reviewer", "review_note"]
        return Response("﻿" + render_csv(rows, keys, protect=True), media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="{alert_id}-handoff.csv"',
        })
