"""playbooks/validate.yml vantage 2 finds every TCP listener bound on every
IPv4 address, so a port the registry does not declare fails the host's check.

Run: uv run pytest tests/unit/test_validate_public_listeners.py
"""
from __future__ import annotations

import yaml

from ansible_jinja import env
from ansible_tree import PLAYBOOKS, walk_tasks

TASK = "Parse + filter to public-facing binds"
SS = [
    'LISTEN 0      4096    127.0.0.54:53     0.0.0.0:* users:(("systemd-resolve",pid=1,fd=3))',
    'LISTEN 0      128        0.0.0.0:22     0.0.0.0:* users:(("sshd",pid=2,fd=3))',
    'LISTEN 0      4096  100.116.1.2%tailscale0:63925 0.0.0.0:*',
    'LISTEN 0      4096             *:5349         *:*',
    'LISTEN 0      1          0.0.0.0:39417  0.0.0.0:* users:(("python3",pid=3,fd=3))',
]


def _expression() -> str:
    plays = yaml.safe_load((PLAYBOOKS / "validate.yml").read_text())
    for task in (t for play in plays for t in walk_tasks(play.get("tasks"))):
        if task.get("name") == TASK:
            return task["ansible.builtin.set_fact"]["_r4_public_ports"]
    raise AssertionError(f"no task named {TASK!r}")


def _public(lines: list[str]) -> list[int]:
    e = env()
    e.filters["split"] = lambda v, sep=None: v.split(sep)
    return yaml.safe_load(e.from_string(_expression()).render(
        _r4_listen={"stdout_lines": lines}))


def test_every_listener_on_every_address_is_found():
    assert _public(SS) == [22, 5349, 39417]


def test_loopback_and_tailnet_binds_are_not_public():
    assert _public(SS[:1] + SS[2:3]) == []


def test_the_pattern_holds_no_backslash():
    # ansible-core hands this folded block's backslashes to Jinja doubled, and
    # a doubled one matches no line, which left the check finding nothing.
    assert "\\" not in _expression()
