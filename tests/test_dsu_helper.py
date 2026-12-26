"""Compile the DSU root helper with host stubs that omit ro.gsid.image_running."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROFILE = json.loads((ROOT / "profile.json").read_text())
ROW = PROFILE["variants"]["jarvis2-row-14743720"]


class DsuHelper(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("cc"):
            raise unittest.SkipTest("A host C compiler is needed for native DSU guards")
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / "sys").mkdir()
        (root / "sys/system_properties.h").write_text(
            "#define PROP_VALUE_MAX 92\nint __system_property_get(const char *, char *);\n")
        binding = {
            "ONN26_SERIAL": ROW["serial_prefixes"][0] + "DSUTEST001",
            "ONN26_FINGERPRINT": ROW["dsu_fingerprint"],
            "ONN26_BOOTLOADER": ROW["bootloader"],
            "ONN26_SLOT": "_a",
        }
        (root / "onn26_binding.h").write_text("".join(
            "#define " + key + " " + json.dumps(value) + "\n" for key, value in binding.items()))
        stub = root / "android-stub.c"
        stub.write_text('''#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <unistd.h>
#include "onn26_binding.h"
static uid_t real_uid = 2000;
uid_t getuid(void) { return real_uid; }
uid_t geteuid(void) { return 0; }
gid_t getgid(void) { return 0; }
int setgroups(size_t size, const gid_t *list) { (void)size; (void)list; return 0; }
int setresgid(gid_t rgid, gid_t egid, gid_t sgid) { (void)rgid; (void)egid; (void)sgid; return 0; }
int setresuid(uid_t ruid, uid_t euid, uid_t suid) { (void)euid; (void)suid; real_uid = ruid; return 0; }
int execl(const char *path, const char *arg, ...) {
    (void)path; (void)arg;
    puts("HELPER_GUARDS_PASSED");
    fflush(stdout);
    _exit(0);
}
/* No ro.gsid.* property is exposed: only the root-only marker can prove DSU. */
int __system_property_get(const char *key, char *out) {
    const char *value = NULL;
    if (!strcmp(key, "ro.serialno")) value = ONN26_SERIAL;
    else if (!strcmp(key, "ro.build.fingerprint")) value = ONN26_FINGERPRINT;
    else if (!strcmp(key, "ro.bootloader")) value = ONN26_BOOTLOADER;
    else if (!strcmp(key, "ro.boot.slot_suffix")) value = ONN26_SLOT;
    else if (!strcmp(key, "ro.boot.flash.locked")) value = "0";
    if (!value) { out[0] = 0; return 0; }
    strcpy(out, value);
    return (int)strlen(value);
}
''')
        cls.root = root
        cls.binary = root / "dsu-helper-fixture"
        defines = []
        for macro, name in (("ONN26_DSU_BOOTED", "booted"),
                            ("ONN26_DSU_INSTALL_STATUS", "install_status"),
                            ("ONN26_DSU_ONE_SHOT_BOOT", "one_shot_boot")):
            defines.append('-D' + macro + '="' + str(root / name) + '"')
        subprocess.run(["cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                        "-I", str(root), *defines, str(ROOT / "native/dsu_console.c"), str(stub),
                        "-o", str(cls.binary)], check=True, capture_output=True, text=True, timeout=30)

    def run_helper(self, booted="1", install_status="disabled", one_shot="1", omit_booted=False):
        for name, value in (("booted", booted), ("install_status", install_status),
                            ("one_shot_boot", one_shot)):
            path = self.root / name
            if omit_booted and name == "booted":
                path.unlink(missing_ok=True)
                continue
            path.write_text(value)
        return subprocess.run([str(self.binary)], capture_output=True, text=True, timeout=5)

    def test_root_only_marker_guards_replace_the_hidden_property(self):
        source = (ROOT / "native/dsu_console.c").read_text()
        self.assertNotIn("ro.gsid.image_running", source)
        result = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "HELPER_GUARDS_PASSED")

    def test_running_install_and_single_use_markers_are_all_required(self):
        for name, value, expected, changes in (
                ("booted", "0", "DSU is not running", {"booted": "0"}),
                ("booted", None, "booted", {"omit_booted": True}),
                ("install_status", "ok", "DSU is not durably disabled", {"install_status": "ok"}),
                ("one_shot_boot", "0", "single-use DSU required", {"one_shot": "0"})):
            with self.subTest(name=name, value=value):
                result = self.run_helper(**changes)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(expected, result.stderr)


if __name__ == "__main__":
    unittest.main()
