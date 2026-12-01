"""Packet 04 — the real Vite build, routed by the packet 02 application factory.

``tests/server/test_boot.py`` proved the routing contract against a hand-written build.
This file proves the same contract against the build the frontend actually ships, because
a bundler is where a contract gets broken by accident: a base path that stops being
``/``, an icon the page loads from a CDN, a ``build.json`` whose id the server cannot
read, or an ``index.html`` that no longer names the element the app mounts into.

Every test asks for the build through :func:`build`: with no ``TVH_FRONTEND_DIST`` the
file skips, since the Python suite has to stay runnable on a host with no Node toolchain.
``TVH_REQUIRE_FRONTEND_BUILD=1`` turns that skip into a failure — it is how the owner's
check runs this file, and a skipped foundation test reads as an untouched contract. The
check is asked in each test rather than in a fixture so that the answer is a reported
failure of the test, not an error during its setup.
"""

import json
import os
import re
from pathlib import Path
from typing import NamedTuple

import pytest
from starlette.testclient import TestClient

from tekken_vod_helper.server.app import ServerSettings, create_app

DIST_ENV = "TVH_FRONTEND_DIST"
REQUIRE_ENV = "TVH_REQUIRE_FRONTEND_BUILD"

HEALTH_PATH = "/api/v1/health"
ICON_PATH = "/assets/kwtekken-icon-32.png"

#: The id shape ``app.py`` reads and the bundler is contracted to write.
BUILD_ID_PATTERN = re.compile(r"\A[A-Za-z0-9._-]{1,64}\Z")
SCRIPT_SRC = re.compile(r"""<script[^>]*\bsrc=["'](?P<src>[^"']+)["']""", re.I)
STYLESHEET_HREF = re.compile(
    r"""<link[^>]*\brel=["']stylesheet["'][^>]*\bhref=["'](?P<href>[^"']+)"""
    r"""|<link[^>]*\bhref=["'](?P<css>[^"']+\.css)["']""",
    re.I,
)
REMOTE_REF = re.compile(r"""(?:src|href)\s*=\s*["']?(?:https?:)?//""", re.I)
REMOTE_IMPORT = re.compile(r"""@import\s+url\(\s*["']?(?:https?:)?//""", re.I)

JAVASCRIPT_TYPES = ("text/javascript", "application/javascript", "application/ecmascript")


class MissingBuild(Exception):
    """Why there is no built frontend to route, in a sentence for the operator."""


class Serving(NamedTuple):
    """One application serving the real build, and the directory it points at."""

    client: TestClient
    dist: Path

    def index(self) -> str:
        return (self.dist / "index.html").read_text(encoding="utf-8")


def find_dist() -> Path:
    """The directory ``TVH_FRONTEND_DIST`` names, or a :class:`MissingBuild` about it."""
    raw = os.environ.get(DIST_ENV, "").strip()
    if not raw:
        raise MissingBuild(f"{DIST_ENV} is not set")
    dist = Path(raw).resolve()
    if not dist.is_dir():
        raise MissingBuild(f"{DIST_ENV}={dist} is not a directory")
    for name in ("index.html", "build.json"):
        if not (dist / name).is_file():
            raise MissingBuild(f"{DIST_ENV}={dist} has no {name}")
    return dist


def build(tmp_path: Path) -> Serving:
    """The built frontend behind a fresh application, or the skip/failure saying why not."""
    try:
        dist = find_dist()
    except MissingBuild as exc:
        if os.environ.get(REQUIRE_ENV) == "1":
            pytest.fail(f"{REQUIRE_ENV}=1 but {exc}")
        pytest.skip(f"{exc} (set {DIST_ENV} to a built frontend/dist)")

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    app = create_app(ServerSettings(data_dir=data_dir, static_dir=dist))
    return Serving(TestClient(app, base_url="http://127.0.0.1:8731"), dist)


def test_health_reports_the_builds_own_id(tmp_path: Path) -> None:
    """The two ways the id is known have to agree, or a launcher waits forever."""
    serving = build(tmp_path)
    manifest = json.loads((serving.dist / "build.json").read_text(encoding="utf-8"))
    build_id = manifest.get("build_id")
    assert isinstance(build_id, str) and BUILD_ID_PATTERN.match(build_id), manifest

    response = serving.client.get(HEALTH_PATH)
    assert response.status_code == 200, response.text
    assert response.json()["build_id"] == build_id


@pytest.mark.parametrize("path", ["/", "/editor"])
def test_the_built_page_is_served_for_the_app_and_its_deep_links(
    tmp_path: Path, path: str
) -> None:
    serving = build(tmp_path)
    response = serving.client.get(path)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/html")
    assert response.text == serving.index()
    assert 'id="root"' in response.text


def test_every_script_the_page_loads_is_a_served_javascript_asset(tmp_path: Path) -> None:
    """The server only mounts ``/assets``, so nothing the page needs may live elsewhere."""
    serving = build(tmp_path)
    sources = SCRIPT_SRC.findall(serving.index())
    assert sources, serving.index()
    for src in sources:
        assert src.startswith("/assets/"), src
        response = serving.client.get(src)
        assert response.status_code == 200, src
        assert response.headers["content-type"].split(";")[0] in JAVASCRIPT_TYPES, (
            src,
            response.headers["content-type"],
        )
        assert response.text


def test_the_tab_icon_travels_with_the_build(tmp_path: Path) -> None:
    serving = build(tmp_path)
    assert ICON_PATH in serving.index()
    response = serving.client.get(ICON_PATH)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/png")
    assert response.content.startswith(b"\x89PNG")


def test_an_unowned_api_path_still_answers_json_not_the_page(tmp_path: Path) -> None:
    """The SPA fallback must not swallow a missing route into a 200 of HTML."""
    serving = build(tmp_path)
    response = serving.client.get("/api/v1/no-such-thing")
    assert response.status_code == 404, response.text
    assert response.headers["content-type"].startswith("application/json")
    assert "<html" not in response.text.lower()
    assert json.loads(response.text) == {
        "code": "not_found",
        "message": "No route owns this path.",
        "details": {},
        "retryable": False,
    }


def test_the_page_loads_nothing_outside_the_build(tmp_path: Path) -> None:
    """No CDN and no web font: an offline machine has to be able to run this app."""
    serving = build(tmp_path)
    index = serving.index()
    assert not REMOTE_REF.search(index), index

    hrefs = [
        match.group("href") or match.group("css")
        for match in STYLESHEET_HREF.finditer(index)
    ]
    assert hrefs, index
    for href in hrefs:
        assert href.startswith("/assets/"), href
        response = serving.client.get(href)
        assert response.status_code == 200, href
        assert response.headers["content-type"].startswith("text/css"), href
        assert not REMOTE_IMPORT.search(response.text), href
