#!/usr/bin/env python3

import argparse
import hashlib
import json
import os
import posixpath
import re
import subprocess
import tempfile
import time


def sftp_quote(path):
    if any(character in path for character in '\r\n\0"\\*?[]'):
        raise ValueError("Unsupported SFTP path characters: " + repr(path))
    return '"' + path + '"'


def prepare_manifest(archive):
    if not re.fullmatch(r"XSAI-[0-9]{4}-[0-9a-fA-F]{6}\.tar\.zst", os.path.basename(archive)):
        raise ValueError("Archive must be named XSAI-MMDD-COMMIT.tar.zst with a six-digit commit")
    before = os.stat(archive)
    digest = hashlib.sha256()
    with open(archive, "rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    after = os.stat(archive)
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
        raise ValueError("Archive changed while hashing")
    if not before.st_size:
        raise ValueError("Archive is empty")
    return {"version": 1, "archive": os.path.basename(archive), "size": before.st_size, "sha256": digest.hexdigest()}


def upload(archive, destination, remote_dir, dry_run=False):
    archive = os.path.abspath(archive)
    manifest = prepare_manifest(archive)
    marker_name = os.path.basename(archive)[:-len(".tar.zst")] + ".upload.done"
    receipt = archive + ".upload.receipt.json"
    if os.path.lexists(receipt):
        raise ValueError("Upload receipt already exists; do not resubmit the same task without operator review: " + receipt)
    if destination.startswith("-") or any(character.isspace() for character in destination):
        raise ValueError("Invalid SFTP destination")
    with tempfile.TemporaryDirectory(prefix="xsai-upload-") as temporary:
        marker = os.path.join(temporary, marker_name)
        batch = "put {} {}\nput {} {}\n".format(
            sftp_quote(archive), sftp_quote(posixpath.join(remote_dir, os.path.basename(archive))),
            sftp_quote(marker), sftp_quote(posixpath.join(remote_dir, marker_name)),
        )
        if dry_run:
            print(json.dumps(manifest, sort_keys=True))
            print(batch, end="")
            print("Dry run only: no files uploaded")
            return
        with open(marker, "w") as output:
            json.dump(manifest, output, sort_keys=True)
            output.write("\n")
        subprocess.run(
            ["sftp", "-oBatchMode=yes", "-oConnectTimeout=15", "-b", "-", destination],
            input=batch, universal_newlines=True, check=True,
        )
    result = dict(manifest, destination=destination, remote_dir=remote_dir,
                  status="uploaded_only", time=time.strftime("%Y-%m-%d %H:%M:%S"))
    with open(receipt, "x") as output:
        json.dump(result, output, sort_keys=True)
        output.write("\n")
    print("Archive and upload.done uploaded; remote compile result is unknown. Receipt: " + receipt)


def main():
    parser = argparse.ArgumentParser(description="Upload an archive first and upload.done last; no SSH/get/ls/rename")
    parser.add_argument("archive")
    parser.add_argument("--destination", default="chenxi@172.18.10.199")
    parser.add_argument("--remote-dir", default=".", help="SFTP path corresponding to the watcher's home directory")
    parser.add_argument("--dry-run", action="store_true")
    arguments = parser.parse_args()
    try:
        upload(arguments.archive, arguments.destination, arguments.remote_dir, arguments.dry_run)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, "{}\nDo not automatically retry: the remote trigger may already have been received.\n".format(error))


if __name__ == "__main__":
    main()
