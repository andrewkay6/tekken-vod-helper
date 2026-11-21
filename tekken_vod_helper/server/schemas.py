"""Response schemas owned by the local API (frozen in packet 02)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class Health(BaseModel):
    """Readiness answer, including the two IDs the launcher waits for."""

    status: Literal["ok"] = "ok"
    api_version: Literal[1] = 1
    instance_id: str
    build_id: str | None = None


class ErrorBody(BaseModel):
    """The only error shape an ``/api`` path may return."""

    code: str
    message: str
    details: dict = Field(default_factory=dict)
    retryable: bool = False
