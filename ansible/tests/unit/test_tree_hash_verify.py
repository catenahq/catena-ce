"""helpers/tree_hash.py --verify: a staged tree proved to be the tree its record names.

Run: uv run pytest tests/unit/test_tree_hash_verify.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ANSIBLE_DIR = Path(__file__).resolve().parents[2]
if str(ANSIBLE_DIR) not in sys.path:
    sys.path.insert(0, str(ANSIBLE_DIR))

from helpers import tree_hash  # noqa: E402

FILES = {
    "ansible/ansible.cfg": "[defaults]\n",
    "ansible/playbooks/reconcile.yml": "---\n- hosts: all\n",
    "ansible/reconcile/roles/r/tasks/main.yml": "---\n",
}


@pytest.fixture(autouse=True)
def _umask():
    old = os.umask(0o022)
    yield
    os.umask(old)


@pytest.fixture
def staged(tmp_path: Path) -> Path:
    root = tmp_path / "stage"
    root.mkdir(mode=0o700)
    for rel, body in FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body)
    record = tree_hash.content_hash(root, list(FILES))
    (root / "VENDOR.json").write_text(json.dumps(
        {"describe": "v1.2.3", "tree_sha256": record}))
    return root


def test_a_tree_matching_its_record_is_named_by_it(staged):
    assert tree_hash.verify(staged) == {
        "tree_sha256": tree_hash.identify(staged)["tree_sha256"], "describe": "v1.2.3"}


def test_a_byte_changed_fails(staged):
    (staged / "ansible" / "ansible.cfg").write_text("[defaults]\nforks = 5\n")
    with pytest.raises(ValueError, match="hash to"):
        tree_hash.verify(staged)


def test_a_file_added_fails(staged):
    (staged / "ansible" / "playbooks" / "extra.yml").write_text("---\n")
    with pytest.raises(ValueError, match="hash to"):
        tree_hash.verify(staged)


def test_a_file_removed_fails(staged):
    (staged / "ansible" / "ansible.cfg").unlink()
    with pytest.raises(ValueError, match="hash to"):
        tree_hash.verify(staged)


def test_a_tree_with_no_recorded_hash_fails(staged):
    (staged / "VENDOR.json").write_text(json.dumps({"describe": "v0.8.1"}))
    with pytest.raises(ValueError, match="recorded"):
        tree_hash.verify(staged)


def test_a_group_writable_file_fails(staged):
    (staged / "ansible" / "ansible.cfg").chmod(0o664)
    with pytest.raises(ValueError, match="writable by group or other"):
        tree_hash.verify(staged)


def test_a_world_writable_directory_fails(staged):
    (staged / "ansible" / "playbooks").chmod(0o777)
    with pytest.raises(ValueError, match="writable by group or other"):
        tree_hash.verify(staged)


def test_a_file_of_another_owner_fails(staged):
    with pytest.raises(ValueError, match="owned by"):
        tree_hash.verify(staged, owner=os.geteuid() + 1)


def test_a_symlink_fails(staged):
    (staged / "ansible" / "link.yml").symlink_to("ansible.cfg")
    with pytest.raises(ValueError, match="neither a file nor a directory"):
        tree_hash.verify(staged)


def test_a_private_stage_must_be_closed_to_group_and_other(staged):
    staged.chmod(0o755)
    assert tree_hash.verify(staged)["describe"] == "v1.2.3"
    with pytest.raises(ValueError, match="open to group or other"):
        tree_hash.verify(staged, private=True)


def test_the_onbox_inventory_is_not_part_of_the_hash(staged):
    inventory = staged / "ansible" / "inventory"
    inventory.mkdir()
    (inventory / "onbox").write_text("[all]\n")
    assert tree_hash.verify(staged)["describe"] == "v1.2.3"


def test_the_built_keycloak_extension_is_not_part_of_the_hash_but_is_still_checked(staged):
    files = staged / "ansible" / "reconcile" / "roles" / "keycloak" / "files"
    files.mkdir(parents=True)
    jar = files / "catena-keycloak.jar"
    jar.write_bytes(b"PK\0")
    assert tree_hash.verify(staged)["describe"] == "v1.2.3"
    jar.chmod(0o664)
    with pytest.raises(ValueError, match="writable by group or other"):
        tree_hash.verify(staged)


def test_the_collection_archive_is_not_part_of_the_hash(staged):
    role = ANSIBLE_DIR / "bootstrap" / "roles" / "ansible_runtime"
    rel = yaml.safe_load((role / "defaults" / "main.yml").read_text())["ansible_runtime_posix_archive"]
    (staged / rel).parent.mkdir(parents=True)
    (staged / rel).write_bytes(b"\x1f\x8b")
    assert tree_hash.verify(staged)["describe"] == "v1.2.3"


def test_import_bytecode_is_not_part_of_the_hash_but_is_still_checked(staged):
    cache = staged / "ansible" / "playbooks" / "__pycache__"
    cache.mkdir()
    pyc = cache / "x.cpython-314.pyc"
    pyc.write_bytes(b"\0")
    assert tree_hash.verify(staged)["describe"] == "v1.2.3"
    pyc.chmod(0o666)
    with pytest.raises(ValueError, match="writable by group or other"):
        tree_hash.verify(staged)


def test_a_vendored_copy_of_a_checkout_matches_the_record_the_vendor_step_writes(tmp_path):
    """The record is the checkout's hash; the copy of its shipped files is a
    staged tree that verifies against it."""
    checkout = tmp_path / "catena-ce"
    for rel, body in {**FILES, "ansible/tests/unit/test_x.py": "pass\n"}.items():
        (checkout / rel).parent.mkdir(parents=True, exist_ok=True)
        (checkout / rel).write_text(body)
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q", str(checkout)], check=True)
    subprocess.run(["git", "-C", str(checkout), "add", "-A"], check=True)
    stage = tmp_path / "stage"
    stage.mkdir(mode=0o700)
    for rel in tree_hash.shipped_files(checkout):
        (stage / rel).parent.mkdir(parents=True, exist_ok=True)
        (stage / rel).write_bytes((checkout / rel).read_bytes())
    (stage / "VENDOR.json").write_text(json.dumps(
        {"describe": "v1", "tree_sha256": tree_hash.identify(checkout)["tree_sha256"]}))
    assert tree_hash.verify(stage, private=True)["describe"] == "v1"


def test_the_command_line_prints_the_name_or_fails_with_a_message(staged, capsys):
    assert tree_hash.main(["--verify", str(staged)]) == 0
    assert json.loads(capsys.readouterr().out)["describe"] == "v1.2.3"
    (staged / "ansible" / "ansible.cfg").write_text("changed\n")
    assert tree_hash.main(["--verify", str(staged)]) == 1
    assert "cannot verify the tree" in capsys.readouterr().err

