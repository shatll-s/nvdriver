#!/usr/bin/env python3
"""Build a kernel-specific OS.Dog nvdriver module bundle.

The public bundle contains only the module built from this repository and its
compatibility manifest. NVIDIA user-space libraries and firmware are not
redistributed; OS.Dog must install those from NVIDIA's matching .run package.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import pathlib
import re
import subprocess
import tarfile
import tempfile


ROOT = pathlib.Path(__file__).resolve().parents[1]
PCI_RE = re.compile(r"^([0-9a-fA-F]{4}):([0-9a-fA-F]{4}):([0-9a-fA-F]{4}):([0-9a-fA-F]{4})$")
KERNEL_RE = re.compile(r"^[A-Za-z0-9._+~-]{1,128}$")
REVISION_RE = re.compile(r"^[0-9a-f]{40}$")
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")


def run(*args: str) -> str:
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def parse_pci_id(value: str) -> dict[str, str]:
    match = PCI_RE.fullmatch(value)
    if not match:
        raise ValueError(f"invalid PCI ID {value!r}; expected vendor:device:subvendor:subdevice")
    vendor, device, subvendor, subdevice = (part.lower() for part in match.groups())
    if vendor != "10de":
        raise ValueError(f"nvdriver currently supports NVIDIA PCI devices only, got {vendor}:{device}")
    return {"vendor": vendor, "device": device, "subvendor": subvendor, "subdevice": subdevice}


def module_sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def write_tar_member(tar: tarfile.TarFile, name: str, source: pathlib.Path, mode: int) -> None:
    info = tarfile.TarInfo(name)
    info.size = source.stat().st_size
    info.mode = mode
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.mtime = 0
    with source.open("rb") as stream:
        tar.addfile(info, stream)


def build(args: argparse.Namespace) -> tuple[pathlib.Path, pathlib.Path]:
    module = args.module.resolve()
    if not module.is_file():
        raise ValueError(f"module does not exist: {module}")
    if not KERNEL_RE.fullmatch(args.kernel):
        raise ValueError(f"invalid kernel release: {args.kernel!r}")
    if args.arch != "x86_64":
        raise ValueError("this package builder currently accepts only x86_64 modules")
    cards = [parse_pci_id(value) for value in args.pci_id]
    if not cards:
        raise ValueError("at least one tested --pci-id is required")
    card_keys = [tuple(card.values()) for card in cards]
    if len(set(card_keys)) != len(card_keys):
        raise ValueError("duplicate --pci-id entry")
    output = args.output.resolve()
    if output == module:
        raise ValueError("output path must not overwrite the kernel module")

    if run("modinfo", "-F", "name", str(module)) != "nvidia_rs":
        raise ValueError("module name must be nvidia_rs")
    vermagic = run("modinfo", "-F", "vermagic", str(module)).split()
    if not vermagic or vermagic[0] != args.kernel:
        actual = vermagic[0] if vermagic else "unknown"
        raise ValueError(f"module vermagic is {actual!r}, expected exact kernel {args.kernel!r}")

    if not REVISION_RE.fullmatch(args.upstream_revision):
        raise ValueError("--upstream-revision must be the exact 40-character upstream commit used to build the module")
    if not DIGEST_RE.fullmatch(args.osdog_patch_sha256):
        raise ValueError("--osdog-patch-sha256 must identify the exact OS.Dog source patch set")
    repo_revision = args.upstream_revision
    module_version = run("modinfo", "-F", "version", str(module))
    ref_driver = ""
    for line in (ROOT / "version.mk").read_text().splitlines():
        if line.startswith("REFERENCE_DRIVER_VERSION :="):
            ref_driver = line.split(":=", 1)[1].strip()
            break
    if not ref_driver:
        raise ValueError("version.mk has no REFERENCE_DRIVER_VERSION")

    output.parent.mkdir(parents=True, exist_ok=True)
    module_hash = module_sha256(module)
    live_validation = {
        "status": "pending",
        "rig": "",
        "kernel": args.kernel,
        "gpu": "",
        "architecture": args.arch,
        "module_sha256": module_hash,
        "transactional_switch": False,
        "rollback": False,
        "cuda": False,
        "miner": False,
    }
    if args.validation_report:
        try:
            report = json.loads(args.validation_report.read_text())
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(f"cannot read live validation report: {error}") from error
        if not isinstance(report, dict):
            raise ValueError("live validation report must be a JSON object")
        if report.get("status") != "passed" or report.get("transactional_switch") is not True or report.get("rollback") is not True or report.get("cuda") is not True or report.get("miner") is not True:
            raise ValueError("live validation must include a passed OS.Dog transaction and rollback, plus CUDA and miner checks")
        reported_module_hash = report.get("module_sha256")
        if not isinstance(reported_module_hash, str) or reported_module_hash.lower() != module_hash:
            raise ValueError("live validation module checksum does not match this package")
        if report.get("kernel") != args.kernel or report.get("architecture") != args.arch:
            raise ValueError("live validation kernel or architecture does not match this package")
        if report.get("upstream_revision") != repo_revision:
            raise ValueError("live validation upstream revision does not match this package")
        if report.get("osdog_patch_sha256") != args.osdog_patch_sha256:
            raise ValueError("live validation OS.Dog patch-set digest does not match this package")
        if report.get("tested_pci_ids") != cards:
            raise ValueError("live validation PCI IDs must exactly match the package IDs")
        if not isinstance(report.get("rig"), str) or not report["rig"].strip() or not isinstance(report.get("gpu"), str) or not report["gpu"].strip():
            raise ValueError("live validation must identify its test rig and GPU")
        live_validation = {
            "status": "passed",
            "rig": report["rig"].strip(),
            "kernel": args.kernel,
            "gpu": report["gpu"].strip(),
            "architecture": args.arch,
            "module_sha256": module_hash,
            "transactional_switch": True,
            "rollback": True,
            "tested_pci_ids": cards,
            "cuda": True,
            "miner": True,
        }

    manifest = {
        "schema": "osdog.nvdriver.kernel-package.v1",
        "driver": "nvdriver",
        "driver_version": ref_driver,
        # `modinfo -F version` is the module's internal version (currently
        # 0.2.0), not the compatible NVIDIA user-space ABI version below.
        "module_version": module_version,
        "kernel_release": args.kernel,
        "architecture": args.arch,
        "upstream_revision": repo_revision,
        "osdog_patch_sha256": args.osdog_patch_sha256,
        "tested_pci_ids": cards,
        "module": {
            "name": "nvidia_rs.ko",
            "vermagic": vermagic[0],
            "size": module.stat().st_size,
            "sha256": module_hash,
        },
        "userland_and_firmware": {
            "source": "official NVIDIA Linux .run installer",
            "required_version": ref_driver,
            "included_in_bundle": False,
        },
        "live_validation": live_validation,
    }

    with tempfile.NamedTemporaryFile(dir=output.parent, prefix=output.name + ".", delete=False) as tmp:
        temp_path = pathlib.Path(tmp.name)
        with gzip.GzipFile(filename="", mode="wb", fileobj=tmp, mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w") as archive:
                manifest_bytes = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()
                item = tarfile.TarInfo("manifest.json")
                item.size = len(manifest_bytes)
                item.mode = 0o644
                item.uid = item.gid = 0
                item.uname = item.gname = ""
                item.mtime = 0
                import io

                archive.addfile(item, io.BytesIO(manifest_bytes))
                write_tar_member(archive, "nvidia_rs.ko", module, 0o644)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(temp_path, output)

    artifact_hash = module_sha256(output)
    envelope = {
        "schema": "osdog.nvdriver.artifact.v1",
        "filename": output.name,
        "size": output.stat().st_size,
        "sha256": artifact_hash,
        "package": manifest,
    }
    sidecar = output.with_suffix(output.suffix + ".manifest.json")
    sidecar_tmp = sidecar.with_name(sidecar.name + ".tmp")
    sidecar_tmp.write_text(json.dumps(envelope, indent=2, sort_keys=True) + "\n")
    with sidecar_tmp.open("rb") as stream:
        os.fsync(stream.fileno())
    os.replace(sidecar_tmp, sidecar)
    return output, sidecar


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", type=pathlib.Path, default=ROOT / "kernel-open/nvidia_rs.ko")
    parser.add_argument("--kernel", required=True, help="exact target kernel release")
    parser.add_argument("--arch", default="x86_64")
    parser.add_argument("--upstream-revision", required=True,
                        help="exact upstream commit the kernel module was built from")
    parser.add_argument("--osdog-patch-sha256", required=True,
                        help="SHA-256 of the exact OS.Dog patch diff applied to that upstream commit")
    parser.add_argument("--pci-id", action="append", default=[], help="tested vendor:device:subvendor:subdevice (repeatable)")
    parser.add_argument("--validation-report", type=pathlib.Path,
                        help="record of successful hardware, CUDA and miner validation for this exact module")
    parser.add_argument("--output", type=pathlib.Path, required=True)
    args = parser.parse_args()
    try:
        package, sidecar = build(args)
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        parser.error(str(error))
    print(f"package: {package}")
    print(f"manifest: {sidecar}")
    print(f"sha256: {module_sha256(package)}")
    print(f"size: {package.stat().st_size}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
