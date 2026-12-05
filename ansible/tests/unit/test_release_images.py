"""playbooks/release_images.yml lists every image a reconcile role deploys.

A panel update downloads this list before it changes anything, so an image a
role deploys that the list lacks is pulled during the switch instead. The panel
image is the one image left off: the update names it itself.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import jinja2
import jinja2.meta
import yaml

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "playbooks" / "filter_plugins")
)

from image_pin import catena_image_pin  # noqa: E402

ANSIBLE = Path(__file__).resolve().parents[2]
ROLES = ANSIBLE / "reconcile" / "roles"
PLAYBOOK = ANSIBLE / "playbooks" / "release_images.yml"
PANEL = "catena_admin_image"
IMAGE_VAR = re.compile(r"^[a-z][a-z0-9_]*_image$")
STACK_IMAGE = re.compile(r"^\s*image:\s*[\"']?\{\{\s*([a-z0-9_]+)\s*\}\}[\"']?\s*$", re.M)


def _play() -> dict:
    return yaml.safe_load(PLAYBOOK.read_text())[0]


def _variables() -> dict:
    """The playbook's variables as the run sees them: the vars files, then its
    own vars."""
    out: dict = {}
    for rel in _play()["vars_files"]:
        out.update({k: v for k, v in (yaml.safe_load((PLAYBOOK.parent / rel).read_text()) or {}).items()
                    if str(k).endswith(("_image", "_image_tag"))})
    out.update(_play()["vars"])
    return out


def _render(values: dict) -> dict:
    """Render every templated value once the values it names are rendered."""
    env = jinja2.Environment()
    env.filters["catena_image_pin"] = catena_image_pin
    pending = {k for k, v in values.items() if isinstance(v, str) and "{{" in v}
    while pending:
        ready = {k for k in pending
                 if not jinja2.meta.find_undeclared_variables(env.parse(values[k])) & pending}
        assert ready, f"values name each other: {sorted(pending)}"
        for k in ready:
            values[k] = env.from_string(values[k]).render(**values)
        pending -= ready
    return values


def _list(pins: dict) -> list[str]:
    """catena_release_images rendered with the given pin map."""
    return yaml.safe_load(_render({**_variables(), "catena_image_pins": pins})["catena_release_images"])


def _role_image_variables() -> set[str]:
    found = set()
    for path in ROLES.glob("*/defaults/main.yml"):
        found |= {k for k in (yaml.safe_load(path.read_text()) or {}) if IMAGE_VAR.match(str(k))}
    for path in ROLES.glob("*/templates/*.compose.yml.j2"):
        found |= set(STACK_IMAGE.findall(path.read_text()))
    return found - {PANEL}


def _rendered_defaults() -> dict:
    wanted = _role_image_variables()
    values: dict = {"catena_image_pins": {}}
    for path in ROLES.glob("*/defaults/main.yml"):
        values.update({k: v for k, v in (yaml.safe_load(path.read_text()) or {}).items()
                       if str(k).removesuffix("_tag") in wanted})
    return _render(values)


def test_the_scan_finds_the_roles_images():
    assert {"keycloak_image", "keycloak_config_cli_image", "oauth2_proxy_image"} <= _role_image_variables()


def test_every_image_a_role_defines_or_a_stack_names_is_listed():
    values = _rendered_defaults()
    listed = _list({})
    missing = [f"{var} = {values[var]}" for var in sorted(_role_image_variables())
               if values[var] not in listed]
    assert not missing, f"release_images.yml does not list: {missing}"


def test_the_list_holds_nothing_a_role_does_not_deploy():
    values = _rendered_defaults()
    deployed = {values[var] for var in _role_image_variables()}
    assert set(_list({})) == deployed


def test_a_pin_replaces_the_floor_in_the_list():
    floor = _rendered_defaults()["oauth2_proxy_image"]
    repository, tag = floor.rsplit(":", 1)
    pinned = f"{repository}:{re.sub(r'[0-9]+[.][0-9]+[.][0-9]+', '99.0.0', tag)}"
    out = _list({repository: pinned})
    assert pinned in out
    assert floor not in out
