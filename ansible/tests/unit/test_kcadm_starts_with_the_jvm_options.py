"""Every kcadm process the keycloak role starts gets the client JVM options.

kcadm is a JVM started beside the running server for each call; the options
(keycloak_kcadm_jvm_opts, passed as KC_OPTS, the variable kcadm.sh puts on its
java command line) make that start cheap on a busy host. A call site that
leaves them out pays the full start.

Run: uv run pytest tests/unit/test_kcadm_starts_with_the_jvm_options.py
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROLE = Path(__file__).resolve().parents[2] / "reconcile" / "roles" / "keycloak"
KCADM = "/opt/keycloak/bin/kcadm.sh"


def test_every_kcadm_call_passes_the_jvm_options():
    bare = []
    for path in sorted((ROLE / "tasks").glob("*.yml")):
        lines = path.read_text().splitlines()
        for i, line in enumerate(lines):
            if KCADM in line and not line.lstrip().startswith("#"):
                if "KC_OPTS=" not in "\n".join(lines[max(0, i - 4):i + 1]):
                    bare.append(f"{path.name}:{i + 1}")
    assert not bare, bare


def test_the_options_are_held_once_in_the_role_defaults():
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    assert defaults["keycloak_kcadm_jvm_opts"].strip()
    for path in (ROLE / "tasks").glob("*.yml"):
        assert "-XX:" not in path.read_text(), path.name
