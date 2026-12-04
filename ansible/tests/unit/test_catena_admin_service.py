"""The catena-admin swarm-service argv, its env and its secrets.

The panel is created with `docker service create` rather than through a
stack deploy, so the shape of that argv IS the deployment. Two
consumers render it -- the converge and the test bench -- which is why the
mounts live in the plugin and not in either caller.

Run: uv run pytest tests/unit/test_catena_admin_service.py
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

PLUGIN = (
    Path(__file__).resolve().parents[2]
    / "playbooks" / "filter_plugins" / "catena_admin_service.py"
)


def _plugin():
    spec = importlib.util.spec_from_file_location("catena_admin_service", PLUGIN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _spec(**over):
    base = {
        "name": "catena-admin",
        "image": "ghcr.io/catenahq/catena-admin:latest",
        "networks": ["catena-network", "net-b"],
        "ui_port": "9010",
        "direct_port": "8001",
        "group": "1000",
        "env": {"KEYCLOAK_REALM": "vps"},
        "secrets": [],
        "hardening": [],
    }
    base.update(over)
    return base


# ─── argv ────────────────────────────────────────────────────────────────


def test_the_image_is_last_and_carries_no_command():
    argv = _plugin().catena_admin_service_argv(_spec())
    assert argv[-1] == "ghcr.io/catenahq/catena-admin:latest"
    assert argv[:3] == ["docker", "service", "create"]


def test_the_create_does_not_block_on_convergence():
    """Without --detach the CLI waits for the service to converge, and
    --restart-condition=any means a task that cannot start is retried forever
    -- so the wait never returns and the install parks here with no output.
    The play polls for Running instead, bounded, and can name the task error."""
    argv = _plugin().catena_admin_service_argv(_spec())
    assert "--detach" in argv


def test_the_port_is_published_host_mode():
    # An ingress publish would put the native-login listener on the routing
    # mesh, where the public-ports registry's tailnet firewall does not
    # apply -- the panel's login page would answer from the public IP.
    argv = _plugin().catena_admin_service_argv(_spec())
    assert "--publish=mode=host,published=9010,target=8001" in argv


def test_the_host_gateway_alias_is_set():
    # The SSH dispatch resolves the host through this name; without it every
    # host Action fails to connect and the panel renders but does nothing.
    argv = _plugin().catena_admin_service_argv(_spec())
    assert "--host=host.docker.internal:host-gateway" in argv


def test_the_panel_carries_no_labels():
    # The vps.* labels are read from client-app stacks alone (catena-admin
    # payload/lib/app_intent.py). The panel's gate is its entry in
    # reconcile/roles/oauth2_proxy/defaults/main.yml oauth2_proxy_apps.
    argv = _plugin().catena_admin_service_argv(_spec())
    assert not any(a.startswith(("--container-label=", "--label=")) for a in argv)


def test_the_panel_writes_only_its_state_and_the_journal():
    """The panel is built with no root and no docker socket so that a
    compromise of it does not become host root, which holds only while root
    reads nothing back from a place the panel can write. So that place stays
    two paths: its own state directory and the journal socket it sends its
    audit entries to. Everything else under /var/lib/catena, the trees root
    installs and converges from included, it sees read-only."""
    argv = _plugin().catena_admin_service_argv(_spec())
    mounts = [a.removeprefix("--mount=") for a in argv if a.startswith("--mount=")]
    writable = sorted(m.split("source=", 1)[1].split(",", 1)[0]
                      for m in mounts if not m.endswith(",readonly"))
    assert writable == ["/run/systemd/journal/socket", "/var/lib/catena/admin"]
    assert ("type=bind,source=/var/lib/catena,"
            "destination=/var/lib/catena,readonly") in mounts


def test_the_ssh_key_mount_is_read_only():
    argv = _plugin().catena_admin_service_argv(_spec())
    assert ("--mount=type=bind,source=/etc/catena/admin-ssh,"
            "destination=/etc/catena/admin-ssh,readonly") in argv


def test_a_missing_required_field_is_refused():
    with pytest.raises(ValueError):
        _plugin().catena_admin_service_argv(_spec(image=""))


def test_the_service_joins_every_network_it_names():
    argv = _plugin().catena_admin_service_argv(_spec())
    assert "--network=catena-network" in argv
    assert "--network=net-b" in argv


@pytest.mark.parametrize("networks", [[], "catena-network"])
def test_networks_must_be_a_non_empty_list(networks):
    # A string would be walked character by character into --network=c ...
    with pytest.raises(ValueError):
        _plugin().catena_admin_service_argv(_spec(networks=networks))


# ─── secrets ─────────────────────────────────────────────────────────────


def test_a_secret_is_named_after_its_value():
    # Swarm secrets are immutable. A fixed name would keep mounting the
    # original bytes after a rotation, with nothing reporting it.
    p = _plugin()
    one = p.secret_entries([{"base": "k", "target": "K", "value": "first"}])
    two = p.secret_entries([{"base": "k", "target": "K", "value": "second"}])
    assert one[0]["name"] != two[0]["name"]
    assert one[0]["name"].startswith("k-")


def test_a_blank_secret_is_dropped_rather_than_stored():
    # An empty secret file is not a credential, and mounting one makes the
    # shell read empty instead of falling through to its documented env
    # fallback.
    p = _plugin()
    assert p.secret_entries([{"base": "k", "target": "K", "value": "  "}]) == []


def test_every_secret_gets_its_file_env_var():
    # The failure this prevents is invisible: the credential is mounted, the
    # container starts, and the feature it drives is silently off because
    # nothing told the shell where to read.
    p = _plugin()
    env = p.catena_admin_full_env(_spec(secrets=[
        {"name": "catena_admin_session_key-abc12345",
         "target": "CATENA_ADMIN_SESSION_KEY"},
    ]))
    assert env["CATENA_ADMIN_SESSION_KEY_FILE"] == \
        "/run/secrets/CATENA_ADMIN_SESSION_KEY"


def test_the_secret_value_never_reaches_the_argv():
    # The whole reason secrets exist here: an --env value is readable in the
    # host process table by any local user for the duration of the create.
    p = _plugin()
    entries = p.secret_entries([
        {"base": "catena_admin_session_key",
         "target": "CATENA_ADMIN_SESSION_KEY", "value": "sk_supersecret"},
    ])
    argv = p.catena_admin_service_argv(_spec(secrets=entries))
    assert not any("sk_supersecret" in a for a in argv)
    assert f"--secret=source={entries[0]['name']}," \
           f"target=CATENA_ADMIN_SESSION_KEY" in argv


# ─── drift ───────────────────────────────────────────────────────────────


def _live(env=None, secrets=None, networks=None):
    return [{"Spec": {"TaskTemplate": {
        "ContainerSpec": {
            "Env": env or [],
            "Secrets": secrets or [],
        },
        "Networks": [{"Target": n} for n in (networks or [])],
    }}}]


def test_a_converged_service_reports_no_env_drift():
    # Every env update recreates the task. Reporting drift where there is
    # none would restart the panel on every converge -- unavailable exactly
    # while a converge runs.
    p = _plugin()
    assert p.catena_admin_env_drift(
        _live(env=["KEYCLOAK_REALM=vps"]), {"KEYCLOAK_REALM": "vps"}) == []


def test_a_changed_value_is_added_and_a_dropped_key_removed():
    p = _plugin()
    args = p.catena_admin_env_drift(
        _live(env=["KEYCLOAK_REALM=old", "GONE=1"]),
        {"KEYCLOAK_REALM": "vps"},
    )
    assert args == ["--env-add", "KEYCLOAK_REALM=vps", "--env-rm", "GONE"]


def test_a_rotated_secret_is_swapped_not_left_behind():
    p = _plugin()
    args = p.catena_admin_secret_drift(
        _live(secrets=[{"SecretName": "k-old11111",
                        "File": {"Name": "K"}}]),
        [{"name": "k-new22222", "target": "K"}],
    )
    assert args == [
        "--secret-rm", "k-old11111",
        "--secret-add", "source=k-new22222,target=K",
    ]


def test_an_unchanged_secret_reports_no_drift():
    p = _plugin()
    assert p.catena_admin_secret_drift(
        _live(secrets=[{"SecretName": "k-abc12345", "File": {"Name": "K"}}]),
        [{"name": "k-abc12345", "target": "K"}],
    ) == []


_NETWORK_IDS = {"catena-network": "id-catena", "net-b": "id-b"}


def test_attached_networks_report_no_drift():
    # The live spec names networks by id, the converge by name.
    assert _plugin().catena_admin_network_drift(
        _live(networks=["id-b", "id-catena"]), _NETWORK_IDS) == []


def test_a_panel_created_before_a_network_it_names_joins_it():
    assert _plugin().catena_admin_network_drift(
        _live(networks=["id-catena"]), _NETWORK_IDS,
    ) == ["--network-add", "net-b"]


def test_a_network_the_spec_no_longer_names_is_detached():
    assert _plugin().catena_admin_network_drift(
        _live(networks=["id-catena", "id-b", "id-old"]), _NETWORK_IDS,
    ) == ["--network-rm", "id-old"]


def test_a_network_with_no_id_is_refused_rather_than_detached():
    # Read as absent, it would detach the live network of that name: for
    # catena-network, the panel's gate.
    with pytest.raises(ValueError):
        _plugin().catena_admin_network_drift(
            _live(networks=["id-catena"]),
            {"catena-network": "", "net-b": "id-b"})


# ─── the host facts the panel's own links are built from ──────────────────

DEPLOY = (
    Path(__file__).resolve().parents[2]
    / "reconcile" / "roles" / "catena-admin" / "tasks" / "deploy.yml"
)


def _converge_env() -> dict:
    """The env dict the converge builds into the service spec."""
    import yaml

    tasks = [t for t in yaml.safe_load(DEPLOY.read_text()) if isinstance(t, dict)]
    spec = next(
        t["ansible.builtin.set_fact"]["_ca_spec"]
        for t in tasks
        if "_ca_spec" in (t.get("ansible.builtin.set_fact") or {})
    )
    return spec["env"]


@pytest.mark.parametrize("name", [
    "INFRA_BESZEL_HOSTNAME",
])
def test_the_converge_names_every_public_hostname_the_panel_links_to(name):
    """Each of these is a per-host name the panel cannot derive: it builds the
    "open in <service>" links and the console tiles out of them, and an empty
    one makes the panel drop the link rather than render a dead one. So a name
    silently stopping being passed removes a working link with no error
    anywhere."""
    env = _converge_env()
    assert name in env, f"{name} is no longer passed to the panel"
    assert env[name].strip(), f"{name} is passed empty"
    assert "INFRA_GATUS_HOSTNAME" not in env, "nothing in the panel reads it any more"


# ─── the reconcile has to settle ──────────────────────────────────────────

def _deploy_tasks() -> list[dict]:
    import yaml

    return [t for t in yaml.safe_load(DEPLOY.read_text()) if isinstance(t, dict)]


def test_the_reconcile_checks_that_it_settled():
    """After applying, the role re-inspects the service and asserts no drift
    is left (reconcile/roles/catena-admin/tasks/deploy.yml says why)."""
    tasks = _deploy_tasks()
    names = [t.get("name", "") for t in tasks]
    settle = next(
        (t for t in tasks if "assert" in str(t.keys()) and "settled" in t.get("name", "")),
        None,
    )
    assert settle is not None, (
        "the post-reconcile settle assertion is gone; a drift comparison that "
        "never converges is undetectable without it"
    )
    reinspect = [n for n in names if "re-inspect" in n]
    assert reinspect, "the settle assertion has no re-inspect to read"
    assert names.index(reinspect[0]) > names.index(
        next(n for n in names if "reconcile the service spec" in n)), (
        "the re-inspect runs before the update it is supposed to check"
    )


def test_the_panel_is_on_catena_network_alone():
    """catena-network carries its gate and Keycloak. A network a
    converge stops naming is detached by the network drift."""
    spec = next(
        t["ansible.builtin.set_fact"]["_ca_spec"]
        for t in _deploy_tasks()
        if "_ca_spec" in (t.get("ansible.builtin.set_fact") or {})
    )
    assert spec["networks"] == ["{{ catena_network_name | default('catena-network') }}"]


def test_the_secrets_are_created_by_the_shared_task():
    """One task creates every swarm secret the converge mounts, the panel's
    among them, with the value on stdin."""
    create = next(t for t in _deploy_tasks() if "create the missing" in t.get("name", ""))
    assert create["ansible.builtin.include_tasks"].endswith("/tasks/swarm_secrets.yml")
    import yaml

    shared = yaml.safe_load(
        (DEPLOY.parents[4] / "playbooks" / "tasks" / "swarm_secrets.yml").read_text())
    cmd = next(t for t in shared if "create" in t["name"])["ansible.builtin.command"]
    assert cmd["argv"][-1] == "-"
    assert cmd["stdin"] == "{{ item.item.value }}"
    assert cmd["stdin_add_newline"] is False
    assert not any("value" in str(a) for a in cmd["argv"])


def test_networks_are_reconciled_and_settled_like_env_and_secrets():
    # Once in the drift the update applies, once in the check that it settled.
    assert DEPLOY.read_text().count(
        "catena_admin_network_drift(_ca_network_ids)") == 2


def test_the_gate_secret_reaches_the_panel_as_a_swarm_secret():
    """Without it the panel serves every request through its gate as nobody,
    which is the safe failure, and a dead dash.<zone>."""
    import yaml

    defaults = yaml.safe_load(
        (DEPLOY.parents[1] / "defaults" / "main.yml").read_text())
    specs = {s["target"]: s for s in defaults["catena_admin_secret_specs"]}
    assert "catena_admin_gate_secret" in specs["CATENA_ADMIN_GATE_SECRET"]["value"]


def test_a_registry_login_becomes_the_key_the_panel_looks_a_registry_up_by():
    specs = _plugin().registry_secret_specs({
        "ghcr.io": "bot:tok",
        "localhost:5000": "u:p",
        "index.docker.io": "hub:pw",
        "empty.example": " ",
    })
    assert {s["target"]: s["value"] for s in specs} == {
        "CATENA_REGISTRY_AUTH_DOCKER_IO": "hub:pw",
        "CATENA_REGISTRY_AUTH_GHCR_IO": "bot:tok",
        "CATENA_REGISTRY_AUTH_LOCALHOST_5000": "u:p",
    }
    entries = _plugin().secret_entries(specs)
    env = _plugin().catena_admin_full_env(_spec(secrets=entries))
    assert env["CATENA_REGISTRY_AUTH_GHCR_IO_FILE"] == "/run/secrets/CATENA_REGISTRY_AUTH_GHCR_IO"
    assert "bot:tok" not in str(env)


def test_a_registry_login_without_a_token_is_refused_without_naming_it():
    with pytest.raises(ValueError) as err:
        _plugin().registry_secret_specs({"ghcr.io": "bot-only"})
    assert "ghcr.io" in str(err.value) and "bot-only" not in str(err.value)


def test_the_settle_check_is_not_a_retry():
    """One re-application would hide exactly the bug this looks for: the spec
    would be rewritten, docker would no-op again, and the second pass would
    report converged for the same wrong reason as the first."""
    for task in _deploy_tasks():
        if "settled" not in task.get("name", ""):
            continue
        assert "ansible.builtin.assert" in task, (
            "the settle check stopped being an assertion"
        )
        assert "retries" not in task and "until" not in task

