#!/usr/bin/env python3
"""Choose the units of a configuration run: the change set.

A unit is a role of playbooks/reconcile.yml, or one of the parts a role's
change_set.yml splits it into (keycloak is two). `plan` hashes what each unit
reads and compares the hash with the one the ledger recorded at the unit's last
successful run; a unit whose hash differs or has no record is selected. The
output names the ansible tags that run those units and nothing else.

What a unit's hash covers, as named parts (the ledger keeps each part's digest
so a reason can name what moved, never a value):

  files:shared        every file of playbooks/, helpers/, scripts/, ansible.cfg
  files:role/<dir>    every file of the unit's role dir and of each role dir its
                      text points at (`roles/<dir>/`, `../<dir>/`)
  value:<name>        the store value of each name the unit's text reads: a
                      config variable, a secret, catena_image_pins or an
                      environment variable. The names are found by a token scan
                      of the unit's files, closed over the variables group_vars
                      and the role defaults define; a token ending in `_`
                      selects every name with that prefix. A role's
                      change_set.yml `dynamic` and `reads` name what a dynamic
                      lookup reaches.
  store:<block>       a whole store block the role's change_set.yml declares
                      (an engine that reads the store itself)
  runtime             ansible-playbook's version and the installed collections
  host                hostname, machine-id, address, memory, OS and docker
                      version, for a unit whose text names an `ansible_` fact
  query:<name>        the output of an argv the role's change_set.yml declares

The whole tree runs (`full`, no tags) when asked, with no ledger, or with a
ledger for another machine. Anything above that cannot be computed fails the
plan (exit 1): a failed query is unknown, never unchanged, and the caller runs
the whole tree. The store and the secrets are only read.

The ledger (0600, in a 0700 directory) is JSON: {"version": 1, "host":
{"machine_id": ..., "swarm_node_id": ...}, "tree_sha256": ..., "units":
{<unit>: {"inputs": <hash>, "parts": {<part>: <digest>}, "owned": {"files":
{<path>: {sha256, mode, owner, group} or null}, "units": {<name>: {enabled,
active}}, "services": {<name>: <digest of .Spec>}, "stacks": {<stack>:
[<service>]}, "probes": {<name>: <digest of stdout> or null}}}}}.

`plan` also reads what each unit owns and selects a unit whose file, systemd
unit, swarm service or probe reads differently from its record (a path two
units record selects them all), and lists the stacks whose services are all as
recorded (`unchanged_stacks`). `commit` writes the record after a run that
ended ok: the playbooks/callback_plugins/catena_ledger.py callback, enabled by
CATENA_LEDGER_PENDING naming a file, saves what each role's tasks wrote
(copy, template, file, lineinfile, blockinfile and get_url destinations,
systemd units, `docker stack deploy`, `docker service create|update` and
`catena-tier1 apply` services), and `commit` reads their state then. A failed
run commits nothing, so every unit it ran is selected again.

change_set.yml, at a role's root (all keys optional):

  units:  {<unit>: {tags: [...], files: [globs of the role dir only this unit
          hashes; a file no unit claims is every unit's], with: [units run
          together], tail: [tags], reads: [names], probes: [{name: ...,
          argv: [...]}] (the output is owned state)}}
  with, tail, reads   as in a unit, for every unit of the role
  queries:            [{name: ..., argv: [...]}]   (output is an input)
  store_blocks:      [names of store blocks]
  dynamic:            {<file>: <variable whose literals name what the file looks up>}

Usage:
  change_set.py plan --root <tree> --store <config.json> [--ledger <file>]
                     [--image <ref>] [--full]
  change_set.py commit --root <tree> --store <config.json> --ledger <file>
                       --pending <file> [--units a,b] [--image <ref>]
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import importlib.util
import json
import grp
import os
import pwd
import re
import socket
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import tree_hash  # noqa: E402

LEDGER_VERSION = 1
SHARED_DIRS = ("playbooks", "helpers", "scripts")
SHARED_FILES = ("ansible.cfg",)
ROLE_ROOTS = ("reconcile/roles", "bootstrap/roles")
DECLARATION = "change_set.yml"
COLLECTIONS = "/opt/catena/ansible/collections"
TEXT_SUFFIXES = (".yml", ".yaml", ".j2", ".sh", ".py")
MAX_TEXT_BYTES = 1 << 20

# The environment the tree looks up that names every run rather than a setting.
NOT_AN_INPUT_ENV = frozenset({"CATENA_INFRA_RUN"})

# The tags the end of reconcile.yml and its first task carry, and when a run
# adds them: with any unit, with a changed tree, or on a full run only.
TAIL_WITH_ANY_UNIT = ("stamp_version", "public_ports", "version_check", "release_manifest")
TAIL_WITH_NEW_TREE = ("prune",)
TAIL_FULL_ONLY = ("bootstrap_drift",)

TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
ENV_LOOKUP = re.compile(r"""lookup\(\s*['"](?:ansible\.builtin\.)?env['"]\s*,\s*['"]([A-Z][A-Z0-9_]*)['"]""")
ROLE_REF = re.compile(r"(?:roles/|\.\./)([A-Za-z0-9_-]+)/")
INCLUDE_ROLE = re.compile(
    r"""(?:include|import)_role:\s*(?:\{\s*)?(?:\n\s*)?name:\s*['"]?([A-Za-z0-9_-]+)""")
TASKS_REF = re.compile(r"tasks/([A-Za-z0-9_.-]+\.yml)")
HOST_FACT = re.compile(r"\bansible_(?!playbook_python\b|version\b|managed\b|check_mode\b|diff_mode\b)[a-z_]+")
VARS_LOOKUP = re.compile(r"""lookup\(\s*['"](?:ansible\.builtin\.)?vars['"]\s*,\s*([^,)]*)""")


class ChangeSetError(Exception):
    """Something the plan needs could not be read: the caller runs everything."""


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- the machine the plan reads ----------------------------------------------

def _run(argv: list[str]) -> str:
    done = subprocess.run(argv, capture_output=True, text=True, timeout=120, check=False)
    if done.returncode != 0:
        raise ChangeSetError(f"{' '.join(argv)} exited {done.returncode}")
    return done.stdout


def _exec(argv: list[str]) -> tuple[int, str, str]:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)
    return done.returncode, done.stdout, done.stderr


def _stat_file(path: str) -> dict | None:
    """What a path holds now: None when absent, else its type, mode, owner, group
    and, for a file, the sha256 of its bytes."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    try:
        owner = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        owner = str(st.st_uid)
    try:
        group = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        group = str(st.st_gid)
    kind = "file" if stat.S_ISREG(st.st_mode) else "dir" if stat.S_ISDIR(st.st_mode) else "other"
    out = {"type": kind, "mode": f"{stat.S_IMODE(st.st_mode):04o}", "owner": owner, "group": group}
    if kind == "file":
        out["sha256"] = _sha256(Path(path))
    return out


@dataclass
class Env:
    """What a plan reads outside the tree, replaceable in tests."""
    run: Callable[[list[str]], str] = _run
    exec: Callable[[list[str]], tuple[int, str, str]] = _exec
    stat_file: Callable[[str], dict | None] = _stat_file
    environ: dict = field(default_factory=lambda: dict(os.environ))
    collections: str = COLLECTIONS
    read: Callable[[str], str | None] = lambda path: (
        Path(path).read_text() if Path(path).is_file() else None)

    def fingerprint(self) -> dict:
        meminfo = self.read("/proc/meminfo") or ""
        total = next((ln.split()[1] for ln in meminfo.splitlines()
                      if ln.startswith("MemTotal:")), "")
        os_release = dict(ln.split("=", 1) for ln in (self.read("/etc/os-release") or "").splitlines()
                          if "=" in ln)
        return {"hostname": socket.gethostname(),
                "machine_id": (self.read("/etc/machine-id") or "").strip(),
                "memory_kb": total,
                "os_version": os_release.get("VERSION_ID", "").strip('"'),
                "address": self.run(["hostname", "-I"]).split()[:1],
                "docker": self.run(["docker", "version", "--format", "{{.Server.Version}}"]).strip()}

    def runtime(self) -> dict:
        playbook = Path(sys.executable).parent / "ansible-playbook"
        argv = [str(playbook) if playbook.exists() else "ansible-playbook", "--version"]
        manifests = sorted(Path(self.collections).glob("**/MANIFEST.json"))
        return {"ansible": self.run(argv),
                "collections": {str(p.relative_to(self.collections)): _sha256(p) for p in manifests}}


# --- the tree ----------------------------------------------------------------

@dataclass
class Unit:
    name: str
    role: str
    dir: Path
    tags: list[str]
    claimed: list[str] = field(default_factory=list)      # globs only this unit hashes
    other_claims: list[str] = field(default_factory=list)  # globs only a sibling hashes
    with_: list[str] = field(default_factory=list)
    tail: list[str] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)
    queries: list[dict] = field(default_factory=list)
    probes: list[dict] = field(default_factory=list)
    store_blocks: list[str] = field(default_factory=list)
    dynamic: dict = field(default_factory=dict)


def _yaml(path: Path):
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ChangeSetError(f"cannot read {path}: {exc}") from exc


def role_dirs(ansible: Path) -> dict[str, Path]:
    return {d.name: d for base in ROLE_ROOTS if (ansible / base).is_dir()
            for d in sorted((ansible / base).iterdir()) if d.is_dir()}


def load_units(ansible: Path) -> list[Unit]:
    """The units of reconcile.yml, in its order."""
    dirs = role_dirs(ansible)
    play = _yaml(ansible / "playbooks" / "reconcile.yml")[0]
    units: list[Unit] = []
    for entry in play.get("roles") or []:
        role, tags = entry["role"], list(entry.get("tags") or [])
        if role not in dirs or not tags:
            raise ChangeSetError(f"reconcile.yml role {role} has no directory or no tag")
        decl_path = dirs[role] / DECLARATION
        decl = (_yaml(decl_path) or {}) if decl_path.is_file() else {}
        shared = {"with_": list(decl.get("with") or []), "tail": list(decl.get("tail") or []),
                  "reads": list(decl.get("reads") or []), "queries": list(decl.get("queries") or []),
                  "store_blocks": list(decl.get("store_blocks") or []),
                  "dynamic": dict(decl.get("dynamic") or {})}
        declared = decl.get("units") or {tags[0]: {"tags": tags}}
        claims = {n: list(u.get("files") or []) for n, u in declared.items()}
        for name, spec in declared.items():
            units.append(Unit(
                name=name, role=role, dir=dirs[role], tags=list(spec.get("tags") or tags),
                claimed=claims[name],
                other_claims=[g for n, c in claims.items() if n != name for g in c],
                with_=shared["with_"] + list(spec.get("with") or []),
                tail=shared["tail"] + list(spec.get("tail") or []),
                reads=shared["reads"] + list(spec.get("reads") or []),
                queries=shared["queries"], probes=list(spec.get("probes") or []), store_blocks=shared["store_blocks"],
                dynamic=shared["dynamic"]))
    names = {u.name for u in units}
    for u in units:
        missing = [w for w in u.with_ if w not in names]
        if missing:
            raise ChangeSetError(f"{u.name} runs with unknown units {missing}")
    return units


def _files(base: Path) -> list[Path]:
    if base.is_file():
        return [base]
    out = []
    for dirpath, _, names in os.walk(base):
        out += [Path(dirpath) / n for n in names]
    return sorted(out)


def _relative(ansible: Path, path: Path) -> str:
    return path.relative_to(ansible.parent).as_posix()


class Tree:
    """The staged tree: file hashes and token sets, each computed once."""

    def __init__(self, root: Path):
        self.root = root
        self.ansible = root / "ansible"
        self.units = load_units(self.ansible)
        self.roles = role_dirs(self.ansible)
        self._sha: dict[Path, str] = {}
        self._tokens: dict[Path, frozenset] = {}
        self._text: dict[Path, str] = {}
        self.defs = self._definitions()

    def sha(self, path: Path) -> str:
        if path not in self._sha:
            self._sha[path] = _sha256(path)
        return self._sha[path]

    def files(self, base: Path) -> list[Path]:
        return [p for p in _files(base) if not tree_hash.not_hashed(_relative(self.ansible, p))]

    def text(self, path: Path) -> str:
        if path not in self._text:
            ok = (path.suffix in TEXT_SUFFIXES and path.stat().st_size <= MAX_TEXT_BYTES)
            self._text[path] = path.read_text(errors="ignore") if ok else ""
        return self._text[path]

    def tokens(self, path: Path) -> frozenset:
        if path not in self._tokens:
            self._tokens[path] = frozenset(TOKEN.findall(self.text(path)))
        return self._tokens[path]

    def _definitions(self) -> dict[str, frozenset]:
        """Each variable group_vars/all and a role's defaults and vars define,
        with the tokens of its value."""
        defs: dict[str, set] = {}
        sources = [self.ansible / "playbooks" / "group_vars" / "all"]
        sources += [d / sub for d in self.roles.values() for sub in ("defaults", "vars")]
        for source in sources:
            for path in _files(source):
                if path.suffix not in (".yml", ".yaml"):
                    continue
                doc = _yaml(path)
                if isinstance(doc, dict):
                    for key, value in doc.items():
                        defs.setdefault(str(key), set()).update(
                            TOKEN.findall(json.dumps(value, default=str)))
        return {k: frozenset(v) for k, v in defs.items()}

    # -- what a unit's text is ------------------------------------------------

    def unit_files(self, unit: Unit) -> list[Path]:
        """The files of the unit's own role dir that it hashes."""
        out = []
        for path in self.files(unit.dir):
            rel = path.relative_to(unit.dir).as_posix()
            if any(fnmatch.fnmatch(rel, g) for g in unit.claimed) or not any(
                    fnmatch.fnmatch(rel, g) for g in unit.other_claims):
                out.append(path)
        return out

    def included_roles(self, unit: Unit) -> list[str]:
        """The other role dirs the unit's text points at, found the way the
        tokens are, to a fixed point."""
        found: list[str] = []
        todo = [unit.dir]
        while todo:
            base = todo.pop()
            for path in (self.unit_files(unit) if base == unit.dir else self.files(base)):
                text = "\n".join(line for line in self.text(path).splitlines()
                                 if not line.lstrip().startswith("#"))
                for name in ROLE_REF.findall(text) + INCLUDE_ROLE.findall(text):
                    if name in self.roles and name != unit.dir.name and name not in found:
                        found.append(name)
                        todo.append(self.roles[name])
        return sorted(found)

    def shared_files(self) -> list[Path]:
        out = [p for d in SHARED_DIRS for p in self.files(self.ansible / d)]
        return out + [self.ansible / f for f in SHARED_FILES if (self.ansible / f).is_file()]

    def unit_texts(self, unit: Unit, included: list[str]) -> list[Path]:
        paths = list(self.unit_files(unit))
        for name in included:
            paths += [p for p in self.files(self.roles[name])]
        # The shared task files the unit's text includes by name.
        seen: set[Path] = set()
        todo = list(paths)
        while todo:
            path = todo.pop()
            for name in TASKS_REF.findall(self.text(path)):
                shared = self.ansible / "playbooks" / "tasks" / name
                if shared.is_file() and shared not in seen:
                    seen.add(shared)
                    paths.append(shared)
                    todo.append(shared)
        return paths

    def env_names(self) -> set[str]:
        names: set[str] = set()
        for path in self.shared_files() + [p for d in self.roles.values() for p in self.files(d)]:
            names.update(ENV_LOOKUP.findall(self.text(path)))
        return names - NOT_AN_INPUT_ENV


# --- the store ---------------------------------------------------------------

def load_onbox_config(ansible: Path):
    """The tree's own onbox_config, imported (never run: its commands write the
    store), against the knob registry the tree ships."""
    old = os.environ.get("CATENA_KNOBS")
    os.environ["CATENA_KNOBS"] = str(ansible / "helpers" / "knobs.yml")
    try:
        spec = importlib.util.spec_from_file_location(
            "catena_tree_onbox_config", ansible / "helpers" / "onbox_config.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        if old is None:
            os.environ.pop("CATENA_KNOBS", None)
        else:
            os.environ["CATENA_KNOBS"] = old


@dataclass
class Store:
    """The values a unit can read, by the name its text reads them under."""
    values: dict[str, object]
    blocks: dict[str, object]
    names: frozenset

    @classmethod
    def read(cls, onbox, path: Path, image: str, environ: dict, env_names: set[str]) -> "Store":
        try:
            raw = json.loads(path.read_text()) if path.exists() else {}
            store = onbox.load(path)
            pins = onbox.image_pins(path)
        except (OSError, ValueError) as exc:
            raise ChangeSetError(f"cannot read the store {path}: {exc}") from exc
        values: dict[str, object] = dict(store["secrets"])
        values.update(onbox.settings_config_vars(store["config"]))
        values["catena_image_pins"] = pins
        known = set(onbox.secret_names()) | set(onbox.SETTINGS_CONFIG.values()) | {"catena_image_pins"}
        known |= set(values)
        for name in env_names:
            known.add(name)
            value = image if (name == "CATENA_ADMIN_IMAGE" and image) else environ.get(name)
            if value is not None:
                values[name] = value
        return cls(values, raw if isinstance(raw, dict) else {}, frozenset(known))


# --- the inputs of one unit ----------------------------------------------------

def reads_of(tree: Tree, unit: Unit, texts: list[Path], names: frozenset) -> set[str]:
    """The published names the unit reads: its tokens, closed over the
    definitions, intersected with the names the store publishes."""
    seen: set[str] = set()
    todo = set(unit.reads) | set(unit.dynamic.values())
    for path in texts:
        todo |= tree.tokens(path)
    while todo:
        token = todo.pop()
        if token in seen:
            continue
        seen.add(token)
        todo |= tree.defs.get(token, frozenset()) - seen
    prefixes = [t for t in seen if t.endswith("_") and len(t) > 3]
    return {n for n in names if n in seen or any(n.startswith(p) for p in prefixes)}


def unit_parts(tree: Tree, unit: Unit, store: Store, env: Env, memo: dict) -> dict[str, str]:
    """name -> digest for every part of the unit's inputs."""
    parts: dict[str, str] = {}
    if "shared" not in memo:
        memo["shared"] = digest([(p.relative_to(tree.ansible).as_posix(), tree.sha(p))
                                 for p in tree.shared_files()])
        memo["runtime"] = digest(env.runtime())
    parts["files:shared"] = memo["shared"]
    parts["runtime"] = memo["runtime"]
    included = tree.included_roles(unit)
    own = [(p.relative_to(tree.ansible).as_posix(), tree.sha(p)) for p in tree.unit_files(unit)]
    parts[f"files:role/{unit.dir.name}"] = digest(own)
    for name in included:
        parts[f"files:role/{name}"] = digest([
            (p.relative_to(tree.ansible).as_posix(), tree.sha(p)) for p in tree.files(tree.roles[name])])
    texts = tree.unit_texts(unit, included)
    for name in sorted(reads_of(tree, unit, texts, store.names)):
        parts[f"value:{name}"] = digest(store.values.get(name, "<absent>"))
    for block in unit.store_blocks:
        parts[f"store:{block}"] = digest(store.blocks.get(block, "<absent>"))
    if any(HOST_FACT.search(tree.text(p)) for p in texts):
        if "host" not in memo:
            memo["host"] = digest(env.fingerprint())
        parts["host"] = memo["host"]
    for query in unit.queries:
        parts[f"query:{query['name']}"] = digest(env.run(list(query["argv"])))
    return parts


def unit_inputs(parts: dict[str, str]) -> str:
    return digest(sorted(parts.items()))


def compute(root: Path, store_path: Path, image: str = "", env: Env | None = None) -> dict:
    """{unit: {"inputs": hash, "parts": {...}}} for every unit of the tree."""
    env = env or Env()
    tree = Tree(root)
    onbox = load_onbox_config(tree.ansible)
    store = Store.read(onbox, store_path, image, env.environ, tree.env_names())
    memo: dict = {}
    out = {}
    for unit in tree.units:
        parts = unit_parts(tree, unit, store, env, memo)
        out[unit.name] = {"inputs": unit_inputs(parts), "parts": parts}
    return out


# --- the ledger ---------------------------------------------------------------

def read_ledger(path: Path | None, env: Env) -> tuple[dict | None, str]:
    """(ledger, "") or (None, why the whole tree runs)."""
    if path is None or not path.exists():
        return None, "no ledger: nothing was recorded by an earlier run"
    try:
        ledger = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        return None, f"the ledger cannot be read ({exc})"
    if not isinstance(ledger, dict) or ledger.get("version") != LEDGER_VERSION \
            or not isinstance(ledger.get("units"), dict):
        return None, "the ledger is not of the version this tree reads"
    recorded = (ledger.get("host") or {}).get("machine_id")
    here = (env.read("/etc/machine-id") or "").strip()
    if not recorded or recorded != here:
        return None, "the ledger was recorded on another machine"
    node, now = (ledger.get("host") or {}).get("swarm_node_id"), swarm_node_id(env)
    if node and now and node != now:
        return None, "the ledger was recorded under another swarm node"
    return ledger, ""


def swarm_node_id(env: Env) -> str:
    rc, out, _ = env.exec(["docker", "info", "--format", "{{.Swarm.NodeID}}"])
    return out.strip() if rc == 0 else ""


# --- what a unit owns: files, systemd units, swarm services, probes ------------

@dataclass
class Observation:
    """The host as the ledger's records read it. A source that did not answer is
    None, so its records are unknown rather than unchanged."""
    files: dict[str, dict | None]
    units: dict[str, dict] | None
    services: dict[str, str | None] | None


def read_units(env: Env, names: set[str]) -> dict[str, dict] | None:
    """name -> {"loaded", "enabled", "active"} from one systemctl call."""
    if not names:
        return {}
    ordered = sorted(names)
    rc, out, _ = env.exec(["systemctl", "show", "-p", "Id,LoadState,UnitFileState,ActiveState,Type",
                           *ordered])
    if rc != 0:
        return None
    found: dict[str, dict] = {}
    for block in out.strip().split("\n\n"):
        props = dict(ln.split("=", 1) for ln in block.splitlines() if "=" in ln)
        if props.get("Id"):
            found[props["Id"]] = {
                "loaded": props.get("LoadState") == "loaded",
                "enabled": props.get("UnitFileState", ""),
                "active": props.get("ActiveState") == "active" and props.get("Type") != "oneshot"}
    return {n: found.get(n, {"loaded": False, "enabled": "", "active": False}) for n in ordered}


def read_services(env: Env, names: set[str]) -> dict[str, str | None] | None:
    """name -> digest of the service's .Spec (None: absent) from one docker call."""
    if not names:
        return {}
    ordered = sorted(names)
    rc, out, err = env.exec(["docker", "service", "inspect", "--format",
                             "{{.Spec.Name}}\t{{json .Spec}}", *ordered])
    found = {}
    for line in out.splitlines():
        name, _, spec = line.partition("\t")
        if name and spec:
            found[name] = digest(json.loads(spec))
    if rc != 0 and any("No such" not in ln for ln in err.splitlines() if ln.strip()):
        return None
    return {n: found.get(n) for n in ordered}


def run_probe(env: Env, argv: list[str]) -> str | None:
    rc, out, _ = env.exec(list(argv))
    return hashlib.sha256(out.encode()).hexdigest() if rc == 0 else None


def observe(env: Env, files: set[str], units: set[str], services: set[str]) -> Observation:
    return Observation({p: env.stat_file(p) for p in sorted(files)},
                       read_units(env, units), read_services(env, services))


def _owned_names(owned: dict) -> tuple[set, set, set]:
    return (set(owned.get("files") or {}), set(owned.get("units") or {}),
            set(owned.get("services") or {}))


def _file_reason(path: str, recorded: dict | None, now: dict | None) -> str:
    if now is None:
        return f"file {path} is missing"
    if recorded is None:
        return f"file {path} appeared where none was recorded"
    return f"file {path} changed"


def owned_reasons(ledger: dict, units: list[Unit], env: Env) -> tuple[dict, list]:
    """({unit: why its owned state reads differently from the record}, the stacks
    whose every recorded service is present as recorded). A path two units
    record that differs selects them all."""
    owned = {u.name: (ledger["units"].get(u.name) or {}).get("owned") or {} for u in units}
    files: set[str] = set()
    names: set[str] = set()
    services: set[str] = set()
    for record in owned.values():
        f, n, s = _owned_names(record)
        files |= f
        names |= n
        services |= s
    now = observe(env, files, names, services)
    moved = {p for record in owned.values() for p, state in (record.get("files") or {}).items()
             if now.files[p] != state}
    reasons: dict[str, list[str]] = {}
    for unit in units:
        record, why = owned[unit.name], []
        for path, state in sorted((record.get("files") or {}).items()):
            if path in moved:
                why.append(_file_reason(path, state, now.files[path]))
        for name, state in sorted((record.get("units") or {}).items()):
            if now.units is None:
                why.append(f"unit {name} cannot be read: systemctl did not answer")
                continue
            seen = now.units[name]
            if not seen["loaded"]:
                why.append(f"unit {name} is missing")
            elif seen["enabled"] != state.get("enabled"):
                why.append(f"unit {name} is {seen['enabled'] or 'not enabled'}, not {state.get('enabled')}")
            elif state.get("active") and not seen["active"]:
                why.append(f"unit {name} is not active")
        for name, spec in sorted((record.get("services") or {}).items()):
            if now.services is None:
                why.append(f"service {name} cannot be read: docker did not answer")
            elif now.services[name] is None:
                why.append(f"service {name} is missing")
            elif now.services[name] != spec:
                why.append(f"service {name} changed")
        recorded_probes = record.get("probes") or {}
        for probe in unit.probes:
            seen_probe = run_probe(env, probe["argv"])
            if probe["name"] not in recorded_probes:
                why.append(f"probe {probe['name']} has no record")
            elif seen_probe is None or seen_probe != recorded_probes[probe["name"]]:
                why.append(f"probe {probe['name']} {'failed' if seen_probe is None else 'changed'}")
        if why:
            reasons[unit.name] = why
    stacks: dict[str, bool] = {}
    for record in owned.values():
        for stack, members in (record.get("stacks") or {}).items():
            ok = now.services is not None and all(
                now.services.get(m) is not None
                and now.services[m] == (record.get("services") or {}).get(m) for m in members)
            stacks[stack] = stacks.get(stack, True) and ok
    return reasons, sorted(s for s, ok in stacks.items() if ok)


def _closure(units: list[Unit], selected: set[str]) -> set[str]:
    by_name = {u.name: u for u in units}
    todo = list(selected)
    while todo:
        for other in by_name[todo.pop()].with_:
            if other not in selected:
                selected.add(other)
                todo.append(other)
    return selected


def plan(root: Path, store_path: Path, ledger_path: Path | None = None, image: str = "",
         full: bool = False, env: Env | None = None) -> dict:
    env = env or Env()
    tree = Tree(root)
    names = [u.name for u in tree.units]
    out = {"full": False, "units": [], "tags": [], "reasons": {}, "unchanged": [],
           "unchanged_stacks": [], "validate": []}

    def whole(why: str) -> dict:
        out.update(full=True, units=names, tags=[], validate=[],
                   reasons={"*": [why]}, unchanged=[])
        return out

    if full:
        return whole("a full run was asked for")
    ledger, why = read_ledger(ledger_path, env)
    if ledger is None:
        return whole(why)
    now = compute(root, store_path, image, env)
    reasons: dict[str, list[str]] = {}
    for name in names:
        record = (ledger["units"].get(name) or {}).get("parts")
        if not isinstance(record, dict):
            reasons[name] = ["no record of an earlier run"]
            continue
        moved = sorted(p for p in set(now[name]["parts"]) | set(record)
                       if now[name]["parts"].get(p) != record.get(p))
        if moved:
            reasons[name] = [f"input {p}" for p in moved]
    owned, stacks = owned_reasons(ledger, tree.units, env)
    for name, why in owned.items():
        reasons[name] = reasons.get(name, []) + why
    out["unchanged_stacks"] = stacks
    selected = _closure(tree.units, set(reasons))
    for name in selected - set(reasons):
        reasons[name] = ["runs with another unit"]
    ordered = [u for u in tree.units if u.name in selected]
    tree_changed = ledger.get("tree_sha256") != tree_hash.identify(root)["tree_sha256"]

    tags: list[str] = []
    for unit in ordered:
        tags += [t for t in unit.tags if t not in tags]
    if ordered:
        tail = list(TAIL_WITH_ANY_UNIT) + [t for u in ordered for t in u.tail]
        tail += TAIL_WITH_NEW_TREE if tree_changed else ()
        tags += [t for t in dict.fromkeys(tail) if t not in tags]
    out.update(units=[u.name for u in ordered], tags=tags,
               reasons={u.name: reasons[u.name] for u in ordered},
               unchanged=[n for n in names if n not in selected],
               validate=list(dict.fromkeys(
                   [u.role for u in ordered] + (["tier1_stack"] if "tier1_stack" in tags else []))))
    return out


# --- the commit -------------------------------------------------------------------

def read_pending(path: Path) -> list[dict]:
    """The records the catena_ledger callback wrote, from a run that ended ok."""
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ChangeSetError(f"no record of what the run wrote: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("ok") is not True:
        raise ChangeSetError("the run did not end ok: nothing is recorded")
    return list(doc.get("records") or [])


def unit_for(units: list[Unit], role: str, tags: list[str]) -> list[Unit]:
    """The units of a role a task belongs to: the one whose tags the task
    carries, or every unit of the role when it carries none of them."""
    mine = [u for u in units if u.role == role]
    hit = [u for u in mine if set(u.tags) & set(tags)]
    return hit if len(mine) > 1 and hit else mine


def _stack_services(env: Env, stack: str) -> list[str]:
    rc, out, err = env.exec(["docker", "stack", "services", stack, "--format", "{{.Name}}"])
    if rc != 0:
        raise ChangeSetError(f"docker stack services {stack} exited {rc}: {err.strip()}")
    return sorted(ln.strip() for ln in out.splitlines() if ln.strip())


def commit(root: Path, store_path: Path, ledger_path: Path, pending_path: Path,
           ran: list[str] | None = None, image: str = "", env: Env | None = None) -> dict:
    """Record the run in the ledger: for each unit that ran (all of them when
    `ran` is None), its input hash and parts for the store given, and the files,
    systemd units, swarm services and probes it wrote, read now. Other units'
    records stay. Nothing is written unless the pending file says the run ended ok."""
    env = env or Env()
    records = read_pending(pending_path)
    tree = Tree(root)
    names = [u.name for u in tree.units]
    if ran is not None and set(ran) - set(names):
        raise ChangeSetError(f"unknown units {sorted(set(ran) - set(names))}")
    ran_units = [u for u in tree.units if ran is None or u.name in ran]
    now = compute(root, store_path, image, env)

    wrote: dict[str, dict] = {u.name: {"files": {}, "units": set(), "services": set(), "stacks": set()}
                              for u in ran_units}
    for rec in records:
        for unit in unit_for(ran_units, rec.get("role", ""), list(rec.get("tags") or [])):
            mine = wrote[unit.name]
            kind = rec.get("kind")
            if kind == "file":
                mine["files"][rec["path"]] = None
            elif kind == "unit":
                mine["units"].add(rec["name"])
            elif kind == "service":
                mine["services"].add(rec["name"])
            elif kind == "stack":
                mine["stacks"].add(rec["stack"])
    stacks = {s: _stack_services(env, s) for m in wrote.values() for s in m["stacks"]}
    for mine in wrote.values():
        for stack in mine["stacks"]:
            mine["services"] |= set(stacks[stack])
    obs = observe(env, {p for m in wrote.values() for p in m["files"]},
                  {n for m in wrote.values() for n in m["units"]},
                  {n for m in wrote.values() for n in m["services"]})
    if obs.units is None or obs.services is None:
        raise ChangeSetError("systemd or docker did not answer: the run is not recorded")

    ledger, _ = read_ledger(ledger_path, env)
    doc = ledger or {"units": {}}
    doc["units"] = {n: v for n, v in doc["units"].items() if n in names}
    for unit in ran_units:
        mine = wrote[unit.name]
        doc["units"][unit.name] = {
            "inputs": now[unit.name]["inputs"], "parts": now[unit.name]["parts"],
            "owned": {
                "files": {p: obs.files[p] for p in sorted(mine["files"])},
                "units": {n: {"enabled": obs.units[n]["enabled"], "active": obs.units[n]["active"]}
                          for n in sorted(mine["units"])},
                "services": {n: obs.services[n] for n in sorted(mine["services"])
                             if obs.services[n] is not None},
                "stacks": {s: stacks[s] for s in sorted(mine["stacks"])},
                "probes": {p["name"]: run_probe(env, p["argv"]) for p in unit.probes}}}
    # A path two units record is recorded as this run left it under both.
    left = {p: obs.files[p] for m in wrote.values() for p in m["files"]}
    for name, entry in doc["units"].items():
        if name not in {u.name for u in ran_units}:
            for path in (entry.get("owned") or {}).get("files", {}):
                if path in left:
                    entry["owned"]["files"][path] = left[path]
    machine = (env.read("/etc/machine-id") or "").strip()
    if not machine:
        raise ChangeSetError("no machine-id: the ledger cannot name this host")
    doc.update(version=LEDGER_VERSION, tree_sha256=tree_hash.identify(root)["tree_sha256"],
               host={"machine_id": machine, "swarm_node_id": swarm_node_id(env)})
    write_ledger(ledger_path, doc)
    return {"units": [u.name for u in ran_units]}


def write_ledger(path: Path, doc: dict) -> None:
    """The ledger, atomically, in a directory only root enters."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as out:
        json.dump(doc, out, indent=1, sort_keys=True)
        out.flush()
        os.fsync(out.fileno())
    os.replace(tmp, path)


# --- the test's view of dynamic reads -------------------------------------------

def dynamic_accesses(ansible: Path) -> list[tuple[str, str]]:
    """(path relative to ansible/, expression) of every `lookup('vars', X)` in a
    role whose X is a computed name (a literal or a literal prefix such as
    `'name_' ~ x` is found by the token scan): reads the scan cannot see."""
    found = []
    for role_dir in role_dirs(ansible).values():
        for path in _files(role_dir):
            if path.suffix not in TEXT_SUFFIXES + (".yml",):
                continue
            rel = path.relative_to(ansible).as_posix()
            for line in path.read_text(errors="ignore").splitlines():
                for arg in VARS_LOOKUP.findall(line):
                    arg = arg.strip()
                    if re.fullmatch(r"""['"][A-Za-z0-9_]+['"]""", arg) \
                            or re.match(r"""['"][A-Za-z0-9_]+_['"]\s*~""", arg):
                        continue
                    found.append((rel, arg))
    return found


def undeclared_dynamic(ansible: Path) -> list[tuple[str, str]]:
    """The dynamic accesses whose file the role's change_set.yml does not list
    under `dynamic`."""
    declared = {}
    for name, role_dir in role_dirs(ansible).items():
        decl = role_dir / DECLARATION
        declared[name] = set(((_yaml(decl) or {}) if decl.is_file() else {}).get("dynamic") or {})
    return [(rel, arg) for rel, arg in dynamic_accesses(ansible)
            if rel not in declared.get(rel.split("/")[2], set())]


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("plan", help="print the units and tags of this run as JSON")
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--store", type=Path, required=True)
    p.add_argument("--ledger", type=Path)
    p.add_argument("--image", default="")
    p.add_argument("--full", action="store_true")
    c = sub.add_parser("commit", help="record a run that ended ok in the ledger")
    c.add_argument("--root", type=Path, required=True)
    c.add_argument("--store", type=Path, required=True)
    c.add_argument("--ledger", type=Path, required=True)
    c.add_argument("--pending", type=Path, required=True)
    c.add_argument("--units", help="the units that ran, comma-separated; all when absent")
    c.add_argument("--image", default="")
    args = ap.parse_args(argv)
    try:
        if args.command == "commit":
            result = commit(args.root, args.store, args.ledger, args.pending,
                            args.units.split(",") if args.units else None, args.image)
        else:
            result = plan(args.root, args.store, args.ledger, args.image, args.full)
    except (ChangeSetError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"change_set: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
