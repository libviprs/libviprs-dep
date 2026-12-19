import os
import re

import build_qpdf as b

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
PUBLISHED = {
    "qpdf-linux-x64.tgz": (
        4449667,
        "0bae279c150324fb0f7f67330573afb0df73924413c581e41d9f88fefb73a0fa",
    ),
    "qpdf-linux-arm64.tgz": (
        4395387,
        "da148e50432855882f721f2d10ee122a023808fa233290ef227c2c9c055ea231",
    ),
    "qpdf-mac-arm64.tgz": (
        3610152,
        "0517736880d486e019de2f290aa3eeaa9be62662c7186680322a2779caa80e76",
    ),
}


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def current_tag():
    return b.release_tag(b.read_version(), b.read_revision())


def rows(text):
    pattern = re.compile(
        r"\| \[`(?P<name>qpdf-[a-z0-9-]+\.tgz)`\]\("
        r"https://github\.com/libviprs/libviprs-dep/releases/download/"
        r"(?P<tag>[^/\s]+)/(?P=name)\) \| (?P<size>\d+) \| `(?P<sha>[0-9a-f]{64})` \|"
    )
    return [m.groupdict() for m in pattern.finditer(text)]


def test_readme_has_a_row_for_every_current_archive():
    found = {r["name"]: r for r in rows(read("qpdf", "README.md")) if r["tag"] == current_tag()}
    assert set(found) == set(PUBLISHED)


def test_rows_carry_the_published_size_and_digest():
    found = {r["name"]: r for r in rows(read("qpdf", "README.md")) if r["tag"] == current_tag()}
    for name, (size, sha) in PUBLISHED.items():
        assert int(found[name]["size"]) == size
        assert found[name]["sha"] == sha


def test_readme_no_longer_says_the_release_is_a_draft():
    text = read("qpdf", "README.md")
    assert "once the draft release has been reviewed" not in text
    assert "are listed here, with their sizes and digests, once" not in text


def test_twelve_four_two_rows_are_kept():
    text = read("qpdf", "README.md")
    assert "d1ace474127b6f009d18a34ee48d688b64bb2b439d2ad2478a29016d5137aaf2" in text


def test_latest_alias_examples_name_the_newest_tag():
    text = read("qpdf", "README.md")
    section = text[text.index("## The qpdf-latest alias") :]
    section = section[: section.index("\n## ", 1)] if "\n## " in section[1:] else section
    assert current_tag() in section
    assert "qpdf-12.4.2-viprs.1" not in section
