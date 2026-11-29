"""Packet 08 -- match editing with stable runtime IDs that never reach disk.

Everything here drives the Python API in :mod:`tekken_vod_helper.services.editing`: one
session over a plain ``ProjectState`` built by the test. No widgets, no HTTP, no Tk and
no free-running time; nothing in this module imports ``tekken_vod_helper.app``
in-process, and the two headless checks run in a child interpreter so a GUI or web
dependency taken at import time fails there rather than passing by accident here.

The contract these checks hold to:

* A session numbers the matches it was handed in sorted-start order (``m_0001``,
  ``m_0002``, ...) and keeps that numbering while the operator works: an edit, a swap,
  a detail change, a deletion or a start-time reorder never renumbers the matches that
  survive, and an issued ID is never handed to a second match.
* The IDs live in the session only. Neither ``export_matches_json`` nor the legacy
  ``MatchSegment.to_dict`` carries one, so a saved project keeps the shape it always
  had, and a fresh session rebuilds a mapping over the reloaded list.
* Marking a start refuses a time within 0.25s of a start that already exists, closes
  the immediately preceding open match, and inserts in sorted order.
* Setting a start or an end parses timestamp text, rejects non-finite or negative
  times, clamps to a known duration, and refuses an end that is no longer after its own
  start. Every refusal leaves the state and the ID mapping untouched.
* A raw JSON import replaces the whole match list and mints new IDs, or fails as
  ``invalid_match_json`` having changed nothing at all.
* Every ``EditingError`` carries a status, a stable code and fixed text naming no path,
  no raw JSON and no widget.
"""

import ast
import copy
import dataclasses
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tekken_vod_helper.models import MatchSegment, ProjectState
from tekken_vod_helper.services import editing as editing_module
from tekken_vod_helper.services.editing import (
    EditingError,
    EditingSession,
    ManagedMatch,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

#: The GUI dependencies a headless service import must never need (the same list as
#: tests/services/test_projects.py, repeated so this contract stays independent).
BLOCKED_GUI = ("tkinter", "customtkinter", "vlc", "PIL.ImageTk")

#: The HTTP layer belongs to ``server/``: a service has to work with none of it.
BLOCKED_WEB = ("fastapi", "starlette", "pydantic", "uvicorn")

#: An ID no session in these tests ever issued.
NO_ID = "m_9999"

#: Every key a legacy match object has ever been written with. A runtime ID would show
#: up as one more, which is exactly the thing this packet is not allowed to do.
LEGACY_MATCH_KEYS = {
    "start", "end", "player1", "player2", "character1", "character2",
    "round_name", "notes", "recovery", "review",
}

#: The flat fields a details edit may touch.
DETAIL_FIELDS = ("player1", "player2", "character1", "character2", "round_name", "notes")

#: What each of them holds before a test changes any of them.
DETAIL_DEFAULTS = {
    "player1": "Arslan", "player2": "Jamie", "character1": "Jin", "character2": "Nina",
    "round_name": "GF", "notes": "old",
}

#: A ``MM:SS`` whose minutes field is long enough to overflow the int-to-float conversion
#: inside ``parse_timestamp``, and an ``int`` past float range. Both raise OverflowError
#: from the standard library, which is not the ValueError a caller would brace for, so
#: neither is allowed to escape the service boundary as anything but the frozen code.
HUGE_TIMESTAMP_TEXT = "9" * 400 + ":00"
HUGE_TIME_INT = 10 ** 400


# --------------------------------------------------------------------- helpers


def segment_at(start, **kwargs):
    return MatchSegment(start=float(start), **kwargs)


def full_segment(start=10.0, **overrides):
    """A segment with every detail field filled, so a blank is never mistaken for a clear."""
    fields = dict(DETAIL_DEFAULTS)
    fields.update(overrides)
    return segment_at(start, **fields)


def state_with(matches=(), **kwargs):
    """A ``ProjectState`` holding ``matches`` (numbers or segments) and nothing else."""
    state = ProjectState(**kwargs)
    state.matches = [
        item if isinstance(item, MatchSegment) else segment_at(item) for item in matches
    ]
    return state


def session_for(state, **kwargs):
    return EditingSession(state, **kwargs)


def session_with(*starts, duration=0.0, **kwargs):
    """A session over a state holding one open match per start time."""
    return EditingSession(state_with(starts, duration=duration), **kwargs)


def pairs(session):
    """``[(match_id, start), ...]`` in the order the session reports."""
    return [(item.match_id, item.segment.start) for item in session.list_matches()]


def id_by_start(session):
    """The start time -> runtime ID view, which says "this match", not "this slot"."""
    return {start: match_id for match_id, start in pairs(session)}


def starts(session):
    return [start for _, start in pairs(session)]


def snapshot(state):
    """Everything a refused edit is not allowed to have changed."""
    return {
        "state": copy.deepcopy(state.to_dict()),
        "matches": [[getattr(match, field) for field in DETAIL_FIELDS]
                    for match in state.matches],
    }


def assert_unchanged(state, before):
    after = snapshot(state)
    assert after["state"] == before["state"]
    assert after["matches"] == before["matches"]


def expect_error(call, code, status):
    """Run ``call``, returning the ``EditingError`` it had to raise."""
    with pytest.raises(EditingError) as excinfo:
        call()
    assert excinfo.value.code == code, str(excinfo.value)
    assert excinfo.value.status == status
    return excinfo.value


# ------------------------------------------------------- the ID mapping itself


def test_a_session_numbers_matches_in_sorted_start_order():
    state = state_with([30.0, 10.0, 20.0])
    session = session_for(state)
    by_start = {match.start: match for match in state.matches}

    assert pairs(session) == [("m_0001", 10.0), ("m_0002", 20.0), ("m_0003", 30.0)]
    assert isinstance(session.list_matches(), tuple)
    assert session.get_match("m_0001").segment is by_start[10.0]
    assert session.get_match("m_0003").segment is by_start[30.0]
    assert session.state is state


def test_the_prefix_is_the_caller_s_choice_and_ids_stay_unique():
    session = session_with(1.0, 2.0, id_prefix="match-")
    issued = [match_id for match_id, _ in pairs(session)]

    assert issued == ["match-0001", "match-0002"]
    assert len(set(issued)) == 2


def test_an_empty_project_is_a_session_with_nothing_to_address():
    session = session_with()

    assert session.list_matches() == ()
    expect_error(lambda: session.get_match(NO_ID), "match_not_found", 404)


def test_two_sessions_share_nothing():
    first = session_with(10.0, 20.0)
    second = session_with(10.0, 20.0)

    assert pairs(first) == pairs(second)
    assert first.get_match("m_0001").segment is not second.get_match("m_0001").segment

    first.delete_match("m_0002")
    first.mark_start(90.0)

    assert pairs(second) == [("m_0001", 10.0), ("m_0002", 20.0)]


def test_an_edit_never_reissues_an_id_the_session_already_handed_out():
    session = session_with(10.0, 60.0)
    retired = id_by_start(session)[60.0]

    session.delete_match(retired)
    revived = session.mark_start(80.0)

    assert revived.match_id != retired
    expect_error(lambda: session.get_match(retired), "match_not_found", 404)


@pytest.mark.parametrize(
    "call",
    [
        lambda session, bad: session.get_match(bad),
        lambda session, bad: session.set_start(bad, 5.0),
        lambda session, bad: session.set_end(bad, 15.0),
        lambda session, bad: session.update_details(bad, notes="x"),
        lambda session, bad: session.swap_players(bad),
        lambda session, bad: session.delete_match(bad),
        lambda session, bad: session.character_for_player("Jin", bad),
    ],
    ids=["get", "set_start", "set_end", "details", "swap", "delete", "character"],
)
def test_an_unknown_id_is_match_not_found_everywhere(call):
    session = session_with(10.0, 20.0)

    expect_error(lambda: call(session, NO_ID), "match_not_found", 404)


def test_an_addressed_edit_returns_the_match_it_touched():
    session = session_with(10.0, 20.0)
    before = id_by_start(session)

    item = session.get_match(before[20.0])
    edited = session.set_end(before[20.0], 25.0)

    assert isinstance(item, ManagedMatch)
    assert isinstance(edited, ManagedMatch)
    assert edited.match_id == item.match_id == before[20.0]
    assert edited.segment is item.segment
    assert edited.segment.start == 20.0 and edited.segment.end == 25.0


# ------------------------------------------------------------------ mark_start


def test_marking_a_start_near_an_existing_one_is_refused():
    session = session_with(10.0)

    for candidate in (10.0, 10.2, 10.249, 9.8, 9.751):
        expect_error(lambda: session.mark_start(candidate), "match_duplicate_start", 409)

    assert starts(session) == [10.0]


def test_marking_a_start_a_quarter_second_away_is_allowed():
    session = session_with(10.0)

    session.mark_start(9.75)
    session.mark_start(10.25)

    assert starts(session) == [9.75, 10.0, 10.25]


def test_a_refused_start_closes_nothing_and_adds_nothing():
    state = state_with([10.0])
    session = session_for(state)
    before = snapshot(state)

    expect_error(lambda: session.mark_start(10.1), "match_duplicate_start", 409)

    assert state.matches[0].end is None
    assert pairs(session) == [("m_0001", 10.0)]
    assert_unchanged(state, before)


def test_marking_a_start_closes_the_open_match_before_it():
    state = state_with([10.0, 60.0])
    session = session_for(state)

    created = session.mark_start(40.0)
    by_start = {match.start: match for match in state.matches}

    assert created.segment.end is None
    assert by_start[10.0].end == 40.0
    assert by_start[60.0].end is None
    assert starts(session) == [10.0, 40.0, 60.0]


def test_marking_a_start_leaves_an_explicit_end_alone():
    state = state_with([segment_at(10.0, end=15.5), segment_at(60.0)])
    session = session_for(state)

    session.mark_start(12.0)
    by_start = {match.start: match for match in state.matches}

    assert by_start[10.0].end == 15.5
    assert starts(session) == [10.0, 12.0, 60.0]


def test_marking_the_first_start_closes_nothing():
    state = state_with([10.0, 60.0])
    session = session_for(state)

    created = session.mark_start(2.0)
    by_start = {match.start: match for match in state.matches}

    assert created.segment.end is None
    assert by_start[10.0].end is None
    assert by_start[60.0].end is None
    assert starts(session) == [2.0, 10.0, 60.0]


def test_marking_a_start_rounds_to_three_decimals():
    session = session_with(1000.0)

    assert session.mark_start(10.123456).segment.start == 10.123


def test_marking_a_start_keeps_every_existing_id():
    session = session_with(10.0, 60.0)
    before = id_by_start(session)

    created = session.mark_start(40.0)
    after = id_by_start(session)

    assert after[10.0] == before[10.0]
    assert after[60.0] == before[60.0]
    assert created.match_id == after[40.0]
    assert created.match_id not in set(before.values())
    assert len(set(after.values())) == 3


@pytest.mark.parametrize(
    "candidate",
    [float("nan"), float("inf"), float("-inf"), -1.0, -0.001, None, [1.0], {"start": 1.0},
     HUGE_TIMESTAMP_TEXT, HUGE_TIME_INT],
    ids=["nan", "inf", "-inf", "negative", "small-negative", "none", "list", "dict",
         "overflow-text", "overflow-int"],
)
def test_marking_a_start_needs_a_finite_non_negative_time(candidate):
    session = session_with(10.0)

    expect_error(lambda: session.mark_start(candidate), "invalid_timestamp", 422)
    assert starts(session) == [10.0]


def test_the_front_of_the_timeline_is_a_start_a_session_will_take():
    session = session_with(50.0)

    assert session.mark_start(0.0).segment.start == 0.0


def test_a_refused_time_never_quotes_what_the_caller_sent():
    session = session_with(10.0)
    messages = set()

    for candidate in (float("nan"), float("inf"), -1.0, "12:9999e9", None):
        error = expect_error(lambda value=candidate: session.mark_start(value),
                             "invalid_timestamp", 422)
        messages.add(error.message)
        assert "9999" not in error.message and "None" not in error.message
        assert "nan" not in error.message.lower()

    assert len(messages) == 1


def test_a_non_object_import_row_says_no_more_than_the_list_itself():
    session = session_with(10.0)

    shape = expect_error(lambda: session.import_matches_json("[1]"), "invalid_match_json", 422)
    times = expect_error(lambda: session.import_matches_json('[{"start": "not a time"}]'),
                         "invalid_match_json", 422)

    assert shape.message == times.message
    assert "not a time" not in times.message
    assert "{" not in shape.message and "[" not in shape.message


def test_the_project_list_itself_is_kept_in_start_order():
    """``sorted_matches`` would hide an unsorted ``matches``; the saved file would not."""
    state = state_with([10.0, 20.0, 30.0])
    session = session_for(state)
    session.set_start("m_0003", 5.0)

    assert [match.start for match in state.matches] == [5.0, 10.0, 20.0]

    session.mark_start(15.0)
    assert [match.start for match in state.matches] == [5.0, 10.0, 15.0, 20.0]

    session.import_matches_json(json.dumps([{"start": 7.0}, {"start": 3.0}]))
    assert [match.start for match in state.matches] == [3.0, 7.0]


# ------------------------------------------------------------------- set_start


def test_moving_a_start_across_the_list_keeps_every_id():
    session = session_with(10.0, 20.0, 30.0)
    before = id_by_start(session)

    moved = session.set_start(before[30.0], 5.0)
    after = id_by_start(session)

    assert after == {5.0: before[30.0], 10.0: before[10.0], 20.0: before[20.0]}
    assert moved.match_id == before[30.0]
    assert starts(session) == [5.0, 10.0, 20.0]

    back = session.set_start(after[5.0], 25.0)

    assert back.match_id == before[30.0]
    assert starts(session) == [10.0, 20.0, 25.0]
    assert id_by_start(session)[25.0] == before[30.0]


def test_moving_a_start_accepts_timestamp_text():
    session = session_with(10.0, 60.0)

    moved = session.set_start("m_0001", "00:01:30")

    assert moved.segment.start == 90.0
    assert starts(session) == [60.0, 90.0]


def test_the_text_boundary_differs_between_the_two_entry_points():
    """``mark_start`` converts with ``float()``; the setters parse timestamp text.

    The contract hands ``parse_timestamp`` to set_start and set_end and gives mark_start a
    number, so one string can be a usable time in a method and not in the other: "1:30" is
    90 seconds to a setter and an error to a mark, "1_2" is 12.0 to a mark (Python's own
    underscore leniency) and an error to a setter, and a blank field is 0.0 to a setter
    because that is what ``parse_timestamp`` answers. Pinned as measured, because packet
    09's DTO has to decide which of the two a text field means.
    """
    marking = session_with(100.0)
    assert marking.mark_start("12").segment.start == 12.0
    assert session_with(100.0).mark_start("1_2").segment.start == 12.0
    expect_error(lambda: marking.mark_start("00:01:00"), "invalid_timestamp", 422)

    typed = session_with(100.0)
    assert typed.set_start("m_0001", "1:30").segment.start == 90.0
    expect_error(lambda: typed.set_start("m_0001", "1_2"), "invalid_timestamp", 422)
    assert typed.set_start("m_0001", "").segment.start == 0.0


def test_moving_a_start_is_rounded_and_clamped_to_a_known_duration():
    session = session_with(10.0, duration=100.0)

    assert session.set_start("m_0001", 500.0).segment.start == 100.0
    assert session.set_start("m_0001", 12.34567).segment.start == 12.346


def test_with_no_known_duration_a_start_is_not_capped():
    session = session_with(10.0)

    assert session.set_start("m_0001", 99999.0).segment.start == 99999.0


def test_moving_a_start_past_its_own_explicit_end_is_refused():
    state = state_with([segment_at(10.0, end=15.0)])
    session = session_for(state)
    before = snapshot(state)

    expect_error(lambda: session.set_start("m_0001", 15.0), "invalid_timestamp", 422)
    expect_error(lambda: session.set_start("m_0001", 20.0), "invalid_timestamp", 422)

    assert state.matches[0].start == 10.0 and state.matches[0].end == 15.0
    assert pairs(session) == [("m_0001", 10.0)]
    assert_unchanged(state, before)


def test_a_match_still_being_watched_can_move_anywhere():
    state = state_with([segment_at(10.0), segment_at(60.0, end=70.0)])
    session = session_for(state)

    moved = session.set_start("m_0001", 65.0)

    assert moved.segment.end is None
    assert starts(session) == [60.0, 65.0]


@pytest.mark.parametrize(
    "candidate",
    [float("nan"), float("inf"), float("-inf"), -1.0, "abc", "0:-5", None, [],
     HUGE_TIMESTAMP_TEXT, HUGE_TIME_INT],
    ids=["nan", "inf", "-inf", "negative", "junk", "negative-text", "none", "list",
         "overflow-text", "overflow-int"],
)
def test_moving_a_start_refuses_an_unusable_time(candidate):
    state = state_with([10.0, 60.0])
    session = session_for(state)
    before = snapshot(state)

    expect_error(lambda: session.set_start("m_0001", candidate), "invalid_timestamp", 422)

    assert_unchanged(state, before)
    assert pairs(session) == [("m_0001", 10.0), ("m_0002", 60.0)]


# --------------------------------------------------------------------- set_end


def test_setting_an_end_keeps_the_id_and_the_order():
    session = session_with(10.0, 60.0)
    before = id_by_start(session)

    edited = session.set_end(before[10.0], 12.5)

    assert edited.match_id == before[10.0]
    assert edited.segment.end == 12.5
    assert id_by_start(session) == before


def test_setting_an_end_accepts_timestamp_text_and_rounds():
    session = session_with(10.0)

    assert session.set_end("m_0001", "00:00:45").segment.end == 45.0
    assert session.set_end("m_0001", 45.98765).segment.end == 45.988


def test_setting_an_end_clamps_to_a_known_duration():
    session = session_with(10.0, duration=100.0)

    assert session.set_end("m_0001", 500.0).segment.end == 100.0


def test_an_open_match_can_be_closed_and_opened_again():
    state = state_with([segment_at(10.0, end=20.0)])
    session = session_for(state)

    assert session.set_end("m_0001", None).segment.end is None
    assert session.set_end("m_0001", "   ").segment.end is None
    assert session.set_end("m_0001", "").segment.end is None
    assert session.set_end("m_0001", 20.0).segment.end == 20.0


@pytest.mark.parametrize("candidate", [10.0, 9.999, "00:00:10"], ids=["equal", "before", "text"])
def test_an_end_must_be_after_its_own_start(candidate):
    state = state_with([segment_at(10.0, end=20.0)])
    session = session_for(state)
    before = snapshot(state)

    expect_error(lambda: session.set_end("m_0001", candidate), "invalid_timestamp", 422)

    assert state.matches[0].end == 20.0
    assert_unchanged(state, before)


@pytest.mark.parametrize(
    "candidate",
    [float("nan"), float("inf"), float("-inf"), -1.0, "abc", {}, [],
     HUGE_TIMESTAMP_TEXT, HUGE_TIME_INT],
    ids=["nan", "inf", "-inf", "negative", "junk", "dict", "list",
         "overflow-text", "overflow-int"],
)
def test_setting_an_end_refuses_an_unusable_time(candidate):
    state = state_with([segment_at(10.0, end=20.0)])
    session = session_for(state)
    before = snapshot(state)

    expect_error(lambda: session.set_end("m_0001", candidate), "invalid_timestamp", 422)

    assert_unchanged(state, before)


def test_a_time_that_overflows_a_float_is_refused_and_changes_nothing():
    """A huge ``MM:SS`` makes ``parse_timestamp`` raise OverflowError, not ValueError.

    ``int("9" * 400) * 60`` is an arbitrary-precision integer and the failure happens
    when that becomes a float, so the exception type is the one a caller would not have
    braced for. All three time-taking methods answer the frozen code instead, and none
    of them leaves a mark, a roster entry or an id behind.
    """
    state = state_with([10.0, 60.0], duration=100.0, players=["Jax"], characters=["Jin"])
    session = session_for(state)
    before = snapshot(state)
    before_ids = pairs(session)

    for candidate in (HUGE_TIMESTAMP_TEXT, HUGE_TIME_INT, "9" * 400):
        for call in (lambda value=candidate: session.set_start("m_0001", value),
                     lambda value=candidate: session.set_end("m_0001", value),
                     lambda value=candidate: session.mark_start(value)):
            error = expect_error(call, "invalid_timestamp", 422)
            assert "9999" not in error.message

    assert_unchanged(state, before)
    assert pairs(session) == before_ids
    assert state.players == ["Jax"] and state.characters == ["Jin"]


# ---------------------------------------------------------------- delete_match


def test_deleting_returns_the_removed_match_and_keeps_the_rest_numbered():
    session = session_with(10.0, 20.0, 30.0)
    before = id_by_start(session)

    removed = session.delete_match(before[20.0])
    after = id_by_start(session)

    assert isinstance(removed, ManagedMatch)
    assert (removed.match_id, removed.segment.start) == (before[20.0], 20.0)
    assert after == {10.0: before[10.0], 30.0: before[30.0]}
    expect_error(lambda: session.get_match(before[20.0]), "match_not_found", 404)


def test_a_project_may_be_cut_down_to_one_match_but_not_past_it():
    session = session_with(10.0, 20.0)
    before = id_by_start(session)

    session.delete_match(before[10.0])
    expect_error(lambda: session.delete_match(before[20.0]), "cannot_delete_last_match", 409)

    assert pairs(session) == [(before[20.0], 20.0)]


def test_a_refused_delete_keeps_the_match_it_tried_to_take():
    state = state_with([10.0])
    session = session_for(state)
    before = snapshot(state)

    expect_error(lambda: session.delete_match("m_0001"), "cannot_delete_last_match", 409)

    assert_unchanged(state, before)
    assert pairs(session) == [("m_0001", 10.0)]


# ----------------------------------------------------------------- swap_players


def test_swapping_moves_both_names_and_both_characters():
    state = state_with(
        [full_segment(10.0)], players=["Jamie"], characters=["Nina"],
    )
    session = session_for(state)
    before = id_by_start(session)

    swapped = session.swap_players(before[10.0])
    match = swapped.segment

    assert swapped.match_id == before[10.0]
    assert (match.player1, match.character1) == ("Jamie", "Nina")
    assert (match.player2, match.character2) == ("Arslan", "Jin")
    assert (match.round_name, match.notes) == ("GF", "old")


def test_swapping_refreshes_the_roster_and_the_character_memory():
    state = state_with([segment_at(10.0, player1="Arslan", player2="Jamie",
                                   character1="Jin", character2="Nina")])
    state.player_characters["arslan"] = "Claudine"
    session = session_for(state)

    session.swap_players("m_0001")

    assert sorted(state.player_characters) == ["arslan", "jamie"]
    assert state.player_characters["arslan"] == "Jin"
    assert state.player_characters["jamie"] == "Nina"
    assert session.remembered_character("arslan") == "Jin"


# ---------------------------------------------------------------- update_details


def test_details_are_stripped_and_omitted_fields_stay_put():
    state = state_with([full_segment(10.0)])
    session = session_for(state)

    edited = session.update_details("m_0001", notes="  next set  ", round_name="  Block 3  ")
    match = edited.segment

    assert match.notes == "next set"
    assert match.round_name == "Block 3"
    for field in ("player1", "player2", "character1", "character2"):
        assert getattr(match, field) == DETAIL_DEFAULTS[field]


def test_an_empty_string_clears_a_field_rather_than_leaving_it_alone():
    state = state_with([full_segment(10.0)])
    session = session_for(state)

    edited = session.update_details("m_0001", character1="   ")

    assert edited.segment.character1 == ""


def test_details_update_the_player_and_character_rosters():
    state = state_with([segment_at(10.0)], players=["Jamie", "Old"], characters=["Nina"])
    session = session_for(state)

    session.update_details("m_0001", player1="  arslan ", player2="Jamie",
                           character1="Azucena", character2="Nina")

    assert state.players == ["arslan", "Jamie", "Old"]
    assert state.characters == ["Azucena", "Nina"]


def test_details_remember_a_character_under_its_normalized_player():
    state = state_with([segment_at(10.0)])
    state.player_characters["old"] = "Lars"
    session = session_for(state)

    session.update_details("m_0001", player1="  The   King  ", character1="  Jin  ",
                           player2="", character2="Unattached")

    assert state.player_characters == {"old": "Lars", "the king": "Jin"}
    assert session.remembered_character("THE KING") == "Jin"
    assert session.remembered_character("the      king") == "Jin"


def test_a_cleared_character_does_not_erase_the_remembered_one():
    state = state_with([segment_at(10.0, player1="Jax", character1="Jin")])
    state.player_characters["jax"] = "Jin"
    session = session_for(state)

    session.update_details("m_0001", player1="Jax", character1="")
    assert session.remembered_character("jax") == "Jin"

    session.update_details("m_0001", player1="Jax", character1="Claudine")
    assert session.remembered_character("jax") == "Claudine"


def test_details_never_renumber_the_matches_that_stay():
    session = session_with(10.0, 20.0)
    before = id_by_start(session)

    edited = session.update_details(before[10.0], notes="one of many")

    assert edited.match_id == before[10.0]
    assert id_by_start(session) == before


# ------------------------------------------------------- characters and memory


def test_remembered_character_reads_the_project_memory():
    state = state_with([10.0])
    state.player_characters = {"the king": "Jin"}
    session = session_for(state)

    assert session.remembered_character("The King") == "Jin"
    assert session.remembered_character("  THE    KING ") == "Jin"
    assert session.remembered_character("nobody") == ""


def test_an_observed_character_beats_a_remembered_one():
    state = state_with([segment_at(10.0, player1="Jax", character1="Azucena")])
    state.player_characters["jax"] = "Jin"
    session = session_for(state)

    assert session.character_for_player("Jax", "m_0001") == "Azucena"
    assert session.character_for_player("Jax") == "Jin"
    assert session.character_for_player(
        "Jax", slots=[{"player": "Jax", "character": "Claudine"}]) == "Claudine"
    assert session.character_for_player(
        "Jax", "m_0001",
        slots=[{"player": "Jax", "character": "Claudine"}]) == "Claudine"
    assert session.character_for_player("Nobody") == ""
    assert session.character_for_player("Nobody", "m_0001") == ""


def test_a_character_seen_on_an_unknown_side_is_not_evidence_about_a_name():
    state = state_with([10.0])
    state.player_characters["jax"] = "Jin"
    session = session_for(state)

    assert session.character_for_player(
        "Jax", slots=[{"player": "", "character": "Claudine"}]) == "Jin"
    assert session.character_for_player(
        "Nobody", slots=[{"player": "", "character": "Claudine"}]) == ""


# ------------------------------------------------------------ export and import


def test_export_is_the_legacy_match_list_without_any_runtime_id():
    state = state_with([segment_at(30.0, player1="Jamie"),
                        segment_at(10.0, end=12.0, notes="n")], duration=100.0)
    session = session_for(state)

    text = session.export_matches_json()
    payload = json.loads(text)

    assert text == json.dumps([match.to_dict() for match in state.sorted_matches()], indent=2)
    assert [item["start"] for item in payload] == [10.0, 30.0]
    assert all(set(item) <= LEGACY_MATCH_KEYS for item in payload)
    assert "m_0001" not in text and "match_id" not in text


def test_a_legacy_segment_dict_still_has_room_for_no_runtime_id():
    match = full_segment(1.0, end=2.0, recovery={"x": 1}, review={"y": 2})
    session = session_for(state_with([match]))

    assert set(match.to_dict()) == LEGACY_MATCH_KEYS
    assert "m_0001" not in json.dumps(match.to_dict())
    assert session.get_match("m_0001").segment is match


def test_import_replaces_the_list_and_issues_a_new_set_of_ids():
    state = state_with([10.0, 20.0, 30.0], players=["Jamie", "Old"], characters=["Nina"],
                       duration=1000.0)
    state.player_characters["old"] = "Jin"
    session = session_for(state)
    old_ids = set(id_by_start(session).values())

    text = json.dumps([
        {"start": 300.0, "player1": "Arslan", "character1": "Jin"},
        {"start": 100.0, "player2": "Jamie", "character2": "Nina", "end": 150.0},
    ])
    imported = session.import_matches_json(text)

    assert isinstance(imported, tuple)
    assert [item.segment.start for item in imported] == [100.0, 300.0]
    assert [item.match_id for item in imported] == [match_id for match_id, _ in pairs(session)]
    assert set(old_ids).isdisjoint(item.match_id for item in imported)
    for retired in old_ids:
        expect_error(lambda retired=retired: session.get_match(retired), "match_not_found", 404)
    assert imported[0].segment is state.matches[0]
    assert len(state.matches) == 2
    assert state.players == ["Arslan", "Jamie", "Old"]
    assert state.characters == ["Jin", "Nina"]
    assert state.player_characters == {"old": "Jin"}


def test_import_keeps_the_legacy_field_names_and_evidence_blocks():
    session = session_with(10.0)

    imported = session.import_matches_json(json.dumps([
        {"start_time": 5.0, "end_time": 9.0, "char1": "Jin", "round": "GF",
         "recovery": {"x": 1}, "review": {"y": 2}},
    ]))
    match = imported[0].segment

    assert (match.start, match.end) == (5.0, 9.0)
    assert (match.character1, match.round_name) == ("Jin", "GF")
    assert match.recovery == {"x": 1} and match.review == {"y": 2}


def test_export_then_import_round_trips_a_whole_match_list():
    state = state_with([full_segment(10.0, end=12.0), segment_at(40.0, player2="Jamie")])
    session = session_for(state)
    text = session.export_matches_json()

    reloaded = session_for(state_with([]))
    imported = reloaded.import_matches_json(text)

    assert [item.segment.to_dict() for item in imported] == json.loads(text)
    assert reloaded.export_matches_json() == text


BAD_MATCH_JSON = [
    pytest.param("not json at all", id="garbage"),
    pytest.param("", id="empty"),
    pytest.param('{"start": 1.0}', id="object-not-list"),
    pytest.param("null", id="null"),
    pytest.param('"Jin"', id="string"),
    pytest.param("5", id="number"),
    pytest.param("[1, 2]", id="numbers"),
    pytest.param('["m_0001"]', id="strings"),
    pytest.param('[{"start": 1.0}, "Jamie"]', id="one-bad-item"),
    pytest.param("[{\"start\": 1.0}, []]", id="list-item"),
    pytest.param('[{"start": NaN}]', id="nan-start"),
    pytest.param('[{"start": Infinity}]', id="inf-start"),
    pytest.param('[{"start": -Infinity}]', id="-inf-start"),
    pytest.param('[{"start": -1.0}]', id="negative-start"),
    pytest.param('[{"start": 0.0, "end": NaN}]', id="nan-end"),
    pytest.param('[{"start": 0.0, "end": Infinity}]', id="inf-end"),
    pytest.param('[{"start": 5.0, "end": -1.0}]', id="negative-end"),
    pytest.param('[{"start": 5.0, "end": 5.0}]', id="end-equals-start"),
    pytest.param('[{"start": 5.0, "end": 4.0}]', id="end-before-start"),
    pytest.param('[{"start": "not a time"}]', id="junk-start"),
    pytest.param('[{"start": 1.0, "end": "GF"}]', id="junk-end"),
    pytest.param('[{"start": [1.0]}]', id="list-start"),
    pytest.param('[{"start": %s}]' % ("9" * 400), id="overflow-int-start"),
    pytest.param('[{"start": 1e999}]', id="overflow-literal-start"),
    pytest.param('[{"start": 1.0, "end": %s}]' % ("9" * 400), id="overflow-int-end"),
    pytest.param('[{"start": 5.0}, {"start": NaN}]', id="bad-last-item"),
]


@pytest.mark.parametrize("text", BAD_MATCH_JSON)
def test_a_rejected_import_changes_no_state_and_no_ids(text):
    state = state_with([segment_at(10.0, end=12.0, player1="Jax", character1="Jin"),
                        full_segment(40.0, notes="keep")],
                       players=["Jax"], characters=["Jin"], duration=100.0)
    state.player_characters["jax"] = "Jin"
    session = session_for(state)
    before_state = copy.deepcopy(state.to_dict())
    before_export = session.export_matches_json()
    before_ids = pairs(session)

    error = expect_error(lambda: session.import_matches_json(text), "invalid_match_json", 422)

    assert isinstance(error, EditingError)
    assert state.to_dict() == before_state
    assert session.export_matches_json() == before_export
    assert pairs(session) == before_ids


def test_a_rejected_import_leaves_every_detail_field_alone():
    state = state_with([full_segment(10.0)])
    session = session_for(state)
    before = snapshot(state)

    expect_error(lambda: session.import_matches_json('[{"start": Infinity}, {"start": 1.0}]'),
                 "invalid_match_json", 422)

    assert_unchanged(state, before)


def test_a_rejected_import_names_no_path_and_no_json():
    secret = "/home/kwtekken/Videos/one.tvh.json"
    session = session_for(state_with([10.0], video_path=secret))

    with pytest.raises(EditingError) as excinfo:
        session.import_matches_json('{"video_path": "%s"}' % secret)

    message = str(excinfo.value)
    assert excinfo.value.code == "invalid_match_json"
    assert "video_path" not in message and "kwtekken" not in message
    assert "{" not in message and "\n" not in message


# ------------------------------------------------------------- the error shape


def test_every_frozen_code_and_status_is_reachable():
    session = session_with(10.0)
    cases = (
        ("match_not_found", 404, lambda: session.get_match(NO_ID)),
        ("match_duplicate_start", 409, lambda: session.mark_start(10.0)),
        ("invalid_timestamp", 422, lambda: session.mark_start(float("nan"))),
        ("cannot_delete_last_match", 409, lambda: session.delete_match("m_0001")),
        ("invalid_match_json", 422, lambda: session.import_matches_json("{")),
    )

    for code, status, call in cases:
        error = expect_error(call, code, status)
        assert isinstance(error, Exception)
        assert str(error) == error.message
        assert error.message and "\n" not in error.message


def test_an_error_is_built_from_a_status_a_code_and_fixed_text():
    error = EditingError(409, "match_duplicate_start", "A match start is already close.")

    assert (error.status, error.code, error.message, str(error)) == (
        409, "match_duplicate_start", "A match start is already close.",
        "A match start is already close.",
    )


# ------------------------------------------------------------ the frozen value


def test_managed_match_is_frozen():
    item = ManagedMatch(match_id="m_0001", segment=MatchSegment(start=1.0))

    with pytest.raises(dataclasses.FrozenInstanceError):
        item.match_id = "m_0002"
    with pytest.raises(dataclasses.FrozenInstanceError):
        item.segment = MatchSegment(start=2.0)

    assert dataclasses.is_dataclass(item)
    assert {field.name for field in dataclasses.fields(item)} == {"match_id", "segment"}


# ------------------------------------------------- import boundary and hygiene


def test_the_service_keeps_no_module_level_state():
    locks = (
        type(threading.Lock()),
        type(threading.RLock()),
        type(threading.Condition()),
        type(threading.Semaphore()),
        type(threading.Event()),
    )
    for name, value in vars(editing_module).items():
        if name.startswith("__"):
            continue
        assert not isinstance(value, (EditingSession, ManagedMatch) + locks), (
            f"{name} is module-level state"
        )
        assert not isinstance(value, (dict, list, set)), (
            f"{name} is a mutable module-level container"
        )
    assert callable(EditingSession)


def test_the_service_imports_only_the_standard_library_models_and_util():
    """What a service may depend on: the standard library plus ``models`` and ``util``."""
    tree = ast.parse(Path(editing_module.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module)

    allowed = {
        "__future__",
        "dataclasses",
        "json",
        "math",
        "tekken_vod_helper.models",
        "tekken_vod_helper.util",
        "typing",
    }
    assert {"tekken_vod_helper.models", "tekken_vod_helper.util"} <= imported
    assert sorted(imported - allowed) == []


_USE_THE_SERVICE = """
import importlib, sys

editing = importlib.import_module('tekken_vod_helper.services.editing')
from tekken_vod_helper.models import MatchSegment, ProjectState

state = ProjectState(duration=100.0)
state.matches = [MatchSegment(start=10.0), MatchSegment(start=40.0, end=45.0)]
session = editing.EditingSession(state)
first, second = [item.match_id for item in session.list_matches()]

assert session.update_details(first, player1='Jin', character1='Jin').segment.player1 == 'Jin'
assert session.remembered_character('JIN') == 'Jin'
assert session.character_for_player('Jin', first) == 'Jin'
assert session.swap_players(second).match_id == second
assert session.set_end(second, None).segment.end is None
assert session.set_start(second, 42.5).segment.start == 42.5
third = session.mark_start(70.0).match_id
assert session.state.matches[1].end == 70.0
assert session.delete_match(first).segment.start == 10.0

text = session.export_matches_json()
assert 'm_' not in text and '\"match_id\"' not in text
assert len(text.splitlines()) > 2

imported = session.import_matches_json(text)
assert [item.segment.start for item in imported] == [42.5, 70.0]
issued = {first, second, third}
assert all(item.match_id not in issued for item in imported)

error = editing.EditingError(409, 'match_duplicate_start', 'fixed text')
assert (error.status, error.code, str(error)) == (409, 'match_duplicate_start', 'fixed text')

fresh = editing.EditingSession(ProjectState(matches=[MatchSegment(start=1.0)]))
assert [item.match_id for item in fresh.list_matches()] == ['m_0001']
assert 'tekken_vod_helper.app' not in sys.modules, sorted(
    name for name in sys.modules if name.startswith('tekken_vod_helper'))
assert 'tekken_vod_helper.server' not in sys.modules, sorted(sys.modules)
print('OK')
"""


def _run_blocked(body: str, blocked: tuple) -> subprocess.CompletedProcess:
    source = """
import sys


class _DependencyBlocker:
    def __init__(self, blocked):
        self._blocked = frozenset(blocked)
        self._prefixed = ("tkinter.",)

    def find_spec(self, name, path=None, target=None):
        if name in self._blocked or name.startswith(self._prefixed):
            raise ImportError("blocked by tests/services/test_editing.py: " + name)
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


def _assert_ok(result: subprocess.CompletedProcess) -> None:
    assert result.returncode == 0, (
        "subprocess failed with %s\nstdout:\n%s\nstderr:\n%s"
        % (result.returncode, result.stdout, result.stderr)
    )
    assert result.stdout.strip().splitlines()[-1] == "OK", result.stdout


def test_the_service_imports_with_gui_dependencies_blocked():
    _assert_ok(_run_blocked(_USE_THE_SERVICE, BLOCKED_GUI))


def test_the_service_needs_no_http_layer_or_legacy_controller():
    _assert_ok(_run_blocked(_USE_THE_SERVICE, BLOCKED_WEB + BLOCKED_GUI))


def test_the_service_is_its_own_module():
    assert (REPO_ROOT / "tekken_vod_helper" / "services" / "editing.py").is_file()
    assert editing_module.__name__ == "tekken_vod_helper.services.editing"
    assert editing_module.__package__ == "tekken_vod_helper.services"
