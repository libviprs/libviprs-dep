#!/usr/bin/env python3
"""Platform patch for Linux PDFium builds.

The patch is split into two modes so a single source checkout can
produce *both* a static archive and a shared library:

* ``base`` — applied before the static-archive build. Modifies only:
    - ``public/fpdfview.h``: strip the ``COMPONENT_BUILD`` guard around
      ``FPDF_EXPORT`` so the public C API always has
      ``visibility("default")``.

  Base mode does NOT touch ``BUILD.gn``. The static archive is produced
  by passing ``pdf_is_complete_lib = true`` via GN args — PDFium's own
  ``BUILD.gn`` handles that flag internally (sets
  ``static_component_type = "static_library"``, ``complete_static_lib
  = true``, and drops the ``thin_archive`` config). The build script
  passes this arg directly, so the patch file doesn't need to.

* ``shared`` — applied on top of ``base`` before the second ninja pass.
  Rewrites the pristine ``component("pdfium")`` to
  ``shared_library("pdfium")`` so the same target now links a ``.so``.
  GN invalidates the target type change and recompiles — acceptable
  cost for a single-source build.

Together this gives us both artifacts from one checkout.

The ``shared`` rewrite matches what bblanchon/pdfium-binaries uses
(shared_library.patch); the fpdfview edit matches public_headers.patch.

Usage:
    python3 linux.py /path/to/pdfium [--mode base|shared|all]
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
    """Remove the COMPONENT_BUILD guard around FPDF_EXPORT in fpdfview.h.

    Before (simplified):
        #if defined(COMPONENT_BUILD)
        // FPDF_EXPORT should be consistent ...
        // template in testing/fuzzers/BUILD.gn.
        #if defined(WIN32)
          ...  // dllexport / dllimport
        #else
          ...  // visibility("default")
        #endif
        #else
        #define FPDF_EXPORT
        #endif  // defined(COMPONENT_BUILD)

    After:
        #if defined(WIN32)
          ...  // dllexport / dllimport
        #else
          ...  // visibility("default")
        #endif
    """
    fpdfview = pdfium_dir / "public" / "fpdfview.h"
    text = fpdfview.read_text()

    # Remove the opening guard and its comment lines
    # Match: #if defined(COMPONENT_BUILD) followed by optional comment lines
    text = re.sub(
        r"#if defined\(COMPONENT_BUILD\)\s*\n"
        r"(// [^\n]*\n)*",
        "",
        text,
    )

    # Remove the #else ... #define FPDF_EXPORT ... #endif block that provides
    # the empty fallback when COMPONENT_BUILD is not defined.
    # This block sits between the platform-specific #endif and the next code.
    text = re.sub(
        r"#else\s*\n"
        r"#define FPDF_EXPORT\s*\n"
        r"#endif\s*//\s*defined\(COMPONENT_BUILD\)\s*\n",
        "",
        text,
    )

    fpdfview.write_text(text)
    print("Applied: fpdfview.h -> unconditional FPDF_EXPORT")


def patch_fx_unicode_to_array(pdfium_dir: Path) -> None:
    """Rewrite fx_unicode.cpp's std::to_array tables back to plain arrays.

    From chromium/82xx ``core/fxcrt/fx_unicode.cpp`` builds its 65536-entry
    tables with ``std::to_array<uint16_t>({...})``. The static pass compiles
    against the system libstdc++, and Chromium's clang turns libstdc++'s
    ``__to_array`` over a 65536-element pack into a zero-length array, so
    the table is not a constant expression and the build stops (#184).
    Base mode runs before both passes, so the shared .so gets the plain
    arrays too, which is harmless. This puts each table back in the form 8085 used,
    ``constexpr uint16_t NAME[] = {...};`` read through ``std::size(NAME)``.
    The bytes are the same; only the container type changes.
    """
    cpp = pdfium_dir / "core" / "fxcrt" / "fx_unicode.cpp"
    if not cpp.exists():
        print(f"WARNING: {cpp} not found — skipping")
        return

    text = cpp.read_text()
    decl = re.compile(
        r"constexpr auto (\w+) = std::to_array<uint16_t>\(\{\n(.*?)\n\}\);",
        re.S,
    )
    names = decl.findall(text)
    if not names:
        print("fx_unicode.cpp has no std::to_array tables — skipping")
        return

    text = decl.sub(r"constexpr uint16_t \1[] = {\n\2\n};", text)
    for name, _ in names:
        text = re.sub(rf"\b{name}\.size\(\)", f"std::size({name})", text)
    if "std::to_array" in text:
        # A table upstream spelled differently would be left half-patched
        # and fail later inside a 30-minute docker build. Say so here.
        sys.exit(f"fx_unicode.cpp still uses std::to_array after the rewrite: {cpp}")
    cpp.write_text(text)
    print(f"Applied: fx_unicode.cpp -> plain arrays ({', '.join(n for n, _ in names)})")


def main() -> None:
    parser = argparse.ArgumentParser(description="Apply PDFium linux patches.")
    parser.add_argument("pdfium_dir", nargs="?", default=".", help="PDFium source dir")
    parser.add_argument(
        "--mode",
        choices=["base", "shared", "all"],
        default="all",
        help=(
            "base = fpdfview.h only (static archive comes from "
            "pdf_is_complete_lib GN arg, no BUILD.gn rewrite needed); "
            "shared = rewrite component() to shared_library (produces "
            "libpdfium.so); all = both in sequence (default)."
        ),
    )
    args = parser.parse_args()

    pdfium_dir = Path(args.pdfium_dir)
    if not (pdfium_dir / "BUILD.gn").exists():
        print(f"Error: {pdfium_dir}/BUILD.gn not found", file=sys.stderr)
        sys.exit(1)

    if args.mode in ("base", "all"):
        patch_fpdfview_h(pdfium_dir)
        patch_fx_unicode_to_array(pdfium_dir)
    if args.mode in ("shared", "all"):
        patch_build_gn_shared(pdfium_dir)


if __name__ == "__main__":
    main()
