"""helpers/change_set.py: what a unit's inputs are, and which edit moves which unit.

Each test changes one file of a copy of the tree, one store value, or the
environment, and compares the units' input hashes before and after.

Run: uv run pytest tests/unit/test_change_set_inputs.py
"""
from __future__ import annotations

from pathlib import Path

import pytest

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


def test_a_role_another_role_includes_by_path_marks_the_includer(tree, tmp_path, machine):
    """oauth2_proxy and infrastructure render files of the keycloak role."""
    before = _inputs(tree, tmp_path, machine)
    _append(tree / "ansible" / "reconcile" / "roles" / "keycloak" / "templates"
            / "realm-admin-panel.yaml.j2", "\n# edited\n")
    moved = _moved(before, _inputs(tree, tmp_path, machine))
    assert {"keycloak_realm", "infrastructure", "oauth2_proxy"} <= moved
    assert "keycloak_compose" not in moved and "swarm" not in moved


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


def test_a_config_value_selects_the_units_that_name_its_variable(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    after = _inputs(tree, tmp_path, machine, config__SMTP_HOST="smtp.other.example")
    moved = _moved(before, after)
    assert "keycloak_realm" in moved
    assert moved.isdisjoint({"traefik", "swarm", "postgres", "dispatch_path", "backup"})
    assert "value:cfg_smtp_host" in after["keycloak_realm"]["parts"]


def test_a_secret_selects_the_units_that_read_it(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    moved = _moved(before, _inputs(tree, tmp_path, machine, secrets__keycloak_db_password="z" * 24))
    assert {"keycloak_compose", "keycloak_realm"} <= moved
    assert moved.isdisjoint({"swarm", "dispatch_path"})


def test_a_secret_that_appears_is_a_change(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    after = _inputs(tree, tmp_path, machine, secrets__smtp_password="s" * 20)
    assert "keycloak_realm" in _moved(before, after)


def test_an_image_pin_selects_the_units_that_resolve_images(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    store = write_store(tmp_path / "config.json")
    doc = change_set.json.loads(store.read_text())
    doc["image_pins"] = {"quay.io/oauth2-proxy/oauth2-proxy": "quay.io/oauth2-proxy/oauth2-proxy:v9"}
    store.write_text(change_set.json.dumps(doc))
    after = change_set.compute(tree, store, machine.environ["CATENA_ADMIN_IMAGE"], machine.env)
    moved = _moved(before, after)
    assert {"oauth2_proxy", "traefik", "postgres"} <= moved
    assert "swarm" not in moved


def test_the_catena_admin_image_the_run_names_is_an_input(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    machine.environ["CATENA_ADMIN_IMAGE"] = "ghcr.io/catenahq/catena-admin:v2"
    moved = _moved(before, _inputs(tree, tmp_path, machine))
    assert "catena_admin" in moved and "swarm" not in moved


def test_the_name_of_the_run_changes_nothing(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    machine.environ["CATENA_INFRA_RUN"] = "run-2"
    assert _moved(before, _inputs(tree, tmp_path, machine)) == set()


def test_a_prefix_token_selects_the_per_zone_secrets(tree, tmp_path, machine):
    """dashboard-sync.env.j2 looks up oauth2_proxy_cookie_secret_<zone>."""
    before = _inputs(tree, tmp_path, machine, secrets__oauth2_proxy_cookie_secret_example_com="1")
    after = _inputs(tree, tmp_path, machine, secrets__oauth2_proxy_cookie_secret_example_com="2")
    moved = _moved(before, after)
    assert "infrastructure" in moved and "swarm" not in moved


def test_a_declared_engine_query_is_an_input(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    machine.answers[("/usr/local/bin/catena-tier1", "spec", "catena-traefik")] = "new spec"
    assert _moved(before, _inputs(tree, tmp_path, machine)) == {"traefik"}


def test_a_failed_query_is_unknown_not_unchanged(tree, tmp_path, machine):
    machine.failing.add(("/usr/local/bin/catena-tier1", "spec", "catena-postgres"))
    with pytest.raises(change_set.ChangeSetError):
        _inputs(tree, tmp_path, machine)


def test_a_store_block_a_role_declares_is_an_input(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    store = write_store(tmp_path / "config.json")
    doc = change_set.json.loads(store.read_text())
    doc["schedules"] = {"backup": {"enabled": True}}
    store.write_text(change_set.json.dumps(doc))
    after = change_set.compute(tree, store, machine.environ["CATENA_ADMIN_IMAGE"], machine.env)
    assert _moved(before, after) == {"catena_admin"}


def test_the_host_fingerprint_moves_only_the_units_that_name_a_host_fact(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    machine.answers[("docker", "version", "--format", "{{.Server.Version}}")] = "29.0"
    moved = _moved(before, _inputs(tree, tmp_path, machine))
    assert moved and "dispatch_path" not in moved and "payload" not in moved
    assert all("host" in before[u]["parts"] for u in moved)


def test_the_runtime_moves_every_unit(tree, tmp_path, machine):
    before = _inputs(tree, tmp_path, machine)
    machine.answers[(str(Path(change_set.sys.executable).parent / "ansible-playbook"), "--version")] = "9"
    machine.answers[("ansible-playbook", "--version")] = "9"
    assert _moved(before, _inputs(tree, tmp_path, machine)) == set(before)


def test_the_store_is_only_read(tree, tmp_path, machine):
    store = write_store(tmp_path / "config.json")
    before = store.read_bytes()
    change_set.compute(tree, store, "img", machine.env)
    assert store.read_bytes() == before


def test_a_dynamic_lookup_is_declared_by_its_role():
    """A `lookup('vars', X)` whose X is neither a literal nor a literal prefix
    names its variables elsewhere, and its role's change_set.yml says where."""
    assert change_set.undeclared_dynamic(ANSIBLE) == []


def test_a_dynamic_lookup_without_a_declaration_is_reported(tmp_path):
    root = copy_tree(tmp_path / "stage")
    role = root / "ansible" / "reconcile" / "roles" / "swarm"
    (role / "tasks" / "extra.yml").write_text(
        "- ansible.builtin.debug:\n    msg: \"{{ lookup('vars', _item.name_var) }}\"\n")
    assert change_set.undeclared_dynamic(root / "ansible") == [
        ("reconcile/roles/swarm/tasks/extra.yml", "_item.name_var")]


def test_every_declared_dynamic_source_is_a_defined_variable():
    tree = change_set.Tree.__new__(change_set.Tree)
    tree.ansible = ANSIBLE
    tree.roles = change_set.role_dirs(ANSIBLE)
    defs = change_set.Tree._definitions(tree)
    for unit in change_set.load_units(ANSIBLE):
        for source in unit.dynamic.values():
            assert source in defs, f"{unit.role} declares {source}, which no defaults define"
        for name in unit.reads:
            assert name in defs, f"{unit.role} reads {name}, which no defaults define"
