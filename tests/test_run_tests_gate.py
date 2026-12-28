"""run-tests.sh: one suite at a time, leftovers on disk, first to go if memory ends."""

import fcntl
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not shutil.which("flock"),
    reason="the gate only acts on Linux hosts with flock",
)


def executable(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)


@pytest.fixture
def suite(tmp_path):
    """A copy of run-tests.sh whose Python only records how it was started."""
    shutil.copy(ROOT / "run-tests.sh", tmp_path / "run-tests.sh")
    record = tmp_path / "started"
    executable(
        tmp_path / ".venv/bin/python",
        '[[ "$*" == *"-m pytest"* && "$*" != *--version* ]] || exit 0\n'
        f'echo "$TMPDIR $(cat /proc/self/oom_score_adj)" > "{record}"\n',
    )
    lock = tmp_path / "suite.lock"

    def run(*, earlyoom=False, free_mib=9000, wait=1, **extra):
        executable(tmp_path / "bin/pgrep", f"exit {0 if earlyoom else 1}\n")
        half = free_mib * 1024 // 2
        meminfo = tmp_path / "meminfo"
        meminfo.write_text(f"MemAvailable: {half} kB\nSwapFree: {half} kB\n")
        env = {k: v for k, v in os.environ.items() if k not in {"CI", "TMPDIR"}}
        env |= {
            "PATH": f"{tmp_path / 'bin'}:{env['PATH']}",
            "TEST_SUITE_LOCK": str(lock),
            "TEST_SUITE_MEMINFO": str(meminfo),
            "TEST_SUITE_WAIT": str(wait),
        }
        env |= extra
        record.unlink(missing_ok=True)
        done = subprocess.run(
            [tmp_path / "run-tests.sh"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        started = record.read_text().split() if record.exists() else None
        return done, started

    run.lock = lock
    return run


def test_leftovers_go_to_disk_and_the_suite_is_the_first_to_go(suite):
    done, started = suite()

    assert done.returncode == 0, done.stderr
    assert started[0] == "/var/tmp"
    assert int(started[1]) >= 500


def test_a_chosen_temporary_directory_is_respected(suite, tmp_path):
    _, started = suite(TMPDIR=str(tmp_path))

    assert started[0] == str(tmp_path)


def test_a_second_suite_waits_for_the_first(suite):
    with suite.lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        done, started = suite()
        assert (done.returncode, started) == (75, None)
        assert "Another test suite" in done.stderr

    done, started = suite()
    assert done.returncode == 0 and started


def test_with_earlyoom_the_suite_starts_only_when_it_fits(suite):
    done, started = suite(earlyoom=True, free_mib=4900)
    assert (done.returncode, started) == (75, None)
    assert "memory" in done.stderr

    done, started = suite(earlyoom=True, free_mib=5100)
    assert done.returncode == 0 and started

    done, started = suite(earlyoom=False, free_mib=1000)
    assert done.returncode == 0 and started


def test_ci_runs_without_the_gate(suite):
    with suite.lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        done, started = suite(CI="true")

    assert done.returncode == 0 and started
