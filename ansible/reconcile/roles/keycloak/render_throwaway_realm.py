#!/usr/bin/env python3
"""Render a throwaway Keycloak and its realm for a CI runner, from this role's
own templates and values.

    render_throwaway_realm.py --domain <zone> --out <dir> --db-host <host>
        --db-name <name> --db-user <user> --db-password-file <file>
        --admin-password-file <file> --jar <catena-keycloak.jar>

It renders what a server's converge renders, for a single-node host that has no
store, no tunnel and no mail:

  - keycloak.compose.yml: templates/keycloak.compose.yml.j2 with the role's
    image pin, whose swarm secret (templates/keycloak.conf.j2) and swarm config
    (the extension JAR) are files of <dir> instead of objects the converge made
    first, and whose server port is published on the host for dashboard-sync;
  - realm/: templates/realm-vps.yaml.j2 as the seed renders it (the realm
    switched on, the realm admin, the tunable settings), the dashboard-sync
    client (templates/realm-dashboard-sync.yaml.j2), and the tier roles, their
    groups and the realm's default client scopes, which tasks/realm_bootstrap.yml
    adds after its import and this file reads from it;
  - dashboard-sync.env (0600): the Keycloak settings dashboard-sync reads;
  - manifest.json: what the caller starts and imports with.

Values come from defaults/main.yml and vars/main.yml, resolved with the Jinja
filters of playbooks/filter_plugins. Needs jinja2 and PyYAML, which the
ansible-core of /opt/catena/ansible (bootstrap/roles/ansible_runtime) brings; a
host's system python has neither. keycloak-config-cli runs from the caller with
the IMPORT_* settings of tasks/_config_cli_import.yml, listed in the manifest
as config_cli_env.

Exit 0 written, 2 bad arguments, 3 a template or a value that does not render,
4 an input file that cannot be read.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import secrets
import sys
from pathlib import Path

EXIT_ARGS = 2
EXIT_TEMPLATE = 3
EXIT_INPUT = 4

ROLE = Path(__file__).resolve().parent
FILTERS = ROLE.parents[2] / "playbooks" / "filter_plugins"
FILTER_MODULES = ("image_pin", "keycloak_signin_flows", "keycloak_signin_name",
                  "catena_admin_service", "smtp_resolve")

# The host port the server answers dashboard-sync on; the compose publishes it.
HOST_PORT = 18080

STACK_FILE = "keycloak.compose.yml"
REALM_DIR = "realm"
ENV_FILE = "dashboard-sync.env"
MANIFEST_FILE = "manifest.json"
CONF_FILE = "keycloak.conf"


class Failure(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise Failure(EXIT_INPUT, f"cannot read {path}: {err}")


def read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as err:
        raise Failure(EXIT_INPUT, f"cannot read {path}: {err}")


def read_secret(path: Path) -> str:
    value = read_text(path).strip()
    if not value:
        raise Failure(EXIT_INPUT, f"{path} is empty")
    return value


def write(path: Path, text: str, mode: int) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
    except OSError as err:
        raise Failure(EXIT_TEMPLATE, f"cannot write {path}: {err}")


class Renderer:
    """The role's templates and values, rendered the way Ansible renders them:
    a value of defaults/main.yml or vars/main.yml is resolved when a template
    names it, and a name the role does not declare is left to the template's
    own `default`."""

    def __init__(self, given: dict):
        try:
            import jinja2
            import jinja2.meta
            import yaml
        except ImportError as err:
            raise Failure(EXIT_TEMPLATE, "needs jinja2 and PyYAML (the python of "
                          f"/opt/catena/ansible has both): {err}")
        self.jinja2, self.yaml = jinja2, yaml
        self.env = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True,
                                      keep_trailing_newline=True)
        self.env.filters["bool"] = lambda v: v if isinstance(v, bool) else (
            str(v).strip().lower() in ("1", "true", "yes", "on"))
        self.env.filters["to_json"] = json.dumps
        self.env.filters["combine"] = lambda base, extra: {**base, **extra}
        sys.path.insert(0, str(FILTERS))
        for name in FILTER_MODULES:
            try:
                module = __import__(name)
            except ImportError as err:
                raise Failure(EXIT_INPUT, f"cannot load the filter plugin {name}: {err}")
            self.env.filters.update(module.FilterModule().filters())
        self.given = dict(given)
        self.declared = {}
        for part in ("defaults", "vars"):
            self.declared.update(self.load_yaml(ROLE / part / "main.yml"))
        self.resolved = {}

    def load_yaml(self, path: Path):
        try:
            return self.yaml.safe_load(read_text(path))
        except self.yaml.YAMLError as err:
            raise Failure(EXIT_TEMPLATE, f"{path} is not YAML: {err}")

    def value(self, name: str):
        if name in self.given:
            return self.given[name]
        if name not in self.resolved:
            raw = self.declared[name]
            self.resolved[name] = self.native(self.expand(raw)) if isinstance(raw, str) and "{{" in raw else raw
        return self.resolved[name]

    @staticmethod
    def native(text: str):
        """A value that renders as a mapping or a list is one, as Ansible reads it."""
        if text.lstrip().startswith(("{", "[")):
            try:
                return ast.literal_eval(text)
            except (ValueError, SyntaxError):
                pass
        return text

    def context(self, source: str, extra: dict) -> dict:
        names = self.jinja2.meta.find_undeclared_variables(self.env.parse(source))
        ctx = {n: self.value(n) for n in names
               if n not in extra and (n in self.given or n in self.declared)}
        return {**ctx, **extra}

    def expand(self, source: str, **extra):
        try:
            return self.env.from_string(source).render(self.context(source, extra))
        except self.jinja2.TemplateError as err:
            raise Failure(EXIT_TEMPLATE, f"{err}")

    def template(self, name: str, **extra) -> str:
        return self.expand(read_text(ROLE / "templates" / name), **extra)

    def task(self, path: str, fragment: str) -> dict:
        for task in self.load_yaml(ROLE / "tasks" / path):
            if isinstance(task, dict) and fragment in str(task.get("name", "")):
                return task
        raise Failure(EXIT_TEMPLATE, f"tasks/{path} has no task named like {fragment!r}")


def tier_roles_file(r: Renderer) -> dict:
    """What tasks/realm_bootstrap.yml adds after its import: each tier role, held
    through its group, and the realm's default client scopes."""
    tiers = r.task("realm_bootstrap.yml", "each tier group holds its tier role")["loop"]
    scopes = r.task("realm_bootstrap.yml", "the default client scopes hold")["vars"]["_keycloak_needed_scopes"]
    return {
        "realm": r.value("keycloak_realm"),
        "roles": {"realm": [{"name": t["role"], "description": t["description"]} for t in tiers]},
        "groups": [{"name": t["group"], "path": "/" + t["group"], "realmRoles": [t["role"]]} for t in tiers],
        "defaultDefaultClientScopes": list(scopes),
    }


def config_cli_env(r: Renderer) -> list[str]:
    """The IMPORT_* settings the role's import passes keycloak-config-cli, but
    the file locations, which the caller names."""
    argv = r.task("_config_cli_import.yml", "keycloak-config-cli import")["ansible.builtin.command"]["argv"]
    return [a for prev, a in zip(argv, argv[1:])
            if prev == "-e" and a.startswith("IMPORT_") and not a.startswith("IMPORT_FILES_LOCATIONS=")]


def render(args: argparse.Namespace) -> None:
    out = Path(args.out).resolve()
    jar = Path(args.jar).resolve()
    db_password = read_secret(Path(args.db_password_file))
    admin_password = read_secret(Path(args.admin_password_file))
    jar_bytes = read_bytes(jar)
    domain = args.domain
    admin_email = f"admin@{domain}"
    sync_secret = secrets.token_urlsafe(24)

    r = Renderer({
        "cloudflare_zone": domain, "admin_email": admin_email, "admin_password": admin_password,
        "keycloak_db_host": args.db_host, "keycloak_db_name": args.db_name, "keycloak_db_user": args.db_user,
        "keycloak_db_password": db_password, "dashboard_sync_client_secret": sync_secret,
        "catena_secondary_zones": [], "catena_public_surface_deferred": False,
        "ansible_managed": "Rendered for a throwaway Keycloak",
    })
    if len(jar_bytes) >= r.value("keycloak_providers_jar_max_bytes"):
        raise Failure(EXIT_INPUT, f"{jar} is not a plausible {r.value('keycloak_providers_jar')}: "
                      f"{len(jar_bytes)} bytes")

    signin = r.env.filters["keycloak_signin_flows"](0)
    realm_name = r.value("keycloak_realm")
    realm_files = {
        "10-realm.yaml": r.template("realm-vps.yaml.j2", realm_seed=True, realm_create=True,
                                    keycloak_smtp_write=False, keycloak_signin=signin),
        "20-dashboard-sync.yaml": r.template("realm-dashboard-sync.yaml.j2"),
        "30-tier-roles.yaml": r.yaml.safe_dump(tier_roles_file(r), sort_keys=False),
    }

    conf = r.template("keycloak.conf.j2")
    secret = r.env.filters["swarm_secret_entries"](
        [{"base": r.value("keycloak_config_secret_base"), "target": r.value("keycloak_config_target"),
          "value": conf}])
    jar_config = f"{r.value('keycloak_providers_config_base')}-{hashlib.sha256(jar_bytes).hexdigest()[:8]}"
    compose = r.yaml.safe_load(r.template("keycloak.compose.yml.j2", _keycloak_secrets=secret,
                                          _keycloak_providers_config=jar_config))
    compose["secrets"] = {secret[0]["name"]: {"file": str(out / CONF_FILE)}}
    compose["configs"] = {jar_config: {"file": str(jar)}}
    compose["services"][r.value("keycloak_server_service")]["ports"] = [
        {"target": r.value("keycloak_internal_port"), "published": HOST_PORT, "protocol": "tcp", "mode": "host"}]

    api = f"http://127.0.0.1:{HOST_PORT}"
    sync_env = {
        "KEYCLOAK_REALM": realm_name,
        "KEYCLOAK_TOKEN_URL": f"{api}/realms/{realm_name}/protocol/openid-connect/token",
        "KEYCLOAK_CLIENTS_API": f"{api}/admin/realms/{realm_name}/clients",
        "DASHBOARD_SYNC_CLIENT_ID": "dashboard-sync",
        "DASHBOARD_SYNC_CLIENT_SECRET": sync_secret,
    }
    manifest = {
        "stack": r.value("keycloak_compose_name"),
        "service": r.value("keycloak_server_service"),
        "server_alias": r.value("keycloak_server_alias"),
        "internal_port": r.value("keycloak_internal_port"),
        "realm": realm_name,
        "admin_user": admin_email,
        "config_cli_image": r.value("keycloak_config_cli_image"),
        "realm_dir": REALM_DIR,
        "compose_file": STACK_FILE,
        "signin_flows": {tier: signin["aliases"][tier] for tier in ("admin", "staff")},
        "dashboard_sync_env": ENV_FILE,
        "config_cli_env": config_cli_env(r),
    }

    (out / REALM_DIR).mkdir(parents=True, exist_ok=True)
    os.chmod(out / REALM_DIR, 0o755)
    for name, text in realm_files.items():
        write(out / REALM_DIR / name, text, 0o644)
    write(out / CONF_FILE, conf, 0o600)
    write(out / STACK_FILE, r.yaml.safe_dump(compose, sort_keys=False), 0o644)
    write(out / ENV_FILE, "".join(f"{k}={v}\n" for k, v in sync_env.items()), 0o600)
    write(out / MANIFEST_FILE, json.dumps(manifest, indent=2) + "\n", 0o644)


def parse(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Render a throwaway Keycloak and its realm.")
    for flag in ("domain", "out", "db-host", "db-name", "db-user", "db-password-file",
                 "admin-password-file", "jar"):
        p.add_argument("--" + flag, required=True)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse(sys.argv[1:] if argv is None else argv)
    try:
        render(args)
    except Failure as err:
        print(f"render_throwaway_realm: {err}", file=sys.stderr)
        return err.code
    return 0


if __name__ == "__main__":
    sys.exit(main())
