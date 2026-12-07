#!/usr/bin/env python3
"""Pinned jarvis2 workflow. No startup edits or automatic write/reboot retries."""
import argparse
from contextlib import contextmanager, ExitStack, nullcontext
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import struct
import subprocess
import sys
import time
import urllib.request
import uuid
import zipfile
from datetime import datetime, timezone
from connection_identity import FIELDS, SERIAL_PATTERN
from guide_core import Stop, require, now
import diagnostics

ROOT = Path(__file__).resolve().parent
PROFILE = json.loads((ROOT / "profile.json").read_text())
IDENTITY = FIELDS
UNLOCKED = {"ro.boot.flash.locked": "0", "ro.boot.vbmeta.device_state": "unlocked",
            "ro.boot.verifiedbootstate": "orange"}
MODIFYING_COMMANDS = {"fetch-inputs", "unlock", "prepare-root", "build-dsu", "stage-dsu", "boot-dsu",
                      "install-root", "cleanup-root", "disable-updates", "enable-updates"}


@contextmanager
def operation_lock(work):
    """Serialize changes to shared receipts and this checkout's build cache."""
    directories = sorted({(ROOT / "work").resolve(), Path(work).resolve()})
    with ExitStack() as stack:
        for directory in directories:
            directory.mkdir(parents=True, exist_ok=True)
            lock = stack.enter_context((directory / "guide.lock").open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Stop("Another guide is already open or a modifying command is using these records. "
                           "Finish it before starting another.") from None
        yield


def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def save(path, value, exclusive=False):
    """Durable receipt; exclusive attempts cannot silently replace earlier ones."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if exclusive else os.O_TRUNC)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def parse_props(text):
    return dict(re.findall(r"^\[([^\]]+)\]: \[(.*)\]$", text, re.M))


def parse_events(text):
    try:
        events = [json.loads(line) for line in text.splitlines()]
    except (TypeError, ValueError) as error:
        raise Stop("Malformed native response; inspect receipts, no retry") from error
    require(events and all(isinstance(row, dict) for row in events),
            "Unexpected native response; inspect receipts, no retry")
    return events


def parse_lock_state(text):
    rows = [event for event in parse_events(text) if event.get("stage") == "lock_state"]
    require(len(rows) == 1 and rows[0].get("rc") == 0 and rows[0].get("ret") == "0x00000000"
            and type(rows[0].get("a")) is int and rows[0]["a"] in (0, 1),
            "No valid trusted-state response")
    return rows[0]["a"]


def active_profile(binding):
    """Keep the native identity; recognize only a pinned guest by build and bootloader.

    ``ro.gsid.image_running`` is not relied on: it was not visible on the
    14743720 DSU guest used for this fix. Running DSU state is checked separately
    with ``gsi_tool status`` and, inside the root helper, with the root-only
    ``/metadata/gsi/dsu/booted`` marker.
    """
    for profile in (PROFILE, *PROFILE.get("variants", {}).values()):
        if binding.get("ro.build.fingerprint") == profile["fingerprint"]:
            return profile
    for profile in (PROFILE, *PROFILE.get("variants", {}).values()):
        if (profile.get("dsu_fingerprint")
                and binding.get("ro.build.fingerprint") == profile["dsu_fingerprint"]
                and binding.get("ro.bootloader") == profile["bootloader"]):
            return profile
    raise Stop("Unsupported or changed device: ro.build.fingerprint")


def require_dsu_support(binding):
    profile = active_profile(binding)
    require(profile.get("dsu_root_supported") is True,
            "DSU rooting is not enabled for this exact firmware profile. See the supported firmware instructions.")
    return profile


def dsu_fingerprint(binding):
    profile = require_dsu_support(binding)
    return profile.get("dsu_fingerprint", profile["fingerprint"])


def dsu_source_profile(binding):
    """Resolve an explicit image source separately from the target's firmware."""
    profile = require_dsu_support(binding)
    source_id = profile.get("dsu_source_profile", profile["id"])
    require(source_id == PROFILE["id"], "Unpinned DSU image source")
    require(profile["init_boot_size"] == PROFILE["init_boot_size"], "DSU source image size mismatch")
    return PROFILE


def require_original_firmware(device, unlocked=False):
    """Reject a running or enabled temporary system before original-firmware work.

    The US profile shares its fingerprint between native Android and its DSU
    guest, so firmware identity alone cannot prove this is the original system.
    ``gsi_tool status`` is readable from adb shell and is authoritative here.
    """
    props = device.identify(unlocked=unlocked)
    profile = active_profile(props)
    require(props.get("ro.build.fingerprint") == profile["fingerprint"],
            "Return to the original Android firmware before this operation")
    # A distinct guest fingerprint already proves the original firmware. Profiles
    # that reuse the native fingerprint as their DSU fingerprint need a runtime
    # check, because `gsi_tool status` is the shell-visible DSU state proof.
    ambiguous = any(other.get("dsu_fingerprint", other["fingerprint"]) == profile["fingerprint"]
                    for other in (PROFILE, *PROFILE.get("variants", {}).values()))
    if ambiguous:
        current = device.text("original-firmware-dsu-state", "gsi_tool", "status")
        require(current in ("normal", "installed\ndisabled"),
                "Return to the original Android with the temporary system disabled before this operation")
    return props


def patch_source_profile(binding, method="dsu"):
    """Resolve each approved method's image source without implying stock provenance."""
    require(method in ("dsu", "usb-fastboot"), "Unknown root method")
    if method == "dsu":
        return dsu_source_profile(binding)
    profile = active_profile(binding)
    require(profile.get("usb_fastboot_patch_source_profile") == PROFILE["id"]
            and profile["init_boot_size"] == PROFILE["init_boot_size"],
            "No USB fastboot patch source is approved for this firmware")
    return PROFILE


def add_root_method_argument(parser):
    # The manual USB flag is documented only in the Canada/ROW instructions.
    # Keep the US guide and ordinary command help free of a USB root choice.
    parser.add_argument("--method", choices=("dsu", "usb-fastboot"), default="dsu",
                        help=argparse.SUPPRESS)


def slot_profile(binding):
    """Select only the explicitly bound slot; never default or change slots."""
    slot = binding.get("ro.boot.slot_suffix")
    profile = active_profile(binding)
    require(slot in ("_a", "_b") and slot in profile["slots"],
            "Unsupported or missing active slot: ro.boot.slot_suffix")
    return profile["slots"][slot]


def root_partition(binding):
    return "/dev/block/by-name/" + slot_profile(binding)["root_partition"]


def validate_identity(props, unlocked=False):
    profile = active_profile(props)
    expected = {"ro.product.device": profile["device"],
                "ro.bootloader": profile["bootloader"]}
    for key, value in expected.items():
        require(props.get(key) == value, "Unsupported or changed device: " + key)
    slot_profile(props)
    serial = props.get("ro.serialno", "")
    require(re.fullmatch(SERIAL_PATTERN, serial),
            "Missing or unexpected jarvis2 hardware serial")
    require(any(serial.startswith(prefix) for prefix in profile["serial_prefixes"]),
            "Hardware serial does not match the pinned firmware region")
    require(profile["abi"] in props.get("ro.product.cpu.abilist", "").split(","),
            "Unsupported userspace ABI")
    if unlocked:
        require(all(props.get(k) == v for k, v in UNLOCKED.items()),
                "Post-reboot Android unlock properties are not proved")
        require(props.get("sys.boot_completed") == "1", "Android boot is incomplete")
    # active_profile already checked the exact observed fingerprint and bootloader.
    # Receipts keep the native firmware identity across both temporary boots.
    return {**{key: props[key] for key in IDENTITY}, "ro.build.fingerprint": profile["fingerprint"]}


def verify_files():
    entries = json.loads((ROOT / "NATIVE_SHA256.json").read_text())
    for relative, expected in entries.items():
        require(digest(ROOT / relative) == expected, "Packaged input changed: " + relative)


class Session:
    def __init__(self, work, purpose):
        self.work = Path(work).resolve()
        self.path = self.work / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                                 + "-" + purpose + "-" + uuid.uuid4().hex[:8])
        self.path.mkdir(parents=True, mode=0o700)
        self.counter = 0

    def run(self, label, argv, timeout=15, check=True, start_new_session=False):
        self.counter += 1
        started = time.monotonic()
        record = {"at": now(), "label": label, "argv": [str(x) for x in argv], "timed_out": False,
                  "timeout_seconds": timeout}
        try:
            p = subprocess.run(record["argv"], capture_output=True, text=True,
                               errors="replace", timeout=timeout, check=False,
                               start_new_session=start_new_session)
            record.update(returncode=p.returncode, stdout=p.stdout, stderr=p.stderr)
        except subprocess.TimeoutExpired as error:
            decode = lambda x: x.decode(errors="replace") if isinstance(x, bytes) else x or ""
            record.update(returncode=None, timed_out=True,
                          stdout=decode(error.stdout), stderr=decode(error.stderr))
        except OSError as error:
            record.update(returncode=None, stdout="", stderr=str(error))
        record["duration_seconds"] = round(time.monotonic() - started, 3)
        receipt = self.path / f"{self.counter:03d}-{label}.json"
        save(receipt, record)
        if check and (record["returncode"] != 0 or record["timed_out"]):
            outcome = (f"timed out after {timeout} seconds" if record["timed_out"] else
                       "could not start" if record["returncode"] is None else f"exited with code {record['returncode']}")
            details = "".join("\n" + stream + ": " + diagnostics.readable(record[stream].strip())
                              for stream in ("stderr", "stdout") if record[stream].strip())
            raise Stop(f"{label} failed: {outcome}.{details}\nNo automatic retry. Command log: {receipt}")
        return record


class Device:
    def __init__(self, session, target, adb):
        require(target and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:%\[\]-]{0,199}", target),
                "Supply one explicit --target ADB address or serial")
        self.s, self.target = session, target
        self.adb = shutil.which(adb or "adb")
        require(self.adb, "ADB not found; supply --adb /path/to/adb")
        self.binding = None
        self.connection_path = None

    def call(self, label, *args, **kwargs):
        # Terminal Ctrl+C must reach the guide's deferred-stop handler without
        # killing ADB in the middle of a protected write. Outside a protected
        # step, subprocess.run still cancels its child on KeyboardInterrupt.
        return self.s.run(label, [self.adb, "-s", self.target, *args], start_new_session=True, **kwargs)

    def shell(self, label, *args, **kwargs):
        return self.call(label, "shell", shlex.join([str(x) for x in args]), **kwargs)

    def text(self, label, *args, **kwargs):
        return self.shell(label, *args, **kwargs)["stdout"].strip()

    def identify(self, unlocked=False):
        props = parse_props(self.text("identity", "getprop"))
        binding = validate_identity(props, unlocked)
        require(self.binding is None or self.binding == binding,
                "Physical device or firmware differs from the saved binding; stop and use reconnect")
        self.binding = binding
        return props

    def boot_id(self):
        value = self.text("boot-id", "cat", "/proc/sys/kernel/random/boot_id")
        require(re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value),
                "Invalid boot ID")
        return value

    def push_checked(self, source, remote):
        self.call("push", "push", str(source), remote, timeout=30)
        actual = self.text("staged-hash", "sha256sum", remote).split()
        require(actual and actual[0] == digest(source), "Staged file hash mismatch")


def lock_state(device):
    verify_files()
    device.identify()
    boot = device.boot_id()
    remote = "/data/local/tmp/oe26-avb-read-" + uuid.uuid4().hex
    device.shell("mkdir-reader", "mkdir", "-m", "700", remote)
    device.push_checked(ROOT / "bin/armeabi-v7a/read_state", remote + "/read_state")
    device.shell("chmod-reader", "chmod", "700", remote + "/read_state")
    result = device.shell("read-secure-state", remote + "/read_state", timeout=10, check=False)
    device.identify()
    require(device.boot_id() == boot, "Boot changed during trusted-state read")
    device.shell("remove-reader", "rm", remote + "/read_state")
    device.shell("remove-reader-dir", "rmdir", remote)
    require(result["returncode"] == 0 and not result["timed_out"], "Trusted read failed; no write")
    return parse_lock_state(result["stdout"]), boot


def status(device, name=None):
    import connection
    props = device.identify()
    state, boot = lock_state(device)
    result = {"at": now(), "binding": device.binding, "boot_id": boot,
              "firmware_profile": active_profile(device.binding)["id"],
              "dsu_root_supported": active_profile(device.binding)["dsu_root_supported"],
              "slot_profile": dict(slot_profile(device.binding)),
              "secure_lock_state": state, "boot_completed": props.get("sys.boot_completed"),
              "boot_properties": {k: props.get(k) for k in UNLOCKED},
              "unlocked_on_current_boot": state == 0 and all(props.get(k) == v for k, v in UNLOCKED.items()),
              "write_invocations": 0, "connection_file": connection.remember(device, name)}
    save(device.s.path / "status.json", result)
    return result


def unlock(device, accepted):
    require(accepted, "Unlocking requires a factory reset in Android Recovery after the unlock reboot, "
            "erasing all user apps, accounts, settings and other local data. "
            "Read the instructions and supply --accept-data-loss.")
    props = require_original_firmware(device)
    profile = active_profile(props)
    state, boot = lock_state(device)
    if state == 0:
        result = {"at": now(), "already_unlocked": True, "write_invocations": 0,
                  "next": "Verify current boot properties; do not repeat unlock."}
        save(device.s.path / "unlock-result.json", result)
        return result
    require(props.get("ro.boot.flash.locked") == "1" and props.get("ro.boot.verifiedbootstate") == "green",
            "Locked boot baseline does not match trusted state")
    identity_hash = hashlib.sha256(props["ro.serialno"].encode()).hexdigest()
    attempt = device.s.work / "devices" / identity_hash / "unlock-attempt.json"
    require(not attempt.exists(), "An unlock attempt already exists. Preserve it; no replay.")
    remote = "/data/local/tmp/oe26-avb-" + uuid.uuid4().hex
    device.shell("mkdir-writer", "mkdir", "-m", "700", remote)
    device.push_checked(ROOT / "bin/armeabi-v7a/unlock_once", remote + "/unlock_once")
    device.shell("chmod-writer", "chmod", "700", remote + "/unlock_once")
    device.identify()
    require(device.boot_id() == boot, "Boot changed before unlock; no write")
    save(attempt, {"at": now(), "binding": device.binding, "boot_id": boot,
                   "session": str(device.s.path), "remote": remote,
                   "max_write_invocations": 1, "automatic_retry": False}, exclusive=True)
    args = [remote + "/unlock_once", "--unlock-once", props["ro.serialno"],
            profile["fingerprint"], profile["bootloader"], device.binding["ro.boot.slot_suffix"], boot,
            remote + "/attempt-consumed"]
    result = device.shell("unlock-once", *args, timeout=15, check=False)
    save(device.s.path / "unlock-execution.json", result)
    # Only remove the executable after confirming the selected hardware again.
    # The consumed marker and host attempt record are retained; neither schedules execution.
    device.identify()
    removed = device.shell("remove-writer", "rm", remote + "/unlock_once", check=False)
    require(result["returncode"] == 0 and not result["timed_out"],
            "Unlock result uncertain or failed. Do not rerun it or reboot automatically.")
    events = parse_events(result["stdout"])
    finish = [e for e in events if e.get("stage") == "finished"]
    require(len(finish) == 1 and finish[0].get("outcome") == 0 and finish[0].get("write_invocations") == 1,
            "Missing exact one-write proof; inspect receipts")
    readback, final_boot = lock_state(device)
    require(readback == 0 and final_boot == boot, "Independent unlock readback failed")
    output = {"at": now(), "binding": device.binding, "boot_id": boot,
              "secure_lock_state": 0, "write_invocations": 1,
              "writer_removed": removed["returncode"] == 0,
              "reboot_requested": False, "persistence_verified": False}
    save(device.s.path / "unlock-result.json", output)
    return output


def download(url, destination, expected, expected_size=None):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        require(digest(destination) == expected, "Existing download hash mismatch: " + str(destination))
        return destination
    temporary = destination.with_name(destination.name + ".partial-" + uuid.uuid4().hex)
    size = 0
    with urllib.request.urlopen(url, timeout=30) as source, temporary.open("xb") as output:
        while chunk := source.read(1024 * 1024):
            output.write(chunk)
            size += len(chunk)
            if size % (32 * 1024 * 1024) == 0:
                print(f"Downloaded {size // (1024 * 1024)} MiB: {destination.name}", flush=True)
        output.flush()
        os.fsync(output.fileno())
    require(expected_size is None or size == expected_size, "Download size mismatch; partial file retained")
    require(digest(temporary) == expected, "Download hash mismatch; partial file retained")
    require(not destination.exists(), "Download destination appeared; refusing replacement")
    temporary.rename(destination)
    return destination


def fetch_inputs(session, binding=None, method="dsu"):
    # Without a selected device this explicitly downloads the default US inputs.
    require(binding is not None or method == "dsu",
            "USB fastboot preparation requires --connection or --target for the intended onn")
    source = patch_source_profile(binding, method) if binding is not None else PROFILE
    verify_files()
    cache = ROOT / "cache"
    apk = download(PROFILE["magisk_url"], cache / "Magisk-v30.7.apk", PROFILE["magisk_apk_sha256"])
    stock = cache / "firmware" / "init_boot.img"
    if not stock.exists():
        ota = download(source["ota_url"], cache / (source["id"] + "-full-ota.zip"),
                       source["ota_sha256"], source["ota_size"])
        # Fixed full OTA only. The extractor rejects delta operations and checks
        # payload, operation and partition hashes before returning an image.
        session.run("extract-init-boot", [sys.executable, ROOT / "tools/extract_full_ota.py",
                    ota, stock.parent, "--partitions", "init_boot"], timeout=180)
    require(digest(stock) == source["init_boot_sha256"], "Extracted source image mismatch")
    result = {"stock_init_boot": str(stock), "magisk_apk": str(apk)}
    if binding is not None and source["id"] != active_profile(binding)["id"]:
        result.update(root_method=method, patch_source_profile=source["id"],
                      patch_source_fingerprint=source["fingerprint"],
                      original_device_backup=False)
    return result


def validate_image(path, stock=False):
    path = Path(path)
    require(path.is_file() and path.stat().st_size == PROFILE["init_boot_size"], "Wrong init_boot image size")
    with path.open("rb") as stream:
        header = stream.read(4096)
    require(header[:8] == b"ANDROID!", "Not an Android boot image")
    kernel, ramdisk = struct.unpack_from("<II", header, 8)
    version = struct.unpack_from("<I", header, 40)[0]
    require(kernel == 0 and version == 4 and 0 < ramdisk <= path.stat().st_size - 4096,
            "Wrong init_boot layout; kernel must be absent, header v4, ramdisk bounded")
    if stock:
        require(digest(path) == PROFILE["init_boot_sha256"], "Stock init_boot differs from the pinned OTA")
    return {"bytes": path.stat().st_size, "sha256": digest(path), "header_version": version,
            "kernel_size": kernel, "ramdisk_size": ramdisk}


def extract_magisk(apk, directory):
    require(digest(apk) == PROFILE["magisk_apk_sha256"], "Magisk APK differs from official pinned release")
    directory.mkdir()
    with zipfile.ZipFile(apk) as archive:
        for name in archive.namelist():
            dest = None
            if name.startswith("lib/armeabi-v7a/lib") and name.endswith(".so"):
                dest = name.rsplit("/", 1)[1][3:-3]
            elif name.startswith("assets/") and (name.endswith(".sh") or name == "assets/stub.apk"):
                dest = name.split("/", 1)[1]
            if dest is not None:
                require(re.fullmatch(r"[A-Za-z0-9_.-]+", dest), "Unexpected archive path")
                (directory / dest).write_bytes(archive.read(name))
    require(all((directory / name).is_file() for name in
                ["busybox", "magisk", "magiskinit", "magiskboot", "init-ld",
                 "stub.apk", "boot_patch.sh", "util_functions.sh"]), "Incomplete Magisk inputs")


def read_android_id(device, label):
    """Keep the exact installation token; Android's hexadecimal long is unpadded."""
    value = device.text(label, "settings", "get", "secure", "android_id")
    require(value not in ("", "null"),
            "Android installation identity unavailable: Android returned no ID. "
            "Finish Android setup and check the saved settings-read receipt. "
            "Keep the work folder; do not reset the onn or repeat the unlock.")
    require(re.fullmatch(r"[0-9a-fA-F]{1,16}", value),
            "Android installation identity unavailable: expected 1 to 16 hexadecimal "
            f"characters; received an invalid {len(value)}-character response. "
            "Keep the work folder and inspect the saved settings-read receipt.")
    return value


def prepare_root(device, stock, apk, method="dsu"):
    props = require_original_firmware(device, unlocked=True)
    source = patch_source_profile(props, method)
    foreign_source = source["id"] != active_profile(props)["id"]
    if method == "usb-fastboot":
        require(device.text("patch-android-state", "gsi_tool", "status") in ("normal", "installed\ndisabled"),
                "Prepare the USB image from the original Android, not an enabled or running DSU")
    state, boot = lock_state(device)
    require(state == 0, "Secure AVB unlock is not proved")
    android_id = read_android_id(device, "android-installation-id")
    stock, apk = Path(stock), Path(apk)
    original = validate_image(stock, stock=True)
    tools = device.s.path / "patch-tools"
    extract_magisk(apk, tools)
    remote = "/data/local/tmp/onn26-patch-" + uuid.uuid4().hex
    script = f'''#!/system/bin/sh
cd {remote} || exit 1
[ "$(id -u)" = 2000 ] || exit 2
export BOOTMODE=true
. ./util_functions.sh
TMPDIR={remote}/work-tmp
mkdir "$TMPDIR" || exit 1
api_level_arch_detect
export SOURCEDMODE=true KEEPVERITY=true KEEPFORCEENCRYPT=true
export PATCHVBMETAFLAG=false RECOVERYMODE=false LEGACYSAR=false
. ./boot_patch.sh ./stock-init_boot.img
'''
    (tools / "patch.sh").write_text(script)
    receipt = {"at": now(), "binding": device.binding, "android_id": android_id,
               "boot_id": boot, "remote": remote, "stock_image": original,
               "magisk_apk_sha256": PROFILE["magisk_apk_sha256"],
               "firmware_written": False, "startup_registration": False, "root_installed": False}
    if foreign_source:
        receipt.pop("stock_image")
        receipt.update(root_method=method, patch_source_profile=source["id"],
                       patch_source_fingerprint=source["fingerprint"], patch_source_image=original,
                       original_device_backup=False)
    if method == "usb-fastboot":
        receipt["fastboot_partition"] = slot_profile(device.binding)["root_partition"]
    save(device.s.path / "patch-request.json", receipt)
    device.shell("mkdir-patch", "mkdir", "-m", "700", remote)
    for path in sorted(tools.iterdir()):
        device.push_checked(path, remote + "/" + path.name)
    device.push_checked(stock, remote + "/stock-init_boot.img")
    device.shell("chmod-busybox", "chmod", "700", remote + "/busybox")
    device.identify(unlocked=True)
    require(device.boot_id() == boot, "Boot changed before image preparation")
    device.shell("patch-local-image-only", "sh", "-c",
                 f"cd {remote} && ASH_STANDALONE=1 ./busybox sh ./patch.sh", timeout=50)
    patched = device.s.path / "patched-init_boot.img"
    device.call("pull-patched-image", "pull", remote + "/new-boot.img", str(patched), timeout=30)
    patched_info = validate_image(patched)
    require(patched_info["sha256"] != original["sha256"], "Image was not changed by the patcher")
    source_name = "patch-source-init_boot.img" if foreign_source else "stock-init_boot.img"
    shutil.copyfile(stock, device.s.path / source_name)
    device.shell("mkdir-verify", "mkdir", remote + "/verify")
    device.shell("unpack-patch-check", "sh", "-c",
                 f"cd {remote}/verify && ../magiskboot unpack ../new-boot.img", timeout=20)
    test = device.shell("cpio-test", "sh", "-c",
                        f"cd {remote}/verify && ../magiskboot cpio ramdisk.cpio test", check=False)
    require(test["returncode"] == 1 and not test["timed_out"], "Ramdisk is not identified as Magisk")
    device.shell("extract-config", "sh", "-c",
                 f'cd {remote}/verify && ../magiskboot cpio ramdisk.cpio "extract .backup/.magisk config"')
    # The embedded .magisk file legitimately has mode 000. This is our temporary copy.
    device.shell("read-own-config-mode", "chmod", "600", remote + "/verify/config")
    config = device.text("read-patch-config", "cat", remote + "/verify/config")
    for expected in ["KEEPVERITY=true", "KEEPFORCEENCRYPT=true", "RECOVERYMODE=false", "VENDORBOOT=false"]:
        require(expected in config.splitlines(), "Unexpected patch configuration: " + expected)
    existing = device.shell("manager-presence", "pm", "path", "com.topjohnwu.magisk", check=False)
    require(not existing["timed_out"], "Manager query timed out")
    if not existing["stdout"].strip():
        install = device.call("install-manager", "install", str(apk), timeout=50)
        require("Success" in install["stdout"].splitlines(), "Magisk manager installation incomplete")
    device.identify(unlocked=True)
    require(device.boot_id() == boot, "Boot changed during image preparation")
    receipt.update(completed_at=now(), patched_on_target=True, patched_image=patched_info,
                   magisk_configuration=config, ramdisk_verified=True,
                   patch_result=str(device.s.path / "patch-result.json"),
                   next="Build DSU inputs and follow the stock-return rehearsal before root installation.")
    if method == "usb-fastboot":
        receipt["next"] = ("Follow docs/ROW.md: confirm this physical serial and active slot in USB fastboot, "
                           "flash this device's patched-init_boot.img once, then reboot and run "
                           "verify-root --method usb-fastboot with this patch-result.json. "
                           "The US patch source is not an original ROW backup.")
    save(device.s.path / "patch-result.json", receipt)
    require(re.fullmatch(r"/data/local/tmp/onn26-patch-[0-9a-f]{32}", remote), "Unexpected cleanup path")
    device.shell("remove-own-staging", "rm", "-rf", remote)
    return receipt


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    address = p.add_mutually_exclusive_group()
    address.add_argument("--target", help="Initial explicit ADB address or serial")
    address.add_argument("--connection", type=Path,
                         help="Saved connection file from status; pins the physical device across commands")
    p.add_argument("--adb", help="Path to ADB, otherwise use PATH")
    p.add_argument("--work", type=Path, default=ROOT / "work")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("verify-files", help="Verify packaged native inputs; no device access")
    status_parser = sub.add_parser("status", help="Identity, boot properties and trusted lock-state read only")
    status_parser.add_argument("--name", help="Optional local name, such as Living room, for this saved onn")
    sub.add_parser("devices", help="List saved onn names, serials and connection files; no device access")
    reconnect = sub.add_parser("reconnect", help="Find the saved onn after an IP change; no device writes or reboot")
    discovery = reconnect.add_mutually_exclusive_group()
    discovery.add_argument("--scan-lan", action="store_true", help="If needed, scan port 5555 on bounded local LANs")
    discovery.add_argument("--candidate", help="Check only this IPv4 address, optionally followed by :port")
    u = sub.add_parser("unlock", help="One direct trusted-service unlock; never reboots")
    u.add_argument("--accept-data-loss", action="store_true",
                   help="Accept erasing all user apps, accounts, settings and local data; "
                        "complete the factory reset in Android Recovery after the unlock reboot")
    fetch = sub.add_parser("fetch-inputs", help="Download pinned official OTA/Magisk and extract init_boot")
    add_root_method_argument(fetch)
    root = sub.add_parser("prepare-root", help="Patch init_boot on the selected device; no firmware flash")
    add_root_method_argument(root)
    root.add_argument("--stock-init-boot", type=Path, default=ROOT / "cache/firmware/init_boot.img")
    root.add_argument("--magisk-apk", type=Path, default=ROOT / "cache/Magisk-v30.7.apk")
    import root_workflow
    root_workflow.add_parsers(sub)
    import guide
    guide.add_parser(sub)
    return p


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    args = parser().parse_args(argv or ["guide"])
    os.umask(0o077)
    if args.command == "guide":
        import guide
        return guide.start(args)
    session = Session(args.work, args.command)
    try:
        with operation_lock(args.work) if args.command in MODIFYING_COMMANDS else nullcontext():
            if args.command == "verify-files":
                verify_files()
                result = {"packaged_inputs_verified": True}
            elif args.command == "fetch-inputs":
                import connection
                saved = connection.load(args.connection) if args.connection else None
                binding = saved["binding"] if saved else None
                if binding is None and args.target:
                    binding = Device(session, args.target, args.adb).identify()
                result = fetch_inputs(session, binding, args.method)
            elif args.command == "devices":
                import connection
                result = connection.devices(args.work)
            else:
                import connection
                saved = connection.load(args.connection) if args.connection else None
                device = Device(session, saved["target"] if saved else args.target, args.adb)
                if saved:
                    device.binding = saved["binding"]
                    device.connection_path = args.connection.resolve()
                if args.command == "status":
                    result = status(device, args.name)
                elif args.command == "reconnect":
                    verify_files()
                    result = connection.reconnect(device, args.connection, args.candidate, args.scan_lan)
                elif args.command == "unlock":
                    result = unlock(device, args.accept_data_loss)
                elif args.command == "prepare-root":
                    result = prepare_root(device, args.stock_init_boot, args.magisk_apk, args.method)
                else:
                    import root_workflow
                    result = root_workflow.run(device, args)
        print(json.dumps(result, indent=2))
        print("Receipts:", session.path)
        return 0
    except Exception as error:
        try:
            save(session.path / "stopped.json", diagnostics.failure(error, ROOT, at=now(), command=args.command))
        except OSError as log_error:
            print("Could not save the error report:", diagnostics.readable(str(log_error)), file=sys.stderr)
        print("STOP:", diagnostics.readable(str(error), 3000), "\nReceipts:", session.path, file=sys.stderr)
        return 2


if __name__ == "__main__":
    # The workflow module must share these guard/exception classes with the CLI.
    sys.modules["onn2026"] = sys.modules[__name__]
    sys.exit(main())
