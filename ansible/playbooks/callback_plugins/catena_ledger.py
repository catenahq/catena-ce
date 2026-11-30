"""Save what each role's tasks wrote, for helpers/change_set.py commit.

A no-op unless CATENA_LEDGER_PENDING names a file. At the end of the play it
writes {"version": 1, "ok": <no host failed>, "records": [...]} there, 0600.
Each record names the role that ran the task (the outermost role when one
includes another), the task's tags, and one of:

  {"kind": "file", "path": ...}      copy, template, file, lineinfile,
                                     blockinfile, get_url (not `force: false`)
  {"kind": "unit", "name": ...}      systemd, systemd_service
  {"kind": "stack", "stack": ...}    docker stack deploy
  {"kind": "service", "name": ...}   docker service create|update,
                                     catena-tier1 apply (stdin services)
  {"kind": "incomplete"}             a set_fact of catena_unit_incomplete: the
                                     run went on past a failure its role
                                     swallowed, so the unit is not recorded

A command may start with `timeout <duration>` or `env [NAME=value ...]`.

The records come from the task's arguments, which a `no_log` task keeps, so
no content or secret is saved: only the names. The commit reads the state
(checksums, unit states, service specs) from the host afterwards.
"""
from __future__ import annotations

import json
import os
import shlex
from pathlib import Path

from ansible.plugins.callback import CallbackBase

DOCUMENTATION = """
    name: catena_ledger
    type: aggregate
    short_description: records what each role's tasks wrote
    description:
      - Writes the file CATENA_LEDGER_PENDING names at the end of the play.
    requirements:
      - enable in callbacks_enabled
"""

FILE_ACTIONS = {"copy", "template", "file", "lineinfile", "blockinfile", "get_url"}
UNIT_SUFFIXES = (".service", ".timer", ".socket", ".path", ".mount", ".target")


def _unit_name(name: str) -> str:
    return name if name.endswith(UNIT_SUFFIXES) else name + ".service"


def _argv(args: dict) -> list[str]:
    argv = args.get("argv")
    if isinstance(argv, list):
        return [str(a) for a in argv]
    line = args.get("_raw_params") or args.get("cmd") or ""
    try:
        return shlex.split(str(line))
    except ValueError:
        return []


def _bare(argv: list[str]) -> list[str]:
    """argv without the wrappers in front of the program: `timeout [options]
    <duration>` and `env [options] [NAME=value ...]`."""
    while argv and os.path.basename(argv[0]) in ("timeout", "env"):
        wrapper, rest = os.path.basename(argv[0]), argv[1:]
        while rest and rest[0].startswith("-"):
            rest = rest[1:]
        if wrapper == "timeout":
            rest = rest[1:]
        else:
            while rest and "=" in rest[0] and not rest[0].startswith("/"):
                rest = rest[1:]
        argv = rest
    return argv


def records_of(action: str, args: dict) -> list[dict]:
    """The records one task's action and arguments make."""
    short = action.rsplit(".", 1)[-1]
    if short in FILE_ACTIONS:
        path = args.get("dest") or args.get("path") or args.get("name")
        if not isinstance(path, str) or not path:
            return []
        if args.get("force") is False:
            return []
        if short == "file" and args.get("state") in ("directory", "link", "hard"):
            return []
        return [{"kind": "file", "path": path}]
    if short in ("systemd", "systemd_service"):
        name = args.get("name")
        return [{"kind": "unit", "name": _unit_name(name)}] if isinstance(name, str) and name else []
    if short == "set_fact":
        return [{"kind": "incomplete"}] if "catena_unit_incomplete" in args else []
    if short in ("command", "shell"):
        argv = _bare(_argv(args))
        if not argv:
            return []
        program = os.path.basename(argv[0])
        if program == "docker" and argv[1:3] == ["stack", "deploy"]:
            return [{"kind": "stack", "stack": argv[-1]}]
        if program == "docker" and argv[1:3] == ["service", "update"]:
            return [{"kind": "service", "name": argv[-1]}]
        if program == "docker" and argv[1:3] == ["service", "create"]:
            named = argv[argv.index("--name") + 1] if "--name" in argv[:-1] else argv[-1]
            return [{"kind": "service", "name": named}]
        if program == "catena-tier1" and "apply" in argv:
            try:
                spec = json.loads(args.get("stdin") or "{}")
            except ValueError:
                return []
            return [{"kind": "service", "name": s["name"]}
                    for s in (spec.get("services") or []) if isinstance(s, dict) and s.get("name")]
    return []


def _owner_role(role) -> str:
    while role is not None:
        parents = getattr(role, "_parents", None) or []
        if not parents:
            return role.get_name()
        role = parents[0]
    return ""


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "aggregate"
    CALLBACK_NAME = "catena_ledger"
    CALLBACK_NEEDS_ENABLED = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.pending = os.environ.get("CATENA_LEDGER_PENDING", "")
        self.records: list[dict] = []
        self._seen: set[str] = set()

    def _record(self, result) -> None:
        task = result._task
        role = _owner_role(getattr(task, "_role", None))
        if not role:
            return
        fields = getattr(result, "_task_fields", None) or {}
        args = fields.get("args") or {}
        tags = [str(t) for t in (getattr(task, "tags", None) or [])]
        for rec in records_of(task.action, args):
            rec = {"role": role, "tags": tags, **rec}
            key = json.dumps(rec, sort_keys=True)
            if key not in self._seen:
                self._seen.add(key)
                self.records.append(rec)

    def v2_runner_on_ok(self, result, **kwargs):
        if self.pending and "results" not in result._result:
            self._record(result)

    def v2_runner_item_on_ok(self, result):
        if self.pending:
            self._record(result)

    def v2_playbook_on_stats(self, stats):
        if not self.pending:
            return
        ok = not (stats.failures or stats.dark)
        path = Path(self.pending)
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as out:
            json.dump({"version": 1, "ok": ok, "records": self.records}, out)
        os.replace(tmp, path)
