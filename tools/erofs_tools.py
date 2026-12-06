"""Check the EROFS features used by the DSU builder without device access."""
from io import BytesIO
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile

import onn2026 as o

SUPPORTED_VERSION = "1.7.1"
HELP = ("Install erofs-utils 1.7.1 exactly. It is the only supported version; older "
        "and newer releases can produce an incompatible temporary root image. See "
        "docs/HOST_TOOLS.md for installation instructions, then resume with the "
        "existing work folder.")


def run_probe(argv, description):
    try:
        result = subprocess.run([str(value) for value in argv], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, errors="replace", timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise o.Stop(f"EROFS host check could not {description}: {error}.\n{HELP}") from error
    o.require(result.returncode == 0,
              f"EROFS host check could not {description} using {argv[0]} "
              f"(exit {result.returncode}):\n{result.stdout[-4096:].strip()}\n{HELP}")


def require_version(path, program):
    """Require the exact erofs-utils release used for the verified DSU builds."""
    try:
        result = subprocess.run([path, "-V"], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, errors="replace", timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise o.Stop(f"EROFS host check could not read the version from {path}: {error}.\n{HELP}") from error
    match = re.search(rf"(?m)^{re.escape(program)}[ \t]+(\S+)[ \t]*$", result.stdout)
    output = result.stdout[-4096:].strip() or "(no version output)"
    o.require(match,
              f"EROFS host check could not determine the version of {path} from `{path} -V`:\n"
              f"{output}\n{HELP}")
    version = match.group(1)
    o.require(version == SUPPORTED_VERSION,
              f"Unsupported EROFS tool version: {path} reports {program} {version}.\n"
              f"erofs-utils {SUPPORTED_VERSION} is the only supported version. Other versions "
              "can build an incompatible temporary Android image and cause the root installation "
              f"to fail.\n{HELP}")


def check_erofs_tools(mkfs_erofs, fsck_erofs):
    """Require 1.7.1, then build and extract an image with the actual DSU flags.

    Both binaries are checked because custom paths can select different installations.
    The round-trip probe remains as a feature and linkage check. Its short limit does
    not change the full build's 15-minute deadline.
    """
    resolved = []
    for tool in (mkfs_erofs, fsck_erofs):
        path = shutil.which(tool)
        o.require(path, f"EROFS tool is missing or not executable: {tool}.\n{HELP}")
        resolved.append(path)
    require_version(resolved[0], "mkfs.erofs")
    require_version(resolved[1], "fsck.erofs")
    with tempfile.TemporaryDirectory(prefix="onn26-erofs-check-") as directory:
        root = Path(directory)
        archive, image, extracted = root / "probe.tar", root / "probe.erofs", root / "extracted"
        payload = b"onn2026 EROFS host compatibility check\n" * 2048
        with tarfile.open(archive, "w", format=tarfile.PAX_FORMAT) as stream:
            folder = tarfile.TarInfo(".")
            folder.type, folder.mode = tarfile.DIRTYPE, 0o755
            stream.addfile(folder)
            item = tarfile.TarInfo("probe.txt")
            item.mode, item.size = 0o644, len(payload)
            stream.addfile(item, BytesIO(payload))
            link = tarfile.TarInfo("probe-link")
            link.type, link.mode, link.linkname = tarfile.SYMTYPE, 0o777, "probe.txt"
            stream.addfile(link)
        run_probe([resolved[0], "--tar=f", "-zlz4hc,9", "-C4096", "-T1230768000", image, archive],
                  "build a compressed image from tar input")
        run_probe([resolved[1], "--extract=" + str(extracted), "--no-preserve", image],
                  "extract files into a directory")
        file, link = extracted / "probe.txt", extracted / "probe-link"
        o.require(file.is_file() and not file.is_symlink() and file.read_bytes() == payload and
                  link.is_symlink() and os.readlink(link) == "probe.txt",
                  "EROFS tools exited successfully but did not extract the expected files.\n" + HELP)
