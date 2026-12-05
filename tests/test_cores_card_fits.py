"""The Tunnel cores card shows every row (the owner, 2026-12-05, with a picture: the last row, "WireGuard tools" and its button "Put on 20 servers", was cut in half at the bottom of the card).

Why it happened: the card sits in a grid row of a fixed height (316 px) and its box clips what does not fit. Six cores and the WireGuard row were seven rows of 38 px, and the xhttps core (`xtun`) had made the sixth core: the room was gone.

What is tested: the CSS - the rows of the list, counted from the real list of cores plus the WireGuard row, fit the room the card leaves them, and a card with more rows than room scrolls in its box instead of cutting a row. NOT tested: a real browser."""
import re
from pathlib import Path

from nikatel.services import engines

WEB = Path(__file__).resolve().parents[1] / "nikatel" / "web"
CARD_ROW = 316          # `.abt-grid` second row, in lab.css
CARD_FRAME = 2 + 24     # the card's border and its padding (12 px above and below)
HEAD = 48               # the title line with its small line under it (the icon is 40 px)
GAP = 8                 # `.abt-cb` margin-top


def _css() -> str:
    return (WEB / "lab.css").read_text(encoding="utf-8")


def test_the_cores_list_fits_the_card():
    css = _css()
    assert f"grid-template-rows: auto {CARD_ROW}px;" in css, "the card row changed: change the room here too"
    row = int(re.search(r"\.tcr-row \{[^}]*min-height: (\d+)px", css).group(1))
    rows = len(engines.ENGINES) + 1          # the cores and the WireGuard tools row
    need = rows * row + 2                    # + the border of the list
    room = CARD_ROW - CARD_FRAME - HEAD - GAP
    assert need <= room, f"{rows} rows of {row} px need {need} px and the card leaves {room} px: a row is cut"


def test_a_card_with_more_rows_than_room_scrolls_and_does_not_cut():
    css = _css()
    box = re.search(r"html body #page #eng-box \{ overflow-x: hidden; overflow-y: auto;", css)
    assert box, "the box of the cores scrolls when its rows do not fit"
    assert re.search(r"\.tcr-list \{[^}]*flex: none;", css), "the list keeps its own height (it does not shrink and clip its rows)"
