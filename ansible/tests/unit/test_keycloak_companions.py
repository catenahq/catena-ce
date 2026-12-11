"""scripts/keycloak_companions.py -- what Renovate's postUpgradeTask moves with a
new Keycloak image tag: the pom's keycloak.version and keycloak-magic-link, and
the keycloak-config-cli tag under the Keycloak major.minor cap. The network is
a dict of canned answers.

Run: uv run pytest tests/unit/test_keycloak_companions.py
"""
from __future__ import annotations

import importlib.util
import json
import re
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


def _tree(tmp_path: Path, tag: str = NEW) -> Path:
    """The role's two files, with the defaults holding the tag Renovate wrote."""
    for rel in ("defaults/main.yml", "provider/pom.xml"):
        dest = tmp_path / "ansible" / "reconcile" / "roles" / "keycloak" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROLE / rel, dest)
    defaults = tmp_path / "ansible" / "reconcile" / "roles" / "keycloak" / "defaults" / "main.yml"
    defaults.write_text(re.sub(r'(keycloak_image_tag: ")[^"]+', lambda m: m.group(1) + tag,
                               defaults.read_text()))
    return tmp_path


def _network(kc, magic="0.97", cli_names=(), major=26):
    """Docker Hub answers the name filter for `-<major>.` in two pages."""
    pages = [{"results": [{"name": n} for n in cli_names[:2]], "next": "page2"},
             {"results": [{"name": n} for n in cli_names[2:]], "next": None}]
    answers = {
        kc.LIBS_POM.format(tag=NEW): f"<p><keycloak-magic-link.version>{magic}</keycloak-magic-link.version></p>",
        kc.CLI_TAGS.format(major=major): json.dumps(pages[0]),
        "page2": json.dumps(pages[1]),
    }
    empty = json.dumps({"results": [], "next": None})
    return lambda url: answers.get(url, empty)


def _files(root: Path):
    role = root / "ansible" / "reconcile" / "roles" / "keycloak"
    return (role / "defaults" / "main.yml").read_text(), (role / "provider" / "pom.xml").read_text()


CLI_NAMES = ["latest-26.9.0", "6.6.0-26.8.1", "6.7.0-26.9.0", "6.7.0-26.10.0", "6.5.0-26.9.1"]


def test_the_pin_in_the_defaults_sets_the_pom_and_picks_the_newest_cli_under_the_cap(kc, tmp_path):
    root = _tree(tmp_path)
    kc.apply(root, _network(kc, cli_names=CLI_NAMES))
    defaults, pom = _files(root)
    assert 'keycloak_config_cli_image_tag: "6.7.0-26.9.0"' in defaults
    assert f'keycloak_image_tag: "{NEW}"' in defaults
    assert "<keycloak.version>26.9.0</keycloak.version>" in pom
    assert "<artifactId>keycloak-magic-link</artifactId>\n      <version>0.97</version>" in pom


def test_a_minor_with_no_cli_build_keeps_the_trailing_pin(kc, tmp_path):
    root = _tree(tmp_path)
    before, _ = _files(root)
    kc.apply(root, _network(kc, cli_names=["latest-26.10.0", "6.7.0-26.10.0"]))
    defaults, pom = _files(root)
    assert defaults == before
    assert "<keycloak.version>26.9.0</keycloak.version>" in pom


def test_a_major_with_no_cli_build_looks_in_the_major_below(kc, tmp_path):
    root = _tree(tmp_path)
    network = _network(kc, cli_names=[])
    below = json.dumps({"results": [{"name": "6.6.0-25.4.1"}, {"name": "6.5.0-25.4.2"}], "next": None})
    kc.apply(root, lambda url: below if url == kc.CLI_TAGS.format(major=25) else network(url))
    assert 'keycloak_config_cli_image_tag: "6.6.0-25.4.1"' in _files(root)[0]


def test_the_cap_orders_by_cli_version_before_the_keycloak_part(kc):
    names = ["6.6.0-26.9.1", "6.6.1-26.8.0", "6.6.0-26.9.0", "6.7.0-27.0.0"]
    assert kc.config_cli_tag(NEW, names) == "6.6.1-26.8.0"
    assert kc.config_cli_tag("26.9.0.1", ["6.6.0-26.9.0", "6.6.0-26.9.1"]) == "6.6.0-26.9.1"
    assert kc.config_cli_tag(NEW, ["latest", "6.6.0-26"]) is None


def test_the_tag_listing_is_filtered_by_name_on_the_server(kc):
    assert kc.CLI_TAGS.format(major=26).endswith("&name=-26.")


def test_the_tag_listing_stops_at_ten_pages(kc):
    fetched = []

    def endless(url):
        fetched.append(url)
        return json.dumps({"results": [], "next": "again"})

    with pytest.raises(SystemExit):
        kc.cli_tag_names(26, endless)
    assert len(fetched) == 10 == kc.MAX_PAGES


def test_a_listing_that_ends_on_the_tenth_page_is_complete(kc):
    pages = iter([json.dumps({"results": [{"name": "6.6.0-26.8.1"}],
                              "next": "more" if i < 9 else None}) for i in range(10)])
    assert kc.cli_tag_names(26, lambda url: next(pages)) == ["6.6.0-26.8.1"] * 10


def test_a_libs_pom_without_the_magic_link_stops(kc):
    with pytest.raises(SystemExit):
        kc.magic_link_version(NEW, lambda url: "<project/>")


def test_a_failed_fetch_changes_nothing(kc, tmp_path):
    root = _tree(tmp_path)
    before = _files(root)

    def down(url):
        raise OSError("network down")

    with pytest.raises(OSError):
        kc.apply(root, down)
    assert _files(root) == before


def test_a_pin_that_matches_nothing_leaves_both_files_unchanged(kc, tmp_path):
    root = _tree(tmp_path)
    defaults_file = root / "ansible" / "reconcile" / "roles" / "keycloak" / "defaults" / "main.yml"
    defaults_file.write_text(defaults_file.read_text().replace(
        "keycloak_config_cli_image_tag", "keycloak_config_cli_renamed"))
    before = _files(root)
    with pytest.raises(SystemExit):
        kc.apply(root, _network(kc, cli_names=CLI_NAMES))
    assert _files(root) == before


def test_a_defaults_file_without_a_build_tag_is_refused(kc, tmp_path):
    with pytest.raises(SystemExit):
        kc.apply(_tree(tmp_path, tag="26.9.0"), lambda url: "")
