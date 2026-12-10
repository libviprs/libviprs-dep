#!/usr/bin/env python3
"""Platform patch for musl (Alpine) PDFium builds.

Mirrors the linux patch's two-mode split so a single checkout yields
both ``libpdfium.a`` and ``libpdfium.so``:

* ``base`` — applied before the static-archive build:
    - ``fpdfview.h``: strip COMPONENT_BUILD guard around FPDF_EXPORT.
    - ``BUILDCONFIG.gn``: declare ``is_musl``, route default toolchain
      to ``//build/toolchain/linux/musl``, disable ``-fstack-protector``.
    - ``third_party/highway/BUILD.gn``: disable ``HWY_AVX3_SPR`` on
      32-bit (otherwise highway emits broken SIMD on musl x86).
    - ``build/config/compiler/BUILD.gn``: ``-std=c23`` -> ``-std=c2x``,
      which the musl-cross-make gcc understands (82xx and later, #184).
    - Install the musl GN toolchain at
      ``build/toolchain/linux/musl/BUILD.gn`` (gcc_toolchain entries for
      x86/x64/arm/arm64 using musl-cross-make prefixes).

  Base mode does NOT touch ``BUILD.gn``. The static archive is produced
  by passing ``pdf_is_complete_lib = true`` via GN args — PDFium's own
  ``BUILD.gn`` handles that flag internally (sets
  ``static_component_type = "static_library"``, ``complete_static_lib
  = true``, and drops the ``thin_archive`` config). The build script
  passes this arg directly, so the patch file doesn't need to.

* ``shared`` — applied on top of ``base``. Rewrites the pristine
  ``component("pdfium")`` to ``shared_library("pdfium")`` in BUILD.gn
  so a second ninja pass yields ``libpdfium.so``.

All patches match bblanchon/pdfium-binaries (patches/musl/).

Usage:
    python3 musl.py /path/to/pdfium [--mode base|shared|all]
"""

import argparse
import re
import sys
from pathlib import Path


def patch_build_gn_shared(pdfium_dir: Path) -> None:
    """Patch BUILD.gn: rewrite pristine ``component("pdfium")`` to shared_library.

    Base mode no longer touches BUILD.gn (the static archive comes from
    the ``pdf_is_complete_lib = true`` GN arg, which PDFium's own
    BUILD.gn handles), so by the time ``shared`` runs the file is still
    in its pristine ``component("pdfium")`` form.
    """
    build_gn = pdfium_dir / "BUILD.gn"
    text = build_gn.read_text()
    updated = text.replace('component("pdfium")', 'shared_library("pdfium")')
    if updated == text:
        print("WARNING: no pdfium target to rewrite in BUILD.gn — already patched?")
        return
    build_gn.write_text(updated)
    print("Applied: BUILD.gn -> shared_library")


def patch_fpdfview_h(pdfium_dir: Path) -> None:
    """Remove the COMPONENT_BUILD guard around FPDF_EXPORT in fpdfview.h."""
    fpdfview = pdfium_dir / "public" / "fpdfview.h"
    text = fpdfview.read_text()

    text = re.sub(
        r"#if defined\(COMPONENT_BUILD\)\s*\n"
        r"(// [^\n]*\n)*",
        "",
        text,
    )

    text = re.sub(
        r"#else\s*\n"
        r"#define FPDF_EXPORT\s*\n"
        r"#endif\s*//\s*defined\(COMPONENT_BUILD\)\s*\n",
        "",
        text,
    )

    fpdfview.write_text(text)
    print("Applied: fpdfview.h -> unconditional FPDF_EXPORT")


def patch_buildconfig_gn(pdfium_dir: Path) -> None:
    """Patch build/config/BUILDCONFIG.gn for musl support.

    - Declare is_musl arg (defaults to false).
    - Route default toolchain to //build/toolchain/linux/musl when is_musl.
    - Disable -fstack-protector under musl.
    """
    buildconfig = pdfium_dir / "build" / "config" / "BUILDCONFIG.gn"
    if not buildconfig.exists():
        print(f"WARNING: {buildconfig} not found — skipping")
        return

    text = buildconfig.read_text()

    # Add is_musl declaration after is_official_build
    if "is_musl" not in text:
        text = text.replace(
            "is_official_build = false",
            "is_official_build = false\n\n  # Use musl instead of glibc\n  is_musl = false",
        )

    # Route toolchain: insert musl check before is_clang check
    toolchain_sections = text.split("_default_toolchain")[1:]
    already_patched = toolchain_sections and "is_musl" in toolchain_sections[0]
    if not already_patched:
        text = text.replace(
            "  if (is_clang) {\n"
            '    _default_toolchain = "//build/toolchain/linux:clang_$target_cpu"',
            "  if (is_musl) {\n"
            '    _default_toolchain = "//build/toolchain/linux/musl:$target_cpu"\n'
            "  } else if (is_clang) {\n"
            '    _default_toolchain = "//build/toolchain/linux:clang_$target_cpu"',
        )

    # Disable -fstack-protector under musl
    if "!is_musl" not in text:
        text = text.replace(
            "} else if (is_posix || is_fuchsia) {",
            "} else if ((is_posix && !is_musl) || is_fuchsia) {",
        )

    buildconfig.write_text(text)
    print("Applied: BUILDCONFIG.gn -> musl support")


def patch_highway_build_gn(pdfium_dir: Path) -> None:
    """Patch third_party/highway/BUILD.gn to disable HWY_AVX3_SPR on 32-bit."""
    highway_gn = pdfium_dir / "third_party" / "highway" / "BUILD.gn"
    if not highway_gn.exists():
        print(f"WARNING: {highway_gn} not found — skipping")
        return

    text = highway_gn.read_text()
    old = 'defines += [ "HWY_BROKEN_TARGETS=(HWY_AVX2|HWY_AVX3)" ]'
    new = 'defines += [ "HWY_BROKEN_TARGETS=(HWY_AVX2|HWY_AVX3|HWY_AVX3_SPR)" ]'

    if new in text:
        print("highway patch already applied — skipping")
        return

    if old not in text:
        print("WARNING: highway HWY_BROKEN_TARGETS line not found — skipping")
        return

    text = text.replace(old, new)
    highway_gn.write_text(text)
    print("Applied: highway BUILD.gn -> disable HWY_AVX3_SPR")


def patch_compiler_build_gn(pdfium_dir: Path) -> None:
    """Patch build/config/compiler/BUILD.gn: -std=c23 -> -std=c2x.

    From the 82xx branches Chromium passes -std=c23 to every C compile on
    non-Windows targets, and the musl-cross-make gcc predates that spelling,
    so the static pass dies on the first C file (#184). -std=c2x is the same
    language mode under its older name. __STDC_VERSION__ is deliberately NOT
    redefined to the C23 value the way bblanchon/pdfium-binaries does: nasm's
    compiler.h then skips <stdbool.h>, expecting the C23 bool keyword that
    gcc 11 does not have, and musl/x64 dies in every nasm file. Branches that
    pass no -std=c23 (8085 and earlier) are left alone.
    """
    compiler_gn = pdfium_dir / "build" / "config" / "compiler" / "BUILD.gn"
    if not compiler_gn.exists():
        print(f"WARNING: {compiler_gn} not found — skipping")
        return

    text = compiler_gn.read_text()
    old = 'cflags_c += [ "-std=c23" ]'
    new = 'cflags_c += [ "-std=c2x" ]'
    if old not in text:
        print("compiler BUILD.gn passes no -std=c23 — skipping")
        return

    compiler_gn.write_text(text.replace(old, new))
    print("Applied: compiler BUILD.gn -> -std=c2x for musl gcc")


def install_musl_toolchain(pdfium_dir: Path) -> None:
    """Install the musl GN toolchain definition."""
    toolchain_dir = pdfium_dir / "build" / "toolchain" / "linux" / "musl"
    toolchain_dir.mkdir(parents=True, exist_ok=True)
    toolchain_gn = toolchain_dir / "BUILD.gn"

    toolchain_gn.write_text("""\
import("//build/toolchain/gcc_toolchain.gni")

gcc_toolchain("x86") {
  toolprefix = "i686-linux-musl-"

  cc = "${toolprefix}gcc"
  cxx = "${toolprefix}g++"

  readelf = "/opt/${toolprefix}cross/bin/${toolprefix}readelf"
  nm = "/opt/${toolprefix}cross/bin/${toolprefix}nm"
  ar = "/opt/${toolprefix}cross/bin/${toolprefix}ar"
  ld = cxx

  extra_ldflags = "-static-libgcc -static-libstdc++"

  toolchain_args = {
    current_cpu = "x86"
    current_os = "linux"

    use_remoteexec = false
    is_clang = false
  }
}

gcc_toolchain("x64") {
  toolprefix = "x86_64-linux-musl-"

  cc = "${toolprefix}gcc"
  cxx = "${toolprefix}g++"

  readelf = "/opt/${toolprefix}cross/bin/${toolprefix}readelf"
  nm = "/opt/${toolprefix}cross/bin/${toolprefix}nm"
  ar = "/opt/${toolprefix}cross/bin/${toolprefix}ar"
  ld = cxx

  extra_ldflags = "-static-libgcc -static-libstdc++"

  toolchain_args = {
    current_cpu = "x64"
    current_os = "linux"

    use_remoteexec = false
    is_clang = false
  }
}

gcc_toolchain("arm") {
  toolprefix = "arm-linux-musleabihf-"

  cc = "${toolprefix}gcc"
  cxx = "${toolprefix}g++"

  readelf = "/opt/${toolprefix}cross/bin/${toolprefix}readelf"
  nm = "/opt/${toolprefix}cross/bin/${toolprefix}nm"
  ar = "/opt/${toolprefix}cross/bin/${toolprefix}ar"
  ld = cxx

  extra_ldflags = "-static-libgcc -static-libstdc++"

  toolchain_args = {
    current_cpu = "arm"
    current_os = "linux"

    use_remoteexec = false
    is_clang = false
  }
}

gcc_toolchain("arm64") {
  toolprefix = "aarch64-linux-musl-"

  cc = "${toolprefix}gcc"
  cxx = "${toolprefix}g++"

  readelf = "/opt/${toolprefix}cross/bin/${toolprefix}readelf"
  nm = "/opt/${toolprefix}cross/bin/${toolprefix}nm"
  ar = "/opt/${toolprefix}cross/bin/${toolprefix}ar"
  ld = cxx

  extra_cxxflags= "-flax-vector-conversions"
  extra_ldflags = "-static-libgcc -static-libstdc++"

  toolchain_args = {
    current_cpu = "arm64"
    current_os = "linux"

    use_remoteexec = false
    is_clang = false
  }
}
""")
    print(f"Installed: {toolchain_gn}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Apply PDFium musl patches.")
    parser.add_argument("pdfium_dir", nargs="?", default=".", help="PDFium source dir")
    parser.add_argument(
        "--mode",
        choices=["base", "shared", "all"],
        default="all",
        help=(
            "base = fpdfview.h + musl toolchain/config setup (static "
            "archive comes from pdf_is_complete_lib GN arg, no BUILD.gn "
            "rewrite needed); shared = rewrite component() to "
            "shared_library (produces libpdfium.so); all = both (default)."
        ),
    )
    args = parser.parse_args()

    pdfium_dir = Path(args.pdfium_dir)
    if not (pdfium_dir / "BUILD.gn").exists():
        print(f"Error: {pdfium_dir}/BUILD.gn not found", file=sys.stderr)
        sys.exit(1)

    if args.mode in ("base", "all"):
        patch_fpdfview_h(pdfium_dir)
        patch_buildconfig_gn(pdfium_dir)
        patch_highway_build_gn(pdfium_dir)
        patch_compiler_build_gn(pdfium_dir)
        install_musl_toolchain(pdfium_dir)
    if args.mode in ("shared", "all"):
        patch_build_gn_shared(pdfium_dir)


if __name__ == "__main__":
    main()
