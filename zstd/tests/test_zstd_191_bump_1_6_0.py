import os
import re

import build_zstd as bz

ZSTD_DIR = os.path.join(os.path.dirname(__file__), "..")
UPSTREAM_1_6_0_SHA256 = "2ba599ae2a257976278e7e71e998433a387bfd18aa7b78678229fd5d84f5e9b8"
UPSTREAM_1_5_7_SHA256 = "eb33e51f49a15e023950cd7825ca74a4a2b43db8354825ac24fc1b7ee09e6fa3"


def read(name):
    with open(os.path.join(ZSTD_DIR, name)) as f:
        return f.read()


class TestBumpTo160:
    def test_version_file_says_1_6_0(self):
        assert read("VERSION").strip() == "1.6.0"
        assert bz.read_version() == "1.6.0"

    def test_1_6_0_is_pinned_to_the_upstream_digest(self):
        assert bz.source_sha256("1.6.0") == UPSTREAM_1_6_0_SHA256

    def test_1_5_7_stays_pinned(self):
        assert bz.source_sha256("1.5.7") == UPSTREAM_1_5_7_SHA256

    def test_source_url_and_tag_for_1_6_0(self):
        assert bz.source_url("1.6.0") == (
            "https://github.com/facebook/zstd/releases/download/v1.6.0/zstd-1.6.0.tar.gz"
        )
        assert bz.release_tag("1.6.0") == "zstd-1.6.0"

    def test_release_notes_carry_the_1_6_0_digest(self):
        notes = bz.release_notes("1.6.0")
        assert UPSTREAM_1_6_0_SHA256 in notes
        assert "zstd-1.6.0.tar.gz" in notes

    def test_dockerfile_builds_1_6_0_and_smoke_tests_it(self):
        df = bz.make_dockerfile("1.6.0", "amd64", "linux")
        assert UPSTREAM_1_6_0_SHA256 in df
        assert "sh /tmp/smoke.sh /staging 1.6.0 so" in df
        assert "libzstd.so.1.6.0" in df

    def test_readme_states_1_6_0(self):
        readme = read("README.md")
        assert "**1.6.0**" in readme
        assert not re.search(r"currently says \*\*1\.5\.7\*\*", readme)
        assert "libzstd.so.1.6.0" in readme
        assert "zstd-1.6.0" in readme
