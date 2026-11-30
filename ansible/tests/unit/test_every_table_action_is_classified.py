"""Every action of the converge's table says what it may do while Catena updates itself.

The host's update-mode gate answers for a table name from admin-allowed.yaml, which
renders each entry's `during_update` from the catalog. A catalog entry without the
field must fail the render, never reach the host unclassified.

Run: uv run pytest tests/unit/test_every_table_action_is_classified.py
"""
from __future__ import annotations

from pathlib import Path

import jinja2
import pytest
import yaml

ROLE = Path(__file__).resolve().parents[2] / "reconcile" / "roles" / "catena-admin" / "templates"

ALLOWED = {
    "backup-coverage-check",
    "backup-log-tail",
    "restic-browse-status",
    "disk-usage",
    "apt-upgradable",
    "apt-upgrade-log",
}


def _render(name: str, **variables) -> str:
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    return env.from_string((ROLE / name).read_text()).render(ansible_managed="test", **variables)


def _catalog() -> list[dict]:
    return yaml.safe_load(_render("actions.yml.j2"))["actions"]


def _allowed_file(actions: list[dict]) -> str:
    return _render(
        "admin-allowed.yaml.j2",
        catena_admin_dispatcher_path="/usr/local/sbin/catena-admin-runner",
        catena_admin_dispatch_actions_path="/etc/catena/admin-actions",
        _catena_admin_actions_dispatch=actions,
    )


def test_every_entry_carries_an_answer():
    actions = _catalog()
    assert actions
    for a in actions:
        assert a.get("during_update") in ("allowed", "refused"), a["name"]


def test_the_allowed_set_is_exactly_the_reads_and_checks():
    got = {a["name"] for a in _catalog() if a["during_update"] == "allowed"}
    assert got == ALLOWED


def test_the_host_list_carries_name_and_answer_for_every_entry():
    actions = _catalog()
    rendered = yaml.safe_load(_allowed_file(actions))["actions"]
    assert [(a["name"], a["during_update"]) for a in rendered] == [
        (a["name"], a["during_update"]) for a in actions
    ]


def test_an_entry_without_the_field_fails_the_render():
    actions = [{"name": "x", "shell": "true"}]
    with pytest.raises(jinja2.UndefinedError):
        _allowed_file(actions)
