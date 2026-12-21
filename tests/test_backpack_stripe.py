"""BackPack 2.1 Stripe (speed = "stripe"): every tunnel connection of a TCP / TCP Mux tunnel over several sockets, for routes that slow each connection on its own. It is an option of a build, off unless asked for.
Tested: the two tomls (both ends say stripe, only the foreign end says how many sockets), the transports it is refused on, the limits of the number, the release check, and what the pin does with it."""
import types

import pytest

from nikatel.services import build_other as bo
from nikatel.services import engines


def _texts(transport, **opts):
    return bo.backpack_texts("203.0.113.7", 8443, "tok", transport, bo.parse_ports("8075=8072"), 39400, "turbo", opts)


@pytest.mark.parametrize("transport", ["tcp", "tcpmux"])
def test_stripe_is_on_both_ends_and_the_number_of_sockets_only_on_the_foreign_end(transport):
    server, client = _texts(transport, speed="stripe", stripe_conns=6)
    assert 'speed = "stripe"' in server and "stripe_conns" not in server
    assert 'speed = "stripe"' in client and "stripe_conns = 6" in client


@pytest.mark.parametrize("transport", ["tcp", "tcpmux", "ws", "wsmux", "wss", "wssmux", "stealth"])
def test_no_stripe_unless_asked_for(transport):
    server, client = _texts(transport)
    assert "stripe" not in server and "stripe" not in client and "speed" not in server


@pytest.mark.parametrize("transport", ["ws", "wsmux", "wss", "wssmux", "stealth", "kcp"])
def test_the_transports_that_do_not_run_stripe_never_get_it(transport):
    server, client = _texts(transport, speed="stripe")
    assert "stripe" not in server and "stripe" not in client


@pytest.mark.parametrize("given,want", [(None, 8), ("", 8), (8, 8), (1, 2), (99, 32), ("12", 12), ("x", 8)])
def test_the_number_of_sockets_is_two_to_thirty_two_and_eight_when_not_said(given, want):
    assert bo.stripe_conns({"stripe_conns": given}) == want


def test_a_build_refuses_what_the_release_does_not_run(monkeypatch):
    from nikatel.config import get_settings

    monkeypatch.setattr(get_settings(), "read_only", False)

    with pytest.raises(ValueError, match="TCP and TCP Mux only"):
        bo.start_build(1, 2, "8075=8072", "backpack", "wssmux", {"speed": "stripe"})

    with pytest.raises(ValueError, match="stripe"):
        bo.start_build(1, 2, "8075=8072", "backpack", "tcpmux", {"speed": "turbo"})


@pytest.mark.parametrize("release,minimum,ok", [("v2.1.0", "v2.1.0", True), ("v2.1.1", "v2.1.0", True), ("v2.10.0", "v2.1.0", True), ("v3.0.0", "v2.1.0", True), ("v2.0.0", "v2.1.0", False), ("v1.8.5", "v2.1.0", False),
                                                  ("", "v2.1.0", False), ("latest", "v2.1.0", False), (None, "v2.1.0", False)])
def test_a_release_is_compared_by_its_numbers_and_one_that_is_not_known_is_not_trusted(release, minimum, ok):
    assert engines.release_at_least(release, minimum) is ok


def test_the_release_of_the_cached_build_is_the_versioned_copy_that_has_the_same_bytes(monkeypatch, tmp_path):
    monkeypatch.setattr(engines, "get_settings", lambda: types.SimpleNamespace(data_dir=tmp_path / "data"))
    d = tmp_path / "engines"
    d.mkdir()
    assert engines.cached_version("backpack") == ""                                                              # (no cache at all)
    (d / "backpack").write_bytes(b"n" * 1_200_000)
    assert engines.cached_version("backpack") == ""                                                              # (a build without a versioned copy: not known)
    (d / "backpack-v2.0.0").write_bytes(b"o" * 1_200_000)
    assert engines.cached_version("backpack") == ""                                                              # (the same size, other bytes)
    (d / "backpack-v2.1.0").write_bytes(b"n" * 1_200_000)
    assert engines.cached_version("backpack") == "v2.1.0"
    (d / "backpack-arm64").write_bytes(b"a" * 1_200_000)
    (d / "backpack-arm64-v2.1.0").write_bytes(b"a" * 1_200_000)
    assert engines.cached_version("backpack", "arm64") == "v2.1.0" and engines.cached_version("backpack") == "v2.1.0"      # (the ARM copy is not mistaken for an x86 one)
