"""The order of the tunnel list (1.69.342; the owner, 2026-12-06, with a picture of the list - at, ca, fi, fr, de1, tr2, az ...: "put the names in alphabetical order"): ONE list in the order of the names. Until then the
tunnels of one type stood together, and inside a type the tunnels of one country (1.69.62 .. 1.69.341). What stays of 2026-10-26: a problem moves nothing. The comparison runs through node."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

APP = (Path(__file__).resolve().parent.parent / "nikatel" / "web" / "app.js").read_text(encoding="utf-8")
NODE = shutil.which("node")


def _order(tunnels, cache=None):
    start, end = APP.index("const tunKeyRow = t =>"), APP.index("\n", APP.index("const tunCmp = (x, y) =>"))
    prog = ("const state = {serversCache: [], tunRowCache: new Map(" + json.dumps(list((cache or {}).items())) + ")};\n" + APP[start:end]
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
