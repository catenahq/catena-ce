"""playbooks/callback_plugins/catena_ledger.py: what a run's tasks wrote, by role.

The records come from a task's arguments, so the tests feed them directly and
then run a real ansible-playbook over a temporary tree (skipped without
ansible).

Run: uv run pytest tests/unit/test_catena_ledger_callback.py
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ANSIBLE = Path(__file__).resolve().parents[2]
PLUGINS = ANSIBLE / "playbooks" / "callback_plugins"
sys.path.insert(0, str(PLUGINS))

import catena_ledger  # noqa: E402

PLAYBOOK = ANSIBLE / ".venv" / "bin" / "ansible-playbook"


@pytest.mark.parametrize("action,args,want", [
    ("ansible.builtin.copy", {"dest": "/etc/catena/a", "content": "secret"},
     [{"kind": "file", "path": "/etc/catena/a"}]),
    ("ansible.builtin.template", {"src": "x.j2", "dest": "/etc/catena/b"},
     [{"kind": "file", "path": "/etc/catena/b"}]),
    ("ansible.builtin.lineinfile", {"path": "/etc/catena/c", "line": "x"},
     [{"kind": "file", "path": "/etc/catena/c"}]),
    ("ansible.builtin.file", {"path": "/etc/catena/d", "state": "absent"},
     [{"kind": "file", "path": "/etc/catena/d"}]),
    ("ansible.builtin.file", {"path": "/etc/catena/dir", "state": "directory"}, []),
    ("ansible.builtin.copy", {"dest": "/etc/catena/once", "force": False}, []),
    ("ansible.builtin.systemd_service", {"name": "catena-x.timer", "enabled": True},
     [{"kind": "unit", "name": "catena-x.timer"}]),
    ("ansible.builtin.systemd", {"name": "docker"}, [{"kind": "unit", "name": "docker.service"}]),
    ("ansible.builtin.command", {"argv": ["docker", "stack", "deploy", "-c", "f.yml", "mystack"]},
     [{"kind": "stack", "stack": "mystack"}]),
    ("ansible.builtin.command", {"argv": ["docker", "service", "update", "--image", "i", "svc"]},
     [{"kind": "service", "name": "svc"}]),
    ("ansible.builtin.command", {"argv": ["docker", "service", "create", "--name", "n", "i"]},
     [{"kind": "service", "name": "n"}]),
    ("ansible.builtin.command", {"argv": ["/usr/local/bin/catena-tier1", "apply"],
                                 "stdin": json.dumps({"services": [{"name": "catena-traefik"}]})},
     [{"kind": "service", "name": "catena-traefik"}]),
    ("ansible.builtin.shell", {"_raw_params": "docker stack deploy -c f.yml other"},
     [{"kind": "stack", "stack": "other"}]),
    ("ansible.builtin.command", {"argv": ["timeout", "120", "docker", "stack", "deploy", "--detach=false",
                                           "--prune", "--compose-file", "/etc/catena/stacks/x.yml", "x"]},
     [{"kind": "stack", "stack": "x"}]),
    ("ansible.builtin.command", {"argv": ["timeout", "--kill-after=5", "30", "env", "A=1", "B=2",
                                           "docker", "service", "update", "svc"]},
     [{"kind": "service", "name": "svc"}]),
    ("ansible.builtin.set_fact", {"catena_unit_incomplete": "infrastructure"}, [{"kind": "incomplete"}]),
    ("ansible.builtin.set_fact", {"something_else": True}, []),
    ("ansible.builtin.command", {"argv": ["ls"]}, []),
    ("ansible.builtin.debug", {"msg": "x"}, []),
])
def test_a_task_makes_the_records_its_arguments_name(action, args, want):
    assert catena_ledger.records_of(action, args) == want


def test_no_record_holds_a_value():
    recs = catena_ledger.records_of("ansible.builtin.copy", {"dest": "/x", "content": "hunter2"})
    assert "hunter2" not in json.dumps(recs)


class _Role:
    def __init__(self, name, parents=()):
        self._name, self._parents = name, list(parents)

    def get_name(self):
        return self._name


def _result(action, args, role, tags=()):
    task = SimpleNamespace(action=action, tags=list(tags), _role=role)
    return SimpleNamespace(_task=task, _task_fields={"args": args}, _result={})


def _callback(tmp_path, monkeypatch, on=True):
    if on:
        monkeypatch.setenv("CATENA_LEDGER_PENDING", str(tmp_path / "pending.json"))
    else:
        monkeypatch.delenv("CATENA_LEDGER_PENDING", raising=False)
    return catena_ledger.CallbackModule()


def test_a_record_names_the_outermost_role_and_the_tasks_tags(tmp_path, monkeypatch):
    cb = _callback(tmp_path, monkeypatch)
    outer = _Role("keycloak")
    inner = _Role("common", [outer])
    cb.v2_runner_on_ok(_result("ansible.builtin.copy", {"dest": "/e/f"}, inner, ["keycloak_realm"]))
    assert cb.records == [{"role": "keycloak", "tags": ["keycloak_realm"],
                           "kind": "file", "path": "/e/f"}]


def test_a_task_outside_a_role_and_a_repeat_are_not_recorded_twice(tmp_path, monkeypatch):
    cb = _callback(tmp_path, monkeypatch)
    cb.v2_runner_on_ok(_result("ansible.builtin.copy", {"dest": "/e/f"}, None))
    role = _Role("swarm")
    for _ in range(2):
        cb.v2_runner_on_ok(_result("ansible.builtin.copy", {"dest": "/e/f"}, role))
    assert len(cb.records) == 1


def test_a_loop_is_recorded_by_its_items(tmp_path, monkeypatch):
    cb = _callback(tmp_path, monkeypatch)
    role = _Role("swarm")
    whole = _result("ansible.builtin.file", {"path": "ignored"}, role)
    whole._result = {"results": [1, 2]}
    cb.v2_runner_on_ok(whole)
    cb.v2_runner_item_on_ok(_result("ansible.builtin.file", {"path": "/e/1", "state": "absent"}, role))
    assert [r["path"] for r in cb.records] == ["/e/1"]


def test_it_does_nothing_unless_a_pending_file_is_named(tmp_path, monkeypatch):
    cb = _callback(tmp_path, monkeypatch, on=False)
    cb.v2_runner_on_ok(_result("ansible.builtin.copy", {"dest": "/e/f"}, _Role("swarm")))
    cb.v2_playbook_on_stats(SimpleNamespace(failures={}, dark={}))
    assert cb.records == [] and not (tmp_path / "pending.json").exists()


def test_the_stats_end_the_file_ok_only_without_a_failed_host(tmp_path, monkeypatch):
    cb = _callback(tmp_path, monkeypatch)
    cb.v2_playbook_on_stats(SimpleNamespace(failures={"h": 1}, dark={}))
    doc = json.loads((tmp_path / "pending.json").read_text())
    assert doc["ok"] is False
    assert stat.S_IMODE((tmp_path / "pending.json").stat().st_mode) == 0o600
    cb.v2_playbook_on_stats(SimpleNamespace(failures={}, dark={}))
    assert json.loads((tmp_path / "pending.json").read_text())["ok"] is True


# --- a real ansible-playbook -----------------------------------------------------

def _tree(tmp_path: Path, failing: bool) -> Path:
    base = tmp_path / "pb"
    (base / "callback_plugins").mkdir(parents=True)
    (base / "callback_plugins" / "catena_ledger.py").write_text((PLUGINS / "catena_ledger.py").read_text())
    (base / "ansible.cfg").write_text("[defaults]\nroles_path = roles\ncallbacks_enabled = catena_ledger\n"
                                      "retry_files_enabled = False\n")
    (base / "roles" / "web" / "tasks").mkdir(parents=True)
    (base / "roles" / "helper" / "tasks").mkdir(parents=True)
    out = tmp_path / "out"
    out.mkdir()
    (base / "roles" / "helper" / "tasks" / "main.yml").write_text(
        f"- ansible.builtin.copy: {{dest: {out}/helped, content: secret-value}}\n  no_log: true\n")
    tasks = (f"- ansible.builtin.copy: {{dest: {out}/conf, content: x}}\n"
             f"- ansible.builtin.include_role: {{name: helper}}\n"
             f"- ansible.builtin.command: {{argv: [docker, stack, deploy, -c, f.yml, web]}}\n")
    if failing:
        tasks += "- ansible.builtin.command: {argv: [/bin/false]}\n"
    (base / "roles" / "web" / "tasks" / "main.yml").write_text(tasks)
    (base / "play.yml").write_text("- hosts: localhost\n  connection: local\n  gather_facts: false\n"
                                   "  roles: [{role: web, tags: [web]}]\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "docker").chmod(0o755)
    return base


def _play(tmp_path: Path, failing: bool) -> tuple[subprocess.CompletedProcess, dict]:
    base = _tree(tmp_path, failing)
    pending = tmp_path / "pending.json"
    env = {**os.environ, "CATENA_LEDGER_PENDING": str(pending), "ANSIBLE_CONFIG": str(base / "ansible.cfg"),
           "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    done = subprocess.run([str(PLAYBOOK), "-i", "localhost,", str(base / "play.yml")],
                          capture_output=True, text=True, env=env, cwd=base)
    return done, (json.loads(pending.read_text()) if pending.exists() else {})


@pytest.mark.skipif(not PLAYBOOK.exists(), reason="ansible is not installed")
def test_a_run_records_each_role_its_files_and_stack_and_no_content(tmp_path):
    done, doc = _play(tmp_path, failing=False)
    assert done.returncode == 0, done.stdout + done.stderr
    assert doc["ok"] is True
    kinds = sorted((r["role"], r["kind"], r.get("path", r.get("stack", "")).rsplit("/", 1)[-1])
                   for r in doc["records"])
    assert kinds == [("web", "file", "conf"), ("web", "file", "helped"), ("web", "stack", "web")]
    assert "secret-value" not in json.dumps(doc)
    assert all("web" in r["tags"] for r in doc["records"])


@pytest.mark.skipif(not PLAYBOOK.exists(), reason="ansible is not installed")
def test_a_failed_run_is_marked_not_ok(tmp_path):
    done, doc = _play(tmp_path, failing=True)
    assert done.returncode != 0
    assert doc["ok"] is False


def test_the_real_stack_deploy_task_is_recorded_as_a_stack():
    """The argv the infrastructure role runs starts with timeout."""
    import yaml
    path = ANSIBLE / "reconcile" / "roles" / "infrastructure" / "tasks" / "_swarm_stack_deploy_attempt.yml"
    task = next(t for t in yaml.safe_load(path.read_text())
                if "deploy attempt" in t.get("name", ""))
    argv = [a.replace("{{ swarm_stack_deploy_timeout }}", "300").replace("{{ swarm_stack_dir }}", "/s")
             .replace("{{ svc_name }}", "web") for a in task["ansible.builtin.command"]["argv"]]
    assert argv[0] == "timeout"
    assert catena_ledger.records_of("ansible.builtin.command", {"argv": argv}) == [
        {"kind": "stack", "stack": "web"}]


def test_the_two_swallowed_failures_report_their_unit_incomplete():
    import yaml
    roles = ANSIBLE / "reconcile" / "roles"
    flat = []

    def walk(node):
        if isinstance(node, dict):
            flat.append(node)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    for rel, unit in (("host_maintenance/tasks/main.yml", "host_maintenance"),
                      ("infrastructure/tasks/default_app.yml", "infrastructure")):
        walk(yaml.safe_load((roles / rel).read_text()))
        facts = [n["ansible.builtin.set_fact"] for n in flat if "ansible.builtin.set_fact" in n
                 and "catena_unit_incomplete" in n["ansible.builtin.set_fact"]]
        assert {"catena_unit_incomplete": unit} in facts, rel
        flat.clear()
    host = yaml.safe_load((roles / "host_maintenance/tasks/main.yml").read_text())
    block = next(t for t in host if "rescue" in t)
    assert any("catena_unit_incomplete" in t.get("ansible.builtin.set_fact", {}) for t in block["rescue"])
    app = yaml.safe_load((roles / "infrastructure/tasks/default_app.yml").read_text())
    task = next(t for t in app if "catena_unit_incomplete" in t.get("ansible.builtin.set_fact", {}))
    assert "in [3, 4, 5]" in " ".join(task["when"])
