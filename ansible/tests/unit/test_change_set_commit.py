"""helpers/change_set.py commit: the ledger a run leaves.

Run: uv run pytest tests/unit/test_change_set_commit.py
"""
from __future__ import annotations

import json
import stat

import pytest

from change_set_run import IMAGE, Host, file_state, records
from change_set_tree import write_store
import change_set


@pytest.fixture
def host(tmp_path) -> Host:
    return Host(tmp_path)


def test_a_run_that_ended_ok_is_recorded_and_the_next_plan_is_empty(host):
    host.commit()
    doc = host.recorded()
    assert doc["version"] == 1 and doc["host"]["machine_id"]
    assert set(doc["units"]) == {u.name for u in change_set.load_units(change_set.HERE.parent)}
    assert host.plan()["units"] == []


def test_the_ledger_is_private(host):
    host.commit()
    assert stat.S_IMODE(host.ledger.stat().st_mode) == 0o600
    assert stat.S_IMODE(host.ledger.parent.stat().st_mode) == 0o700
    assert not list(host.ledger.parent.glob("*.tmp"))


def test_a_failed_run_commits_nothing(host):
    with pytest.raises(change_set.ChangeSetError, match="did not end ok"):
        host.commit(ok=False)
    assert not host.ledger.exists()


def test_a_failed_run_leaves_the_ledger_it_found(host):
    host.commit()
    before = host.ledger.read_bytes()
    host.machine.fs["/etc/catena/swarm.conf"] = file_state("new")
    with pytest.raises(change_set.ChangeSetError):
        host.commit(ok=False)
    assert host.ledger.read_bytes() == before
    assert host.plan()["units"] == ["swarm"]


def test_no_pending_file_commits_nothing(host):
    with pytest.raises(change_set.ChangeSetError, match="no record of what the run wrote"):
        change_set.commit(host.root, host.store, host.ledger, host.pending, None, IMAGE,
                          host.machine.env)
    assert not host.ledger.exists()


def test_systemd_or_docker_that_does_not_answer_commits_nothing(host):
    host.machine.docker_down = True
    with pytest.raises(change_set.ChangeSetError):
        host.commit()
    assert not host.ledger.exists()




def test_a_unit_that_did_not_run_keeps_its_record(host):
    host.commit()
    before = host.recorded()["units"]
    host.machine.fs["/etc/catena/swarm.conf"] = file_state("s2")
    host.commit(ran=["swarm"], recs=[r for r in records() if r["role"] == "swarm"])
    after = host.recorded()["units"]
    assert after["swarm"]["owned"]["files"]["/etc/catena/swarm.conf"]["sha256"] == "s2"
    assert after["swarm"] != before["swarm"]
    for name in set(before) - {"swarm"}:
        assert after[name] == before[name], name
    assert host.plan()["units"] == []


def test_a_path_two_units_write_is_recorded_under_both_when_one_runs_alone(host):
    host.commit()
    host.machine.fs["/etc/catena/shared.env"] = file_state("e2", "0600")
    host.commit(ran=["backup"], recs=[r for r in records() if r["role"] == "backup"])
    files = {u: host.recorded()["units"][u]["owned"]["files"] for u in ("infrastructure", "backup")}
    assert files["infrastructure"]["/etc/catena/shared.env"]["sha256"] == "e2"
    assert files["backup"]["/etc/catena/shared.env"]["sha256"] == "e2"
    assert host.plan()["units"] == []


def test_a_task_is_attributed_to_the_keycloak_unit_whose_tags_it_carries(host):
    host.commit()
    owned = {u: host.recorded()["units"][u]["owned"]["files"] for u in ("keycloak_compose", "keycloak_realm")}
    assert list(owned["keycloak_compose"]) == ["/etc/catena/keycloak.conf"]
    assert list(owned["keycloak_realm"]) == ["/var/lib/catena/keycloak-flows.json"]


def test_a_stack_is_recorded_with_the_services_it_holds_and_their_specs(host):
    host.commit()
    owned = host.recorded()["units"]["traefik"]["owned"]
    assert owned["stacks"] == {"catena-edge": ["catena-traefik", "catena-web"]}
    assert set(owned["services"]) == {"catena-traefik", "catena-web"}
    assert owned["services"]["catena-web"] == change_set.digest({"image": "w:1"})


def test_a_file_the_run_left_absent_is_recorded_absent_and_a_later_appearance_selects(host):
    host.machine.fs["/etc/catena/swarm.conf"] = None
    host.commit()
    assert host.recorded()["units"]["swarm"]["owned"]["files"]["/etc/catena/swarm.conf"] is None
    assert host.plan()["units"] == []
    host.machine.fs["/etc/catena/swarm.conf"] = file_state("back")
    assert host.plan()["reasons"] == {
        "swarm": ["file /etc/catena/swarm.conf appeared where none was recorded"]}


def test_a_record_of_a_unit_that_left_the_tree_is_dropped(host):
    host.commit()
    doc = host.recorded()
    doc["units"]["gone_unit"] = {"inputs": "x", "parts": {}}
    host.ledger.write_text(json.dumps(doc))
    host.commit()
    assert "gone_unit" not in host.recorded()["units"]


def test_an_unknown_unit_is_refused(host):
    with pytest.raises(change_set.ChangeSetError, match="unknown units"):
        host.commit(ran=["nope"])


def test_the_command_line_commits_after_an_ok_run(host, monkeypatch, capsys):
    fake = host.machine.env
    monkeypatch.setattr(change_set, "Env", lambda: fake)
    host.write_pending()
    argv = ["commit", "--root", str(host.root), "--store", str(host.store),
            "--ledger", str(host.ledger), "--pending", str(host.pending), "--image", IMAGE]
    assert change_set.main(argv) == 0
    assert host.ledger.exists()
    host.write_pending(ok=False)
    assert change_set.main(argv) == 1
    assert "did not end ok" in capsys.readouterr().err


def test_the_secret_a_run_minted_is_recorded_so_it_does_not_select_forever(host):
    """The store given to commit is the one the run started with plus what it
    minted, so the next plan sees the recorded store."""
    host.commit()
    write_store(host.store, secrets__smtp_password="minted-during-the-run")
    assert host.plan()["reasons"]["keycloak_realm"] == ["input store"]
    host.commit()
    assert host.plan()["units"] == []
    assert "minted-during-the-run" not in json.dumps(host.recorded())


def test_a_unit_whose_tag_the_run_skipped_keeps_its_record_and_its_input_hash(host):
    host.commit()
    before = host.recorded()["units"]
    write_store(host.store, config__SMTP_HOST="smtp.other.example")
    host.machine.fs["/var/lib/catena/keycloak-flows.json"] = file_state("rewritten")
    host.commit(skip_tags=["keycloak_realm", "keycloak_group_migration"])
    after = host.recorded()["units"]
    assert after["keycloak_realm"] == before["keycloak_realm"]
    assert after["swarm"]["inputs"] != before["swarm"]["inputs"]
    got = host.plan()
    assert "keycloak_realm" in got["units"] and "swarm" not in got["units"]


def test_a_unit_the_run_reported_incomplete_is_left_unrecorded(host):
    host.commit()
    host.commit(recs=records() + [
        {"role": "host_maintenance", "tags": ["host_maintenance"], "kind": "incomplete"}])
    assert "host_maintenance" not in host.recorded()["units"]
    assert host.plan()["reasons"] == {"host_maintenance": ["no record of an earlier run"]}
    host.commit()
    assert host.plan()["units"] == []


def test_the_command_line_takes_the_tags_the_run_skipped(host, monkeypatch):
    host.commit()
    before = host.recorded()["units"]
    fake = host.machine.env
    monkeypatch.setattr(change_set, "Env", lambda: fake)
    write_store(host.store, config__SMTP_HOST="smtp.other.example")
    host.write_pending()
    argv = ["commit", "--root", str(host.root), "--store", str(host.store), "--ledger", str(host.ledger),
            "--pending", str(host.pending), "--image", IMAGE, "--skip-tags", "swarm,traefik"]
    assert change_set.main(argv) == 0
    after = host.recorded()["units"]
    assert after["swarm"] == before["swarm"] and after["traefik"] == before["traefik"]
    assert after["backup"]["inputs"] != before["backup"]["inputs"]
