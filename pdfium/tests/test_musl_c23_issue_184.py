"""Issue #184: musl builds of chromium/82xx stop at `-std=c23`.

From the 82xx branches Chromium's `build/config/compiler/BUILD.gn` passes
`-std=c23` to every C compile on non-Windows targets. The musl lane
compiles with the musl-cross-make gcc, which predates that spelling and
refuses it (`unrecognized command-line option '-std=c23'; did you mean
'-std=c2x'?`), so the static pass dies on the first brotli file.

`patches/musl.py` has to rewrite the flag to `-std=c2x`, and nothing more.
bblanchon/pdfium-binaries also redefines `__STDC_VERSION__` to the C23 value,
and on musl/x64 that breaks nasm: its `compiler.h` skips `<stdbool.h>`
whenever `__STDC_VERSION__ >= 202311L` because C23 makes `bool` a
keyword, which gcc 11 in `-std=c2x` mode does not, so every nasm file dies
on `unknown type name 'bool'`. These tests run the patch script on a
miniature tree holding the real block from chromium/8212.
"""

import subprocess
import sys
from pathlib import Path

PATCH = Path(__file__).resolve().parent.parent / "patches" / "musl.py"

# Verbatim from build/config/compiler/BUILD.gn at the build revision
# chromium/8212 pins (25b83e4e).
C23_BLOCK = """\
  } else {
    cflags_c += [ "-std=c23" ]

    if (use_cxx23) {
      cflags_cc += [ "-std=c++23" ]
    } else {
      cflags_cc += [ "-std=c++20" ]
    }
  }
"""

FPDFVIEW = """\
#if defined(COMPONENT_BUILD)
// FPDF_EXPORT
#define FPDF_EXPORT __attribute__((visibility("default")))
#else
#define FPDF_EXPORT
#endif  // defined(COMPONENT_BUILD)
"""


def make_tree(tmp_path, compiler_gn=C23_BLOCK):
    (tmp_path / "BUILD.gn").write_text('component("pdfium") {\n}\n')
    (tmp_path / "public").mkdir()
    (tmp_path / "public" / "fpdfview.h").write_text(FPDFVIEW)
    compiler = tmp_path / "build" / "config" / "compiler"
    compiler.mkdir(parents=True)
    (compiler / "BUILD.gn").write_text(compiler_gn)
    return compiler / "BUILD.gn"


def run_patch(tree, mode="base"):
    return subprocess.run(
        [sys.executable, str(PATCH), str(tree), "--mode", mode],
        capture_output=True,
        text=True,
        check=True,
    )


def test_issue_184_base_mode_replaces_c23_for_musl_gcc(tmp_path):
    compiler_gn = make_tree(tmp_path)
    run_patch(tmp_path)
    text = compiler_gn.read_text()
    assert '"-std=c23"' not in text, (
        "musl.py --mode base left -std=c23 in build/config/compiler/BUILD.gn, "
        "which the musl-cross-make gcc rejects"
    )
    assert 'cflags_c += [ "-std=c2x" ]' in text


def test_issue_184_stdc_version_is_left_to_the_compiler(tmp_path):
    compiler_gn = make_tree(tmp_path)
    run_patch(tmp_path)
    assert "__STDC_VERSION__" not in compiler_gn.read_text(), (
        "redefining __STDC_VERSION__ to 202311L makes nasm skip <stdbool.h> under a gcc "
        "that has no bool keyword, which is what broke musl/x64"
    )


def test_issue_184_the_cxx_flags_are_left_alone(tmp_path):
    compiler_gn = make_tree(tmp_path)
    run_patch(tmp_path)
    text = compiler_gn.read_text()
    assert 'cflags_cc += [ "-std=c++23" ]' in text
    assert 'cflags_cc += [ "-std=c++20" ]' in text


def test_issue_184_running_base_twice_does_not_stack_the_rewrite(tmp_path):
    compiler_gn = make_tree(tmp_path)
    run_patch(tmp_path)
    once = compiler_gn.read_text()
    run_patch(tmp_path)
    assert compiler_gn.read_text() == once


def test_issue_184_a_branch_without_c23_is_left_alone(tmp_path):
    # 8085 and earlier pass no -std=c23; the patch must not fail on them.
    compiler_gn = make_tree(tmp_path, compiler_gn='cflags_c += [ "-std=c11" ]\n')
    run_patch(tmp_path)
    assert compiler_gn.read_text() == 'cflags_c += [ "-std=c11" ]\n'
