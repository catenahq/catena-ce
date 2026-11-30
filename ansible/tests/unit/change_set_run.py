"""A converged host for the ledger tests: a tree, a store, a fake machine and the
records of a run, committed.

`Host` writes the pending file a run of the catena_ledger callback would leave,
commits it, and plans against the ledger that results.
"""
from __future__ import annotations

import json
from pathlib import Path

import yaml

from change_set_tree import Machine, copy_tree, write_store
import change_set

IMAGE = "ghcr.io/catenahq/catena-admin:v1"
PROBE = ("probe", "realm")


def file_state(sha: str, mode: str = "0644") -> dict:
    return {"type": "file", "mode": mode, "owner": "root", "group": "root", "sha256": sha}


def records() -> list[dict]:
    """What the run wrote: files, a systemd unit, one swarm service and a stack."""
    return [
        {"role": "swarm", "tags": ["swarm"], "kind": "file", "path": "/etc/catena/swarm.conf"},
        {"role": "swarm", "tags": ["swarm"], "kind": "service", "name": "catena-swarm-svc"},
        {"role": "traefik", "tags": ["traefik"], "kind": "stack", "stack": "catena-edge"},
        {"role": "cloudflare_tunnel", "tags": ["cloudflare_tunnel"], "kind": "unit",
         "name": "cloudflared.service"},
        {"role": "keycloak", "tags": ["keycloak_realm"], "kind": "file",
         "path": "/var/lib/catena/keycloak-flows.json"},
        {"role": "keycloak", "tags": ["keycloak_compose"], "kind": "file",
         "path": "/etc/catena/keycloak.conf"},
        {"role": "infrastructure", "tags": ["infrastructure"], "kind": "file",
         "path": "/etc/catena/shared.env"},
        {"role": "backup", "tags": ["backup"], "kind": "file", "path": "/etc/catena/shared.env"},
    ]


class Host:
    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.root = copy_tree(tmp_path / "stage")
        self._declare_probe()
        self.store = write_store(tmp_path / "config.json")
        self.ledger = tmp_path / "var" / "converge" / "ledger.json"
        self.pending = tmp_path / "pending.json"
        self.machine = Machine()
        m = self.machine
        m.fs = {"/etc/catena/swarm.conf": file_state("s1"),
                "/var/lib/catena/keycloak-flows.json": file_state("f1"),
                "/etc/catena/keycloak.conf": file_state("k1"),
                "/etc/catena/shared.env": file_state("e1", "0600")}
        m.systemd = {"cloudflared.service": {"enabled": "enabled", "active": "active"}}
        m.specs = {"catena-swarm-svc": {"image": "swarm:1"}, "catena-traefik": {"image": "t:1"},
                   "catena-web": {"image": "w:1"},
                   "catena-admin": {"image": "admin:1"}}
        m.stacks = {"catena-edge": ["catena-traefik", "catena-web"]}
        m.probes = {PROBE: (0, "stamp-1")}

    def _declare_probe(self) -> None:
        path = self.root / "ansible" / "reconcile" / "roles" / "keycloak" / "change_set.yml"
        doc = yaml.safe_load(path.read_text())
        doc["units"]["keycloak_realm"]["probes"] = [{"name": "realm", "argv": list(PROBE)}]
        path.write_text(yaml.safe_dump(doc))

    def write_pending(self, recs: list[dict] | None = None, ok: bool = True) -> None:
        self.pending.write_text(json.dumps(
            {"version": 1, "ok": ok, "records": records() if recs is None else recs}))

    def commit(self, ran: list[str] | None = None, recs: list[dict] | None = None,
               ok: bool = True, skip_tags: list[str] | None = None) -> dict:
        self.write_pending(recs, ok)
        return change_set.commit(self.root, self.store, self.ledger, self.pending, ran, IMAGE,
                                 self.machine.env, skip_tags)

    def plan(self, **kw) -> dict:
        return change_set.plan(self.root, self.store, self.ledger, IMAGE, env=self.machine.env, **kw)

    def recorded(self) -> dict:
        return json.loads(self.ledger.read_text())
