"""Checks that the VERSION file and the git release tags agree.

VERSION is the single source of truth: the app reads it for the Settings
label and the auto-update check. Each release also gets a git tag vX.Y.Z
on the commit where VERSION says X.Y.Z; GitHub Releases are built from
those tags.

Offline: reads only the local repo. The git checks are skipped when git or
the tags are not available (e.g. a zip download or a shallow clone).

Run from repo root: python -m pytest tests/test_version.py -q
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = ROOT / "VERSION"
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


def _parse(version: str) -> tuple[int, int, int]:
    match = SEMVER.match(version)
    assert match, f"{version!r} is not a plain X.Y.Z version"
    return tuple(int(part) for part in match.groups())


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout


def _release_tags() -> list[str]:
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    try:
        tags = _git("tag", "--list", "v*").split()
    except subprocess.CalledProcessError:
        pytest.skip("not a git checkout")
    tags = [t for t in tags if SEMVER.match(t[1:])]
    if not tags:
        pytest.skip("no release tags in this checkout")
    return tags


def test_version_file_is_plain_semver():
    # The update checker compares versions as integer tuples, and Settings
    # shows "v" + the file content: no "v" prefix, no suffix, no newline junk.
    raw = VERSION_FILE.read_text(encoding="utf-8")
    assert raw.strip() == raw.rstrip("\r\n"), "VERSION has stray whitespace"
    _parse(raw.strip())


def test_version_is_not_behind_latest_tag():
    current = _parse(VERSION_FILE.read_text(encoding="utf-8").strip())
    latest = max(_release_tags(), key=lambda t: _parse(t[1:]))
    assert current >= _parse(latest[1:]), (
        f"VERSION ({'.'.join(map(str, current))}) is older than the latest "
        f"release tag {latest}"
    )


def test_each_tag_matches_version_file_at_its_commit():
    mismatches = []
    for tag in _release_tags():
        at_tag = _git("show", f"{tag}:VERSION").strip()
        if at_tag != tag[1:]:
            mismatches.append(f"{tag} points to a commit where VERSION is {at_tag!r}")
    assert not mismatches, "\n".join(mismatches)
