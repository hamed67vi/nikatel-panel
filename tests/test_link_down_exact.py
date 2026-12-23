"""The stop script of a link deletes only its OWN firewall rules (1.69.391). Until then the script of the link X matched every tag that begins with nikatel-gre-X, so the removal or a restart of a tunnel took the rules
of its standby (X-sb), its far standby (X-fs) and the new tunnel of its move (X-mv) with it - and on a foreign server whose abuse rules drop what goes to 10.0.0.0/8 the sibling carried nothing for up to a minute.
The scripts run here against a fake `iptables` that prints a list of rules and writes down what it is asked to delete."""
import inspect
import os
import subprocess

from nikatel.services import builder, orphans
from nikatel.ssh import ACTIONS

RULES = """-A INPUT -i it-north3 -m comment --comment nikatel-gre-it-north3 -j ACCEPT
-A INPUT -i it-north3-sb -m comment --comment nikatel-gre-it-north3-sb -j ACCEPT
-A OUTPUT -o it-north3-sb -m comment --comment nikatel-gre-it-north3-sb -j ACCEPT
-A OUTPUT -o it-north3-mv -m comment --comment nikatel-gre-it-north3-mv -j ACCEPT
-A OUTPUT -o it-north3 -m comment --comment nikatel-gre-it-north3 -j ACCEPT
"""
PREFIX, EXACT = 'grep -- "--comment $TAG" |', 'grep -F -- "--comment $TAG " |'


class Box:
    def __init__(self, tmp):
        self.tmp, self.calls = tmp, tmp / "calls"
        (tmp / "rules").write_text(RULES)
        fake = tmp / "iptables"
        fake.write_text(f'#!/bin/sh\ncase " $* " in *" -S "*) cat "{tmp}/rules";; *) echo "$*" >> "{self.calls}";; esac\n')
        fake.chmod(0o755)
        self.env = {**os.environ, "PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}"}

    def run(self, script, **env):
        return subprocess.run(["sh", "-c", script], env={**self.env, **env}, capture_output=True, text=True, timeout=30, check=False)

    def deleted(self):
        text = self.calls.read_text() if self.calls.exists() else ""
        self.calls.unlink(missing_ok=True)
        return text


def test_the_stop_script_of_a_link_leaves_the_rules_of_its_siblings(tmp_path):
    box = Box(tmp_path)
    assert box.run('TAG="nikatel-gre-it-north3"\n' + builder._LINK_FW_DOWN).returncode == 0
    gone = box.deleted()
    assert "-D INPUT -i it-north3 -m comment --comment nikatel-gre-it-north3 -j ACCEPT" in gone and "-D OUTPUT -o it-north3 -m comment" in gone
    assert "-sb" not in gone and "-mv" not in gone                                       # the standby and the new tunnel of a move keep theirs
    assert PREFIX not in inspect.getsource(builder) and inspect.getsource(builder).count(EXACT) == 4


def test_the_scripts_that_are_on_a_server_already_are_corrected_in_place(tmp_path):
    box, sbin = Box(tmp_path), tmp_path / "sbin"
    sbin.mkdir()
    old = '#!/bin/sh\nTAG="nikatel-gre-it-north3"\n' + builder._LINK_FW_DOWN.replace(EXACT, PREFIX)
    script = sbin / "nikatel-gre-down-it-north3"
    script.write_text(old)
    (sbin / "nikatel-gre-up-it-north3").write_text(old)                                  # not a stop script: never touched
    assert box.run(f'sh "{script}"').returncode == 0 and "-sb" in box.deleted()          # what it did until now: the rules of the standby went too
    r = box.run(ACTIONS["link_down_exact"][0], NIKATEL_SBIN=str(sbin))
    assert r.returncode == 0 and r.stdout.strip() == "DOWN_EXACT 1", r.stdout + r.stderr
    assert PREFIX not in script.read_text() and script.read_text().count(EXACT) == 2 and (sbin / "nikatel-gre-up-it-north3").read_text() == old
    assert box.run(f'sh "{script}"').returncode == 0
    gone = box.deleted()
    assert "nikatel-gre-it-north3 -j ACCEPT" in gone and "-sb" not in gone and "-mv" not in gone
    assert box.run(ACTIONS["link_down_exact"][0], NIKATEL_SBIN=str(sbin)).stdout.strip() == "DOWN_EXACT 0"          # run again: nothing left to correct


def test_the_removal_corrects_its_own_script_first_and_the_sweep_finds_the_rest():
    remove = ACTIONS["remove_tunnel_files"][0]
    assert remove.index("sed -i") < remove.index("systemctl disable --now \"nikatel-gre-$n.service\"")          # (the unit's stop runs the script: it is corrected before)
    assert 'echo "D $(grep -l' in ACTIONS["orphan_look"][0]
    assert orphans.parse_old_downs("U backhaul-iran-tcpmux-9904.service active 3\nL it-north3 120\nD 4\nG x.service\n") == 4
    assert orphans.parse_old_downs("U backhaul-iran-tcpmux-9904.service active 3\n") == 0 and orphans.parse_old_downs("D many\n") == 0
