"""Run on the server, as root, once the installer's connection dropped during a
leg: print the leg's log from line SKIP + 1 on as it grows, and exit with the
leg's status once install-host.sh has written it beside the log (LOG.rc).

usage: python3 follow_leg.py LOG SKIP

The installer sends this file's text through `python3 -c`, so it imports
nothing beside it. A leg holds /run/catena-install.lock until it exits and
writes its status before that: a free lock and no status is a leg that ended
without one, which exits GONE.
"""

import fcntl
import os
import sys
import time

LOCK = "/run/catena-install.lock"
GONE = 125


def leg_running(lock: str = LOCK) -> bool:
    try:
        fd = os.open(lock, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def follow(log: str, skip: int, out, lock: str = LOCK, poll: float = 1.0) -> int:
    status = log + ".rc"
    with open(log, "rb") as fh:
        for _ in range(skip):
            if not fh.readline():
                break
        while True:
            # The lock first: a leg seen gone has written its status already,
            # and a status seen written follows the leg's last log line.
            running = leg_running(lock)
            ended = os.path.exists(status)
            chunk = fh.read()
            if chunk:
                out.write(chunk)
                out.flush()
                continue
            if ended:
                with open(status, encoding="utf-8") as rc:
                    return int(rc.read().strip() or "1")
            if not running:
                return GONE
            time.sleep(poll)


if __name__ == "__main__":
    sys.exit(follow(sys.argv[1], int(sys.argv[2]), sys.stdout.buffer))
