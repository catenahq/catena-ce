"""helpers/change_set.py: what a unit's inputs are, and which edit moves which unit.

Each test changes one file of a copy of the tree, the store, the host or the
environment, and compares the units' input hashes before and after. The store,
the defaults, group_vars, the environment and the host move every unit; a
role's own files move the unit and the units that include the role.

Run: uv run pytest tests/unit/test_change_set_inputs.py
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import yaml

from change_set_run import file_state
from change_set_tree import ANSIBLE, Machine, copy_tree, write_store
import change_set


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    return copy_tree(tmp_path / "stage")


@pytest.fixture
def machine() -> Machine:
    return Machine()


def _inputs(tree, tmp_path, machine, **store_changes) -> dict[str, dict]:
    store = write_store(tmp_path / "config.json", **store_changes)
    return change_set.compute(tree, store, machine.environ["CATENA_ADMIN_IMAGE"], machine.env)


def _moved(before: dict, after: dict) -> set[str]:
    return {u for u in before if before[u]["inputs"] != after[u]["inputs"]}


def _append(path: Path, text: str = "\n# edited\n") -> None:
    path.write_text(path.read_text() + text)


def test_every_unit_of_reconcile_is_a_unit_and_keycloak_is_two(tree, tmp_path, machine):
    got = list(_inputs(tree, tmp_path, machine))
    assert got[0] == "dispatch_path" and got[-1] == "backup"
    assert "keycloak" not in got
    assert got.index("keycloak_compose") + 1 == got.index("keycloak_realm")
    assert "catena_admin" in got and "cloudflare_tunnel" in got


def test_a_shared_file_marks_every_unit(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    _append(tree / "ansible" / "playbooks" / "tasks" / "served_zones.yml")
    assert _moved(before, _inputs(tree, tmp_path, machine)) == set(before)


def test_a_helper_and_the_config_file_are_shared_too(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    _append(tree / "ansible" / "ansible.cfg", "\n# edited\n")
    assert _moved(before, _inputs(tree, tmp_path, machine)) == set(before)


def test_a_role_file_marks_its_unit_and_the_units_that_include_it(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    _append(tree / "ansible" / "reconcile" / "roles" / "swarm" / "tasks" / "main.yml")
    assert _moved(before, _inputs(tree, tmp_path, machine)) == {"swarm"}


def test_a_realm_client_file_marks_the_realm_unit_alone(tree, tmp_path, machine):
    """The keycloak role renders and imports every realm client file."""
    before = _inputs(tree, tmp_path, machine)
    _append(tree / "ansible" / "reconcile" / "roles" / "keycloak" / "templates"
            / "realm-oauth2-proxy.yaml.j2", "\n# edited\n")
    assert _moved(before, _inputs(tree, tmp_path, machine)) == {"keycloak_realm"}


def test_a_role_another_role_includes_by_path_marks_the_includer(tree, tmp_path, machine):
    roles = tree / "ansible" / "reconcile" / "roles"
    _append(roles / "swarm" / "tasks" / "main.yml",
            "\n- ansible.builtin.include_tasks: ../../keycloak/tasks/realm_export.yml\n")
    before = _inputs(tree, tmp_path, machine)
    _append(roles / "keycloak" / "tasks" / "realm_export.yml")
    moved = _moved(before, _inputs(tree, tmp_path, machine))
    assert {"keycloak_realm", "swarm"} <= moved
    assert "keycloak_compose" not in moved and "oauth2_proxy" not in moved


def test_a_role_another_role_includes_by_name_marks_the_includer(tree, tmp_path, machine):
    """traefik and postgres run the tier1_stack role's task files."""
    before = _inputs(tree, tmp_path, machine)
    _append(tree / "ansible" / "reconcile" / "roles" / "tier1_stack" / "tasks" / "spec_one.yml")
    assert {"traefik", "postgres"} <= _moved(before, _inputs(tree, tmp_path, machine))


def test_the_halves_of_keycloak_move_apart(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    role = tree / "ansible" / "reconcile" / "roles" / "keycloak"
    _append(role / "templates" / "keycloak.compose.yml.j2")
    assert _moved(before, _inputs(tree, tmp_path, machine)) >= {"keycloak_compose"}
    assert "keycloak_realm" not in _moved(before, _inputs(tree, tmp_path, machine))
    again = _inputs(tree, tmp_path, machine)
    _append(role / "tasks" / "realm_export.yml")
    moved = _moved(again, _inputs(tree, tmp_path, machine))
    assert "keycloak_realm" in moved and "keycloak_compose" not in moved


def test_a_file_neither_half_claims_moves_both(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    _append(tree / "ansible" / "reconcile" / "roles" / "keycloak" / "defaults" / "main.yml")
    assert {"keycloak_compose", "keycloak_realm"} <= _moved(
        before, _inputs(tree, tmp_path, machine))












def test_the_name_of_the_run_changes_nothing(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    machine.environ["CATENA_INFRA_RUN"] = "run-2"
    assert _moved(before, _inputs(tree, tmp_path, machine)) == set()




def test_a_declared_engine_query_is_an_input(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    machine.answers[("/usr/local/bin/catena-tier1", "spec", "catena-traefik")] = "new spec"
    assert _moved(before, _inputs(tree, tmp_path, machine)) == {"traefik"}


def test_a_failed_query_is_unknown_not_unchanged(tree, tmp_path, machine):
    machine.failing.add(("/usr/local/bin/catena-tier1", "spec", "catena-postgres"))
    with pytest.raises(change_set.ChangeSetError):
        _inputs(tree, tmp_path, machine)






def test_the_runtime_moves_every_unit(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    machine.answers[(str(Path(change_set.sys.executable).parent / "ansible-playbook"), "--version")] = "9"
    machine.answers[("ansible-playbook", "--version")] = "9"
    assert _moved(before, _inputs(tree, tmp_path, machine)) == set(before)


def _version(home: str, config: str) -> str:
    return (f"ansible-playbook [core 2.22.1]\n  config file = {config}\n"
            f"  configured module search path = ['{home}/.ansible/plugins/modules']\n"
            f"  ansible collection location = {home}/.ansible/collections\n"
            "  python version = 3.13.5\n")


def test_the_caller_s_home_and_config_file_move_no_unit(tree, tmp_path, machine):
    """A restore run from a root shell and a converge the panel starts run the
    same ansible with another HOME."""
    keys = [(str(Path(change_set.sys.executable).parent / "ansible-playbook"), "--version"),
            ("ansible-playbook", "--version")]
    for key in keys:
        machine.answers[key] = _version("/root", "None")
    before = _inputs(tree, tmp_path, machine)
    for key in keys:
        machine.answers[key] = _version("/var/lib/catena/restic-home", "/stage/ansible.cfg")
    assert _moved(before, _inputs(tree, tmp_path, machine)) == set()
    for key in keys:
        machine.answers[key] = _version("/root", "None").replace("2.22.1", "2.22.2")
    assert _moved(before, _inputs(tree, tmp_path, machine)) == set(before)


def test_the_store_is_only_read(tree, tmp_path, machine):
    store = write_store(tmp_path / "config.json")
    before = store.read_bytes()
    change_set.compute(tree, store, "img", machine.env)
    assert store.read_bytes() == before


@pytest.mark.parametrize("change", [
    {"config__SMTP_HOST": "smtp.other.example"},
    {"secrets__admin_password": "n" * 20},
    {"secrets__a_secret_nothing_names": "x"},
    {"secrets__cloudflare_api_token": "t" * 20},
])
def test_any_change_of_the_store_moves_every_unit(tree, tmp_path, machine, change):
    before = _inputs(tree, tmp_path, machine)
    assert _moved(before, _inputs(tree, tmp_path, machine, **change)) == set(before)


def test_a_block_of_the_store_no_setting_names_moves_every_unit(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    store = write_store(tmp_path / "config.json")
    doc = json.loads(store.read_text())
    doc["schedules"] = {"backup": {"enabled": True}}
    doc["image_pins"] = {"quay.io/x/y": "quay.io/x/y:v9"}
    store.write_text(json.dumps(doc))
    after = change_set.compute(tree, store, machine.environ["CATENA_ADMIN_IMAGE"], machine.env)
    assert _moved(before, after) == set(before)


def test_a_tunnel_token_change_selects_the_tunnel_unit(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    moved = _moved(before, _inputs(tree, tmp_path, machine, secrets__cloudflare_api_token="n" * 20))
    assert "cloudflare_tunnel" in moved


def test_a_role_default_moves_every_unit_not_only_its_own(tree, tmp_path, machine):
    """A default one role defines is read by another."""
    before = _inputs(tree, tmp_path, machine)
    _append(tree / "ansible" / "reconcile" / "roles" / "keycloak" / "defaults" / "main.yml")
    assert _moved(before, _inputs(tree, tmp_path, machine)) == set(before)


def test_group_vars_move_every_unit(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    _append(tree / "ansible" / "playbooks" / "group_vars" / "all" / "main.yml")
    assert _moved(before, _inputs(tree, tmp_path, machine)) == set(before)


def test_the_environment_the_tree_looks_up_moves_every_unit_and_the_name_of_the_run_none(
        tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    machine.environ["CATENA_ADMIN_IMAGE"] = "ghcr.io/catenahq/catena-admin:v2"
    assert _moved(before, _inputs(tree, tmp_path, machine)) == set(before)
    again = _inputs(tree, tmp_path, machine)
    machine.environ["CATENA_INFRA_RUN"] = "run-3"
    assert _moved(again, _inputs(tree, tmp_path, machine)) == set()


def test_the_host_moves_every_unit(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    machine.answers[("docker", "version", "--format", "{{.Server.Version}}")] = "29.0"
    assert _moved(before, _inputs(tree, tmp_path, machine)) == set(before)


def test_a_host_file_the_tasks_read_moves_every_unit_and_a_missing_one_is_absent(tree, tmp_path, machine):
    paths = change_set.declared_host_files(tree / "ansible")
    assert paths
    for path in paths:
        machine.fs[path] = file_state("a")
        before = _inputs(tree, tmp_path, machine)
        machine.fs[path] = file_state("b")
        assert _moved(before, _inputs(tree, tmp_path, machine)) == set(before), path
        later = _inputs(tree, tmp_path, machine)
        del machine.fs[path]
        assert _moved(later, _inputs(tree, tmp_path, machine)) == set(before), path
        parts = _inputs(tree, tmp_path, machine)["swarm"]["parts"]
        assert f"hostfile:{path}" in parts


def test_a_rewritten_zone_projection_moves_no_unit_but_a_changed_domain_does(tree, tmp_path, machine):
    path = "/var/lib/catena/cloudflare-zones.json"
    files = {}

    def projection(stamp, zone):
        return json.dumps({"schema": 1, "generated_at": stamp,
                           "zones": [{"zone": "main.test"}, {"zone": zone}]})

    base = machine.read
    machine.read = lambda p: files.get(p) or base(p)
    files[path] = projection("2026-12-01T10:00:00Z", "a.test")
    before = _inputs(tree, tmp_path, machine)
    files[path] = projection("2026-12-01T11:00:00Z", "a.test")
    assert _moved(before, _inputs(tree, tmp_path, machine)) == set()
    files[path] = projection("2026-12-01T11:00:00Z", "b.test")
    assert _moved(before, _inputs(tree, tmp_path, machine)) == set(before)


def test_the_host_files_are_the_ones_the_tasks_name():
    """helpers/change_set.yml spells out what default_app_subdomains.yml and
    served_zones.yml read."""
    group = yaml.safe_load((ANSIBLE / "playbooks" / "group_vars" / "all" / "main.yml").read_text())
    compose = f"{group['storage_mount_point']}/compose"
    assert group["default_apps_compose_dir"].replace("{{ storage_mount_point }}", group["storage_mount_point"]) == compose
    declared = change_set.declared_host_files(ANSIBLE)
    assert declared == [f"{compose}/{app['stack']}/.env" for app in group["default_apps"]]
    tasks = ANSIBLE / "playbooks" / "tasks"
    assert "default_apps_compose_dir" in (tasks / "default_app_subdomains.yml").read_text()
    assert "catena_zone_projection_path" in (tasks / "served_zones.yml").read_text()


def test_the_keycloak_realm_runs_with_infrastructure_which_writes_the_flow_ids():
    units = {u.name: u for u in change_set.load_units(ANSIBLE)}
    assert "infrastructure" in units["keycloak_realm"].with_
    assert "infrastructure" not in units["keycloak_compose"].with_


def test_the_panel_service_is_declared_owned_under_the_name_the_role_uses():
    group = yaml.safe_load((ANSIBLE / "playbooks" / "group_vars" / "all" / "main.yml").read_text())
    unit = next(u for u in change_set.load_units(ANSIBLE) if u.name == "catena_admin")
    assert unit.owns["services"] == [group["catena_admin_service_name"]]


def _payload_probe() -> str:
    unit = next(u for u in change_set.load_units(ANSIBLE) if u.name == "payload")
    (probe,) = unit.probes
    return probe["argv"][-1]


def test_the_payload_probe_reads_the_paths_the_role_uses():
    group = yaml.safe_load((ANSIBLE / "playbooks" / "group_vars" / "all" / "main.yml").read_text())
    defaults = yaml.safe_load((ANSIBLE / "reconcile" / "roles" / "payload" / "defaults" / "main.yml").read_text())
    script = _payload_probe()
    assert group["catena_payload_manifest_path"] in script
    assert defaults["catena_payload_marker"] in script


def test_a_withdrawn_engine_changes_what_the_payload_probe_reads(tmp_path: Path):
    import hashlib
    import subprocess
    import sys

    engine = tmp_path / "bin" / "engine"
    engine.parent.mkdir()
    engine.write_bytes(b"#!/bin/sh\n")
    link = tmp_path / "bin" / "engine-link"
    link.symlink_to("engine")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"entries": [
        {"path": str(engine), "sha256": hashlib.sha256(b"#!/bin/sh\n").hexdigest()},
        {"path": str(link), "sha256": "", "link": "engine"}]}))
    marker = tmp_path / "marker"
    marker.write_text("sha256:abc\n")
    script = (_payload_probe()
              .replace("/var/lib/catena/payload-manifest.json", str(manifest))
              .replace("/etc/catena/.payload-image", str(marker)))

    def read() -> str:
        return subprocess.run([sys.executable, "-I", "-c", script], check=True,
                              capture_output=True, text=True).stdout

    before = read()
    assert before.splitlines() == [f"{engine} ok", f"{link} ok", "marker sha256:abc"]
    engine.unlink()
    marker.unlink()
    assert read().splitlines() == [f"{engine} missing", f"{link} ok", "marker missing"]
