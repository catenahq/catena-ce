"""scripts/keycloak_companions.py -- what Renovate's postUpgradeTask moves with a
new Keycloak image tag: the pom's keycloak.version and keycloak-magic-link, and
the keycloak-config-cli tag under the Keycloak major.minor cap. The network is
a dict of canned answers.

Run: uv run pytest tests/unit/test_keycloak_companions.py
"""
from __future__ import annotations

import importlib.util
import json
import shutil
from pathlib import Path

import pytest

ANSIBLE = Path(__file__).resolve().parents[2]
ROLE = ANSIBLE / "reconcile" / "roles" / "keycloak"
MOD_PATH = ANSIBLE / "scripts" / "keycloak_companions.py"

NEW = "26.9.0.1800000000"


@pytest.fixture(scope="module")
def kc():
    spec = importlib.util.spec_from_file_location("keycloak_companions", MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _tree(tmp_path: Path) -> Path:
    for rel in ("defaults/main.yml", "provider/pom.xml"):
        dest = tmp_path / "ansible" / "reconcile" / "roles" / "keycloak" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROLE / rel, dest)
    return tmp_path


def _network(kc, magic="0.97", cli_names=()):
    pages = [{"results": [{"name": n} for n in cli_names[:2]], "next": "page2"},
             {"results": [{"name": n} for n in cli_names[2:]], "next": None}]
    answers = {
        kc.LIBS_POM.format(tag=NEW): f"<p><keycloak-magic-link.version>{magic}</keycloak-magic-link.version></p>",
        kc.CLI_TAGS: json.dumps(pages[0]),
        "page2": json.dumps(pages[1]),
    }
    return lambda url: answers[url]


def _pins(root: Path):
    role = root / "ansible" / "reconcile" / "roles" / "keycloak"
    return (role / "defaults" / "main.yml").read_text(), (role / "provider" / "pom.xml").read_text()


CLI_NAMES = ["latest", "6.6.0-26", "6.6.0-26.8.1", "6.7.0-26.9.0", "6.7.0-26.10.0", "6.5.0-26.9.1", "6.6.0-23.0.7"]


def test_the_new_tag_sets_the_pom_and_picks_the_newest_cli_under_the_cap(kc, tmp_path):
    root = _tree(tmp_path)
    kc.apply(root, NEW, _network(kc, cli_names=CLI_NAMES))
    defaults, pom = _pins(root)
    assert 'keycloak_config_cli_image_tag: "6.7.0-26.9.0"' in defaults
    assert "<keycloak.version>26.9.0</keycloak.version>" in pom
    assert "<artifactId>keycloak-magic-link</artifactId>\n      <version>0.97</version>" in pom


def test_a_minor_with_no_cli_build_keeps_the_trailing_pin(kc, tmp_path):
    root = _tree(tmp_path)
    before, _ = _pins(root)
    kc.apply(root, NEW, _network(kc, cli_names=["latest", "6.7.0-26.10.0", "6.7.0-27.0.0"]))
    defaults, pom = _pins(root)
    assert defaults == before
    assert "<keycloak.version>26.9.0</keycloak.version>" in pom


def test_the_cap_orders_by_cli_version_before_the_keycloak_part(kc):
    names = ["6.6.0-26.9.1", "6.6.1-26.8.0", "6.6.0-26.9.0", "6.7.0-27.0.0"]
    assert kc.config_cli_tag(NEW, names) == "6.6.1-26.8.0"
    assert kc.config_cli_tag("26.9.0.1", ["6.6.0-26.9.0", "6.6.0-26.9.1"]) == "6.6.0-26.9.1"
    assert kc.config_cli_tag(NEW, ["latest", "6.6.0-26"]) is None


def test_a_page_of_tags_that_never_ends_is_an_error(kc):
    page = json.dumps({"results": [], "next": "again"})
    with pytest.raises(SystemExit):
        kc.cli_tag_names(lambda url: page)


def test_a_libs_pom_without_the_magic_link_stops(kc, tmp_path):
    with pytest.raises(SystemExit):
        kc.magic_link_version(NEW, lambda url: "<project/>")


def test_a_failed_fetch_changes_nothing(kc, tmp_path):
    root = _tree(tmp_path)
    before = _pins(root)

    def down(url):
        raise OSError("network down")

    with pytest.raises(OSError):
        kc.apply(root, NEW, down)
    assert _pins(root) == before


def test_a_tag_that_is_not_a_build_tag_is_refused(kc, tmp_path):
    with pytest.raises(SystemExit):
        kc.apply(_tree(tmp_path), "26.9.0", lambda url: "")
