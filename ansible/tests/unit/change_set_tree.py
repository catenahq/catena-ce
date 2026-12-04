"""A copy of the shipped tree, a store and a fake machine for the change set tests.

The tests change one file or one store value of the copy and compare what
helpers/change_set.py computes before and after.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ANSIBLE = Path(__file__).resolve().parents[2]
if str(ANSIBLE / "helpers") not in sys.path:
    sys.path.insert(0, str(ANSIBLE / "helpers"))

import change_set  # noqa: E402

SHIPPED_DIRS = ("playbooks", "helpers", "scripts", "reconcile", "bootstrap")
MACHINE_ID = "0123456789abcdef"
STORE = {"secrets": {"admin_password": "a" * 20, "keycloak_db_password": "k" * 24},
         "config": {"SMTP_HOST": "mail.example.com", "CLOUDFLARE_ZONE": "example.com"}}


def copy_tree(dest: Path) -> Path:
    """The tree root: ansible/ with what a staged tree carries, and its record."""
    skip = shutil.ignore_patterns("__pycache__", "*.pyc")
    for name in SHIPPED_DIRS:
        shutil.copytree(ANSIBLE / name, dest / "ansible" / name, ignore=skip)
    shutil.copy(ANSIBLE / "ansible.cfg", dest / "ansible" / "ansible.cfg")
    (dest / "VENDOR.json").write_text(json.dumps({"describe": "v1", "tree_sha256": "t1"}))
    return dest


class Machine:
    """change_set.Env over a fake host: every query answers `x` unless told."""

    def __init__(self, environ: dict | None = None):
        self.answers: dict[tuple, str] = {}
        self.failing: set[tuple] = set()
        self.environ = {"CATENA_ADMIN_IMAGE": "ghcr.io/catenahq/catena-admin:v1"} | (environ or {})
        self.fs: dict[str, dict | None] = {}          # path -> what stat_file returns
        self.systemd: dict[str, dict] = {}            # unit -> UnitFileState/ActiveState/Type
        self.specs: dict[str, dict] = {}              # swarm service -> its .Spec
        self.stacks: dict[str, list[str]] = {}        # stack -> its services
        self.probes: dict[tuple, tuple[int, str]] = {}
        self.docker_down = False
        # What docker writes for a service it does not have; {n} is its name.
        self.no_such_service = "Status: Error: No such service: {n}, Code: 1\n"

    def run(self, argv):
        if tuple(argv) in self.failing:
            raise change_set.ChangeSetError(f"{argv[0]} failed")
        return self.answers.get(tuple(argv), "x")

    def exec(self, argv):
        argv = list(argv)
        if tuple(argv) in self.probes:
            rc, out = self.probes[tuple(argv)]
            return rc, out, "" if rc == 0 else "probe failed"
        if argv[:2] == ["systemctl", "show"]:
            blocks = []
            for name in argv[4:]:
                state = self.systemd.get(name)
                blocks.append("\n".join([
                    f"Id={name}", f"LoadState={'loaded' if state else 'not-found'}",
                    f"UnitFileState={(state or {}).get('enabled', '')}",
                    f"ActiveState={(state or {}).get('active', 'inactive')}",
                    f"Type={(state or {}).get('type', 'simple')}"]))
            return 0, "\n\n".join(blocks) + "\n", ""
        if argv[:3] == ["docker", "service", "inspect"]:
            if self.docker_down:
                return 1, "", "Cannot connect to the Docker daemon"
            names = argv[5:]
            out = "".join(f"{n}\t{json.dumps(self.specs[n])}\n" for n in names if n in self.specs)
            missing = [n for n in names if n not in self.specs]
            err = "".join(self.no_such_service.format(n=n) for n in missing)
            return (1 if missing else 0), out, err
        if argv[:3] == ["docker", "stack", "services"]:
            return 0, "".join(f"{n}\n" for n in self.stacks.get(argv[3], [])), ""
        if argv[:2] == ["docker", "info"]:
            return 0, "node-1\n", ""
        return 0, self.answers.get(tuple(argv), "x"), ""

    def read(self, path):
        return {"/etc/machine-id": MACHINE_ID + "\n", "/proc/meminfo": "MemTotal: 8000000 kB\n",
                "/etc/os-release": 'VERSION_ID="13"\n'}.get(path)

    @property
    def env(self) -> change_set.Env:
        return change_set.Env(run=self.run, exec=self.exec, stat_file=self.fs.get,
                              environ=self.environ, read=self.read, collections="/nonexistent",
                              now=lambda: "2026-12-01T12:00:00Z")


def write_store(path: Path, store: dict | None = None, **changes) -> Path:
    doc = json.loads(json.dumps(STORE if store is None else store))
    for key, value in changes.items():
        block, _, name = key.partition("__")
        doc.setdefault(block, {})[name] = value
    path.write_text(json.dumps(doc))
    return path


def ledger_for(root: Path, store: Path, machine: Machine, drop: tuple = ()) -> dict:
    """The ledger a successful run of the tree against the store would leave."""
    done = change_set.compute(root, store, machine.environ["CATENA_ADMIN_IMAGE"], machine.env)
    probes = {u.name: {p["name"]: change_set.run_probe(machine.env, p["argv"]) for p in u.probes}
              for u in change_set.load_units(root / "ansible")}
    return {"version": change_set.LEDGER_VERSION, "host": {"machine_id": MACHINE_ID},
            "tree_sha256": "t1",
            "units": {u: {"inputs": v["inputs"], "parts": v["parts"]}
                      | ({"owned": {"probes": probes[u]}} if probes.get(u) else {})
                      for u, v in done.items() if u not in drop}}
