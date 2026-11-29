"""Marking, editing and importing matches, with no widget and no route in sight.

The legacy controller does all of this inside the Tk class: it reads the playback
position into a new ``MatchSegment``, closes the match before it, applies a typed start
or end, swaps the two players, remembers which character belongs to whom, and parses a
raw paste of the match list back into state. This module is that behaviour with the
widgets taken out, so the HTTP layer, the desktop shell and a test can drive one set of
rules instead of re-deriving them from a controller.

The one thing here that legacy does not have is a **stable address** for a match. The
desktop app selected a row and used its list index, which is a fine answer until
somebody inserts a match at the top of the timeline; a browser tab holding a selection
across a network round trip cannot get away with that. So an ``EditingSession`` numbers
the matches it was handed (``m_0001``, ``m_0002``, ...) and keeps each number attached to
the same ``MatchSegment`` for the session: an edit, a swap, a deletion or a start-time
reorder never renumbers the matches that survive, and a number is never handed to a
second match, so a stale client edit resolves to nothing rather than to its neighbour.

Those numbers live in the session and nowhere else. ``MatchSegment.to_dict`` still
writes the legacy keys, ``export_matches_json`` still produces the legacy list, and a
reloaded project is re-numbered by constructing a new session -- which is what keeps a
``.tvh.json`` file written here byte-compatible with one written by the desktop app. A
number is therefore only ever a session detail: packets 09 and 13 may cache it, and no
file format may contain it.

Every refusal raises an ``EditingError`` carrying a status and a stable code, with fixed
text naming no timestamp, no path and no JSON content, so the HTTP layer stays a
translator and an error page cannot quote somebody's recording directory back at them.
Nothing that raises mutates: a rejected edit leaves the match list, the rosters and the
numbering exactly as they were, which is what lets a caller treat an edit as one
undivisible action.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from tekken_vod_helper.models import MatchSegment, ProjectState
from tekken_vod_helper.util import parse_timestamp, unique_sorted

#: Two starts this close together are the same match, not the end of a set and the start
#: of the next one. The legacy marking rule, kept to the letter so a re-mark over a
#: saved timeline still refuses to add a row nobody meant to add.
DUPLICATE_WINDOW = 0.25

#: Marks are taken against a media clock; milliseconds are as fine as an operator can
#: aim, and rounding keeps a re-mark of the same frame equal rather than near-equal.
TIME_PRECISION = 3

_NOT_FOUND = "No match in this session has that id."
_DUPLICATE_START = "A match start is already close to this time."
_BAD_TIMESTAMP = "The time is not a usable timestamp."
_END_NOT_AFTER_START = "Match end must be after the match start."
_LAST_MATCH = "A project needs at least one match segment."
_BAD_MATCH_JSON = "The match list is not a JSON list of match objects."

#: Marks a details edit as "not offered", which is different from being offered as empty:
#: an omitted field keeps what the match already had, an empty one clears it.
_UNSET = object()


class EditingError(Exception):
    """An edit this service will not make, and why.

    ``code`` and ``status`` are what the API answers with; the message is fixed text
    naming no time, path, id or JSON content, so an error can be logged or shown without
    repeating whatever the caller just typed. The exception that actually happened is
    chained as the cause: it belongs in a traceback, not in a response.
    """

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _not_found() -> EditingError:
    return EditingError(404, "match_not_found", _NOT_FOUND)


def _duplicate_start() -> EditingError:
    return EditingError(409, "match_duplicate_start", _DUPLICATE_START)


def _last_match() -> EditingError:
    return EditingError(409, "cannot_delete_last_match", _LAST_MATCH)


def _bad_timestamp(message: str = _BAD_TIMESTAMP) -> EditingError:
    return EditingError(422, "invalid_timestamp", message)


def _bad_match_json() -> EditingError:
    return EditingError(422, "invalid_match_json", _BAD_MATCH_JSON)


@dataclass(frozen=True)
class ManagedMatch:
    """One match as the session sees it: what it is, and what it is called.

    ``segment`` is the live object inside the project, not a copy, so a caller may read
    it straight back after an edit. It is deliberately not a snapshot: a revision or
    conflict digest is packet 09's business, and freezing a copy here would invite a
    caller to edit a value that no longer exists.
    """

    match_id: str
    segment: MatchSegment


def _number_of(value: Any) -> float:
    """A real, finite, non-negative count of seconds, or ``invalid_timestamp``."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        # Includes the text a media clock or a form field handed over as a string here:
        # a timestamp is parsed by ``_time_of``, not by a lucky ``float``. OverflowError
        # is an ``int`` past float range: a number that cannot become a time of day is a
        # bad timestamp, and ``float()`` does not get to raise past this boundary.
        raise _bad_timestamp() from exc
    if not math.isfinite(number) or number < 0.0:
        # NaN fails the comparison, and infinity or a time before the front of the
        # recording has no match to sit on.
        raise _bad_timestamp()
    return number


def _time_of(value: float | str) -> float:
    """Seconds from a number or from the timestamp text the operator typed.

    ``parse_timestamp`` accepts seconds, ``MM:SS`` and ``HH:MM:SS``, and it answers an
    empty field with 0.0 the way the legacy form did. It can also be talked into a
    negative or an infinite total by a hand-typed ``MM:SS``, so both are re-checked here,
    and a ``MM:SS`` whose minutes or hours are long enough to overflow the int-to-float
    conversion raises OverflowError where a caller would otherwise expect ValueError.
    Every one of those answers with the frozen code, so a bad time stays one kind of
    failure for the HTTP layer rather than a 422 some days and a 500 others.
    """
    if isinstance(value, str):
        try:
            number = parse_timestamp(value)
        except (ValueError, OverflowError) as exc:
            raise _bad_timestamp() from exc
        if not math.isfinite(number) or number < 0.0:
            raise _bad_timestamp()
        return number
    return _number_of(value)


def _trimmed(number: float, duration: float) -> float:
    """Fit a time into the recording and round it to a millisecond.

    Only the upper bound can move a value here, because a negative was already refused
    by validation rather than being clamped onto the front of the timeline: a typo should
    be an error the operator sees, not a mark at zero.
    """
    if duration > 0:
        number = min(number, duration)
    return round(number, TIME_PRECISION)


def _field(value: Any) -> str:
    """One details field as stored: trimmed, with nothing turned into the text "None"."""
    if value is None:
        return ""
    return str(value).strip()


def _match_before(matches: Sequence[MatchSegment], start: float) -> MatchSegment | None:
    """The latest match whose start is still under ``start``, over a sorted list.

    The immediately preceding match, which is the only one a new start may close: the
    match before that one already has an end, and closing a gap two matches back would
    silently redraw a set nobody touched.
    """
    previous = None
    for match in matches:
        if match.start < start:
            previous = match
        else:
            break
    return previous


def _parsed_matches(text: str) -> list[MatchSegment]:
    """Every match in a raw paste, fully validated and wholly unbuilt.

    Nothing is returned until the whole payload parses, which is what makes an import
    replaceable: a paste with one bad row in the middle has to behave like no paste at
    all, because a half-imported timeline is worse than the one it replaced.
    """
    try:
        payload = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise _bad_match_json() from exc
    if not isinstance(payload, list):
        raise _bad_match_json()

    matches: list[MatchSegment] = []
    for item in payload:
        if not isinstance(item, dict):
            raise _bad_match_json()
        try:
            # Through the legacy reader on purpose: it is what still understands
            # ``start_time``, ``char1`` and ``round``, and what keeps a segment's
            # ``recovery`` and ``review`` blocks alive.
            match = MatchSegment.from_dict(item)
        except Exception as exc:
            raise _bad_match_json() from exc
        if not math.isfinite(match.start) or match.start < 0.0:
            raise _bad_match_json()
        if match.end is not None and (not math.isfinite(match.end) or match.end < 0.0
                                      or match.end <= match.start):
            raise _bad_match_json()
        matches.append(match)
    return matches


class EditingSession:
    """One project's match list, editable by a stable id instead of by position.

    The session owns the working ``ProjectState`` it was handed and edits it in place,
    so a caller that already holds the state sees every change without asking; the
    numbering is the session's own, and the state stays free of it. Nothing is a class
    or module attribute: two sessions over one project -- or over two projects -- share
    no counter, no mapping and no rule, which is what lets a second browser tab get its
    own view of a reload.

    A project with no matches is a valid session. The "keep one match" rule is legacy's
    and applies to a delete, where the operator is removing a row from a timeline; an
    import that says "no matches" is the operator replacing the list with nothing, and
    the legacy paste dialog answered that the same way.
    """

    def __init__(self, state: ProjectState, *, id_prefix: str = "m_") -> None:
        self._state = state
        self._id_prefix = id_prefix
        # id -> segment and segment -> id, kept in step by hand. ``MatchSegment`` is a
        # mutable dataclass and so unhashable, hence the identity key, and every value
        # in ``_ids`` has an entry in ``_segments`` holding the object: that reference is
        # what stops an ``id()`` from being recycled underneath us.
        self._segments: dict[str, MatchSegment] = {}
        self._ids: dict[int, str] = {}
        self._issued = 0
        for segment in state.sorted_matches():
            self._adopt(segment)

    @property
    def state(self) -> ProjectState:
        """The project being edited, which every edit in this class has touched."""
        return self._state

    # ---------------------------------------------------------------- numbering

    def _next_id(self) -> str:
        while True:
            self._issued += 1
            candidate = "{0}{1:04d}".format(self._id_prefix, self._issued)
            if candidate not in self._segments:
                return candidate

    def _adopt(self, segment: MatchSegment) -> str:
        known = self._ids.get(id(segment))
        if known is not None:
            return known
        match_id = self._next_id()
        self._ids[id(segment)] = match_id
        self._segments[match_id] = segment
        return match_id

    def _retire(self, segment: MatchSegment, match_id: str) -> None:
        self._ids.pop(id(segment), None)
        self._segments.pop(match_id, None)

    def _sync(self) -> None:
        """Number whatever is in the project now, and stop numbering whatever left it.

        Sorting, editing and inserting never change a segment's identity, which is the
        whole reason a match keeps its address while the list moves under it. A segment
        added to ``state.matches`` by hand is numbered here instead of vanishing from
        ``list_matches``, and one removed by hand stops resolving.
        """
        live = {id(segment) for segment in self._state.matches}
        for segment in self._state.matches:
            self._adopt(segment)
        for stale in [key for key in self._ids if key not in live]:
            self._segments.pop(self._ids.pop(stale), None)

    def _resolve(self, match_id: str) -> MatchSegment:
        segment = self._lookup(match_id)
        if segment is None:
            raise _not_found()
        return segment

    def _lookup(self, match_id: str) -> MatchSegment | None:
        self._sync()
        return self._segments.get(match_id)

    def _managed(self, segment: MatchSegment) -> ManagedMatch:
        return ManagedMatch(match_id=self._adopt(segment), segment=segment)

    def _sorted(self) -> list[MatchSegment]:
        """The project's matches, put back in start order after a start moved."""
        self._state.matches = self._state.sorted_matches()
        return self._state.matches

    # ------------------------------------------------------------------ reading

    def list_matches(self) -> tuple[ManagedMatch, ...]:
        """Every match, in sorted-start order, with the id that addresses it."""
        self._sync()
        return tuple(self._managed(match) for match in self._state.sorted_matches())

    def get_match(self, match_id: str) -> ManagedMatch:
        """One match by id, or ``match_not_found``."""
        return self._managed(self._resolve(match_id))

    # ------------------------------------------------------------------ marking

    def mark_start(self, start: float) -> ManagedMatch:
        """Open a new match at a playback position, closing the one before it.

        The legacy order, kept because each step depends on the one before it: round
        first, so a re-mark of the same frame collides with the row it was aiming at
        rather than landing 0.0004s away from it; refuse a near-duplicate before
        anything is written, so the refusal cannot close a match on its way out; then
        close the open match before it and insert in sorted order.
        """
        number = round(_number_of(start), TIME_PRECISION)
        matches = self._state.sorted_matches()
        for match in matches:
            if abs(match.start - number) < DUPLICATE_WINDOW:
                raise _duplicate_start()

        previous = _match_before(matches, number)
        if previous is not None and previous.end is None:
            previous.end = number

        created = MatchSegment(start=number)
        match_id = self._adopt(created)
        self._state.matches = sorted(matches + [created], key=lambda match: match.start)
        return ManagedMatch(match_id=match_id, segment=created)

    def set_start(self, match_id: str, start: float | str) -> ManagedMatch:
        """Move a match's start, taking the list back into sorted order.

        The match keeps its id even though its position does not survive: the row a
        caller selected is still the row it edited, and every other match keeps its id
        too. A match whose end is still being watched has an explicit end that has to
        stay ahead of the new start, which is the one edit here that can be refused
        because of what another field already says.
        """
        segment = self._resolve(match_id)
        number = _trimmed(_time_of(start), self._state.duration)
        if segment.end is not None and segment.end <= number:
            raise _bad_timestamp(_END_NOT_AFTER_START)
        segment.start = number
        self._sorted()
        return self._managed(segment)

    def set_end(self, match_id: str, end: float | str | None) -> ManagedMatch:
        """Close a match, or leave it open again.

        ``None`` and an empty field clear the end the way the legacy form did, which is
        how an operator says "this set is still running"; a time is parsed, trimmed to
        the recording and required to sit after the start.
        """
        segment = self._resolve(match_id)
        if end is None or (isinstance(end, str) and not end.strip()):
            segment.end = None
            return self._managed(segment)

        number = _trimmed(_time_of(end), self._state.duration)
        if number <= segment.start:
            raise _bad_timestamp(_END_NOT_AFTER_START)
        segment.end = number
        return self._managed(segment)

    # ------------------------------------------------------------------ details

    def update_details(
        self,
        match_id: str,
        *,
        player1: Any = _UNSET,
        player2: Any = _UNSET,
        character1: Any = _UNSET,
        character2: Any = _UNSET,
        round_name: Any = _UNSET,
        notes: Any = _UNSET,
    ) -> ManagedMatch:
        """Write the fields that were offered and refresh what they imply.

        An omitted field keeps its value and an empty one is cleared, because a form
        patch and a form submit are different requests. The roster and the per-player
        character memory follow the edit rather than the save, exactly as
        ``apply_match_details`` did: a name typed into a match is the only place either
        of them comes from.

        What this does *not* do is journal anything. The legacy method also writes each
        change into the review journal when the row carries machine evidence; that needs
        the review flow, which is not a service this packet may reach for, so a recovered
        row's typed fields stay flat until the packet that owns the journal.
        """
        segment = self._resolve(match_id)
        if player1 is not _UNSET:
            segment.player1 = _field(player1)
        if player2 is not _UNSET:
            segment.player2 = _field(player2)
        if character1 is not _UNSET:
            segment.character1 = _field(character1)
        if character2 is not _UNSET:
            segment.character2 = _field(character2)
        if round_name is not _UNSET:
            segment.round_name = _field(round_name)
        if notes is not _UNSET:
            segment.notes = _field(notes)
        self._refresh_rosters(segment)
        return self._managed(segment)

    def swap_players(self, match_id: str) -> ManagedMatch:
        """Turn the match around, because the operator typed the wrong side first.

        Players and characters move together, which is the whole point: the legacy
        method swapped two names and two characters and then applied the form, and
        swapping only the names would relabel every character without moving it.
        """
        segment = self._resolve(match_id)
        segment.player1, segment.player2 = segment.player2, segment.player1
        segment.character1, segment.character2 = segment.character2, segment.character1
        self._refresh_rosters(segment)
        return self._managed(segment)

    def delete_match(self, match_id: str) -> ManagedMatch:
        """Remove a match, returning what went away so a caller can put it back.

        A project keeps at least one row, the legacy rule: the export path and the tree
        both assume a selection exists, and an empty timeline is a mistake rather than a
        goal. An unknown id is answered before that count, because a caller holding a
        stale id needs to hear "no such match" and not "you are not finished yet".
        """
        segment = self._resolve(match_id)
        if len(self._state.matches) <= 1:
            raise _last_match()
        removed = ManagedMatch(match_id=match_id, segment=segment)
        self._state.matches = [match for match in self._state.matches if match is not segment]
        self._retire(segment, match_id)
        return removed

    # --------------------------------------------------------------- characters

    def remembered_character(self, player: str) -> str:
        """The operator's usual character for a player, or "" when nothing was recorded."""
        return self._state.remembered_character(player)

    def character_for_player(
        self,
        player: str,
        match_id: str | None = None,
        *,
        slots: Sequence[Mapping[str, str]] = (),
    ) -> str:
        """What to type into a character field, with the same precedence the app used.

        Slots first, then the match itself, then the remembered habit, then nothing --
        and an observation with no name on it says nothing about the player being asked
        about. All of that is ``ProjectState``'s rule; this only assembles the evidence
        in the legacy order so a service caller gets the same answer as the form did.
        """
        observed = [(slot.get("player", ""), slot.get("character", "")) for slot in slots]
        if match_id is not None:
            segment = self._resolve(match_id)
            observed.extend([(segment.player1, segment.character1),
                             (segment.player2, segment.character2)])
        return self._state.character_for_player(player, observed=observed)

    def _refresh_rosters(self, segment: MatchSegment) -> None:
        state = self._state
        state.players = unique_sorted([*state.players, segment.player1, segment.player2])
        state.characters = unique_sorted([*state.characters,
                                          segment.character1, segment.character2])
        self._remember(segment.player1, segment.character1)
        self._remember(segment.player2, segment.character2)

    def _remember(self, player: str, character: str) -> None:
        """Record what this player is playing, unless either half is missing.

        Keyed through ``ProjectState.player_key`` so what is written here is what
        ``remembered_character`` reads back: a second normalisation would be a memory
        that can only ever be missed.
        """
        key = ProjectState.player_key(player)
        clean = character.strip()
        if key and clean:
            self._state.player_characters[key] = clean

    # ------------------------------------------------------------ raw JSON bulk

    def export_matches_json(self) -> str:
        """The match list as the legacy editor shows it: sorted, indented, no ids."""
        return json.dumps([match.to_dict() for match in self._state.sorted_matches()],
                          indent=2)

    def import_matches_json(self, text: str) -> tuple[ManagedMatch, ...]:
        """Replace the whole match list with a raw paste, or change nothing at all.

        Every row is parsed and checked before the project is touched, so an invalid
        paste leaves the matches, the rosters and the numbering byte-for-byte alone. A
        valid one retires every id in play: the match that answered to ``m_0002`` was
        replaced, not edited, and a client still holding that address has to be told it
        is holding nothing rather than be pointed at an unrelated row.
        """
        imported = _parsed_matches(text)
        state = self._state
        state.matches = sorted(imported, key=lambda match: match.start)

        players: list[str] = []
        characters: list[str] = []
        for match in state.matches:
            players.extend([match.player1, match.player2])
            characters.extend([match.character1, match.character2])
        # Merged into the existing rosters and never pruned, which is legacy's rule and
        # the safe one: a name somebody typed last week is not this paste's to delete.
        state.players = unique_sorted([*state.players, *players])
        state.characters = unique_sorted([*state.characters, *characters])

        self._segments.clear()
        self._ids.clear()
        return tuple(self._managed(match) for match in state.matches)
