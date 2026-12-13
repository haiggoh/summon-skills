"""Door routing for hooks.json plus the spawn seam (floor rollout Task 7, summon-skills)."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _hooks():
    return json.loads((ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))


def _all_hook_commands():
    return [h.get("command") for e in _hooks()["hooks"].values()
            for hh in e for h in hh.get("hooks", [])]


def test_all_hook_commands_route_through_the_door_wrapper():
    cmds = _all_hook_commands()
    assert cmds, "no hooks registered"
    for c in cmds:
        assert c.startswith(
            'sh "${CLAUDE_PLUGIN_ROOT}/bin/ss-door" --hook '
            '"${CLAUDE_PLUGIN_ROOT}/bin/summon-skills.py" hook '), c


@pytest.mark.skipif(sys.platform != "darwin",
                    reason="the CLT-shim simulation (DEVELOPER_DIR=/nonexistent) is macOS-only")
def test_hook_command_survives_a_no_clt_spawner_path(tmp_path):
    # spawn seam: run the exact SessionStart command under the worst spawner PATH —
    # /usr/bin:/bin with DEVELOPER_DIR=/nonexistent makes /usr/bin/python3 fail (xcrun
    # resolves DEVELOPER_DIR), which the door must detect instead of executing blindly.
    # Hook mode prints ONE reason on stdout and exits 0, so the session never breaks;
    # a stub curl on PATH fails this test if the door ever tries to download (hooks
    # never install anything — Do-not 9).
    stub = tmp_path / "stub-bin"
    stub.mkdir()
    (stub / "curl").write_text('#!/bin/sh\ntouch "$0.was-called"\n', encoding="utf-8")
    (stub / "curl").chmod(0o755)
    cmd = _all_hook_commands()[0]
    cmd = cmd.replace("${CLAUDE_PLUGIN_ROOT}", str(ROOT))
    env = {"PATH": f"{stub}:/usr/bin:/bin", "DEVELOPER_DIR": "/nonexistent",
           "HOME": str(tmp_path), "TMPDIR": str(tmp_path)}
    r = subprocess.run(["sh", "-c", cmd], env=env, stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    # the reason names the dependency AND its root-free route
    assert "needs Python >= 3.9" in r.stdout, r.stdout
    assert "xcode-select --install" in r.stdout, r.stdout
    assert not (stub / "curl.was-called").exists(), "the hook door must never download"


def test_door_execs_the_real_entry_when_python_is_present():
    # happy path (the reason-path tests above never reach it): with a Python on PATH the
    # door finds it, door_execs the entry with that dir first, and the entry answers
    rc = subprocess.run(["sh", str(ROOT / "bin" / "ss-door"),
                         str(ROOT / "bin" / "summon-skills.py"), "--version"],
                        capture_output=True, text=True, timeout=30)
    assert rc.returncode == 0, rc.stderr
    version = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"]
    assert rc.stdout.strip() == version, rc.stdout


def test_ss_door_sources_the_uv_library():
    # regression guard: door_need_uv lives in lib/door/door-uv.sh and is NOT defined by
    # door.sh — a wrapper that forgets to source it breaks the private-uv route with
    # "door_need_uv: not found" (caught by the check-code 0.9.0 validator review)
    wrapper = (ROOT / "bin" / "ss-door").read_text(encoding="utf-8")
    assert "lib/door/door-uv.sh" in wrapper
    r = subprocess.run(["sh", "-c",
                        '. "$1/lib/door/door.sh"; . "$1/lib/door/door-uv.sh"; '
                        'command -v door_need_uv >/dev/null && echo LOADED',
                        "sh", str(ROOT)], capture_output=True, text=True, timeout=15)
    assert r.returncode == 0 and "LOADED" in r.stdout, r.stdout + r.stderr
