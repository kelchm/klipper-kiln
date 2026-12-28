"""Draw in UC1701 page order. Its flush buffers alias each page for life."""

from collections.abc import Sequence
from itertools import pairwise

from .fonts import LARGE, SMALL, glyph

Pages = list[bytearray]


def safe(s: str) -> str:
    return "".join(c if c in SMALL else "?" for c in s)


def width(s: str) -> int:
    return max(0, sum(glyph(c)[0] for c in safe(s)) - 1)


def fit(s: str, limit: int) -> str:
    s = safe(s)
    if width(s) <= limit:
        return s
    if limit < width("…"):
        return ""
    used = width("…")
    for i, c in enumerate(s):
        used += glyph(c)[0]
        if used > limit:
            return s[:i].rstrip() + "…"
    return s


class Bitmap:
    def __init__(self, pages: Pages):
        self.pages = pages

    def clear(self) -> None:
        for page in self.pages:
            page[:] = bytes(128)

    def pixel(self, x: int, y: int, ink: bool = True) -> None:
        if not (0 <= x < 128 and 0 <= y < 64):
            raise ValueError((x, y))
        page = self.pages[y >> 3]
        mask = 1 << (y & 7)
        if ink:
            page[x] |= mask
        else:
            page[x] &= ~mask

    def line(self, x: int, y: int, end_x: int, end_y: int, *, dotted: bool = False) -> None:
        dx, dy = end_x - x, end_y - y
        n = max(1, abs(dx), abs(dy))
        for i in range(n + 1):
            if not dotted or i % 3 == 0 or i == n:
                self.pixel(x + round(i * dx / n), y + round(i * dy / n))

    def rect(
        self, x: int, y: int, w: int, h: int, ink: bool = True, *, outline: bool = False
    ) -> None:
        for j in range(h):
            for i in range(w):
                if not outline or i in (0, w - 1) or j in (0, h - 1):
                    self.pixel(x + i, y + j, ink)

    def disc(self, x: int, y: int, solid: bool, ink: bool = True) -> None:
        for j, w in enumerate((3, 5, 7, 7, 7, 5, 3)):
            for i in range(w):
                if solid or j in (0, 6) or i in (0, w - 1):
                    self.pixel(x + 3 - w // 2 + i, y + j, ink)

    def plot(self, points: Sequence[tuple[int, int]], cursor: tuple[int, int]) -> None:
        for (x, y), (xx, yy) in pairwise(points):
            self.line(x, y, xx, yy, dotted=x >= cursor[0])
        self.rect(cursor[0] - 1, cursor[1] - 1, 3, 3)

    def text(self, x: int, y: int, s: str, *, align: str = "left", inverse: bool = False) -> None:
        if align == "right":
            x -= width(s)
        elif align == "center":
            x -= width(s) // 2
        for c in safe(s):
            advance, points = glyph(c)
            for i, j in points:
                self.pixel(x + i, y + j, not inverse)
            x += advance

    def large(self, s: str, right: int = 128, top: int = 14, *, giant: bool = False) -> None:
        size = 30 if len(s) * 18 <= right and all(c in LARGE[30] for c in s) else 24
        if giant and len(s) <= 6:
            size = 35
        if len(s) * 14 > right:
            self.text(right // 2, top + 8, fit(s, right), align="center")
            return
        advance = glyph(s[0], size)[0]
        x = (right - len(s) * advance) // 2
        y = top + (3 if size == 24 else 0)
        for c in s:
            for i, j in glyph(c, size)[1]:
                self.pixel(x + i, y + j)
            x += advance
