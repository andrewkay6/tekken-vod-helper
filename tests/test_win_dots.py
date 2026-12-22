import unittest

from PIL import Image

from tekken_vod_helper import win_dots as wd

GOLD, DARK = (255, 252, 200), (38, 34, 30)


def frame(left, right, size=(640, 360)):
    im = Image.new("RGB", size, (90, 120, 130))
    sx, sy = size[0] / 640, size[1] / 360
    for points, n in ((wd.LEFT, left), (wd.RIGHT, right)):
        for i, (x, y) in enumerate(points):
            cx, cy = int(round(x * sx)), int(round(y * sy))
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    im.putpixel((cx + dx, cy + dy), GOLD if i < n else DARK)
    return im


class ReadTests(unittest.TestCase):
    def test_counts_fill_from_the_centre_at_any_size(self):
        self.assertEqual(wd.read_frame(frame(2, 1)), (2, 1))
        self.assertEqual(wd.read_frame(frame(3, 0, (1920, 1080))), (3, 0))

    def test_a_non_hud_frame_is_not_a_read(self):
        self.assertEqual(wd.read_frame(Image.new("RGB", (640, 360), (140, 140, 140))), (None, None))
        self.assertIsNone(wd.side_count([GOLD, DARK, GOLD]))


class GameTests(unittest.TestCase):
    def test_bb12_set_10_flash_and_ko_dimming(self):
        reads = [(1, 0, 0), (40, 1, 0), (80, 2, 0), (102, 3, 0),          # left wins game 1
                 (106, 0, 0), (130, 2, 2), (150, 2, 3),                     # right wins game 2
                 (160, 0, 0), (170, 0, 1), (171, 0, 3), (172, 1, 1),        # a hit flash: 0-1 read as 0-3
                 (200, 2, 1), (230, 2, 0), (231, 3, 1)]                     # KO dimming, then left wins
        games = wd.games_in_span(reads, 0, 240)
        self.assertEqual([(g["end"], g["side"]) for g in games], [(102, "left"), (150, "right"), (231, "left")])

    def test_only_reads_inside_the_set(self):
        reads = [(10, 2, 0), (11, 3, 0), (500, 2, 0), (501, 3, 0)]
        self.assertEqual(wd.games_in_span(reads, 400, 600), [{"end": 501, "side": "left"}])


if __name__ == "__main__":
    unittest.main()
