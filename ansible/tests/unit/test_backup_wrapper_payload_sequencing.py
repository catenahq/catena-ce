"""reconcile/roles/backup and the payload it does not ship: a converge that
installs the payload fails on a missing backup wrapper, one whose payload is
staged out of band (CATENA_PAYLOAD_INSTALL=false) defers with a notice, the
first snapshot and validate's payload checks wait for the scripts (its
tasks/install.yml says why), and every restic call runs under catena-restic-env.

Run: uv run pytest tests/unit/test_backup_wrapper_payload_sequencing.py
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

from ansible_tree import command_text, walk_tasks

ANSIBLE = Path(__file__).resolve().parents[2]
INSTALL = ANSIBLE / "reconcile" / "roles" / "backup" / "tasks" / "install.yml"
VALIDATE = ANSIBLE / "reconcile" / "roles" / "backup" / "tasks" / "validate.yml"
# The "is the payload expected here" decision all five callers share.
SHARED = ANSIBLE / "bootstrap" / "roles" / "common" / "tasks" / "_payload_expected.yml"

EXPECTED = "catena_payload_expected"
MISSING = "catena_payload_missing"

# Every backup script that arrives with the image payload rather than from this
# role.
PAYLOAD_SCRIPTS = (
    "backup_wrapper_script",
    "backup_coverage_script",
    "backup_restic_env_script",
    "backup_snapshot_list_script",
)


def _tasks(path: Path = INSTALL) -> list[dict]:
    return yaml.safe_load(path.read_text())


def _find(fragment: str, path: Path = INSTALL) -> dict:
    for t in _tasks(path):
        if fragment in (t.get("name") or ""):
            return t
    raise AssertionError(f"task not found: {fragment!r}")


def _when(task: dict) -> str:
    when = task.get("when")
    if isinstance(when, list):
        return " ".join(str(c) for c in when)
    return str(when)


def test_every_converge_runs_the_install_tasks():
    """main.yml is the role's one entry and includes install.yml with no
    condition, so no variable can turn a converge's backup configuration off."""
    tasks = _tasks(INSTALL.with_name("main.yml"))
    assert [t.get("ansible.builtin.include_tasks") for t in tasks] == ["install.yml"]
    assert "when" not in tasks[0]


def test_a_converge_that_owns_the_payload_fails_on_a_missing_wrapper():
    task = _find("backup wrapper is missing from a converge that installs it")
    assert "ansible.builtin.fail" in task
    cond = _when(task)
    assert EXPECTED in cond, (
        "the hard failure is not gated on this converge owning the payload, so "
        "it fires on every out-of-band host too"
    )
    assert MISSING in cond


def test_a_host_with_an_out_of_band_payload_defers_instead():
    task = _find("wrapper staged out of band")
    assert "ansible.builtin.debug" in task, (
        "deferring must be a notice, not a failure: the wrapper arrives with "
        "the payload install that follows this converge"
    )
    cond = _when(task)
    assert f"not ({EXPECTED}" in cond
    assert MISSING in cond


def test_the_two_branches_are_mutually_exclusive():
    """Both fire, or neither, is a bug either way -- one would double-report and
    the other would leave a missing wrapper completely unremarked."""
    fail_cond = _when(_find("backup wrapper is missing from a converge"))
    defer_cond = _when(_find("wrapper staged out of band"))
    assert f"not ({EXPECTED}" not in fail_cond
    assert f"not ({EXPECTED}" in defer_cond


def test_the_inline_first_snapshot_needs_the_wrapper():
    """It starts catena-backup.service, so a missing wrapper would start a unit
    whose ExecStart does not exist."""
    task = _find("Run first backup inline")
    cond = _when(task)
    assert "_backup_wrapper_present" in cond, (
        "the inline snapshot does not check for the wrapper; on a host whose "
        "payload lands after this role it starts a unit whose ExecStart does "
        "not exist"
    )


def test_every_restic_call_runs_under_the_entrypoint():
    """So the credentials stay off every command line (the role's defaults say
    how, at backup_restic_env_script). The entrypoint ships in the payload with
    the wrapper, so the converge's snapshot probe waits for the wrapper too."""
    calls = []
    for path in (INSTALL, VALIDATE):
        for task in walk_tasks(yaml.safe_load(path.read_text())):
            text = command_text(task).strip()
            if re.search(r"(^|\s)restic\s", text):
                calls.append(task["name"])
                assert text.startswith("{{ backup_restic_env_script }}"), (
                    f"{path.name}: {task['name']!r} runs restic outside catena-restic-env")
                assert "environment" not in task, task["name"]
    assert len(calls) == 2, calls
    assert "_backup_wrapper_present" in _when(_find("Check whether any snapshots exist"))


def test_the_first_backup_is_queued_not_waited_for():
    """The backup unit takes /run/catena.lock, which catena-converge holds while
    it runs this play: waiting for the unit inside the converge deadlocks both
    until the backup's flock timeout."""
    argv = _find("Run first backup inline")["ansible.builtin.command"]["argv"]
    assert "--no-block" in argv and "--wait" not in argv, argv


def test_validate_does_not_assert_payload_scripts_on_a_role_owned_fixture_list():
    """The always-present list must not name a payload script.

    The role-owned fixtures and the payload-shipped ones assert separately
    because they arrive at different times: on a host whose payload lands after
    the converge, a flat list fails every validate in between."""
    task = _find("role-owned fixtures exist", VALIDATE)
    listed = str(task["vars"]["_assert_paths"])
    for var in PAYLOAD_SCRIPTS:
        assert var not in listed, (
            f"{var} is in validate's always-present fixture list; it ships in "
            "the image payload and can legitimately arrive after a converge"
        )
    for path in ("/usr/local/bin/", "/etc/systemd/system/"):
        assert path not in listed, (
            f"validate's always-present list names a path under {path}; "
            "the backup lane's scripts and units ship in the payload"
        )


def test_validate_still_asserts_the_payload_scripts_once_any_is_present():
    """Deferring must not become never-checking.

    The gate is "this deployment installs the payload, OR some of it is already
    here". `some` rather than `all` is the point: a host holding some of them
    is a broken payload install, and requiring all of them would make that case
    indistinguishable from the not-yet case and skip the only check that would
    have caught it.

    The decision lives in bootstrap/roles/common/tasks/_payload_expected.yml,
    shared with the other four callers, and the property is asserted where it
    lives rather than restated at each caller."""
    shared = _find("payload-expected: decide", SHARED)
    expr = str(shared["ansible.builtin.set_fact"]["catena_payload_expected"])
    assert "CATENA_PAYLOAD_INSTALL" in expr
    assert "catena_payload_engines_expected" in expr, (
        "a converge must prefer reconcile/roles/payload's fact; falling straight to the "
        "env var would answer for the play rather than for this converge"
    )
    assert "catena_payload_present | length > 0" in expr, (
        "the presence half of the gate requires ALL paths, so a partial "
        "payload install is skipped instead of caught"
    )

    passed = _find("are the payload scripts expected here", VALIDATE)
    assert passed["vars"]["_payload_paths"] == [
        "{{ backup_wrapper_script }}",
        "{{ backup_coverage_script }}",
        "{{ backup_restic_env_script }}",
        "{{ backup_snapshot_list_script }}",
    ], "all four, or the partial-install case cannot be seen"

    assertion = _find("payload-shipped scripts installed + executable", VALIDATE)
    assert "_bk_payload_expected" in str(assertion["when"])
    that = str(assertion["ansible.builtin.assert"]["that"])
    assert "item.stat.exists" in that
    assert "0755" in that


def test_validate_reads_the_payload_scripts_through_their_links():
    """The payload installs each script as a link into the current release
    folder; a stat of the link reads mode 0777 and fails every converge."""
    infra = ANSIBLE / "reconcile" / "roles" / "infrastructure" / "tasks" / "validate.yml"
    for name, path in (("stat the payload-shipped scripts", VALIDATE),
                       ("stat the payload-shipped reconciler", infra)):
        assert _find(name, path)["ansible.builtin.stat"].get("follow") is True, name


def test_the_partial_install_case_is_named_by_the_shared_predicate():
    """`catena_payload_partial` exists so a caller can say "three of four" out
    loud rather than reporting a broken install as a host mid-assembly."""
    shared = _find("payload-expected: decide", SHARED)
    expr = str(shared["ansible.builtin.set_fact"]["catena_payload_partial"])
    assert "catena_payload_present | length > 0" in expr
    assert "catena_payload_missing | length > 0" in expr


def test_validate_gates_the_restic_reachability_probe_on_the_entrypoint():
    """It shells out to catena-restic-env, which is itself a payload script. Left
    ungated it reports on a repository it never managed to ask about."""
    for name in ("restic can reach the repo", "restic cat config exited 0"):
        assert "_bk_payload_expected" in str(_find(name, VALIDATE)["when"])


def test_validate_skips_the_restic_probe_until_backup_is_configured():
    """The repo + S3 keys are entered in catena-admin AFTER the install, so a
    host nobody has configured yet has the units installed and no restic.pass.
    That is the documented steady state of a fresh install, not a fault: the
    probe has to skip, or every install fails validation until someone opens
    the panel.

    The condition must match install.yml's `_backup_configured` exactly. A
    looser one (repo alone) passes on a host holding a repo and no keys, which
    is the half-configured case whose restic call fails for a real reason."""
    gate = str(_find("is this host backup-configured", VALIDATE)
               ["ansible.builtin.set_fact"]["_bk_configured"])
    for cred in ("backup_restic_password", "backup_s3_access_key",
                 "backup_s3_secret_key", "backup_restic_repo"):
        assert cred in gate, f"{cred} missing from the configured-gate"

    for name in ("restic can reach the repo", "restic cat config exited 0"):
        assert "_bk_configured" in str(_find(name, VALIDATE)["when"])


def test_validate_fails_on_a_destination_with_no_repository():
    """Saving the destination creates the repository and a backup never does,
    so no queued backup is coming to create one: restic's 10 fails validate
    like any other answer but 0, and the message says how to get one."""
    import jinja2

    task = _find("restic cat config exited 0", VALIDATE)
    assert task["ansible.builtin.assert"]["that"] == ["_bk_restic_cat.rc == 0"]
    assert task["ansible.builtin.assert"]["fail_msg"].strip() == "{{ _bk_repo_reason }}"
    reason = _find("say why restic cat config", VALIDATE)["ansible.builtin.set_fact"]["_bk_repo_reason"]
    msg = jinja2.Environment().from_string(reason)

    def say(rc: int) -> str:
        return msg.render(_bk_restic_cat={"rc": rc, "stderr": "Fatal: boom"})

    assert "Saving a backup destination" in say(10) and "creates one" in say(10)
    assert "offsite" not in say(10)
    assert "rc=1" in say(1) and "Fatal: boom" in say(1)
    names = [t.get("name") or "" for t in _tasks(VALIDATE)]
    assert not any("first backup" in n for n in names), names


def test_the_role_writes_no_unit_and_no_host_script():
    """The backup lane's units and scripts ship in the payload. A unit written
    here as well would have two owners, and the converge's copy would overwrite
    the payload's on every run."""
    for task in _tasks():
        for module in ("ansible.builtin.template", "ansible.builtin.copy"):
            dest = str((task.get(module) or {}).get("dest", ""))
            assert not dest.startswith(("/etc/systemd/system/", "/usr/local/bin/")), (
                f"{task.get('name')!r} writes {dest}, which the payload ships")
