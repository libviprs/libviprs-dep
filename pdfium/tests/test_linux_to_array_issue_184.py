"""Issue #184: the linux static pass of chromium/82xx stops in fx_unicode.cpp.

8212's `core/fxcrt/fx_unicode.cpp` builds its 65536-entry Unicode tables
with `std::to_array<uint16_t>({...})`. The static pass compiles against the
system libstdc++ (so Rust consumers can resolve std:: symbols), and Chromium's
clang turns libstdc++'s `__to_array` over a 65536-element pack into a
zero-length array: `no matching function for call to '__to_array'`, then
`constexpr variable 'kTextLayoutCodeProperties' must be initialized by a
constant expression`. Chromium's own libc++ is not affected, which is why
upstream never sees it.

`patches/linux.py --mode base` has to put the tables back in the form 8085
used, a plain `constexpr uint16_t NAME[] = {...};` read through
`std::size(NAME)`, which needs no pack expansion at all.
"""

import subprocess
import sys
from pathlib import Path

PATCH = Path(__file__).resolve().parent.parent / "patches" / "linux.py"

# The shape of chromium/8212's fx_unicode.cpp, cut down to the three tables
# and every line that reads them.
FX_UNICODE_8212 = """\
#include <array>

constexpr auto kTextLayoutCodeProperties = std::to_array<uint16_t>({
#include "core/fxcrt/fx_ucddata.inc"  // NOLINT(build/include)
});
#undef CHARPROP____

static_assert(kTextLayoutCodeProperties.size() == 65536, "missing characters");

std::optional<uint16_t> GetUnicodeProperties(wchar_t wch) {
  size_t idx = static_cast<size_t>(wch);
  if (idx < kTextLayoutCodeProperties.size()) {
    return kTextLayoutCodeProperties[idx];
  }
  return std::nullopt;
}

constexpr auto kExtendedTextLayoutCodeProperties = std::to_array<uint16_t>({
#include "core/fxcrt/fx_ucddata.inc"  // NOLINT(build/include)
});
static_assert(kExtendedTextLayoutCodeProperties.size() == 65536,
              "missing characters");
  if (idx < kExtendedTextLayoutCodeProperties.size()) {
    return kExtendedTextLayoutCodeProperties[idx];

constexpr auto kFXTextLayoutBidiMirror = std::to_array<uint16_t>({
    0x0029, 0x0028, 0x003E,
});
      mirror == kMirrorMax || mirror < kFXTextLayoutBidiMirror.size(), \\
  return kFXTextLayoutBidiMirror[idx];
"""

NAMES = (
    "kTextLayoutCodeProperties",
    "kExtendedTextLayoutCodeProperties",
    "kFXTextLayoutBidiMirror",
)


def make_tree(tmp_path, fx_unicode=FX_UNICODE_8212):
    (tmp_path / "BUILD.gn").write_text('component("pdfium") {\n}\n')
    (tmp_path / "public").mkdir()
    (tmp_path / "public" / "fpdfview.h").write_text("#define FPDF_EXPORT\n")
    fxcrt = tmp_path / "core" / "fxcrt"
    fxcrt.mkdir(parents=True)
    (fxcrt / "fx_unicode.cpp").write_text(fx_unicode)
    return fxcrt / "fx_unicode.cpp"


def run_patch(tree, mode="base"):
    subprocess.run(
        [sys.executable, str(PATCH), str(tree), "--mode", mode],
        capture_output=True,
        text=True,
        check=True,
    )


def test_issue_184_base_mode_drops_std_to_array_from_fx_unicode(tmp_path):
    cpp = make_tree(tmp_path)
    run_patch(tmp_path)
    text = cpp.read_text()
    assert "std::to_array" not in text
    for name in NAMES:
        assert f"constexpr uint16_t {name}[] = {{" in text
        assert f"{name}.size()" not in text
        assert f"std::size({name})" in text
    assert "});" not in text


def test_issue_184_the_rewrite_is_exactly_the_8085_form(tmp_path):
    cpp = make_tree(tmp_path)
    run_patch(tmp_path)
    expected = (
        FX_UNICODE_8212.replace("constexpr auto ", "constexpr uint16_t ")
        .replace(" = std::to_array<uint16_t>({", "[] = {")
        .replace("\n});", "\n};")
    )
    for name in NAMES:
        expected = expected.replace(f"{name}.size()", f"std::size({name})")
    assert cpp.read_text() == expected


def test_issue_184_a_table_it_cannot_rewrite_fails_the_patch(tmp_path):
    odd = FX_UNICODE_8212 + "constexpr auto kOther = std::to_array<const uint16_t>({\n1,\n});\n"
    make_tree(tmp_path, fx_unicode=odd)
    result = subprocess.run(
        [sys.executable, str(PATCH), str(tmp_path), "--mode", "base"],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "std::to_array" in result.stderr


def test_issue_184_the_size_checks_still_name_65536(tmp_path):
    cpp = make_tree(tmp_path)
    run_patch(tmp_path)
    text = cpp.read_text()
    assert (
        'static_assert(std::size(kTextLayoutCodeProperties) == 65536, "missing characters");'
        in text
    )
    assert "static_assert(std::size(kExtendedTextLayoutCodeProperties) == 65536," in text


def test_issue_184_running_base_twice_is_a_no_op_the_second_time(tmp_path):
    cpp = make_tree(tmp_path)
    run_patch(tmp_path)
    once = cpp.read_text()
    run_patch(tmp_path)
    assert cpp.read_text() == once


def test_issue_184_an_8085_tree_is_left_alone(tmp_path):
    old = "constexpr uint16_t kTextLayoutCodeProperties[] = {\n};\n"
    cpp = make_tree(tmp_path, fx_unicode=old)
    run_patch(tmp_path)
    assert cpp.read_text() == old
