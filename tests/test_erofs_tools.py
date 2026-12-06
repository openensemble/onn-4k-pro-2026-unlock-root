"""Host tool compatibility and early refusal; no ADB or device access."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import guide
import onn2026 as o
from tools import build_dsu, erofs_tools

MKFS, FSCK = shutil.which("mkfs.erofs"), shutil.which("fsck.erofs")


class ErofsToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)

    def tool(self, name, source):
        path = self.folder / name
        path.write_text("#!" + sys.executable + "\n" + source)
        path.chmod(0o755)
        return str(path)

    def versioned_tool(self, name, program, source, version="1.7.1", version_exit=0):
        version_check = ("import sys\n"
                         "if sys.argv[1:] == ['-V']:\n"
                         f"    print({program + ' ' + version!r})\n"
                         f"    sys.exit({version_exit})\n")
        return self.tool(name, version_check + source)

    @unittest.skipUnless(MKFS and FSCK, "Install erofs-utils for the actual tool round trip")
    def test_actual_tools_build_and_extract_compressed_files_and_symlinks(self):
        temporary = tempfile.TemporaryDirectory
        with patch.object(erofs_tools.tempfile, "TemporaryDirectory",
                          side_effect=lambda **kwargs: temporary(dir=self.folder, **kwargs)):
            erofs_tools.check_erofs_tools(MKFS, FSCK)
        self.assertEqual(list(self.folder.iterdir()), [])

    @unittest.skipUnless(MKFS, "Install erofs-utils for the extraction fixtures")
    def test_legacy_extract_option_error_includes_selected_tool_and_upgrade(self):
        old = self.versioned_tool(
            "old-fsck", "fsck.erofs",
            "print('option --extract does not allow an argument', file=sys.stderr)\nsys.exit(1)\n")
        with self.assertRaisesRegex(o.Stop, "--extract does not allow an argument") as stopped:
            erofs_tools.check_erofs_tools(MKFS, old)
        self.assertIn(old, str(stopped.exception))
        self.assertIn("docs/HOST_TOOLS.md", str(stopped.exception))

    @unittest.skipUnless(MKFS, "Install erofs-utils for the extraction fixtures")
    def test_successful_integrity_check_without_extracted_files_is_rejected(self):
        no_extract = self.versioned_tool(
            "check-only-fsck", "fsck.erofs", "print('image integrity checked')\n")
        with self.assertRaisesRegex(o.Stop, "did not extract the expected files"):
            erofs_tools.check_erofs_tools(MKFS, no_extract)

    def test_missing_tar_support_stops_before_extraction(self):
        old = self.versioned_tool(
            "old-mkfs", "mkfs.erofs",
            "print('unrecognized option --tar=f', file=sys.stderr)\nsys.exit(1)\n", version_exit=1)
        marker = self.folder / "fsck-ran"
        unused = self.versioned_tool(
            "unused-fsck", "fsck.erofs",
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
        with self.assertRaisesRegex(o.Stop, "unrecognized option --tar=f"):
            erofs_tools.check_erofs_tools(old, unused)
        self.assertFalse(marker.exists())

    def test_every_non_1_7_1_version_is_rejected_before_build(self):
        for program in ("mkfs.erofs", "fsck.erofs"):
            for version in ("1.7", "1.7.10", "1.9.6"):
                with self.subTest(program=program, version=version):
                    marker = self.folder / (program + "-" + version + "-ran")
                    body = f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
                    mkfs = self.versioned_tool(
                        "version-test-mkfs", "mkfs.erofs", body,
                        version=version if program == "mkfs.erofs" else "1.7.1", version_exit=1)
                    fsck = self.versioned_tool(
                        "version-test-fsck", "fsck.erofs", body,
                        version=version if program == "fsck.erofs" else "1.7.1")
                    with self.assertRaises(o.Stop) as stopped:
                        erofs_tools.check_erofs_tools(mkfs, fsck)
                    message = str(stopped.exception)
                    self.assertIn(version, message)
                    self.assertIn("erofs-utils 1.7.1 is the only supported version", message)
                    self.assertFalse(marker.exists())

    def test_unrecognized_version_output_is_rejected_before_build(self):
        marker = self.folder / "unversioned-tool-ran"
        unknown = self.tool(
            "unversioned-mkfs",
            "import sys\n"
            "if sys.argv[1:] == ['-V']:\n"
            "    print('unknown EROFS build')\n"
            "    sys.exit(1)\n"
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
        fsck = self.versioned_tool("supported-fsck", "fsck.erofs", "pass\n")
        with self.assertRaisesRegex(o.Stop, "could not determine the version"):
            erofs_tools.check_erofs_tools(unknown, fsck)
        self.assertFalse(marker.exists())

    def test_guide_rejects_incompatible_tools_during_host_setup(self):
        args = SimpleNamespace(mkfs_erofs="mkfs.erofs", fsck_erofs="fsck.erofs", secilc="secilc")
        with patch.object(guide.platform, "system", return_value="Linux"), \
             patch.object(guide.platform, "machine", return_value="x86_64"), \
             patch.object(guide.shutil, "which", return_value="/fixture/tool"), \
             patch.object(guide, "check_erofs_tools", side_effect=o.Stop("incompatible EROFS tools")):
            # No NDK selection or other setup may be attempted after this fails.
            with self.assertRaisesRegex(o.Stop, "incompatible EROFS tools"):
                guide.host_setup(args, None)

    def test_direct_or_resumed_builder_checks_tools_before_reading_inputs(self):
        args = SimpleNamespace(mkfs_erofs="mkfs.erofs", fsck_erofs="fsck.erofs", serial="JUSATOOLTEST", slot="_b")
        with patch.object(build_dsu, "check_erofs_tools", side_effect=o.Stop("incompatible EROFS tools")), \
             redirect_stdout(StringIO()):
            with self.assertRaisesRegex(o.Stop, "incompatible EROFS tools"):
                build_dsu.build(args)

    def test_stuck_probe_has_a_bounded_wait_and_upgrade_diagnostic(self):
        def timeout(argv, **kwargs):
            self.assertEqual(kwargs["timeout"], 30)
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        with patch.object(erofs_tools.subprocess, "run", side_effect=timeout):
            with self.assertRaisesRegex(o.Stop, "docs/HOST_TOOLS.md"):
                erofs_tools.run_probe(["fixture-tool"], "check a tiny image")


if __name__ == "__main__":
    unittest.main()
