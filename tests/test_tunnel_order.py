"""The order of the tunnel list (1.69.342; the owner, 2026-12-06, with a picture of the list - at, ca, fi, fr, de1, tr2, az ...: "put the names in alphabetical order"): ONE list in the order of the names. Until then the
tunnels of one type stood together, and inside a type the tunnels of one country (1.69.62 .. 1.69.341). What stays of 2026-10-26: a problem moves nothing. The comparison runs through node."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

APP = (Path(__file__).resolve().parent.parent / "nikatel" / "web" / "app.js").read_text(encoding="utf-8")
NODE = shutil.which("node")


def _order(tunnels, cache=None, sort=None):
    start, end = APP.index("const tunKeyRow = t =>"), APP.index("\n", APP.index("const tunCmp = (x, y) =>"))
    prog = ("const state = {serversCache: [], tunRowCache: new Map(" + json.dumps(list((cache or {}).items())) + "), tunSort: " + json.dumps(sort) + "};\n"
            + "const capOf = t => { const d = (t.bw || {}).down; return d == null ? null : d; };\n" + APP[start:end]
            + "\nconst rows = " + json.dumps(tunnels) + "; console.log(JSON.stringify([...rows].sort(tunCmp).map(t => t.name)));")
    out = subprocess.run([NODE, "-e", prog], check=False, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _t(name, type_="backhaul", transport="tcp", state="up", id_=1):
    return {"id": id_, "name": name, "foreign_name": name.split("-")[0].upper(), "type": type_, "transport": transport, "state": state}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_list_of_the_day_is_in_the_order_of_its_names():
    seen = ["at-ir4", "ca-ir7", "fi-ir1", "fr-ir2", "de1-ir5", "tr2-ir2", "az-ir7", "fr-ir5", "it-ir1", "de3-ir1", "nl-ir3", "de3-ir4", "sg-ir3"]          # the order the owner's picture showed (by type, then by country)
    rows = [_t(n, "backpack" if i % 3 == 0 else "backhaul", "wss" if i % 2 else "tcpmux") for i, n in enumerate(seen)]
    assert _order(rows) == ["at-ir4", "az-ir7", "ca-ir7", "de1-ir5", "de3-ir1", "de3-ir4", "fi-ir1", "fr-ir2", "fr-ir5", "it-ir1", "nl-ir3", "sg-ir3", "tr2-ir2"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_problem_a_type_and_the_case_of_a_letter_move_nothing_and_a_number_counts_as_a_number():
    rows = [_t("us-b", state="down"), _t("DE10-a"), _t("de2-a", "paqet", ""), _t("ca-a", "chisel", "fwd"), _t("us-a")]
    got = _order(rows)
    assert got == ["ca-a", "de2-a", "DE10-a", "us-a", "us-b"]                                 # de2 before DE10, the cut us-b after us-a
    assert _order([{**r, "state": "up", "type": "backhaul"} for r in rows]) == got           # the same list whatever the state and the type


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_tunnel_that_is_being_built_again_keeps_the_place_of_the_row_it_replaces():
    rows = [_t("us-a", id_=-1), _t("ca-a"), _t("de2-a")]
    assert _order(rows, {"us-a": _t("us-a", state="down")}) == ["ca-a", "de2-a", "us-a"] and _order(rows) == ["ca-a", "de2-a", "us-a"]


def test_the_list_is_drawn_as_one_list_by_name_without_groups_or_head_rows():
    assert '<tbody>${[...rows].sort(tunCmp).map(row).join("")}</tbody>' in APP

    for gone in ("tunGroups", "tunKind", "tunLoc", "tunGroupHead", "tunGroupToggle", "tun-ghead", "nk.tgoff", "const sortType ="):
        assert gone not in APP, gone


def _row(name, type_, transport, **kw):
    return {**_t(name, type_, transport), **kw}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_column_head_sorts_the_list_either_way_and_a_row_without_a_value_goes_last():
    """The owner (2026-12-21): two small arrows beside the name of every column - the list takes that order; the names stay the default."""
    rows = [
        _row("b-1", "backhaul", "tcp", bw={"down": 300}, rtt_ms=90, iran_name="ir-n05", foreign_name="DE1", record={"port_mapping": "8443"}),
        _row("a-1", "paqet", "", bw={"down": 800}, rtt_ms=20, iran_name="ir-n02", foreign_name="AT", forwarded_ports=[443, 80]),
        _row("c-1", "chisel", "fwd", iran_name="ir-n10", foreign_name="US", state="down"),             # no capacity, no ping, no port
        _row("d-1", "backpack", "wssmux", bw={"down": 300}, rtt_ms=55, iran_name="ir-n03", foreign_name="FR", forwarded_ports=[2096]),
    ]

    def by(k, d):
        return _order(rows, sort={"k": k, "d": d})

    assert _order(rows) == ["a-1", "b-1", "c-1", "d-1"] == by("name", 1) and by("name", -1) == ["d-1", "c-1", "b-1", "a-1"]
    assert by("type", 1) == ["b-1", "d-1", "c-1", "a-1"] and by("type", -1) == ["a-1", "c-1", "d-1", "b-1"]
    assert by("bw", 1) == ["b-1", "d-1", "a-1", "c-1"] and by("bw", -1) == ["a-1", "b-1", "d-1", "c-1"]          # the two with 300 keep the order of the names; the one with no value is last both ways
    assert by("iran", 1) == ["a-1", "d-1", "b-1", "c-1"] and by("iran", -1) == ["c-1", "b-1", "d-1", "a-1"]
    assert by("ping", 1) == ["a-1", "d-1", "b-1", "c-1"] and by("ping", -1) == ["b-1", "d-1", "a-1", "c-1"]      # a cut tunnel has no ping: last both ways
    assert by("foreign", 1) == ["a-1", "b-1", "d-1", "c-1"] and by("foreign", -1) == ["c-1", "d-1", "b-1", "a-1"]
    assert by("ports", 1) == ["a-1", "d-1", "b-1", "c-1"] and by("ports", -1) == ["b-1", "d-1", "a-1", "c-1"]    # the lowest port of a row, as a number (80, 2096, 8443)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_choice_that_is_not_known_opens_the_list_by_name():
    rows = [_t("us-a"), _t("ca-a"), _t("de2-a")]
    for bad in ({"k": "nope", "d": -1}, {"k": "bw", "d": 5}, "bw", None):
        assert _order(rows, sort=bad) == ["ca-a", "de2-a", "us-a"]


def test_every_column_head_has_two_arrows_that_are_not_buttons_and_the_choice_is_kept():
    """fluid.js treats a head with a button as a tool column that never drops out, and reads the words of a head to know the column: the arrows are plain elements without text."""
    css = (Path(__file__).resolve().parent.parent / "nikatel" / "web" / "app.css").read_text(encoding="utf-8")
    for k in ("name", "type", "bw", "iran", "ping", "foreign", "ports"):
        assert f'${{srt("{k}")}}' in APP, k
    assert APP.count("${srt(") == 7
    mark = APP[APP.index("const srt = k =>"):APP.index("window.tunSortBy")]
    assert "<button" not in mark and "<title" not in mark and 'role="button" tabindex="0"' in mark and "event.stopPropagation()" in mark
    assert 'localStorage.setItem("nk.tunsort"' in APP and 'localStorage.getItem("nk.tunsort")' in APP and "state.tunSort = s.k === k && s.d === d ? null : {k, d};" in APP
    assert ".tun-tbl th .srt-a.on {" in css and ".tun-tbl th .srt-a:focus-visible {" in css
