"""Game winners from Tekken 8's round-win dots, read straight off the pixels (no model).

Each side has three dots beside the timer that fill from the centre outward as rounds are won; a side's third
dot lights the moment it wins the game, and the next game starts back at 0-0. On a clean game feed (nothing
drawn over the HUD) a lit dot is near-white gold and an unlit one near-black, with almost nothing between, so a
3x3 patch at each dot is enough.

BB12 (2026-12-04): 28 of 28 games read, each within 1-2 s of the game's end, and the dots split games more
reliably than the round tracker (which placed two game ends 30-90 s late).

Two things the reader has to survive, both seen on BB12:

* a hit flash can light all three dots for a frame or two (1:22:50: 0-1 read as 0-3);
* the KO dims the HUD for a moment, so a side on two dots briefly reads as zero (1:32:06).

So a game is only credited when a side's third dot lights *and* that side had reached two dots earlier in the
same game -- counts never go down inside a game, so the highest count seen is the one that matters.
"""
from typing import Dict, List, Optional, Sequence, Tuple

#: Dot centres on a 640x360 frame, inner to outer (the order they light), measured on BB12's clean feed.
LEFT = ((268, 17), (256, 17), (245, 17))
RIGHT = ((371, 17), (382, 17), (394, 17))
BASE_SIZE = (640, 360)
LIT_LEVEL = 200      # mean of red and green above this, and clearly more red than blue: lit (gold)
DARK_LEVEL = 70      # below this: unlit
SAME_GAME_SECONDS = 8.0   # the winning dots stay on screen this long after a game ends


def dot_patch(image, x: int, y: int) -> Tuple[float, float, float]:
    """Mean RGB of the 3x3 patch at (x, y) of a PIL RGB image."""
    px = [image.getpixel((x + dx, y + dy)) for dx in (-1, 0, 1) for dy in (-1, 0, 1)]
    return tuple(sum(p[i] for p in px) / 9.0 for i in range(3))  # type: ignore[return-value]


def side_count(patches: Sequence[Tuple[float, float, float]]) -> Optional[int]:
    """Rounds won by one side from its three dot patches (inner to outer), or None when it isn't a clean read."""
    lit = []
    for r, g, b in patches:
        level = (r + g) / 2.0
        if level > LIT_LEVEL and r > b + 40:
            lit.append(1)
        elif level < DARK_LEVEL:
            lit.append(0)
        else:
            return None
    if lit not in ([0, 0, 0], [1, 0, 0], [1, 1, 0], [1, 1, 1]):
        return None        # dots fill from the centre; anything else is not the HUD
    return sum(lit)


def read_frame(image) -> Tuple[Optional[int], Optional[int]]:
    """(left, right) round-win counts for one frame (any size; positions scale from 640x360)."""
    image = image.convert("RGB")
    sx, sy = image.size[0] / BASE_SIZE[0], image.size[1] / BASE_SIZE[1]

    def at(points):
        return [dot_patch(image, int(round(x * sx)), int(round(y * sy))) for x, y in points]
    return side_count(at(LEFT)), side_count(at(RIGHT))


def games_in_span(reads: Sequence[Tuple[float, Optional[int], Optional[int]]], start: float, end: float,
                  rounds_to_win: int = 3) -> List[Dict]:
    """Games won inside [start, end] from time-ordered (t, left, right) reads: ``[{"end", "side"}]``.

    ``side`` is "left" or "right". A game is credited when a side's count reaches ``rounds_to_win`` after that
    side had reached ``rounds_to_win - 1`` in the same game (see the module notes on flashes and KO dimming).
    """
    games = []  # type: List[Dict]
    best = [0, 0]
    for t, left, right in reads:
        if t < start - 2 or t > end + 5 or left is None or right is None:
            continue
        if games and t - games[-1]["end"] <= SAME_GAME_SECONDS:
            continue
        now = (left, right)
        won = [name for name, i in (("left", 0), ("right", 1))
               if now[i] == rounds_to_win and best[i] == rounds_to_win - 1 and now[1 - i] < rounds_to_win]
        if won:
            games.append({"end": round(t, 3), "side": won[0]})
            best = [0, 0]
            continue
        for i in (0, 1):
            if now[i] < rounds_to_win:
                best[i] = max(best[i], now[i])
    return games


def read_frames(frames: Sequence[Dict]) -> List[Tuple[float, Optional[int], Optional[int]]]:
    """(t, left, right) for each ``{"timestamp", "path"}`` frame (a detect run's sample manifest)."""
    from PIL import Image
    out = []
    for f in sorted(frames, key=lambda f: f["timestamp"]):
        with Image.open(f["path"]) as image:
            left, right = read_frame(image)
        out.append((float(f["timestamp"]), left, right))
    return out
