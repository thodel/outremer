"""The morning healthcheck must notice a nightly that died before its gate.

Runs the real scripts with bash: nightly.sh up to a failing `git pull`, and the
nightly block of healthcheck.sh against the files such a night leaves behind.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

TEI = Path(__file__).resolve().parents[1] / "deploy" / "tei"
PATH = os.environ["PATH"]


def _fails(home: Path) -> str:
    text = (TEI / "healthcheck.sh").read_text()
    block = text[text.index("LOGDIR="):text.index("# 4. OCR canary")]
    out = subprocess.run(["bash", "-c", block + 'echo "$FAILS"'], env={"HOME": str(home), "PATH": PATH},
                         capture_output=True, text=True, check=True)
    return out.stdout.strip()


def _age(path: Path, hours: float) -> None:
    t = time.time() - hours * 3600
    os.utime(path, (t, t))


@pytest.fixture
def night(tmp_path):
    """What a good night leaves, 4.5 h before the 08:00 check."""
    logs = tmp_path / "outremer" / "logs"
    data = tmp_path / "outremer" / "work" / "site" / "data"
    logs.mkdir(parents=True)
    data.mkdir(parents=True)
    (logs / "nightly-exit").write_text("2026-12-12T03:35:59+01:00 exit=0 step=done\n")
    (logs / "gate-latest.json").write_text(json.dumps({"status": "pass"}))
    (data / "status.json").write_text(json.dumps({"run": {"fallback_chunks": 0}}))
    for p in (logs / "nightly-exit", logs / "gate-latest.json"):
        _age(p, 4.5)
    return tmp_path, logs


def test_a_good_night_is_healthy(night):
    home, _ = night
    assert _fails(home) == ""


def test_a_night_that_died_before_the_gate_is_reported(night):
    home, logs = night
    (logs / "nightly-exit").write_text("2026-12-12T03:16:01+01:00 exit=1 step=preflight\n")
    _age(logs / "gate-latest.json", 28.4)  # still the previous night's "pass"
    fails = _fails(home)
    assert "nightly-failed(exit=1 step=preflight)" in fails
    assert "gate-verdict-stale" in fails


def test_a_night_that_never_started_is_reported(night):
    home, logs = night
    for p in (logs / "nightly-exit", logs / "gate-latest.json"):
        _age(p, 28.4)
    assert "nightly-exit-missing-or-stale" in _fails(home)


def _bin(tmp_path: Path) -> Path:
    """A `flock` for machines without one (macOS)."""
    b = tmp_path / "bin"
    b.mkdir()
    (b / "flock").write_text("#!/bin/sh\nexit 0\n")
    (b / "flock").chmod(0o755)
    return b


def test_nightly_records_the_step_it_died_in(tmp_path):
    work = tmp_path / "outremer" / "work"
    work.mkdir(parents=True)  # not a git repository: the pull fails
    r = subprocess.run(["bash", str(TEI / "nightly.sh")], capture_output=True, text=True,
                       env={"HOME": str(tmp_path), "PATH": f"{_bin(tmp_path)}:{PATH}"})
    assert r.returncode != 0
    line = (tmp_path / "outremer" / "logs" / "nightly-exit").read_text()
    assert f"exit={r.returncode} step=pull" in line
