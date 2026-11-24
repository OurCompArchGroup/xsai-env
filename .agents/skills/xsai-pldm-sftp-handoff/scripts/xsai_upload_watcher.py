#!/usr/bin/env python3

import argparse
import fcntl
import hashlib
import json
import logging
import os
import posixpath
import re
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import time
import traceback


PATTERN = re.compile(r"^XSAI-[0-9]{4}-[0-9a-fA-F]{6}\.upload\.done$")
BUILD_ARGS = [
    "CONFIG=MinimalMatrixConfig", "LLC=OpenLLC", "PLDM=1",
    "WITH_CHISELDB=0", "WITH_CONSTANTIN=0", "FPGA=1",
    "DISABLE_DIFFTEST_RAM_DPIC=1", "SYNTHESIS=1",
]
RESULT_SUFFIXES = (".unzip.failed", ".compile.failed", ".compile.done")


def write_marker(path, payload):
    descriptor, temporary = tempfile.mkstemp(prefix=".xsai-status-", dir=os.path.dirname(path))
    try:
        with os.fdopen(descriptor, "w") as output:
            json.dump(payload, output, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def file_digest(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def require_regular(path):
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise ValueError("Expected a regular file, not a symlink: " + path)


def verify_upload(data, archive_path, allow_empty):
    require_regular(archive_path)
    if not data:
        if not allow_empty:
            raise ValueError("Empty marker disabled; use the JSON uploader or --allow-empty-marker")
        logging.warning("Legacy empty marker: archive size and SHA-256 were not supplied")
        return
    if len(data) > 16384:
        raise ValueError("Upload manifest is too large")
    manifest = json.loads(data.decode("utf-8"))
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        raise ValueError("Unsupported upload manifest")
    if manifest.get("archive") != os.path.basename(archive_path):
        raise ValueError("Manifest archive name does not match marker name")
    if type(manifest.get("size")) is not int or manifest["size"] != os.path.getsize(archive_path):
        raise ValueError("Archive byte count does not match manifest")
    expected = manifest.get("sha256", "")
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("Invalid SHA-256 in manifest")
    if file_digest(archive_path) != expected:
        raise ValueError("Archive SHA-256 mismatch")


def stop_process(process):
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            process.wait()
            return
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def validate_archive(archive_path, log_file, max_bytes):
    process = subprocess.Popen(
        ["zstd", "-d", "-c", "--", archive_path], stdout=subprocess.PIPE,
        stderr=log_file, start_new_session=True,
    )
    entries = {}
    link_paths = set()
    hardlinks = []
    total_bytes = 0
    try:
        with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
            for member in archive:
                name = member.name.rstrip("/")
                if name.startswith("./"):
                    name = name[2:]
                if (not name or name.startswith("/") or ".." in name.split("/")
                        or name.split("/")[0] != "XSAI"):
                    raise ValueError("Archive member outside XSAI/: " + member.name)
                name = posixpath.normpath(name)
                if name in entries:
                    raise ValueError("Duplicate archive member: " + name)
                entries[name] = member
                if not (member.isdir() or member.isfile() or member.issym() or member.islnk()):
                    raise ValueError("Unsupported archive member type: " + name)
                if member.issym():
                    link_paths.add(name)
                    target = posixpath.normpath(posixpath.join(posixpath.dirname(name), member.linkname))
                    if member.linkname.startswith("/") or not target.startswith("XSAI/"):
                        if name != "XSAI/build/emu":
                            raise ValueError("Symlink escapes archive tree: " + name)
                        logging.warning("Omitting local-only Verilator emu symlink: %s", member.linkname)
                if member.islnk():
                    hardlinks.append((name, member.linkname))
                total_bytes += member.size
                if total_bytes > max_bytes:
                    raise ValueError("Archive exceeds unpacked size or available disk space limit")
        while process.stdout.read(1024 * 1024):
            pass
        if process.wait() != 0:
            raise RuntimeError("zstd archive validation failed")
    finally:
        process.stdout.close()
        stop_process(process)
    for name in entries:
        parent = posixpath.dirname(name)
        while parent:
            if parent in link_paths:
                raise ValueError("Archive writes through a symlink: " + name)
            parent = posixpath.dirname(parent)
    for name, target in hardlinks:
        target_member = entries.get(target)
        if target_member is None or not target_member.isfile():
            raise ValueError("Hardlink must target an in-tree regular file: " + name)
    for required in ("XSAI/Makefile", "XSAI/build/rtl/SimTop.sv"):
        if required not in entries or not entries[required].isfile():
            raise ValueError("Required generated project file missing: " + required)


def extract_archive(archive_path, extract_dir, log_file, max_bytes):
    if os.path.lexists(extract_dir):
        raise ValueError("Refusing to delete or overwrite existing directory: " + extract_dir)
    home = os.path.dirname(extract_dir)
    validate_archive(archive_path, log_file, min(max_bytes, shutil.disk_usage(home).free))
    with tempfile.TemporaryDirectory(prefix=".xsai-unpack-", dir=home) as staging:
        decoder = subprocess.Popen(
            ["zstd", "-d", "-c", "--", archive_path], stdout=subprocess.PIPE,
            stderr=log_file, start_new_session=True,
        )
        extractor = None
        try:
            environment = os.environ.copy()
            environment.pop("TAR_OPTIONS", None)
            extractor = subprocess.Popen(
                ["tar", "-xf", "-", "-C", staging, "--no-same-owner", "--no-same-permissions",
                 "--exclude=XSAI/build/emu"],
                stdin=decoder.stdout, stdout=log_file, stderr=subprocess.STDOUT,
                env=environment, start_new_session=True,
            )
            decoder.stdout.close()
            tar_return = extractor.wait()
            zstd_return = decoder.wait()
            if tar_return or zstd_return:
                raise RuntimeError("Extraction failed: zstd={}, tar={}".format(zstd_return, tar_return))
        finally:
            decoder.stdout.close()
            if extractor is not None:
                stop_process(extractor)
            stop_process(decoder)
        if os.path.lexists(extract_dir):
            raise ValueError("Extraction target appeared while unpacking: " + extract_dir)
        os.rename(os.path.join(staging, "XSAI"), extract_dir)


def compile_project(extract_dir, env_script, log_file):
    script = (
        'set -e\n'
        'source "$1"\n'
        'cd "$2"\n'
        'export NOOP_HOME="$PWD"\n'
        'unset MAKEFLAGS MFLAGS MAKEOVERRIDES\n'
        'exec make pldm-build ' + " ".join(BUILD_ARGS) + '\n'
    )
    process = subprocess.Popen(
        ["bash", "-c", script, "xsai-build", env_script, extract_dir],
        cwd=extract_dir, stdout=log_file, stderr=subprocess.STDOUT, start_new_session=True,
    )
    try:
        returncode = process.wait()
        if returncode:
            raise subprocess.CalledProcessError(returncode, "make pldm-build")
    finally:
        stop_process(process)


def process_upload(home, done_name, env_script, allow_empty=False, max_bytes=100 * 1024 ** 3):
    if not PATTERN.fullmatch(done_name):
        return
    task_name = done_name[:-len(".upload.done")]
    task_path = os.path.join(home, task_name)
    done_path = os.path.join(home, done_name)
    processing = task_path + ".upload.processing"
    require_regular(done_path)
    if os.path.lexists(processing) or any(os.path.lexists(task_path + suffix) for suffix in RESULT_SUFFIXES):
        logging.warning("Duplicate or unfinished task; consuming duplicate marker: %s", task_name)
        os.unlink(done_path)
        return
    with open(done_path, "rb") as marker:
        data = marker.read(16385)
    if not data and not allow_empty:
        logging.info("Waiting for JSON marker content: %s", task_name)
        return
    if data and not data.endswith(b"\n") and len(data) <= 16384:
        logging.info("Waiting for complete JSON marker: %s", task_name)
        return
    os.rename(done_path, processing)
    logging.info("Received upload task: %s", task_name)
    stage = "unzip"
    try:
        with open(task_path + ".compile.log", "a") as log_file:
            log_file.write("\nTask {} started {}\n".format(task_name, time.strftime("%Y-%m-%d %H:%M:%S")))
            log_file.flush()
            try:
                logging.info("Unzipping: %s", task_name)
                verify_upload(data, task_path + ".tar.zst", allow_empty)
                extract_archive(task_path + ".tar.zst", task_path, log_file, max_bytes)
                stage = "compile"
                log_file.write("\n========== BUILD START ==========\n")
                log_file.flush()
                logging.info("Compiling: %s", task_name)
                compile_project(task_path, env_script, log_file)
            except Exception:
                log_file.write(traceback.format_exc())
                raise
        write_marker(task_path + ".compile.done", {
            "task": task_name, "status": "compile.done", "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        logging.info("Compile completed: %s", task_name)
    except Exception as error:
        logging.exception("%s failed: %s", stage, task_name)
        write_marker(task_path + "." + stage + ".failed", {
            "task": task_name, "status": stage + ".failed", "error": str(error),
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
    os.unlink(processing)


def interrupted(signum, frame):
    raise KeyboardInterrupt()


def main():
    parser = argparse.ArgumentParser(description="Serial XSAI upload watcher, compatible with Python 3.6")
    parser.add_argument("--home", default=os.path.expanduser("~"))
    parser.add_argument("--env-script", default="/nfs/home/wangkaifan/pldm-env.sh")
    parser.add_argument("--interval", type=float, default=10)
    parser.add_argument("--max-unpacked-gib", type=float, default=100)
    parser.add_argument("--allow-empty-marker", action="store_true")
    parser.add_argument("--once", action="store_true", help="Scan once, then exit")
    arguments = parser.parse_args()
    if arguments.interval <= 0 or arguments.max_unpacked_gib <= 0:
        parser.error("interval and max-unpacked-gib must be positive")
    home = os.path.abspath(os.path.expanduser(arguments.home))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    signal.signal(signal.SIGTERM, interrupted)
    with open(os.path.join(home, ".xsai-upload-watcher.lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, "Another watcher already holds the lock\n")
        for name in sorted(os.listdir(home)):
            if name.endswith(".upload.processing"):
                logging.warning("Unfinished task needs operator review; not auto-retrying: %s", name)
        logging.info("Watching %s every %s seconds", home, arguments.interval)
        while True:
            try:
                for name in sorted(os.listdir(home)):
                    if PATTERN.fullmatch(name):
                        try:
                            process_upload(home, name, arguments.env_script,
                                           arguments.allow_empty_marker, int(arguments.max_unpacked_gib * 1024 ** 3))
                        except Exception:
                            logging.exception("Task needs operator review: %s", name)
            except KeyboardInterrupt:
                logging.warning("Watcher stopped; any processing marker requires manual review")
                return
            except Exception:
                logging.exception("Scan failed")
            if arguments.once:
                return
            try:
                time.sleep(arguments.interval)
            except KeyboardInterrupt:
                return


if __name__ == "__main__":
    main()
