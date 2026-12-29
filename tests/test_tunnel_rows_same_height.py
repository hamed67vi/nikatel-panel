"""The rows of the tunnel list have one height (the owner, 2026-12-28)."""
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "nikatel" / "web"
JS = (WEB / "app.js").read_text(encoding="utf-8")
CSS = (WEB / "lab.css").read_text(encoding="utf-8")


def test_the_ports_never_make_a_row_taller():
    cell = JS.split("const portsCell = t => {", 1)[1].split("\n  };", 1)[0]
    assert '<td class="td-pts">${portsCell(t)}</td>' in JS
    assert "list.slice(0, 2)" in cell and "<em>+${more}</em>" in cell
    assert "[...all.filter(bad), ...all.filter(p => !bad(p))]" in cell      # a port that does not listen is never hidden behind "+N"
    assert "(not listening)" in cell                                        # and the tip holds the whole list


def test_every_row_has_one_height_on_a_computer():
    block = CSS.split("the tunnel list: ONE height for every row", 1)[1]
    assert "@media (min-width: 761px) {" in block
    row = block.split("html body #page .tun-tbl tbody tr.clk > td {", 1)[1].split("}", 1)[0]
    assert "white-space: nowrap" in row and "padding-top: 0" in row
    assert "tbody tr.clk > td { height: 50px !important;" in (WEB / "one.css").read_text(encoding="utf-8")          # (1.69.433: 50 px instead of 64, for the servers too)
