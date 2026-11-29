"""Packet 17 — the start.gg bracket service.

Everything here drives the Python API in :mod:`tekken_vod_helper.services.brackets`
with fake provider calls. No check touches the network, no check sleeps, and no check
imports ``tekken_vod_helper.app`` in-process: the legacy controller is reproduced by
fakes returning the same ``BracketSet``/``TournamentSummary`` values the real client
would parse out of a GraphQL response.

The contract these checks hold to:

* ``fetch_sets`` caches per *normalized* slug, so a URL, a ``tournament/x`` slug and a
  bare slug are one entry; a cache hit calls no fetcher and needs no token, and
  ``refresh=True`` is the only way to pay for a second round trip.
* Selecting a tournament clears the previous tournament's sets when its own sets are
  not cached and restores them when they are; it fills an empty ``event_name`` and an
  empty ``overlay.description`` and never overwrites a value already typed.
* Duplicate set labels stay selectable as ``"Label"``, ``"Label (2)"``, ``"Label (3)"``,
  and every entrant reaches ``state.players`` through ``unique_sorted``.
* The bracket board keeps the legacy layout rules: Winners/Losers/Finals/Other in that
  order, grand finals under Winners, rounds ordered Round 1 through Grand Final Reset,
  and sets ordered by bracket identifier (A..Z, AA) before the (round, id) fallback.
* Applying a set prefers an observed character over a remembered default, resets the
  overlay score, reports which players were kept, and an unknown label is
  ``set_not_found``.
* An empty token is ``credentials_unavailable``, raised before any fetcher runs, and a
  failing fetcher is ``bracket_fetch_failed`` whose message repeats nothing the
  provider said -- including the token.
* ``BracketError`` carries a code, a status and fixed text; the value types are frozen;
  the module imports with the GUI dependencies and the HTTP stack blocked, needs
  neither ``app`` nor ``server``, and keeps no module-level mutable state.

Two behaviours are pinned here because they are easy to get wrong and the legacy
controller already settled them: applying a set feeds the player list from the *set's*
players only (an outgoing opponent is not evidence about this recording), and a player
counts as kept only when a resolved character differs from the remembered default --
a remembered default falling through is never reported as something the tape showed.
"""

import ast
import dataclasses
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tekken_vod_helper.models import MatchSegment, ProjectState
from tekken_vod_helper.services import brackets as brackets_module
from tekken_vod_helper.services.brackets import (
    AppliedMatchSet,
    AppliedOverlaySet,
    BracketError,
    BracketEventGroup,
    BracketRoundGroup,
    BracketSectionGroup,
    BracketService,
    LabeledSet,
    disambiguate_set_labels,
    group_sets_by_event_and_section,
    set_state_label,
)
from tekken_vod_helper.startgg_client import BracketSet, StartggError, TournamentSummary

REPO_ROOT = Path(__file__).resolve().parents[2]

#: The GUI dependencies a headless service import must never need (the same list as
#: tests/services/test_projects.py, repeated so this contract stays independent).
BLOCKED_GUI = ("tkinter", "customtkinter", "vlc", "PIL.ImageTk")

#: The HTTP layer belongs to ``server/``: a service has to work with none of it.
BLOCKED_WEB = ("fastapi", "starlette", "pydantic", "uvicorn")

#: A token string unmistakable inside an error message, so a leak cannot slip past.
TOKEN = "startgg-token-zgGp6mQ8sQ2r"

SLUG = "tournament/basement-brawl-4"
LABEL_ONE = "Tekken 8 - Winners Round 1 - Alice vs Bob"


# --------------------------------------------------------------------- fakes


class FakeClient:
    """Stand-in for the two provider calls, recording every call it was asked to make."""

    def __init__(self, tournaments=(), sets=None):
        self.tournaments = list(tournaments)
        self.sets = {} if sets is None else dict(sets)
        self.tournament_calls = []
        self.set_calls = []
        self.fail_tournaments = None
        self.fail_sets = None

    def tournaments_fetcher(self, token):
        self.tournament_calls.append(token)
        if self.fail_tournaments is not None:
            raise self.fail_tournaments
        return list(self.tournaments)

    def sets_fetcher(self, token, slug):
        self.set_calls.append((token, slug))
        if self.fail_sets is not None:
            raise self.fail_sets
        if slug not in self.sets:
            raise StartggError("No tournament found for {}.".format(slug))
        return list(self.sets[slug])


def make_service(client, token=TOKEN):
    """A service over a fixed token; use ``make_service_with_token_box`` to rotate it."""
    return BracketService(
        lambda: token,
        tournaments_fetcher=client.tournaments_fetcher,
        sets_fetcher=client.sets_fetcher,
    )


def make_service_with_token_box(client, token=TOKEN):
    """A service whose token a test can empty later, proving it is read per call."""
    box = [token]
    service = BracketService(
        lambda: box[0],
        tournaments_fetcher=client.tournaments_fetcher,
        sets_fetcher=client.sets_fetcher,
    )
    return service, box


def bracket_set(set_id="1", event="Tekken 8", round_name="Winners Round 1",
                player1="Alice", player2="Bob", state=1, number=0, identifier=""):
    return BracketSet(
        id=set_id,
        event_name=event,
        round_name=round_name,
        player1=player1,
        player2=player2,
        state=state,
        round=number,
        identifier=identifier,
    )


def labeled(*sets):
    return disambiguate_set_labels(sets)


def tournament(name="Basement Brawl 4", slug=SLUG):
    return TournamentSummary(name=name, slug=slug)


def other_tournament():
    return TournamentSummary("Basement Brawl 5", "tournament/basement-brawl-5")


def service_with_sets(sets, slug=SLUG, token=TOKEN, tournaments=()):
    """A service with one tournament's sets available from a fake provider."""
    client = FakeClient(tournaments=tournaments, sets={slug: list(sets)})
    return make_service(client, token), client


def sections_of(groups):
    """``{section name: [round name, ...]}`` over every event in a grouped board."""
    result = {}
    for group in groups:
        for section in group.sections:
            result.setdefault(section.section_name, []).extend(
                round_group.round_name for round_group in section.rounds
            )
    return result


# ------------------------------------------------------------------- caching


def test_fetch_sets_caches_per_slug_and_needs_no_token_for_a_cache_hit():
    state = ProjectState()
    service, client = service_with_sets([bracket_set()])

    first = service.fetch_sets("basement-brawl-4", state)
    assert client.set_calls == [(TOKEN, SLUG)]
    assert [item.label for item in first] == [LABEL_ONE]

    second = service.fetch_sets("basement-brawl-4", state)
    assert client.set_calls == [(TOKEN, SLUG)]
    assert second == first
    assert service.current_sets() == first

    # A pasted URL names the same tournament, so it hits the same cache entry.
    third = service.fetch_sets("https://www.start.gg/tournament/basement-brawl-4/details", state)
    assert client.set_calls == [(TOKEN, SLUG)]
    assert third == first


def test_a_cache_hit_answers_after_the_token_disappears():
    client = FakeClient(sets={SLUG: [bracket_set()]})
    service, box = make_service_with_token_box(client)

    cached = service.fetch_sets(SLUG, ProjectState())
    box[0] = ""

    assert service.fetch_sets(SLUG, ProjectState()) == cached
    assert len(client.set_calls) == 1


def test_refresh_refetches_and_replaces_the_cached_entry():
    state = ProjectState()
    service, client = service_with_sets([bracket_set(set_id="1", player1="Alice")])

    service.fetch_sets(SLUG, state)
    client.sets[SLUG] = [bracket_set(set_id="2", player1="Zhen")]

    refreshed = service.fetch_sets(SLUG, state, refresh=True)
    assert len(client.set_calls) == 2
    assert [item.label for item in refreshed] == ["Tekken 8 - Winners Round 1 - Zhen vs Bob"]
    assert service.current_sets() == refreshed

    # The replacement, not the original, is what the next cache hit returns.
    again = service.fetch_sets(SLUG, state)
    assert len(client.set_calls) == 2
    assert again == refreshed


def test_fetch_sets_asks_the_provider_for_the_normalized_slug():
    service, client = service_with_sets([bracket_set()])

    service.fetch_sets("https://www.start.gg/tournament/basement-brawl-4", ProjectState())

    assert client.set_calls == [(TOKEN, SLUG)]


def test_an_unnameable_slug_is_rejected_before_any_token_is_read():
    calls = []

    def token_provider():
        calls.append("token")
        return TOKEN

    service = BracketService(
        token_provider,
        tournaments_fetcher=lambda token: calls.append("tournaments") or [],
        sets_fetcher=lambda token, slug: calls.append("sets") or [],
    )

    with pytest.raises(BracketError) as excinfo:
        service.fetch_sets("   ", ProjectState())
    assert excinfo.value.code == "invalid_tournament_slug"
    assert excinfo.value.status == 422
    assert calls == []


def test_two_services_share_no_cache_and_no_selection():
    first, first_client = service_with_sets([bracket_set(set_id="1", player1="Alice")])
    second, second_client = service_with_sets([bracket_set(set_id="9", player1="Zhen")])
    state = ProjectState()

    first.fetch_sets(SLUG, state)
    assert first.current_sets()
    assert second.current_sets() == ()

    second_sets = second.fetch_sets(SLUG, state)
    assert [item.label for item in second_sets] == ["Tekken 8 - Winners Round 1 - Zhen vs Bob"]
    assert len(first_client.set_calls) == 1
    assert len(second_client.set_calls) == 1
    assert [item.bracket_set.player1 for item in first.current_sets()] == ["Alice"]


# --------------------------------------------------------- tournament selection


def test_selecting_an_uncached_tournament_clears_the_previous_sets():
    state = ProjectState()
    service, client = service_with_sets([bracket_set()], tournaments=[tournament(), other_tournament()])
    service.fetch_tournaments()
    service.fetch_sets(SLUG, state)
    assert service.current_sets()

    picked, sets = service.select_tournament(other_tournament().label, state)

    assert picked == other_tournament()
    assert sets == ()
    assert service.current_sets() == ()
    assert state.startgg.tournament_slug == "tournament/basement-brawl-5"
    assert client.set_calls == [(TOKEN, SLUG)]
    assert client.tournament_calls == [TOKEN]


def test_selecting_a_cached_tournament_restores_its_sets_without_fetching():
    state = ProjectState()
    service, client = service_with_sets([bracket_set()], tournaments=[tournament(), other_tournament()])
    service.fetch_tournaments()
    cached = service.fetch_sets(SLUG, state)
    service.select_tournament("tournament/basement-brawl-5", state)
    state.players = []

    picked, sets = service.select_tournament(tournament().label, state)

    assert picked == tournament()
    assert sets == cached
    assert service.current_sets() == cached
    assert state.players == ["Alice", "Bob"]
    assert client.set_calls == [(TOKEN, SLUG)]


def test_selection_fills_empty_event_and_description_only():
    service, _client = service_with_sets([], tournaments=[tournament()])
    service.fetch_tournaments()
    empty = ProjectState()

    service.select_tournament(tournament().label, empty)

    assert empty.event_name == "Basement Brawl 4"
    assert empty.overlay.description == "Basement Brawl 4"

    typed = ProjectState(event_name="KW Tekken Monthly")
    typed.overlay.description = "Season finale"
    service.select_tournament(tournament().label, typed)

    assert typed.event_name == "KW Tekken Monthly"
    assert typed.overlay.description == "Season finale"


def test_selection_accepts_a_label_a_slug_or_a_bare_slug_of_a_loaded_event():
    service, _client = service_with_sets([], tournaments=[tournament()])
    service.fetch_tournaments()

    by_label, _ = service.select_tournament(tournament().label, ProjectState())
    by_slug, _ = service.select_tournament(SLUG, ProjectState())
    by_bare, _ = service.select_tournament("basement-brawl-4", ProjectState())

    assert [item.slug for item in (by_label, by_slug, by_bare)] == [SLUG] * 3
    assert by_label == tournament()


def test_a_normalized_slug_nobody_fetched_selects_without_a_tournament_summary():
    state = ProjectState()
    service, client = service_with_sets([])

    picked, sets = service.select_tournament("tournament/someone-elses-event", state)

    assert picked is None
    assert sets == ()
    assert service.current_sets() == ()
    assert state.startgg.tournament_slug == "tournament/someone-elses-event"
    assert client.set_calls == [] and client.tournament_calls == []


def test_a_bare_slug_nobody_fetched_is_not_found():
    # Only an already normalized slug may name an unfetched tournament: a bare word is
    # what a stale combo-box value looks like, and guessing here could show somebody
    # else's bracket.
    service, _client = service_with_sets([])

    with pytest.raises(BracketError) as excinfo:
        service.select_tournament("basement-brawl-4", ProjectState())
    assert excinfo.value.code == "tournament_not_found"
    assert excinfo.value.status == 404


def test_an_unknown_tournament_is_not_found_and_changes_nothing():
    state = ProjectState(event_name="KW Tekken")
    state.overlay.description = "Already set"
    service, client = service_with_sets([])

    for value in ("Nope (tournament/nope)", "", "   ", "tournament/", "Basement Brawl"):
        with pytest.raises(BracketError) as excinfo:
            service.select_tournament(value, state)
        assert excinfo.value.code == "tournament_not_found"
        assert excinfo.value.status == 404

    assert state.startgg.tournament_slug == ""
    assert state.event_name == "KW Tekken"
    assert state.overlay.description == "Already set"
    assert client.set_calls == [] and client.tournament_calls == []


def test_fetch_tournaments_returns_and_remembers_what_it_loaded():
    loaded = [tournament(), other_tournament()]
    client = FakeClient(tournaments=loaded)
    service = make_service(client)

    assert service.fetch_tournaments() == tuple(loaded)
    assert client.tournament_calls == [TOKEN]

    picked, _sets = service.select_tournament(loaded[1].label, ProjectState())
    assert picked == loaded[1]


# ----------------------------------------------------------- duplicate labels


def test_duplicate_set_labels_get_counters_and_stay_selectable():
    sets = [
        bracket_set(set_id="1", player1="Alice", player2="Bob"),
        bracket_set(set_id="2", player1="Cara", player2="Drew"),
        bracket_set(set_id="3", player1="Alice", player2="Bob"),
        bracket_set(set_id="4", player1="Alice", player2="Bob"),
    ]

    result = disambiguate_set_labels(sets)

    assert [item.label for item in result] == [
        LABEL_ONE,
        "Tekken 8 - Winners Round 1 - Cara vs Drew",
        LABEL_ONE + " (2)",
        LABEL_ONE + " (3)",
    ]
    assert [item.bracket_set.id for item in result] == ["1", "2", "3", "4"]
    assert all(isinstance(item, LabeledSet) for item in result)


def test_disambiguate_keeps_input_order_and_the_first_plain_label():
    sets = [bracket_set(set_id=str(index), player1="P%d" % index, player2="Q") for index in range(3)]

    result = disambiguate_set_labels(sets)

    assert [item.bracket_set.player1 for item in result] == ["P0", "P1", "P2"]
    assert [item.label for item in result] == [
        "Tekken 8 - Winners Round 1 - P0 vs Q",
        "Tekken 8 - Winners Round 1 - P1 vs Q",
        "Tekken 8 - Winners Round 1 - P2 vs Q",
    ]
    assert disambiguate_set_labels(()) == ()


def test_the_service_disambiguates_and_a_counter_selects_the_right_set():
    state = ProjectState()
    service, _client = service_with_sets(
        [bracket_set(set_id="preview_1"), bracket_set(set_id="preview_2"), bracket_set(set_id="preview_3")]
    )

    sets = service.fetch_sets(SLUG, state)

    assert [item.label for item in sets] == [LABEL_ONE, LABEL_ONE + " (2)", LABEL_ONE + " (3)"]
    applied = service.apply_set_to_overlay(LABEL_ONE + " (2)", state)
    assert applied.label == LABEL_ONE + " (2)"

    match = MatchSegment(start=0.0)
    service.apply_set_to_match(LABEL_ONE + " (3)", state, match)
    assert match.round_name == "Winners Round 1"


# ---------------------------------------------------- player list population


def test_fetching_sets_adds_every_entrant_to_the_player_list_once():
    state = ProjectState(players=["Existing", "alice"])
    service, _client = service_with_sets(
        [
            bracket_set(set_id="1", player1="Alice", player2="Bob"),
            bracket_set(set_id="2", player1="Carol", player2=""),
            bracket_set(set_id="3", player1="  Dana  ", player2="Bob"),
        ]
    )

    service.fetch_sets(SLUG, state)

    # An entrant already on the list keeps the project's own spelling: "alice" was
    # typed by the operator and "Alice" came from the bracket.
    assert state.players == ["alice", "Bob", "Carol", "Dana", "Existing"]


def test_a_restored_cached_selection_also_feeds_the_player_list():
    state = ProjectState()
    service, _client = service_with_sets(
        [bracket_set(set_id="1", player1="Suzuki", player2="Toma")], tournaments=[tournament(), other_tournament()]
    )
    service.fetch_tournaments()
    service.fetch_sets(SLUG, state)
    service.select_tournament("tournament/basement-brawl-5", state)
    state.players = []

    service.select_tournament(tournament().label, state)

    assert state.players == ["Suzuki", "Toma"]


def test_applying_a_set_repeatedly_adds_nothing_new():
    state = ProjectState()
    service, _client = service_with_sets([bracket_set(set_id="1", player1="Alice", player2="Bob")])
    service.fetch_sets(SLUG, state)
    label = service.current_sets()[0].label

    for _round in range(3):
        service.apply_set_to_overlay(label, state)
        service.apply_set_to_match(label, state, MatchSegment(start=0.0))

    assert state.players == ["Alice", "Bob"]
    assert state.characters == []


# ------------------------------------------------------------ bracket layout


def test_grouping_keeps_winners_above_losers_and_sorts_early_to_late():
    groups = group_sets_by_event_and_section(
        labeled(
            bracket_set(set_id="gf", round_name="Grand Final"),
            bracket_set(set_id="lr2", round_name="Losers Round 2"),
            bracket_set(set_id="wqf", round_name="Winners Quarter-Final"),
            bracket_set(set_id="lr1", round_name="Losers Round 1"),
            bracket_set(set_id="wf", round_name="Winners Final"),
            bracket_set(set_id="wr1", round_name="Winners Round 1"),
        )
    )

    assert [section.section_name for group in groups for section in group.sections] == ["Winners", "Losers"]
    assert [round_group.round_name for round_group in groups[0].sections[0].rounds] == [
        "Winners Round 1",
        "Winners Quarter-Final",
        "Winners Final",
        "Grand Final",
    ]
    assert [round_group.round_name for round_group in groups[0].sections[1].rounds] == [
        "Losers Round 1",
        "Losers Round 2",
    ]


def test_round_order_runs_from_round_one_through_the_grand_final_reset():
    groups = group_sets_by_event_and_section(
        labeled(
            bracket_set(set_id="gfr", round_name="Winners Grand Final Reset"),
            bracket_set(set_id="qf", round_name="Winners Quarter-Final"),
            bracket_set(set_id="r2", round_name="Winners Round 2"),
            bracket_set(set_id="sf", round_name="Winners Semi-Final"),
            bracket_set(set_id="gf", round_name="Grand Final"),
            bracket_set(set_id="r10", round_name="Winners Round 10"),
            bracket_set(set_id="r1", round_name="Winners Round 1"),
            bracket_set(set_id="f", round_name="Winners Final"),
        )
    )

    assert [round_group.round_name for round_group in groups[0].sections[0].rounds] == [
        "Winners Round 1",
        "Winners Round 2",
        "Winners Round 10",
        "Winners Quarter-Final",
        "Winners Semi-Final",
        "Winners Final",
        "Grand Final",
        "Winners Grand Final Reset",
    ]


def test_grand_finals_are_winners_section_and_an_unnamed_round_is_still_placed():
    groups = group_sets_by_event_and_section(
        labeled(
            bracket_set(set_id="gf", round_name="Grand Finals"),
            bracket_set(set_id="blank", round_name=""),
            bracket_set(set_id="pool", round_name="Pool Play"),
            bracket_set(set_id="lbf", round_name="Losers Grand Final"),
        )
    )
    sections = sections_of(groups)

    assert sections["Winners"] == ["Grand Finals", "Losers Grand Final"]
    # A set with no round text still has to appear somewhere, and "Round" sorts with
    # the numbered rounds rather than at the end of the board.
    assert sections["Other"] == ["Round", "Pool Play"]
    assert "Losers" not in sections and "Finals" not in sections


def test_sets_inside_a_round_sort_by_identifier_before_the_round_and_id_fallback():
    groups = group_sets_by_event_and_section(
        labeled(
            bracket_set(set_id="b", round_name="Winners Round 1", number=1, identifier="B"),
            bracket_set(set_id="aa", round_name="Winners Round 1", number=1, identifier="AA"),
            bracket_set(set_id="9", round_name="Winners Round 1", number=9, identifier=""),
            bracket_set(set_id="z", round_name="Winners Round 1", number=1, identifier="Z"),
            bracket_set(set_id="1", round_name="Winners Round 1", number=1, identifier="A"),
            bracket_set(set_id="2", round_name="Winners Round 1", number=2, identifier="2"),
        )
    )

    assert [item.bracket_set.id for item in groups[0].sections[0].rounds[0].sets] == [
        "1", "b", "z", "aa", "2", "9",
    ]


def test_identifiers_are_read_case_insensitively_and_stripped():
    groups = group_sets_by_event_and_section(
        labeled(
            bracket_set(set_id="b", identifier=" b "),
            bracket_set(set_id="a", identifier="A"),
        )
    )

    assert [item.bracket_set.id for item in groups[0].sections[0].rounds[0].sets] == ["a", "b"]


def test_events_group_separately_in_the_order_they_were_first_seen():
    groups = group_sets_by_event_and_section(
        labeled(
            bracket_set(set_id="t8-1", event="Tekken 8", round_name="Grand Final"),
            bracket_set(set_id="tt-1", event="Tekken Tour", round_name="Winners Round 1"),
            bracket_set(set_id="t8-2", event="Tekken 8", round_name="Winners Round 1"),
        )
    )

    assert [group.event_name for group in groups] == ["Tekken 8", "Tekken Tour"]
    assert [round_group.round_name for round_group in groups[0].sections[0].rounds] == [
        "Winners Round 1",
        "Grand Final",
    ]


def test_grouped_sets_reports_the_current_selection_only():
    state = ProjectState()
    service, _client = service_with_sets(
        [bracket_set(set_id="1", round_name="Losers Round 1"), bracket_set(set_id="2", round_name="Winners Round 1")],
        tournaments=[tournament(), other_tournament()],
    )
    assert service.grouped_sets() == ()

    service.fetch_sets(SLUG, state)
    groups = service.grouped_sets()

    assert [section.section_name for section in groups[0].sections] == ["Winners", "Losers"]
    winners = [section for section in groups[0].sections if section.section_name == "Winners"][0]
    assert [item.bracket_set.id for item in winners.rounds[0].sets] == ["2"]

    service.select_tournament("tournament/basement-brawl-5", state)
    assert service.grouped_sets() == ()


def test_set_state_label_matches_the_legacy_words():
    assert [set_state_label(state) for state in (1, 2, 3)] == ["Pending", "Active", "Done"]
    assert set_state_label(0) == ""
    assert set_state_label(5) == "5"


# ----------------------------------------------------------------- applying


def test_applying_a_set_to_the_overlay_fills_names_and_resets_scores():
    state = ProjectState(event_name="Basement Brawl 4", player_characters={"alice": "Jin"})
    state.overlay.p1score = 2
    state.overlay.p2score = 1
    service, _client = service_with_sets(
        [bracket_set(set_id="1", event="Tekken 8", round_name="Winners Final", player1="Alice", player2="Bob")]
    )
    service.fetch_sets(SLUG, state)
    label = service.current_sets()[0].label

    applied = service.apply_set_to_overlay(label, state)

    assert applied.overlay is state.overlay
    assert applied.label == label
    assert state.overlay.description == "Basement Brawl 4"
    assert state.overlay.subtitle == "Winners Final"
    assert (state.overlay.p1name, state.overlay.p2name) == ("Alice", "Bob")
    assert (state.overlay.p1score, state.overlay.p2score) == (0, 0)
    assert (applied.character1, applied.character2) == ("Jin", "")
    assert state.players == ["Alice", "Bob"]
    assert state.characters == ["Jin"]
    assert state.player_characters == {"alice": "Jin"}


def test_the_overlay_description_falls_back_to_the_set_event_name():
    state = ProjectState()
    service, _client = service_with_sets([bracket_set(set_id="1", event="Tekken 8 Singles")])
    service.fetch_sets(SLUG, state)

    service.apply_set_to_overlay(service.current_sets()[0].label, state)

    assert state.overlay.description == "Tekken 8 Singles"


def test_an_already_typed_overlay_description_is_kept():
    state = ProjectState()
    state.overlay.description = "Grand Finals, day two"
    service, _client = service_with_sets([bracket_set(set_id="1", event="Tekken 8")])
    service.fetch_sets(SLUG, state)

    service.apply_set_to_overlay(service.current_sets()[0].label, state)

    assert state.overlay.description == "Grand Finals, day two"


def test_an_observed_overlay_character_beats_the_remembered_default():
    state = ProjectState(player_characters={"alice": "Jin", "bob": "King"})
    state.overlay.p1name = "Alice"
    service, _client = service_with_sets([bracket_set(set_id="1", player1="Alice", player2="Bob")])
    service.fetch_sets(SLUG, state)
    label = service.current_sets()[0].label

    applied = service.apply_set_to_overlay(label, state, current_character1="Reina")

    assert (applied.character1, applied.character2) == ("Reina", "King")
    assert state.player_characters == {"alice": "Reina", "bob": "King"}
    assert state.characters == ["King", "Reina"]


def test_applying_a_set_to_a_match_writes_the_players_and_the_round():
    state = ProjectState(player_characters={"alice": "Jin", "bob": "King"})
    match = MatchSegment(
        start=120.0, end=180.0, player1="Someone", player2="Else", round_name="Old"
    )
    service, _client = service_with_sets(
        [bracket_set(set_id="1", event="Tekken 8", round_name="Winners Semi-Final", player1="Alice", player2="Bob")]
    )
    service.fetch_sets(SLUG, state)
    label = service.current_sets()[0].label

    applied = service.apply_set_to_match(label, state, match)

    assert applied.match is match
    assert applied.label == label
    assert (match.player1, match.player2) == ("Alice", "Bob")
    assert (match.character1, match.character2) == ("Jin", "King")
    assert match.round_name == "Winners Semi-Final"
    assert applied.event_name == "Tekken 8" == state.event_name
    assert applied.kept_observed_players == ()
    # The outgoing opponents leave the row and never join the player list: a bracket
    # set says who is playing now, and "Someone"/"Else" were somebody else's guess.
    assert state.players == ["Alice", "Bob"]
    assert state.characters == ["Jin", "King"]
    assert state.player_characters == {"alice": "Jin", "bob": "King"}


def test_a_match_keep_is_reported_only_for_a_real_substitution():
    state = ProjectState(player_characters={"alice": "Jin", "bob": "King"})
    match = MatchSegment(start=0.0)
    service, _client = service_with_sets([bracket_set(set_id="1", player1="Alice", player2="Bob")])
    service.fetch_sets(SLUG, state)
    label = service.current_sets()[0].label

    applied = service.apply_set_to_match(
        label,
        state,
        match,
        current_slots=({"player": "Alice", "character": "Reina"}, {"player": "Bob", "character": "King"}),
    )

    # Alice: the screen said Reina, the memory said Jin, and the screen won.
    # Bob: the screen agreed with the memory, so there is nothing to report.
    assert (match.character1, match.character2) == ("Reina", "King")
    assert applied.kept_observed_players == ("Alice",)
    assert state.player_characters == {"alice": "Reina", "bob": "King"}


def test_a_remembered_default_falling_through_is_never_reported_as_observed():
    state = ProjectState(player_characters={"alice": "Jin", "bob": "King"})
    match = MatchSegment(start=0.0)
    service, _client = service_with_sets([bracket_set(set_id="1", player1="Alice", player2="Bob")])
    service.fetch_sets(SLUG, state)

    applied = service.apply_set_to_match(service.current_sets()[0].label, state, match)

    assert (match.character1, match.character2) == ("Jin", "King")
    assert applied.kept_observed_players == ()


def test_the_characters_already_on_the_segment_are_an_observation():
    state = ProjectState()
    match = MatchSegment(start=0.0, player1="Alice", player2="Bob", character1="Reina", character2="Paul")
    service, _client = service_with_sets([bracket_set(set_id="1", player1="Alice", player2="Bob")])
    service.fetch_sets(SLUG, state)

    applied = service.apply_set_to_match(service.current_sets()[0].label, state, match)

    # Nothing was remembered for either player, so the segment's own characters win on
    # their own -- and both are reported, because a familiar name paired with an
    # unfamiliar character has to read as evidence rather than as a blank default.
    assert (match.character1, match.character2) == ("Reina", "Paul")
    assert applied.kept_observed_players == ("Alice", "Bob")
    assert state.player_characters == {"alice": "Reina", "bob": "Paul"}


def test_an_unknown_player_stays_unknown_rather_than_inventing_a_character():
    state = ProjectState()
    match = MatchSegment(start=0.0)
    service, _client = service_with_sets([bracket_set(set_id="1", player1="Alice", player2="Bob")])
    service.fetch_sets(SLUG, state)

    applied = service.apply_set_to_match(service.current_sets()[0].label, state, match)

    assert (match.character1, match.character2) == ("", "")
    assert applied.kept_observed_players == ()
    assert state.characters == []
    assert state.player_characters == {}


def test_applying_an_unknown_set_label_is_not_found():
    state = ProjectState()
    service, _client = service_with_sets([bracket_set(set_id="1")])
    service.fetch_sets(SLUG, state)

    with pytest.raises(BracketError) as overlay_error:
        service.apply_set_to_overlay(LABEL_ONE + " (2)", state)
    assert overlay_error.value.code == "set_not_found"
    assert overlay_error.value.status == 404

    with pytest.raises(BracketError) as match_error:
        service.apply_set_to_match("", state, MatchSegment(start=0.0))
    assert match_error.value.code == "set_not_found"

    assert state.player_characters == {}
    assert state.overlay.p1name == ""
    assert state.overlay.p1score == 0


def test_a_cleared_selection_no_longer_applies():
    state = ProjectState()
    service, _client = service_with_sets([bracket_set(set_id="1")], tournaments=[tournament(), other_tournament()])
    service.fetch_tournaments()
    service.fetch_sets(SLUG, state)
    label = service.current_sets()[0].label

    service.select_tournament("tournament/basement-brawl-5", state)

    with pytest.raises(BracketError) as excinfo:
        service.apply_set_to_overlay(label, state)
    assert excinfo.value.code == "set_not_found"


# ------------------------------------------------------------------- errors


def test_an_empty_token_is_refused_before_either_fetcher_runs():
    for token in ("", "   ", "\t"):
        client = FakeClient(tournaments=[tournament()], sets={SLUG: [bracket_set()]})
        service = make_service(client, token=token)

        with pytest.raises(BracketError) as tournaments_error:
            service.fetch_tournaments()
        assert tournaments_error.value.code == "credentials_unavailable"
        assert tournaments_error.value.status == 503

        with pytest.raises(BracketError) as sets_error:
            service.fetch_sets(SLUG, ProjectState())
        assert sets_error.value.code == "credentials_unavailable"
        assert sets_error.value.status == 503

        assert client.tournament_calls == [] and client.set_calls == []


def test_a_provider_failure_never_repeats_the_token():
    leaking = StartggError("start.gg returned HTTP 401: Bearer {} rejected".format(TOKEN))
    client = FakeClient(sets={SLUG: [bracket_set()]})
    client.fail_sets = leaking
    service = make_service(client)

    with pytest.raises(BracketError) as excinfo:
        service.fetch_sets(SLUG, ProjectState())

    error = excinfo.value
    assert error.code == "bracket_fetch_failed"
    assert error.status == 502
    assert TOKEN not in str(error)
    assert "401" not in str(error)
    assert error.__cause__ is leaking


def test_a_tournament_failure_and_an_unexpected_one_are_both_fetch_failures():
    for failure in (StartggError("Could not fetch start.gg bracket: timeout"), RuntimeError("boom %s" % TOKEN)):
        client = FakeClient()
        client.fail_tournaments = failure
        service = make_service(client)
        with pytest.raises(BracketError) as excinfo:
            service.fetch_tournaments()
        assert excinfo.value.code == "bracket_fetch_failed"
        assert excinfo.value.status == 502
        assert TOKEN not in str(excinfo.value)

        client_two = FakeClient()
        client_two.fail_sets = failure
        service_two = make_service(client_two)
        with pytest.raises(BracketError) as sets_excinfo:
            service_two.fetch_sets(SLUG, ProjectState())
        assert sets_excinfo.value.code == "bracket_fetch_failed"
        assert TOKEN not in str(sets_excinfo.value)


def test_the_token_is_passed_to_the_fetchers_and_never_stored():
    state = ProjectState()
    client = FakeClient(tournaments=[tournament()], sets={SLUG: [bracket_set()]})
    service = make_service(client)

    service.fetch_tournaments()
    service.fetch_sets("basement-brawl-4", state)

    assert client.tournament_calls == [TOKEN]
    assert client.set_calls == [(TOKEN, SLUG)]
    assert TOKEN not in [value for value in service.__dict__.values() if isinstance(value, str)]


def test_no_error_message_quotes_an_upstream_detail():
    client = FakeClient()
    client.fail_sets = StartggError("detail naming C:\\Users\\kwtekken\\Videos")
    service = make_service(client)

    with pytest.raises(BracketError) as excinfo:
        service.fetch_sets(SLUG, ProjectState())

    assert "kwtekken" not in str(excinfo.value)
    assert "Videos" not in str(excinfo.value)


def test_the_error_carries_a_code_a_status_and_the_message():
    error = BracketError(404, "set_not_found", "No start.gg set matches that label.")

    assert isinstance(error, Exception)
    assert error.code == "set_not_found"
    assert error.status == 404
    assert str(error) == error.message == "No start.gg set matches that label."


def test_every_frozen_code_and_status_pair_is_reachable():
    pairs = {
        "credentials_unavailable": 503,
        "invalid_tournament_slug": 422,
        "bracket_fetch_failed": 502,
        "tournament_not_found": 404,
        "set_not_found": 404,
    }
    seen = set()
    state = ProjectState()

    no_token = make_service(FakeClient(), token="")
    try:
        no_token.fetch_tournaments()
    except BracketError as exc:
        seen.add((exc.code, exc.status))
    empty_slug = make_service(FakeClient())
    try:
        empty_slug.fetch_sets("", state)
    except BracketError as exc:
        seen.add((exc.code, exc.status))
    client = FakeClient()
    client.fail_sets = StartggError("nope")
    try:
        make_service(client).fetch_sets(SLUG, state)
    except BracketError as exc:
        seen.add((exc.code, exc.status))
    try:
        make_service(FakeClient()).select_tournament("nope", state)
    except BracketError as exc:
        seen.add((exc.code, exc.status))
    service = service_with_sets([bracket_set()])[0]
    service.fetch_sets(SLUG, state)
    try:
        service.apply_set_to_overlay("nope", state)
    except BracketError as exc:
        seen.add((exc.code, exc.status))

    assert seen == {(code, status) for code, status in pairs.items()}


# ------------------------------------------------------------ module shape


def test_the_value_types_are_frozen():
    entry = LabeledSet(label="a", bracket_set=bracket_set())
    round_group = BracketRoundGroup(round_name="a", sets=(entry,))
    section = BracketSectionGroup(section_name="Winners", rounds=(round_group,))
    event = BracketEventGroup(event_name="Tekken 8", sections=(section,))
    state = ProjectState()
    overlay = AppliedOverlaySet(overlay=state.overlay, character1="", character2="", label="a")
    match = AppliedMatchSet(match=MatchSegment(start=0.0), event_name="", label="a", kept_observed_players=())

    for value, field, replacement in (
        (entry, "label", "b"),
        (entry, "bracket_set", None),
        (round_group, "sets", ()),
        (section, "rounds", ()),
        (event, "sections", ()),
        (overlay, "label", "b"),
        (overlay, "character1", "Jin"),
        (match, "kept_observed_players", ()),
        (match, "event_name", "Tekken 8"),
    ):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(value, field, replacement)
    assert dataclasses.is_dataclass(entry) and dataclasses.is_dataclass(match)


def test_the_service_keeps_no_module_level_state():
    locks = (
        type(threading.Lock()),
        type(threading.RLock()),
        type(threading.Condition()),
        type(threading.Semaphore()),
        type(threading.Event()),
    )
    for name, value in vars(brackets_module).items():
        if name.startswith("__"):
            continue
        assert not isinstance(value, (BracketService, BracketError) + locks), (
            "{} is module-level state".format(name)
        )
        assert not isinstance(value, (dict, list, set)), (
            "{} is a mutable module-level container".format(name)
        )
    assert callable(BracketService)


def _imported_modules():
    tree = ast.parse(Path(brackets_module.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module)
    return imported


def test_the_service_imports_only_the_standard_library_models_util_and_the_client():
    imported = _imported_modules()
    allowed = {
        "__future__",
        "dataclasses",
        "re",
        "tekken_vod_helper.models",
        "tekken_vod_helper.startgg_client",
        "tekken_vod_helper.util",
        "typing",
    }

    assert "tekken_vod_helper.startgg_client" in imported
    assert "tekken_vod_helper.util" in imported
    assert sorted(imported - allowed) == []


def test_the_service_reaches_the_network_only_through_injected_functions():
    imported = _imported_modules()
    for name in ("urllib", "http", "socket", "requests", "graphql", "threading", "subprocess", "time", "random"):
        assert not any(module == name or module.startswith(name + ".") for module in imported), name
    source = Path(brackets_module.__file__).read_text(encoding="utf-8")
    for never in ("tkinter", "customtkinter", "ImageTk", "import vlc", "time.sleep", "urlopen"):
        assert never not in source, never


def test_the_service_never_imports_the_controller_or_the_http_layer():
    imported = _imported_modules()
    for module in imported:
        assert module != "tekken_vod_helper.app" and not module.startswith("tekken_vod_helper.app."), module
        assert module != "tekken_vod_helper.server" and not module.startswith("tekken_vod_helper.server."), module
        assert module != "tkinter" and module != "vlc", module


# --------------------------------------------------------------- headless import


def _run_blocked(body, blocked):
    source = """
import sys


class _DependencyBlocker:
    def __init__(self, blocked):
        self._blocked = frozenset(blocked)
        self._prefixed = ("tkinter.",)

    def find_spec(self, name, path=None, target=None):
        if name in self._blocked or name.startswith(self._prefixed):
            raise ImportError("blocked by tests/services/test_brackets.py: " + name)
        return None


sys.meta_path.insert(0, _DependencyBlocker(%r))
""" % (list(blocked),)
    return subprocess.run(
        [sys.executable, "-c", source + "\n" + body],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )


def _assert_ok(result):
    assert result.returncode == 0, (
        "subprocess failed with %s\nstdout:\n%s\nstderr:\n%s"
        % (result.returncode, result.stdout, result.stderr)
    )
    assert result.stdout.strip().splitlines()[-1] == "OK", result.stdout


_USE_THE_SERVICE = """
import importlib, sys

brackets = importlib.import_module('tekken_vod_helper.services.brackets')
from tekken_vod_helper.models import MatchSegment, ProjectState
from tekken_vod_helper.startgg_client import BracketSet, TournamentSummary

sets = [
    BracketSet('1', 'Tekken 8', 'Winners Round 1', 'Alice', 'Bob', 2, 1, identifier='A'),
    BracketSet('2', 'Tekken 8', 'Winners Round 1', 'Alice', 'Bob', 2, 1, identifier='B'),
    BracketSet('3', 'Tekken 8', 'Losers Round 1', 'Cara', 'Drew', 3, 1),
    BracketSet('4', 'Tekken 8', 'Grand Final', 'TBD', 'TBD', 1, 2),
]
seen = []


def fake_tournaments(token):
    seen.append(('tournaments', token))
    return [TournamentSummary('Basement Brawl 4', 'tournament/bb')]


def fake_sets(token, slug):
    seen.append(('sets', token, slug))
    return list(sets)


state = ProjectState()
service = brackets.BracketService(lambda: 'a-token', tournaments_fetcher=fake_tournaments,
                                  sets_fetcher=fake_sets)
tournaments = service.fetch_tournaments()
picked, nothing = service.select_tournament(tournaments[0].label, state)
assert picked.label == 'Basement Brawl 4 (tournament/bb)'
assert nothing == () and service.current_sets() == ()
assert state.event_name == 'Basement Brawl 4'
loaded = service.fetch_sets('bb', state)
assert [item.label for item in loaded] == [
    'Tekken 8 - Winners Round 1 - Alice vs Bob',
    'Tekken 8 - Winners Round 1 - Alice vs Bob (2)',
    'Tekken 8 - Losers Round 1 - Cara vs Drew',
    'Tekken 8 - Grand Final - TBD vs TBD',
]
assert service.fetch_sets('tournament/bb', state) == loaded
assert seen == [('tournaments', 'a-token'), ('sets', 'a-token', 'tournament/bb')]
assert state.players == ['Alice', 'Bob', 'Cara', 'Drew', 'TBD']
sections = {}
for group in service.grouped_sets():
    for section in group.sections:
        sections[section.section_name] = [round_group.round_name for round_group in section.rounds]
assert sections == {'Winners': ['Winners Round 1', 'Grand Final'], 'Losers': ['Losers Round 1']}
applied = service.apply_set_to_overlay(loaded[0].label, state)
assert applied.label == loaded[0].label and applied.overlay.p1name == 'Alice'
assert (applied.overlay.p1score, applied.overlay.p2score) == (0, 0)
match_applied = service.apply_set_to_match(loaded[2].label, state, MatchSegment(start=1.0))
assert match_applied.match.player1 == 'Cara'
assert match_applied.event_name == 'Basement Brawl 4'
assert brackets.set_state_label(2) == 'Active'
try:
    brackets.BracketService(lambda: '', tournaments_fetcher=fake_tournaments,
                            sets_fetcher=fake_sets).fetch_tournaments()
except brackets.BracketError as exc:
    assert (exc.code, exc.status) == ('credentials_unavailable', 503)
else:
    raise AssertionError('an empty token was accepted')
assert 'tekken_vod_helper.app' not in sys.modules, sorted(
    name for name in sys.modules if name.startswith('tekken_vod_helper'))
assert 'tekken_vod_helper.server' not in sys.modules, sorted(sys.modules)
print('OK')
"""


def test_the_service_imports_with_gui_dependencies_blocked():
    _assert_ok(_run_blocked(_USE_THE_SERVICE, BLOCKED_GUI))


def test_the_service_needs_no_http_layer_or_legacy_controller():
    _assert_ok(_run_blocked(_USE_THE_SERVICE, BLOCKED_WEB + BLOCKED_GUI))


def test_the_service_is_its_own_module():
    assert (REPO_ROOT / "tekken_vod_helper" / "services" / "brackets.py").is_file()
    assert brackets_module.__name__ == "tekken_vod_helper.services.brackets"
    assert brackets_module.__package__ == "tekken_vod_helper.services"


def test_the_package_init_still_exports_nothing():
    # The contract makes re-exports optional and files.py/projects.py set the
    # convention of importing the module, so this packet must not silently change it.
    init = (REPO_ROOT / "tekken_vod_helper" / "services" / "__init__.py").read_text(encoding="utf-8")
    assert "brackets" not in init.split('"""', 2)[-1]
