"""reconcile/roles/tier1_stack hands each spec to the catena-tier1 host engine.

The create/inspect/diff/update ladder lives in catena-admin
payload/engines/tier1; tasks/reconcile_one.yml dispatches it -- one renderer
for the argv instead of one per language, and an apply path that exists on
the host rather than only inside a converge.

What this file pins is the seam: the spec reaches the engine unaltered, the
converge reads the engine's own changed count, and a missing engine stops the
converge instead of being skipped.

Run: uv run pytest tests/unit/test_tier1_declaration.py
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from ansible_tree import CONVERGE_TAIL, PLAYBOOKS, post_tasks

ANSIBLE = Path(__file__).resolve().parents[2]
ROLE = ANSIBLE / "reconcile" / "roles" / "tier1_stack"
TASKS = ROLE / "tasks" / "main.yml"
RECONCILE = ROLE / "tasks" / "reconcile_one.yml"
DEFAULTS = ROLE / "defaults" / "main.yml"


def _defaults() -> dict:
    return yaml.safe_load(DEFAULTS.read_text())


def _flatten(tasks: list[dict]) -> list[dict]:
    out: list[dict] = []
    for task in tasks:
        out.append(task)
        for key in ("block", "always", "rescue"):
            if isinstance(task.get(key), list):
                out.extend(_flatten(task[key]))
    return out


def _task(path: Path, fragment: str) -> dict:
    for task in _flatten(yaml.safe_load(path.read_text())):
        if fragment in (task.get("name") or ""):
            return task
    raise AssertionError(f"no task named like {fragment!r} in {path}")


# --- the dispatch -------------------------------------------------------


def test_the_engine_is_the_one_installed_by_the_payload_role():
    assert _defaults()["tier1_engine_bin"] == "/usr/local/bin/catena-tier1"


def test_the_spec_reaches_the_engine_on_stdin_unaltered():
    """No second rendering between the role and the apply. A transform here
    would be a description of the service free to drift from the one the same
    dict renders into the compose oracle."""
    task = _task(RECONCILE, "reconcile via catena-tier1")["ansible.builtin.command"]
    assert task["argv"][0] == "{{ tier1_engine_bin }}"
    assert task["argv"][1] == "apply"
    stdin = task["stdin"]
    assert "tier1_spec" in stdin
    assert "'services'" in stdin or '"services"' in stdin
    assert "to_json" in stdin


def test_the_declaration_shape_is_what_the_engine_decodes():
    """The engine's Decode takes {"services": [...]}; a bare list or a bare
    object would be rejected at the far end of a pipe, where the error says
    less than it does here."""
    template = _task(RECONCILE, "reconcile via catena-tier1")[
        "ansible.builtin.command"]["stdin"]
    # Stand in for the Jinja render: one spec, wrapped exactly as the template
    # wraps it.
    spec = {"name": "catena-traefik", "image": "traefik:v3.7.7"}
    assert "{'services': [tier1_spec]}" in template.replace('"', "'")
    decoded = json.loads(json.dumps({"services": [spec]}))
    assert list(decoded) == ["services"]
    assert isinstance(decoded["services"], list)


def test_changed_comes_from_the_engines_own_count():
    """The engine emits changed=<n> off Result.Changed(). Inferring it here
    from created/updated/converged would be a second definition of "did this
    run touch anything" living at the call site."""
    cond = str(_task(RECONCILE, "reconcile via catena-tier1")["changed_when"])
    assert "changed=0" in cond
    assert "not in" in cond


def test_the_image_is_downloaded_before_the_engine_runs():
    """The postgres role allows its service 120 s to answer. A download inside
    that wait fails an install on a slow connection."""
    names = [t.get("name") or "" for t in yaml.safe_load(RECONCILE.read_text())]
    download = next(i for i, n in enumerate(names) if "download the image" in n)
    apply = next(i for i, n in enumerate(names) if "reconcile via catena-tier1" in n)
    assert download < apply


@pytest.mark.parametrize(("on_host", "pull_rc", "calls", "rc"), [
    (True, 1, ["image inspect postgres:18@sha256:abc"], 0),
    (False, 0, ["image inspect postgres:18@sha256:abc", "pull --quiet postgres:18@sha256:abc"], 0),
    (False, 1, ["image inspect postgres:18@sha256:abc", "pull --quiet postgres:18@sha256:abc"], 1),
])
def test_only_a_missing_image_asks_the_registry(tmp_path, on_host, pull_rc, calls, rc):
    log = tmp_path / "calls"
    docker = tmp_path / "docker"
    docker.write_text(f'#!/bin/sh\necho "$*" >> {log}\n'
                      f'case "$1" in image) exit {0 if on_host else 1} ;; *) exit {pull_rc} ;; esac\n')
    docker.chmod(0o755)
    cmd = _task(RECONCILE, "download the image")["ansible.builtin.shell"]["cmd"]
    cmd = (cmd.replace("{{ tier1_spec.image | quote }}", "postgres:18@sha256:abc")
           .replace("{{ tier1_pull_timeout }}", str(_defaults()["tier1_pull_timeout"])))
    assert "{{" not in cmd
    done = subprocess.run(["/bin/sh", "-c", cmd], check=False,
                          env={"PATH": f"{tmp_path}:/usr/bin:/bin"})
    assert done.returncode == rc
    assert log.read_text().splitlines() == calls


def test_a_missing_engine_stops_the_converge():
    """Unlike the Cloudflare tunnel, there is no deferral: without the engine
    there is no traefik and no postgres, so a converge that
    carried on would report success over a host with no control plane."""
    task = _task(RECONCILE, "the reconcile engine is missing")
    assert "ansible.builtin.fail" in task
    cond = str(task["when"])
    assert "_t1_bin.stat.exists" in cond
    # NOT gated on catena_payload_engines_expected: a host whose payload is
    # staged out of band still cannot come up without the engine.
    assert "catena_payload_engines_expected" not in cond


def test_nothing_writes_a_declaration_file():
    """The spec arrives on stdin. A file would be a third copy of one
    description -- role vars, rendered oracle, file -- and the copy nothing
    reads on the run where it goes stale."""
    body = TASKS.read_text() + RECONCILE.read_text() + DEFAULTS.read_text()
    assert "tier1.json" not in body
    assert "tier1_declaration_path" not in body


# --- the control-plane render -------------------------------------------


def test_the_control_plane_write_keeps_its_completeness_guard():
    """A tag-scoped converge accumulates a SUBSET, and a file naming two of
    three services looks like the whole plane while not being it."""
    guarded = None
    for task in yaml.safe_load(TASKS.read_text()):
        if "block" not in task:
            continue
        names = [t.get("name") or "" for t in task["block"]]
        if any("rendered control-plane file" in n for n in names):
            guarded = task
    assert guarded is not None
    cond = str(guarded["when"])
    assert "tier1_stack_required" in cond
    assert "difference(_tier1_present) | length == 0" in cond


@pytest.mark.parametrize("playbook", ["converge.yml", "reconcile.yml"])
def test_both_converge_paths_render_the_oracle(playbook: str):
    """The install runs converge.yml once; every later converge, an update's
    included, is the host's own reconcile.yml. A render on only the first
    leaves the file as the install wrote it, with control-plane images an
    update has since moved."""
    tasks = post_tasks(PLAYBOOKS / playbook)
    names = [t.get("name", "") for t in tasks]
    render = [i for i, t in enumerate(tasks)
              if (t.get("ansible.builtin.include_role") or {}).get("name") == "tier1_stack"]
    assert len(render) == 1, f"{playbook} renders the tier-1 oracle {len(render)} times"
    manifest = next(i for i, n in enumerate(names) if n.startswith("Release: record"))
    assert render[0] < manifest, f"{playbook} renders after recording the release"


@pytest.mark.parametrize("playbook", ["converge.yml", "reconcile.yml"])
def test_a_tier1_stack_tag_reaches_the_render(playbook: str):
    """The tail is a dynamic include: its own tags decide whether it fires at
    all, before the render's tag is looked at."""
    play = yaml.safe_load((PLAYBOOKS / playbook).read_text())[0]
    tail = next(t for t in play["post_tasks"]
                if (t.get("ansible.builtin.include_tasks") or {}).get("file") == CONVERGE_TAIL)
    assert "tier1_stack" in tail["tags"]


# --- two roles, one directory ------------------------------------------------
#
# reconcile/roles/infrastructure (swarm_stack.yml) creates /etc/catena/stacks for the
# app stack files; reconcile/roles/tier1_stack creates it for the control-plane render.
# Two different modes make each role reset what the other set, so BOTH
# report changed on every converge: a permanent changed=2 that keeps the
# idempotency gate from ever going green.

INFRA_SWARM_STACK = (
    ANSIBLE / "reconcile" / "roles" / "infrastructure" / "tasks" / "swarm_stack.yml"
)


def _dir_task_mode(path: Path, fragment: str) -> str:
    for task in _flatten(yaml.safe_load(path.read_text())):
        if fragment in (task.get("name") or ""):
            spec = task.get("ansible.builtin.file") or {}
            if spec.get("state") == "directory":
                return str(spec.get("mode"))
    raise AssertionError(f"no directory task like {fragment!r} in {path}")


def test_both_owners_of_the_stack_dir_agree_on_its_mode():
    tier1 = _dir_task_mode(TASKS, "ensure the stack dir exists")
    infra = _dir_task_mode(INFRA_SWARM_STACK, "stack file dir")
    assert tier1 == infra, (
        f"reconcile/roles/tier1_stack says {tier1} and reconcile/roles/infrastructure says {infra} "
        "for /etc/catena/stacks. Each converge resets the other and both "
        "report changed, so a re-converge is never clean."
    )


def test_the_agreed_mode_is_the_tighter_one():
    """A compose body can carry a credential, so the directory is 0750."""
    assert _dir_task_mode(TASKS, "ensure the stack dir exists") == "0750"


def test_the_two_roles_target_the_same_path():
    """The test above is only meaningful if they are the same directory."""
    assert _defaults()["tier1_stack_dir"] == "/etc/catena/stacks"
