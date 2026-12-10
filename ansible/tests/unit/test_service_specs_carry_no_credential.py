"""Keycloak's credentials and the shared admin password are absent from the
service specs `docker service inspect` shows (CV7).

Keycloak reads its DB password and its initial admin's password from a config
file mounted as a swarm secret (KC_CONFIG_FILE).

The templates go through ansible-core's own templating.

Run: uv run pytest tests/unit/test_service_specs_carry_no_credential.py
"""
from __future__ import annotations

from pathlib import Path

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import add_all_plugin_dirs
from ansible.template import Templar, trust_as_template

ANSIBLE = Path(__file__).resolve().parents[2]
ROLES = ANSIBLE / "reconcile" / "roles"
KEYCLOAK = ROLES / "keycloak"

add_all_plugin_dirs(str(ANSIBLE / "playbooks"))

DB_PASSWORD = "k3+db/pass=word=="
ADMIN_PASSWORD = "Adm1n-pass_word"


def _render(text: str, variables: dict):
    return Templar(loader=DataLoader(), variables=variables).template(trust_as_template(text))


def _tasks(path: Path) -> list[dict]:
    return [t for t in yaml.safe_load(path.read_text()) if isinstance(t, dict)]


def _index(tasks: list[dict], name: str) -> int:
    return next(i for i, t in enumerate(tasks) if name in str(t.get("name", "")))


def _keycloak_service() -> tuple[dict, dict]:
    defaults = yaml.safe_load((KEYCLOAK / "defaults" / "main.yml").read_text())
    doc = yaml.safe_load(_render((KEYCLOAK / "templates" / "keycloak.compose.yml.j2").read_text(), {
        "ansible_managed": "managed",
        "keycloak_server_service": "server",
        "keycloak_image": "quay.io/phasetwo/phasetwo-keycloak:test",
        "keycloak_db_host": defaults["keycloak_db_host"],
        "keycloak_db_name": "keycloak",
        "keycloak_db_user": "keycloak",
        "keycloak_db_password": DB_PASSWORD,
        "keycloak_config_target": defaults["keycloak_config_target"],
        "_keycloak_secrets": [{"name": "keycloak-conf-0123abcd"}],
        "_keycloak_providers_config": "keycloak-providers-0123abcd",
        "keycloak_providers_jar": defaults["keycloak_providers_jar"],
        "keycloak_automation_client_id": defaults["keycloak_automation_client_id"],
        "keycloak_realm": defaults["keycloak_realm"],
        "catena_admin_panel_client_id": defaults["catena_admin_panel_client_id"],
        "catena_identity_probe_client_id": defaults["catena_identity_probe_client_id"],
        "keycloak_http_enabled": True,
        "catena_secondary_zones": [],
        "keycloak_hostname": "auth.acme.test",
        "keycloak_proxy_headers": "xforwarded",
        "admin_email": "admin@acme.test",
        "admin_password": ADMIN_PASSWORD,
        "keycloak_server_alias": "keycloak-server",
        "keycloak_management_port": 9000,
        "keycloak_health_path": "/health/ready",
    }))
    return doc, defaults


def test_keycloaks_spec_carries_neither_password():
    doc, defaults = _keycloak_service()
    server = doc["services"]["server"]
    env = server["environment"]
    assert "KC_DB_PASSWORD" not in env and "KC_BOOTSTRAP_ADMIN_PASSWORD" not in env
    assert not {DB_PASSWORD, ADMIN_PASSWORD} & {str(v) for v in env.values()}
    target = defaults["keycloak_config_target"]
    assert env["KC_CONFIG_FILE"] == f"/run/secrets/{target}"
    assert server["secrets"] == [{"source": "keycloak-conf-0123abcd", "target": target}]
    assert doc["secrets"] == {"keycloak-conf-0123abcd": {"external": True}}


def test_keycloak_mounts_the_extension_jar_from_a_swarm_config():
    doc, defaults = _keycloak_service()
    server = doc["services"]["server"]
    jar = defaults["keycloak_providers_jar"]
    assert server["configs"] == [{
        "source": "keycloak-providers-0123abcd",
        "target": f"/opt/keycloak/providers/{jar}", "mode": 0o444}]
    assert doc["configs"] == {"keycloak-providers-0123abcd": {"external": True}}


def test_keycloak_is_told_which_client_the_binding_leaves_alone_and_which_get_the_admin_api_scope():
    doc, defaults = _keycloak_service()
    realm = defaults["keycloak_realm"]
    assert doc["services"]["server"]["command"] == [
        "start",
        "--spi-events-listener--catena-tier-binding--exempt-client="
        + defaults["keycloak_automation_client_id"],
        "--spi-events-listener--catena-admin-api-scope--clients="
        + f"master/{defaults['keycloak_automation_client_id']},{realm}/dashboard-sync,"
        + f"{realm}/{defaults['catena_admin_panel_client_id']},{realm}/{defaults['catena_identity_probe_client_id']}"]


def test_the_extension_jar_is_checked_then_given_to_swarm_before_the_stack_deploys():
    tasks = _tasks(KEYCLOAK / "tasks" / "deploy.yml")
    check = _index(tasks, "the extension JAR is there and of a plausible size")
    copy = _index(tasks, "copy the extension JAR to the host")
    create = _index(tasks, "create the missing extension swarm config")
    deploy = _index(tasks, "deploy as a swarm stack")
    assert check < copy < create < deploy
    argv = tasks[create]["ansible.builtin.command"]["argv"]
    assert argv[:3] == ["docker", "config", "create"]
    assert argv[-1] == "{{ keycloak_providers_dir }}/{{ keycloak_providers_jar }}"
    assert "stdin" not in tasks[create]["ansible.builtin.command"]
    assert "catena-admin image" in tasks[check]["ansible.builtin.assert"]["fail_msg"]
    # The copy reads its src on the controller, so the stat that feeds the check
    # runs there too.
    stat = tasks[_index(tasks, "the extension JAR in this tree")]
    assert stat["delegate_to"] == "localhost" and stat["become"] is False


def test_keycloaks_config_file_holds_both_passwords_as_properties():
    """java.util.Properties: key=value, the value read verbatim to the end of
    the line for these alphabets (base64 and URL-safe base64)."""
    rendered = _render((KEYCLOAK / "templates" / "keycloak.conf.j2").read_text(), {
        "keycloak_db_password": DB_PASSWORD, "admin_password": ADMIN_PASSWORD})
    props = dict(line.split("=", 1) for line in rendered.splitlines() if line.strip())
    assert props == {"db-password": DB_PASSWORD, "bootstrap-admin-password": ADMIN_PASSWORD}


def test_keycloaks_secret_exists_before_its_stack_deploys():
    tasks = _tasks(KEYCLOAK / "tasks" / "deploy.yml")
    name = _index(tasks, "name the credentials file's swarm secret")
    create = _index(tasks, "create the missing swarm secret")
    deploy = _index(tasks, "deploy as a swarm stack")
    assert name < create < deploy
    assert tasks[name].get("no_log") is True
    assert "keycloak.conf.j2" in str(tasks[name]["ansible.builtin.set_fact"]["_keycloak_secrets"])

