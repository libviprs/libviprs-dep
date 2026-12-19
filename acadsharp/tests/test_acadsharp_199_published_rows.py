import os
import re

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
TAG = "acadsharp-3.8.67-viprs.1"
PUBLISHED = {
    "acadsharp-linux-x64.tgz": (
        "7b1e041a41f5b2f94d80b8bbec1676cc915604d87fe56be5871cff0539ce6181",
        "true",
    ),
    "acadsharp-linux-arm64.tgz": (
        "29ef08b94943bb68c3b7528519b5d4b5bf3be796d966b06e9a6d41484d2604b3",
        "true",
    ),
    "acadsharp-musl-x64.tgz": (
        "e1562dd76aa5018015f4711cabfd23ace4f0ff28600d32dc81fb51d4a8399db6",
        "true",
    ),
    "acadsharp-musl-arm64.tgz": (
        "43fec0159b5873406491aacd736df30aa039975b9bc226a2570733cf00a4fbe0",
        "true",
    ),
    "acadsharp-mac-arm64.tgz": (
        "72b7ba31e8054947199a827a212676718bb3a3f5d8e5e37f1ad7427029b1bbed",
        "false",
    ),
}


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def rows():
    pattern = re.compile(
        r"\[`(?P<name>acadsharp-[a-z0-9-]+\.tgz)`\]\("
        r"https://github\.com/libviprs/libviprs-dep/releases/download/"
        r"(?P<tag>[^/\s]+)/(?P=name)\) \| `[^`]+` \| (?P<static>true|false) \| "
        r"`(?P<sha>[0-9a-f]{64})`"
    )
    return [m.groupdict() for m in pattern.finditer(read("acadsharp", "README.md"))]


def test_version_file_names_the_tag_the_table_links():
    assert read("acadsharp", "VERSION").strip() == TAG[len("acadsharp-") :]


def test_table_links_the_current_release_for_every_archive():
    assert {r["name"]: r["tag"] for r in rows()} == {name: TAG for name in PUBLISHED}


def test_table_carries_the_published_digests_and_static_flags():
    for r in rows():
        assert (r["sha"], r["static"]) == PUBLISHED[r["name"]]


def test_readme_no_longer_says_the_release_is_not_cut():
    text = read("acadsharp", "README.md")
    assert "is not cut yet" not in text
    assert "nobody has cut the release" not in text


def test_manual_no_longer_says_the_release_is_not_cut():
    text = " ".join(read("MANUAL.md").split())
    assert "`acadsharp-3.8.67-viprs.1` is committed and not cut" not in text
    assert "so the README table still describes `viprs.3`" not in text
