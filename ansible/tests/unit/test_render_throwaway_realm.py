"""render_throwaway_realm.py writes a throwaway Keycloak and its realm from the
keycloak role's own templates and values, for a CI runner with no Catena server.

It renders the role's templates with the role's defaults and filters, so the
realm of a runner is the realm of a server and no copy of either exists: the
realm file is what realm_bootstrap.yml's seed renders for the same values, and
the compose file is the role's with its swarm secret and config made files of
the output directory.

Run: uv run pytest tests/unit/test_render_throwaway_realm.py
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from test_realm_bootstrap_settles import ADMIN_PASSWORD, ROLE, _render
import keycloak_signin_flows as F

SCRIPT = ROLE / "render_throwaway_realm.py"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
VARS = yaml.safe_load((ROLE / "vars" / "main.yml").read_text())

DOMAIN = "acme.test"
DB_PASSWORD = "db-pw-xx"

spec = importlib.util.spec_from_file_location("render_throwaway_realm", SCRIPT)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)


def _inputs(tmp_path: Path) -> dict[str, Path]:
    files = {"db": tmp_path / "db-password", "admin": tmp_path / "admin-password", "jar": tmp_path / "ext.jar"}
    files["db"].write_text(DB_PASSWORD + "\n")
    files["admin"].write_text(ADMIN_PASSWORD + "\n")
    files["jar"].write_bytes(b"PK\x03\x04 a jar")
    return files


def _argv(tmp_path: Path, **override: str) -> list[str]:
    files = _inputs(tmp_path)
    args = {"domain": DOMAIN, "out": str(tmp_path / "out" / "keycloak"), "db-host": "pg.test",
            "db-name": "kcdb", "db-user": "kcuser", "db-password-file": str(files["db"]),
            "admin-password-file": str(files["admin"]), "jar": str(files["jar"]), **override}
    return [a for k, v in args.items() for a in (f"--{k}", v) if v is not None]


@pytest.fixture
def out(tmp_path: Path) -> Path:
    assert script.main(_argv(tmp_path)) == 0
    return tmp_path / "out" / "keycloak"


def _yaml(path: Path):
    return yaml.safe_load(path.read_text())


def _env(out: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in (out / "dashboard-sync.env").read_text().splitlines())


def test_it_writes_every_file_the_caller_reads(out):
    assert sorted(p.name for p in out.iterdir()) == [
        "dashboard-sync.env", "keycloak.compose.yml", "keycloak.conf", "manifest.json", "realm"]
    assert sorted(p.name for p in (out / "realm").iterdir()) == [
        "10-realm.yaml", "20-dashboard-sync.yaml", "30-tier-roles.yaml"]


def test_the_files_holding_secrets_are_private_and_the_realm_is_readable_by_the_importer(out):
    mode = lambda p: stat.S_IMODE(p.stat().st_mode)
    assert mode(out / "dashboard-sync.env") == 0o600
    assert mode(out / "keycloak.conf") == 0o600
    assert mode(out / "realm") == 0o755
    assert all(mode(p) == 0o644 for p in (out / "realm").iterdir())


def test_the_manifest_names_what_the_role_declares(out):
    m = json.loads((out / "manifest.json").read_text())
    assert m["stack"] == DEFAULTS["keycloak_compose_name"]
    assert m["service"] == VARS["keycloak_server_service"]
    assert m["server_alias"] == VARS["keycloak_server_alias"]
    assert m["internal_port"] == DEFAULTS["keycloak_internal_port"]
    assert m["realm"] == DEFAULTS["keycloak_realm"]
    assert m["admin_user"] == f"admin@{DOMAIN}"
    assert m["config_cli_image"] == f"adorsys/keycloak-config-cli:{DEFAULTS['keycloak_config_cli_image_tag']}"
    assert (m["realm_dir"], m["compose_file"], m["dashboard_sync_env"]) == (
        "realm", "keycloak.compose.yml", "dashboard-sync.env")
    aliases = F.keycloak_signin_flows(0)["aliases"]
    assert m["signin_flows"] == {"admin": aliases["admin"], "staff": aliases["staff"]}


def test_the_realm_file_is_what_the_role_seeds(out):
    assert _yaml(out / "realm" / "10-realm.yaml") == yaml.safe_load(_render(realm_seed=True, smtp_write=False))


def test_the_signin_flows_the_manifest_names_are_in_the_realm(out):
    flows = {f["alias"] for f in _yaml(out / "realm" / "10-realm.yaml")["authenticationFlows"]}
    assert set(json.loads((out / "manifest.json").read_text())["signin_flows"].values()) <= flows


def test_the_dashboard_sync_client_carries_the_secret_its_env_names(out):
    doc = _yaml(out / "realm" / "20-dashboard-sync.yaml")
    assert doc["realm"] == "vps"
    [client] = doc["clients"]
    assert client["clientId"] == _env(out)["DASHBOARD_SYNC_CLIENT_ID"] == "dashboard-sync"
    assert client["secret"] == _env(out)["DASHBOARD_SYNC_CLIENT_SECRET"] != ""
    assert doc["users"][0]["clientRoles"]["realm-management"] == ["manage-clients", "view-users"]


def test_the_env_holds_the_settings_dashboard_sync_reads(out):
    env = _env(out)
    assert set(env) == {"KEYCLOAK_REALM", "KEYCLOAK_TOKEN_URL", "KEYCLOAK_CLIENTS_API",
                        "DASHBOARD_SYNC_CLIENT_ID", "DASHBOARD_SYNC_CLIENT_SECRET"}
    assert env["KEYCLOAK_TOKEN_URL"].endswith("/realms/vps/protocol/openid-connect/token")
    assert env["KEYCLOAK_CLIENTS_API"].endswith("/admin/realms/vps/clients")
    port = f":{script.HOST_PORT}/"
    assert port in env["KEYCLOAK_TOKEN_URL"] and port in env["KEYCLOAK_CLIENTS_API"]
    assert ADMIN_PASSWORD not in (out / "dashboard-sync.env").read_text()


def test_the_tier_roles_and_scopes_are_the_ones_the_converge_adds_after_its_import(out):
    doc = _yaml(out / "realm" / "30-tier-roles.yaml")
    steps = yaml.safe_load((ROLE / "tasks" / "realm_bootstrap.yml").read_text())
    loop = next(t for t in steps if "each tier group holds its tier role" in str(t.get("name")))["loop"]
    scopes = next(t for t in steps if "default client scopes hold" in str(t.get("name")))["vars"]
    assert [r["name"] for r in doc["roles"]["realm"]] == [t["role"] for t in loop]
    assert doc["groups"] == [{"name": t["group"], "path": "/" + t["group"], "realmRoles": [t["role"]]}
                             for t in loop]
    assert doc["defaultDefaultClientScopes"] == scopes["_keycloak_needed_scopes"]
    conditions = {c["config"]["condUserRole"] for c in _yaml(out / "realm" / "10-realm.yaml")["authenticatorConfig"]
                  if "condUserRole" in c["config"]}
    assert conditions == {r["name"] for r in doc["roles"]["realm"]}


def test_the_compose_is_the_roles_with_files_for_its_secret_and_config(out, tmp_path):
    compose = _yaml(out / "keycloak.compose.yml")
    server = compose["services"]["server"]
    assert server["image"].startswith(f"quay.io/phasetwo/phasetwo-keycloak:{DEFAULTS['keycloak_image_tag']}")
    env = server["environment"]
    assert env["KC_DB_URL"] == "jdbc:postgresql://pg.test:5432/kcdb"
    assert env["KC_DB_USERNAME"] == "kcuser"
    assert env["KC_HOSTNAME"] == f"https://auth.{DOMAIN}"
    [secret] = compose["secrets"].values()
    assert secret == {"file": str(out / "keycloak.conf")}
    assert (out / "keycloak.conf").read_text().splitlines() == [
        f"db-password={DB_PASSWORD}", f"bootstrap-admin-password={ADMIN_PASSWORD}"]
    [config] = compose["configs"].values()
    assert config == {"file": str(tmp_path / "ext.jar")}
    assert server["configs"][0]["target"] == "/opt/keycloak/providers/catena-keycloak.jar"
    assert server["secrets"][0]["source"] in compose["secrets"]
    assert server["configs"][0]["source"] in compose["configs"]
    assert compose["networks"]["catena-network"] == {"external": True}
    assert server["ports"] == [{"target": 8080, "published": script.HOST_PORT, "protocol": "tcp", "mode": "host"}]


def test_the_compose_carries_neither_password(out):
    text = (out / "keycloak.compose.yml").read_text()
    assert DB_PASSWORD not in text and ADMIN_PASSWORD not in text


def test_config_cli_gets_the_roles_import_settings_and_none_of_its_file_locations(out):
    env = json.loads((out / "manifest.json").read_text())["config_cli_env"]
    argv = yaml.safe_load((ROLE / "tasks" / "_config_cli_import.yml").read_text())[0]["ansible.builtin.command"]["argv"]
    role = [a for a in argv if str(a).startswith("IMPORT_")]
    assert env == [a for a in role if not a.startswith("IMPORT_FILES_LOCATIONS=")]
    assert "IMPORT_MANAGED_CLIENT_SCOPE=NO_DELETE" in env and "IMPORT_VAR_SUBSTITUTION_ENABLED=false" in env


# --- exit codes ---------------------------------------------------------------

def test_missing_arguments_exit_2(tmp_path):
    for flag in ("--domain", "--jar"):
        argv = _argv(tmp_path)
        del argv[argv.index(flag):argv.index(flag) + 2]
        with pytest.raises(SystemExit) as stop:
            script.main(argv)
        assert stop.value.code == 2
    with pytest.raises(SystemExit) as stop:
        script.main(_argv(tmp_path) + ["--nothing", "x"])
    assert stop.value.code == 2


@pytest.mark.parametrize("flag", ["db-password-file", "admin-password-file", "jar"])
def test_an_unreadable_input_exits_4_and_writes_nothing(tmp_path, flag, capsys):
    assert script.main(_argv(tmp_path, **{flag: str(tmp_path / "missing")})) == 4
    assert "missing" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_an_empty_password_exits_4(tmp_path):
    argv = _argv(tmp_path)
    (tmp_path / "admin-password").write_text("\n")
    assert script.main(argv) == 4


def test_an_oversize_jar_exits_4(tmp_path):
    argv = _argv(tmp_path)
    (tmp_path / "ext.jar").write_bytes(b"x" * DEFAULTS["keycloak_providers_jar_max_bytes"])
    assert script.main(argv) == 4


def test_a_template_that_does_not_render_exits_3(tmp_path, monkeypatch, capsys):
    role = tmp_path / "ansible" / "reconcile" / "roles" / "keycloak"
    shutil.copytree(ROLE, role, ignore=shutil.ignore_patterns("provider", "files"))
    (role / "templates" / "realm-vps.yaml.j2").write_text("realm: {{ nothing_declared.here }}\n")
    monkeypatch.setattr(script, "ROLE", role)
    assert script.main(_argv(tmp_path)) == 3
    assert "nothing_declared" in capsys.readouterr().err


def test_it_runs_as_a_command(tmp_path):
    done = subprocess.run([sys.executable, str(SCRIPT), *_argv(tmp_path)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "out" / "keycloak" / "manifest.json").is_file()
