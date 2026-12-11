"""Issue #184: musl/arm64 builds of chromium/82xx stop in libyuv's NEON code.

From the 82xx branches PDFium builds libyuv, and on arm64 libyuv adds a
`libyuv_neon` target compiled with `-march=armv8-a+dotprod+i8mm` whose
inline assembly uses `udot`. The musl-cross-make toolchain's assembler
refuses it (`selected processor does not support 'udot ...'`), and
`libyuv_sme` asks for an SME `-march` that gcc 11 does not know at all.

bblanchon/pdfium-binaries turns both off for musl/arm64 in its configure
step, and the musl/arm64 Dockerfile has to do the same in both args.gn
files. libyuv keeps its portable C paths, so nothing PDFium renders changes.
"""

import re

import build_pdfium as bp

OFF = ("libyuv_use_neon = false", "libyuv_use_sme = false")


def args_blocks(df):
    return re.findall(r"cat > out/(\w+)/args.gn <<'ARGS'\n(.*?)ARGS\n", df, re.S)


def test_issue_184_musl_arm64_turns_off_libyuv_neon_and_sme_in_both_builds():
    blocks = dict(args_blocks(bp.make_dockerfile("8212", "arm64", "musl")))
    assert set(blocks) == {"Static", "Shared"}
    for name, body in blocks.items():
        for line in OFF:
            assert line in body, f"musl/arm64 {name} args.gn is missing {line!r}"


def test_issue_184_other_cells_keep_libyuv_defaults():
    for plat, arch in (("musl", "amd64"), ("linux", "arm64"), ("linux", "amd64")):
        df = bp.make_dockerfile("8212", arch, plat)
        for line in OFF:
            assert line not in df, f"{plat}/{arch} should not carry {line!r}"
