"""(1.69.431) A new server that Docker refuses: Docker from the system's own packages and the node image carried over from another node, before the official installer runs."""
from pathlib import Path

import pytest

from nikatel import ssh
from nikatel.services import pg_nodes

IMG = pg_nodes.NODE_IMAGE


def look(**kw):
    return {"DOCKER": "no", "CLI": "no", "APT": "yes", "GET": "200", "HUB": "401", "IMAGE": "no", **kw}


def test_healthy_server_is_left_to_the_installer():
    assert pg_nodes.docker_plan(look()) == (False, False)


def test_refused_server_gets_own_docker_and_a_carried_image():
    assert pg_nodes.docker_plan(look(GET="403", HUB="403")) == (True, True)


def test_installer_refused_but_hub_answers():
    assert pg_nodes.docker_plan(look(GET="403")) == (True, False)
    assert pg_nodes.docker_plan(look(GET="000")) == (True, False)


def test_docker_there_and_hub_refused_carries_only_the_image():
    assert pg_nodes.docker_plan(look(DOCKER="yes", GET="403", HUB="403")) == (False, True)


def test_image_already_there_is_not_carried_again():
    assert pg_nodes.docker_plan(look(DOCKER="yes", GET="403", HUB="403", IMAGE="yes")) == (False, False)


def test_no_apt_no_own_docker_and_then_no_image():
    assert pg_nodes.docker_plan(look(APT="no", GET="403", HUB="403")) == (False, False)


def test_actions_render_and_refuse_a_bad_image_name():
    for name in ("pgnode_reach", "pgnode_image_save", "pgnode_image_load"):
        assert IMG in ssh.render_action(name, {"IMAGE": IMG})

        with pytest.raises(ValueError):
            ssh.render_action(name, {"IMAGE": "x; rm -rf /"})

    own = ssh.render_action("pgnode_docker_own", {})
    assert "docker.io" in own and "docker-compose-v2" in own and "get.docker.com" not in own
    assert "rm -f /var/tmp/nikatel-pgnode-image.tgz" in ssh.render_action("pgnode_image_clean", {})


class Fake:
    def __init__(self, reach, donors):
        self.reach, self.donors, self.calls, self.copies, self.said = reach, donors, [], [], []

    def run_action(self, node, name, params=None, timeout=90):
        self.calls.append((node, name))

        if name == "pgnode_reach":
            return self.reach

        if name == "pgnode_docker_own":
            return "DOCKER_OWN_OK Docker version 29"

        if name == "pgnode_image_save":
            return self.donors.get(node, "NOIMAGE")

        if name == "pgnode_image_load":
            return "LOADED"

        return "CLEAN"

    def copy_file(self, node, local, remote, to_server=True, timeout=240):
        self.copies.append((node, to_server))

        if not to_server:
            Path(local).write_bytes(b"x")

        return ""


@pytest.fixture
def world(monkeypatch, tmp_path):
    def make(reach, donors):
        f = Fake(reach, donors)
        monkeypatch.setattr(ssh, "run_action", f.run_action)
        monkeypatch.setattr(ssh, "copy_file", f.copy_file)
        monkeypatch.setattr(pg_nodes.extras, "_node", lambda sid: (f"n{sid}", f"s{sid}", ""))
        monkeypatch.setattr(pg_nodes.autopilot, "_say", lambda aid, text, **kw: f.said.append(text))
        monkeypatch.setattr(pg_nodes, "_servers", lambda: [{"id": i, "name": f"s{i}", "role": "foreign", "enabled": True, "online": True} for i in (1, 2, 3, 9)] + [{"id": 5, "name": "ir", "role": "iran", "enabled": True, "online": True}])
        monkeypatch.setattr(pg_nodes.get_settings(), "data_dir", tmp_path, raising=False)
        return f

    return make


def test_story_of_a_refused_server(world, tmp_path):
    f = world("DOCKER no\nCLI no\nAPT yes\nGET 403\nHUB 403\nIMAGE no\n", {"n2": "SAVED 43645355"})
    pg_nodes._docker_ready(1, 9, "new")
    names = [n for _, n in f.calls]
    assert names[:2] == ["pgnode_reach", "pgnode_docker_own"] and names[-1] == "pgnode_image_load"
    assert ("n9", "pgnode_image_save") not in f.calls and ("n5", "pgnode_image_save") not in f.calls          # never itself, never an Iran server
    assert f.copies == [("n2", False), ("n9", True)]
    assert ("n2", "pgnode_image_clean") in f.calls and not list(tmp_path.glob("pgnode-image-*"))               # nothing is left behind
    assert any("taken from s2" in t for t in f.said)


def test_healthy_server_runs_nothing_more(world):
    f = world("DOCKER no\nCLI no\nAPT yes\nGET 200\nHUB 401\nIMAGE no\n", {})
    pg_nodes._docker_ready(1, 9, "new")
    assert [n for _, n in f.calls] == ["pgnode_reach"] and not f.said


def test_no_donor_is_told_and_never_raises(world):
    f = world("DOCKER yes\nCLI no\nAPT yes\nGET 403\nHUB 403\nIMAGE no\n", {})
    pg_nodes._docker_ready(1, 9, "new")
    assert any("could not be carried over" in t for t in f.said) and not f.copies


def test_a_broken_look_is_swallowed(world, monkeypatch):
    world("", {})
    monkeypatch.setattr(ssh, "run_action", lambda *a, **k: (_ for _ in ()).throw(ssh.SSHError("no answer")))
    pg_nodes._docker_ready(1, 9, "new")
