import os
import re

import build_acadsharp as ba
from g13_support import shim_digest

ACAD_DIR = os.path.join(os.path.dirname(__file__), "..")
REPO_DIR = os.path.join(ACAD_DIR, "..")

UPSTREAM_3_8_67_SHA256 = "66bae81c105a0df20687b8e98bc5854e5a182004626c7bd13a0b279deb1c54cb"
UPSTREAM_3_8_67_COMMIT = "53abe12d6cea66b2eacab89eaf5da79cc68ef148"
CSUTILITIES_3_8_67_COMMIT = "19ed548e34623a07cc440bb1dae080cd94e6b076"
NEW_VERSION = "3.8.67-viprs.1"
PUBLISHED_VERSION = "3.7.1-viprs.3"


def read(*parts):
    with open(os.path.join(*parts), encoding="utf-8") as f:
        return f.read()


class TestVersion:
    def test_version_file_says_3_8_67_viprs_1(self):
        assert read(ACAD_DIR, "VERSION").strip() == NEW_VERSION
        assert ba.read_version() == NEW_VERSION

    def test_revision_is_reset_to_one(self):
        assert ba.split_version(ba.read_version()) == ("3.8.67", "1")

    def test_release_tag_is_the_one_the_issue_names(self):
        assert ba.release_tag(ba.read_version()) == "acadsharp-3.8.67-viprs.1"


class TestUpstreamPin:
    def test_source_url_points_at_the_v3_8_67_tag(self):
        assert ba.source_url("3.8.67") == (
            "https://github.com/DomCR/ACadSharp/archive/refs/tags/v3.8.67.tar.gz"
        )

    def test_tarball_digest_is_pinned(self):
        assert ba.SOURCE_SHA256["3.8.67"] == UPSTREAM_3_8_67_SHA256
        assert ba.source_sha256("3.8.67") == UPSTREAM_3_8_67_SHA256

    def test_upstream_commit_is_pinned(self):
        assert ba.SOURCE_COMMIT["3.8.67"] == UPSTREAM_3_8_67_COMMIT
        assert ba.source_commit("3.8.67") == UPSTREAM_3_8_67_COMMIT

    def test_csutilities_submodule_commit_follows_the_tag(self):
        assert ba.CSUTILITIES_COMMIT == CSUTILITIES_3_8_67_COMMIT

    def test_the_3_7_1_pins_are_dropped(self):
        assert set(ba.SOURCE_SHA256) == {"3.8.67"}
        assert set(ba.SOURCE_COMMIT) == {"3.8.67"}


class TestShimPin:
    def test_new_version_has_a_row_that_is_the_tree(self):
        assert ba.SHIM_DIGESTS[NEW_VERSION] == shim_digest()
        assert ba.packaged_shim_digest(NEW_VERSION) == shim_digest()

    def test_published_rows_are_frozen(self):
        assert ba.SHIM_DIGESTS["3.7.1-viprs.1"] == (
            "4d00f97ca7d7e7fdeedece16e5875b30be4b30d0ae6ceaa9f5cf248245b4aa6c"
        )
        assert ba.SHIM_DIGESTS["3.7.1-viprs.2"] == (
            "2538ef7f9486f81e25985a9a090371fa178874137119b0a7379920068548ef25"
        )
        assert ba.SHIM_DIGESTS[PUBLISHED_VERSION] == (
            "0d1d5824c687fc800028a758faeb3e391520b718dabf7a6e612c3ad99a874601"
        )


class TestBuildInputs:
    def test_dockerfile_fetches_and_checks_the_3_8_67_tarball(self):
        text = ba.make_dockerfile(ba.read_version(), "linux", "arm64")
        assert UPSTREAM_3_8_67_SHA256 in text
        assert "v3.8.67.tar.gz" in text
        assert CSUTILITIES_3_8_67_COMMIT in text
        assert "/build/ACadSharp-3.8.67" in text
        assert "3.7.1" not in text

    def test_every_patch_is_still_applied_to_the_3_8_67_tree(self):
        text = ba.make_dockerfile(ba.read_version(), "linux", "arm64")
        names = ba.patch_scripts()
        assert names
        for name in names:
            assert f"RUN python3 /tmp/patches/{name} /build/ACadSharp-3.8.67" in text

    def test_linkinfo_records_the_new_upstream(self):
        info = ba.make_linkinfo(
            "linux",
            "arm64",
            version=ba.read_version(),
            shared_system_libraries=["m", "dl", "pthread"],
            dwg_version_min=1014,
            dwg_version_max=1032,
        )
        assert info["artifact_version"] == NEW_VERSION
        assert info["acadsharp_version"] == "3.8.67"
        assert info["acadsharp_commit"] == UPSTREAM_3_8_67_COMMIT

    def test_release_notes_carry_the_digest_and_commit(self):
        notes = ba.release_notes(ba.read_version())
        assert UPSTREAM_3_8_67_SHA256 in notes
        assert UPSTREAM_3_8_67_COMMIT in notes
        assert "shim revision 1" in notes


class TestDocs:
    def test_readme_states_the_new_version_in_both_places(self):
        readme = read(ACAD_DIR, "README.md")
        assert "it says **3.8.67-viprs.1**" in readme
        assert re.search(r"VERSION\s+# 3\.8\.67-viprs\.1", readme)
        assert "3.7.1-viprs.3**" not in readme

    def test_readme_says_which_archives_exist(self):
        readme = " ".join(read(ACAD_DIR, "README.md").split())
        assert "`acadsharp-3.8.67-viprs.1` is not cut yet" in readme
        assert "`acadsharp-3.7.1-viprs.3`" in readme
        assert "the five archives below are that earlier build" in readme

    def test_readme_does_not_link_archives_that_do_not_exist(self):
        readme = read(ACAD_DIR, "README.md")
        assert "releases/download/acadsharp-3.8.67-viprs.1" not in readme
        assert "releases/tag/acadsharp-3.8.67-viprs.1" not in readme

    def test_manual_says_the_next_revision_is_committed_not_cut(self):
        manual = read(REPO_DIR, "MANUAL.md")
        assert "`acadsharp-3.8.67-viprs.1` is committed and not cut" in manual
        assert "`acadsharp-3.7.1-viprs.3` is cut" in manual

    def test_docs_say_the_release_is_published_live_and_not_as_a_draft(self):
        readme = " ".join(read(ACAD_DIR, "README.md").split())
        manual = " ".join(read(REPO_DIR, "MANUAL.md").split())
        assert "it is not a draft" in readme
        assert "not a draft (no `--draft`, so it is live at once)" in manual
        workflow = read(REPO_DIR, ".github", "workflows", "release-acadsharp.yml")
        assert "--draft" not in workflow

    def test_every_example_version_in_the_manual_and_the_driver_is_buildable(self):
        manual = read(REPO_DIR, "MANUAL.md")
        driver = read(ACAD_DIR, "build_acadsharp.py")
        examples = re.findall(r"(?:throwaway \(`|e\.g\. `)(\d+\.\d+\.\d+)-viprs\.\d+", manual)
        examples += re.findall(r"e\.g\. (\d+\.\d+\.\d+)-viprs\.\d+", driver)
        examples += re.findall(r"--version (\d+\.\d+\.\d+)-viprs\.\d+", driver)
        assert examples
        for upstream in examples:
            assert (
                upstream in ba.SOURCE_SHA256
            ), f"{upstream} is shown as an example and is not pinned"
