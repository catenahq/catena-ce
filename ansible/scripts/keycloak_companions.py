#!/usr/bin/env python3
"""Move what is tied to the Keycloak image pin when Renovate moves the pin.

Renovate runs it as a postUpgradeTask of the keycloak_image_tag update
(renovate.json), in the repository root, after it has written the new tag:

    python3 ansible/scripts/keycloak_companions.py

It reads keycloak_image_tag from the role's defaults and sets, from that tag:

- keycloak.version of the extension's pom: the tag's first three parts;
- the keycloak-magic-link version of the pom: the one the Phase Two image
  carries, read from libs/pom.xml of the phasetwo-containers tag v<tag>;
- keycloak_config_cli_image_tag: the newest adorsys/keycloak-config-cli tag
  <cli-version>-<kc-version> whose Keycloak part is not above the tag's
  major.minor. When adorsys has no build for that minor the pin keeps the
  trailing one.

This runs on the Renovate runner, never on a server. A fetch that fails, or a
pin that does not match exactly once, exits non-zero and writes nothing.
"""
from __future__ import annotations

import json
import re
import sys
import urllib.request
from pathlib import Path

TAG = re.compile(r"^(\d+)\.(\d+)\.(\d+)\.(\d+)$")
CLI_TAG = re.compile(r"^(\d+)\.(\d+)\.(\d+)-(\d+)\.(\d+)\.(\d+)$")

ROLE = Path("ansible/reconcile/roles/keycloak")
DEFAULTS = ROLE / "defaults" / "main.yml"
POM = ROLE / "provider" / "pom.xml"

LIBS_POM = "https://raw.githubusercontent.com/p2-inc/phasetwo-containers/v{tag}/libs/pom.xml"
# Docker Hub answers an anonymous request for a page past the tenth with 403,
# so the listing is filtered by name on the server and capped at ten pages.
CLI_TAGS = "https://hub.docker.com/v2/repositories/adorsys/keycloak-config-cli/tags?page_size=100&name=-{major}."
MAX_PAGES = 10


def fetch(url: str) -> str:
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read().decode()


def magic_link_version(tag: str, get=fetch) -> str:
    found = re.search(r"<keycloak-magic-link\.version>([\d.]+)</keycloak-magic-link\.version>",
                      get(LIBS_POM.format(tag=tag)))
    if not found:
        raise SystemExit(f"libs/pom.xml of phasetwo-containers v{tag} has no keycloak-magic-link.version")
    return found.group(1)


def cli_tag_names(major: int, get=fetch) -> list[str]:
    """The tags whose name holds `-<major>.`, over at most MAX_PAGES pages."""
    names: list[str] = []
    url: str | None = CLI_TAGS.format(major=major)
    for _ in range(MAX_PAGES):
        page = json.loads(get(url))
        names += [t["name"] for t in page["results"]]
        url = page.get("next")
        if not url:
            return names
    raise SystemExit(f"adorsys/keycloak-config-cli lists more than {MAX_PAGES} pages of tags for -{major}.")


def config_cli_tag(tag: str, names: list[str]) -> str | None:
    """The newest cli build whose Keycloak major.minor is at most the tag's."""
    cap = tuple(int(p) for p in tag.split(".")[:2])
    builds = []
    for name in names:
        found = CLI_TAG.match(name)
        if found:
            parts = tuple(int(p) for p in found.groups())
            if parts[3:5] <= cap:
                builds.append((parts, name))
    return max(builds)[1] if builds else None


def newest_config_cli_tag(tag: str, get=fetch) -> str | None:
    """Looks in the tag's Keycloak major, then in each major below it."""
    for major in range(int(tag.split(".")[0]), 0, -1):
        found = config_cli_tag(tag, cli_tag_names(major, get))
        if found:
            return found
    return None


def _replace_one(text: str, pattern: str, value: str, what: str) -> str:
    new, count = re.subn(pattern, lambda m: m.group(1) + value + m.group(2), text)
    if count != 1:
        raise SystemExit(f"{what}: expected one match, found {count}")
    return new


def image_tag(defaults_text: str) -> str:
    found = re.search(r'^keycloak_image_tag: "([^"]+)"', defaults_text, re.M)
    if not found or not TAG.match(found.group(1)):
        raise SystemExit("keycloak_image_tag is not a Phase Two image tag")
    return found.group(1)


def apply(root: Path, get=fetch) -> None:
    defaults_file, pom_file = root / DEFAULTS, root / POM
    defaults = defaults_file.read_text()
    tag = image_tag(defaults)
    magic = magic_link_version(tag, get)
    cli = newest_config_cli_tag(tag, get)
    pom = _replace_one(pom_file.read_text(), r"(<keycloak\.version>)[\d.]+(</keycloak\.version>)",
                       ".".join(tag.split(".")[:3]), "keycloak.version")
    pom = _replace_one(
        pom, r"(<artifactId>keycloak-magic-link</artifactId>\s*<version>)[\d.]+(</version>)",
        magic, "keycloak-magic-link version")
    if cli:
        defaults = _replace_one(defaults, r'(keycloak_config_cli_image_tag: ")[^"]+(")', cli,
                                "keycloak_config_cli_image_tag")
    pom_file.write_text(pom)
    defaults_file.write_text(defaults)


if __name__ == "__main__":
    if len(sys.argv) != 1:
        raise SystemExit("usage: keycloak_companions.py (no argument; reads keycloak_image_tag)")
    apply(Path.cwd())
