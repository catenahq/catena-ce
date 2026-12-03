"""A configuration run imports the Keycloak realm once.

keycloak-config-cli imports every file in the realm dir together, so the
keycloak role renders every realm file there before its one import, and no
other role includes realm_bootstrap.yml to import again after a render of its
own.

Run: uv run pytest tests/unit/test_realm_imported_once.py
"""
from __future__ import annotations

from pathlib import Path

import yaml

ANSIBLE = Path(__file__).resolve().parents[2]
ROLES = ANSIBLE / "reconcile" / "roles"
ROLE = ROLES / "keycloak"
BOOTSTRAP = ROLE / "tasks" / "realm_bootstrap.yml"
IMPORT_TASK = "Keycloak realm: import the realm config"


def _nodes(doc):
    if isinstance(doc, dict):
        yield doc
        for value in doc.values():
            yield from _nodes(value)
    elif isinstance(doc, list):
        for value in doc:
            yield from _nodes(value)


def _included_files(node: dict) -> list[str]:
    out = []
    for key in ("ansible.builtin.include_tasks", "ansible.builtin.import_tasks"):
        value = node.get(key)
        if isinstance(value, dict):
            value = value.get("file")
        if isinstance(value, str):
            out.append(value)
    return out


def test_only_the_keycloak_role_includes_the_realm_bootstrap():
    includers = sorted(
        path.relative_to(ROLES).as_posix()
        for path in ROLES.rglob("*.yml")
        if "tasks" in path.parts
        for node in _nodes(yaml.safe_load(path.read_text()))
        if any(f.endswith("realm_bootstrap.yml") for f in _included_files(node)))
    assert includers == ["keycloak/tasks/main.yml"]


def _with_task_vars(text: str, task: dict) -> str:
    for name, value in (task.get("vars") or {}).items():
        text = text.replace("{{ %s }}" % name, str(value))
    return text


def test_every_realm_file_is_rendered_before_the_one_import():
    tasks = yaml.safe_load(BOOTSTRAP.read_text())
    names = [task.get("name") for task in tasks]
    assert names.count(IMPORT_TASK) == 1
    before = tasks[:names.index(IMPORT_TASK)]
    rendered = {
        Path(_with_task_vars(task["ansible.builtin.template"]["src"], task)).name
        for task in before
        if "ansible.builtin.template" in task
        and task["ansible.builtin.template"]["dest"].startswith("{{ keycloak_realm_host_dir }}/")}
    assert rendered == {path.name for path in (ROLE / "templates").glob("realm-*.yaml.j2")}
