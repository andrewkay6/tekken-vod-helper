"""start.gg brackets: fetching, per-slug caching, layout and set application.

The legacy controller does all of this inline: it fetches the tournaments a token
account administers, fetches and caches the sets of one tournament, builds the
labels the operator picks from, sorts them into the Winners/Losers/Finals/Other
bracket board, and copies the chosen set into the OBS overlay or into the selected
match row. This module is that behaviour with the Tkinter taken out, so the HTTP
layer, the desktop shell and a test can share one set of rules instead of
re-deriving them from a controller.

Four rules are load-bearing and each has a test that would fail if it were removed.

*Sets are cached per normalized slug, and the cache is the only reason a fetch is
skipped.* A live event re-selects the same tournament constantly (the operator
clicks between the winners and losers bracket), and every click used to cost a
GraphQL round trip. ``refresh=True`` is the explicit way to pay for a new round
trip, and it replaces the cached entry rather than merging into it.

*Selecting a tournament never leaves the previous tournament's sets on screen.*
Switching to a tournament whose sets are not cached clears the active sets;
switching back to a cached one restores them. A stale set applied to an overlay
mid-broadcast puts the wrong names on stream, which is why the clear happens even
when nothing could be loaded.

*Duplicate set labels stay selectable.* start.gg really does return two sets whose
event, round and entrant names match (a preview card and the live card, or two
identical first-round matches), and the operator picks a set by label. The first
keeps the plain label and each repeat gains a counter, so no set is hidden and the
provider's internal id never appears in a pick list.

*An observed character beats a remembered default.* The remembered character exists
so the operator types less during a live set; it is not evidence about this
recording. When a player already has a character on the overlay or on the segment,
that placement came from somebody deliberate and the remembered default must not
silently replace it. ``AppliedMatchSet.kept_observed_players`` says which way the
call went so the caller can log it.

Nothing here talks to the network directly: the two provider calls arrive as
constructor arguments, defaulted to the real client functions, so a test drives the
whole service with fakes and no token is ever stored -- it is read through
``token_provider`` at the moment of use. And no error message repeats anything the
provider said: the upstream failure is chained as the cause for a traceback and kept
out of the message, because start.gg echoes request details back in its HTTP errors.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Mapping, Sequence

from tekken_vod_helper.models import MatchSegment, OverlayState, ProjectState
from tekken_vod_helper.startgg_client import (
    BracketSet,
    TournamentSummary,
    fetch_bracket_sets,
    fetch_owned_tournaments,
    normalize_tournament_slug,
)
from tekken_vod_helper.util import unique_sorted

#: The bracket board's columns, in the order the legacy picker draws them. A section
#: with no rounds is skipped rather than shown empty.
_SECTION_ORDER = ("Winners", "Losers", "Finals", "Other")

#: Round text for a set the provider left unnamed.
_DEFAULT_EVENT_NAME = "Bracket"
_DEFAULT_ROUND_NAME = "Round"

#: A reset of the grand final is its own stage, drawn after the grand final itself.
_GRAND_FINAL_RESET = "grand final reset"

#: The prefix start.gg slugs carry once normalized, and what a caller must supply for
#: a bare slug to be selectable without having been fetched first.
_SLUG_PREFIX = "tournament/"

#: Fixed error text. None of it quotes the provider, so none of it can repeat a token.
_CREDENTIALS_MESSAGE = "Enter a start.gg token first."
_INVALID_SLUG_MESSAGE = "Enter a start.gg tournament slug or URL first."
_FETCH_FAILED_MESSAGE = "Could not fetch from start.gg."
_TOURNAMENT_NOT_FOUND_MESSAGE = "No start.gg event matches that selection."
_SET_NOT_FOUND_MESSAGE = "No start.gg set matches that label."


class BracketError(Exception):
    """A bracket operation that failed, named by a stable code and an HTTP status.

    ``code`` and ``status`` are what an API layer answers with; the message is fixed
    text that quotes nothing the provider said, so an error can be shown or logged
    without repeating an authorization header, a request id or whatever else start.gg
    put in its exception. What actually happened is chained as ``__cause__``: it
    belongs in a traceback, not in a response.
    """

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class LabeledSet:
    """A bracket set plus the label the operator picks it by.

    The label is a set's identity for every caller of this module: the pick list, the
    bracket board and both apply methods all work from it, which is why duplicate
    labels have to be disambiguated rather than dropped.
    """

    label: str
    bracket_set: BracketSet


@dataclass(frozen=True)
class BracketRoundGroup:
    """One column of the bracket board: a round and its sets, in draw order."""

    round_name: str
    sets: tuple[LabeledSet, ...]


@dataclass(frozen=True)
class BracketSectionGroup:
    """Winners, Losers, Finals or Other, with its rounds ordered early to late."""

    section_name: str
    rounds: tuple[BracketRoundGroup, ...]


@dataclass(frozen=True)
class BracketEventGroup:
    """One event's whole bracket, grouped the way the legacy picker renders it."""

    event_name: str
    sections: tuple[BracketSectionGroup, ...]


@dataclass(frozen=True)
class AppliedOverlaySet:
    """The result of loading a set into the live overlay.

    ``overlay`` is the ``OverlayState`` the caller handed in, mutated in place; the
    characters are returned alongside it because the overlay model carries no
    character fields -- the desktop shell keeps them in its widgets and the HTTP layer
    keeps them in a request body.
    """

    overlay: OverlayState
    character1: str
    character2: str
    label: str


@dataclass(frozen=True)
class AppliedMatchSet:
    """The result of loading a set into a match row.

    ``kept_observed_players`` names the players whose observed character beat a
    different remembered default, so a caller can log which way the call went: a
    familiar name paired with an unfamiliar character has to read as evidence from the
    tape, not as a stale default nobody checked.
    """

    match: MatchSegment
    event_name: str
    label: str
    kept_observed_players: tuple[str, ...]


def disambiguate_set_labels(sets: Sequence[BracketSet]) -> tuple[LabeledSet, ...]:
    """Label every set uniquely, preserving order and the provider's own text.

    The first set with a given label keeps it and each repeat gains a counter, the way
    the legacy combo box did: ``"Tekken 8 - Final - A vs B"``, then ``"... (2)"``, then
    ``"... (3)"``. A test pins that the ``"... (2)"`` label belongs to the *second*
    set, since the whole point is that both stay selectable.
    """
    counts: dict[str, int] = {}
    labeled: list[LabeledSet] = []
    for item in sets:
        base = item.label
        counts[base] = counts.get(base, 0) + 1
        label = base if counts[base] == 1 else "{} ({})".format(base, counts[base])
        labeled.append(LabeledSet(label=label, bracket_set=item))
    return tuple(labeled)


def group_sets_by_event_and_section(
    labeled_sets: Sequence[LabeledSet],
) -> tuple[BracketEventGroup, ...]:
    """Arrange labeled sets into the legacy event / section / round bracket board.

    Events appear in the order they were first seen, sections in ``_SECTION_ORDER``,
    rounds in bracket order (see ``_round_sort_key``) and the sets inside a round by
    their bracket identifier when they have one, falling back to round then id.
    """
    event_order: list[str] = []
    events: dict[str, dict[str, dict[str, list[LabeledSet]]]] = {}
    for item in labeled_sets:
        event_name = item.bracket_set.event_name or _DEFAULT_EVENT_NAME
        round_name = item.bracket_set.round_name or _DEFAULT_ROUND_NAME
        section_name = _section_name(round_name)
        if event_name not in events:
            events[event_name] = {}
            event_order.append(event_name)
        sections = events[event_name]
        rounds = sections.setdefault(section_name, {})
        rounds.setdefault(round_name, []).append(item)

    result: list[BracketEventGroup] = []
    for event_name in event_order:
        sections: list[BracketSectionGroup] = []
        for section_name in _SECTION_ORDER:
            rounds = events[event_name].get(section_name)
            if not rounds:
                continue
            ordered_rounds = tuple(
                BracketRoundGroup(
                    round_name=round_name,
                    sets=tuple(sorted(rounds[round_name], key=_set_sort_key)),
                )
                for round_name in sorted(rounds, key=_round_sort_key)
            )
            sections.append(BracketSectionGroup(section_name=section_name, rounds=ordered_rounds))
        result.append(BracketEventGroup(event_name=event_name, sections=tuple(sections)))
    return tuple(result)


def set_state_label(state: int) -> str:
    """The provider's numeric set state as the legacy status word, or empty."""
    if state == 1:
        return "Pending"
    if state == 2:
        return "Active"
    if state == 3:
        return "Done"
    return str(state) if state else ""


def _section_name(round_name: str) -> str:
    """Which bracket column a round belongs to, from its text.

    A grand final is the conclusion of the bracket rather than the losers' side, so it
    sits with the winners' column -- the legacy picker drew it there and the operator
    reads the board top down.
    """
    lowered = round_name.casefold()
    if "grand final" in lowered:
        return "Winners"
    if "loser" in lowered:
        return "Losers"
    if "winner" in lowered:
        return "Winners"
    return "Other"


def _round_sort_key(round_name: str) -> tuple[int, int, int, str]:
    """Bracket side, then stage, then the round number, then the text.

    Three naming styles have to share one column -- "Winners Round 1", "Winners
    Quarter-Final", "Grand Final Reset" -- so the stage rank encodes the order a
    bracket actually resolves in and the lowercased text is the final tiebreak.
    """
    lowered = round_name.casefold()
    bracket_rank = {"winners": 0, "losers": 1, "grand": 2}.get(_round_bracket_token(lowered), 3)
    return (bracket_rank, _round_stage_rank(lowered), _round_number(lowered), lowered)


def _round_bracket_token(lowered_round_name: str) -> str:
    if "grand final" in lowered_round_name:
        return "grand"
    if "loser" in lowered_round_name:
        return "losers"
    if "winner" in lowered_round_name:
        return "winners"
    return ""


def _round_stage_rank(lowered_round_name: str) -> int:
    if "round" in lowered_round_name:
        return 10
    if "quarter" in lowered_round_name:
        return 20
    if "semi" in lowered_round_name:
        return 30
    if "final" in lowered_round_name and "grand" not in lowered_round_name:
        return 40
    if _GRAND_FINAL_RESET in lowered_round_name:
        return 60
    if "grand final" in lowered_round_name:
        return 50
    return 90


def _round_number(lowered_round_name: str) -> int:
    match = re.search(r"round\s+(\d+)", lowered_round_name)
    return int(match.group(1)) if match else 0


def _identifier_rank(identifier: str) -> int:
    """Base-26 rank of a bracket identifier ("A" -> 1, "AA" -> 27), 0 if unusable.

    Identifiers are the provider's own left-to-right ordering of the sets in a round,
    which is the only ordering information four simultaneous matches carry. Anything
    that is not pure letters ranks 0 and falls back to (round, id).
    """
    value = identifier.strip().upper()
    if not value or not value.isalpha():
        return 0
    rank = 0
    for character in value:
        rank = (rank * 26) + (ord(character) - ord("A") + 1)
    return rank


def _set_sort_key(item: LabeledSet) -> tuple[int, ...]:
    rank = _identifier_rank(getattr(item.bracket_set, "identifier", ""))
    if rank:
        return (0, rank)
    return (1, getattr(item.bracket_set, "round", 0), getattr(item.bracket_set, "id", ""))


def _observed_pairs(slots: Sequence[Mapping[str, str]]) -> list[tuple[str, str]]:
    """Slot mappings as the ``(player, character)`` pairs the model expects.

    A slot with no character is not an observation, and a slot with a character but no
    name is side evidence rather than name evidence; ``ProjectState`` already treats
    both correctly, so this only converts the shape.
    """
    return [
        (str(slot.get("player", "") or ""), str(slot.get("character", "") or ""))
        for slot in slots
    ]


def _remember(state: ProjectState, player: str, character: str) -> None:
    """Record what this player is playing, ignoring a half-answer.

    An empty character means the service found nothing to say, and storing that would
    turn "unknown" into a remembered default that later beats out a real observation.
    """
    clean_character = character.strip()
    key = state.player_key(player)
    if not key or not clean_character:
        return
    state.player_characters[key] = clean_character


def _is_normalized_slug(value: str) -> bool:
    """Whether a caller handed us a slug already in ``tournament/<slug>`` form."""
    if not value.startswith(_SLUG_PREFIX):
        return False
    return bool(value[len(_SLUG_PREFIX):].strip(" /"))


class BracketService:
    """One operator's bracket view: a tournament list, a cached set per slug, applies.

    Every provider call goes through an injected function and every token read through
    ``token_provider``, so nothing outlives a token change and a test needs no network.
    An instance holds the only mutable state in this module; two instances share
    nothing, which is what lets a request-scoped service be built without leaking one
    session's tournament onto another's.
    """

    def __init__(
        self,
        token_provider: Callable[[], str],
        *,
        tournaments_fetcher: Callable[[str], list[TournamentSummary]] = fetch_owned_tournaments,
        sets_fetcher: Callable[[str, str], list[BracketSet]] = fetch_bracket_sets,
    ) -> None:
        self._token_provider = token_provider
        self._tournaments_fetcher = tournaments_fetcher
        self._sets_fetcher = sets_fetcher
        self._tournaments: tuple[TournamentSummary, ...] = ()
        self._sets_by_slug: dict[str, tuple[LabeledSet, ...]] = {}
        self._labeled_sets: tuple[LabeledSet, ...] = ()

    # -------------------------------------------------------------- provider reads

    def fetch_tournaments(self) -> tuple[TournamentSummary, ...]:
        """Load the tournaments this token administers and remember them for selection."""
        token = self._require_token()
        try:
            tournaments = self._tournaments_fetcher(token)
        except Exception as exc:
            raise BracketError(502, "bracket_fetch_failed", _FETCH_FAILED_MESSAGE) from exc
        self._tournaments = tuple(tournaments)
        return self._tournaments

    def fetch_sets(
        self, slug: str, state: ProjectState, *, refresh: bool = False
    ) -> tuple[LabeledSet, ...]:
        """Load one tournament's sets, from cache unless ``refresh`` says otherwise.

        A cache hit needs no token at all: the operator who picks a tournament they
        already loaded should not be told to enter credentials again. A miss normalizes
        the slug -- a pasted start.gg URL is a legitimate way to name a tournament --
        fetches, disambiguates the labels, and adds every entrant to the project's
        player list so the match fields autocomplete.
        """
        normalized = normalize_tournament_slug(slug)
        if not normalized:
            raise BracketError(422, "invalid_tournament_slug", _INVALID_SLUG_MESSAGE)
        if not refresh:
            cached = self._sets_by_slug.get(normalized)
            if cached is not None:
                return self._activate(cached, state)
        token = self._require_token()
        try:
            sets = self._sets_fetcher(token, normalized)
        except Exception as exc:
            raise BracketError(502, "bracket_fetch_failed", _FETCH_FAILED_MESSAGE) from exc
        labeled = disambiguate_set_labels(sets)
        self._sets_by_slug[normalized] = labeled
        return self._activate(labeled, state)

    # ------------------------------------------------------------- current selection

    def select_tournament(
        self, slug_or_label: str, state: ProjectState
    ) -> tuple[TournamentSummary | None, tuple[LabeledSet, ...]]:
        """Point the service and the project at one tournament, without fetching.

        Accepts a label or slug from the loaded tournament list, or a normalized slug
        the caller already knows. Selection is the part of the legacy flow that must
        not make a network call -- the operator uses it to browse -- so the sets come
        from the cache if they are there and are cleared if they are not. The returned
        ``TournamentSummary`` is ``None`` for a bare slug no fetched tournament
        matched.
        """
        value = slug_or_label.strip()
        if not value:
            raise BracketError(404, "tournament_not_found", _TOURNAMENT_NOT_FOUND_MESSAGE)
        wanted_slug = normalize_tournament_slug(value)
        tournament = next(
            (
                item
                for item in self._tournaments
                if item.label == value or normalize_tournament_slug(item.slug) == wanted_slug
            ),
            None,
        )
        if tournament is None:
            if not _is_normalized_slug(value):
                raise BracketError(404, "tournament_not_found", _TOURNAMENT_NOT_FOUND_MESSAGE)
            state.startgg.tournament_slug = value
            slug = wanted_slug
        else:
            # The cache is keyed on the tournament's own slug, never on the text the
            # operator picked: a label normalizes to something no provider knows.
            state.startgg.tournament_slug = tournament.slug
            slug = normalize_tournament_slug(tournament.slug)
            if tournament.name:
                if not state.event_name.strip():
                    state.event_name = tournament.name
                if not state.overlay.description.strip():
                    state.overlay.description = tournament.name

        cached = self._sets_by_slug.get(slug)
        if cached is not None:
            return tournament, self._activate(cached, state)
        # Uncached means "nothing loaded for this tournament", not "keep whatever the
        # previous tournament left on screen".
        self._labeled_sets = ()
        return tournament, ()

    def current_sets(self) -> tuple[LabeledSet, ...]:
        """The sets the operator is looking at right now."""
        return self._labeled_sets

    def grouped_sets(self) -> tuple[BracketEventGroup, ...]:
        """The current sets arranged as the bracket board."""
        return group_sets_by_event_and_section(self._labeled_sets)

    # --------------------------------------------------------------------- applying

    def apply_set_to_overlay(
        self,
        label: str,
        state: ProjectState,
        *,
        current_character1: str = "",
        current_character2: str = "",
    ) -> AppliedOverlaySet:
        """Load a set into the live overlay and say which characters to show.

        Scores go to zero because a new set is a new set: the previous scoreline is
        not this bracket's business. The characters currently paired with the players
        already on the overlay count as observations, so a remembered default cannot
        overwrite them mid-broadcast.
        """
        entry = self._find(label)
        bracket_set = entry.bracket_set
        overlay = state.overlay
        observed = [(overlay.p1name, current_character1), (overlay.p2name, current_character2)]
        if not overlay.description.strip():
            overlay.description = state.event_name.strip() or bracket_set.event_name
        overlay.subtitle = bracket_set.round_name
        overlay.p1name = bracket_set.player1
        overlay.p2name = bracket_set.player2
        character1 = state.character_for_player(bracket_set.player1, observed=observed)
        character2 = state.character_for_player(bracket_set.player2, observed=observed)
        overlay.p1score = 0
        overlay.p2score = 0
        state.players = unique_sorted(state.players + [bracket_set.player1, bracket_set.player2])
        state.characters = unique_sorted(state.characters + [character1, character2])
        _remember(state, bracket_set.player1, character1)
        _remember(state, bracket_set.player2, character2)
        return AppliedOverlaySet(
            overlay=overlay, character1=character1, character2=character2, label=entry.label
        )

    def apply_set_to_match(
        self,
        label: str,
        state: ProjectState,
        match: MatchSegment,
        *,
        current_slots: Sequence[Mapping[str, str]] = (),
    ) -> AppliedMatchSet:
        """Load a set into one match row, keeping whatever the tape already showed.

        Both the fields currently on screen (``current_slots``) and the characters
        already on the segment count as observations: that is what the recording or
        the reviewer put there. Which players were kept is reported back so a caller
        can say so out loud instead of leaving the operator to notice a substitution.
        """
        entry = self._find(label)
        bracket_set = entry.bracket_set
        observed = _observed_pairs(current_slots) + [
            (match.player1, match.character1),
            (match.player2, match.character2),
        ]
        resolved = {
            "player1": state.character_for_player(bracket_set.player1, observed=observed),
            "player2": state.character_for_player(bracket_set.player2, observed=observed),
        }
        # Read before anything is written: "remembered" here means what was remembered
        # before this apply, which is the only comparison that identifies a keep.
        replaced = sorted(
            {
                getattr(bracket_set, side)
                for side, character in resolved.items()
                if character and character != state.remembered_character(getattr(bracket_set, side))
            }
        )
        match.player1 = bracket_set.player1
        match.player2 = bracket_set.player2
        match.character1 = resolved["player1"]
        match.character2 = resolved["player2"]
        match.round_name = bracket_set.round_name
        if not state.event_name.strip():
            state.event_name = bracket_set.event_name
        state.players = unique_sorted(state.players + [bracket_set.player1, bracket_set.player2])
        state.characters = unique_sorted(state.characters + [resolved["player1"], resolved["player2"]])
        _remember(state, bracket_set.player1, resolved["player1"])
        _remember(state, bracket_set.player2, resolved["player2"])
        return AppliedMatchSet(
            match=match,
            event_name=state.event_name,
            label=entry.label,
            kept_observed_players=tuple(replaced),
        )

    # ------------------------------------------------------------------ internals

    def _require_token(self) -> str:
        token = self._token_provider().strip()
        if not token:
            raise BracketError(503, "credentials_unavailable", _CREDENTIALS_MESSAGE)
        return token

    def _activate(
        self, labeled_sets: tuple[LabeledSet, ...], state: ProjectState
    ) -> tuple[LabeledSet, ...]:
        """Make a set list the current one and feed the project's player list from it."""
        self._labeled_sets = labeled_sets
        players = [
            player
            for item in labeled_sets
            for player in (item.bracket_set.player1, item.bracket_set.player2)
        ]
        state.players = unique_sorted(state.players + players)
        return labeled_sets

    def _find(self, label: str) -> LabeledSet:
        for item in self._labeled_sets:
            if item.label == label:
                return item
        raise BracketError(404, "set_not_found", _SET_NOT_FOUND_MESSAGE)
