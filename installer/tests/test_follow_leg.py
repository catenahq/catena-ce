"""follow_leg.py: after a dropped connection, the leg's log from the first line
the installer did not see, then the leg's own status.

Run: uv run pytest installer/tests/test_follow_leg.py
"""
from __future__ import annotations

import fcntl
import io
import subprocess
import sys
import threading
import time

from catena_installer import follow_leg, install, tree


def _log(tmp_path, *lines: str):
    log = tmp_path / "system-20260101T000000Z.log"
    log.write_text("".join(f"{line}\n" for line in lines))
    return log


def test_a_finished_leg_prints_the_lines_not_seen_and_its_status(tmp_path):
    log = _log(tmp_path, "catena-install: logging to x", "seen", "not seen", "last")
    log.with_name(log.name + ".rc").write_text("3\n")
    out = io.BytesIO()
    assert follow_leg.follow(str(log), 2, out, lock=str(tmp_path / "lock")) == 3
    assert out.getvalue() == b"not seen\nlast\n"


def test_a_running_leg_is_followed_until_it_writes_its_status(tmp_path):
    log = _log(tmp_path, "first")
    lock = tmp_path / "lock"
    holder = lock.open("w")
    fcntl.flock(holder, fcntl.LOCK_EX)

    def leg():
        time.sleep(0.1)
        with log.open("a") as fh:
            fh.write("second\n")
        time.sleep(0.1)
        with log.open("a") as fh:
            fh.write("third\n")
        log.with_name(log.name + ".rc").write_text("0\n")
        holder.close()

    threading.Thread(target=leg).start()
    out = io.BytesIO()
    assert follow_leg.follow(str(log), 1, out, lock=str(lock), poll=0.02) == 0
    assert out.getvalue() == b"second\nthird\n"


def test_a_leg_gone_without_a_status_says_so(tmp_path):
    log = _log(tmp_path, "first", "killed here")
    out = io.BytesIO()
    assert follow_leg.follow(str(log), 1, out, lock=str(tmp_path / "lock")) == follow_leg.GONE
    assert out.getvalue() == b"killed here\n"
    assert follow_leg.GONE == install.LEG_GONE


def test_it_runs_as_the_installer_sends_it(tmp_path):
    """Its text through `python3 -c`, with nothing beside it to import."""
    log = _log(tmp_path, "a", "b")
    log.with_name(log.name + ".rc").write_text("4\n")
    done = subprocess.run([sys.executable, "-I", "-c", tree.FOLLOWER.read_text(encoding="utf-8"),
                           str(log), "1"], capture_output=True, text=True, cwd=tmp_path)
    assert (done.returncode, done.stdout) == (4, "b\n")


def test_the_log_line_the_installer_reads_is_the_one_the_server_prints():
    assert install.LOG_LINE.match(
        "catena-install: logging to /var/lib/catena/install/logs/system-20260101T000000Z.log")
