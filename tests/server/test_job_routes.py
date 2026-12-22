"""Packet 10 — the job API: four read/cancel routes over the persisted lane.

The application under test is a real ``create_app`` driven through Starlette's
``TestClient`` on ``http://127.0.0.1:8732``. There is no job-submission route in this
packet (it arrives with the feature packets), so the checks seed jobs through
``app.state.jobs``, the service the application owns, exactly as a later in-process
caller would, and assert what the HTTP layer adds on top of it:

* Every job route runs packet 03's checks in packet 03's order — loopback host, then
  origin, then the session cookie, then CSRF on the one POST — before a job is looked
  up, so a placeholder id still answers ``unauthenticated`` rather than ``job_not_found``.
* ``GET /api/v1/jobs`` is ``{"jobs": [...]}`` newest first, capped at fifty;
  ``GET /api/v1/jobs/{job_id}`` is the record; ``GET .../log`` is
  ``{"lines", "next_cursor", "truncated"}``; ``POST .../cancel`` is 200 with the record.
* A terminal job is 409 ``job_finished``; an unknown or malformed id is 404
  ``job_not_found``; a bad cursor or limit is 422 ``invalid_request``. All of them are
  the frozen ``ErrorBody`` and none of them is HTML or a traceback.
* The views are the record fields and never the snapshot body: a secret that went in
  as input to a job appears in no response this packet can produce, only as a digest.
* ``create_app`` owns a service per application on a database under ``data_dir``, the
  worker starts only inside the lifespan, the cleanup stops it with a 5 second budget
  and closes the store, and two applications over different data directories share
  nothing.
"""

import dataclasses
import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("uvicorn")

from fastapi import FastAPI
from starlette.testclient import TestClient

from tekken_vod_helper.runtime.jobs import JobService, JobStore
from tekken_vod_helper.server.app import ServerSettings, create_app

HOST = "127.0.0.1:8732"
BASE_URL = f"http://{HOST}"
ORIGIN = BASE_URL

BOOTSTRAP_PATH = "/api/v1/session/bootstrap"
SESSION_PATH = "/api/v1/session"
JOBS_PATH = "/api/v1/jobs"

SESSION_COOKIE = "tvh_session"
CSRF_HEADER = "X-TVH-CSRF"
BOOTSTRAP_TOKEN = "packet-10-bootstrap-4Kd8Zq1xT7mN0rVy"

MARK = "Grand-Final-Round-3-Snapshot-Body-Do-Not-Leak"
BAD_HOST = "example.com:8732"
BAD_ORIGIN = "http://evil.example"

#: The record fields the HTTP view exposes. The snapshot body is not among them.
JOB_VIEW_FIELDS = {
    "job_id",
    "kind",
    "state",
    "snapshot_digest",
    "snapshot_revision",
    "progress",
    "created_at",
    "started_at",
    "finished_at",
    "cancel_requested",
    "error",
    "artifacts",
    "log_count",
    "log_truncated",
}


def job_calls(job_id: str = "0" * 32) -> list[tuple[str, str, str, dict]]:
    """The four routes this packet owns, as (label, method, path, kwargs)."""
    return [
        ("jobs.list", "GET", JOBS_PATH, {}),
        ("jobs.read", "GET", f"{JOBS_PATH}/{job_id}", {}),
        ("jobs.log", "GET", f"{JOBS_PATH}/{job_id}/log", {}),
        ("jobs.cancel", "POST", f"{JOBS_PATH}/{job_id}/cancel", {}),
    ]


CALLS = job_calls()
CALL_IDS = [call[0] for call in CALLS]
SAFE_CALLS = [call for call in CALLS if call[1] != "POST"]
UNSAFE_CALLS = [call for call in CALLS if call[1] == "POST"]


def request_as(
    client: TestClient,
    method: str,
    path: str,
    *,
    host: str | None = None,
    origin: str | None | object = ...,
    csrf: str | None | object = ...,
    headers: dict | None = None,
    **kwargs,
):
    """One request carrying exactly the credentials the test asked for.

    ``origin=None``/``csrf=None`` mean "send no such header"; no client in this file
    has default headers, so nothing leaks a credential a test meant to withhold.
    """
    sent = dict(headers or {})
    if host is not None:
        sent["host"] = host
    if origin is not ... and origin is not None:
        sent["Origin"] = str(origin)
    if csrf is not ... and csrf is not None:
        sent[CSRF_HEADER] = str(csrf)
    return client.request(method, path, headers=sent or None, **kwargs)


def make_client(app: FastAPI, *, base_url: str = BASE_URL, cookies: dict | None = None):
    return TestClient(app, base_url=base_url, cookies=cookies, follow_redirects=False)


def settings_for(data_dir: Path) -> ServerSettings:
    return ServerSettings(data_dir=data_dir, bootstrap_token=BOOTSTRAP_TOKEN)


def make_app(data_dir: Path) -> FastAPI:
    return create_app(settings_for(data_dir))


@dataclasses.dataclass
class Access:
    """A bootstrapped client plus the secrets of one application's session."""

    app: FastAPI
    client: TestClient
    cookie: str
    csrf: str

    def call(self, method, path, **kwargs):
        kwargs.setdefault("origin", ORIGIN)
        kwargs.setdefault("csrf", self.csrf)
        return request_as(self.client, method, path, **kwargs)

    def get(self, path, **kwargs):
        return self.call("GET", path, **kwargs)

    def post(self, path, **kwargs):
        return self.call("POST", path, **kwargs)

    @property
    def jobs(self) -> JobService:
        return self.app.state.jobs


def open_session(app: FastAPI) -> Access:
    """Bootstrap once, the way the packet 05 launcher will, and keep the client."""
    client = make_client(app)
    response = client.get(BOOTSTRAP_PATH, params={"token": BOOTSTRAP_TOKEN})
    assert response.status_code == 303, response.text
    cookie = client.cookies.get(SESSION_COOKIE)
    assert cookie, "the browser-visible cookie must be the session credential"
    session = client.get(SESSION_PATH, headers={"Origin": ORIGIN})
    assert session.status_code == 200, session.text
    return Access(
        app=app, client=client, cookie=cookie, csrf=session.json()["csrf_token"]
    )


def lanes_since(before: set) -> set:
    """The threads a test started, ignoring the client's own asyncio portals.

    ``TestClient`` runs each request through a portal thread of its own, so a raw
    thread diff would blame the harness for the lane it is trying to count.
    """
    return {
        thread
        for thread in set(threading.enumerate()) - before
        if not thread.name.lower().startswith(("asyncio-portal", "anyio"))
    }


def assert_json_error(response, status_code: int, code: str) -> dict:
    """Right status, JSON, never HTML, and the frozen ``ErrorBody`` shape."""
    assert response.status_code == status_code, (
        f"{response.request.method} {response.request.url}",
        response.status_code,
        response.text,
    )
    assert response.headers["content-type"].startswith("application/json"), (
        response.headers["content-type"]
    )
    assert "<html" not in response.text.lower(), response.text
    if response.request.method == "HEAD":
        # A HEAD answer carries no body by definition, so the declared JSON type above
        # is the whole contract for it.
        return {}
    body = response.json()
    assert set(body) == {"code", "message", "details", "retryable"}, body
    assert body["code"] == code, body
    assert isinstance(body["message"], str) and body["message"], body
    assert isinstance(body["details"], dict), body
    assert isinstance(body["retryable"], bool), body
    return body


def assert_job_view(payload, *, job_id: str | None = None) -> dict:
    """The frozen view shape, checked on the answer rather than on a model class."""
    assert set(payload) == JOB_VIEW_FIELDS, payload
    assert payload["job_id"] == job_id if job_id else payload["job_id"]
    assert payload["state"] in {
        "queued",
        "running",
        "succeeded",
        "failed",
        "cancelled",
        "interrupted",
    }, payload
    assert isinstance(payload["snapshot_digest"], str)
    assert len(payload["snapshot_digest"]) == 64
    assert payload["snapshot_revision"] is None or isinstance(
        payload["snapshot_revision"], int
    )
    assert set(payload["progress"]) == {"phase", "fraction"}, payload["progress"]
    assert payload["progress"]["phase"] is None or isinstance(
        payload["progress"]["phase"], str
    )
    assert payload["error"] is None or set(payload["error"]) == {"code", "message"}
    assert isinstance(payload["artifacts"], list)
    assert all(isinstance(ref, str) for ref in payload["artifacts"])
    assert isinstance(payload["log_count"], int)
    assert isinstance(payload["log_truncated"], bool)
    assert isinstance(payload["cancel_requested"], bool)
    for key in ("created_at", "started_at", "finished_at"):
        assert payload[key] is None or isinstance(payload[key], (int, float)), key
    return payload


def ensure_executor(service: JobService, kind: str, behaviour=None) -> None:
    """Registers a kind once per application, ignoring the duplicate."""
    try:
        service.register_executor(kind, behaviour or (lambda context: None))
    except ValueError:
        pass


def seed(
    access: Access,
    *,
    kind: str = "probe",
    snapshot: dict | None = None,
    run: bool = True,
    behaviour=None,
) -> str:
    """Registers the kind if needed, submits one job, and optionally runs it here."""
    service = access.jobs
    ensure_executor(service, kind, behaviour)
    job = service.submit(kind, snapshot if snapshot is not None else {"a": 1})
    if run:
        service.run_next()
    return job.job_id


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "data"
    directory.mkdir()
    return directory


@pytest.fixture
def app(data_dir) -> FastAPI:
    return make_app(data_dir)


@pytest.fixture
def access(app) -> Access:
    return open_session(app)


# ---------------------------------------------------------------------- route checks


@pytest.mark.parametrize("label,method,path,kwargs", CALLS, ids=CALL_IDS)
def test_a_wrong_host_is_refused_before_any_job_is_read(access, label, method, path, kwargs):
    response = access.call(method, path, host=BAD_HOST, **kwargs)
    assert_json_error(response, 403, "forbidden_host")


@pytest.mark.parametrize("label,method,path,kwargs", CALLS, ids=CALL_IDS)
def test_a_foreign_origin_is_refused(access, label, method, path, kwargs):
    response = access.call(method, path, origin=BAD_ORIGIN, **kwargs)
    assert_json_error(response, 403, "forbidden_origin")


@pytest.mark.parametrize(
    "label,method,path,kwargs", UNSAFE_CALLS, ids=[call[0] for call in UNSAFE_CALLS]
)
def test_a_missing_origin_on_a_mutation_is_refused(access, label, method, path, kwargs):
    response = access.call(method, path, origin=None, **kwargs)
    assert_json_error(response, 403, "forbidden_origin")


@pytest.mark.parametrize(
    "label,method,path,kwargs", SAFE_CALLS, ids=[call[0] for call in SAFE_CALLS]
)
def test_a_read_may_carry_no_origin(access, label, method, path, kwargs):
    """A plain read with no Origin is packet 03's rule, and these routes keep it."""
    response = access.call(method, path, origin=None, **kwargs)
    assert response.status_code in (200, 404), (label, response.status_code, response.text)
    assert response.status_code != 403


@pytest.mark.parametrize("label,method,path,kwargs", CALLS, ids=CALL_IDS)
def test_a_request_with_no_session_cookie_is_refused(access, label, method, path, kwargs):
    stranger = make_client(access.app)
    response = request_as(stranger, method, path, origin=ORIGIN, csrf=access.csrf, **kwargs)
    assert_json_error(response, 401, "unauthenticated")


@pytest.mark.parametrize(
    "label,method,path,kwargs", UNSAFE_CALLS, ids=[call[0] for call in UNSAFE_CALLS]
)
def test_a_mutation_without_a_csrf_token_is_refused(access, label, method, path, kwargs):
    missing = access.call(method, path, csrf=None, **kwargs)
    assert_json_error(missing, 403, "csrf_failed")
    for wrong in ("", "x", access.csrf[:-1], access.csrf.upper(), MARK):
        response = access.call(method, path, csrf=wrong, **kwargs)
        assert_json_error(response, 403, "csrf_failed")


def test_the_checks_run_in_order_on_every_job_route(access):
    """The frozen order: host, then origin, then session, then CSRF."""
    stranger = make_client(access.app)
    both_wrong = request_as(
        stranger, "GET", JOBS_PATH, host=BAD_HOST, origin=BAD_ORIGIN
    )
    assert_json_error(both_wrong, 403, "forbidden_host")

    origin_and_no_session = request_as(
        stranger, "GET", JOBS_PATH, origin=BAD_ORIGIN
    )
    assert_json_error(origin_and_no_session, 403, "forbidden_origin")

    no_session_on_post = request_as(stranger, "POST", f"{JOBS_PATH}/{'0' * 32}/cancel", origin=ORIGIN)
    assert_json_error(no_session_on_post, 401, "unauthenticated")

    session_without_csrf = access.call(
        "POST", f"{JOBS_PATH}/{'0' * 32}/cancel", csrf=None
    )
    assert_json_error(session_without_csrf, 403, "csrf_failed")


def test_a_wrong_host_or_origin_never_reveals_a_real_job(access):
    job_id = seed(access)
    leaked = access.get(JOBS_PATH, host=BAD_HOST)
    assert_json_error(leaked, 403, "forbidden_host")
    assert job_id not in leaked.text
    stranger = make_client(access.app)
    unauthenticated = request_as(stranger, "GET", f"{JOBS_PATH}/{job_id}", origin=ORIGIN)
    assert_json_error(unauthenticated, 401, "unauthenticated")
    assert job_id not in unauthenticated.text


def test_a_head_request_is_not_a_job_route(access):
    """Packet 02 owns the method answers; this packet adds no HEAD or PUT anywhere."""
    for label, method, path, kwargs in CALLS:
        assert_json_error(access.call("HEAD", path, **kwargs), 405, "method_not_allowed")
    assert_json_error(access.post(JOBS_PATH, json={}), 405, "method_not_allowed")
    job_id = seed(access)
    assert_json_error(
        access.call("PUT", f"{JOBS_PATH}/{job_id}"), 405, "method_not_allowed"
    )
    assert_json_error(
        access.call("DELETE", f"{JOBS_PATH}/{job_id}/cancel"), 405, "method_not_allowed"
    )


def test_there_is_no_submission_route(access):
    """Job submission is not HTTP yet, so nothing may create a job over the wire."""
    job_id = seed(access, run=False)
    before = access.get(JOBS_PATH).json()["jobs"]
    for path in (
        JOBS_PATH,
        f"{JOBS_PATH}/{job_id}",
        f"{JOBS_PATH}/{job_id}/log",
    ):
        response = access.post(path, json={"kind": "probe", "snapshot": {"a": 1}})
        assert_json_error(response, 405, "method_not_allowed")
    after = access.get(JOBS_PATH).json()["jobs"]
    assert [entry["job_id"] for entry in after] == [entry["job_id"] for entry in before]
    assert all(entry["state"] == "queued" for entry in after), after


# ------------------------------------------------------------------------- the views


def test_an_empty_lane_answers_an_empty_list(access):
    response = access.get(JOBS_PATH)
    assert response.status_code == 200, response.text
    assert response.json() == {"jobs": []}


def test_the_list_is_newest_first_and_capped_at_fifty(access):
    ids = [seed(access, snapshot={"n": index}) for index in range(51)]
    body = access.get(JOBS_PATH).json()
    assert set(body) == {"jobs"}
    listed = body["jobs"]
    assert len(listed) == 50
    assert [entry["job_id"] for entry in listed] == list(reversed(ids[1:]))
    assert_job_view(listed[0], job_id=ids[-1])
    # The route owns no limit: a client cannot widen it or read the oldest page.
    for params in ({"limit": 1000}, {"page": 2}, {"all": "true"}):
        again = access.get(JOBS_PATH, params=params).json()["jobs"]
        assert [entry["job_id"] for entry in again] == [entry["job_id"] for entry in listed]


def test_the_job_view_is_the_record_without_its_snapshot(access):
    job_id = seed(
        access,
        snapshot={"source": "grant:abc", "title": MARK, "revision": 3},
        behaviour=lambda context: (
            context.report_progress("cutting", 0.5),
            context.log("one line"),
            context.add_artifact("grant:clip-1"),
        ),
    )
    service = access.jobs
    record = service.get(job_id)

    body = assert_job_view(access.get(f"{JOBS_PATH}/{job_id}").json(), job_id=job_id)
    assert body["kind"] == "probe"
    assert body["state"] == "succeeded" == record.state
    assert body["snapshot_digest"] == record.snapshot_digest
    assert body["snapshot_revision"] == record.snapshot_revision
    assert body["progress"] == {"phase": "cutting", "fraction": 0.5}
    assert body["created_at"] == record.created_at
    assert body["started_at"] == record.started_at
    assert body["finished_at"] == record.finished_at
    assert body["cancel_requested"] is False
    assert body["error"] is None
    assert body["artifacts"] == ["grant:clip-1"]
    assert body["log_count"] == 1
    assert body["log_truncated"] is False

    listed = access.get(JOBS_PATH).json()["jobs"]
    assert listed == [body]


def test_a_failed_and_a_cancelled_job_report_their_outcomes(access):
    def raiser(context):
        raise RuntimeError(f"private detail {MARK} /home/owner/secret.mkv")

    failed = seed(access, kind="raiser", snapshot={"a": 1}, behaviour=raiser)
    body = assert_job_view(access.get(f"{JOBS_PATH}/{failed}").json(), job_id=failed)
    assert body["state"] == "failed"
    assert body["error"] == {"code": "job_failed", "message": "The job failed."}
    assert MARK not in json.dumps(body)

    queued = seed(access, kind="probe", run=False)
    cancelled = assert_job_view(
        access.post(f"{JOBS_PATH}/{queued}/cancel").json(), job_id=queued
    )
    assert cancelled["state"] == "cancelled"
    assert cancelled["cancel_requested"] is True
    assert cancelled["error"] is None


def test_no_job_response_carries_the_snapshot_body(access):
    snapshot = {"fight": MARK, "nested": {"also": MARK}}
    ran = seed(access, snapshot=snapshot, behaviour=lambda context: context.log("safe"))
    queued = seed(access, snapshot=snapshot, run=False)
    responses = [
        access.get(JOBS_PATH),
        access.get(f"{JOBS_PATH}/{ran}"),
        access.get(f"{JOBS_PATH}/{ran}/log"),
        access.get(f"{JOBS_PATH}/{queued}"),
        access.get(f"{JOBS_PATH}/{queued}/log"),
        access.post(f"{JOBS_PATH}/{queued}/cancel"),
    ]
    for response in responses:
        assert response.status_code == 200, (response.request.url, response.text)
        assert MARK not in response.text, (response.request.url, response.text)
        for _name, _value in response.headers.items():
            assert MARK not in _value
    # A descriptor the client invented cannot make the server repeat the body either.
    for path in (
        f"{JOBS_PATH}/{ran}",
        f"{JOBS_PATH}/{ran}/log",
        f"{JOBS_PATH}/{ran}/cancel",
        f"{JOBS_PATH}/{ran}/snapshot",
        f"{JOBS_PATH}/{ran}/extra",
    ):
        response = access.get(path)
        assert MARK not in response.text, (path, response.text)


def test_the_log_view_pages_with_a_cursor(access):
    job_id = seed(
        access,
        kind="talker",
        behaviour=lambda context: [context.log(f"line {index}") for index in range(5)],
    )
    first = access.get(f"{JOBS_PATH}/{job_id}/log", params={"limit": 2})
    assert first.status_code == 200, first.text
    assert set(first.json()) == {"lines", "next_cursor", "truncated"}
    assert first.json() == {
        "lines": ["line 0", "line 1"],
        "next_cursor": 2,
        "truncated": False,
    }
    second = access.get(f"{JOBS_PATH}/{job_id}/log", params={"cursor": 2}).json()
    assert second["lines"] == ["line 2", "line 3", "line 4"]
    assert second["next_cursor"] == 5
    assert second["truncated"] is False
    assert access.get(f"{JOBS_PATH}/{job_id}/log", params={"cursor": 5}).json() == {
        "lines": [],
        "next_cursor": 5,
        "truncated": False,
    }
    assert access.get(f"{JOBS_PATH}/{job_id}/log").json()["next_cursor"] == 5
    assert access.get(f"{JOBS_PATH}/{job_id}/log", params={"cursor": 90}).json()[
        "next_cursor"
    ] == 90


@pytest.mark.parametrize(
    "params",
    [
        {"cursor": "x"},
        {"cursor": "-1"},
        {"cursor": ""},
        {"cursor": "1.5"},
        {"limit": "0"},
        {"limit": "1001"},
        {"limit": "-2"},
        {"limit": ""},
        {"limit": "many"},
        {"cursor": "0", "limit": "0"},
    ],
)
def test_a_bad_cursor_or_limit_is_an_invalid_request(access, params):
    job_id = seed(access)
    response = access.get(f"{JOBS_PATH}/{job_id}/log", params=params)
    body = assert_json_error(response, 422, "invalid_request")
    assert body["retryable"] is False
    assert MARK not in response.text


def test_the_valid_edges_of_the_log_range_are_accepted(access):
    job_id = seed(access)
    for params in ({"limit": 1}, {"limit": 1000}, {"cursor": 0}, {"cursor": 7}):
        response = access.get(f"{JOBS_PATH}/{job_id}/log", params=params)
        assert response.status_code == 200, (params, response.text)


#: Round 2, P2. Each of these used to answer 500 internal_error: ``str.isdigit`` is True
#: for a superscript two and for the digits of other alphabets, ``int`` then refuses
#: them, Python will not convert a 4301-digit string at all, and SQLite will not bind a
#: value that large. A bad query is a bad request, never a server fault.
NON_ASCII_OR_IMPOSSIBLE = [
    {"cursor": "\u00b2"},
    {"limit": "\u00b2"},
    {"cursor": "\u0661"},
    {"limit": "\uff11"},
    {"cursor": "\u00b2" * 8},
    {"cursor": "+5"},
    {"cursor": "1_0"},
    {"cursor": " 5"},
    {"limit": "1 "},
    {"cursor": "9" * 21},
    {"limit": "9" * 21},
    {"cursor": "9" * 4301},
    {"limit": "9" * 4301},
]


@pytest.mark.parametrize("params", NON_ASCII_OR_IMPOSSIBLE)
def test_a_log_window_that_cannot_be_a_number_is_an_invalid_request(access, params):
    job_id = seed(access)
    response = access.get(f"{JOBS_PATH}/{job_id}/log", params=params)
    body = assert_json_error(response, 422, "invalid_request")
    assert body["retryable"] is False


@pytest.mark.parametrize("params", NON_ASCII_OR_IMPOSSIBLE)
def test_no_log_query_answer_is_a_server_error(access, params):
    """The answer may disappoint a client, but it is never a 500 and never a traceback."""
    job_id = seed(access)
    for path in (f"{JOBS_PATH}/{job_id}/log", f"{JOBS_PATH}/{job_id}"):
        response = access.get(path, params=params)
        assert response.status_code < 500, (path, params, response.status_code)
        assert "Traceback" not in response.text
        assert "isdigit" not in response.text


def test_a_cursor_past_sqlites_integers_is_an_empty_page(access):
    """A well-formed huge cursor is just a page further out, and it pages honestly."""
    job_id = seed(access, kind="talker", behaviour=lambda context: context.log("only"))
    for text, expected in (
        ("9223372036854775807", 2**63 - 1),
        ("9223372036854775808", 2**63),
        ("9" * 20, int("9" * 20)),
    ):
        response = access.get(f"{JOBS_PATH}/{job_id}/log", params={"cursor": text})
        assert response.status_code == 200, (text, response.status_code, response.text)
        assert response.json() == {
            "lines": [],
            "next_cursor": expected,
            "truncated": False,
        }


@pytest.mark.parametrize(
    "bad_id",
    ["1", "not-a-uuid", "A" * 32, "0" * 31, "0" * 33, "0" * 31 + "g", "0" * 32 + " "],
)
def test_a_malformed_job_id_is_job_not_found_on_every_route(access, bad_id):
    for label, method, path, kwargs in job_calls(bad_id):
        if label == "jobs.list":
            continue
        response = access.call(method, path, **kwargs)
        body = assert_json_error(response, 404, "job_not_found")
        assert body["retryable"] is False


def test_an_unknown_wellformed_job_id_is_job_not_found_on_every_route(access):
    for label, method, path, kwargs in job_calls("f" * 32):
        if label == "jobs.list":
            continue
        response = access.call(method, path, **kwargs)
        assert_json_error(response, 404, "job_not_found")


def test_cancelling_a_queued_job_answers_with_the_updated_record(access):
    job_id = seed(access, run=False)
    response = access.post(f"{JOBS_PATH}/{job_id}/cancel")
    assert response.status_code == 200, response.text
    body = assert_job_view(response.json(), job_id=job_id)
    assert body["state"] == "cancelled"
    assert body["cancel_requested"] is True
    assert access.jobs.get(job_id).state == "cancelled", "the lane will never run it"


def test_cancelling_a_terminal_job_is_a_conflict(access):
    succeeded = seed(access, kind="probe")
    first = access.post(f"{JOBS_PATH}/{succeeded}/cancel")
    body = assert_json_error(first, 409, "job_finished")
    assert body["retryable"] is False
    assert access.get(f"{JOBS_PATH}/{succeeded}").json()["state"] == "succeeded"

    failed = seed(access, kind="raiser", behaviour=raiser_executor)
    assert access.get(f"{JOBS_PATH}/{failed}").json()["state"] == "failed"
    assert_json_error(access.post(f"{JOBS_PATH}/{failed}/cancel"), 409, "job_finished")
    assert access.get(JOBS_PATH).status_code == 200


def raiser_executor(context):
    raise RuntimeError("private detail that stays in the server log")


def test_cancellation_reports_job_finished_for_every_terminal_state(access):
    job_id = seed(access, kind="queued_once", run=False)
    access.post(f"{JOBS_PATH}/{job_id}/cancel")
    response = access.post(f"{JOBS_PATH}/{job_id}/cancel")
    assert_json_error(response, 409, "job_finished")
    assert access.get(f"{JOBS_PATH}/{job_id}").json()["state"] == "cancelled"


def test_an_interrupted_job_is_readable_and_refuses_cancellation(access, data_dir):
    """A job the last process left behind is a record, not something to re-run."""
    job_id = seed(access, kind="probe", run=False)
    access.app.state.job_store.close()

    reopened = create_app(settings_for(data_dir))
    session = open_session(reopened)
    body = assert_job_view(
        session.get(f"{JOBS_PATH}/{job_id}").json(), job_id=job_id
    )
    assert body["state"] == "interrupted"
    assert body["error"] == {
        "code": "interrupted",
        "message": "The application stopped before this job finished.",
    }
    assert_json_error(session.post(f"{JOBS_PATH}/{job_id}/cancel"), 409, "job_finished")
    assert session.get(JOBS_PATH).json()["jobs"][0]["finished_at"] is not None
    reopened.state.job_store.close()


def test_errors_are_json_and_the_frontend_contract_is_untouched(access):
    """A JSON error on a job path, and still no SPA page under /api."""
    assert_json_error(access.get(f"{JOBS_PATH}/1"), 404, "job_not_found")
    assert_json_error(access.get(f"{JOBS_PATH}/1/extra"), 404, "not_found")
    assert_json_error(access.get(f"{JOBS_PATH}/{'0' * 32}/log"), 404, "job_not_found")
    stranger = make_client(access.app)
    assert_json_error(stranger.get(JOBS_PATH), 401, "unauthenticated")
    assert "text/html" not in stranger.get(JOBS_PATH).headers["content-type"]
    assert "Traceback" not in stranger.get(JOBS_PATH).text
    assert access.get("/api/v1/health").status_code == 200


# --------------------------------------------------------------------------- wiring


def test_the_application_owns_its_service_and_database(data_dir):
    app = create_app(settings_for(data_dir))
    assert isinstance(app.state.jobs, JobService)
    assert isinstance(app.state.job_store, JobStore)
    assert app.state.job_store.path == data_dir / "runtime" / "jobs.sqlite3"
    assert app.state.job_store.path.is_file(), "create_app opened the database"
    session = open_session(app)
    job_id = seed(session, kind="probe")
    assert session.get(JOBS_PATH).status_code == 200
    assert_job_view(session.get(f"{JOBS_PATH}/{job_id}").json(), job_id=job_id)
    app.state.job_store.close()


def test_two_applications_over_different_data_dirs_share_nothing(tmp_path):
    first_dir = tmp_path / "one"
    second_dir = tmp_path / "two"
    first_dir.mkdir()
    second_dir.mkdir()
    first, second = create_app(settings_for(first_dir)), create_app(settings_for(second_dir))
    assert first.state.jobs is not second.state.jobs
    assert first.state.job_store is not second.state.job_store
    assert first.state.job_store.path != second.state.job_store.path

    session = open_session(first)
    job_id = seed(session, kind="probe")
    other = open_session(second)
    assert other.get(JOBS_PATH).json() == {"jobs": []}
    assert_json_error(other.get(f"{JOBS_PATH}/{job_id}"), 404, "job_not_found")
    assert_json_error(other.post(f"{JOBS_PATH}/{job_id}/cancel"), 404, "job_not_found")
    assert [entry["job_id"] for entry in session.get(JOBS_PATH).json()["jobs"]] == [job_id]
    first.state.job_store.close()
    second.state.job_store.close()


def test_a_client_without_a_context_manager_starts_no_worker(data_dir):
    app = create_app(settings_for(data_dir))
    entered = threading.Event()
    app.state.jobs.register_executor("lane", lambda context: entered.set())

    before = set(threading.enumerate())
    session = open_session(app)
    assert session.get(JOBS_PATH).status_code == 200
    assert make_client(app).get("/api/v1/health").status_code == 200
    assert lanes_since(before) == set(), "a bare client starts no lane"

    job = app.state.jobs.submit("lane", {"a": 1})
    assert app.state.jobs.get(job.job_id).state == "queued"
    assert session.get(f"{JOBS_PATH}/{job.job_id}").json()["state"] == "queued"
    assert lanes_since(before) == set(), "a job with no lane stays queued"
    app.state.job_store.close()


def test_the_lifespan_starts_the_lane_and_stops_it_on_shutdown(data_dir):
    app = create_app(settings_for(data_dir))
    entered = threading.Event()
    release = threading.Event()

    def executor(context):
        entered.set()
        assert release.wait(20)

    app.state.jobs.register_executor("lane", executor)
    before = set(threading.enumerate())
    client = make_client(app)
    with client:
        workers = lanes_since(before)
        assert len(workers) == 1, workers
        worker = next(iter(workers))
        assert worker.daemon is True

        session = open_session(app)
        job_id = seed(session, kind="lane", run=False)
        assert entered.wait(20), "the lifespan lane never picked up the job"
        assert session.get(f"{JOBS_PATH}/{job_id}").json()["state"] == "running"
        release.set()
        # Joining the lane is the barrier: after it returns, the worker's terminal
        # write is committed, so the record below is a fact rather than a race.
        assert app.state.jobs.stop_worker(20) is True
        assert app.state.jobs.get(job_id).state == "succeeded"

    assert worker not in set(threading.enumerate()), "shutdown left the lane running"
    with pytest.raises(sqlite3.ProgrammingError):
        app.state.jobs.list()


def test_the_cleanup_gives_a_hung_lane_five_seconds(data_dir):
    app = create_app(settings_for(data_dir))
    entered = threading.Event()
    release = threading.Event()
    left = threading.Event()

    def executor(context):
        entered.set()
        release.wait(30)
        left.set()

    app.state.jobs.register_executor("hung", executor)
    app.state.jobs.submit("hung", {"a": 1})
    with make_client(app):
        assert entered.wait(20)
        started = time.monotonic()
    elapsed = time.monotonic() - started

    assert 4.5 <= elapsed < 15.0, (
        "the shutdown wait is the frozen 5 seconds, not shorter or longer"
    )
    release.set()
    assert left.wait(20)
    with pytest.raises(sqlite3.ProgrammingError):
        app.state.jobs.list()


def test_the_lane_stops_cleanly_when_nothing_is_running(data_dir):
    app = create_app(settings_for(data_dir))
    client = make_client(app)
    started = time.monotonic()
    with client:
        pass
    assert time.monotonic() - started < 4.5, "an idle lane must not wait out its budget"
    with pytest.raises(sqlite3.ProgrammingError):
        app.state.jobs.list()


def test_a_job_left_queued_is_interrupted_by_the_next_application(data_dir):
    """No worker ran without a lifespan, so the next application owns the leftovers."""
    app = create_app(settings_for(data_dir))
    app.state.jobs.register_executor("lane", lambda context: None)
    job_id = app.state.jobs.submit("lane", {"a": 1}).job_id
    assert app.state.jobs.get(job_id).state == "queued"
    app.state.job_store.close()

    reopened = create_app(settings_for(data_dir))
    session = open_session(reopened)
    body = session.get(f"{JOBS_PATH}/{job_id}").json()
    assert_job_view(body, job_id=job_id)
    assert body["state"] == "interrupted"
    assert body["error"] == {
        "code": "interrupted",
        "message": "The application stopped before this job finished.",
    }
    assert_json_error(session.post(f"{JOBS_PATH}/{job_id}/cancel"), 409, "job_finished")
    reopened.state.job_store.close()


def test_no_module_level_job_state_in_the_http_layer():
    from tekken_vod_helper.server import job_routes

    for name, value in vars(job_routes).items():
        if name.startswith("__"):
            continue
        assert not isinstance(value, (JobService, JobStore, FastAPI)), (
            f"{name} is module-level state"
        )
        assert not isinstance(value, (dict, list, set)), (
            f"{name} is a mutable module-level container"
        )
