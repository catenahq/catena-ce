"""helpers/change_set.py plan: owned state that moved selects the unit that owns it.

The host is a committed run (files, a systemd unit, swarm services, a probe); each
test changes the fake machine, the way a person or a restore would, and reads
what the plan selects and why.

Run: uv run pytest tests/unit/test_change_set_observe.py
"""
from __future__ import annotations

import json

import pytest

import change_set
from change_set_run import PROBE, Host, file_state
from change_set_tree import write_store


@pytest.fixture
def host(tmp_path) -> Host:
    h = Host(tmp_path)
    h.commit()
    return h


def test_unchanged_inputs_and_state_select_nothing(host):
    got = host.plan()
    assert got["full"] is False and got["units"] == [] and got["tags"] == []
    assert got["unchanged_stacks"] == ["catena-edge"]


def test_a_removed_service_selects_its_unit_only_and_names_it(host):
    del host.machine.specs["catena-swarm-svc"]
    got = host.plan()
    assert got["units"] == ["swarm"]
    assert got["reasons"]["swarm"] == ["service catena-swarm-svc is missing"]


def test_a_removed_service_is_named_missing_in_docker_29s_words(host):
    """docker 29 writes `no such service: <name>`."""
    host.machine.no_such_service = "no such service: {n}\n"
    del host.machine.specs["catena-swarm-svc"]
    got = host.plan()
    assert got["units"] == ["swarm"]
    assert got["reasons"]["swarm"] == ["service catena-swarm-svc is missing"]


def test_a_service_changed_by_hand_selects_its_unit(host):
    host.machine.specs["catena-swarm-svc"] = {"image": "swarm:2"}
    assert host.plan()["reasons"] == {"swarm": ["service catena-swarm-svc changed"]}


def test_a_service_of_a_stack_changed_names_the_unit_and_drops_the_stack_from_the_unchanged(host):
    host.machine.specs["catena-web"] = {"image": "w:2"}
    got = host.plan()
    assert got["units"] == ["traefik", "postgres"]
    assert got["reasons"]["traefik"] == ["service catena-web changed"]
    assert got["unchanged_stacks"] == []
    assert "tier1_stack" in got["tags"]


def test_a_hand_edited_owned_file_selects_its_unit_and_names_the_path(host):
    host.machine.fs["/etc/catena/swarm.conf"] = file_state("edited")
    got = host.plan()
    assert got["units"] == ["swarm"]
    assert got["reasons"]["swarm"] == ["file /etc/catena/swarm.conf changed"]


def test_a_changed_mode_is_a_change(host):
    host.machine.fs["/etc/catena/swarm.conf"] = file_state("s1", "0666")
    assert host.plan()["units"] == ["swarm"]


def test_a_deleted_owned_file_is_named_missing(host):
    host.machine.fs["/etc/catena/keycloak.conf"] = None
    got = host.plan()
    assert got["units"] == ["keycloak_compose"]
    assert got["reasons"]["keycloak_compose"] == ["file /etc/catena/keycloak.conf is missing"]


def test_a_path_two_units_write_selects_both(host):
    host.machine.fs["/etc/catena/shared.env"] = file_state("hand", "0600")
    got = host.plan()
    assert got["units"] == ["infrastructure", "backup"]
    for unit in got["units"]:
        assert got["reasons"][unit] == ["file /etc/catena/shared.env changed"]


@pytest.mark.parametrize("change,why", [
    ({"enabled": "disabled"}, "unit cloudflared.service is disabled, not enabled"),
    ({"active": "inactive"}, "unit cloudflared.service is not active"),
])
def test_a_systemd_unit_that_no_longer_reads_as_recorded_selects_its_unit(host, change, why):
    host.machine.systemd["cloudflared.service"] = {"enabled": "enabled", "active": "active"} | change
    assert host.plan()["reasons"] == {"cloudflare_tunnel": [why]}


def test_a_removed_unit_file_selects_its_unit(host):
    del host.machine.systemd["cloudflared.service"]
    assert host.plan()["reasons"] == {"cloudflare_tunnel": ["unit cloudflared.service is missing"]}


def test_a_oneshot_unit_is_not_recorded_active(tmp_path):
    host = Host(tmp_path)
    host.machine.systemd["cloudflared.service"] = {"enabled": "enabled", "active": "inactive",
                                                   "type": "oneshot"}
    host.commit()
    assert host.recorded()["units"]["cloudflare_tunnel"]["owned"]["units"] == {
        "cloudflared.service": {"enabled": "enabled", "active": False}}
    assert host.plan()["units"] == []


def test_a_restore_selects_the_realm_by_its_probe_and_the_roles_by_the_values_it_returned(host):
    """A restore brings back an older database, so the realm's stamp reads
    differently, and an older store. The services scaled to zero and back keep
    their spec, so none of them selects its unit."""
    host.machine.probes[PROBE] = (0, "stamp-from-the-backup")
    write_store(host.store, config__SMTP_HOST="mail.restored.example")
    got = host.plan()
    assert "keycloak_realm" in got["units"]
    assert got["reasons"]["keycloak_realm"] == ["input store", "probe realm changed"]
    assert not any("service" in r for rs in got["reasons"].values() for r in rs)


def test_a_probe_that_changed_alone_selects_only_the_realm(host):
    host.machine.probes[PROBE] = (0, "stamp-2")
    assert host.plan()["reasons"] == {"keycloak_realm": ["probe realm changed"],
                                      "infrastructure": ["runs with another unit"]}


def test_a_probe_error_selects_the_realm(host):
    host.machine.probes[PROBE] = (1, "")
    assert host.plan()["reasons"] == {"keycloak_realm": ["probe realm failed"],
                                      "infrastructure": ["runs with another unit"]}


def test_a_probe_with_no_record_selects_the_realm(host):
    doc = host.recorded()
    del doc["units"]["keycloak_realm"]["owned"]["probes"]["realm"]
    host.ledger.write_text(json.dumps(doc))
    assert host.plan()["reasons"] == {"keycloak_realm": ["probe realm has no record"],
                                      "infrastructure": ["runs with another unit"]}


def test_docker_that_does_not_answer_is_unknown_not_unchanged(host):
    host.machine.docker_down = True
    got = host.plan()
    assert set(got["units"]) == {"swarm", "traefik", "postgres", "catena_admin"}
    assert got["reasons"]["swarm"] == ["service catena-swarm-svc cannot be read: docker did not answer"]
    assert got["unchanged_stacks"] == []


def test_a_ledger_for_another_swarm_node_runs_the_whole_tree(host):
    doc = host.recorded()
    doc["host"]["swarm_node_id"] = "another-node"
    host.ledger.write_text(json.dumps(doc))
    got = host.plan()
    assert got["full"] is True and "swarm node" in got["reasons"]["*"][0]


def test_a_ledger_for_another_machine_or_a_corrupt_one_runs_the_whole_tree(host):
    doc = host.recorded()
    doc["host"]["machine_id"] = "another"
    host.ledger.write_text(json.dumps(doc))
    assert host.plan()["full"] is True
    host.ledger.write_text("{")
    assert host.plan()["full"] is True


def test_a_full_run_asked_for_ignores_the_observation(host):
    host.machine.specs["catena-swarm-svc"] = {"image": "swarm:2"}
    assert host.plan(full=True)["reasons"] == {"*": ["a full run was asked for"]}


def test_the_panel_service_is_observed_though_no_task_named_it(host):
    """The role declares it owned: the record holds it from the first run."""
    assert host.recorded()["units"]["catena_admin"]["owned"]["services"] == {
        "catena-admin": change_set.digest({"image": "admin:1"})}
    host.machine.specs["catena-admin"] = {"image": "admin:2"}
    assert host.plan()["reasons"] == {"catena_admin": ["service catena-admin changed"]}
    del host.machine.specs["catena-admin"]
    assert host.plan()["reasons"] == {"catena_admin": ["service catena-admin is missing"]}


def test_a_declared_service_that_was_absent_is_recorded_absent_and_its_arrival_selects(tmp_path):
    host = Host(tmp_path)
    del host.machine.specs["catena-admin"]
    host.commit()
    assert host.recorded()["units"]["catena_admin"]["owned"]["services"] == {"catena-admin": None}
    assert host.plan()["units"] == []
    host.machine.specs["catena-admin"] = {"image": "admin:1"}
    assert host.plan()["reasons"] == {
        "catena_admin": ["service catena-admin appeared where none was recorded"]}
