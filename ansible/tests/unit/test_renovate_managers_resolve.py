"""Every Renovate manager and scanctl image pin still finds the pin it tracks.

A regex manager fails silently in both directions that matter: a path that
does not resolve extracts nothing, and a resolving path whose pin has changed
shape extracts nothing either. Renovate treats neither as an error. The
dependency stops appearing, no PR is opened for it again, and the pin sits
frozen looking exactly like a pin nobody needs to move.

Two breaks reach it. A role directory that moves takes every manager anchored
on the old path with it, all at once. A pin that changes shape in place -- a
scalar folded into a Jinja expression, a variable renamed -- takes only its
own, which is harder to notice.

scanctl's image_pins are the list of every image pin this repo ships: scanctl
scans them, and the catena-admin update engine's repository job (ops
bump_versions.py) moves them. A pin that stops resolving is an image nothing
scans and nothing updates. scanctl fails its own run on an unresolvable pin;
this asserts the same thing where it is cheap to fix, and covers the Renovate
half, which has no such gate.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
RENOVATE = REPO / "renovate.json"
SCANCTL = REPO / "scanctl.yml"


def _managers() -> list[dict]:
    return json.loads(RENOVATE.read_text()).get("customManagers") or []


def _pin_file(manager: dict) -> Path:
    """The single file a manager's managerFilePatterns anchors on.

    Every manager here uses one fully-anchored literal path rather than a
    glob, which is what makes the file resolvable from the pattern.
    """
    patterns = manager["managerFilePatterns"]
    assert len(patterns) == 1, f"expected one pattern, got {patterns}"
    rel = patterns[0].strip("/").lstrip("^").rstrip("$").replace("\\.", ".")
    assert "*" not in rel, f"glob patterns are not resolvable here: {rel}"
    return REPO / rel


def _name(manager: dict) -> str:
    """The default apps' manager takes each dependency's name from the file."""
    return manager.get("depNameTemplate") or manager["packageNameTemplate"]


@pytest.mark.parametrize("manager", _managers(), ids=_name)
def test_the_manager_points_at_a_file_that_exists(manager):
    path = _pin_file(manager)
    assert path.is_file(), (
        f"{_name(manager)}: {path.relative_to(REPO)} does not "
        "exist, so this manager extracts nothing and Renovate opens no PR "
        "for it -- indistinguishable from an up-to-date pin")


@pytest.mark.parametrize("manager", _managers(), ids=_name)
def test_the_manager_extracts_a_current_value(manager):
    """Python's re wants (?P<name>...); Renovate's Go RE2 wants (?<name>...).
    The syntaxes are otherwise the same for what these patterns use."""
    path = _pin_file(manager)
    if not path.is_file():
        pytest.skip("no such pin file; the sibling test reports it")
    text = path.read_text()
    found: list[str] = []
    for pattern in manager["matchStrings"]:
        found += re.findall(pattern.replace("(?<", "(?P<"), text)
    assert found, (
        f"{_name(manager)}: no matchString matched "
        f"{_pin_file(manager).relative_to(REPO)}. The pin changed shape and "
        "this manager has stopped tracking it.")


def _re(pattern: str) -> re.Pattern:
    return re.compile(pattern.replace("(?<", "(?P<"))


def _manager(package: str) -> dict:
    return next(m for m in _managers() if m["packageNameTemplate"] == package)


def _versioning(manager: dict) -> re.Pattern:
    template = manager["versioningTemplate"]
    assert template.startswith("regex:")
    return _re(template[len("regex:"):])


def test_each_default_apps_tag_is_extracted_under_its_own_app_name():
    """One manager serves every entry: the name before the slash is the
    dependency, and extractVersion keeps that app's tags and no other's."""
    manager = _manager("https://github.com/catenahq/catena-templates")
    text = (REPO / "ansible/playbooks/group_vars/all/main.yml").read_text()
    found = _re(manager["matchStrings"][0]).findall(text)
    apps = yaml.safe_load(text)["default_apps"]
    assert found and [f"{n}/{v}" for n, v in found] == [a["tag"] for a in apps]
    for app, version in found:
        extract = _re(manager["extractVersionTemplate"].replace("{{{depName}}}", app))
        assert extract.match(f"{app}/{version}").group("version") == version
        assert not extract.match(f"other/{version}")
        assert _versioning(manager).match(version), f"{app}/{version} is not <version>-<revision>"


def test_the_versioning_of_each_pin_reads_the_pin_it_follows():
    values = {
        "quay.io/phasetwo/phasetwo-keycloak": ("ansible/reconcile/roles/keycloak/defaults/main.yml",
                                               "keycloak_image_tag"),
        "adorsys/keycloak-config-cli": ("ansible/reconcile/roles/keycloak/defaults/main.yml",
                                        "keycloak_config_cli_image_tag"),
        "quay.io/oauth2-proxy/oauth2-proxy": ("ansible/reconcile/roles/oauth2_proxy/defaults/main.yml",
                                              "oauth2_proxy_image_tag"),
    }
    for package, (rel, key) in values.items():
        pin = yaml.safe_load((REPO / rel).read_text())[key]
        assert _versioning(_manager(package)).match(pin), f"{key} {pin} does not fit its versioning"


def test_the_keycloak_pin_orders_builds_of_one_version_by_their_build_time():
    versioning = _versioning(_manager("quay.io/phasetwo/phasetwo-keycloak"))
    older, newer = (versioning.match(f"26.8.2.{t}").groupdict() for t in (1796280215, 1796857876))
    assert older["patch"] == newer["patch"] and int(older["build"]) < int(newer["build"])
    assert not versioning.match("26.8.2"), "the re-pushed plain tag is not a pin"


def test_the_config_cli_compatibility_is_the_keycloak_major_minor():
    versioning = _versioning(_manager("adorsys/keycloak-config-cli"))
    assert versioning.match("6.6.0-26.8.1").group("compatibility") == "26.8"
    assert not versioning.match("6.6.0-26")


def test_the_keycloak_script_is_the_command_the_pin_runs_after_a_move():
    rules = json.loads(RENOVATE.read_text())["packageRules"]
    [rule] = [r for r in rules if "postUpgradeTasks" in r]
    tasks = rule["postUpgradeTasks"]
    assert tasks["commands"] == ["python3 ansible/scripts/keycloak_companions.py"]
    assert tasks["installTools"] == {"python": {}}
    assert rule["automerge"] is False, "a branch whose task failed would merge itself"
    assert (REPO / "ansible/scripts/keycloak_companions.py").is_file()
    for rel in tasks["fileFilters"]:
        assert (REPO / rel).is_file(), rel


def test_the_poms_keycloak_and_magic_link_versions_have_one_writer():
    """The script sets them with the image; the maven manager must not."""
    rules = json.loads(RENOVATE.read_text())["packageRules"]
    off = [r for r in rules if r.get("enabled") is False and r.get("matchDatasources") == ["maven"]]
    names = {n for r in off for n in r["matchPackageNames"]}
    assert {"org.keycloak:**", "io.phasetwo.keycloak:keycloak-magic-link"} <= names


def _image_pins() -> list[dict]:
    return yaml.safe_load(SCANCTL.read_text()).get("image_pins") or []


def _pin_id(pin: dict) -> str:
    return pin.get("repo") or Path(pin["file"]).parent.parent.name


@pytest.mark.parametrize("pin", _image_pins(), ids=_pin_id)
def test_the_scanctl_image_pin_resolves_a_ref(pin):
    """One capturing group, yielding either a whole <repo>:<tag> or -- when
    `repo` is set -- the tag that completes it. scanctl fails the run on a pin
    that matches nothing, so this is the same assertion made where the pin is
    cheap to fix rather than after a red CI run."""
    path = REPO / pin["file"]
    assert path.is_file(), (
        f"{_pin_id(pin)}: file {pin['file']} does not exist, so this image "
        "is never scanned")
    rx = re.compile(pin["pattern"])
    assert rx.groups == 1, (
        f"{_pin_id(pin)}: pattern {pin['pattern']!r} has {rx.groups} groups, "
        "scanctl needs exactly 1")
    found = rx.findall(path.read_text())
    assert found, (
        f"{_pin_id(pin)}: pattern {pin['pattern']!r} matched nothing in "
        f"{pin['file']}. The pin changed shape and this image has stopped "
        "being scanned.")
    for value in found:
        ref = f"{pin['repo']}:{value}" if pin.get("repo") else value
        assert ":" in ref and not ref.endswith(":"), (
            f"{_pin_id(pin)}: resolved {ref!r}, which is not a <repo>:<tag>")


def test_every_pinned_image_the_repo_ships_is_scanned():
    """A role default that pins an image nothing lists here is an image on
    every client host that no scan looks at. The absent ones are absent on
    purpose: the tier-1 control plane and cloudflared are pinned in
    catena-admin and scanned there, against the tags the host actually reads,
    and the default app (Beszel) is pinned in the
    catalog and scanned by its CI.
    """
    declared = {p["repo"] for p in _image_pins() if p.get("repo")}
    for repo in (
        "quay.io/phasetwo/phasetwo-keycloak",
        "adorsys/keycloak-config-cli",
        "quay.io/oauth2-proxy/oauth2-proxy",
    ):
        assert repo in declared, f"{repo} is unscanned again: {sorted(declared)}"
