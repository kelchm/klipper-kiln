"""Regenerate the panel's SMALL table from the X.Org Misc Fixed 5x8 BDF subset."""

from pathlib import Path
from string import ascii_lowercase, ascii_uppercase, digits

TOOLS = Path(__file__).resolve().parent
SOURCE = TOOLS / "fonts" / "5x8.bdf"
PANEL = TOOLS.parent / "kiln" / "panel" / "fonts.py"
CHARS = digits + ascii_uppercase + ascii_lowercase + "°/!?-+:.~%><▲↑↓→ '=…—_,()#"


def masks() -> dict[str, str]:
    result = {}
    for block in SOURCE.read_text(encoding="ascii").split("STARTCHAR ")[1:]:
        header, bitmap = block.split("BITMAP\n")
        fields = dict(line.split(" ", 1) for line in header.splitlines()[1:])
        char = chr(int(fields["ENCODING"]))
        if char not in CHARS:  # The BDF also retains its default character (encoding 0).
            continue
        if fields["DWIDTH"] != "5 0" or fields["BBX"] != "5 8 0 -1":
            raise ValueError(f"Unexpected cell for {char!r}")
        rows = bytes.fromhex(bitmap.split("ENDCHAR")[0])
        if len(rows) != 8 or any(row & 7 for row in rows):
            raise ValueError(f"Invalid 5x8 bitmap for {char!r}")
        # BDF rows are left-aligned in a byte. The panel reads bit 4 first.
        result[char] = bytes(row >> 3 for row in rows).hex()
    return result


def main() -> None:
    glyphs = masks()
    source = PANEL.read_text(encoding="utf-8")
    start = source.index("SMALL = {\n") + len("SMALL = {\n")
    end = source.index("\n}", start)
    rows = "\n".join(f'    "{c}": "{glyphs[c]}",' for c in CHARS)
    PANEL.write_text(source[:start] + rows + source[end:], encoding="utf-8")


if __name__ == "__main__":
    main()
