"""The release manifest the converge writes at the end of converge.yml.

It is the on-host record of what the last converge to finish delivered, and
it carries the payload installer's action declarations, which the panel
renders.

Three properties are worth pinning:

  - it is written LAST, so a converge that died partway leaves the previous
    manifest standing instead of claiming plumbing it never delivered;
  - the action list comes from the same merged fact the dispatch table renders
    from, not a hand-kept copy that drifts;
  - the image field records the image the converge ran.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from ansible_tree import post_tasks as converge_post_tasks

ANSIBLE = Path(__file__).resolve().parents[2]
SITE = ANSIBLE / "playbooks" / "converge.yml"
RECONCILE = ANSIBLE / "playbooks" / "reconcile.yml"
# The tasks themselves, shared by both converge paths.
SHARED = ANSIBLE / "playbooks" / "tasks" / "record_release_manifest.yml"
STAMP = ANSIBLE / "playbooks" / "tasks" / "stamp_version.yml"
GROUP_VARS = ANSIBLE / "playbooks" / "group_vars" / "all" / "main.yml"
VALIDATE = ANSIBLE / "bootstrap" / "roles" / "common" / "tasks" / "validate.yml"

# Both playbooks that converge a host. An assertion about "the converge" has to
# hold for whichever one ran.
CONVERGE_PLAYBOOKS = (SITE, RECONCILE)


@pytest.fixture(scope="module")
def post_tasks() -> list[dict]:
    return yaml.safe_load(SHARED.read_text())


@pytest.fixture(scope="module")
def write_task(post_tasks) -> dict:
    for task in post_tasks:
        if task.get("name", "").startswith("Release: record"):
            return task
    pytest.fail(f"{SHARED.name} no longer writes the release manifest")


@pytest.mark.parametrize("playbook", CONVERGE_PLAYBOOKS, ids=lambda p: p.name)
def test_the_manifest_is_the_last_thing_the_converge_writes(playbook):
    """A manifest written mid-play describes a converge that may not finish.
    version.txt already covers "a converge started here"; this file exists to
    say "a converge finished here", and it can only say that from the end.

    Asserted for BOTH playbooks."""
    names = [t.get("name", "") for t in converge_post_tasks(playbook)]
    writes = [i for i, n in enumerate(names) if n.startswith("Release: record")]
    assert writes, f"{playbook.name} no longer records the release manifest"
    assert writes[-1] == len(names) - 1, (
        f"{playbook.name} records the manifest at position {writes[-1]} of "
        f"{len(names)}; tasks after it are converge work it would be claiming "
        f"as done: {names[writes[-1] + 1:]}"
    )


@pytest.mark.parametrize("playbook", CONVERGE_PLAYBOOKS, ids=lambda p: p.name)
def test_both_converge_paths_include_the_same_file(playbook):
    """An on-host converge that skipped it would leave every field describing
    the last converge an OPERATOR ran."""
    files = [str(t["ansible.builtin.include_tasks"].get("file"))
             for t in converge_post_tasks(playbook)
             if "ansible.builtin.include_tasks" in t]
    assert SHARED.name in {f.rsplit("/", 1)[-1] for f in files}, (
        f"{playbook.name} does not include tasks/{SHARED.name}; it is either "
        "not stamping the manifest or keeping a second copy of these tasks")


@pytest.mark.parametrize("playbook", CONVERGE_PLAYBOOKS, ids=lambda p: p.name)
def test_each_path_names_itself_in_the_manifest(playbook):
    """A host is converged by its install (converge.yml, the bootstrap roles
    included) and by itself (reconcile.yml). Recording which path wrote the
    manifest is what lets a reader tell which of the two the host last
    received."""
    include = next(t for t in converge_post_tasks(playbook)
                   if str(t.get("ansible.builtin.include_tasks", {}).get("file"))
                   .rsplit("/", 1)[-1] == SHARED.name)
    named = include.get("vars", {}).get("catena_converge_path")
    assert named, f"{playbook.name} does not name itself as the converge path"
    assert named == playbook.stem, (
        f"{playbook.name} records itself as {named!r}")
    assert "'converged_by': catena_converge_path" in SHARED.read_text()


def test_the_write_does_not_report_a_change_every_converge(write_task):
    """`converged_at` moves on every run, so `copy` would report changed every
    time. A converge that always reports a change is one nobody can read for
    real drift -- and it fails the whole-site idempotency rehearsal
    (install_rerun), which is what catches it. /etc/catena/version.txt carries the
    same suppression for the same reason."""
    assert write_task.get("changed_when") is False, (
        "the manifest write reports changed on every converge"
    )


def test_the_action_list_comes_from_the_dispatch_fact(write_task):
    """Not a hand-kept list. reconcile/roles/catena-admin builds
    _catena_admin_actions_dispatch from the canonical catalog, and renders the
    host's allow-list and dispatch table from it -- so reading anything else
    here is a copy that drifts the first time somebody adds an action."""
    expr = write_task["vars"]["_actions"]
    assert "_catena_admin_actions_dispatch" in expr, expr
    assert "map(attribute='name')" in expr, expr
    assert "'actions': _actions" in write_task["ansible.builtin.copy"]["content"]


def _actions(write_task, **facts) -> list:
    import jinja2

    env = jinja2.Environment()
    template = env.from_string(write_task["vars"]["_actions"])
    return yaml.safe_load(template.render(**facts))


def test_a_run_without_the_catena_admin_role_keeps_the_previous_actions(write_task):
    """A run scoped to other roles leaves the fact undefined: the converge
    does not fail at its last task, and does not record no actions either."""
    dispatch = [{"name": "b"}, {"name": "a"}, {"name": ""}]
    assert _actions(write_task, _catena_admin_actions_dispatch=dispatch,
                    _prev={"actions": ["old"]}) == ["a", "b"]
    assert _actions(write_task, _prev={"actions": ["x", "y"]}) == ["x", "y"]
    assert _actions(write_task, _prev={}) == []


def test_the_recorded_image_is_the_one_the_converge_ran(write_task):
    """catena_admin_image is the image the converge was started with, the one
    the panel and the engines run. Recording anything else would report a
    version the host does not run."""
    content = write_task["ansible.builtin.copy"]["content"]
    assert "catena_admin_image" in content
    assert "catena_admin_image_floor" not in content, (
        "the manifest records the floor rather than what the host runs"
    )


def test_the_payload_id_is_read_from_the_marker_not_guessed(post_tasks, write_task):
    """The marker is what reconcile/roles/payload writes and what the self-update engine
    rewrites, so it is the one record of which image the installed engines came
    from. It has to be READ here: an out-of-band install moves the marker and
    nothing else."""
    names = [t.get("name", "") for t in post_tasks]
    assert any(n.startswith("Release: read the marker") for n in names)
    slurp = next(t for t in post_tasks if t.get("name", "").startswith("Release: read the marker"))
    assert slurp["ansible.builtin.slurp"]["src"] == "{{ catena_payload_marker }}"
    # A host that has never installed the payload has no marker, and a failed
    # slurp must not fail the converge at its last task.
    assert slurp.get("failed_when") is False
    # The register name is read off the slurp rather than restated here, so a
    # rename either moves both halves or fails -- instead of passing against a
    # variable nothing sets.
    registered = slurp.get("register")
    assert registered, "the marker slurp registers nothing, so nothing reads it"
    assert registered in write_task["ansible.builtin.copy"]["content"]


def test_the_manifest_path_is_under_var_lib_not_etc():
    """The panel mounts /var/lib/catena read-only and /etc/catena file by file,
    and docker creates a missing file bind source as a DIRECTORY. It is also
    rebuildable state rather than configuration, and a restore leaves
    /var/lib/catena out of what it puts back, so a restored host keeps the
    record of its own converge."""
    shared = yaml.safe_load(GROUP_VARS.read_text())
    path = shared["catena_release_manifest_path"]
    assert path == "/var/lib/catena/release.json", path


def test_validate_holds_the_manifest_equal_to_the_stamp_on_both_paths():
    """The two are written from one fact at opposite ends of the same converge,
    on either path, so equality is what says the converge reached the end.
    validate.yml is its own playbook run and sets no version fact, so the
    host's two records are what it compares."""
    body = VALIDATE.read_text()
    assert "catena_release_manifest_path" in body
    assert "_manifest.catena_ce_version == _stamped" in body
    assert "_manifest.converged_at | default('') | length > 0" in body
    assert "'reconcile' or" not in body, (
        "a self-converged host is exempted from the stamp again, so a stamp "
        "left at the install version passes validation")
    assert "hostvars['localhost']['catena_version']" not in body


@pytest.mark.parametrize("playbook", CONVERGE_PLAYBOOKS, ids=lambda p: p.name)
def test_both_paths_stamp_the_version_before_any_role(playbook):
    """version.txt rides the backup and the restore and move checks order it,
    so it has to name the version the host RUNS. A host that updated itself
    converges with reconcile.yml; a stamp only converge.yml wrote would keep
    the install's version while the infrastructure moved on. In pre_tasks,
    after the store load, so it says "a converge started here"."""
    play = yaml.safe_load(playbook.read_text())[0]
    files = [t.get("ansible.builtin.include_tasks", {}).get("file")
             for t in play["pre_tasks"]]
    assert f"tasks/{STAMP.name}" in files, (
        f"{playbook.name} does not stamp the version before its roles")
    assert files.index(f"tasks/{STAMP.name}") > files.index(
        "tasks/load_onbox_config.yml"), "the stamp runs before the store load"


def test_version_txt_has_one_writer():
    """It is a client-facing artifact the sovereign-exit path reads straight out
    of a snapshot with `restic dump`, and the recovery README points at it. One
    writer, shared by both paths, so the two cannot stamp different formats."""
    assert "dest: /etc/catena/version.txt" in STAMP.read_text()
    common = (ANSIBLE / "bootstrap" / "roles" / "common" / "tasks" / "main.yml").read_text()
    assert "/etc/catena/version.txt" not in common, (
        "bootstrap/roles/common writes version.txt again, beside the shared "
        "stamp")


def test_both_version_fields_read_the_fact_this_run_actually_sets():
    """catena_version is set on the host the converge runs against. A
    hostvars['localhost'] form resolves to nothing there, and a stamp built
    from it is the literal "unknown" on every host -- which two stamps compare
    Same by raw equality, so the restore gate would pass for the wrong
    reason."""
    stamp = STAMP.read_text()
    shared = SHARED.read_text()
    for name, body in ((STAMP.name, stamp), (SHARED.name, shared)):
        assert "hostvars['localhost']['catena_version']" not in body, (
            f"{name} is on the hostvars form, which resolves to nothing"
        )
    assert "{{ catena_version }}" in stamp
    assert "'catena_ce_version': _ce" in shared
    assert "catena_version | default('', true)" in shared


def test_the_version_is_the_images_describe():
    """Every converge runs a tree that came out of a release image, and
    catena-admin's vendor step records that tree's describe in VENDOR.json. The
    describe, not the commit: versionstamp cannot order a bare commit, so a
    stamp carrying one would make every restore check refuse. Nothing asks git
    or the machine that started the run: the record travels with the tree."""
    stamp = STAMP.read_text()
    assert "catena_vendor_manifest_path" in stamp
    assert "_vendor.describe" in stamp
    assert "_vendor.commit |" not in stamp
    for task in yaml.safe_load(stamp):
        assert "delegate_to" not in task, task.get("name")
        assert "ansible.builtin.command" not in task, task.get("name")


def test_an_unknown_version_never_overwrites_a_known_one():
    """Written by whichever path ran last. A path that could not resolve a
    version must leave the previous value alone: a true answer from an earlier
    converge is the only record, and replacing it with a word meaning "I did not
    look" destroys it in order to keep the field populated."""
    shared = SHARED.read_text()
    assert "_prev.catena_ce_version" in shared, (
        "nothing carries the previous version forward, so a converge that "
        "could not resolve one blanks it")
    assert "'catena_ce_version': catena_version | default('unknown')" not in shared, (
        "'unknown' is being written over whatever the file held")
    write = next(t for t in yaml.safe_load(STAMP.read_text())
                 if "ansible.builtin.copy" in t)
    assert write.get("when") == "catena_version | length > 0", (
        "the stamp is written even when no version resolved")
    assert "unknown" not in write["ansible.builtin.copy"]["content"]


def test_the_converge_carries_the_payloads_half_forward(post_tasks, write_task):
    """The converge reads the previous manifest back and carries the payload's
    half into the one it writes (playbooks/tasks/record_release_manifest.yml
    says why)."""
    names = [t.get("name", "") for t in post_tasks]
    assert any(n.startswith("Release: read the payload") for n in names), (
        "nothing reads the previous manifest, so the converge clobbers the "
        "payload's half"
    )
    slurp = next(t for t in post_tasks
                 if t.get("name", "").startswith("Release: read the payload"))
    assert slurp["ansible.builtin.slurp"]["src"] == "{{ catena_release_manifest_path }}"
    # A first converge has no manifest to read, and a failed slurp must not
    # fail the converge at its last task.
    assert slurp.get("failed_when") is False
    content = write_task["ansible.builtin.copy"]["content"]
    assert "'payload_actions'" in content
    assert "_prev.payload_actions" in content


def test_a_corrupt_previous_manifest_does_not_fail_the_converge(write_task):
    """This file is deliberately not load-bearing -- a host with no manifest
    converges fine -- so a corrupt one must not become the thing that fails a
    converge at its very last task. from_json raises on anything that is not
    JSON, so the parse is guarded rather than trusted."""
    guard = str(write_task.get("vars", {}))
    assert "startswith('{')" in guard and "endswith('}')" in guard, (
        "from_json runs unguarded on whatever the previous file held"
    )


def test_the_slurp_runs_before_the_write(post_tasks):
    """Reading the previous manifest after overwriting it reads the file this
    task just wrote, so the carried half would be the one it just dropped."""
    names = [t.get("name", "") for t in post_tasks]
    read = next(i for i, n in enumerate(names)
                if n.startswith("Release: read the payload"))
    write = next(i for i, n in enumerate(names) if n.startswith("Release: record"))
    assert read < write, f"read at {read}, write at {write}"


def test_the_manifest_records_the_role_hashes_and_keeps_the_previous_when_unreadable(write_task):
    assert "'role_hashes': _role_hashes" in write_task["ansible.builtin.copy"]["content"]
    assert "_prev.role_hashes" in write_task["vars"]["_role_hashes"]


def test_the_prune_waits_while_the_update_marker_stands():
    tail = yaml.safe_load((ANSIBLE / "playbooks" / "tasks" / "converge_tail.yml").read_text())
    prune = next(t for t in tail if t.get("name", "").startswith("Prune: remove"))
    assert prune["when"] == "not _prune_update_marker.stat.exists"
