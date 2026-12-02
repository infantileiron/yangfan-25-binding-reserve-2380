from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StringConstraints
from typing import Annotated

from src.constants.workflow import Decision

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Request):
    email: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=200)]


class Import(Request):
    name: Name
    csv: Annotated[str, StringConstraints(min_length=1, max_length=1_000_000)]


class RunRequest(Request):
    dataset_id: Annotated[str, StringConstraints(min_length=36, max_length=36)]
    label: Name
    parameter: FiniteFloat


class ReviewRequest(Request):
    decision: Decision
    samples: Annotated[list[Annotated[str, StringConstraints(min_length=1, max_length=120)]], Field(max_length=500)]
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=1000)]


Period = Annotated[str, StringConstraints(strip_whitespace=True, min_length=7, max_length=10)]


class AlertRequest(Request):
    dataset_id: Annotated[str, StringConstraints(min_length=36, max_length=36)]
    label: Name
    period: Period
    subsidy_limit: Annotated[FiniteFloat, Field(ge=100, le=100000)]
    draws: Annotated[int, Field(ge=200, le=5000)] = 2000
    seed: Annotated[int, Field(ge=0, le=2**63 - 1)] = 20260101
    limits: dict[str, dict[str, Annotated[FiniteFloat, Field(ge=0, le=1_000_000)]]] | None = None


class AlertRefresh(Request):
    """Optionally reconcile against a newer dataset version carrying late actuals."""
    dataset_id: Annotated[str, StringConstraints(min_length=36, max_length=36)] | None = None
