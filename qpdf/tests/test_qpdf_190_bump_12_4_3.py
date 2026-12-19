import build_qpdf as b

UPSTREAM_SHA256 = "c65364f01a47bdbbe3347288fcb47974138192b780827ef815fc677429733563"


def test_version_is_12_4_3():
    assert b.read_version() == "12.4.3"


def test_revision_is_reset_to_zero():
    assert b.read_revision() == 0


def test_release_tag_has_no_revision_suffix():
    assert b.release_tag(b.read_version(), b.read_revision()) == "qpdf-12.4.3"


def test_source_digest_is_pinned_for_12_4_3():
    assert b.SOURCE_SHA256["12.4.3"] == UPSTREAM_SHA256
    assert b.source_sha256("12.4.3") == UPSTREAM_SHA256


def test_previous_digest_is_kept():
    assert b.SOURCE_SHA256["12.4.2"] == (
        "8a58af5b6141319287c1883bec8bd1bd545b7567b7fc5e6ce5d25a1c85f36397"
    )


def test_dockerfile_for_current_version_pins_the_12_4_3_digest():
    text = b.make_dockerfile(b.read_version(), "amd64", "linux")
    assert UPSTREAM_SHA256 in text
    assert "qpdf-12.4.3.tar.gz" in text


def test_source_url_points_at_the_12_4_3_release():
    assert b.source_url("12.4.3") == (
        "https://github.com/qpdf/qpdf/releases/download/v12.4.3/qpdf-12.4.3.tar.gz"
    )

