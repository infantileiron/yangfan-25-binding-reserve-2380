"""End-to-end tests through the FastAPI routes."""
import csv
import io

import pytest

from tests.conftest import login

COLUMNS = ["ticket_id", "station", "batch", "period", "recorded_at", "books",
           "spine_damage", "volunteer_hours", "status", "paid_cost", "pending_cap", "amount"]


def to_csv(rows):
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, COLUMNS)
    writer.writeheader()
    for row in rows:
        writer.writerow({key: "" if row.get(key) is None else row[key] for key in COLUMNS})
    return buffer.getvalue()


def ticket(tid, station, batch, period, status, paid=0.0, cap=None, amount=None,
           books=40, damage=0.5, hours=20, recorded_at=None):
    return {"ticket_id": tid, "station": station, "batch": batch, "period": period,
            "recorded_at": recorded_at or f"{period}-28", "books": books,
            "spine_damage": damage, "volunteer_hours": hours, "status": status,
            "paid_cost": paid, "pending_cap": cap, "amount": amount}


def history(period, stations, batches=2, per_batch=3, paid=120.0):
    rows = []
    for b in range(batches):
        for t in range(per_batch):
            station = stations[(b * per_batch + t) % len(stations)]
            rows.append(ticket(f"{period}-B{b}-T{t}", station, f"{period}-B{b}", period,
                               "已付", paid=paid, amount=paid))
    return rows


@pytest.fixture()
def dataset(client, accounts):
    analyst = login(client, "analyst@demo.local")
    rows = history("2026-10", ["东廊", "北埠", "桥南"])
    rows += history("2026-11", ["东廊", "北埠", "松岭"])
    rows += [
        ticket("cur-1", "东廊", "2026-12-B0", "2026-12", "未结", cap=400, books=60, damage=0.6),
        ticket("cur-2", "北埠", "2026-12-B0", "2026-12", "已付", paid=500, amount=500),
        ticket("cur-3", "桥南", "2026-12-B1", "2026-12", "已付", paid=0.0, amount=0.0),
        ticket("cur-4", "西桥", "2026-12-B1", "2026-12", "未结", cap=900, books=70, damage=0.7),
    ]
    response = client.post("/api/risk/datasets", headers=analyst,
                           json={"name": "关账票据", "csv": to_csv(rows)})
    assert response.status_code == 201, response.text
    return response.json()["id"], analyst


def test_profile_and_dataset_roundtrip(client, dataset):
    dataset_id, _ = dataset
    assert "stations" in client.get("/api/risk/profile", headers=login(client, "viewer@demo.local")).json()
    response = client.get(f"/api/risk/datasets/{dataset_id}/csv", headers=login(client, "viewer@demo.local"))
    assert response.status_code == 200
    assert "ticket_id" in response.text


def test_create_alert_returns_per_station_probabilities(client, dataset):
    dataset_id, analyst = dataset
    response = client.post("/api/risk/alerts", headers=analyst, json={
        "dataset_id": dataset_id, "label": "十二月关账风险", "period": "2026-12",
        "subsidy_limit": 800, "draws": 500, "seed": 7,
        "limits": {"2026-12": {"东廊": 600, "北埠": 600, "桥南": 600, "西桥": 1000}},
    })
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["mode"] == "strict"
    assert body["fingerprint"]
    detail = client.get(f"/api/risk/alerts/{body['id']}", headers=analyst).json()
    stations = detail["result"]["current"]["stations"]
    assert set(stations) == {"东廊", "北埠", "桥南", "西桥"}
    assert 0.0 <= stations["东廊"]["overspend_probability"] <= 1.0
    # The zero-yuan paid ticket is kept, not dropped.
    assert stations["桥南"]["paid"] == 0.0
    # Backtest covers only the historical periods, not December.
    assert set(detail["result"]["backtest"]["periods"]) == {"2026-10", "2026-11"}


def test_replay_is_identical(client, dataset):
    dataset_id, analyst = dataset
    created = client.post("/api/risk/alerts", headers=analyst, json={
        "dataset_id": dataset_id, "label": "可重跑", "period": "2026-12",
        "subsidy_limit": 800, "draws": 400, "seed": 11,
    }).json()
    replay = client.post(f"/api/risk/alerts/{created['id']}/replay", headers=analyst)
    assert replay.status_code == 200, replay.text
    assert replay.json()["identical"] is True
    assert replay.json()["fingerprint"] == created["fingerprint"]


def test_refresh_keeps_old_alert_frozen(client, dataset):
    dataset_id, analyst = dataset
    created = client.post("/api/risk/alerts", headers=analyst, json={
        "dataset_id": dataset_id, "label": "迟到的实付", "period": "2026-12",
        "subsidy_limit": 800, "draws": 400, "seed": 11,
    }).json()

    # A late actual arrives for 东廊's open ticket, in a new dataset version.
    rows = history("2026-10", ["东廊", "北埠", "桥南"])
    rows += history("2026-11", ["东廊", "北埠", "松岭"])
    rows += [
        ticket("cur-1", "东廊", "2026-12-B0", "2026-12", "已付", paid=700, amount=700,
               recorded_at="2027-01-05"),
        ticket("cur-2", "北埠", "2026-12-B0", "2026-12", "已付", paid=500, amount=500),
        ticket("cur-3", "桥南", "2026-12-B1", "2026-12", "已付", paid=0.0, amount=0.0),
        ticket("cur-4", "西桥", "2026-12-B1", "2026-12", "未结", cap=900, books=70, damage=0.7),
    ]
    new_id = client.post("/api/risk/datasets", headers=analyst,
                         json={"name": "关账票据-补录", "csv": to_csv(rows)}).json()["id"]

    # Reconcile against the new dataset version that carries the late actual.
    refreshed = client.post(f"/api/risk/alerts/{created['id']}/refresh", headers=analyst,
                            json={"dataset_id": new_id}).json()
    assert refreshed["changed"] is True
    assert refreshed["supersedes"] == created["id"]
    new_alert = refreshed["alert"]
    assert new_alert["mode"] == "reconcile"

    # The original alert still replays to its original numbers.
    replay_old = client.post(f"/api/risk/alerts/{created['id']}/replay", headers=analyst).json()
    assert replay_old["identical"] is True
    assert replay_old["fingerprint"] == created["fingerprint"]
    # And the reconcile alert reflects the late payment.
    detail = client.get(f"/api/risk/alerts/{new_alert['id']}", headers=analyst).json()
    old_detail = client.get(f"/api/risk/alerts/{created['id']}", headers=analyst).json()
    assert detail["result"]["current"]["stations"]["东廊"]["paid"] == 700
    assert old_detail["result"]["current"]["stations"]["东廊"]["paid"] == 0


def test_review_sign_and_handoff(client, dataset):
    dataset_id, analyst = dataset
    created = client.post("/api/risk/alerts", headers=analyst, json={
        "dataset_id": dataset_id, "label": "签发", "period": "2026-12",
        "subsidy_limit": 800, "draws": 300, "seed": 3,
    }).json()
    reviewer = login(client, "reviewer@demo.local")
    signed = client.post(f"/api/risk/alerts/{created['id']}/review", headers=reviewer, json={
        "decision": "approve", "samples": ["东廊", "西桥"], "note": "高脊损站点需提前备款。",
    })
    assert signed.status_code == 201, signed.text
    handoff = client.get(f"/api/risk/alerts/{created['id']}/handoff.csv", headers=reviewer)
    assert handoff.status_code == 200
    assert "东廊" in handoff.text and "西桥" in handoff.text
    assert "北埠" not in handoff.text


def test_analyst_cannot_sign(client, dataset):
    dataset_id, analyst = dataset
    created = client.post("/api/risk/alerts", headers=analyst, json={
        "dataset_id": dataset_id, "label": "越权", "period": "2026-12",
        "subsidy_limit": 800, "draws": 300, "seed": 3,
    }).json()
    denied = client.post(f"/api/risk/alerts/{created['id']}/review", headers=analyst, json={
        "decision": "approve", "samples": ["东廊"], "note": "试图越权签发。",
    })
    assert denied.status_code == 403


def test_open_ticket_without_cap_is_rejected(client):
    analyst = login(client, "analyst@demo.local")
    rows = history("2026-11", ["东廊", "北埠"])
    rows.append(ticket("bad", "东廊", "2026-12-B0", "2026-12", "未结", cap=None))
    did = client.post("/api/risk/datasets", headers=analyst,
                      json={"name": "缺上限", "csv": to_csv(rows)}).json()["id"]
    response = client.post("/api/risk/alerts", headers=analyst, json={
        "dataset_id": did, "label": "缺上限", "period": "2026-12", "subsidy_limit": 800,
        "draws": 300, "seed": 1,
    })
    assert response.status_code == 422
    assert "待结上限" in response.text
