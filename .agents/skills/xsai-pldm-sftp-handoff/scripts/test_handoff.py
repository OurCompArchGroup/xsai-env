#!/usr/bin/env python3

import contextlib
import importlib.util
import io
import json
import os
import select
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock


SCRIPTS = os.path.dirname(os.path.abspath(__file__))


def load_module(name):
    specification = importlib.util.spec_from_file_location(name, os.path.join(SCRIPTS, name + ".py"))
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


watcher = load_module("xsai_upload_watcher")
uploader = load_module("upload_xsai")


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = self.temporary.name
        self.task = "XSAI-1110-abcdef"
        self.base = os.path.join(self.home, self.task)
        self.archive = self.base + ".tar.zst"
        self.marker = self.base + ".upload.done"
        self.environment = os.path.join(self.home, "pldm-env.sh")
        with open(self.environment, "w") as output:
            output.write('export XSAI_TEST_ENV=ready\nexport NOOP_HOME=/wrong/project\n')

    def make_archive(self, fail=False, extras=()):
        makefile = (
            'sim-verilog:\n\t@true\n'
            'pldm-build: sim-verilog\n'
            '\ttest "$(XSAI_TEST_ENV)" = ready\n'
            '\ttest "$(NOOP_HOME)" = "$(CURDIR)"\n'
            '\ttest "$(CONFIG)" = MinimalMatrixConfig\n'
            '\ttest "$(LLC)" = OpenLLC\n'
            '\ttest "$(DISABLE_DIFFTEST_RAM_DPIC)" = 1\n'
            '\ttest "$(SYNTHESIS)" = 1\n'
            + ('\tfalse\n' if fail else '\ttouch build/test-compiled\n')
        )
        tar_path = os.path.join(self.home, "fixture.tar")
        with tarfile.open(tar_path, "w") as archive:
            for name, content in (("XSAI/Makefile", makefile), ("XSAI/build/rtl/SimTop.sv", "module SimTop; endmodule\n")):
                member = tarfile.TarInfo(name)
                data = content.encode("utf-8")
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
            for member, data in extras:
                archive.addfile(member, io.BytesIO(data) if data is not None else None)
        subprocess.run(["zstd", "-q", "-1", tar_path, "-o", self.archive], check=True)
        self.write_manifest()

    def write_manifest(self):
        with open(self.marker, "w") as output:
            json.dump(uploader.prepare_manifest(self.archive), output)
            output.write("\n")

    def process(self, **options):
        with mock.patch.object(watcher.logging, "exception"), mock.patch.object(watcher.logging, "warning"):
            watcher.process_upload(self.home, os.path.basename(self.marker), self.environment, **options)

    def assert_result(self, expected):
        self.assertTrue(os.path.isfile(self.base + "." + expected))
        self.assertFalse(os.path.exists(self.marker))
        self.assertFalse(os.path.exists(self.base + ".upload.processing"))
        for suffix in watcher.RESULT_SUFFIXES:
            if suffix != "." + expected:
                self.assertFalse(os.path.exists(self.base + suffix))

    def test_success_and_environment(self):
        self.make_archive()
        self.process()
        self.assert_result("compile.done")
        self.assertTrue(os.path.isfile(os.path.join(self.base, "build/test-compiled")))
        self.assertTrue(os.path.isfile(self.archive))

    def test_success_reports_processing_stages(self):
        self.make_archive()
        with self.assertLogs(level="INFO") as logs, \
                mock.patch.object(watcher.logging, "exception"), \
                mock.patch.object(watcher.logging, "warning"):
            watcher.process_upload(self.home, os.path.basename(self.marker), self.environment)
        output = "\n".join(logs.output)
        self.assertIn("Received upload task: " + self.task, output)
        self.assertIn("Unzipping: " + self.task, output)
        self.assertIn("Compiling: " + self.task, output)
        self.assertIn("Compile completed: " + self.task, output)

    def test_compile_failure_keeps_project(self):
        self.make_archive(fail=True)
        self.process()
        self.assert_result("compile.failed")
        self.assertTrue(os.path.isdir(self.base))

    def test_missing_environment_script_is_compile_failure(self):
        self.make_archive()
        os.unlink(self.environment)
        self.process()
        self.assert_result("compile.failed")

    def test_missing_archive(self):
        with open(self.marker, "w") as output:
            output.write("{}\n")
        self.process()
        self.assert_result("unzip.failed")

    def test_corrupt_archive_cleans_staging(self):
        with open(self.archive, "wb") as output:
            output.write(b"not zstandard")
        self.write_manifest()
        self.process()
        self.assert_result("unzip.failed")
        self.assertFalse(os.path.lexists(self.base))
        self.assertFalse(any(name.startswith(".xsai-unpack-") for name in os.listdir(self.home)))

    def test_hash_mismatch(self):
        self.make_archive()
        with open(self.archive, "r+b") as output:
            output.write(b"bad")
        self.process()
        self.assert_result("unzip.failed")

    def test_partial_json_marker_waits(self):
        with open(self.marker, "wb") as output:
            output.write(b'{"version":1')
        self.process()
        self.assertTrue(os.path.exists(self.marker))
        self.assertFalse(os.path.exists(self.base + ".upload.processing"))

    def test_empty_marker_requires_opt_in(self):
        self.make_archive()
        with open(self.marker, "w"):
            pass
        self.process()
        self.assertTrue(os.path.exists(self.marker))
        self.assertFalse(os.path.exists(self.base + ".upload.processing"))
        self.assertFalse(os.path.exists(self.base + ".unzip.failed"))
        self.write_manifest()
        self.process()
        self.assert_result("compile.done")

    def test_legacy_empty_marker(self):
        self.make_archive()
        with open(self.marker, "w"):
            pass
        self.process(allow_empty=True)
        self.assert_result("compile.done")

    def test_existing_directory_is_not_deleted(self):
        self.make_archive()
        os.mkdir(self.base)
        keep = os.path.join(self.base, "keep")
        with open(keep, "w") as output:
            output.write("preserved")
        self.process()
        self.assert_result("unzip.failed")
        with open(keep) as source:
            self.assertEqual(source.read(), "preserved")

    def test_duplicate_marker_does_not_recompile(self):
        self.make_archive()
        self.process()
        os.unlink(os.path.join(self.base, "Makefile"))
        self.write_manifest()
        self.process()
        self.assert_result("compile.done")

    def test_processing_marker_prevents_recovery_by_recompiling(self):
        self.make_archive()
        with open(self.base + ".upload.processing", "w") as output:
            output.write("unfinished")
        self.process()
        self.assertFalse(os.path.exists(self.marker))
        self.assertTrue(os.path.exists(self.base + ".upload.processing"))
        self.assertFalse(os.path.exists(self.base + ".compile.done"))

    def test_interruption_leaves_processing_for_operator_review(self):
        self.make_archive()
        with mock.patch.object(watcher, "compile_project", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                self.process()
        self.assertFalse(os.path.exists(self.marker))
        self.assertTrue(os.path.exists(self.base + ".upload.processing"))
        self.assertFalse(any(os.path.exists(self.base + suffix) for suffix in watcher.RESULT_SUFFIXES))

    def test_path_traversal_rejected(self):
        member = tarfile.TarInfo("XSAI/../outside")
        member.size = 3
        self.make_archive(extras=[(member, b"bad")])
        self.process()
        self.assert_result("unzip.failed")
        self.assertFalse(os.path.exists(os.path.join(self.home, "outside")))

    def test_symlink_escape_rejected(self):
        member = tarfile.TarInfo("XSAI/escape")
        member.type = tarfile.SYMTYPE
        member.linkname = "../../outside"
        self.make_archive(extras=[(member, None)])
        self.process()
        self.assert_result("unzip.failed")

    def test_writes_through_in_tree_symlink_rejected(self):
        link = tarfile.TarInfo("XSAI/alias")
        link.type = tarfile.SYMTYPE
        link.linkname = "build"
        member = tarfile.TarInfo("XSAI/alias/write")
        member.size = 3
        self.make_archive(extras=[(link, None), (member, b"bad")])
        self.process()
        self.assert_result("unzip.failed")

    def test_external_emu_link_omitted_and_internal_link_preserved(self):
        emu = tarfile.TarInfo("XSAI/build/emu")
        emu.type = tarfile.SYMTYPE
        emu.linkname = "/old/machine/emu"
        link = tarfile.TarInfo("XSAI/build/rtl/link.sv")
        link.type = tarfile.SYMTYPE
        link.linkname = "SimTop.sv"
        self.make_archive(extras=[(emu, None), (link, None)])
        self.process()
        self.assert_result("compile.done")
        self.assertFalse(os.path.lexists(os.path.join(self.base, "build/emu")))
        self.assertEqual(os.readlink(os.path.join(self.base, "build/rtl/link.sv")), "SimTop.sv")

    def test_expansion_limit(self):
        self.make_archive()
        self.process(max_bytes=1)
        self.assert_result("unzip.failed")

    def test_single_instance_lock(self):
        command = [os.sys.executable, os.path.join(SCRIPTS, "xsai_upload_watcher.py"), "--home", self.home]
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        try:
            self.assertTrue(select.select([process.stdout], [], [], 10)[0])
            self.assertIn("Watching", process.stdout.readline())
            other = subprocess.run(command + ["--once"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertNotEqual(other.returncode, 0)
            self.assertIn(b"Another watcher", other.stderr)
        finally:
            process.terminate()
            process.wait(timeout=10)
            process.stdout.close()

    def test_uploader_batch_order_manifest_and_receipt(self):
        self.make_archive()

        def check_call(command, **options):
            self.assertEqual(command[0], "sftp")
            lines = options["input"].splitlines()
            self.assertEqual(len(lines), 2)
            self.assertIn(".tar.zst", lines[0])
            self.assertIn(".upload.done", lines[1])
            marker_path = lines[1].split('"')[1]
            with open(marker_path) as source:
                self.assertEqual(json.load(source), uploader.prepare_manifest(self.archive))

        with mock.patch.object(uploader.subprocess, "run", side_effect=check_call), contextlib.redirect_stdout(io.StringIO()):
            uploader.upload(self.archive, "user@example", ".")
        with open(self.archive + ".upload.receipt.json") as source:
            self.assertEqual(json.load(source)["status"], "uploaded_only")
        with self.assertRaises(ValueError):
            uploader.upload(self.archive, "user@example", ".")

    def test_uploader_failure_has_no_success_receipt(self):
        self.make_archive()
        with mock.patch.object(uploader.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "sftp")):
            with self.assertRaises(subprocess.CalledProcessError):
                uploader.upload(self.archive, "user@example", ".")
        self.assertFalse(os.path.exists(self.archive + ".upload.receipt.json"))

    def test_uploader_dry_run_has_no_network_or_marker_writes(self):
        self.make_archive()
        os.unlink(self.marker)
        with mock.patch.object(uploader.subprocess, "run") as runner, contextlib.redirect_stdout(io.StringIO()):
            uploader.upload(self.archive, "user@example", ".", dry_run=True)
        runner.assert_not_called()
        self.assertFalse(os.path.exists(self.marker))
        self.assertFalse(os.path.exists(self.archive + ".upload.receipt.json"))

    def test_sftp_path_injection_rejected(self):
        for path in ('bad\nput file', 'bad"path', 'bad*path'):
            with self.assertRaises(ValueError):
                uploader.sftp_quote(path)

    @unittest.skipUnless(os.path.isfile("/usr/lib/openssh/sftp-server"), "Local SFTP server unavailable")
    def test_real_sftp_upload_without_network(self):
        self.make_archive()
        receive = os.path.join(self.home, "receive")
        os.mkdir(receive)
        original_run = subprocess.run

        def local_transport(command, **options):
            return original_run(
                ["sftp", "-D", "/usr/lib/openssh/sftp-server", "-b", "-"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options
            )

        with mock.patch.object(uploader.subprocess, "run", side_effect=local_transport), contextlib.redirect_stdout(io.StringIO()):
            uploader.upload(self.archive, "unused@example", receive)
        received_archive = os.path.join(receive, os.path.basename(self.archive))
        self.assertEqual(watcher.file_digest(received_archive), watcher.file_digest(self.archive))
        with open(os.path.join(receive, os.path.basename(self.marker))) as source:
            self.assertEqual(json.load(source), uploader.prepare_manifest(self.archive))

    @unittest.skipUnless(os.path.isfile("/usr/lib/openssh/sftp-server"), "Local SFTP server unavailable")
    def test_real_sftp_archive_failure_does_not_send_marker(self):
        self.make_archive()
        original_run = subprocess.run

        def local_transport(command, **options):
            return original_run(
                ["sftp", "-D", "/usr/lib/openssh/sftp-server", "-b", "-"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options
            )

        with mock.patch.object(uploader.subprocess, "run", side_effect=local_transport):
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                uploader.upload(self.archive, "unused@example", os.path.join(self.home, "missing"))
        self.assertNotIn(".upload.done", caught.exception.output)
        self.assertFalse(os.path.exists(self.archive + ".upload.receipt.json"))


if __name__ == "__main__":
    unittest.main()
