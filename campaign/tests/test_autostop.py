"""autostop.sh powers off only after two quiet checks in a row, and never while a lane is active or activating."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "autostop.sh"


def run(tmp_path: Path, states: list[str], lanes: tuple[str, ...] = ("l1", "l2")) -> subprocess.CompletedProcess:
    """states: one line per check, the space-separated is-active output of the lanes (a stub systemctl replays them)."""
    seq = tmp_path / "seq"
    seq.write_text("\n".join(states) + "\n")
    stub = tmp_path / "systemctl"
    stub.write_text(f"""#!/usr/bin/env bash
n=$(cat {tmp_path}/n 2>/dev/null || echo 0); n=$((n + 1)); echo $n > {tmp_path}/n
line=$(sed -n "${{n}}p" {seq}); [ -n "$line" ] || line=$(tail -1 {seq})
tr ' ' '\\n' <<<"$line"
""")
    stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "AUTOSTOP_DELAY_S": "0", "AUTOSTOP_EVERY_S": "0",
           "AUTOSTOP_CMD": f"touch {tmp_path}/off"}
    return subprocess.run(["bash", str(SCRIPT), *lanes], env=env, capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("states, checks", [
    (["inactive inactive", "inactive inactive"], 2),
    (["active inactive", "inactive inactive", "inactive inactive"], 3),
    (["inactive inactive", "activating inactive", "inactive inactive", "inactive inactive"], 4),  # a restart resets
    (["active active", "inactive reloading", "failed inactive", "inactive inactive"], 4),
])
def test_powers_off_after_two_quiet_checks(tmp_path: Path, states: list[str], checks: int) -> None:
    p = run(tmp_path, states)
    assert p.returncode == 0, p.stderr
    assert (tmp_path / "off").exists()
    assert int((tmp_path / "n").read_text()) == checks


def test_needs_a_lane(tmp_path: Path) -> None:
    p = run(tmp_path, ["inactive"], lanes=())
    assert p.returncode == 2 and not (tmp_path / "off").exists()
