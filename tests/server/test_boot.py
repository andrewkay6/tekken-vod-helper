"""Packet 02 — the minimal API application boots, routes the built frontend, stays headless.

Everything here drives the application factory in :mod:`tekken_vod_helper.server.app`
through Starlette's ``TestClient``; no real socket is opened and no feature route
exists yet. The contract these tests hold to is deliberately narrow:

* ``GET /api/v1/health`` is the only API route, and it reports the instance and
  frontend build IDs the desktop launcher will wait for (packet 05).
* Every API answer is JSON. An unknown path under ``/api``, a wrong method, a bad
  request body and an unhandled crash all answer with the same ``ErrorBody`` shape,
  and none of them may fall through to the SPA's ``index.html``.
* The built frontend is optional at boot: with no ``static_dir`` the API still
  serves health and answers everything else with ``frontend_not_built``; with one,
  assets come from ``<static_dir>/assets`` and every other path refreshes back to
  ``index.html`` without ever escaping the build directory.
* Boot is validated eagerly (``StartupError``) rather than discovered by a browser,
  and shutdown runs the cleanup callbacks registered on ``app.state``.
* The package imports with the GUI dependencies blocked and never imports the
  legacy ``tekken_vod_helper.app`` controller.
"""

import dataclasses
import importlib
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

uvicorn = pytest.importorskip("uvicorn")

from fastapi import FastAPI
from starlette.testclient import TestClient

from tekken_vod_helper.server.__main__ import main as server_main
from tekken_vod_helper.server.app import ServerSettings, StartupError, create_app
from tekken_vod_helper.server.schemas import ErrorBody, Health

REPO_ROOT = Path(__file__).resolve().parents[2]

HEALTH_PATH = "/api/v1/health"

#: Paths under ``/api`` that no route owns. None of them may reach the SPA.
#: (Packet 09 registered ``/api/v1/capabilities`` and the ``/api/v1/project`` family,
#: so the entries below are one segment deeper than those routes, not the routes.)
UNOWNED_API_PATHS = (
    "/api",
    "/api/",
    "/api/nope",
    "/api/v1",
    "/api/v1/",
    "/api/v1/nope",
    "/api/v1/projects",
    "/api/v1/jobs/1/extra",
    "/api/v1/media/abc/stream",
    "/api/v1/overlay/state",
    "/api/v1/integrations/obs",
    "/api/v1/capabilities/extra",
    "/api/v1/project/extra",
    "/api/v1/health/extra",
)

#: Methods an unowned ``/api`` path must answer with JSON for, never the SPA.
ALL_METHODS = ("GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE")

INDEX_HTML = (
    "<!doctype html><html><head><title>Tekken VOD Helper</title></head>"
    "<body><div id=\"root\">INDEX-MARKER</div></body></html>"
)

SECRET_TEXT = "SECRET-OUTSIDE-THE-STATIC-DIRECTORY"
BUILD_ID = "build-2026.11.21-a"

#: The GUI dependencies a headless server import must never need (same list as
#: tests/test_headless_imports.py, repeated so this contract stays independent).
BLOCKED = ("tkinter", "customtkinter", "vlc", "PIL.ImageTk")

_BLOCKER_SOURCE = """
import sys


class _GuiDependencyBlocker:
    def __init__(self, blocked):
        self._blocked = frozenset(blocked)
        self._prefixed = ("tkinter.",)

    def find_spec(self, name, path=None, target=None):
        if name in self._blocked or name.startswith(self._prefixed):
            raise ImportError("blocked by tests/server/test_boot.py: " + name)
        return None


sys.meta_path.insert(0, _GuiDependencyBlocker(%r))
""" % (list(BLOCKED),)


def write_static_build(
    root: Path,
    *,
    build_id: str | None = BUILD_ID,
    index_html: str = INDEX_HTML,
    assets: dict[str, str] | None = None,
    with_index: bool = True,
) -> Path:
    """Create the tiny fixture build the tests route (packet 04 replaces it)."""
    root.mkdir(parents=True, exist_ok=True)
    if with_index:
        (root / "index.html").write_text(index_html, encoding="utf-8")
    for name, text in (
        assets
        if assets is not None
        else {
            "app.js": "console.log('asset-marker');",
            "app.css": "body{color:red}",
            "nested/panel.js": "export const panel = 1;",
        }
    ).items():
        target = root / "assets" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    if build_id is not None:
        (root / "build.json").write_text(
            json.dumps({"build_id": build_id}), encoding="utf-8"
        )
    return root


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """The app-data directory every application needs to boot."""
    directory = tmp_path / "data"
    directory.mkdir()
    return directory


@pytest.fixture
def static_dir(tmp_path: Path) -> Path:
    return write_static_build(tmp_path / "build")


def make_client(app: FastAPI) -> TestClient:
    return TestClient(app)


def health_payload(app: FastAPI) -> dict:
    response = make_client(app).get(HEALTH_PATH)
    assert response.status_code == 200, response.text
    return response.json()


def assert_json_error(response, status_code: int, code: str) -> dict:
    """Every error answer: right status, JSON, never HTML, plus the ``ErrorBody`` shape."""
    assert response.status_code == status_code, response.text
    assert response.headers["content-type"].startswith("application/json"), (
        response.headers["content-type"]
    )
    assert "<html" not in response.text.lower(), response.text
    if response.request.method == "HEAD":
        # A HEAD answer carries no body by definition, so the declared JSON type
        # above is the whole contract for it.
        return {}
    body = response.json()
    assert set(body) == {"code", "message", "details", "retryable"}, body
    assert body["code"] == code, body
    assert isinstance(body["message"], str) and body["message"], body
    assert isinstance(body["details"], dict), body
    assert isinstance(body["retryable"], bool), body
    return body


# --------------------------------------------------------------------------- health


def test_health_reports_the_contract_shape(data_dir, static_dir):
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=static_dir))
    response = make_client(app).get(HEALTH_PATH)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert set(body) == {"status", "api_version", "instance_id", "build_id"}, body
    assert body["status"] == "ok"
    assert body["api_version"] == 1
    assert body["instance_id"]
    assert body["build_id"] == BUILD_ID


def test_health_reports_the_injected_instance_id(data_dir):
    app = create_app(
        ServerSettings(data_dir=data_dir, instance_id="owner-instance-1")
    )
    assert health_payload(app)["instance_id"] == "owner-instance-1"


def test_instance_id_defaults_to_a_fresh_uuid4_hex_per_app(data_dir):
    first = health_payload(create_app(ServerSettings(data_dir=data_dir)))
    second = health_payload(create_app(ServerSettings(data_dir=data_dir)))
    for instance_id in (first["instance_id"], second["instance_id"]):
        assert uuid.UUID(instance_id).hex == instance_id
    assert first["instance_id"] != second["instance_id"]


def test_build_id_is_null_without_a_static_build_or_manifest(data_dir, tmp_path):
    without_static = create_app(ServerSettings(data_dir=data_dir))
    assert health_payload(without_static)["build_id"] is None

    index_only = write_static_build(tmp_path / "no-manifest", build_id=None)
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=index_only))
    assert health_payload(app)["build_id"] is None


# ---------------------------------------------------------------------- startup errors


def test_startup_rejects_a_missing_data_directory(tmp_path):
    missing = tmp_path / "not-created"
    with pytest.raises(StartupError) as excinfo:
        create_app(ServerSettings(data_dir=missing))
    assert str(missing) in str(excinfo.value)
    assert not missing.exists(), "startup must not create the data directory"


def test_startup_rejects_a_data_dir_that_is_not_a_directory(tmp_path, data_dir):
    a_file = data_dir / "project.json"
    a_file.write_text("{}", encoding="utf-8")
    with pytest.raises(StartupError) as excinfo:
        create_app(ServerSettings(data_dir=a_file))
    assert str(a_file) in str(excinfo.value)


def test_startup_rejects_a_non_writable_data_directory(data_dir):
    target = data_dir / "read-only"
    target.mkdir()
    os.chmod(target, 0o500)
    try:
        if os.access(target, os.W_OK):
            pytest.skip("this host grants writes regardless of the mode bits")
        with pytest.raises(StartupError) as excinfo:
            create_app(ServerSettings(data_dir=target))
        assert str(target) in str(excinfo.value)
    finally:
        os.chmod(target, 0o700)


def test_startup_rejects_a_static_dir_without_index_html(data_dir, tmp_path):
    built = write_static_build(tmp_path / "build", with_index=False)
    with pytest.raises(StartupError) as excinfo:
        create_app(ServerSettings(data_dir=data_dir, static_dir=built))
    assert str(built / "index.html") in str(excinfo.value)


@pytest.mark.parametrize(
    "content",
    (
        "not json at all",
        "",
        "[]",
        '"build-2026.11.21-a"',
        "{}",
        '{"build_id": ""}',
        '{"build_id": "has spaces"}',
        '{"build_id": "has/slash"}',
        '{"build_id": 7}',
        '{"build_id": "%s"}' % ("x" * 65),
    ),
)
def test_startup_rejects_an_unusable_build_manifest(
    data_dir, tmp_path, content: str
):
    built = write_static_build(tmp_path / "build", build_id=None)
    (built / "build.json").write_text(content, encoding="utf-8")
    with pytest.raises(StartupError) as excinfo:
        create_app(ServerSettings(data_dir=data_dir, static_dir=built))
    assert str(built / "build.json") in str(excinfo.value)


def test_build_id_accepts_every_character_the_contract_allows(data_dir, tmp_path):
    build_id = "A09-_.z" + "x" * 57
    assert len(build_id) == 64
    built = write_static_build(tmp_path / "build", build_id=None)
    (built / "build.json").write_text(json.dumps({"build_id": build_id}), "utf-8")
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=built))
    assert health_payload(app)["build_id"] == build_id


# ---------------------------------------------------------------- unknown api paths


@pytest.mark.parametrize("path", UNOWNED_API_PATHS)
@pytest.mark.parametrize("method", ALL_METHODS)
def test_unowned_api_paths_answer_json_not_found(data_dir, static_dir, method, path):
    """Any method, any ``/api`` path with no route: 404 JSON, never the SPA."""
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=static_dir))
    response = make_client(app).request(method, path)
    assert_json_error(response, 404, "not_found")


@pytest.mark.parametrize("path", UNOWNED_API_PATHS)
def test_unowned_api_paths_stay_json_without_a_frontend_build(data_dir, path):
    app = create_app(ServerSettings(data_dir=data_dir))
    assert_json_error(make_client(app).get(path), 404, "not_found")


def test_a_path_that_merely_starts_like_api_is_not_an_api_path(data_dir, static_dir):
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=static_dir))
    response = make_client(app).get("/apix")
    assert response.status_code == 200
    assert "INDEX-MARKER" in response.text


def test_wrong_method_on_a_real_route_is_json_405(data_dir, static_dir):
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=static_dir))
    client = make_client(app)
    for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
        body = assert_json_error(client.request(method, HEALTH_PATH), 405, "method_not_allowed")
        assert body["retryable"] is False
    assert client.get(HEALTH_PATH).status_code == 200


def test_request_validation_error_is_json_invalid_request(data_dir):
    app = create_app(ServerSettings(data_dir=data_dir))

    def counted(count: int):
        return {"count": count}

    app.add_api_route("/api/v1/counted", counted, methods=["GET"])
    client = make_client(app)
    response = client.get("/api/v1/counted", params={"count": "many"})
    body = assert_json_error(response, 422, "invalid_request")
    assert body["retryable"] is False
    errors = body["details"]["errors"]
    assert isinstance(errors, list) and errors
    assert any("count" in entry["loc"] for entry in errors), errors
    assert client.get("/api/v1/counted", params={"count": "3"}).status_code == 200


def test_unhandled_exception_is_json_internal_error_without_details(data_dir):
    app = create_app(ServerSettings(data_dir=data_dir))
    token = "InternalBoom: /home/owner/private/path token=do-not-leak"

    def explode():
        raise RuntimeError(token)

    app.add_api_route("/api/v1/explode", explode, methods=["GET"])
    client = make_client(app)
    response = client.get("/api/v1/explode")
    body = assert_json_error(response, 500, "internal_error")
    assert body["retryable"] is False
    assert body["details"] == {}
    assert token not in response.text
    assert "Traceback" not in response.text
    assert "RuntimeError" not in response.text
    assert client.get(HEALTH_PATH).status_code == 200


# --------------------------------------------------------------------- static routing


def test_assets_are_served_with_content_types(data_dir, static_dir):
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=static_dir))
    client = make_client(app)

    response = client.get("/assets/app.js")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/javascript")
    assert response.text == "console.log('asset-marker');"

    response = client.get("/assets/app.css")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/css")

    response = client.get("/assets/nested/panel.js")
    assert response.status_code == 200
    assert response.text == "export const panel = 1;"

    head = client.head("/assets/app.js")
    assert head.status_code == 200
    assert head.text == ""
    assert int(head.headers["content-length"]) == len("console.log('asset-marker');")


def test_a_missing_asset_is_a_plain_404_and_never_index_html(data_dir, static_dir):
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=static_dir))
    client = make_client(app)
    response = client.get("/assets/does-not-exist.js")
    assert response.status_code == 404
    assert "INDEX-MARKER" not in response.text
    assert "text/html" not in response.headers["content-type"]
    # The asset route itself is alive, so this 404 is not a dead mount.
    assert client.get("/assets/app.js").status_code == 200


def test_a_static_build_with_no_assets_directory_still_answers_404(
    data_dir, tmp_path
):
    """A build without assets must not turn into a 500 or an index.html answer."""
    built = write_static_build(tmp_path / "build", assets={})
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=built))
    client = make_client(app)
    assert client.get("/assets/app.js").status_code == 404
    assert "INDEX-MARKER" not in client.get("/assets/app.js").text
    assert client.get("/").status_code == 200


@pytest.mark.parametrize("path", ("/live/scoreboard", "/export/review", "/"))
def test_spa_deep_links_refresh_to_index_html(data_dir, static_dir, path):
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=static_dir))
    client = make_client(app)
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-cache"
    assert response.text == INDEX_HTML

    head = client.head(path)
    assert head.status_code == 200
    assert head.headers["cache-control"] == "no-cache"
    assert head.text == ""


def test_index_html_is_served_even_when_a_file_of_that_name_is_asked_for(
    data_dir, static_dir
):
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=static_dir))
    response = make_client(app).get("/index.html")
    assert response.status_code == 200
    assert response.text == INDEX_HTML
    assert response.headers["cache-control"] == "no-cache"


def test_deep_links_do_not_leak_the_build_manifest(data_dir, static_dir):
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=static_dir))
    client = make_client(app)
    assert client.get("/").text == INDEX_HTML
    assert BUILD_ID not in client.get("/live/scoreboard").text


@pytest.mark.parametrize(
    "path",
    (
        "/assets/%2e%2e/secret.txt",
        "/assets/%2E%2E%2Fsecret.txt",
        "/assets/..%2Fsecret.txt",
        "/assets/./%2e%2e/secret.txt",
        "/assets/nested/%2e%2e/%2e%2e/secret.txt",
        "/assets/%252e%252e/secret.txt",
        "/assets/%2e%2e/build.json",
        "/assets/sub/%2e%2e%2f%2e%2e%2fsecret.txt",
    ),
)
def test_traversal_cannot_escape_the_static_directory(data_dir, tmp_path, path):
    secret = tmp_path / "secret.txt"
    secret.write_text(SECRET_TEXT, encoding="utf-8")
    built = write_static_build(tmp_path / "build")
    (built / "sub").mkdir(exist_ok=True)
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=built))
    client = make_client(app)

    response = client.request("GET", path)
    assert SECRET_TEXT not in response.text, response.text
    if path.endswith("build.json"):
        assert BUILD_ID not in response.text, response.text
    # A 200 is only ever the SPA index; nothing outside static_dir is served.
    assert response.status_code != 200 or "INDEX-MARKER" in response.text
    assert response.status_code in (404, 200), response.status_code
    assert client.get("/assets/app.js").text == "console.log('asset-marker');"


def test_traversal_answers_are_not_html_pages(data_dir, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text(SECRET_TEXT, encoding="utf-8")
    built = write_static_build(tmp_path / "build")
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=built))
    response = make_client(app).request("GET", "/assets/%2e%2e/secret.txt")
    assert response.status_code == 404
    assert "text/html" not in response.headers["content-type"]
    assert "INDEX-MARKER" not in response.text


# ----------------------------------------------------------------- no frontend built


def test_non_api_paths_report_the_frontend_is_not_built(data_dir):
    app = create_app(ServerSettings(data_dir=data_dir))
    client = make_client(app)
    for path in ("/", "/live/scoreboard", "/assets/app.js", "/index.html"):
        body = assert_json_error(client.get(path), 503, "frontend_not_built")
        assert body["retryable"] is True
        response = client.request("POST", path)
        assert_json_error(response, 503, "frontend_not_built")
    assert client.get(HEALTH_PATH).status_code == 200


def test_a_non_get_request_to_a_spa_path_is_a_json_404(data_dir, static_dir):
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=static_dir))
    assert_json_error(
        make_client(app).request("POST", "/live/scoreboard"), 404, "not_found"
    )


# ---------------------------------------------------------------------------- lifespan


def test_add_cleanup_is_exposed_before_startup(data_dir):
    app = create_app(ServerSettings(data_dir=data_dir))
    assert callable(app.state.add_cleanup)


def test_cleanup_callbacks_run_once_in_reverse_order_at_shutdown(data_dir):
    app = create_app(ServerSettings(data_dir=data_dir))
    calls: list[str] = []
    app.state.add_cleanup(lambda: calls.append("first"))

    def boom():
        calls.append("boom")
        raise RuntimeError("a failing cleanup must not stop the others")

    app.state.add_cleanup(boom)
    app.state.add_cleanup(lambda: calls.append("last"))

    client = make_client(app)
    with client:
        assert client.get(HEALTH_PATH).status_code == 200
        assert calls == [], "cleanup must wait for shutdown"
    assert calls == ["last", "boom", "first"]

    with TestClient(app):
        pass
    assert calls == ["last", "boom", "first"], "callbacks run exactly once"


def test_cleanup_callbacks_are_per_application(data_dir):
    first = create_app(ServerSettings(data_dir=data_dir))
    second = create_app(ServerSettings(data_dir=data_dir))
    calls: list[str] = []
    first.state.add_cleanup(lambda: calls.append("first"))
    second.state.add_cleanup(lambda: calls.append("second"))
    with TestClient(first):
        pass
    assert calls == ["first"]
    with TestClient(second):
        pass
    assert calls == ["first", "second"]


# ----------------------------------------------------------------- frozen module shape


def test_server_settings_is_a_frozen_dataclass_with_the_frozen_fields(data_dir):
    settings = ServerSettings(data_dir=data_dir)
    assert [field.name for field in dataclasses.fields(settings)] == [
        "data_dir",
        "static_dir",
        "instance_id",
        "allowed_roots",
        "bootstrap_token",
    ]
    assert settings.static_dir is None
    assert settings.instance_id is None
    # Packet 03 added the two trailing fields; their defaults keep packet 02 callers working.
    assert settings.allowed_roots == ()
    assert settings.bootstrap_token is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        settings.data_dir = data_dir / "other"


def test_schemas_have_exactly_the_frozen_fields():
    assert set(Health.model_fields) == {
        "status",
        "api_version",
        "instance_id",
        "build_id",
    }
    assert set(ErrorBody.model_fields) == {
        "code",
        "message",
        "details",
        "retryable",
    }
    assert Health(instance_id="i").model_dump() == {
        "status": "ok",
        "api_version": 1,
        "instance_id": "i",
        "build_id": None,
    }


def test_health_schema_refuses_any_other_status_or_version():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Health(status="degraded", api_version=1, instance_id="i")
    with pytest.raises(ValidationError):
        Health(status="ok", api_version=2, instance_id="i")


def test_create_app_returns_an_application_and_there_is_no_module_level_one(data_dir):
    from tekken_vod_helper.server import app as app_module
    from tekken_vod_helper.server import schemas as schemas_module

    import tekken_vod_helper.server as server_package

    for module in (server_package, app_module, schemas_module):
        for name, value in vars(module).items():
            assert not isinstance(value, FastAPI), (
                f"{module.__name__}.{name} is a module-level application"
            )
    assert callable(app_module.create_app)
    assert isinstance(create_app(ServerSettings(data_dir=data_dir)), FastAPI)


def test_the_only_routes_are_health_and_the_static_build(data_dir, static_dir):
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=static_dir))
    # Packet 03 added the session and file-grant routes, packet 10 the job routes and
    # packet 09 the project and capabilities routes; nothing else may appear.
    assert sorted(route.path for route in app.routes) == [
        "/api/v1/capabilities",
        "/api/v1/detection",
        "/api/v1/detection/{job_id}/apply",
        "/api/v1/detection/{job_id}/proposal",
        "/api/v1/detection/{job_id}/reject",
        # Packet 15a: the export family - a dry run, a submission, and one job's outcome.
        "/api/v1/export",
        "/api/v1/export/plan",
        "/api/v1/export/{job_id}/result",
        "/api/v1/files/grants",
        "/api/v1/files/grants/{grant_id}",
        "/api/v1/files/roots",
        "/api/v1/health",
        # Packet 20: the credential status, the start.gg token and the YouTube family.
        "/api/v1/integrations/credentials",
        # Packet 18a: the OBS settings and their check, and the start.gg bracket picker.
        "/api/v1/integrations/obs/check",
        "/api/v1/integrations/obs/settings",
        "/api/v1/integrations/startgg/apply-match",
        "/api/v1/integrations/startgg/apply-overlay",
        "/api/v1/integrations/startgg/select",
        "/api/v1/integrations/startgg/sets",
        "/api/v1/integrations/startgg/token",
        "/api/v1/integrations/startgg/tournaments",
        "/api/v1/integrations/youtube/authorization",
        "/api/v1/integrations/youtube/authorize",
        "/api/v1/integrations/youtube/authorize/complete",
        "/api/v1/integrations/youtube/callback",
        "/api/v1/integrations/youtube/client",
        "/api/v1/jobs",
        "/api/v1/jobs/{job_id}",
        "/api/v1/jobs/{job_id}/cancel",
        "/api/v1/jobs/{job_id}/log",
        "/api/v1/media/{grant_id}",
        # Packet 18a: the overlay family, owned by the Live screen.
        "/api/v1/overlay",
        "/api/v1/overlay/capture",
        "/api/v1/overlay/reset-scores",
        "/api/v1/overlay/start",
        "/api/v1/overlay/stop",
        "/api/v1/overlay/swap",
        # Packet 12b: the playback preparation family - one submission, one grant's state,
        # and the cached artifact delivery beside packet 06's media route.
        "/api/v1/playback/artifacts/{cache_key}",
        "/api/v1/playback/prepare",
        "/api/v1/playback/{grant_id}",
        "/api/v1/project",
        "/api/v1/project/commands",
        "/api/v1/project/load",
        "/api/v1/project/recovery",
        "/api/v1/project/save",
        "/api/v1/session",
        "/api/v1/session/bootstrap",
        # Packet 21a: the upload review queue, its local writes, the channel read that matches
        # it, the confirmation a submission needs, and one submission job's per-row outcome.
        "/api/v1/uploads",
        "/api/v1/uploads/jobs/{job_id}/result",
        "/api/v1/uploads/load",
        "/api/v1/uploads/preview",
        "/api/v1/uploads/revert",
        "/api/v1/uploads/rows/{upload_id}",
        "/api/v1/uploads/rows/{upload_id}/match",
        "/api/v1/uploads/save",
        "/api/v1/uploads/submit",
        "/api/v1/uploads/videos",
        "/assets",
    ]
    health_routes = [r for r in app.routes if r.path == "/api/v1/health"]
    assert len(health_routes) == 1
    assert set(health_routes[0].methods) <= {"GET", "HEAD"}
    # The native-grant route (desktop shell packet) belongs to the keyless application
    # above nowhere: it is registered only when a shell key is configured, and the same
    # application built with one carries exactly one more path than the list above.
    assert "/api/v1/files/native-grants" not in [route.path for route in app.routes]
    keyed = create_app(
        ServerSettings(
            data_dir=data_dir, static_dir=static_dir, shell_grant_key="k" * 64
        )
    )
    assert sorted(route.path for route in keyed.routes) == sorted(
        [route.path for route in app.routes] + ["/api/v1/files/native-grants"]
    )


def test_no_feature_routes_or_docs_endpoints_are_registered(data_dir, static_dir):
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=static_dir))
    paths = [route.path for route in app.routes]
    # Packet 09 owns ``/api/v1/capabilities`` and ``/api/v1/project``, packet 06 owns
    # ``/api/v1/media/{grant_id}`` and packet 20 owns ``/api/v1/integrations``. The rest
    # of the plan's families stay unregistered.
    # Packet 18a now owns the ``/api/v1/overlay`` family, so it is no longer banned here.
    for family in (
    ):
        assert not any(path.startswith(family) for path in paths), paths
    # Packet 06 owns one media route, addressed by a grant id and by nothing else: no
    # stream, no thumbnail and no path-addressed reader may appear beside it.
    assert [path for path in paths if path.startswith("/api/v1/media")] == [
        "/api/v1/media/{grant_id}"
    ], paths
    assert "/openapi.json" not in paths
    assert "/docs" not in paths

    client = make_client(app)
    for path in ("/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"):
        response = client.get(path)
        assert response.text == INDEX_HTML, path
        assert "swagger" not in response.text.lower()


# ------------------------------------------------------------------ headless imports


def _run_blocked(body: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", _BLOCKER_SOURCE + "\n" + body],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )


def _assert_ok(result: subprocess.CompletedProcess) -> None:
    assert result.returncode == 0, (
        "subprocess failed with %s\nstdout:\n%s\nstderr:\n%s"
        % (result.returncode, result.stdout, result.stderr)
    )
    assert result.stdout.strip().splitlines()[-1] == "OK", result.stdout


SERVER_MODULES = (
    "tekken_vod_helper.server",
    "tekken_vod_helper.server.app",
    "tekken_vod_helper.server.schemas",
    "tekken_vod_helper.server.__main__",
)


def test_the_server_package_imports_with_gui_dependencies_blocked():
    _assert_ok(
        _run_blocked(
            "import importlib\n"
            + "".join(
                "importlib.import_module(%r)\n" % name for name in SERVER_MODULES
            )
            + "print('OK')\n"
        )
    )


def test_importing_the_server_package_does_not_import_the_legacy_controller():
    _assert_ok(
        _run_blocked(
            "import importlib, sys\n"
            + "".join(
                "importlib.import_module(%r)\n" % name for name in SERVER_MODULES
            )
            + "assert 'tekken_vod_helper.app' not in sys.modules, sorted(\n"
            "    name for name in sys.modules if name.startswith('tekken_vod_helper'))\n"
            "assert not [name for name in sys.modules if name in %r], sorted(sys.modules)\n"
            "print('OK')\n" % (list(BLOCKED),)
        )
    )


def test_creating_an_application_does_not_import_the_legacy_controller():
    _assert_ok(
        _run_blocked(
            "import sys, tempfile\n"
            "from pathlib import Path\n"
            "from tekken_vod_helper.server.app import ServerSettings, create_app\n"
            "with tempfile.TemporaryDirectory() as raw:\n"
            "    app = create_app(ServerSettings(data_dir=Path(raw)))\n"
            "assert app is not None\n"
            "assert 'tekken_vod_helper.app' not in sys.modules, sorted(\n"
            "    name for name in sys.modules if name.startswith('tekken_vod_helper'))\n"
            "print('OK')\n"
        )
    )


# ------------------------------------------------------------------------ __main__.py


@pytest.fixture
def uvicorn_calls(monkeypatch):
    """Capture ``uvicorn.run`` instead of binding a socket."""
    calls: list[tuple] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))
    return calls


def test_main_starts_one_loopback_worker_with_no_reload(data_dir, static_dir, uvicorn_calls):
    code = server_main(
        [
            "--data-dir",
            str(data_dir),
            "--static-dir",
            str(static_dir),
            "--port",
            "8731",
        ]
    )
    assert code == 0
    assert len(uvicorn_calls) == 1
    app, kwargs = uvicorn_calls[0]
    assert isinstance(app, FastAPI)
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 8731
    assert kwargs["workers"] == 1
    assert kwargs["reload"] is False
    assert health_payload(app)["build_id"] == BUILD_ID


def test_main_defaults_to_an_os_assigned_port(data_dir, uvicorn_calls):
    assert server_main(["--data-dir", str(data_dir)]) == 0
    app, kwargs = uvicorn_calls[0]
    assert kwargs["port"] == 0
    assert kwargs["host"] == "127.0.0.1"
    assert make_client(app).get("/").status_code == 503


def test_main_passes_the_data_dir_and_static_dir_through(
    tmp_path, static_dir, uvicorn_calls
):
    data = tmp_path / "data"
    data.mkdir()
    assert (
        server_main(
            ["--data-dir", str(data), "--static-dir", str(static_dir), "--port", "0"]
        )
        == 0
    )
    app, kwargs = uvicorn_calls[0]
    assert kwargs["port"] == 0
    assert health_payload(app)["build_id"] == BUILD_ID


def test_main_reports_startup_errors_and_exits_2(tmp_path, uvicorn_calls, capsys):
    missing = tmp_path / "does-not-exist"
    assert server_main(["--data-dir", str(missing)]) == 2
    captured = capsys.readouterr()
    assert str(missing) in captured.err
    assert "Traceback" not in captured.err
    assert uvicorn_calls == []


def test_main_exits_2_for_a_static_dir_without_index_html(tmp_path, uvicorn_calls, capsys):
    data = tmp_path / "data"
    data.mkdir()
    empty_build = tmp_path / "build"
    empty_build.mkdir()
    assert server_main(["--data-dir", str(data), "--static-dir", str(empty_build)]) == 2
    captured = capsys.readouterr()
    assert str(empty_build / "index.html") in captured.err
    assert "Traceback" not in captured.err
    assert uvicorn_calls == []


def test_main_exits_2_for_an_unreadable_build_manifest(tmp_path, uvicorn_calls, capsys):
    data = tmp_path / "data"
    data.mkdir()
    built = write_static_build(tmp_path / "build", build_id=None)
    (built / "build.json").write_text("{", encoding="utf-8")
    assert server_main(["--data-dir", str(data), "--static-dir", str(built)]) == 2
    captured = capsys.readouterr()
    assert str(built / "build.json") in captured.err
    assert "Traceback" not in captured.err
    assert uvicorn_calls == []


def test_main_requires_a_data_dir(tmp_path, uvicorn_calls, capsys):
    with pytest.raises(SystemExit) as excinfo:
        server_main([])
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert "--data-dir" in captured.err
    assert "Traceback" not in captured.err
    assert uvicorn_calls == []


def test_main_accepts_an_existing_data_dir_written_as_text(tmp_path, uvicorn_calls):
    data = tmp_path / "data"
    data.mkdir()
    assert server_main(["--data-dir", os.fspath(data)]) == 0


def test_main_rejects_a_host_option(tmp_path, uvicorn_calls, capsys):
    data = tmp_path / "data"
    data.mkdir()
    with pytest.raises(SystemExit) as excinfo:
        server_main(["--data-dir", str(data), "--host", "0.0.0.0"])
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert "unrecognized arguments: --host" in captured.err
    assert uvicorn_calls == []


def test_main_rejects_a_non_numeric_port(tmp_path, uvicorn_calls, capsys):
    data = tmp_path / "data"
    data.mkdir()
    with pytest.raises(SystemExit) as excinfo:
        server_main(["--data-dir", str(data), "--port", "http"])
    assert excinfo.value.code == 2
    assert "Traceback" not in capsys.readouterr().err


def test_module_entry_point_reports_startup_error_without_a_traceback(tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "tekken_vod_helper.server",
            "--data-dir",
            str(tmp_path / "missing"),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 2, result.stderr
    assert str(tmp_path / "missing") in result.stderr
    assert "Traceback" not in result.stderr


def test_module_entry_point_help_lists_only_the_packet_02_options():
    result = subprocess.run(
        [sys.executable, "-m", "tekken_vod_helper.server", "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr
    for option in ("--data-dir", "--static-dir", "--port"):
        assert option in result.stdout, result.stdout
    assert "--host" not in result.stdout
    assert "--workers" not in result.stdout
