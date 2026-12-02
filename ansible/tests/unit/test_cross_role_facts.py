"""A fact one role sets and another reads still means the right thing in a scoped run.

A configuration run may leave a role out (helpers/change_set.py), so a fact its
tasks set is then undefined for the roles that run. Every fact a role reads
that another role sets is listed below with how a run without the producer
stays right; a new one fails here until it is reviewed.

Run: uv run pytest tests/unit/test_cross_role_facts.py
"""
from __future__ import annotations

import functools
import re
from pathlib import Path

import pytest
import yaml

from change_set_tree import ANSIBLE
import change_set

ROLES = ANSIBLE / "reconcile" / "roles"
TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# name -> how a run without the producer stays right:
#   default    every read of it carries a reviewed default (or tests it defined)
#   included   the reader runs the producer's tasks itself (include_role)
#   bundle     the producers and the reader's tail always run together
#   persisted  the value is recorded where a later run reads it
#   carried    the reader keeps the previous run's value
#   always     a play-level task tagged always sets it in every run
#   imported   each reading role imports the shared task file that sets it
REVIEWED = {
    "catena_image_pins": "always",
    "catena_secondary_zones": "imported",
    "_cf_edge_up": "default",
    "_cf_sync_present": "default",
    "_dashboard_sync_present": "default",
    "_infra_edge_up": "default",
    "_t1_apply": "included",
    "_version_check_present": "default",
    "_catena_admin_actions_dispatch": "carried",
    "catena_dispatch_path": "default",
    "catena_payload_engines_expected": "default",
    "catena_public_ports_installed": "default",
    "catena_tier1_specs": "bundle",
    "keycloak_signin_flows": "persisted",
    "tier1_builtin_spec": "included",
}


def _nodes(doc):
    if isinstance(doc, dict):
        yield doc
        for value in doc.values():
            yield from _nodes(value)
    elif isinstance(doc, list):
        for value in doc:
            yield from _nodes(value)


@functools.cache
def _code(path: Path) -> str:
    return "\n".join(line for line in path.read_text(errors="ignore").splitlines()
                     if not line.lstrip().startswith("#"))


@functools.cache
def _tokens(path: Path) -> frozenset:
    return frozenset(TOKEN.findall(_code(path)))


@functools.cache
def _files() -> dict[Path, str]:
    """file -> its owner: a role's name, or `(play)` for the shared task files."""
    out = {}
    for role in {u.role for u in change_set.load_units(ANSIBLE)} | {"tier1_stack"}:
        base = ROLES / role
        if base.is_dir():
            for path in base.rglob("*"):
                if path.is_file() and path.suffix in (".yml", ".j2", ".yaml") \
                        and "provider" not in path.parts:
                    out[path] = role
    for path in (ANSIBLE / "playbooks" / "tasks").glob("*.yml"):
        out[path] = "(play)"
    out[ANSIBLE / "playbooks" / "reconcile.yml"] = "(play)"
    return out


@functools.cache
def _producers() -> dict[str, set[str]]:
    made: dict[str, set[str]] = {}
    for path, owner in _files().items():
        if path.suffix != ".yml" or "tasks" not in path.parts:
            continue
        for node in _nodes(yaml.safe_load(path.read_text())):
            facts = node.get("ansible.builtin.set_fact")
            if isinstance(facts, dict):
                for name in facts:
                    made.setdefault(name, set()).add(owner)
            if node.get("register"):
                made.setdefault(node["register"], set()).add(owner)
    return made


def _readers(name: str, owners: set[str]) -> dict[Path, str]:
    return {path: owner for path, owner in _files().items()
            if owner not in owners and name in _tokens(path)}


@functools.cache
def _cross_role() -> dict[str, dict[Path, str]]:
    found = {}
    for name, owners in _producers().items():
        readers = _readers(name, owners)
        if readers:
            found[name] = readers
    return found


def test_every_fact_read_outside_its_role_has_been_reviewed():
    assert set(_cross_role()) == set(REVIEWED)


@pytest.mark.parametrize("name", sorted(n for n, kind in REVIEWED.items() if kind == "default"))
def test_every_read_of_a_defaulted_fact_carries_a_default(name):
    safe = re.compile(rf"\b{name}\b\s*(\|\s*default\(|is\s+(not\s+)?defined)")
    for path in _cross_role()[name]:
        for line in _code(path).splitlines():
            if re.search(rf"\b{name}\b", line):
                assert safe.search(line), f"{path.relative_to(ANSIBLE)}: {line.strip()}"


def test_a_fact_a_role_includes_the_producer_for_is_set_in_the_same_run():
    for name in (n for n, kind in REVIEWED.items() if kind == "included"):
        for path in _cross_role()[name]:
            assert "tier1_stack" in change_set.INCLUDE_ROLE.findall(_code(path)), path


def test_a_play_level_fact_is_set_in_every_run():
    play = yaml.safe_load((ANSIBLE / "playbooks" / "reconcile.yml").read_text())[0]
    loader = next(t for t in play["pre_tasks"]
                  if t.get("ansible.builtin.include_tasks", {}).get("file") == "tasks/load_onbox_config.yml")
    assert "always" in loader["tags"]
    pins = yaml.safe_load((ANSIBLE / "playbooks" / "tasks" / "load_onbox_config.yml").read_text())
    assert any("catena_image_pins" in (t.get("ansible.builtin.set_fact") or {}) for t in pins)


def test_every_role_that_reads_the_served_zones_imports_the_file_that_sets_them():
    roles = {owner for owner in _cross_role()["catena_secondary_zones"].values()}
    for role in roles:
        imports = [p for p, owner in _files().items()
                   if owner == role and "served_zones.yml" in _code(p)]
        assert imports, f"{role} reads catena_secondary_zones without importing served_zones.yml"


def test_the_tier1_producers_and_the_render_run_together():
    units = {u.name: u for u in change_set.load_units(ANSIBLE)}
    assert units["traefik"].with_ == ["postgres"] and units["postgres"].with_ == ["traefik"]
    for name in ("traefik", "postgres"):
        assert "tier1_stack" in units[name].tail
    assert "tier1_stack" in (ANSIBLE / "playbooks" / "reconcile.yml").read_text()


def test_the_release_manifest_keeps_its_actions_when_the_catena_admin_role_did_not_run():
    text = (ANSIBLE / "playbooks" / "tasks" / "record_release_manifest.yml").read_text()
    assert "_catena_admin_actions_dispatch is defined" in text and "_prev.actions" in text


def test_the_flow_ids_are_recorded_where_a_run_without_the_realm_reads_them():
    sync = (ROLES / "infrastructure" / "tasks" / "dashboard_sync.yml").read_text()
    assert "keycloak_signin_flows is not defined" in sync and "keycloak_flows_record" in sync
    realm = (ROLES / "keycloak" / "tasks" / "realm_bootstrap.yml").read_text()
    assert "keycloak_flow_record(" in realm and "keycloak_signin_flows) |" in realm
