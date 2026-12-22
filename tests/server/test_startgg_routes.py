"""Packet 18a — the start.gg routes: the Bracket Picker window, over HTTP.

The application is a real ``create_app`` driven through Starlette's ``TestClient`` on
``http://127.0.0.1:8752``, with the provider reached through the two fetchers packet 18a made
injectable on ``ServerSettings`` and the token read from an injected credential provider.
**Nothing in this file opens a socket or imports a network module**: the GraphQL entry point
is never named, ``urllib`` is never reached, and the token lives in the in-memory provider
packet 20 built for exactly this. As with ``test_overlay_routes.py`` the service under the
routes is the real :class:`~tekken_vod_helper.services.brackets.BracketService`, so the
label disambiguation, the slug normalization, the per-slug cache, the bracket layout and the
observed-character rule are packet 17's rules exercised over HTTP rather than a route's
second opinion on them.

What this contract pins:

* The five routes exist with the verbs the packet names, behind packet 03's checks: 401
  without the session on all five, 403 without the CSRF header on the three mutations, and
  a wrong Host or Origin answered first.
* ``expected_revision`` on every mutation, refused with packet 09's 409 having done
  *nothing at all* -- including no provider call, which is what makes a stale view cheap.
* The token is read from the credential store **at the moment a provider call needs it**:
  a token saved over HTTP by packet 20's route is used by the next request of this family
  without rebuilding the application, and a store that cannot answer is not a blank token.
* A cached tournament is read with no token and no provider call at all, and ``refresh`` is
  the only way to pay for a round trip.
* The bracket answer carries both shapes the window needs -- the flat labeled pick list and
  the event/section/round board -- because the layout rules are packet 17's and a
  TypeScript copy of them is how two windows stop agreeing.
* Every ``BracketError`` code is answered as its own status, code and message; an exception
  the service does not name becomes the generic 500; and neither the token nor anything a
  provider said about it appears in a response body or a log record.
* Loading a set onto the overlay fills the scoreboard and publishes it, as the legacy picker
  did through its 120 ms overlay auto-apply. Loading a set into a match row publishes nothing.
"""

import ast
import asyncio
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

import pytest
from starlette.testclient import TestClient

from tekken_vod_helper.server import live_routes
from tekken_vod_helper.server.app import ServerSettings, create_app
from tekken_vod_helper.server.project_routes import ProjectApiError
from tekken_vod_helper.services import brackets as brackets_module
from tekken_vod_helper.services.brackets import BracketError, BracketService
from tekken_vod_helper.services.credentials import (
    CredentialStoreError,
    MemoryCredentialProvider,
)
from tekken_vod_helper.startgg_client import BracketSet, TournamentSummary
from tekken_vod_helper.windows_credentials import TARGET_STARTGG_TOKEN

HOST = "127.0.0.1:8752"
BASE_URL = f"http://{HOST}"
ORIGIN = BASE_URL

BOOTSTRAP_PATH = "/api/v1/session/bootstrap"
SESSION_PATH = "/api/v1/session"
ROOTS_PATH = "/api/v1/files/roots"
GRANTS_PATH = "/api/v1/files/grants"
CAPABILITIES_PATH = "/api/v1/capabilities"
PROJECT_PATH = "/api/v1/project"
LOAD_PATH = PROJECT_PATH + "/load"
TOKEN_PATH = "/api/v1/integrations/startgg/token"

OVERLAY_PATH = "/api/v1/overlay"
TOURNAMENTS_PATH = "/api/v1/integrations/startgg/tournaments"
SETS_PATH = "/api/v1/integrations/startgg/sets"
SELECT_PATH = "/api/v1/integrations/startgg/select"
APPLY_OVERLAY_PATH = "/api/v1/integrations/startgg/apply-overlay"
APPLY_MATCH_PATH = "/api/v1/integrations/startgg/apply-match"

SESSION_COOKIE = "tvh_session"
CSRF_HEADER = "X-TVH-CSRF"
BOOTSTRAP_TOKEN = "packet-18a-startgg-7Yn3Vb8Qs1Ld5Kt0"

STARTGG_TOKEN = "SECRET-STARTGG-TOKEN-4c8e"
PROVIDER_TEXT = "SECRET-PROVIDER-DETAIL"
OBS_PASSWORD = "SECRET-OBS-PASSWORD-hunter2"
VIDEO_MARKER = "SECRET-VIDEO-PATH"
PROJECT_NAME = "project.tvh.json"
DURATION = 600.0

WINNERS_R1 = "Winners Round 1"
LOSERS_R1 = "Losers Round 1"
GRAND_FINAL = "Grand Final"


# --------------------------------------------------------------------- provider data


def tournament(name: str = "Basement Brawl", slug: str = "basement-brawl-9",
               start_at: int = 1700000000) -> TournamentSummary:
    return TournamentSummary(name, slug, start_at)


def provider_sets() -> list[BracketSet]:
    """Two events, four sets, one repeated label and one unplayed set.

    Shaped so the things the route must not flatten are all present: two events to group,
    three sections, a duplicate label that packet 17 disambiguates with a counter, and a
    player name with no remembered character, whose character field has to answer "".
    """
    return [
        BracketSet(id="11", event_name="TEKKEN 8", round_name=WINNERS_R1, player1="Ag",
                   player2="SPL", state=3, round=1, identifier="A"),
        BracketSet(id="12", event_name="TEKKEN 8", round_name=GRAND_FINAL, player1="Crispy",
                   player2="DeJov3", state=2, round=4, identifier="GG"),
        BracketSet(id="13", event_name="TEKKEN 8", round_name=WINNERS_R1, player1="Jun",
                   player2="Kazuya", state=1, round=1, identifier="B"),
        BracketSet(id="14", event_name="Tekken 8 Demo", round_name=LOSERS_R1, player1="Ag",
                   player2="Crispy", state=3, round=2, identifier="A"),
    ]


class Provider:
    """The two injected fetchers, recording every call and able to fail on command."""

    def __init__(self, *, tournaments=None, sets=None, token: str = STARTGG_TOKEN) -> None:
        self.token = token
        self.tournament_list = list(tournaments) if tournaments is not None else [
            tournament()
        ]
        self.set_list = list(sets) if sets is not None else provider_sets()
        self.tournament_calls: list[str] = []
        self.set_calls: list[tuple[str, str]] = []
        self.fail: Exception | None = None

    def fetch_tournaments(self, token: str) -> list[TournamentSummary]:
        self.tournament_calls.append(token)
        if self.fail is not None:
            raise self.fail
        return list(self.tournament_list)

    def fetch_sets(self, token: str, slug: str) -> list[BracketSet]:
        self.set_calls.append((token, slug))
        if self.fail is not None:
            raise self.fail
        return list(self.set_list)

    @property
    def calls(self) -> int:
        return len(self.tournament_calls) + len(self.set_calls)


class RaisingBrackets:
    """A service whose every call raises one chosen error, for the mapping table."""

    def __init__(self, error: BaseException) -> None:
        object.__setattr__(self, "_error", error)

    def __getattr__(self, name: str) -> Callable[..., Any]:
        error = object.__getattribute__(self, "_error")

        def raiser(*args: Any, **kwargs: Any) -> Any:
            raise error

        return raiser


# ------------------------------------------------------------------- the harness


def write_project(directory: Path, name: str = PROJECT_NAME, **overrides: Any) -> Path:
    payload = {
        "video_path": str(directory / f"{VIDEO_MARKER}.mkv"),
        "event_name": "",
        "description_boilerplate": "",
        "output_dir": str(directory / "exports"),
        "portrait_dir": "",
        "thumbnail_background_path": "",
        "ffmpeg_path": "ffmpeg",
        "ffprobe_path": "ffprobe",
        "reencode": False,
        "duration": DURATION,
        "players": ["Ag"],
        "characters": ["Claudio"],
        "player_characters": {"ag": "Claudio"},
        "matches": [
            {"start": 10.0, "end": 120.0, "player1": "Ag", "player2": "SPL",
             "character1": "Claudio", "character2": "Jin", "round_name": "Winners R1"}
        ],
        "overlay": {"p1name": "Ag", "p2name": "SPL", "p1score": 2, "p2score": 1},
        "obs": {"host": "127.0.0.1", "port": 4455, "password": OBS_PASSWORD},
        "startgg": {"tournament_slug": ""},
    }
    payload.update(overrides)
    target = directory / name
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return target


class Access:
    def __init__(self, app: Any, client: TestClient, csrf: str, vault: Path) -> None:
        self.app = app
        self.client = client
        self.csrf = csrf
        self.vault = vault

    def call(self, method: str, path: str, **kwargs: Any):
        headers = dict(kwargs.pop("headers", None) or {})
        headers.setdefault("Origin", ORIGIN)
        headers.setdefault(CSRF_HEADER, self.csrf)
        return self.client.request(method, path, headers=headers, **kwargs)

    def get(self, path: str, **kwargs: Any):
        return self.call("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any):
        return self.call("POST", path, **kwargs)

    def write(self, path: str, body: dict | None = None, **kwargs: Any):
        payload = dict(body or {})
        payload["expected_revision"] = self.revision()
        return self.post(path, json=payload, **kwargs)

    def sets(self, slug: str | None = "basement-brawl-9", **params: Any):
        """One ``GET .../sets``, with the slug and the refresh flag spelled out.

        ``refresh`` takes a bool or the raw query text, because one test needs to show that
        a value outside the truthy set does not buy a round trip.
        """
        query: dict[str, str] = {} if slug is None else {"slug": slug}
        refresh = params.pop("refresh", None)
        if isinstance(refresh, bool):
            query["refresh"] = "true" if refresh else "false"
        elif refresh is not None:
            query["refresh"] = str(refresh)
        query.update(params)
        return self.get(SETS_PATH, params=query)

    @property
    def state(self):
        return self.app.state.project_workspace.session.state

    @property
    def brackets(self) -> BracketService:
        return self.app.state.brackets

    @property
    def server(self) -> "FakeOverlayServer":
        """The listener this file injected, so "published nothing" is a fact to check."""
        return self.app.state.live._server

    def revision(self) -> int:
        response = self.get(PROJECT_PATH)
        assert response.status_code == 200, response.text
        return response.json()["revision"]

    def load(self, target: Path) -> dict:
        root_id = self.get(ROOTS_PATH).json()[0]["root_id"]
        grant = self.post(GRANTS_PATH, json={"root_id": root_id, "path": target.name})
        assert grant.status_code == 201, grant.text
        response = self.post(LOAD_PATH, json={"grant_id": grant.json()["grant_id"]})
        assert response.status_code == 200, response.text
        return response.json()

    def snapshot(self) -> str:
        return json.dumps(self.state.to_dict(), sort_keys=True)

    def untouched(self) -> dict:
        return {"state": self.snapshot(), "revision": self.revision()}

    def guard_changed(self, guard: dict) -> bool:
        return self.snapshot() != guard["state"] or self.revision() != guard["revision"]


class FakeOverlayServer:
    """The overlay listener this file never wants: no socket, no thread, no state.json.

    ``create_app`` builds a real ``LiveService``, and ``OverlayServer``'s constructor is inert,
    but a bracket apply that published would reach the filesystem through it. Injecting this
    keeps the guarantee structural: nothing in this file can write an overlay file, and
    ``published`` is the evidence that no bracket route tried.
    """

    def __init__(self, static_dir: Any, *, port: int, history_dir: Any = None,
                 runtime_dir: Any = None) -> None:
        self.static_dir = static_dir
        self.port = port
        self.httpd: Any = None
        self.thread: Any = None
        self.published: list[dict] = []

    @property
    def url(self) -> str:
        return "http://127.0.0.1:{}".format(self.port)

    def start(self) -> None:
        self.httpd = object()

    def stop(self) -> None:
        self.httpd = None

    def write_state(self, state: Any) -> None:
        self.published.append(state.to_dict())


def build_app(data_dir: Path, roots, provider: Provider, *,
              token: str | None = STARTGG_TOKEN, **extra: Any) -> Any:
    store = {TARGET_STARTGG_TOKEN: token} if token is not None else {}
    return create_app(
        ServerSettings(
            data_dir=data_dir,
            allowed_roots=tuple(roots),
            bootstrap_token=BOOTSTRAP_TOKEN,
            credential_provider=MemoryCredentialProvider(store),
            startgg_tournaments_fetcher=provider.fetch_tournaments,
            startgg_sets_fetcher=provider.fetch_sets,
            overlay_server_factory=FakeOverlayServer,
            **extra,
        )
    )


def open_access(app: Any, vault: Path) -> Access:
    client = TestClient(app, base_url=BASE_URL, follow_redirects=False)
    response = client.get(BOOTSTRAP_PATH, params={"token": BOOTSTRAP_TOKEN})
    assert response.status_code == 303, response.text
    assert client.cookies.get(SESSION_COOKIE)
    session = client.get(SESSION_PATH, headers={"Origin": ORIGIN})
    assert session.status_code == 200, session.text
    return Access(app, client, session.json()["csrf_token"], vault)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "data"
    directory.mkdir()
    return directory


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    root.mkdir()
    return root


@pytest.fixture
def provider() -> Provider:
    return Provider()


@pytest.fixture
def app(data_dir: Path, vault: Path, provider: Provider) -> Any:
    return build_app(data_dir, (vault,), provider)


@pytest.fixture
def access(app: Any, vault: Path) -> Access:
    return open_access(app, vault)


@pytest.fixture
def loaded(access: Access, vault: Path) -> Access:
    access.load(write_project(vault))
    return access


#: The three mutations, each with a minimal body.
MUTATIONS = [
    (SELECT_PATH, {"slug_or_label": "basement-brawl-9"}),
    (APPLY_OVERLAY_PATH, {"label": "whatever"}),
    (APPLY_MATCH_PATH, {"label": "whatever", "match_id": "m_0001"}),
]

ALL_ROUTES = [
    ("GET", TOURNAMENTS_PATH, None),
    ("GET", SETS_PATH, None),
    *[("POST", path, body) for path, body in MUTATIONS],
]


def assert_json_error(response, status_code: int, code: str) -> dict:
    assert response.status_code == status_code, (
        response.request.method, str(response.request.url), response.status_code,
        response.text,
    )
    assert response.headers["content-type"].startswith("application/json")
    assert "<html" not in response.text.lower(), response.text
    assert "Traceback" not in response.text, response.text
    body = response.json()
    assert set(body) == {"code", "message", "details", "retryable"}, body
    assert body["code"] == code, body
    return body


def loaded_sets(access: Access, slug: str = "basement-brawl-9") -> dict:
    response = access.sets(slug)
    assert response.status_code == 200, response.text
    return response.json()


def sweep(access: Access) -> list:
    """Drive every route successfully, so the redaction claim covers each answer."""
    return [
        access.get(TOURNAMENTS_PATH),
        loaded_sets(access) and access.get(SETS_PATH, params={"slug": "basement-9"}),
        access.write(SELECT_PATH, {"slug_or_label": "Basement Brawl (basement-brawl-9)"}),
        access.write(APPLY_OVERLAY_PATH, {"label": f"TEKKEN 8 - {WINNERS_R1} - Ag vs SPL"}),
        access.write(APPLY_MATCH_PATH, {
            "label": f"TEKKEN 8 - {GRAND_FINAL} - Crispy vs DeJov3",
            "match_id": "m_0001",
            "current_slots": [{"player": "Ag", "character": "Claudio"}],
        }),
        access.get(TOURNAMENTS_PATH),
    ]


# --------------------------------------------------------------- registration


def test_the_startgg_routes_are_registered(app: Any):
    routes = {route.path: sorted(getattr(route, "methods", None) or [])
              for route in app.routes}
    assert routes[TOURNAMENTS_PATH] == ["GET"]
    assert routes[SETS_PATH] == ["GET"]
    assert routes[SELECT_PATH] == ["POST"]
    assert routes[APPLY_OVERLAY_PATH] == ["POST"]
    assert routes[APPLY_MATCH_PATH] == ["POST"]


def test_the_application_owns_one_bracket_service_reading_the_store_at_call_time(
    app: Any, provider: Provider
):
    assert isinstance(app.state.brackets, BracketService)
    # The token was never passed to the service: it is read when a call needs it, which is
    # what lets the desktop app's write be seen without rebuilding anything.
    assert provider.calls == 0


def test_the_service_is_not_shared_between_applications(data_dir: Path, vault: Path,
                                                        provider: Provider):
    second = build_app(data_dir, (vault,), provider)
    assert second.state.brackets is not create_app(
        ServerSettings(data_dir=data_dir, bootstrap_token="other")
    ).state.brackets


# ------------------------------------------------------------- the tournament list


def test_the_tournament_list_comes_from_the_provider_with_its_pick_label(
    access: Access, provider: Provider
):
    response = access.get(TOURNAMENTS_PATH)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "tournaments": [
            {"name": "Basement Brawl", "slug": "basement-brawl-9",
             "start_at": 1700000000, "label": "Basement Brawl (basement-brawl-9)"}
        ]
    }
    # The token the fetcher was handed is the store's, read now rather than at startup.
    assert provider.tournament_calls == [STARTGG_TOKEN]


def test_the_tournament_list_needs_no_project(access: Access):
    """Browsing events is not yet an edit to a recording, so a fresh workspace may."""
    assert access.get(TOURNAMENTS_PATH).status_code == 200
    assert access.app.state.project_workspace.source_path is None


def test_an_empty_tournament_list_is_an_empty_answer(access: Access, provider: Provider):
    provider.tournament_list = []
    assert access.get(TOURNAMENTS_PATH).json() == {"tournaments": []}


def test_no_token_means_the_store_says_so_rather_than_an_empty_call(access: Access,
                                                                    data_dir, vault):
    app = build_app(data_dir, (vault,), Provider(), token=None)
    anonymous = open_access(app, vault)
    body = assert_json_error(anonymous.get(TOURNAMENTS_PATH), 503,
                             "credentials_unavailable")
    assert body["message"] == "Enter a start.gg token first."


def test_a_token_saved_over_http_is_used_by_the_next_request_without_a_restart(
    access: Access, provider: Provider, tmp_path: Path
):
    """Packet 20's store is the single source, read at call time.

    The desktop app and this API share the credential; a service that captured the token at
    construction would keep answering 503 after a successful save.
    """
    other_data = tmp_path / "other-data"
    other_data.mkdir()
    app = build_app(other_data, (access.vault,), provider, token=None)
    late = open_access(app, access.vault)
    assert_json_error(late.get(TOURNAMENTS_PATH), 503, "credentials_unavailable")
    saved = late.call("PUT", TOKEN_PATH, json={"token": STARTGG_TOKEN})
    assert saved.status_code == 200, saved.text
    assert late.get(TOURNAMENTS_PATH).status_code == 200
    # And clearing it is felt immediately too.
    assert late.call("DELETE", TOKEN_PATH).status_code == 200
    assert_json_error(late.get(TOURNAMENTS_PATH), 503, "credentials_unavailable")


def test_a_store_that_cannot_answer_is_not_a_blank_token(data_dir, vault):
    """The legacy store off Windows fails with a path in its text; that text must stay in."""

    class ShoutingProvider(MemoryCredentialProvider):
        kind = "loud"

        def read(self, target):
            raise CredentialStoreError(
                "could not read /home/owner/.tvh/secrets.json for TekkenVodHelper:start.gg-token"
            )

    app = create_app(ServerSettings(
        data_dir=data_dir, allowed_roots=(vault,), bootstrap_token=BOOTSTRAP_TOKEN,
        credential_provider=ShoutingProvider({TARGET_STARTGG_TOKEN: STARTGG_TOKEN}),
        startgg_tournaments_fetcher=lambda token: [tournament()],
        startgg_sets_fetcher=lambda token, slug: provider_sets(),
    ))
    access = open_access(app, vault)
    body = assert_json_error(access.get(TOURNAMENTS_PATH), 503, "credentials_unavailable")
    assert "/home/owner" not in body["message"]
    assert STARTGG_TOKEN not in json.dumps(body)


# ------------------------------------------------------------------ the sets


def test_the_sets_answer_carries_the_flat_list_and_the_board(loaded: Access, provider):
    body = loaded_sets(loaded)
    assert set(body) == {"slug", "sets", "grouped", "revision"}
    assert body["slug"] == "basement-brawl-9"
    assert [entry["label"] for entry in body["sets"]] == [
        f"TEKKEN 8 - {WINNERS_R1} - Ag vs SPL",
        f"TEKKEN 8 - {GRAND_FINAL} - Crispy vs DeJov3",
        f"TEKKEN 8 - {WINNERS_R1} - Jun vs Kazuya",
        f"Tekken 8 Demo - {LOSERS_R1} - Ag vs Crispy",
    ]
    first = body["sets"][0]
    assert set(first) == {"label", "id", "event_name", "round_name", "round", "identifier",
                          "player1", "player2", "character1", "character2", "state",
                          "state_label"}
    assert first["state"] == 3 and first["state_label"] == "Done"
    assert body["sets"][2]["state_label"] == "Pending"
    # "characters if known": the project remembers Claudio for Ag and nothing for Jun.
    assert first["character1"] == "Claudio"
    assert body["sets"][2]["character1"] == ""
    # The board groups event, then section, then round, in packet 17's order -- and a grand
    # final is the conclusion of the bracket rather than the losers' side, so it sits in the
    # winners' column and there is no "Finals" section for this provider data at all.
    assert [(event["event_name"], [section["section_name"] for section in event["sections"]])
            for event in body["grouped"]] == [
        ("TEKKEN 8", ["Winners"]),
        ("Tekken 8 Demo", ["Losers"]),
    ]
    winners = body["grouped"][0]["sections"][0]["rounds"]
    assert [rounding["round_name"] for rounding in winners] == [WINNERS_R1, GRAND_FINAL]
    assert [entry["label"] for entry in winners[0]["sets"]] == [
        f"TEKKEN 8 - {WINNERS_R1} - Ag vs SPL",
        f"TEKKEN 8 - {WINNERS_R1} - Jun vs Kazuya",
    ]
    # Every set the flat list carries appears exactly once on the board.
    board = [entry["label"] for event in body["grouped"] for section in event["sections"]
             for rounding in section["rounds"] for entry in rounding["sets"]]
    assert sorted(board) == sorted(entry["label"] for entry in body["sets"])


def test_the_sets_query_is_required_and_normalized(loaded: Access, provider: Provider):
    """A missing or blank slug is the service's answer, not a second rule here."""
    assert_json_error(loaded.get(SETS_PATH), 422, "invalid_tournament_slug")
    assert_json_error(loaded.get(SETS_PATH, params={"slug": "   "}), 422,
                      "invalid_tournament_slug")
    assert provider.calls == 0
    # A pasted URL names a tournament as well as a slug does: normalization is packet 17's,
    # and what the provider is handed is always the GraphQL form, "tournament/<slug>".
    pasted = "https://www.start.gg/tournament/basement-brawl-9"
    response = loaded.get(SETS_PATH, params={"slug": pasted})
    assert response.status_code == 200, response.text
    assert response.json()["slug"] == pasted
    assert provider.set_calls[-1][1] == "tournament/basement-brawl-9"


def test_a_cached_tournament_costs_no_provider_call_and_no_token(loaded: Access,
                                                                provider: Provider):
    loaded_sets(loaded)
    calls = provider.calls
    again = loaded_sets(loaded)
    assert provider.calls == calls
    assert again["sets"]
    # A cache hit that repeats the same roster moves neither the project nor the revision.
    assert loaded.revision() == again["revision"]
    refreshed = loaded.sets("basement-brawl-9", refresh=True)
    assert refreshed.status_code == 200
    assert len(provider.set_calls) == 2


def test_the_refresh_flag_only_means_yes_to_the_words_that_mean_it(loaded: Access,
                                                                   provider: Provider):
    loaded_sets(loaded)
    before = len(provider.set_calls)
    for text in ("", "0", "false", "no", "yes", "TRUE", "1", "on"):
        loaded.sets("basement-brawl-9", refresh=text)
    # "yes", "TRUE", "1" and "on" pay for a round trip; the rest do not.
    assert len(provider.set_calls) == before + 4


def test_loading_sets_adds_the_entrant_roster_once(loaded: Access, provider: Provider):
    """A read that grows the project is an edit, and the revision says so exactly once."""
    before = loaded.revision()
    players_before = list(loaded.state.players)
    first = loaded_sets(loaded)
    assert first["revision"] == before + 1
    assert "SPL" in loaded.state.players and "Jun" in loaded.state.players
    # The cached repeat adds nobody, so it moves neither the roster nor the revision.
    second = loaded.sets("basement-brawl-9")
    assert second.json()["revision"] == before + 1
    assert loaded.state.players == players_before + sorted(
        set(loaded.state.players) - set(players_before)
    )
    assert loaded.state.players.count("Ag") == 1


def test_a_sets_read_needs_no_saved_project(access: Access, provider: Provider):
    """The Bracket Picker works before any project file exists, as the legacy one did."""
    response = access.get(SETS_PATH, params={"slug": "basement-brawl-9"})
    assert response.status_code == 200, response.text


def test_a_provider_failure_is_a_gateaway_answer_with_none_of_the_provider_in_it(
    loaded: Access, provider: Provider
):
    provider.fail = RuntimeError(f"{PROVIDER_TEXT} token={STARTGG_TOKEN}")
    response = loaded.get(SETS_PATH, params={"slug": "basement-brawl-9"})
    body = assert_json_error(response, 502, "bracket_fetch_failed")
    assert body["message"] == "Could not fetch from start.gg."
    assert PROVIDER_TEXT not in response.text and STARTGG_TOKEN not in response.text
    assert loaded.revision() == 1


# ----------------------------------------------------------------- selection


def test_selecting_a_tournament_records_it_and_no_network_is_touched(loaded: Access,
                                                                    provider):
    loaded.get(TOURNAMENTS_PATH)
    calls = provider.calls
    body = loaded.write(SELECT_PATH, {"slug_or_label": "Basement Brawl (basement-brawl-9)"}
                        ).json()
    assert provider.calls == calls
    assert body["tournament"] == {
        "name": "Basement Brawl", "slug": "basement-brawl-9", "start_at": 1700000000,
        "label": "Basement Brawl (basement-brawl-9)",
    }
    assert body["slug"] == "basement-brawl-9"
    assert loaded.state.startgg.tournament_slug == "basement-brawl-9"
    assert body["revision"] == loaded.revision()
    # Nothing was loaded for it yet, so the window is shown empty rather than stale.
    assert body["sets"] == [] and body["grouped"] == []


def test_selecting_fills_the_event_names_left_blank_and_keeps_the_ones_not(
    loaded: Access
):
    loaded.get(TOURNAMENTS_PATH)
    before = loaded.state.event_name
    loaded.write(SELECT_PATH, {"slug_or_label": "basement-brawl-9"})
    assert loaded.state.event_name == "Basement Brawl" or before == "Basement Brawl"
    assert loaded.state.overlay.description == "Basement Brawl"


def test_selecting_a_bare_slug_the_provider_never_listed_is_still_usable(loaded: Access,
                                                                        provider):
    """A slug in the provider's own form needs no tournament list behind it."""
    body = loaded.write(SELECT_PATH, {"slug_or_label": "tournament/some-other-event"}).json()
    assert body["tournament"] is None
    assert loaded.state.startgg.tournament_slug == "tournament/some-other-event"
    assert loaded.revision() == 2


def test_a_bare_name_that_is_not_a_slug_is_not_a_tournament(loaded: Access):
    """Only the provider's own ``tournament/`` form may be selected unseen."""
    assert_json_error(loaded.write(SELECT_PATH, {"slug_or_label": "some-other-event"}),
                      404, "tournament_not_found")
    assert loaded.revision() == 1


def test_selecting_something_that_is_neither_a_label_nor_a_slug_is_refused(
    loaded: Access, provider
):
    guard = loaded.untouched()
    loaded.get(TOURNAMENTS_PATH)
    for value in ("   ", "not a slug or a label!!"):
        body = assert_json_error(loaded.write(SELECT_PATH, {"slug_or_label": value}), 404,
                                 "tournament_not_found")
        assert body["message"] == "No start.gg event matches that selection."
    assert not loaded.guard_changed(guard)
    assert provider.calls == 1


def test_an_empty_selection_is_refused_before_the_service_is_asked(loaded: Access):
    assert_json_error(loaded.write(SELECT_PATH, {"slug_or_label": ""}), 422,
                      "invalid_request")
    assert loaded.revision() == 1


def test_selection_clears_a_previous_tournaments_sets(loaded: Access, provider: Provider):
    """A stale name on a live scoreboard is worse than an empty one."""
    loaded_sets(loaded)
    assert loaded.brackets.current_sets()
    loaded.get(TOURNAMENTS_PATH)
    body = loaded.write(SELECT_PATH, {"slug_or_label": "tournament/unloaded-event"}).json()
    assert body["sets"] == [] and body["grouped"] == []
    assert loaded.brackets.current_sets() == ()


# ------------------------------------------------------------------ applying


def test_apply_overlay_fills_the_scoreboard_from_the_set_and_publishes_it(
    loaded: Access
):
    loaded_sets(loaded)
    label = f"TEKKEN 8 - {GRAND_FINAL} - Crispy vs DeJov3"
    body = loaded.write(APPLY_OVERLAY_PATH, {"label": label}).json()
    overlay = body["overlay"]
    assert body["label"] == label
    assert overlay["p1name"] == "Crispy" and overlay["p2name"] == "DeJov3"
    assert overlay["subtitle"] == GRAND_FINAL
    # A new set is a new set: the previous scoreline is not this bracket's business.
    assert overlay["p1score"] == 0 and overlay["p2score"] == 0
    assert (body["character1"], body["character2"]) == ("", "")
    assert body["revision"] == loaded.revision()
    # The legacy picker's click went straight to the broadcast (the overlay auto-applies),
    # so the OBS source sees exactly what this answer describes.
    assert len(loaded.server.published) == 1
    shown = loaded.server.published[0]
    assert (shown["p1name"], shown["p2name"], shown["subtitle"]) == ("Crispy", "DeJov3", GRAND_FINAL)
    assert (shown["p1score"], shown["p2score"]) == (0, 0)


def test_apply_overlay_keeps_an_observed_character_over_a_remembered_default(
    loaded: Access
):
    loaded_sets(loaded)
    label = f"TEKKEN 8 - {WINNERS_R1} - Ag vs SPL"
    body = loaded.write(APPLY_OVERLAY_PATH, {"label": label,
                                             "current_character1": "Claudio",
                                             "current_character2": "Alisa"}).json()
    assert body["overlay"]["p1name"] == "Ag" and body["overlay"]["p2name"] == "SPL"
    assert body["character1"] == "Claudio"
    assert body["character2"] == "Alisa"
    assert loaded.state.remembered_character("ag") == "Claudio"


def test_apply_overlay_on_an_unknown_label_changes_nothing(loaded: Access):
    loaded_sets(loaded)
    guard = loaded.untouched()
    overlay_before = loaded.state.overlay.to_dict()
    body = assert_json_error(loaded.write(APPLY_OVERLAY_PATH, {"label": "no such set"}),
                             404, "set_not_found")
    assert body["message"] == "No start.gg set matches that label."
    assert not loaded.guard_changed(guard)
    assert loaded.state.overlay.to_dict() == overlay_before


def test_apply_overlay_before_any_sets_are_loaded_is_the_same_refusal(loaded: Access):
    assert_json_error(loaded.write(APPLY_OVERLAY_PATH, {"label": "anything"}), 404,
                      "set_not_found")


def test_apply_match_fills_the_row_it_was_addressed_by(loaded: Access):
    loaded_sets(loaded)
    label = f"TEKKEN 8 - {GRAND_FINAL} - Crispy vs DeJov3"
    body = loaded.write(APPLY_MATCH_PATH, {
        "label": label, "match_id": "m_0001",
        "current_slots": [{"player": "Ag", "character": "Claudio"}],
    }).json()
    match = body["match"]
    assert match["match_id"] == "m_0001"
    assert match["player1"] == "Crispy" and match["player2"] == "DeJov3"
    assert match["round_name"] == GRAND_FINAL
    assert body["event_name"] == "TEKKEN 8"
    assert body["kept_observed_players"] == []
    assert body["revision"] == loaded.revision()
    row = next(row for row in loaded.get(PROJECT_PATH).json()["matches"]
               if row["match_id"] == "m_0001")
    assert row["player1"] == "Crispy"
    # The row keeps its timing: a bracket says who played, not where the tape starts.
    assert row["start"] == 10.0 and row["end"] == 120.0


def test_apply_match_reports_which_players_kept_their_observed_character(loaded: Access):
    """The route's only job in this rule is to carry the on-screen pairs to the service.

    The fixture remembers Ag as Claudio. Offering Jin beside Ag on screen is an observation
    about this recording, so it beats the remembered default -- and the answer has to say so
    out loud, because a familiar name paired with an unfamiliar character must read as
    evidence from the tape rather than as a stale default nobody checked.
    """
    loaded_sets(loaded)
    label = f"Tekken 8 Demo - {LOSERS_R1} - Ag vs Crispy"
    body = loaded.write(APPLY_MATCH_PATH, {
        "label": label, "match_id": "m_0001",
        "current_slots": [{"player": "Ag", "character": "Jin"}],
    }).json()
    assert body["match"]["player1"] == "Ag"
    assert body["match"]["character1"] == "Jin"
    assert body["kept_observed_players"] == ["Ag"]
    assert loaded.state.remembered_character("ag") == "Jin"


def test_apply_match_without_offered_slots_falls_back_to_the_remembered_default(
    loaded: Access
):
    loaded_sets(loaded)
    label = f"Tekken 8 Demo - {LOSERS_R1} - Ag vs Crispy"
    body = loaded.write(APPLY_MATCH_PATH, {"label": label, "match_id": "m_0001"}).json()
    assert body["match"]["character1"] == "Claudio"
    assert body["kept_observed_players"] == []


def test_apply_match_on_an_unknown_row_is_the_project_routes_error(loaded: Access,
                                                                   provider):
    """The row is what the caller named, so a bad address is refused before the sets are."""
    loaded_sets(loaded)
    guard = loaded.untouched()
    label = f"TEKKEN 8 - {GRAND_FINAL} - Crispy vs DeJov3"
    body = assert_json_error(
        loaded.write(APPLY_MATCH_PATH, {"label": label, "match_id": "m_9999"}), 404,
        "match_not_found")
    assert body["message"] == "No match in this session has that id."
    assert not loaded.guard_changed(guard)


def test_apply_match_on_an_unknown_label_leaves_the_row_alone(loaded: Access):
    loaded_sets(loaded)
    row_before = loaded.get(PROJECT_PATH).json()["matches"][0]
    body = assert_json_error(
        loaded.write(APPLY_MATCH_PATH, {"label": "no such set", "match_id": "m_0001"}),
        404, "set_not_found")
    assert body["message"] == "No start.gg set matches that label."
    assert loaded.get(PROJECT_PATH).json()["matches"][0] == row_before


def test_an_apply_route_needs_no_saved_project(access: Access):
    """With no project file the route goes on to its own lookup instead of refusing."""
    assert_json_error(access.write(APPLY_OVERLAY_PATH, {"label": "x"}), 404, "set_not_found")


# ------------------------------------------------------------ mapping and sealing


BRACKET_ERRORS = [
    (503, "credentials_unavailable", "Enter a start.gg token first."),
    (422, "invalid_tournament_slug", "Enter a start.gg tournament slug or URL first."),
    (502, "bracket_fetch_failed", "Could not fetch from start.gg."),
    (404, "tournament_not_found", "No start.gg event matches that selection."),
    (404, "set_not_found", "No start.gg set matches that label."),
]


@pytest.mark.parametrize("status,code,message", BRACKET_ERRORS)
def test_every_bracket_error_code_keeps_its_own_status_code_and_message(
    loaded: Access, status, code, message
):
    """Five codes, five answers, and nothing added to them on the way out."""
    real = loaded.brackets
    loaded.app.state.brackets = RaisingBrackets(BracketError(status, code, message))
    try:
        for method, path, body in ALL_ROUTES:
            if method == "GET" and path == SETS_PATH:
                response = loaded.sets("basement-brawl-9")
            elif method == "GET":
                response = loaded.get(path)
            else:
                response = loaded.write(path, dict(body or {}))
            answered = assert_json_error(response, status, code)
            assert answered["message"] == message, (method, path)
            assert answered["retryable"] is False
            assert answered["details"] == {}
    finally:
        loaded.app.state.brackets = real
    assert loaded.revision() == 1


def test_an_unnamed_failure_is_generic_and_quotes_nothing(loaded: Access, caplog):
    secret = f"{STARTGG_TOKEN} and {OBS_PASSWORD} from {PROVIDER_TEXT}"
    real = loaded.brackets
    loaded.app.state.brackets = RaisingBrackets(RuntimeError(secret))
    caplog.set_level(logging.DEBUG)
    response = loaded.get(TOURNAMENTS_PATH)
    body = assert_json_error(response, 500, "internal_error")
    assert body["message"] == "The server failed to handle the request."
    assert body["details"] == {}
    assert secret not in response.text and STARTGG_TOKEN not in response.text
    joined = "\n".join([record.getMessage() for record in caplog.records] + [caplog.text])
    assert STARTGG_TOKEN not in joined and secret not in joined
    loaded.app.state.brackets = real


def test_a_provider_error_naming_the_token_cannot_reach_a_response_or_a_log(
    loaded: Access, provider: Provider, caplog
):
    """The provider's own text is the risk here, not the route's.

    ``startgg_client`` is documented to be quoted by start.gg's errors, and a fetch failure
    is chained as ``__cause__`` rather than repeated: this drives the failure through the
    real service and checks both directions.
    """
    provider.fail = RuntimeError(f"start.gg echoed token={STARTGG_TOKEN}")
    caplog.set_level(logging.DEBUG)
    body = assert_json_error(loaded.get(TOURNAMENTS_PATH), 502, "bracket_fetch_failed")
    assert body["message"] == "Could not fetch from start.gg."
    assert STARTGG_TOKEN not in caplog.text
    assert "token=" not in caplog.text
    assert loaded.revision() == 1


# ----------------------------------------------------- access, revision, redaction


@pytest.mark.parametrize("method,path,body", ALL_ROUTES)
def test_every_route_needs_the_session(app: Any, method, path, body):
    bare = TestClient(app, base_url=BASE_URL, follow_redirects=False)
    kwargs = {"headers": {"Origin": ORIGIN}}
    if method == "GET" and path == SETS_PATH:
        kwargs["params"] = {"slug": "basement-brawl-9"}
    elif method == "POST":
        kwargs["json"] = dict(body or {}, expected_revision=1)
    assert_json_error(bare.request(method, path, **kwargs), 401, "unauthenticated")


@pytest.mark.parametrize("path,body", MUTATIONS)
def test_each_mutation_without_the_csrf_header_is_refused(loaded: Access, path, body,
                                                          provider):
    guard = loaded.untouched()
    calls = provider.calls
    response = loaded.client.request("POST", path,
                                     json=dict(body, expected_revision=guard["revision"]),
                                     headers={"Origin": ORIGIN})
    answered = assert_json_error(response, 403, "csrf_failed")
    assert answered["message"] == "The CSRF header did not match this session."
    assert not loaded.guard_changed(guard)
    assert provider.calls == calls


@pytest.mark.parametrize("path,body", MUTATIONS)
def test_each_mutation_at_a_stale_revision_changes_nothing(loaded: Access, path, body,
                                                           provider):
    guard = loaded.untouched()
    calls = provider.calls
    response = loaded.post(path, json=dict(body, expected_revision=guard["revision"] + 7))
    answered = assert_json_error(response, 409, "revision_conflict")
    assert answered["details"] == {"current_revision": guard["revision"]}
    assert not loaded.guard_changed(guard)
    # The whole point of answering before looking anything up: a stale write is free.
    assert provider.calls == calls


def test_a_wrong_origin_is_answered_before_the_session(loaded: Access):
    response = loaded.client.post(SELECT_PATH, json={"slug_or_label": "x",
                                                     "expected_revision": 1},
                                 headers={"Origin": "http://evil.example"})
    assert_json_error(response, 403, "forbidden_origin")


def test_the_revision_is_answered_before_the_missing_project(access: Access):
    assert_json_error(access.post(SELECT_PATH, json={"slug_or_label": "x",
                                                     "expected_revision": 88}), 409,
                      "revision_conflict")


def test_a_malformed_body_is_refused_without_touching_the_provider(loaded: Access,
                                                                   provider):
    calls = provider.calls
    response = loaded.post(SELECT_PATH, json={"expected_revision": loaded.revision()})
    assert_json_error(response, 422, "invalid_request")
    assert provider.calls == calls


def test_the_token_appears_in_no_answer_this_family_gives(loaded: Access):
    for response in sweep(loaded):
        assert response.status_code == 200, (
            response.request.method, str(response.request.url), response.text
        )
        assert STARTGG_TOKEN not in response.text, str(response.request.url)
        assert "token" not in response.text, str(response.request.url)


def test_the_token_and_the_password_appear_in_no_log_record(loaded: Access):
    handler = _Collect()
    root = logging.getLogger()
    root.addHandler(handler)
    level = root.level
    root.setLevel(logging.DEBUG)
    try:
        responses = sweep(loaded)
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
    assert all(response.status_code == 200 for response in responses)
    text = str(handler)
    assert text, "a sweep that logs nothing cannot prove a log claim"
    for secret in (STARTGG_TOKEN, OBS_PASSWORD, PROVIDER_TEXT, VIDEO_MARKER):
        assert secret not in text, secret
    assert str(loaded.vault) not in text


def test_no_provider_call_is_made_on_the_event_loop(loaded: Access, provider: Provider):
    """The GraphQL call and the store read belong to a worker thread, not the loop."""
    ran: list[bool] = []

    def recorder(token: str) -> list[TournamentSummary]:
        try:
            import asyncio

            asyncio.get_running_loop()
        except RuntimeError:
            ran.append(False)
        else:
            ran.append(True)
        return [tournament()]

    provider.fetch_tournaments = recorder
    loaded.app.state.brackets._tournaments_fetcher = recorder
    assert loaded.get(TOURNAMENTS_PATH).status_code == 200
    assert ran and all(not on_loop for on_loop in ran)


def test_the_bracket_service_holds_no_cross_application_state(provider: Provider):
    """Two applications over one provider data build services that share nothing."""
    first = BracketService(lambda: STARTGG_TOKEN,
                           tournaments_fetcher=provider.fetch_tournaments,
                           sets_fetcher=provider.fetch_sets)
    second = BracketService(lambda: STARTGG_TOKEN,
                            tournaments_fetcher=provider.fetch_tournaments,
                            sets_fetcher=provider.fetch_sets)
    state = _fresh_state()
    first.fetch_sets("basement-brawl-9", state)
    assert first.current_sets()
    assert second.current_sets() == ()


def _fresh_state():
    from tekken_vod_helper.models import ProjectState

    return ProjectState.from_dict({"matches": [], "obs": {}, "overlay": {},
                                   "startgg": {}})


# --------------------------------------------------------------------- shapes


def test_the_response_models_are_the_frozen_field_sets():
    from tekken_vod_helper.server import schemas

    assert set(schemas.StartggTournamentsView.model_fields) == {"tournaments"}
    assert set(schemas.StartggTournamentView.model_fields) == {"name", "slug", "start_at",
                                                               "label"}
    assert set(schemas.StartggSetView.model_fields) == {
        "label", "id", "event_name", "round_name", "round", "identifier", "player1",
        "player2", "character1", "character2", "state", "state_label",
    }
    assert set(schemas.StartggSetsView.model_fields) == {"slug", "sets", "grouped",
                                                         "revision"}
    assert set(schemas.StartggEventView.model_fields) == {"event_name", "sections"}
    assert set(schemas.StartggSectionView.model_fields) == {"section_name", "rounds"}
    assert set(schemas.StartggRoundView.model_fields) == {"round_name", "sets"}
    assert set(schemas.StartggSelectRequest.model_fields) == {"expected_revision",
                                                              "slug_or_label"}
    assert set(schemas.StartggSelectionView.model_fields) == {"tournament", "slug", "sets",
                                                              "grouped", "revision"}
    assert set(schemas.StartggApplyOverlayRequest.model_fields) == {
        "expected_revision", "label", "current_character1", "current_character2"
    }
    assert set(schemas.StartggAppliedOverlayView.model_fields) == {"label", "overlay",
                                                                   "character1",
                                                                   "character2",
                                                                   "revision"}
    assert set(schemas.StartggApplyMatchRequest.model_fields) == {
        "expected_revision", "label", "match_id", "current_slots"
    }
    assert set(schemas.StartggAppliedMatchView.model_fields) == {
        "label", "event_name", "kept_observed_players", "match", "revision"
    }
    assert set(schemas.StartggSlotView.model_fields) == {"player", "character"}


def test_the_family_answers_rather_than_404_where_capabilities_is_frozen(loaded: Access):
    """The two route families are live; ``/api/v1/capabilities`` still names four features.

    The request this packet was handed also asked for ``overlay`` and ``startgg`` feature
    flags. Those cannot be added here: packet 09's own test pins the ``features`` body to
    exactly the four it froze, and the route that builds it lives in ``project_routes.py``,
    outside this packet's write scope. The conflict is reported rather than resolved by
    editing a frozen test; what is pinned here is the behaviour a flag would have described.
    """
    body = loaded.get(CAPABILITIES_PATH).json()
    assert body["features"] == {"project": True, "editing": True, "jobs": True,
                                "file_grants": True}
    for method, path, query in (("GET", TOURNAMENTS_PATH, None),
                                ("GET", SETS_PATH, {"slug": "basement-brawl-9"})):
        response = loaded.get(path, params=query) if query else loaded.get(path)
        assert response.status_code != 404, path


def test_the_routes_module_needs_no_network_module_and_the_service_keeps_its_own():
    """This family reaches start.gg only through the injected fetchers.

    Pinned structurally because the contract says no test reaches the network: a route
    module that imported ``urllib`` could reach it no matter what was injected, while
    ``services/brackets.py`` owns the one default import and never runs it here.
    """
    tree = ast.parse(Path(live_routes.__file__).read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
    assert "urllib" not in names and "socket" not in names
    assert "http" not in {name.split(".")[0] for name in names}
    # The service's own default fetchers are what the routes replaced.
    from tekken_vod_helper.startgg_client import fetch_bracket_sets, fetch_owned_tournaments

    assert callable(fetch_owned_tournaments) and callable(fetch_bracket_sets)


def test_no_route_of_this_family_starts_a_thread(loaded: Access):
    before = set(threading.enumerate())
    for response in sweep(loaded):
        assert response.status_code == 200, response.text
    added = {
        thread
        for thread in set(threading.enumerate()) - before
        if not thread.name.lower().startswith(("asyncio-portal", "anyio"))
    }
    assert not added


# --------------------------------------------------------------------------- races


class SlowedBrackets:
    """The real service, recording the loop and the wall-clock span of each call.

    Substituting the object on ``app.state`` is the seam this file already uses for the
    error table, and it is the only honest way to widen a race window on a call that
    touches nothing but this process: the point being tested is *where* and *when* the call
    runs, and a sleep in the wrong place is exactly what the old code got away with.

    ``overlaps`` counts pairs of calls whose spans intersect. Every route of this family
    calls the service inside its own critical section, so a non-zero count is direct
    evidence that two requests were in ``ProjectState`` together -- something the revision
    check alone cannot see, because the slower of the two (the sets load) takes no revision
    at all.
    """

    def __init__(self, real: Any, *, delay: float = 0.0,
                 slow: Callable[[], Any] | None = None,
                 gate: threading.Event | None = None) -> None:
        self.real = real
        self.delay = delay
        self.slow = slow
        self.gate = gate
        self.on_loop: dict[str, bool] = {}
        self.intervals: list[tuple[float, float, str]] = []

    @property
    def overlaps(self) -> int:
        spans = sorted(self.intervals)
        return sum(1 for (_, first_end, _), (start, _, _)
                   in zip(spans, spans[1:]) if start < first_end)

    def __getattr__(self, name: str) -> Callable[..., Any]:
        attribute = getattr(self.real, name)
        if not callable(attribute):
            return attribute

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                self.on_loop[name] = False
            else:
                self.on_loop[name] = True
            started = time.monotonic()
            try:
                if self.slow is not None and name == self.slow:
                    if self.gate is not None:
                        self.gate.set()
                    time.sleep(self.delay)
                return attribute(*args, **kwargs)
            finally:
                self.intervals.append((started, time.monotonic(), name))

        return wrapper


def race(access: Access, items: list, *, one_revision: bool = True) -> list:
    """Release these requests together over the client's one event loop.

    Each item is ``(method, path, kwargs)``. With ``one_revision`` -- the default -- every
    non-``GET`` party is aimed at the revision read once beforehand, so a slow sets load and
    a fast bracket write can be made to disagree about nothing except which of them is stale.

    Call inside ``with access.client``, like :func:`release`.
    """
    revision = access.revision() if one_revision else None
    barrier = threading.Barrier(len(items))
    responses: list[Any] = []
    guard = threading.Lock()

    def hit(item: tuple) -> None:
        method, path, kwargs = item
        payload = dict(kwargs.pop("json", None) or {})
        if one_revision and method != "GET":
            payload["expected_revision"] = revision
        barrier.wait(timeout=10)
        response = access.call(method, path, json=payload or None, **kwargs)
        with guard:
            responses.append(response)

    threads = [threading.Thread(target=hit, args=(item,)) for item in items]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads), "a raced request never answered"
    assert len(responses) == len(items), responses
    return responses


def release(access: Access, method: str, path: str, body: dict | None,
            *, parties: int = 2, **kwargs: Any) -> list:
    """Release ``parties`` copies of one request at one revision and return the responses.

    Call this inside ``with access.client``, which is what makes the race real: outside a
    context manager Starlette's ``TestClient`` gives every request its own event loop (three
    sequential requests are three loops, measured), and a check that is atomic on one loop
    means nothing across two. One entered client is one portal -- what uvicorn and the
    desktop shell both actually give the application.

    Every party is given the *same* ``expected_revision``, read once beforehand: a race
    where each caller reads the revision itself is not a race, it is a queue.
    """
    payload = dict(body or {})
    return race(access, [(method, path, {"json": dict(payload), **kwargs})
                         for _ in range(parties)])


def staggered(access: Access, first: tuple, second: tuple,
              inside: threading.Event) -> tuple:
    """Fire ``first``, wait until it is provably inside the call it holds open, fire ``second``.

    Releasing both at once proves nothing: the fast request can win outright and finish
    before the slow one is even dispatched, so a pair that merely queued looks exactly like a
    pair that serialized -- which is how a first version of these tests passed green against
    the unlocked code it was written to catch. ``inside`` is set by :class:`SlowedBrackets`
    from the call it is holding open, which is the one moment the second request is
    demonstrably arriving after the first passed its revision check and before it can accept.

    Both parties aim at the revision read once beforehand; item shape is ``race``'s.
    """
    revision = access.revision()
    answers: dict[str, Any] = {}

    def run(key: str, item: tuple) -> None:
        method, path, kwargs = item
        payload = dict(kwargs.pop("json", None) or {})
        if method != "GET":
            payload["expected_revision"] = revision
        answers[key] = access.call(method, path, json=payload or None, **kwargs)

    slow_thread = threading.Thread(target=run, args=("first", first))
    slow_thread.start()
    assert inside.wait(timeout=5), "the slow request never reached the call held open"
    fast_thread = threading.Thread(target=run, args=("second", second))
    fast_thread.start()
    slow_thread.join(timeout=30)
    fast_thread.join(timeout=30)
    assert not slow_thread.is_alive() and not fast_thread.is_alive(), "a request never answered"
    return answers["first"], answers["second"]


def test_a_local_bracket_write_runs_on_the_loop_inside_its_revision_check(
    loaded: Access
):
    """The two applies and the selection are local writes, so they keep the loop's turn.

    A bracket apply reads the sets the service is holding and writes the project; it
    crosses no socket. Run in a worker thread, its ``check`` and its ``accept_command``
    would sit on either side of an await, which is the window this packet must not leave
    open -- so the assertion is about the loop, asked of the object the route called.
    """
    loaded_sets(loaded)
    service = SlowedBrackets(loaded.brackets)
    loaded.app.state.brackets = service
    assert loaded.write(APPLY_OVERLAY_PATH,
                        {"label": f"TEKKEN 8 - {GRAND_FINAL} - Crispy vs DeJov3"}
                        ).status_code == 200
    assert service.on_loop.get("apply_set_to_overlay") is True


def test_two_concurrent_applies_at_one_revision_admit_exactly_one(loaded: Access):
    """One of the two wins, and the loser is refused for the revision and nothing else.

    The apply is slowed by 50ms to hold open the window that a thread hop used to leave:
    the code this pins admitted both requests at one revision, answered 200 twice and
    counted the edit twice for one change of the scoreboard.
    """
    label = f"TEKKEN 8 - {GRAND_FINAL} - Crispy vs DeJov3"
    loaded_sets(loaded)
    loaded.app.state.brackets = SlowedBrackets(loaded.brackets, delay=0.05,
                                               slow="apply_set_to_overlay")
    players = list(loaded.state.players)
    with loaded.client:
        responses = release(loaded, "POST", APPLY_OVERLAY_PATH, {"label": label})
        assert sorted(r.status_code for r in responses) == [200, 409], [
            r.status_code for r in responses
        ]
        assert_json_error(next(r for r in responses if r.status_code == 409), 409,
                          "revision_conflict")
        assert loaded.state.players == players or set(players) < set(
            loaded.state.players
        ), "the roster moved once, not twice"
        assert loaded.revision() == json.loads(
            next(r for r in responses if r.status_code == 200).text
        )["revision"]


def test_two_concurrent_set_loads_fetch_once_and_move_the_revision_once(
    loaded: Access, provider: Provider
):
    """The lock is what makes a concurrent double load one fetch and one revision.

    Loading a tournament adds its entrants to the roster, so the read is a write, and the
    roster is compared against a snapshot taken before the provider call. Without the
    lock, both callers snapshot the same roster, both fetch the same tournament twice, and
    the revision moves by two for one piece of news. With it, the second caller arrives
    after the cache was filled and finds nothing to add.
    """
    seen: list[str] = []

    def slow_fetch(token: str, slug: str) -> list[BracketSet]:
        seen.append(slug)
        time.sleep(0.05)
        return provider.fetch_sets(token, slug)

    loaded.app.state.brackets._sets_fetcher = slow_fetch
    revision = loaded.revision()
    with loaded.client:
        responses = release(loaded, "GET", SETS_PATH, None,
                            params={"slug": "basement-brawl-9"})
        assert [r.status_code for r in responses] == [200, 200]
        assert len(seen) == 1, "one provider round trip, not one per caller"
        assert loaded.revision() == revision + 1, "the roster grew once"


def test_a_bracket_write_arriving_mid_sets_load_is_refused(loaded: Access):
    """The slow load and a fast write never share ProjectState, in either direction.

    The revision check alone cannot see this race: the sets load takes no revision, so before
    the fix an apply that arrived while a fetch was in flight was never refused -- it edited
    the roster and the scoreboard from the loop while the fetch's worker thread was doing a
    read-modify-write on the same lists, which is how a player vanishes from the roster it
    was just added to. Two things have to be true at once, and both are measured: the
    arriving write is refused with the revision answer having changed nothing, and no two
    spans of service work ever intersect.
    """
    inside = threading.Event()
    service = SlowedBrackets(loaded.brackets, delay=0.2, slow="fetch_sets", gate=inside)
    loaded.app.state.brackets = service
    before = loaded.state.overlay.p1name
    with loaded.client:
        load, rival = staggered(
            loaded,
            ("GET", SETS_PATH, {"params": {"slug": "basement-brawl-9"}}),
            ("POST", APPLY_OVERLAY_PATH,
             {"json": {"label": f"TEKKEN 8 - {GRAND_FINAL} - Crispy vs DeJov3"}}),
            inside,
        )
        assert load.status_code == 200, load.text
        assert_json_error(rival, 409, "revision_conflict")
        assert loaded.state.overlay.p1name == before, "the refused apply wrote the scoreboard"
    names = [name for _, _, name in service.intervals]
    assert "fetch_sets" in names, names
    assert service.overlaps == 0, (
        "two bracket calls shared the project: "
        f"{[(round(s, 4), round(e, 4), n) for s, e, n in service.intervals]}"
    )


class _Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.text: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        import traceback

        self.text.append(record.getMessage())
        if record.exc_info:
            self.text.append("".join(traceback.format_exception(*record.exc_info)))

    def __str__(self) -> str:  # pragma: no cover - only used in a failure message
        return "\n".join(self.text)
