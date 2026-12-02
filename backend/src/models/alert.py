"""Immutable snapshots for month-end station overspend alerts.

An alert freezes the receipts and subsidy limits its computation actually saw,
the parameters used, and the resulting payload.  Re-running an old alert reads
these stored inputs instead of the current dataset, so the numbers a cashier
was shown at month end never change — even if late receipts arrive afterwards.
"""
from datetime import datetime

from sqlalchemy import JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base, new_id, utcnow
from src.models.dataset import DatasetRows


class Alert(Base):
    __tablename__ = "alerts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    dataset_id: Mapped[str] = mapped_column(String(36), index=True)
    label: Mapped[str] = mapped_column(String(100))
    period: Mapped[str] = mapped_column(String(10), index=True)
    subsidy_limit: Mapped[float]
    mode: Mapped[str] = mapped_column(String(20), default="strict")
    draws: Mapped[int] = mapped_column(default=2000)
    seed: Mapped[int] = mapped_column(default=20260101)
    snapshot_checksum: Mapped[str] = mapped_column(String(64), index=True)
    snapshot: Mapped[list] = mapped_column(DatasetRows())
    limits: Mapped[dict] = mapped_column(JSON)
    result: Mapped[dict] = mapped_column(JSON)
    fingerprint: Mapped[str] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(160))
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)


class AlertReview(Base):
    __tablename__ = "alert_reviews"
    __table_args__ = (UniqueConstraint("alert_id", name="one_review_per_alert"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    alert_id: Mapped[str] = mapped_column(String(36), index=True)
    decision: Mapped[str] = mapped_column(String(20))
    samples: Mapped[list] = mapped_column(JSON)
    note: Mapped[str] = mapped_column(Text)
    reviewer: Mapped[str] = mapped_column(String(160))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
