import os
import re

import build_zstd as b

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
PUBLISHED = {
    "zstd-linux-x64.tgz": (
        800511,
        "0a95c9251c3a9dfd5068a296d48bea9573121de9e6e215c91191438a50837af4",
    ),
    "zstd-linux-arm64.tgz": (
        756293,
        "6ea98ae960b7c0a674702b6875eac561397d99e8b3b794d68f8bbed4e3dd4e2b",
    ),
    "zstd-musl-x64.tgz": (
        824779,
        "876fb9f7a731d16d576701feb1c1e93cac6743f91776cad96b6cf1d1d4d5b56b",
    ),
    "zstd-musl-arm64.tgz": (
        789923,
        "c81d9741a4643d918570830d4aeece0ab7f9fb300a960f7b01cd77929d703a4a",
    ),
    "zstd-mac-arm64.tgz": (
        580054,
        "533f3f761aedab870e0053d4d3118f3be267954e554ca1caa6cfd9614a47d44a",
    ),
    "zstd-mac-x64.tgz": (
        703149,
        "5cc14873bfcfa4c0e6148648af9f629f5d82b049e9b8951812b57fd4687f6080",
    ),
}


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def rows(text):
    pattern = re.compile(
        r"\| \[`(?P<name>zstd-[a-z0-9-]+\.tgz)`\]\("
        r"https://github\.com/libviprs/libviprs-dep/releases/download/"
        r"(?P<tag>[^/\s]+)/(?P=name)\) \| (?P<size>\d+) \| `(?P<sha>[0-9a-f]{64})` \|"
    )
    return [m.groupdict() for m in pattern.finditer(text)]


def test_readme_has_a_row_for_all_six_archives():
    tag = "zstd-" + b.read_version()
    found = {r["name"]: r for r in rows(read("zstd", "README.md")) if r["tag"] == tag}
    assert set(found) == set(PUBLISHED)


def test_rows_carry_the_published_size_and_digest():
    tag = "zstd-" + b.read_version()
    found = {r["name"]: r for r in rows(read("zstd", "README.md")) if r["tag"] == tag}
    for name, (size, sha) in PUBLISHED.items():
        assert int(found[name]["size"]) == size
        assert found[name]["sha"] == sha


def test_zstd_readme_does_not_claim_the_release_is_missing():
    text = read("zstd", "README.md")
    assert "No archives are published yet" not in text
    assert "is not yet, so" not in text
    assert "There is no `zstd-1.6.0` release on this repo" not in text


def test_root_readme_and_manual_do_not_claim_the_release_is_missing():
    for name in ("README.md", "MANUAL.md"):
        text = read(name)
        assert "`zstd-1.6.0` is not yet" not in text
        assert "There is no `zstd-1.6.0` release yet" not in text
        assert "it cuts `zstd-1.6.0`" not in text.replace("\n", " ")
