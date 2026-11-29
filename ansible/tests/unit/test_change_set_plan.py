"""helpers/change_set.py plan: the units and tags of a configuration run.

The ledger the tests build is the one a successful run of the copied tree
would leave; each test then changes the store, a file or the ledger and reads
what the plan selects.

Run: uv run pytest tests/unit/test_change_set_plan.py
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from change_set_tree import ANSIBLE, MACHINE_ID, Machine, copy_tree, ledger_for, write_store
import change_set

TAIL = ("stamp_version", "public_ports", "version_check", "release_manifest")


@pytest.fixture
def machine() -> Machine:
    return Machine()


@pytest.fixture
def run(tmp_path, machine):
    """A tree, a store and the ledger of a run of both."""
    tree = copy_tree(tmp_path / "stage")
    store = write_store(tmp_path / "config.json")
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps(ledger_for(tree, store, machine)))

    class Run:
        def __init__(self):
            self.root, self.store_path, self.ledger_path = tree, store, ledger

        def plan(self, **kw) -> dict:
            return change_set.plan(tree, store, ledger, machine.environ["CATENA_ADMIN_IMAGE"],
                                   env=machine.env, **kw)

        def ledger(self) -> dict:
            return json.loads(ledger.read_text())

        def save(self, doc) -> None:
            ledger.write_text(doc if isinstance(doc, str) else json.dumps(doc))

    return Run()


def test_nothing_changed_selects_nothing(run):
    got = run.plan()
    assert got["full"] is False and got["units"] == [] and got["tags"] == []
    assert got["reasons"] == {} and got["validate"] == []
    assert "keycloak_realm" in got["unchanged"] and "swarm" in got["unchanged"]


def test_a_saved_setting_selects_the_unit_that_reads_it_and_names_the_input(run, tmp_path):
    write_store(run.store_path, config__SMTP_HOST="smtp.other.example")
    got = run.plan()
    assert "keycloak_realm" in got["units"] and "swarm" not in got["units"]
    assert got["reasons"]["keycloak_realm"] == ["input value:cfg_smtp_host"]
    assert "smtp.other.example" not in json.dumps(got)


def test_a_secret_is_named_never_valued(run):
    write_store(run.store_path, secrets__admin_password="n" * 20)
    got = run.plan()
    assert any("value:admin_password" in r for rs in got["reasons"].values() for r in rs)
    assert "n" * 20 not in json.dumps(got)


def test_the_tags_are_the_units_in_reconcile_order_then_the_tail(run):
    write_store(run.store_path, config__SMTP_HOST="smtp.other.example")
    got = run.plan()
    realm = ["keycloak_realm", "keycloak_group_migration", "keycloak_realm_export"]
    assert set(realm) <= set(got["tags"])
    assert got["tags"][-len(TAIL):] == list(TAIL)
    assert "prune" not in got["tags"] and "bootstrap_drift" not in got["tags"]
    order = [u.name for u in change_set.load_units(ANSIBLE)]
    assert got["units"] == sorted(got["units"], key=order.index)


def test_one_of_traefik_and_postgres_runs_both_and_the_tier1_render(run):
    path = run.root / "ansible" / "reconcile" / "roles" / "postgres" / "tasks" / "main.yml"
    path.write_text(path.read_text() + "\n# edited\n")
    got = run.plan()
    assert got["units"] == ["traefik", "postgres"]
    assert got["reasons"]["traefik"] == ["runs with another unit"]
    assert "tier1_stack" in got["tags"] and "tier1_stack" in got["validate"]
    assert got["validate"][:2] == ["traefik", "postgres"]


def test_the_tier1_render_is_left_out_of_a_run_that_touches_neither(run):
    write_store(run.store_path, config__SMTP_HOST="smtp.other.example")
    assert "tier1_stack" not in run.plan()["tags"]


def test_a_new_tree_adds_the_prune_but_an_empty_set_stays_empty(run):
    doc = run.ledger()
    doc["tree_sha256"] = "an older tree"
    run.save(doc)
    assert run.plan()["tags"] == []
    write_store(run.store_path, config__SMTP_HOST="smtp.other.example")
    got = run.plan()
    assert "prune" in got["tags"] and "bootstrap_drift" not in got["tags"]


def test_a_unit_with_no_record_is_selected(run):
    doc = run.ledger()
    del doc["units"]["swarm"]
    run.save(doc)
    got = run.plan()
    assert got["units"] == ["swarm"] and got["reasons"]["swarm"] == ["no record of an earlier run"]


def test_a_record_with_a_part_gone_names_that_part(run):
    doc = run.ledger()
    doc["units"]["backup"]["parts"].pop("files:shared")
    run.save(doc)
    assert run.plan()["reasons"]["backup"] == ["input files:shared"]


@pytest.mark.parametrize("why", ["missing", "corrupt", "other machine", "other version"])
def test_no_usable_ledger_runs_the_whole_tree(run, why):
    if why == "missing":
        run.ledger_path.unlink()
    elif why == "corrupt":
        run.save("{not json")
    elif why == "other machine":
        doc = run.ledger()
        doc["host"]["machine_id"] = "another"
        run.save(doc)
    else:
        doc = run.ledger()
        doc["version"] = 99
        run.save(doc)
    got = run.plan()
    assert got["full"] is True and got["tags"] == [] and got["units"]
    assert len(got["reasons"]["*"]) == 1


def test_a_full_run_is_asked_for(run):
    got = run.plan(full=True)
    assert got["full"] is True and got["tags"] == [] and got["reasons"] == {
        "*": ["a full run was asked for"]}
    assert len(got["units"]) == len(change_set.load_units(ANSIBLE))


def test_a_failed_query_fails_the_plan_instead_of_selecting_nothing(run, machine):
    machine.failing.add(("/usr/local/bin/catena-tier1", "spec", "catena-traefik"))
    with pytest.raises(change_set.ChangeSetError):
        run.plan()


def test_the_command_line_prints_the_plan_and_fails_with_a_message(run, capsys, monkeypatch):
    fake = Machine().env
    monkeypatch.setattr(change_set, "Env", lambda: fake)
    argv = ["plan", "--root", str(run.root), "--store", str(run.store_path),
            "--ledger", str(run.ledger_path), "--image", "ghcr.io/catenahq/catena-admin:v1"]
    assert change_set.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["units"] == []
    assert change_set.main(argv[:2] + [str(run.root / "missing")] + argv[3:]) == 1
    assert "change_set:" in capsys.readouterr().err


def test_the_plan_reads_the_ledger_of_this_machine(run):
    assert run.ledger()["host"]["machine_id"] == MACHINE_ID


# --- the tags the tail of reconcile.yml carries ----------------------------------

def _tail_tags() -> set[str]:
    tasks = yaml.safe_load((ANSIBLE / "playbooks" / "reconcile.yml").read_text())[0]["post_tasks"]
    return {t for task in tasks for t in task.get("tags", [])}


def test_every_tag_of_the_tail_has_a_rule():
    declared = {t for unit in change_set.load_units(ANSIBLE) for t in unit.tail}
    ruled = set(change_set.TAIL_WITH_ANY_UNIT) | set(change_set.TAIL_WITH_NEW_TREE) | set(
        change_set.TAIL_FULL_ONLY) | declared
    assert _tail_tags() | {"stamp_version"} <= ruled


def test_every_tag_a_unit_runs_is_on_its_role_in_reconcile():
    play = yaml.safe_load((ANSIBLE / "playbooks" / "reconcile.yml").read_text())[0]
    role_tags = {e["role"]: set(e["tags"]) for e in play["roles"]}
    unit_tags: dict[str, set] = {}
    for unit in change_set.load_units(ANSIBLE):
        unit_tags.setdefault(unit.role, set()).update(unit.tags)
    for role, tags in unit_tags.items():
        assert tags <= role_tags[role] | {"keycloak_db", "keycloak_compose", "keycloak_health",
                                          "keycloak_realm", "keycloak_group_migration",
                                          "keycloak_realm_export"}, role


def test_the_keycloak_units_cover_the_tags_the_role_tasks_carry():
    """Every tag the role's main.yml puts on a task belongs to one unit, so a
    scoped run reaches every task and none twice."""
    tasks = yaml.safe_load((ANSIBLE / "reconcile" / "roles" / "keycloak" / "tasks" / "main.yml")
                           .read_text())
    carried = {t for task in tasks for t in task.get("tags", [])}
    units = [u for u in change_set.load_units(ANSIBLE) if u.role == "keycloak"]
    owned = [t for u in units for t in u.tags]
    assert sorted(owned) == sorted(set(owned)) and set(owned) == carried


def test_a_unit_that_runs_with_another_names_a_unit_that_exists():
    names = {u.name for u in change_set.load_units(ANSIBLE)}
    for unit in change_set.load_units(ANSIBLE):
        assert set(unit.with_) <= names
