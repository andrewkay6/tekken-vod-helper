"""Request and response schemas owned by the local API (frozen in packets 02 and 03)."""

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


class Session(BaseModel):
    """What a bootstrapped frontend needs from its own session, and nothing more.

    The CSRF token is the only field on purpose: the cookie value that authenticates
    the browser is never named in a body, so a page that can read this can submit
    forms without learning how it is authenticated.
    """

    csrf_token: str


class Root(BaseModel):
    """One configured directory, as a caller is allowed to see it."""

    root_id: str
    label: str


class Grant(BaseModel):
    """A path the server agreed it can open, described without saying where it is."""

    grant_id: str
    name: str
    kind: Literal["file", "directory"]
    size: int | None


class GrantRequest(BaseModel):
    """A grant asked for by root id plus a path relative to that root."""

    root_id: str
    path: str
