#!/usr/bin/env python3
"""Build, package and verify the ACadSharp NativeAOT archives.

    python3 acadsharp/build_acadsharp.py                     # the four container cells
    python3 acadsharp/build_acadsharp.py --parallel           # all four at once
    python3 acadsharp/build_acadsharp.py --platform musl      # musl only, both cpus
    python3 acadsharp/build_acadsharp.py --platform mac --arch arm64   # on a Mac
    python3 acadsharp/build_acadsharp.py --plan               # print what it would run
    python3 acadsharp/build_acadsharp.py --upload             # verify, then publish

The shim is `acadsharp/native/Viprs.ACadSharp.Native.csproj`, a NativeAOT
library with `[UnmanagedCallersOnly]` exports over a vendored ACadSharp
checkout, and the C ABI it implements is `include/viprs_acadsharp.h`.
Everything the build depends on is pinned here: the upstream tarball and
its sha256, the upstream commit, the CSUtilities commit the tarball does
not contain, and the .NET SDK version.

The CSUtilities pin is not optional. `src/CSUtilities` is a git submodule,
GitHub-generated source tarballs never carry submodules, and
`ACadSharp.csproj` imports `..\\CSUtilities\\CSMath\\CSMath.projitems`
during project evaluation, so a tarball-only tree fails before restore
with a missing-import error that says nothing about submodules.

Two things this driver will not do, both measured in ADR 0001:

  - It does not emulate. .NET does not support QEMU, so each cell builds
    in a container pinned to its own architecture and a foreign-arch cell
    on a Linux host needs a runner of that architecture. On an Apple
    Silicon host the amd64 cells run under Rosetta, which is not QEMU.
  - It does not put `NativeAOT_StaticInitialization`, or any other
    symbol-forcing flag, in `static_link_args`. That symbol does not
    exist in .NET 10, and more importantly a link argument cannot carry
    a requirement to the binary that needs it: a dependency's build
    script emits `cargo:rustc-link-arg` for its own targets only. The
    runtime's initialiser therefore ships as `static_init_library`, an
    archive the consumer whole-archives ahead of the main one.
"""

import argparse
import concurrent.futures
import datetime
import hashlib
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time

GITHUB_REPO = "libviprs/libviprs-dep"

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
VERSION_FILE = os.path.join(HERE, "VERSION")
NATIVE_DIR = os.path.join(HERE, "native")
INCLUDE_DIR = os.path.join(HERE, "include")
HEADER_PATH = os.path.join(INCLUDE_DIR, "viprs_acadsharp.h")
DOCS_DIR = os.path.join(HERE, "docs")
SCRIPTS_DIR = os.path.join(HERE, "scripts")
PATCHES_DIR = os.path.join(HERE, "patches")
VERIFY_ARCHIVE_SCRIPT = os.path.join(SCRIPTS_DIR, "verify_archive.sh")
PROJECT = os.path.join(NATIVE_DIR, "Viprs.ACadSharp.Native.csproj")
FIXTURE_DWG = os.path.join(HERE, "tests", "fixtures", "real_AC1032.dwg")

# Upstream source. The tag, not a branch: upstream main already carries a
# version ahead of the latest release.
SOURCE_URL = "https://github.com/DomCR/ACadSharp/archive/refs/tags/v{version}.tar.gz"

# Bumping VERSION without adding the matching digest here is a hard error
# rather than a download of whatever the host serves that day. Note the
# caveat ADR 0001 records: this is a *generated* tarball, and GitHub does
# not promise those are reproducible byte for byte forever.
SOURCE_SHA256 = {
    "3.7.1": "0c6b9de91b4f41f355b8caa665bb9904be627a9288fefc6716de8a204a7847a7",
    "3.8.67": "66bae81c105a0df20687b8e98bc5854e5a182004626c7bd13a0b279deb1c54cb",
}

# The upstream commit each tag points at. `acadsharp_commit` is a frozen
# LINKINFO field, so this is not decoration: a version with no commit
# here cannot produce a complete manifest.
SOURCE_COMMIT = {
    "3.7.1": "d7dc111023477d8a9fffc2153139459c95b4f345",
    "3.8.67": "53abe12d6cea66b2eacab89eaf5da79cc68ef148",
}

# What shim each artifact version is. SOURCE_SHA256 above pins the upstream
# half; this pins the other one, and until now nothing did.
#
# The value is the rollup `g13_support.shim_digest()` computes over the sources
# the fixture generator compiles: one sha256 per file, over the sorted paths and
# the bytes behind them. `tests/test_acadsharp_version.py` holds the tree
# against the row for the version VERSION names right now, so a change under
# `native/` with the number left still is a red test naming this table rather
# than a second library published under a name that already means something.
#
# That is not hypothetical. `3.7.1-viprs.1` is published, and seven flattener
# changes landed on top of it with the number unmoved. Nothing downstream would
# have caught it either: `release-acadsharp.yml` uploads with `--clobber` and
# says in its own words that a re-run is safe, and `acadsharp-rs`'s COMPAT.toml
# globs `3.7.1-viprs.*`. `split_version` exists precisely so "the shim changed"
# has a number of its own, and a number nothing checks does not move.
#
# The viprs.1 row is measured rather than typed: it is the `shim.sha256` block
# in `acadsharp/tests/expectations/MANIFEST.json` at the `acadsharp-3.7.1-viprs.1`
# tag, which the same function wrote. Put VERSION back to `3.7.1-viprs.1` today
# and the test goes red with the two digests side by side, which is the whole
# finding in one assertion.
#
# A row for a version whose tag exists is frozen. Editing one is a diff whose
# only purpose is to let one published name mean two different libraries; bump
# the shim revision instead, because that is what the revision is for.
SHIM_DIGESTS = {
    "3.7.1-viprs.1": "4d00f97ca7d7e7fdeedece16e5875b30be4b30d0ae6ceaa9f5cf248245b4aa6c",
    "3.7.1-viprs.2": "2538ef7f9486f81e25985a9a090371fa178874137119b0a7379920068548ef25",
    "3.7.1-viprs.3": "0d1d5824c687fc800028a758faeb3e391520b718dabf7a6e612c3ad99a874601",
    "3.8.67-viprs.1": "c99681b0377935437e5d0664579c786ddc1b360302d7718051bc66f5c7e78415",
}

# What this build changes about the pinned source before compiling it.
#
# SOURCE_SHA256 and SOURCE_COMMIT say what was downloaded, and until there was
# a patch step that was the whole story. It is not any more: the reader
# allocates from sizes a DWG declares and the only place a bound can go is
# upstream's own source, so what an archive was built from is the tarball plus
# whatever is in `patches/`. Every script there is applied, in sorted order,
# and BUILDINFO.json records the name and sha256 of each one.
#
# Deliberately a directory listing rather than a list written here. A patch
# added to the directory and forgotten here would be applied by neither the
# build nor the fixture generator, which is the state `patches/` was already
# in when it held a .gitkeep and nothing else.


# The submodule the tarball leaves empty.
CSUTILITIES_URL = "https://github.com/DomCR/CSUtilities.git"
CSUTILITIES_COMMIT = "19ed548e34623a07cc440bb1dae080cd94e6b076"

# Must match native/global.json. The library is built on a base Microsoft
# does not test the SDK against, so the SDK that was proven there is part
# of what an archive records about itself.
DOTNET_SDK_VERSION = "10.0.401"
DOTNET_INSTALL_URL = "https://dot.net/v1/dotnet-install.sh"

# Base image for Linux builds. Not the stock .NET SDK image: that one is
# Ubuntu noble, and a library published there needs GLIBC_2.38, which will not
# load on this org's own floor. zstd and pdfium both build on bookworm, which
# pins glibc 2.36 as the oldest runtime we support, and one consumer links all
# three into the same binary. Built on bookworm the same shim tops out at
# GLIBC_2.32. ADR 0001 has the numbers and what the choice costs.
LINUX_BUILD_IMAGE = "debian:bookworm-slim"

# musl gets Alpine, the same base zstd's musl cells use. There is no
# glibc floor to hold here; the floor is musl's own.
MUSL_BUILD_IMAGE = "alpine:3.20"

PLATFORMS = ["linux", "musl", "mac"]

# The whole matrix, keyed by .NET runtime identifier. No Microsoft target
# anywhere: the org ships no such artifact for any dependency.
TARGETS = {
    "linux-x64": {
        "platform": "linux",
        "cpu": "x64",
        "arch": "amd64",
        "triple": "x86_64-unknown-linux-gnu",
        "docker_platform": "linux/amd64",
    },
    "linux-arm64": {
        "platform": "linux",
        "cpu": "arm64",
        "arch": "arm64",
        "triple": "aarch64-unknown-linux-gnu",
        "docker_platform": "linux/arm64",
    },
    "linux-musl-x64": {
        "platform": "musl",
        "cpu": "x64",
        "arch": "amd64",
        "triple": "x86_64-unknown-linux-musl",
        "docker_platform": "linux/amd64",
    },
    "linux-musl-arm64": {
        "platform": "musl",
        "cpu": "arm64",
        "arch": "arm64",
        "triple": "aarch64-unknown-linux-musl",
        "docker_platform": "linux/arm64",
    },
    "osx-arm64": {
        "platform": "mac",
        "cpu": "arm64",
        "arch": "arm64",
        "triple": "aarch64-apple-darwin",
        "docker_platform": None,
    },
}

# (platform, arch) for every cell, which is what the CLI and the archive
# names speak. Derived from TARGETS so the two cannot drift.
MATRIX = [(info["platform"], info["arch"]) for info in TARGETS.values()]

# Default matrix: the cells a container can build. `mac` is excluded
# because there is no macOS container image, the same reason it is out of
# build_pdfium.py's and build_zstd.py's defaults.
DEFAULT_JOBS = [(plat, arch) for plat, arch in MATRIX if plat != "mac"]

# ``--arch`` aliases, same set the sibling drivers accept.
ARCH_ALIASES = {"x86_64": "amd64", "x64": "amd64", "aarch64": "arm64"}

# Static libraries are attempted on Linux and musl only. Whether one
# actually certifies is measured per target and recorded in LINKINFO;
# mac is unmeasured for shared, let alone static, so it is not here.
STATIC_TARGETS = ("linux-x64", "linux-arm64", "linux-musl-x64", "linux-musl-arm64")

# Names inside the archive. The publish emits viprs_acadsharp.so (the
# assembly name); the archive ships a name `-lacadsharp_native` can take.
SHARED_LIBRARY_STEM = "libacadsharp_native"
STATIC_LIBRARY_NAME = "libacadsharp_native.a"
# The runtime's static initialiser, on its own, in its own archive.
#
# It cannot live in the merged archive. libbootstrapperdll.o carries the
# initialiser in .init_array and defines no global symbol, so nothing can
# ever resolve against it and the linker leaves it out; the link then
# succeeds and the binary aborts on the first managed call. Forcing it
# with a link argument works for a hand-written cc line and does not work
# for the consumer this ships to: `cargo:rustc-link-arg` binds only to the
# emitting package's own targets and never reaches a dependent's link
# line, while `cargo:rustc-link-lib` does. So the requirement is expressed
# as a library rather than as an argument, and the consumer whole-archives
# it ahead of the main one.
STATIC_INIT_LIBRARY_NAME = "libacadsharp_native_init.a"
PUBLISHED_ASSEMBLY = "viprs_acadsharp"

# The manifest field lists are frozen. `acadsharp-rs`'s build.rs parses
# LINKINFO.json by these names to emit cargo:rustc-link-* directives and
# checks the ABI fields at first use, so adding, renaming or reordering
# one is a downstream break.
LINKINFO_FIELDS = (
    "schema_version",
    "artifact_version",
    "acadsharp_version",
    "acadsharp_commit",
    "dotnet_sdk",
    "target",
    "platform",
    "cpu",
    "abi_version",
    "wire_version",
    "abi_header_sha256",
    "abi_fingerprint",
    "shared_library",
    "shared_system_libraries",
    "static_library",
    "static_init_library",
    "static_certified",
    "static_system_libraries",
    "static_link_args",
    # Appended rather than slotted in beside abi_version, which is where
    # they read best: every other field keeps the position it has had
    # since the first release, so a consumer that walks this file in
    # order sees exactly what it saw before plus two keys at the end.
    "dwg_version_min",
    "dwg_version_max",
    # Appended for the same reason, and they answer a different question
    # from everything above them. The fields up to here say how to link
    # this archive; these two say *which* build of the shim is inside it,
    # which is what nothing in the archive said. `acadsharp_commit` is
    # upstream's tree and `artifact_version` is a name a re-run can reuse
    # (the release workflow uploads with `--clobber`), so a consumer
    # looking at two archives that disagree about a decoded drawing had
    # no field that could tell a stale flattener from a real difference.
    "viprs_dep_commit",
    "shim_sha256",
)

# The four that describe the static link appear together or not at all,
# and only when the static smoke linked and ran. A field whose meaning
# depends on another field's value is what a build.rs author gets wrong,
# so "measured" and "absent" are the only two states here rather than
# "present but describing the other linking mode".
STATIC_LINKINFO_FIELDS = (
    "static_library",
    "static_init_library",
    "static_system_libraries",
    "static_link_args",
)

BUILDINFO_FIELDS = (
    "driver_commit",
    "builder_image",
    "dotnet_version",
    "clang_version",
    "linker_version",
    "publish_aot",
    "invariant_globalization",
    "trimmer_roots",
    "trimmer_single_warn",
    "aot_warning_count",
    # What was applied to the pinned source before it was compiled. Appended
    # rather than slotted in beside builder_image: nothing downstream parses
    # this file by position, and the two fields that have always ended it
    # read better where they are.
    "source_patches",
    # What the shim digest cannot see (#115): the csproj and the lock file
    # decide the codegen and the runtime settings, and neither is one of the
    # files `shim_sha256` covers. That number stays what it is, byte-equal to
    # MANIFEST.json's, so the identity is recorded here instead.
    "csproj_sha256",
    "packages_lock_sha256",
    "ilcompiler_version",
    "built_utc",
)

LINKINFO_SCHEMA_VERSION = 1

# The frozen contracts, shipped inside the archive next to the header.
#
# The premise of this whole directory is that a consumer can be built from
# what we publish, without the producer's source. The header alone does
# not get anyone there: it says what the calls are and nothing about what
# the batch stream holds or how to put the library on a link line, and
# both of those were written down in files that stayed in the repository.
# Anyone writing a consumer then read `build_acadsharp.py` instead, which
# is the coupling freezing the ABI was supposed to remove.
#
# Every *.md directly under `acadsharp/docs/` ships, and
# `test_build_manifests.py` holds this tuple to exactly that set, so a
# fourth contract document ships the day it lands rather than the day
# somebody remembers this line. `docs/adr/` stays behind on purpose: a
# decision record is the producer's history, not the consumer's contract.
PUBLISHED_DOCS = ("ABI.md", "LINKINFO.md", "WIRE.md")

# The flag ADR 0001 measured out of existence, in both spellings. A
# manifest carrying either would break the consumer's link rather than
# harden it, so `make_linkinfo` refuses it rather than trusting whoever
# copied it out of the NativeAOT sample.
DEAD_STATIC_INIT_SYMBOL = "NativeAOT_StaticInitialization"

# Anything that forces a symbol is refused in `static_link_args`, whatever
# symbol it names. Not because forcing is wrong, but because a link
# argument cannot carry a requirement to the binary that needs it: a
# dependency's build script emits `cargo:rustc-link-arg` for its own
# targets only. A requirement that has to travel is a library, and
# `static_init_library` is where this one went.
SYMBOL_FORCING_FLAGS = ("-u", "--undefined", "--require-defined")


class SourceTreeError(RuntimeError):
    """The vendored source is not something that can be built."""


# ---------------------------------------------------------------------------
# Version and source pins
# ---------------------------------------------------------------------------


def read_version(path=VERSION_FILE):
    """Return the version this checkout ships, from ``acadsharp/VERSION``."""
    with open(path) as f:
        version = f.read().strip()
    if not version:
        raise ValueError(
            f"{path} is empty. acadsharp/VERSION is the single source of truth for what "
            "this dependency builds, so an empty file is an error and not a default."
        )
    return version


def split_version(version):
    """Split ``3.7.1-viprs.1`` into the upstream version and the shim revision.

    One file to bump, two numbers in it: upstream decides what source is
    fetched, the shim revision decides what an artifact is called when the
    shim changes without upstream moving.
    """
    upstream, _, suffix = version.partition("-viprs.")
    if not suffix or not suffix.isdigit() or not upstream:
        raise ValueError(
            f"{version!r} is not <upstream>-viprs.<revision>. Without the revision, two "
            "different shims over the same ACadSharp release produce the same artifact name."
        )
    return upstream, suffix


def source_url(version):
    return SOURCE_URL.format(version=version)


def patch_scripts(patches_dir=None):
    """Every patch this build applies, by file name, in the order applied."""
    patches_dir = patches_dir or PATCHES_DIR
    if not os.path.isdir(patches_dir):
        return ()
    return tuple(sorted(n for n in os.listdir(patches_dir) if n.endswith(".py")))


def patch_targets(name, patches_dir=None):
    """The upstream files one patch edits, as it declares them.

    Read off the script rather than restated here, so a patch that grows a
    target does not need this file changed to stay honestly described.
    """
    patches_dir = patches_dir or PATCHES_DIR
    spec = importlib.util.spec_from_file_location(
        "viprs_patch_" + name[:-3], os.path.join(patches_dir, name)
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    targets = getattr(module, "TARGETS", None)
    if not targets:
        raise ValueError(
            f"{name} declares no TARGETS, so nothing can say which upstream files it "
            "edits. A patch that does not name what it touches cannot be checked "
            "against an upstream bump."
        )
    return tuple(targets)


def patch_manifest(patches_dir=None):
    """``[{name, sha256}]`` for BUILDINFO.json, in the order applied."""
    patches_dir = patches_dir or PATCHES_DIR
    out = []
    for name in patch_scripts(patches_dir):
        with open(os.path.join(patches_dir, name), "rb") as f:
            out.append({"name": name, "sha256": hashlib.sha256(f.read()).hexdigest()})
    return out


def source_sha256(version):
    try:
        return SOURCE_SHA256[version]
    except KeyError:
        raise KeyError(
            f"no sha256 for ACadSharp {version} in SOURCE_SHA256 in "
            f"{os.path.relpath(__file__, REPO_ROOT)}. Record the digest of the tarball "
            "before building against it"
        ) from None


def source_commit(version):
    try:
        return SOURCE_COMMIT[version]
    except KeyError:
        raise KeyError(
            f"no upstream commit for ACadSharp {version} in SOURCE_COMMIT in "
            f"{os.path.relpath(__file__, REPO_ROOT)}. LINKINFO.json records the commit "
            "the artifact was built from, so a tag with no commit cannot be packaged"
        ) from None


# The fixture generator's project, which is what defines *which* sources
# "the shim" means. Read by `shim_sources` below rather than listed here,
# for the reason that function gives.
SHIM_GEN_PROJECT = os.path.join(
    HERE, "tests", "fixtures", "gen", "Viprs.ACadSharp.FixtureGen.csproj"
)

# One <Compile Include="..."/> line of it.
SHIM_COMPILE_INCLUDE = re.compile(r'<Compile\s+Include="([^"]+)"\s*/>')


def shim_sources():
    """Every source the shim is, relative to `acadsharp/`.

    The set comes out of the fixture generator's csproj rather than being
    listed here, because that csproj is what `SHIM_DIGESTS` already means:
    every row in it is the `shim.sha256` block
    `tests/expectations/MANIFEST.json` carries, and that block is a rollup
    over exactly this list. A second list here would be a second answer to
    "which files are the shim", and the one number a consumer compares
    across an archive and a recording would stop being one number.

    That the driver reads a path under `tests/` is deliberate and is the
    smaller coupling of the two available: the alternative is the driver
    hand-copying a digest whose definition lives there anyway, which is
    what it did until this function existed.

    An include this reader does not understand is an error rather than a
    skip. A pattern silently dropped is a source file silently outside the
    digest, and a digest that quietly covers less is worse than no digest.
    """
    gen_dir = os.path.dirname(SHIM_GEN_PROJECT)
    with open(SHIM_GEN_PROJECT) as f:
        includes = SHIM_COMPILE_INCLUDE.findall(f.read())
    if not includes:
        raise ValueError(
            f"{os.path.relpath(SHIM_GEN_PROJECT, REPO_ROOT)} compiles nothing this "
            "reader can see, so the shim digest would be a rollup over the empty set "
            "and every comparison against it would pass"
        )

    found = []
    for include in includes:
        pattern = include.replace("\\", "/")
        if pattern.endswith("/**/*.cs"):
            root = os.path.normpath(os.path.join(gen_dir, pattern[: -len("/**/*.cs")]))
            for dirpath, dirs, files in os.walk(root):
                dirs[:] = sorted(dirs)
                found += [os.path.join(dirpath, f) for f in files if f.endswith(".cs")]
        elif pattern.endswith(".cs") and "*" not in pattern:
            found.append(os.path.normpath(os.path.join(gen_dir, pattern)))
        else:
            raise ValueError(
                f"{pattern!r} is a <Compile Include> this reader does not understand, "
                "so the shim digest would quietly stop covering it. Teach "
                "build_acadsharp.shim_sources() the shape before shipping it."
            )

    return sorted(os.path.relpath(p, HERE).replace(os.sep, "/") for p in found)


def shim_digest(sources=None):
    """One sha256 over the sorted source paths and the bytes behind them.

    The path goes into the hash as well as the contents, so moving a file
    without changing a byte of it still moves the number.

    Measured, never looked up by name. `SHIM_DIGESTS` says what the shim
    was when a version was cut; this says what the shim being packaged is,
    and `linkinfo_skeleton` needs the second one. A dispatch override
    naming a published version -- `--version 3.7.1-viprs.1` on today's
    tree -- would otherwise put viprs.1's digest into an archive built
    from viprs.2's sources, which is the exact confusion the field exists
    to end.
    """
    h = hashlib.sha256()
    for rel in shim_sources() if sources is None else sources:
        h.update(rel.encode())
        h.update(b"\0")
        with open(os.path.join(HERE, rel), "rb") as f:
            h.update(hashlib.sha256(f.read()).hexdigest().encode())
        h.update(b"\0")
    return h.hexdigest()


def packaged_shim_digest(version):
    """The shim going into an archive, held to the row that names it.

    Two facts, and the manifest carries the measurement rather than the
    pin. When the version has a row they have to agree: a release job
    runs neither pytest nor `test_acadsharp_version.py`, so until this
    check existed the only thing holding `SHIM_DIGESTS` to the tree was a
    suite the publishing workflow never invokes.

    A version with no row is not refused. That is the documented
    throwaway (`--version 3.7.1-viprs.0`, deleted with `--cleanup-tag`
    afterwards), and a rehearsal whose manifest states the shim it really
    built is more use than a rehearsal that cannot run.
    """
    measured = shim_digest()
    pinned = SHIM_DIGESTS.get(version)
    if pinned is not None and pinned != measured:
        raise ValueError(
            f"{version} is pinned to shim {pinned} in SHIM_DIGESTS and the sources "
            f"under native/ roll up to {measured}. Either this tree is a change to the "
            "shim, in which case bump the revision in acadsharp/VERSION and add its "
            "row, or the override names a version that was cut from different sources. "
            "Packaging it either way publishes one artifact name meaning two libraries."
        )
    return measured


def verify_digest(path, expected):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    actual = digest.hexdigest()
    if actual != expected:
        raise SourceTreeError(f"sha256 mismatch for {path}: expected {expected}, got {actual}")
    return actual


def check_source_tree(root):
    """Fail loudly on the tarball-only tree, before msbuild does it obscurely."""
    csproj = os.path.join(root, "src", "ACadSharp", "ACadSharp.csproj")
    if not os.path.isfile(csproj):
        raise SourceTreeError(f"{csproj} is missing, this is not an ACadSharp checkout")

    for shared in ("CSMath", "CSUtilities"):
        projitems = os.path.join(root, "src", "CSUtilities", shared, f"{shared}.projitems")
        if not os.path.isfile(projitems):
            raise SourceTreeError(
                f"{projitems} is missing. src/CSUtilities is a git submodule and the "
                f"GitHub source tarball does not contain it, so clone {CSUTILITIES_URL} "
                f"at {CSUTILITIES_COMMIT} into src/CSUtilities first. Without it "
                "ACadSharp.csproj fails on a missing Import during evaluation, before "
                "restore, and the error never mentions the submodule."
            )
    return True


def fetch_source(version, dest, downloader=None):
    """Download, verify, unpack and complete the source tree at ``dest``."""
    os.makedirs(dest, exist_ok=True)
    tarball = os.path.join(dest, f"acadsharp-{version}.tar.gz")
    if not os.path.exists(tarball):
        url = source_url(version)
        if downloader is None:
            import urllib.request

            urllib.request.urlretrieve(url, tarball)
        else:
            downloader(url, tarball)
    verify_digest(tarball, source_sha256(version))

    root = os.path.join(dest, f"ACadSharp-{version}")
    if not os.path.isdir(root):
        import tarfile

        with tarfile.open(tarball) as tf:
            tf.extractall(dest)

    submodule = os.path.join(root, "src", "CSUtilities")
    if not os.path.isfile(os.path.join(submodule, "CSMath", "CSMath.projitems")):
        if os.path.isdir(submodule) and not os.listdir(submodule):
            os.rmdir(submodule)
        subprocess.run(["git", "clone", "--quiet", CSUTILITIES_URL, submodule], check=True)
        subprocess.run(
            ["git", "-C", submodule, "checkout", "--quiet", CSUTILITIES_COMMIT], check=True
        )

    check_source_tree(root)
    return root


# ---------------------------------------------------------------------------
# The matrix
# ---------------------------------------------------------------------------


def normalize_arch(arch):
    """Return the canonical arch key for a user-supplied name, or raise."""
    if arch is None:
        return None
    canonical = ARCH_ALIASES.get(arch, arch)
    if canonical not in {info["arch"] for info in TARGETS.values()}:
        raise ValueError(f"Unknown arch '{arch}'. Accepted: amd64/x86_64, arm64/aarch64.")
    return canonical


def rid_for(plat, arch):
    """The .NET runtime identifier for one cell, or raise."""
    if plat not in PLATFORMS:
        raise ValueError(
            f"unknown platform '{plat}'. This dependency targets {', '.join(PLATFORMS)} "
            "and nothing else; there is no Windows artifact for any dependency here."
        )
    for rid, info in TARGETS.items():
        if info["platform"] == plat and info["arch"] == arch:
            return rid
    raise ValueError(
        f"{plat}/{arch} is not a target in this matrix. The whole matrix is "
        + ", ".join(f"{p}/{a}" for p, a in MATRIX)
    )


def target_info(plat, arch):
    return TARGETS[rid_for(plat, arch)]


def rust_triple(plat, arch):
    """The Rust target triple a consumer's build.rs matches against."""
    return target_info(plat, arch)["triple"]


def cpu_for(plat, arch):
    return target_info(plat, arch)["cpu"]


def resolve_jobs(platform_flag, arch_flag):
    """Resolve CLI --platform / --arch flags to a concrete (plat, arch) list.

    Mirrors ``build_zstd.resolve_jobs`` so the drivers behave identically
    at the CLI:

    - No flags: the default matrix.
    - ``--platform X``: filter the default matrix to X, falling back to
      every cell that platform has when the default does not cover it
      (i.e. mac).
    - ``--arch Y``: filter the default matrix by arch.
    - Both: the explicit cross-product, default matrix ignored.
    """
    if platform_flag is None and arch_flag is None:
        return list(DEFAULT_JOBS)

    if platform_flag is not None and arch_flag is not None:
        return [(p, arch_flag) for p in platform_flag]

    if platform_flag is not None:
        plat_set = set(platform_flag)
        filtered = [(p, a) for (p, a) in DEFAULT_JOBS if p in plat_set]
        covered = {p for p, _ in filtered}
        missing = plat_set - covered
        if missing:
            filtered += [(p, a) for (p, a) in MATRIX if p in missing]
        return filtered

    return [(p, a) for (p, a) in DEFAULT_JOBS if a == arch_flag]


# ---------------------------------------------------------------------------
# Naming
# ---------------------------------------------------------------------------


def archive_name(plat, arch):
    """Archive name: acadsharp-{platform}-{cpu}.tgz"""
    return f"acadsharp-{plat}-{cpu_for(plat, arch)}.tgz"


def staging_dir_name(plat, arch):
    """Top-level directory inside the archive: acadsharp-{platform}-{cpu}"""
    return f"acadsharp-{plat}-{cpu_for(plat, arch)}"


def release_tag(version):
    """Release tag derived from the version: acadsharp-3.7.1-viprs.1"""
    return f"acadsharp-{version}"


def builder_image_tag(version, plat, arch):
    """The image one cell builds in: acadsharp-builder-3.7.1-viprs.1-linux-arm64

    A function rather than an expression inside the build, because the image
    outlives the build that made it and something else wants it by name.
    `.github/workflows/acadsharp-conformance.yml` publishes the test
    configuration in it, which costs one publish instead of a second SDK, a
    second clang and a second package restore. A copy of this rule in that
    file is a copy that goes stale on the first version bump.
    """
    return f"acadsharp-builder-{version}-{plat}-{normalize_arch(arch)}".lower()


def shared_ext(plat):
    """Shared library extension for a platform."""
    return "dylib" if plat == "mac" else "so"


def shared_library_name(plat):
    return f"{SHARED_LIBRARY_STEM}.{shared_ext(plat)}"


def mac_install_name():
    """The name a mac publish has to record for itself, `LC_ID_DYLIB`.

    NativeAOT sets that at link time from the assembly name, so a mac
    publish records `@rpath/viprs_acadsharp.dylib` and the rename in
    scripts/stage.sh cannot touch it: the file ships as
    libacadsharp_native.dylib and the recorded name points at something
    that is not in the archive, so anything that links it dies before
    main. That is what 3.7.1-viprs.1 shipped (#95). ELF records nothing
    equivalent, which is why the same rename is invisible on Linux and
    load-bearing here.

    It is not ILC being clever, it is a documented default sitting in
    Microsoft.NETCore.Native.Unix.targets:

        <SharedLibraryInstallName
          Condition="'$(SharedLibraryInstallName)' == '' and ...">
          @rpath/$(TargetName)$(NativeBinaryExt)</SharedLibraryInstallName>

    and twenty lines further down that property becomes exactly one
    `-Wl,-install_name,...` on the Apple link. `TargetName` is the
    assembly name, so the default is the wrong name here, and the
    condition is `== ''`, so naming it from outside replaces it rather
    than fighting it.

    Set at the link rather than rewritten afterwards. `install_name_tool
    -id` has to grow LC_ID_DYLIB from a cmdsize of 56 to 64, because the
    name lives inside the load command and 28 characters of
    `@rpath/viprs_acadsharp.dylib` fit where 32 of
    `@rpath/libacadsharp_native.dylib` do not, and growing the load
    commands works only while there is headerpad left. Measured on the
    published binary: 3296 bytes of load commands, `__text` at 3400, so
    72 bytes free and the rewrite would have fitted with 64 to spare.
    That margin is whatever the AOT link happened to reserve, and the
    failure mode would be a build error on the one target with no local
    reproduction. The property sets the name before anything is written
    and cannot run out.

    Not a `LinkerArg` item of our own either, which was the first attempt:
    the targets line above is unconditional for an Apple shared library,
    so an extra item puts a *second* `-install_name` on the same link line
    and the last one wins. Measured on a Linux container with a shell
    script standing in for clang, publishing for osx-arm64: default gives
    one `-Wl,-install_name,@rpath/viprs_acadsharp.dylib`, an extra item
    gives two with the wrong one last, and this property gives one with
    the right name.
    """
    return f"@rpath/{shared_library_name('mac')}"


# ---------------------------------------------------------------------------
# The ABI, read out of the header rather than repeated
# ---------------------------------------------------------------------------


def header_sha256(path=HEADER_PATH):
    """sha256 of the shipped C header, which is what `abi_header_sha256` is."""
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def abi_fingerprint(path=HEADER_PATH):
    """The first eight bytes of that hash, hex.

    Same value `viprs_acad_abi_fingerprint()` returns, and the header says
    so. Generated from the file rather than assigned, so it cannot drift
    from the header it describes.
    """
    return header_sha256(path)[:16]


def header_versions(path=None):
    """``(abi_version, wire_version)`` as the header defines them.

    The default is resolved on the call rather than bound to the def, so a
    caller that points HEADER_PATH somewhere else gets an answer from the
    header it pointed at. It was bound at import, which made the generated
    static smoke's ABI version look like it tracked the header while being
    impossible to prove that it did.
    """
    path = path or HEADER_PATH
    with open(path) as f:
        text = f.read()
    out = []
    for macro in ("VIPRS_ACAD_ABI_VERSION", "VIPRS_ACAD_WIRE_VERSION"):
        match = re.search(rf"^#define\s+{macro}\s+(\d+)u?\s*$", text, re.MULTILINE)
        if not match:
            raise ValueError(
                f"{path} does not define {macro}. The manifest reports what the header "
                "says rather than a number kept beside it, so a header without the "
                "define cannot be packaged."
            )
        out.append(int(match.group(1)))
    return tuple(out)


# A declaration is a return type at the start of a line, then the name,
# then an open paren. Deliberately not a search for `viprs_acad_*`: the
# header also names structs that way (`viprs_acad_limits_v1`), and those
# are types, never exports.
_ENTRY_POINT_RE = re.compile(
    r"^(?:uint32_t|uint64_t|void)\s+(viprs_acad_[a-z0-9_]+)\s*\(", re.MULTILINE
)


def capabilities_entry_point(entry_points=None):
    """The capabilities call, spelled the way the shipped header spells it.

    The archive smoke resolves this one by name and calls it through a
    typed pointer, so it cannot come out of the entry-point loop with the
    rest. It used to be a literal in the generated C, which meant the
    smoke asked for a symbol the header had stopped declaring the moment
    the call was renamed: the library resolves every other export, this
    one comes back NULL, the smoke exits 7, and the driver refuses the
    archive. Taken from the header instead, a rename carries it.

    Matched on "capabilities" rather than on a fixed name, because both
    spellings of the rename contain it and anything else is ambiguous
    enough to be worth refusing.
    """
    names = [n for n in (entry_points or header_entry_points()) if "capabilities" in n]
    if len(names) != 1:
        raise ValueError(
            f"the header declares {names or 'no'} capabilities call. The archive smoke "
            "resolves exactly one by name and calls it through a typed pointer, so "
            "zero is a smoke that cannot ask the library what it is, and two is a "
            "smoke that has to be told which."
        )
    return names[0]


def header_entry_points(path=HEADER_PATH):
    """Every function the header declares, in declaration order."""
    with open(path) as f:
        names = _ENTRY_POINT_RE.findall(f.read())
    if not names:
        raise ValueError(
            f"{path} declares no entry points. The verifier compares the library's "
            "export table against this list, so an empty list would make that check "
            "pass over anything."
        )
    seen = []
    for name in names:
        if name not in seen:
            seen.append(name)
    return tuple(seen)


# ---------------------------------------------------------------------------
# The manifests
# ---------------------------------------------------------------------------


def linkinfo_skeleton(plat, arch, version=None):
    """Everything in LINKINFO.json that is known before the link runs.

    Deliberately without any of the measured link facts: those come off
    the target and are passed to `make_linkinfo`. The example in issue
    #48 is an example, not a default.

    The two shim-identity fields are known here for the same reason the
    upstream ones are: they are facts about the tree this driver is being
    run from, not about the link. Both are measured rather than declared
    -- `packaged_shim_digest` rolls up the sources and refuses a tree that
    is not the shim the version's row names, and `driver_commit` asks git
    -- because a field describing what is inside the archive has to come
    from what went into it.
    """
    version = version or read_version()
    upstream, _shim = split_version(version)
    abi, wire = header_versions()
    return {
        "schema_version": LINKINFO_SCHEMA_VERSION,
        "artifact_version": version,
        "acadsharp_version": upstream,
        "acadsharp_commit": source_commit(upstream),
        "dotnet_sdk": DOTNET_SDK_VERSION,
        "target": rust_triple(plat, arch),
        "platform": plat,
        "cpu": cpu_for(plat, arch),
        "abi_version": abi,
        "wire_version": wire,
        "abi_header_sha256": header_sha256(),
        "abi_fingerprint": abi_fingerprint(),
        "shared_library": f"lib/{shared_library_name(plat)}",
        "viprs_dep_commit": driver_commit(),
        "shim_sha256": packaged_shim_digest(version),
    }


# The shape of a DWG version signature: the four digits behind the `AC`
# in the six bytes every drawing opens with. Deliberately a shape check
# and not a list of the codes ACadSharp reads, because this number is
# measured off the library rather than known here, and a check that knew
# the answer would be checking itself.
DWG_VERSION_CODE_MIN = 1000
DWG_VERSION_CODE_MAX = 1099


def _check_dwg_code(value, field):
    """One end of the read range, as the smoke measured it."""
    if value is None:
        raise ValueError(
            f"{field} was not measured. The archive smoke asks the staged library for "
            "its read range and the staging script records both ends, the same way "
            "aot_warning_count is read out of the publish log: a default here would "
            "be a number describing whichever build the default was written for."
        )
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"{field} is {value!r}. It is an AC10xx code as an integer, because a "
            "consumer compares it against one; a string or a float is a field "
            "build.rs reads wrong rather than refuses."
        )
    if not DWG_VERSION_CODE_MIN <= value <= DWG_VERSION_CODE_MAX:
        raise ValueError(
            f"{field} is {value}, which is not a DWG version signature. Those are the "
            f"four digits behind the AC in a drawing's first six bytes, so "
            f"{DWG_VERSION_CODE_MIN} to {DWG_VERSION_CODE_MAX}. A number outside that "
            "is a smoke whose output was parsed wrong, not a wider reader."
        )
    return value


def make_linkinfo(
    plat,
    arch,
    *,
    shared_system_libraries,
    dwg_version_min,
    dwg_version_max,
    static_library=None,
    static_init_library=None,
    static_certified=False,
    static_system_libraries=None,
    static_link_args=None,
    version=None,
):
    """The complete manifest for one target.

    The four `static_*` link fields are present exactly when the static
    smoke linked and ran, and absent otherwise. Absent rather than empty,
    because an empty string is a path and an empty list is a measurement,
    and a consumer cannot tell either from "not measured".

    `static_certified` is only ever `True` when the caller has actually
    run that smoke; this function refuses the combinations that cannot be
    true rather than trusting whoever filled the dict in.
    """
    measured = {
        "static_library": static_library,
        "static_init_library": static_init_library,
        "static_system_libraries": static_system_libraries,
        "static_link_args": static_link_args,
    }
    given = {k: v for k, v in measured.items() if v is not None}

    if static_certified:
        missing = sorted(set(STATIC_LINKINFO_FIELDS) - set(given))
        if missing:
            raise ValueError(
                f"static_certified is true but {missing} were not measured. The flag "
                "records that the static smoke linked and ran, which means every part "
                "of that link was observed."
            )
    elif given:
        raise ValueError(
            f"{sorted(given)} were given without static_certified. A static link "
            "nobody ran is not something to describe; ship shared-only instead."
        )

    for field in ("static_library", "static_init_library"):
        value = measured[field]
        if value is not None and not value:
            raise ValueError(
                f"{field} must be absent, not empty, on a target that built none. "
                "An empty path is a path."
            )

    _check_bare_library_names(shared_system_libraries, "shared_system_libraries")
    if static_system_libraries is not None:
        _check_bare_library_names(static_system_libraries, "static_system_libraries")

    dwg_min = _check_dwg_code(dwg_version_min, "dwg_version_min")
    dwg_max = _check_dwg_code(dwg_version_max, "dwg_version_max")
    if dwg_min > dwg_max:
        raise ValueError(
            f"dwg_version_min is {dwg_min} and dwg_version_max is {dwg_max}, which is a "
            "range holding no drawing at all. A consumer branching on the pair would "
            "decide that silently."
        )

    for arg in static_link_args or []:
        if DEAD_STATIC_INIT_SYMBOL in arg:
            raise ValueError(
                f"{arg!r} names {DEAD_STATIC_INIT_SYMBOL}, which does not exist in "
                ".NET 10. ADR 0001 measured it: --require-defined for that symbol "
                "fails the link outright, and without it the link succeeds and the "
                "binary matches the JIT oracle. Take static_link_args from the real link."
            )
        if any(flag in arg for flag in SYMBOL_FORCING_FLAGS):
            raise ValueError(
                f"{arg!r} forces a symbol, and a link argument cannot carry that "
                "requirement to the binary that needs it: a dependency's build script "
                "emits cargo:rustc-link-arg for its own targets only, so the flag "
                f"never reaches a dependent's link line. Ship it as "
                f"{STATIC_INIT_LIBRARY_NAME} and let the consumer whole-archive it."
            )

    info = linkinfo_skeleton(plat, arch, version=version)
    info["shared_system_libraries"] = list(shared_system_libraries)
    if static_library is not None:
        info["static_library"] = f"lib/{os.path.basename(static_library)}"
    if static_init_library is not None:
        info["static_init_library"] = f"lib/{os.path.basename(static_init_library)}"
    info["static_certified"] = bool(static_certified)
    if static_system_libraries is not None:
        info["static_system_libraries"] = list(static_system_libraries)
    if static_link_args is not None:
        info["static_link_args"] = list(static_link_args)
    info["dwg_version_min"] = dwg_min
    info["dwg_version_max"] = dwg_max

    expected = set(LINKINFO_FIELDS)
    if not static_certified:
        expected -= set(STATIC_LINKINFO_FIELDS)
    if set(info) != expected:
        missing = sorted(expected - set(info))
        extra = sorted(set(info) - expected)
        raise ValueError(f"LINKINFO fields drifted: missing {missing}, unexpected {extra}")
    return {k: info[k] for k in LINKINFO_FIELDS if k in info}


def _check_bare_library_names(names, field):
    for name in names:
        if name.startswith("-") or os.sep in name or name.endswith((".a", ".so", ".dylib")):
            raise ValueError(
                f"{field} entries are bare library names, not flags or paths: "
                f"{name!r}. build.rs emits cargo:rustc-link-lib={{}} for each, so a `-l` "
                "here becomes `-l-lm` downstream."
            )


def native_project_facts(native_dir=None):
    """What the native project says about itself, read rather than asserted.

    ``invariant_globalization`` comes out of the csproj, so flipping the
    property changes BUILDINFO. The two digests and the ILCompiler version
    record the inputs ``shim_sha256`` does not cover. Anything that cannot be
    read is a refusal: an unmeasured value written as a default is the defect.
    """
    native_dir = native_dir or NATIVE_DIR
    csproj_path = os.path.join(native_dir, "Viprs.ACadSharp.Native.csproj")
    lock_path = os.path.join(native_dir, "packages.lock.json")
    with open(csproj_path, "rb") as f:
        csproj = f.read()
    with open(lock_path, "rb") as f:
        lock_bytes = f.read()

    found = re.search(rb"<InvariantGlobalization>\s*(\w+)\s*</InvariantGlobalization>", csproj)
    if not found or found.group(1).lower() not in (b"true", b"false"):
        raise ValueError(
            f"{csproj_path} does not set InvariantGlobalization to true or false, so "
            "BUILDINFO.json would have to guess what the library was built with"
        )

    resolved = set()
    for deps in json.loads(lock_bytes).get("dependencies", {}).values():
        pkg = deps.get("Microsoft.DotNet.ILCompiler")
        if pkg and pkg.get("resolved"):
            resolved.add(pkg["resolved"])
    if len(resolved) != 1:
        raise ValueError(
            f"{lock_path} resolves Microsoft.DotNet.ILCompiler to {sorted(resolved)}; "
            "exactly one version is expected, and it is the codegen BUILDINFO.json records"
        )

    return {
        "invariant_globalization": found.group(1).lower() == b"true",
        "csproj_sha256": hashlib.sha256(csproj).hexdigest(),
        "packages_lock_sha256": hashlib.sha256(lock_bytes).hexdigest(),
        "ilcompiler_version": resolved.pop(),
    }


def make_buildinfo(
    *,
    driver_commit,
    builder_image,
    dotnet_version,
    clang_version,
    linker_version,
    aot_warning_count,
    built_utc=None,
    native_dir=None,
):
    """What produced the binaries, recorded next to them."""
    if not isinstance(aot_warning_count, int) or isinstance(aot_warning_count, bool):
        raise ValueError(
            "aot_warning_count is a measurement read out of the publish log, so it is "
            "an integer or the build has not been watched. ADR 0001's number was 16 "
            "for one configuration and is not a constant."
        )
    native = native_project_facts(native_dir)
    stamp = built_utc or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    info = {
        "driver_commit": driver_commit,
        "builder_image": builder_image,
        "dotnet_version": dotnet_version,
        "clang_version": clang_version,
        "linker_version": linker_version,
        # The two settings ADR 0001 found load-bearing at run time, and the
        # one that makes the warning count above mean anything.
        "publish_aot": True,
        "invariant_globalization": native["invariant_globalization"],
        "trimmer_roots": ["ACadSharp"],
        "trimmer_single_warn": False,
        "aot_warning_count": aot_warning_count,
        # Read off the directory rather than passed in, the same way the
        # Dockerfile step is generated from it. A build and its record of
        # itself disagreeing about which patches ran is the one failure this
        # field exists to prevent.
        "source_patches": patch_manifest(),
        "csproj_sha256": native["csproj_sha256"],
        "packages_lock_sha256": native["packages_lock_sha256"],
        "ilcompiler_version": native["ilcompiler_version"],
        "built_utc": stamp,
    }
    return {k: info[k] for k in BUILDINFO_FIELDS}


def stage_docs(root, docs_dir=DOCS_DIR):
    """Copy the frozen contract documents into ``docs/`` in a staged tree.

    Done here rather than in the staging script because none of these is
    a build input. The header goes through the container because the
    smoke programs compile against it; the documents are only ever read
    by a human or by whoever is writing the consumer, so they are staged
    on the host from the same checkout the header came from and the
    Docker context stays the size it was.

    Returns the archive-relative paths written, so a caller can say what
    it staged. `write_checksums` picks them up by walking the tree, the
    same way it picks up everything else.
    """
    dest = os.path.join(root, "docs")
    os.makedirs(dest, exist_ok=True)
    staged = []
    for name in PUBLISHED_DOCS:
        source = os.path.join(docs_dir, name)
        if not os.path.isfile(source):
            raise ValueError(
                f"{source} is missing, so the archive would ship a README pointing at "
                "a contract that is not in it. The documents are the half of the "
                "publish a consumer author actually reads; shipping the binaries "
                "without them is what sends them to the build driver's source."
            )
        shutil.copy2(source, os.path.join(dest, name))
        staged.append(f"docs/{name}")
    return staged


def write_checksums(root):
    """Write ``metadata/CHECKSUMS.txt`` covering every other file in the tree."""
    meta = os.path.join(root, "metadata")
    os.makedirs(meta, exist_ok=True)
    target = os.path.join(meta, "CHECKSUMS.txt")
    if os.path.exists(target):
        os.remove(target)

    entries = []
    for dirpath, dirs, files in os.walk(root):
        dirs.sort()
        for name in sorted(files):
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, root)
            digest = hashlib.sha256()
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    digest.update(chunk)
            entries.append(f"{digest.hexdigest()}  {rel}")

    with open(target, "w") as f:
        f.write("\n".join(sorted(entries, key=lambda line: line.split("  ", 1)[1])) + "\n")
    return target


# ---------------------------------------------------------------------------
# The publish command
# ---------------------------------------------------------------------------


def publish_command(rid, static=False, project=PROJECT, configuration="Release"):
    """The `dotnet publish` this driver runs for one target."""
    cmd = ["dotnet", "publish", project, "-r", rid, "-c", configuration]
    if static:
        cmd.append("-p:NativeLib=Static")
    if TARGETS.get(rid, {}).get("platform") == "mac":
        # The SDK's own property, which becomes the one
        # `-Wl,-install_name,...` on the Apple link. Passed by the driver
        # rather than written into the csproj so the name is built from
        # SHARED_LIBRARY_STEM, the same constant the archive is named
        # from, and the two cannot drift.
        cmd.append(f"-p:SharedLibraryInstallName={mac_install_name()}")
    return cmd


def require_dotnet():
    if shutil.which("dotnet") is None:
        raise SourceTreeError(
            "dotnet is not on PATH. This driver builds inside the .NET SDK container "
            "pinned by acadsharp/native/global.json, not against a host toolchain."
        )


# ---------------------------------------------------------------------------
# The in-container smoke, generated from the header
# ---------------------------------------------------------------------------


def archive_smoke_source(entry_points=None):
    """C source that opens the staged library and exercises the frozen ABI.

    Resolves every entry point the header declares by bare name, then
    calls `viprs_acad_abi_version()` and `viprs_acad_abi_fingerprint()`
    and compares the fingerprint against the hash of the header being
    shipped beside it. This is the "when the smoke runs" half of the
    fingerprint check; the verifier does the static half from the bytes.

    Then it asks the library what it is. `ABI.md` says
    `viprs_acad_get_capabilities_v1` answers with "the pinned version of the
    backing reader", and every archive published before this check answered
    with nothing: the build staged `native/` and `include/` and never
    `VERSION`, msbuild's `ReadLinesFromFile` returns nothing for a file that
    is not there rather than failing, and the generated constant came out as
    an empty string. Nothing looked, until the conformance consumer ran
    against an unpacked archive in CI for the first time. So the smoke looks
    now, in the container, before the archive is packed.

    It includes the shipped header rather than declaring the struct, for the
    same reason the conformance consumers do: a hand-written copy of a frozen
    struct agrees with whoever typed it and with nothing else.
    """
    names = list(entry_points or header_entry_points())
    listing = "\n".join(f'\t"{name}",' for name in names)
    caps = capabilities_entry_point(names)
    return f"""\
/* Generated by build_acadsharp.py from include/viprs_acadsharp.h. */
#include <dlfcn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "viprs_acadsharp.h"

static const char *ENTRY_POINTS[] = {{
{listing}
}};

int main(int argc, char **argv)
{{
\tif (argc < 3) {{
\t\tfprintf(stderr, "usage: archive_smoke <library> <expected-fingerprint-hex>\\n");
\t\treturn 2;
\t}}

\tvoid *h = dlopen(argv[1], RTLD_NOW);
\tif (!h) {{
\t\tfprintf(stderr, "DLOPEN_FAILED: %s\\n", dlerror());
\t\treturn 3;
\t}}

\tint missing = 0;
\tunsigned i;
\tfor (i = 0; i < sizeof(ENTRY_POINTS) / sizeof(ENTRY_POINTS[0]); i++) {{
\t\tif (!dlsym(h, ENTRY_POINTS[i])) {{
\t\t\tfprintf(stderr, "MISSING_EXPORT %s\\n", ENTRY_POINTS[i]);
\t\t\tmissing++;
\t\t}}
\t}}
\tif (missing) {{
\t\tfprintf(stderr, "smoke: %d of %u entry points are absent\\n", missing,
\t\t\t(unsigned)(sizeof(ENTRY_POINTS) / sizeof(ENTRY_POINTS[0])));
\t\treturn 4;
\t}}

\tuint32_t (*abi_version)(void) = (uint32_t (*)(void))dlsym(h, "viprs_acad_abi_version");
\tuint64_t (*fingerprint)(void) =
\t\t(uint64_t (*)(void))dlsym(h, "viprs_acad_abi_fingerprint");

\t/* Touch the heap through the library's own runtime before asking it
\t * anything, so a build whose runtime never came up cannot answer. */
\tchar *scratch = (char *)malloc(1 << 20);
\tif (!scratch) {{
\t\tfprintf(stderr, "smoke: out of memory\\n");
\t\treturn 6;
\t}}
\tmemset(scratch, 0x5a, 1 << 20);
\tfree(scratch);

\tchar got[32];
\tsnprintf(got, sizeof(got), "%016llx", (unsigned long long)fingerprint());
\tprintf("ABI_VERSION=%u\\n", abi_version());
\tprintf("ABI_FINGERPRINT=%s\\n", got);
\t/* Printed and then compared. The fingerprint below has always been
\t * checked and this number never was, so a library that disagreed with
\t * the header it ships beside about its own ABI version went out with
\t * the disagreement in the log and nothing failing. The macro comes
\t * from the header this file includes, so there is no second copy. */
\tif (abi_version() != VIPRS_ACAD_ABI_VERSION) {{
\t\tfprintf(stderr, "smoke: library reports abi_version %u, the header it is "
\t\t\t"packed with declares %u\\n", (unsigned)abi_version(),
\t\t\t(unsigned)VIPRS_ACAD_ABI_VERSION);
\t\treturn 8;
\t}}
\tif (strcmp(got, argv[2]) != 0) {{
\t\tfprintf(stderr, "smoke: library reports fingerprint %s, header hashes to %s\\n",
\t\t\tgot, argv[2]);
\t\treturn 5;
\t}}

\t/* And what does it say it is? An empty answer is not a version. */
\tuint32_t (*caps_of)(struct viprs_acad_capabilities_v1 *, uint8_t *, uint64_t,
\t\tuint64_t *) = (uint32_t (*)(struct viprs_acad_capabilities_v1 *, uint8_t *,
\t\tuint64_t, uint64_t *))dlsym(h, "{caps}");
\tif (!caps_of) {{
\t\tfprintf(stderr, "smoke: {caps} did not resolve\\n");
\t\treturn 7;
\t}}

\tstruct viprs_acad_capabilities_v1 caps;
\tmemset(&caps, 0, sizeof caps);
\tcaps.struct_size = (uint32_t)sizeof caps;
\tcaps.struct_version = 1;

\tuint64_t needed = 0;
\tuint32_t rc = caps_of(&caps, NULL, 0, &needed);
\tif (rc != 0) {{
\t\tfprintf(stderr, "smoke: the capabilities sizing call returned %u\\n", (unsigned)rc);
\t\treturn 7;
\t}}
\tif (needed == 0) {{
\t\tfprintf(stderr, "smoke: the library reports an empty backing version. ABI.md says "
\t\t\t"this call answers with the pinned version of the backing reader, and a "
\t\t\t"build that never saw acadsharp/VERSION answers with nothing\\n");
\t\treturn 7;
\t}}

\tchar *backing = (char *)malloc((size_t)needed + 1);
\tif (!backing) {{
\t\tfprintf(stderr, "smoke: out of memory\\n");
\t\treturn 6;
\t}}
\trc = caps_of(&caps, (uint8_t *)backing, needed, &needed);
\tif (rc != 0) {{
\t\tfprintf(stderr, "smoke: reading the backing version returned %u\\n", (unsigned)rc);
\t\tfree(backing);
\t\treturn 7;
\t}}
\tbacking[needed] = '\\0';
\tprintf("BACKING_VERSION=%s\\n", backing);
\tfree(backing);

\t/* And what does it read? The same call answers with the AC10xx range,
\t * so the archive is packed knowing what the library it holds says it
\t * reads rather than what the shim was compiled from. */
\t/* And the same number a second time, through the struct. #69 fixed one
\t * of these two paths and not the other, so they are both asked. */
\tif (caps.abi_version != VIPRS_ACAD_ABI_VERSION) {{
\t\tfprintf(stderr, "smoke: the capabilities call reports abi_version %u and the "
\t\t\t"header declares %u\\n", (unsigned)caps.abi_version,
\t\t\t(unsigned)VIPRS_ACAD_ABI_VERSION);
\t\treturn 8;
\t}}
\tif (caps.wire_version != VIPRS_ACAD_WIRE_VERSION) {{
\t\tfprintf(stderr, "smoke: the capabilities call reports wire_version %u and the "
\t\t\t"header declares %u\\n", (unsigned)caps.wire_version,
\t\t\t(unsigned)VIPRS_ACAD_WIRE_VERSION);
\t\treturn 8;
\t}}
\tprintf("DWG_VERSION_MIN=%u\\n", (unsigned)caps.dwg_version_min);
\tprintf("DWG_VERSION_MAX=%u\\n", (unsigned)caps.dwg_version_max);
\tif (caps.dwg_version_min == 0 || caps.dwg_version_max < caps.dwg_version_min) {{
\t\tfprintf(stderr, "smoke: the library reports a read range of %u to %u, which "
\t\t\t"holds no drawing at all\\n", (unsigned)caps.dwg_version_min,
\t\t\t(unsigned)caps.dwg_version_max);
\t\treturn 7;
\t}}
\treturn 0;
}}
"""


def static_smoke_source(entry_points=None):
    """The same check, linked statically rather than opened at run time."""
    names = list(entry_points or header_entry_points())
    abi = header_versions()[0]
    externs = "\n".join(
        f"extern uint32_t {n}(void);" for n in names if n != "viprs_acad_abi_fingerprint"
    )
    calls = "\n".join(f"\tsink += (uintptr_t)(void *){n};" for n in names)
    return f"""\
/* Generated by build_acadsharp.py from include/viprs_acadsharp.h. */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

{externs}
extern uint64_t viprs_acad_abi_fingerprint(void);

int main(int argc, char **argv)
{{
\tuintptr_t sink = 0;
{calls}
\t/* Touch the heap. A managed export that only returns a constant can be
\t * satisfied by a binary whose runtime never came up; allocating cannot. */
\tchar *scratch = (char *)malloc(1 << 20);
\tif (!scratch) {{
\t\tfprintf(stderr, "static smoke: out of memory\\n");
\t\treturn 6;
\t}}
\tmemset(scratch, 0x5a, 1 << 20);
\tsink += (uintptr_t)scratch[4095];
\tfree(scratch);

\tif (argc < 2) {{
\t\tfprintf(stderr, "usage: static_archive_smoke <expected-fingerprint-hex>\\n");
\t\treturn 2;
\t}}
\tchar got[32];
\tsnprintf(got, sizeof(got), "%016llx", (unsigned long long)viprs_acad_abi_fingerprint());
\tprintf("ABI_VERSION=%u\\n", viprs_acad_abi_version());
\tprintf("ABI_FINGERPRINT=%s\\n", got);
\tprintf("SINK=%d\\n", sink != 0);
\t/* This file does not include the header, because a statically linked
\t * consumer resolves these by symbol and the struct is not in play, so
\t * the number is substituted from the header at generation time. It is
\t * still not a second copy: nobody types it. */
\tif (viprs_acad_abi_version() != {abi}u) {{
\t\tfprintf(stderr, "static smoke: library reports abi_version %u, the header it "
\t\t\t"is packed with declares %u\\n", (unsigned)viprs_acad_abi_version(),
\t\t\t(unsigned){abi}u);
\t\treturn 8;
\t}}
\tif (strcmp(got, argv[1]) != 0) {{
\t\tfprintf(stderr, "static smoke: library reports %s, header hashes to %s\\n",
\t\t\tgot, argv[1]);
\t\treturn 5;
\t}}
\treturn 0;
}}
"""


# The runtime archives a statically-linked consumer needs, in the order
# `ar` merges them. Only one of each mutually-exclusive pair: adding both
# GC flavours, or both vxsort flavours, is a duplicate-symbol link error
# rather than a belt-and-braces win. Anything not present in the pack for
# a given architecture is skipped, which is how the x64-only vxsort
# archive stays out of the arm64 merge. ADR 0001 has the list it found by
# hand on linux-x64, vxsort included, and why missing it reads like a
# broken toolchain.
RUNTIME_ARCHIVES = (
    "libRuntime.WorkstationGC.a",
    "libRuntime.VxsortEnabled.a",
    "libeventpipe-disabled.a",
    "libstandalonegc-disabled.a",
    "libaotminipal.a",
    "libstdc++compat.a",
    "libSystem.Native.a",
    "libSystem.Globalization.Native.a",
    "libSystem.IO.Compression.Native.a",
    "libSystem.Net.Security.Native.a",
    "libSystem.Security.Cryptography.Native.OpenSsl.a",
    "libz.a",
    "libbrotlicommon.a",
    "libbrotlidec.a",
    "libbrotlienc.a",
)

# What a statically-linked consumer might still need from the system,
# narrowest first. The staging script walks this ladder and records the
# first rung the smoke both links and runs with, so `static_system_libraries`
# is the measured answer rather than a guess; most of the runtime's own
# dependencies (zlib, brotli, the libstdc++ shim) are merged into the
# archive and are not here. Bare names only: build.rs turns each into a
# cargo:rustc-link-lib, so a `-l` or a path would break downstream.
STATIC_SYSTEM_LIBRARY_LADDER = {
    "linux": ["m", "m rt dl pthread", "m rt dl pthread stdc++"],
    "musl": ["m", "m stdc++"],
}


# ---------------------------------------------------------------------------
# The container build
# ---------------------------------------------------------------------------

# The staging script is `scripts/stage.sh`, a tracked file, copied into
# the build context rather than generated into it.
#
# It used to be this module's `STAGE_SH`, 185 lines of shell in a Python
# string with two placeholder words substituted before it was written
# out. `tools/shellcheck-all.sh` discovers its work with
# `git ls-files '*.sh'`, so the most intricate shell in this repository
# was the one part of it no linter had ever seen, and the two
# `# shellcheck disable` comments in it were addressed to nobody. The
# two lists that used to be pasted in arrive as environment variables
# now: `stage_env` builds them, `make_dockerfile` writes them as ENV
# lines and the mac path puts them in the process environment, so the
# file that runs is byte for byte the file in the tree.
STAGE_SCRIPT = os.path.join(SCRIPTS_DIR, "stage.sh")


def stage_env(plat):
    """The two per-platform lists `stage.sh` reads out of its environment.

    Both are only read inside the static half, so a target that never
    attempts one (mac) gets an empty ladder rather than a rung it has no
    use for. The script writes both as `${VAR:?}`, so a list that goes
    missing is a refusal and not an empty loop quietly producing a
    shared-only archive.
    """
    return {
        "RUNTIME_ARCHIVES": " ".join(RUNTIME_ARCHIVES),
        "STATIC_SYSTEM_LIBRARY_LADDER": ";".join(STATIC_SYSTEM_LIBRARY_LADDER.get(plat, [""])),
    }


def stage_script():
    """`scripts/stage.sh` as it sits in the tree."""
    with open(STAGE_SCRIPT) as f:
        return f.read()


def make_dockerfile(version, plat, arch):
    """Generate the Dockerfile that builds and stages one cell.

    The container is pinned to the *target* architecture: .NET does not
    support QEMU and cross-architecture publishing needs a cross
    toolchain the SDK does not ship, so there is nothing to cross-compile
    here. ADR 0001 measured both.
    """
    if plat == "mac":
        raise ValueError("platform 'mac' has no Docker base image (NativeAOT cannot cross-OS)")

    rid = rid_for(plat, arch)
    info = TARGETS[rid]
    base_image = MUSL_BUILD_IMAGE if plat == "musl" else LINUX_BUILD_IMAGE
    # The artifact version carries the shim revision; upstream's tarball,
    # digest and directory name do not know about it. Accepts either form
    # so a caller holding only the upstream number still gets a build.
    upstream = split_version(version)[0] if "-viprs." in version else version
    url = source_url(upstream)
    sha = source_sha256(upstream)
    src_root = f"/build/ACadSharp-{upstream}"
    want_static = "1" if rid in STATIC_TARGETS else "0"
    env = stage_env(plat)
    names = patch_scripts()
    if not names:
        raise ValueError(
            "patches/ holds no patch script. The reader's allocations are bounded by "
            "a patch to upstream and nothing else, so a build with an empty patch "
            "directory would publish a library without that bound and say nothing."
        )
    patch_steps = "".join(
        f"COPY patches/{name} /tmp/patches/{name}\nRUN python3 /tmp/patches/{name} {src_root}\n"
        for name in names
    )

    if plat == "musl":
        install_deps = (
            "RUN apk add --no-cache bash curl ca-certificates git clang build-base \\\n"
            "    zlib-dev zlib-static openssl-dev openssl-libs-static binutils file \\\n"
            "    libstdc++ libgcc icu-libs krb5-libs lld python3"
        )
    else:
        install_deps = (
            "RUN apt-get update && apt-get install -y --no-install-recommends \\\n"
            "    curl ca-certificates git clang zlib1g-dev libssl-dev binutils \\\n"
            "    build-essential file libicu72 python3-minimal \\\n"
            "    && rm -rf /var/lib/apt/lists/*"
        )

    return f"""\
FROM --platform={info["docker_platform"]} {base_image}

# Step 0: toolchain. ILC links with clang, so clang and zlib headers are
# not optional; binutils supplies the `ar` the static merge drives.
{install_deps}

ENV DOTNET_CLI_TELEMETRY_OPTOUT=1 \\
    DOTNET_NOLOGO=1 \\
    DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1 \\
    PATH=/usr/share/dotnet:$PATH

# Step 1: the SDK, installed rather than inherited from an image. There is
# no bookworm SDK image, and the stock one is Ubuntu noble, whose output
# needs GLIBC_2.38 and will not load on this org's floor. ADR 0001 has the
# numbers.
RUN curl -fsSL --retry 3 --retry-delay 5 --connect-timeout 30 \\
        -o /tmp/dotnet-install.sh "{DOTNET_INSTALL_URL}" \\
    && bash /tmp/dotnet-install.sh --version {DOTNET_SDK_VERSION} \\
        --install-dir /usr/share/dotnet \\
    && dotnet --version

# Step 2: the pinned upstream tarball, checked against the digest recorded
# in build_acadsharp.py before a line of it is compiled.
RUN curl -fsSL --retry 3 --retry-delay 5 --connect-timeout 30 \\
        -o /tmp/acadsharp.tar.gz "{url}" \\
    && echo "{sha}  /tmp/acadsharp.tar.gz" | sha256sum -c - \\
    && mkdir -p /build && tar xzf /tmp/acadsharp.tar.gz -C /build \\
    && rm /tmp/acadsharp.tar.gz

# Step 3: the submodule the tarball does not contain. Without it
# ACadSharp.csproj fails on a missing Import during evaluation, before
# restore, with an error that never mentions submodules.
RUN rmdir {src_root}/src/CSUtilities 2>/dev/null || true; \\
    git clone --quiet {CSUTILITIES_URL} {src_root}/src/CSUtilities \\
    && git -C {src_root}/src/CSUtilities checkout --quiet {CSUTILITIES_COMMIT}

# Step 4: the patches this build applies to the pinned upstream tree.
#
# Here rather than earlier because the clone above removes and recreates
# src/CSUtilities, and here rather than later because everything after this
# compiles. Each script refuses rather than warns when an anchor has moved,
# so an upstream bump that invalidates one fails this layer instead of
# publishing an archive that quietly does not carry it.
{patch_steps}
# Step 5: the shim and the frozen header
COPY native /work/native
COPY include /work/include
COPY VERSION /work/VERSION
COPY archive_smoke.c static_archive_smoke.c stage.sh retain_sections.py privatise_unwind.sh /work/

# Step 6: publish the shared library. The log is kept because the AOT
# warning count in BUILDINFO.json is read out of it.
RUN cd /work/native \\
    && dotnet publish Viprs.ACadSharp.Native.csproj -r {rid} -c Release \\
        -p:AcadSharpProject={src_root}/src/ACadSharp/ACadSharp.csproj \\
        > /work/publish-shared.log 2>&1 \\
    || (tail -60 /work/publish-shared.log; exit 1)

# Step 7: stage the archive contents, run the smokes and record the facts
# the manifests are written from.
#
# The two lists used to be substituted into stage.sh before it was
# written into this context. They are its environment now, so the file
# that runs here is the file in the tree and shellcheck sees all of it.
ENV WANT_STATIC={want_static} \\
    RUNTIME_ARCHIVES="{env["RUNTIME_ARCHIVES"]}" \\
    STATIC_SYSTEM_LIBRARY_LADDER="{env["STATIC_SYSTEM_LIBRARY_LADDER"]}"
RUN sh /work/stage.sh {rid} {plat} {src_root} {abi_fingerprint()} /work/publish-shared.log
"""


# ---------------------------------------------------------------------------
# Running things
# ---------------------------------------------------------------------------


def stream(cmd, log_file, prefix, env=None, cwd=None):
    """Run a command, tee its output to ``log_file`` and to stdout."""
    display = " ".join(cmd)
    print(f"[{prefix}] $ {display}", flush=True)
    log_file.write(f"\n$ {display}\n")
    log_file.flush()
    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=env,
        cwd=cwd,
    )
    for line in process.stdout:
        line = line.rstrip("\n")
        log_file.write(f"{line}\n")
        log_file.flush()
        print(f"[{prefix}] {line}", flush=True)
    process.wait()
    return process.returncode


def run_checked(cmd, log_file, prefix, **kwargs):
    rc = stream(cmd, log_file, prefix, **kwargs)
    if rc != 0:
        raise RuntimeError(f"{cmd[0]} failed with exit {rc}: {' '.join(cmd)}")


def driver_commit():
    """The commit this driver was run from, for BUILDINFO.json.

    Refuses rather than guesses. This is the commit `LINKINFO.json`
    publishes as `viprs_dep_commit` and the one
    `scripts/verify_archive.sh` holds the two manifests to, so a value
    that does not describe the tree is worse than an absent one: the
    field exists to be trusted, and a consumer reading it has nothing
    else to check it against. Without git the old answer was
    `"unknown"`, which is a value the verifier's own shape rule rejects
    -- a whole build spent to reach a refusal that was decidable before
    it started.

    The other half of the same guarantee -- that the commit describes
    the bytes being packaged and not just the last commit before
    somebody edited a csproj -- is `refuse_uncommitted_source_tree`
    below, which every cell runs before it builds anything.
    """
    head = subprocess.run(
        ["git", "-C", REPO_ROOT, "rev-parse", "HEAD"], capture_output=True, text=True
    )
    if head.returncode != 0:
        detail = (
            head.stderr.strip().splitlines()[-1]
            if head.stderr.strip()
            else f"exit {head.returncode}"
        )
        raise SourceTreeError(
            f"no git commit for this tree: git rev-parse HEAD failed in {REPO_ROOT} "
            f"({detail}). LINKINFO.json's viprs_dep_commit and BUILDINFO.json's "
            "driver_commit are the commit of the tree that produced the archive, and an "
            "archive cannot state a commit this tree does not have. Build from a git "
            "checkout."
        )
    return head.stdout.strip()


# The one measurement of `refuse_uncommitted_source_tree`, kept because a
# run builds several archives and its own output can dirty the tree.
_SOURCE_TREE_COMMIT = None


def refuse_uncommitted_source_tree():
    """The precondition the archive's provenance fields rest on.

    `git rev-parse HEAD` cannot see an uncommitted edit, so on a dirty
    tree `viprs_dep_commit` and `BUILDINFO.json`'s `driver_commit` both
    name a commit that does not describe what was packaged, while
    `docs/LINKINFO.md` tells a consumer that commit is the tree the
    archive was built from. A tree with a modified csproj or patch is
    exactly the state a tree is in when someone is changing what the
    library does, which is when that claim matters most.

    Checked where an archive is produced rather than inside
    `driver_commit`, because that is the point the fact is lost: reading
    the commit is not what makes the claim, writing it into an archive
    is. Every manifest-shape test in `tests/` calls `linkinfo_skeleton`
    and packages nothing, and a check that turned those red in any tree
    with an unfinished edit would be a check people learn to ignore.

    Measured once per process rather than once per cell, and the answer
    remembered. `build_for_job` runs per job, and a build writes into
    `--output-dir`, which may be a path inside the repository that is
    not ignored: measured, the second of two jobs with `--output-dir
    ./out` refused for `?? out/`, the first job's own archive, blaming
    the operator for a tree the driver dirtied. The field describes the
    sources as they were when the run started, so that is when the
    question is asked. Threads racing it under `--parallel` duplicate
    the measurement and agree on the answer.

    Returns the commit, so a caller that needs both facts asks once.
    """
    global _SOURCE_TREE_COMMIT
    if _SOURCE_TREE_COMMIT is not None:
        return _SOURCE_TREE_COMMIT

    commit = driver_commit()
    status = subprocess.run(
        ["git", "-C", REPO_ROOT, "status", "--porcelain"], capture_output=True, text=True
    )
    if status.returncode != 0:
        detail = (
            status.stderr.strip().splitlines()[-1]
            if status.stderr.strip()
            else f"exit {status.returncode}"
        )
        raise SourceTreeError(
            f"cannot tell whether this tree is committed: git status --porcelain failed "
            f"in {REPO_ROOT} ({detail}), so whether {commit} describes what would be "
            "packaged is unknown, and viprs_dep_commit may not be a guess."
        )
    entries = status.stdout.splitlines()
    if entries:
        listing = "\n".join(f"  {line}" for line in entries[:10])
        if len(entries) > 10:
            listing += f"\n  ... and {len(entries) - 10} more"
        raise SourceTreeError(
            f"this tree has uncommitted changes, so {commit} does not describe what would "
            f"be packaged -- {len(entries)} path(s) in {REPO_ROOT} differ from it:\n"
            f"{listing}\n"
            "LINKINFO.json's viprs_dep_commit and BUILDINFO.json's driver_commit would "
            "state that commit anyway, and docs/LINKINFO.md tells a consumer it is the "
            "tree the archive was built from. Commit or stash the changes and build again."
        )

    _SOURCE_TREE_COMMIT = commit
    return commit


def read_facts(path):
    """Parse the tab-separated facts the staging script recorded."""
    facts = {}
    with open(path) as f:
        for line in f:
            key, _, value = line.rstrip("\n").partition("\t")
            if key:
                facts[key] = value
    return facts


def archive_readme(plat, arch, version):
    """The README.md that ships inside the archive."""
    name = staging_dir_name(plat, arch)
    static_note = (
        "`lib/libacadsharp_native.a` and `lib/libacadsharp_native_init.a` are "
        "present only when the static smoke linked and ran on this target; "
        "`metadata/LINKINFO.json` records that as `static_certified`. Link the "
        "init archive whole and ahead of the main one: it carries the runtime's "
        "static initialiser and nothing references it, so without "
        "`--whole-archive` the link succeeds and the first call aborts."
    )
    return f"""\
# {name}

ACadSharp {split_version(version)[0]} behind the VIPRS CAD C ABI, built with
.NET NativeAOT. No .NET runtime is needed to use it.

    lib/       the shared library, and the static archive where one certified
    include/   viprs_acadsharp.h, the frozen ABI this library implements
    docs/      ABI.md, WIRE.md and LINKINFO.md, the three frozen contracts
    metadata/  LINKINFO.json, BUILDINFO.json, CHECKSUMS.txt
    LICENSES/  ACadSharp's MIT licence and the third-party notices

Everything needed to write a consumer is in here. `docs/ABI.md` is the
prose half of the header: ownership, threading, the error model and the
fingerprint handshake. `docs/WIRE.md` is the complete definition of the
batch stream the decode calls emit, which is not visible in the header at
all. `docs/LINKINFO.md` defines every field of `metadata/LINKINFO.json`,
and carries the static linking recipe, which is the part that is subtle
enough to get wrong twice.

Read `metadata/LINKINFO.json` rather than guessing: it carries the Rust
target triple, the ABI and wire versions, the header's sha256 and
fingerprint, `shared_system_libraries` measured from the shared library's
own NEEDED list, and, when the static smoke certified this target, the
`static_*` fields measured from that link. {static_note}

Verify the archive before using it:

    acadsharp/scripts/verify_archive.sh {name}.tgz

Built from the pinned upstream tarball recorded in `BUILDINFO.json`.
Artifact version {version}.
"""


def _measured_code(facts, key):
    """One recorded fact as an integer, or None when it was not recorded.

    None rather than a substitute: `make_linkinfo` refuses the field by
    name, which says which measurement is missing, and a number invented
    here would describe a library nobody asked.
    """
    value = facts.get(key, "").strip()
    return int(value) if value.isdigit() else None


def finish_archive(staging_root, plat, arch, facts, *, builder_image, version=None):
    """Write the manifests, the README and CHECKSUMS.txt into a staged tree."""
    version = version or read_version()
    static_path = os.path.join(staging_root, "lib", STATIC_LIBRARY_NAME)
    init_path = os.path.join(staging_root, "lib", STATIC_INIT_LIBRARY_NAME)
    certified = (
        facts.get("static_ok") == "1" and os.path.isfile(static_path) and os.path.isfile(init_path)
    )

    # Measured on every target, from the shared library's own NEEDED list
    # with libc and the loader dropped, because nothing links those by
    # name. This is the list a consumer linking the shared library needs,
    # and it is not the static link's list; they used to share a field.
    shared_system_libraries = facts.get("shared_needed", "").split()

    # The read range as the staged library answered it, not as the shim
    # was compiled. The smoke calls viprs_acad_get_capabilities_v1 against the
    # library that is about to be packed and prints what came back; this
    # is that answer on its way into the manifest. A fact that cannot be
    # parsed is passed through as None so make_linkinfo refuses it by
    # name, rather than being turned into a plausible number here.
    dwg_min = _measured_code(facts, "dwg_version_min")
    dwg_max = _measured_code(facts, "dwg_version_max")

    if certified:
        linkinfo = make_linkinfo(
            plat,
            arch,
            shared_system_libraries=shared_system_libraries,
            dwg_version_min=dwg_min,
            dwg_version_max=dwg_max,
            static_library=STATIC_LIBRARY_NAME,
            static_init_library=STATIC_INIT_LIBRARY_NAME,
            static_certified=True,
            static_system_libraries=facts.get("static_system_libraries", "").split(),
            static_link_args=[a for a in facts.get("static_link_args", "").split() if a],
            version=version,
        )
    else:
        linkinfo = make_linkinfo(
            plat,
            arch,
            shared_system_libraries=shared_system_libraries,
            dwg_version_min=dwg_min,
            dwg_version_max=dwg_max,
            version=version,
        )

    warnings = facts.get("aot_warning_count", "").strip()
    buildinfo = make_buildinfo(
        driver_commit=driver_commit(),
        builder_image=builder_image,
        dotnet_version=facts.get("dotnet_version", DOTNET_SDK_VERSION),
        # Present-and-empty is "not measured" too: a tool that rejected the
        # flag leaves an empty substitution in facts.txt, and `get`'s default
        # only fires on an absent key.
        clang_version=facts.get("clang_version", "").strip() or "unknown",
        linker_version=facts.get("linker_version", "").strip() or "unknown",
        aot_warning_count=int(warnings) if warnings.isdigit() else 0,
    )

    meta = os.path.join(staging_root, "metadata")
    os.makedirs(meta, exist_ok=True)
    for name, doc in (("LINKINFO.json", linkinfo), ("BUILDINFO.json", buildinfo)):
        with open(os.path.join(meta, name), "w") as f:
            json.dump(doc, f, indent=2)
            f.write("\n")

    with open(os.path.join(staging_root, "README.md"), "w") as f:
        f.write(archive_readme(plat, arch, version))

    stage_docs(staging_root)

    # An uncertified target must not ship either static archive. Shared-only
    # is a recorded outcome; a `.a` nobody has linked is an invitation.
    if not certified:
        for path in (static_path, init_path):
            if os.path.isfile(path):
                os.remove(path)

    write_checksums(staging_root)
    return linkinfo


def verify_archive(path, log_file=None, prefix="verify"):
    """Run scripts/verify_archive.sh against a packaged .tgz."""
    cmd = ["bash", VERIFY_ARCHIVE_SCRIPT, path]
    if log_file is None:
        result = subprocess.run(cmd, capture_output=True, text=True)
        sys.stdout.write(result.stdout)
        sys.stderr.write(result.stderr)
        rc = result.returncode
    else:
        rc = stream(cmd, log_file, prefix)
    if rc != 0:
        raise RuntimeError(f"verify_archive.sh rejected {os.path.basename(path)} (exit {rc})")


def _write_build_context(ctx):
    """Drop the helpers stage.sh needs into a build context or work dir.

    No platform argument any more: the two per-platform lists used to be
    substituted into the staging script here, and they travel in the
    environment now, so every context holds the same files.
    """
    # bin/ and obj/ are whatever a local `dotnet publish` left behind.
    # Copying them bloats the build context and puts a stale intermediate
    # tree in front of the container's own restore.
    shutil.copytree(
        NATIVE_DIR,
        os.path.join(ctx, "native"),
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("bin", "obj"),
    )
    os.makedirs(os.path.join(ctx, "include"), exist_ok=True)
    shutil.copy2(HEADER_PATH, os.path.join(ctx, "include", "viprs_acadsharp.h"))
    # The csproj reads ../VERSION during the build and generates the string
    # viprs_acad_get_capabilities_v1 reports. Without the file here, msbuild's
    # ReadLinesFromFile returns nothing rather than failing, the generated
    # constant comes out as "", and every archive published so far shipped a
    # library that answers the version question with an empty string.
    shutil.copy2(VERSION_FILE, os.path.join(ctx, "VERSION"))
    # Copied rather than generated: all three are real scripts with their
    # own tests, and a second copy inside a Python string is a second thing
    # to keep right. `stage.sh` was that second copy until #59.
    for name in ("retain_sections.py", "stage.sh", "privatise_unwind.sh"):
        shutil.copy2(os.path.join(SCRIPTS_DIR, name), os.path.join(ctx, name))
    for name in ("stage.sh", "privatise_unwind.sh"):
        os.chmod(os.path.join(ctx, name), 0o755)
    # The patches, under the name the Dockerfile COPYs them by. Copied for
    # the same reason the scripts above are: the file that runs in the
    # container is the file in the tree, and its sha256 is what BUILDINFO
    # records.
    patches = os.path.join(ctx, "patches")
    os.makedirs(patches, exist_ok=True)
    for name in patch_scripts():
        shutil.copy2(os.path.join(PATCHES_DIR, name), os.path.join(patches, name))
    # The two smokes stay generated: each one's body is the entry-point
    # list the shipped header declares, so a hand-maintained copy would
    # be a list that disagrees with the header it is compiled against.
    for name, text in (
        ("archive_smoke.c", archive_smoke_source()),
        ("static_archive_smoke.c", static_smoke_source()),
    ):
        path = os.path.join(ctx, name)
        with open(path, "w") as f:
            f.write(text)
        os.chmod(path, 0o755)
    return ctx


def build_for_job(version, plat, arch, output_dir):
    """Build one cell and return the path to its archive.

    It raises on failure and never returns None. It used to take a keep_going
    flag that no caller ever passed, so the branch behind it was a documented
    behaviour the driver did not have: a reader of this signature would think a
    failed cell could come back as None and write a caller that handled it.

    The first thing it does is refuse a tree it could not describe: both
    manifests state the producing commit, and that is decidable before any
    work rather than after a build.
    """
    refuse_uncommitted_source_tree()
    job = f"{plat}/{arch}"
    log_dir = os.path.join(output_dir, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"{plat}-{arch}.log")

    with open(log_path, "w") as log_file:
        log_file.write(
            f"# acadsharp build log\n# job:     {job}\n# version: {version}\n"
            f"# started: {time.strftime('%Y-%m-%d %H:%M:%S %z')}\n\n"
        )
        log_file.flush()
        try:
            if plat == "mac":
                path, facts = _build_mac_native(version, arch, output_dir, log_file, job)
            else:
                path, facts = _build_docker(version, plat, arch, output_dir, log_file, job)

            if facts.get("shared_smoke_ok") != "1":
                missing = facts.get("missing_exports", "").split()
                if missing:
                    detail = f"the library does not export {', '.join(missing)}"
                elif not facts.get("backing_version"):
                    detail = (
                        "the library reports an empty backing version, so "
                        "viprs_acad_get_capabilities_v1 cannot answer what it is"
                    )
                else:
                    detail = "see the smoke output in the log"
                raise RuntimeError(
                    f"the ABI smoke failed against the staged library: {detail}. "
                    f"The archive is at {path} for inspection; it is not shippable."
                )

            # A target that is supposed to carry a static half and does not.
            #
            # Every step in the static branch of the staging script
            # degrades the same way: it drops the two archives and lets
            # the cell finish, so `static_certified` comes out false, the
            # manifest legally omits the static fields, the verifier is
            # happy because shipping shared-only is a recorded outcome,
            # and the release page shows `false` in a column nobody reads.
            # That is the right behaviour for a target that was never
            # meant to have one and the wrong behaviour for these four,
            # and there was nothing holding them to it.
            #
            # It matters more now than it did. Retaining `__modules` is a
            # new way for the static branch to give up, and it can give up
            # on every ELF target at once (no python3 in the image, a
            # section ILC renamed, an object that will not rewrite).
            # Before, a failure there reddened the cell.
            if rid_for(plat, arch) in STATIC_TARGETS and facts.get("static_ok") != "1":
                raise RuntimeError(
                    f"{job} is a static target and the static half did not certify, so this "
                    f"archive would have published shared-only and green. The build log says "
                    f"why; the archive is at {path} for inspection."
                )

            verify_archive(path, log_file, job)
            log_file.write(f"\n# finished: {time.strftime('%Y-%m-%d %H:%M:%S %z')} (success)\n")
            return path
        except BaseException as exc:
            log_file.write(
                f"\n# finished: {time.strftime('%Y-%m-%d %H:%M:%S %z')} "
                f"(FAILED: {type(exc).__name__}: {exc})\n"
            )
            print(f"\n[{job}] build failed, full log: {log_path}", file=sys.stderr, flush=True)
            raise


def _build_docker(version, plat, arch, output_dir, log_file, job):
    """Build inside a container pinned to the target architecture."""
    rid = rid_for(plat, arch)
    info = TARGETS[rid]
    image_tag = builder_image_tag(version, plat, arch)
    container_name = f"acadsharp-extract-{version}-{plat}-{arch}".lower()
    dir_name = staging_dir_name(plat, arch)
    output_path = os.path.join(output_dir, archive_name(plat, arch))
    builder_image = MUSL_BUILD_IMAGE if plat == "musl" else LINUX_BUILD_IMAGE

    print(
        f"\n{'=' * 60}\n  Building ACadSharp {version} for {plat}/{info['cpu']} ({rid})"
        f"\n{'=' * 60}\n",
        flush=True,
    )

    with tempfile.TemporaryDirectory() as ctx:
        with open(os.path.join(ctx, "Dockerfile"), "w") as f:
            f.write(make_dockerfile(version, plat, arch))
        _write_build_context(ctx)
        run_checked(
            [
                "docker",
                "build",
                f"--platform={info['docker_platform']}",
                "--progress=plain",
                "-t",
                image_tag,
                ctx,
            ],
            log_file,
            job,
        )

    with tempfile.TemporaryDirectory() as extract_dir:
        staging_dest = os.path.join(extract_dir, dir_name)
        facts_path = os.path.join(extract_dir, "facts.txt")
        try:
            run_checked(
                [
                    "docker",
                    "create",
                    f"--platform={info['docker_platform']}",
                    "--name",
                    container_name,
                    image_tag,
                ],
                log_file,
                job,
            )
            run_checked(["docker", "cp", f"{container_name}:/staging", staging_dest], log_file, job)
            run_checked(
                ["docker", "cp", f"{container_name}:/work/facts.txt", facts_path], log_file, job
            )
        finally:
            subprocess.run(["docker", "rm", "-f", container_name], capture_output=True)

        facts = read_facts(facts_path)
        finish_archive(
            staging_dest, plat, arch, facts, builder_image=builder_image, version=version
        )
        run_checked(["tar", "czf", output_path, "-C", extract_dir, dir_name], log_file, job)

    size_kb = os.path.getsize(output_path) / 1024
    print(f"[{job}] -> {output_path} ({size_kb:.0f} KB)", flush=True)
    return output_path, facts


def _build_mac_native(version, arch, output_dir, log_file, job):
    """Build on the macOS host with the SDK, with no container involved.

    NativeAOT does not support cross-OS compilation, so there is no way
    to produce this from a Linux container and no way to test it from
    one either. `macos-15` is the runner, which is what release.yml
    already uses for pdfium.
    """
    if sys.platform != "darwin":
        raise RuntimeError(
            "the mac cell needs a macOS host: NativeAOT cannot cross-compile to macOS "
            "and there is no macOS container image. Run this job on macos-15."
        )

    dir_name = staging_dir_name("mac", arch)
    output_path = os.path.join(output_dir, archive_name("mac", arch))
    workspace = os.path.join(output_dir, f"workspace-mac-{arch}")
    staging = os.path.join(workspace, dir_name)
    rid = rid_for("mac", arch)

    if os.path.isdir(workspace):
        shutil.rmtree(workspace)
    os.makedirs(workspace)

    require_dotnet()
    src = fetch_source(split_version(version)[0], os.path.join(workspace, "src"))
    work = os.path.join(workspace, "work")
    os.makedirs(work, exist_ok=True)
    _write_build_context(work)

    publish_log = os.path.join(workspace, "publish-shared.log")
    with open(publish_log, "w") as log:
        rc = subprocess.run(
            publish_command(rid, project=os.path.join(work, "native", os.path.basename(PROJECT)))
            + [f"-p:AcadSharpProject={os.path.join(src, 'src', 'ACadSharp', 'ACadSharp.csproj')}"],
            cwd=os.path.join(work, "native"),
            stdout=log,
            stderr=subprocess.STDOUT,
        ).returncode
    if rc != 0:
        raise RuntimeError(f"dotnet publish failed for {rid}; see {publish_log}")

    env = dict(os.environ, WANT_STATIC="0", WORK=work, STAGING=staging, **stage_env("mac"))
    run_checked(
        ["sh", os.path.join(work, "stage.sh"), rid, "mac", src, abi_fingerprint(), publish_log],
        log_file,
        job,
        env=env,
        cwd=work,
    )
    facts = read_facts(os.path.join(work, "facts.txt"))
    finish_archive(
        staging, "mac", arch, facts, builder_image=f"macos {platform.mac_ver()[0]}", version=version
    )

    tar_env = dict(os.environ, COPYFILE_DISABLE="1")
    run_checked(["tar", "czf", output_path, "-C", workspace, dir_name], log_file, job, env=tar_env)
    return output_path, facts


# ---------------------------------------------------------------------------
# Dependency checks
# ---------------------------------------------------------------------------


def _install_hint(tool):
    is_mac = sys.platform == "darwin"
    hints = {
        "docker": {
            "mac": "Install Docker Desktop: https://docs.docker.com/desktop/install/mac-install/",
            "linux": "Install Docker Engine: https://docs.docker.com/engine/install/",
        },
        "dotnet": {
            "mac": f"Install the .NET {DOTNET_SDK_VERSION} SDK: https://dot.net/download",
            "linux": f"Install the .NET {DOTNET_SDK_VERSION} SDK: https://dot.net/download",
        },
        "gh": {
            "mac": "Install GitHub CLI: `brew install gh` (or see https://cli.github.com/).",
            "linux": "Install GitHub CLI: https://cli.github.com/",
        },
        "git": {
            "mac": "Install git: `brew install git` (or run `xcode-select --install`).",
            "linux": "Install git: `sudo apt install git` or the distro equivalent.",
        },
    }
    return hints[tool]["mac" if is_mac else "linux"]


def check_dependencies(upload, platforms):
    """Verify the tools each requested platform needs are present."""
    errors = []
    plats = list(platforms)
    needs_docker = any(p != "mac" for p in plats) if plats else True
    needs_native = "mac" in plats

    if needs_docker:
        if not shutil.which("docker"):
            errors.append(f"docker not found. {_install_hint('docker')}")
        elif subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
            errors.append("Docker daemon is not running.")

    if needs_native:
        if sys.platform != "darwin":
            errors.append(
                "the mac cell needs a macOS host: NativeAOT cannot cross-compile to "
                "macOS and there is no macOS container image. Run it on macos-15."
            )
        elif not shutil.which("dotnet"):
            errors.append(
                f"dotnet not found (required for the mac cell). {_install_hint('dotnet')}"
            )

    if upload:
        if not shutil.which("gh"):
            errors.append(f"gh CLI not found (required for --upload). {_install_hint('gh')}")
        elif subprocess.run(["gh", "auth", "status"], capture_output=True).returncode != 0:
            errors.append("gh CLI is not authenticated with GitHub. Run `gh auth login`.")
        if not shutil.which("git"):
            errors.append(f"git not found (required for --upload). {_install_hint('git')}")

    if errors:
        print("Missing or misconfigured dependencies:\n")
        for err in errors:
            print(f"  - {err}")
        sys.exit(1)


# ---------------------------------------------------------------------------
# Release
# ---------------------------------------------------------------------------


def release_notes(version):
    """Body of the ``acadsharp-<version>`` release."""
    upstream, shim = split_version(version)
    return (
        f"ACadSharp {upstream} behind the VIPRS CAD C ABI, built with .NET NativeAOT "
        f"(shim revision {shim}). No .NET runtime is needed to use these.\n\n"
        "Each archive contains:\n"
        "- `lib/libacadsharp_native.so` (`.dylib` on mac), the shared library\n"
        "- `lib/libacadsharp_native.a` and `lib/libacadsharp_native_init.a`, the "
        "static archives, where the static smoke certified them\n"
        "- `include/viprs_acadsharp.h`, the frozen C ABI\n"
        "- `docs/ABI.md`, `docs/WIRE.md` and `docs/LINKINFO.md`, the three frozen "
        "contracts: what the calls mean, what the batch stream holds, and how to link "
        "this\n"
        "- `metadata/LINKINFO.json`: Rust triple, ABI fields and the measured link facts\n"
        "- `metadata/BUILDINFO.json`: what produced the binaries\n"
        "- `metadata/CHECKSUMS.txt`: sha256 of every other file\n"
        "- `LICENSES/`: ACadSharp's MIT licence and the third-party notices\n\n"
        f"Source: {source_url(upstream)}\n"
        f"sha256: `{source_sha256(upstream)}`\n"
        f"Upstream commit: `{source_commit(upstream)}`\n"
        f".NET SDK: `{DOTNET_SDK_VERSION}`"
    )


def upload_release(version, built_files):
    """Create or update the acadsharp-<version> Release with the built assets."""
    tag = release_tag(version)
    exists = (
        subprocess.run(
            ["gh", "release", "view", tag, "-R", GITHUB_REPO], capture_output=True
        ).returncode
        == 0
    )
    if not exists:
        print(f"Release '{tag}' doesn't exist, creating...", flush=True)
        subprocess.run(
            [
                "gh",
                "release",
                "create",
                tag,
                "-R",
                GITHUB_REPO,
                "--title",
                f"ACadSharp {version}",
                "--notes",
                release_notes(version),
            ],
            check=True,
        )
    else:
        print(f"Release '{tag}' exists, appending/replacing assets...", flush=True)

    subprocess.run(
        ["gh", "release", "upload", tag, "-R", GITHUB_REPO, "--clobber", *built_files],
        check=True,
    )
    print(f"\nRelease: https://github.com/{GITHUB_REPO}/releases/tag/{tag}", flush=True)


def _print_summary(version, built_files, failures, output_dir, uploaded):
    width = min(shutil.get_terminal_size().columns if sys.stdout.isatty() else 72, 72)
    bar = "=" * width
    print()
    print(bar)
    if uploaded:
        tag = release_tag(version)
        print(f"  {'Published to' if not failures else 'Partial publish to'} {tag}")
        print(f"  https://github.com/{GITHUB_REPO}/releases/tag/{tag}")
    elif built_files:
        print(f"  Build complete{'' if not failures else ' (with failures)'}")
        print(f"  Archives in: {output_dir}/")
    else:
        print("  No archives built.")

    for path in built_files:
        size_kb = os.path.getsize(path) / 1024
        verb = "published" if uploaded else "built"
        print(f"  ok  {os.path.basename(path)}  ({size_kb:.0f} KB)  [{verb}]")

    if failures:
        print()
        for job_id, exc in failures:
            print(f"  FAILED  {job_id}  ({exc})")
        print()
        print(f"  Logs: {os.path.join(output_dir, 'logs')}/")
    print(bar)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--arch",
        choices=["amd64", "x86_64", "x64", "arm64", "aarch64"],
        metavar="ARCH",
        help="build for a single cpu (default: both). x86_64/x64 alias amd64.",
    )
    parser.add_argument(
        "--platform",
        choices=PLATFORMS,
        nargs="+",
        default=None,
        help=(
            "target platform(s). Default matrix: linux/amd64, linux/arm64, musl/amd64, "
            "musl/arm64. `mac` needs a macOS host and is excluded from the default."
        ),
    )
    parser.add_argument(
        "--target",
        action="append",
        choices=sorted(TARGETS),
        help="a .NET runtime identifier to build, repeatable. An alias for the cell.",
    )
    parser.add_argument(
        "--version",
        default=None,
        metavar="VERSION",
        help=(
            "artifact version to build, e.g. 3.7.1-viprs.1. Defaults to the contents "
            "of acadsharp/VERSION. The release workflow passes its dispatch override "
            "here, so the archives, the tag and LINKINFO.json agree on one number."
        ),
    )
    parser.add_argument("--parallel", action="store_true", help="fan out every cell at once")
    parser.add_argument("--plan", action="store_true", help="print the commands and stop")
    parser.add_argument("--upload", action="store_true", help="verify, then publish to Releases")
    parser.add_argument("--output-dir", default="./bin", help="output directory (default: ./bin)")
    args = parser.parse_args(argv)

    try:
        args.arch = normalize_arch(args.arch)
    except ValueError as exc:
        parser.error(str(exc))

    version = args.version or read_version()
    try:
        upstream, shim = split_version(version)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        source_sha256(upstream)
        source_commit(upstream)
    except KeyError as exc:
        parser.error(str(exc))

    if args.target:
        jobs = [(TARGETS[rid]["platform"], TARGETS[rid]["arch"]) for rid in args.target]
    else:
        jobs = resolve_jobs(args.platform, args.arch)

    print(
        f"ACadSharp {upstream}, shim revision {shim}, from {source_url(upstream)}\n"
        f"ABI version {header_versions()[0]}, fingerprint {abi_fingerprint()}",
        flush=True,
    )

    if args.plan:
        for plat, arch in jobs:
            rid = rid_for(plat, arch)
            print(
                f"{plat}/{arch}  rid={rid}  triple={rust_triple(plat, arch)}  "
                f"-> {archive_name(plat, arch)}"
            )
            print("  " + " ".join(publish_command(rid)))
            if rid in STATIC_TARGETS:
                print("  " + " ".join(publish_command(rid, static=True)))
        return 0

    output_dir = os.path.abspath(args.output_dir)
    os.makedirs(output_dir, exist_ok=True)
    check_dependencies(upload=args.upload, platforms={plat for plat, _ in jobs})

    host_arch = ARCH_ALIASES.get(platform.machine(), platform.machine())
    foreign = [f"{p}/{a}" for p, a in jobs if p != "mac" and a != host_arch]
    if foreign and sys.platform != "darwin":
        print(
            f"Host CPU arch is '{platform.machine()}', so {', '.join(foreign)} needs a "
            "runner of that architecture. .NET does not support QEMU and the SDK ships "
            "no cross toolchain; ADR 0001 measured both.",
            file=sys.stderr,
            flush=True,
        )

    built_files = []
    failures = []
    try:
        if args.parallel and len(jobs) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs)) as pool:
                futures = {
                    pool.submit(build_for_job, version, plat, arch, output_dir): (plat, arch)
                    for plat, arch in jobs
                }
                for future in concurrent.futures.as_completed(futures):
                    plat, arch = futures[future]
                    try:
                        built_files.append(future.result())
                    except (RuntimeError, subprocess.CalledProcessError, OSError) as exc:
                        failures.append((f"{plat}/{arch}", exc))
        else:
            for plat, arch in jobs:
                try:
                    built_files.append(build_for_job(version, plat, arch, output_dir))
                except (RuntimeError, subprocess.CalledProcessError, OSError) as exc:
                    failures.append((f"{plat}/{arch}", exc))

        built_files = sorted(p for p in built_files if p)

        if args.upload and built_files:
            upload_release(version, built_files)
        elif args.upload:
            print("\nNo archives built, so nothing to upload.", file=sys.stderr)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130

    _print_summary(version, built_files, failures, output_dir, args.upload and bool(built_files))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
