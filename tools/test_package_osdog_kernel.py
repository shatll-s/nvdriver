import argparse
import hashlib
import importlib.util
import json
import pathlib
import tarfile
import tempfile
import unittest
from unittest import mock


SCRIPT = pathlib.Path(__file__).with_name("package_osdog_kernel.py")
SPEC = importlib.util.spec_from_file_location("package_osdog_kernel", SCRIPT)
package_builder = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(package_builder)

PCI = {"vendor": "10de", "device": "24a0", "subvendor": "10de", "subdevice": "0000"}
UPSTREAM = "373e801f8cdcb028c8361276e8ab86c85bdc1c7c"
KERNEL = "6.8.0-146-generic"


def args_for(root, *, candidate=False, validation_report=None):
    module = root / "nvidia.ko"
    uvm_module = root / "nvidia_uvm.ko"
    module.write_bytes(b"nvidia module fixture\x00" * 32)
    uvm_module.write_bytes(b"nvidia uvm module fixture\x00" * 24)
    return argparse.Namespace(
        module=module,
        uvm_module=uvm_module,
        kernel=KERNEL,
        arch="x86_64",
        upstream_revision=UPSTREAM,
        osdog_patch_sha256="a" * 64,
        pci_id=[] if candidate else ["10de:24a0:10de:0000"],
        candidate_only=candidate,
        candidate_pci_id=["10de:24a0:10de:0000"] if candidate else [],
        output=root / "nvdriver.tar.gz",
        validation_report=validation_report,
    )


def mocked_modinfo(*command):
    if command[:3] == ("modinfo", "-F", "name"):
        return "nvidia" if command[3].endswith("/nvidia.ko") else "nvidia_uvm"
    if command[:3] == ("modinfo", "-F", "vermagic"):
        return f"{KERNEL} SMP preempt mod_unload modversions"
    if command[:3] == ("modinfo", "-F", "version"):
        return "0.2.0"
    raise AssertionError(command)


class PackageBuilderTest(unittest.TestCase):
    def test_pci_id_requires_full_nvidia_tuple(self):
        self.assertEqual(package_builder.parse_pci_id("10DE:24A0:10DE:0000"), PCI)
        for value in ("10de:24a0", "1002:744c:1002:0001", "xx:24a0:10de:0000"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                package_builder.parse_pci_id(value)

    def test_build_is_reproducible_and_contains_both_verified_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            args = args_for(root)
            with mock.patch.object(package_builder, "run", side_effect=mocked_modinfo):
                package, sidecar = package_builder.build(args)
                first_hash = hashlib.sha256(package.read_bytes()).hexdigest()
                package_builder.build(args)

            self.assertEqual(hashlib.sha256(package.read_bytes()).hexdigest(), first_hash)
            manifest = json.loads(sidecar.read_text())["package"]
            self.assertEqual(manifest["schema"], "osdog.nvdriver.kernel-package.v2")
            self.assertEqual(manifest["module"]["name"], "nvidia.ko")
            self.assertEqual(manifest["uvm_module"]["name"], "nvidia_uvm.ko")
            self.assertEqual(manifest["module"]["vermagic"], KERNEL)
            self.assertEqual(manifest["uvm_module"]["vermagic"], KERNEL)
            self.assertEqual(manifest["module"]["sha256"], hashlib.sha256(args.module.read_bytes()).hexdigest())
            self.assertEqual(manifest["uvm_module"]["sha256"], hashlib.sha256(args.uvm_module.read_bytes()).hexdigest())
            self.assertEqual(manifest["live_validation"]["status"], "pending")
            with tarfile.open(package, "r:gz") as archive:
                self.assertEqual(archive.getnames(), ["manifest.json", "nvidia.ko", "nvidia_uvm.ko"])
                embedded = json.load(archive.extractfile("manifest.json"))
                self.assertEqual(embedded, manifest)
                self.assertEqual(archive.extractfile("nvidia.ko").read(), args.module.read_bytes())
                self.assertEqual(archive.extractfile("nvidia_uvm.ko").read(), args.uvm_module.read_bytes())

    def test_candidate_package_is_explicit_and_carries_no_live_validation_claims(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            args = args_for(root, candidate=True)
            with mock.patch.object(package_builder, "run", side_effect=mocked_modinfo):
                package, sidecar = package_builder.build(args)
            manifest = json.loads(sidecar.read_text())["package"]
            self.assertEqual(manifest["tested_pci_ids"], [])
            self.assertEqual(manifest["candidate_pci_ids"], [PCI])
            self.assertEqual(manifest["live_validation"], {"status": "candidate"})
            with tarfile.open(package, "r:gz") as archive:
                self.assertEqual(archive.getnames(), ["manifest.json", "nvidia.ko", "nvidia_uvm.ko"])
                self.assertEqual(json.load(archive.extractfile("manifest.json")), manifest)

    def test_candidate_package_rejects_ambiguous_or_live_claiming_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            base = vars(args_for(root, candidate=True)).copy()
            cases = (
                {"candidate_pci_id": []},
                {"candidate_pci_id": ["10de:24a0:10de:0000", "10de:24a0:10de:0000"]},
                {"pci_id": ["10de:24a0:10de:0000"]},
                {"validation_report": root / "unused.json"},
            )
            for changes in cases:
                values = base | changes
                values["output"] = root / "rejected.tar.gz"
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    package_builder.build(argparse.Namespace(**values))

    def test_rejects_unsafe_kernel_and_duplicate_cards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for kernel, pci_ids in (
                ("../../etc", ["10de:24a0:10de:0000"]),
                (KERNEL, ["10de:24a0:10de:0000", "10de:24a0:10de:0000"]),
            ):
                args = args_for(root)
                args.kernel = kernel
                args.pci_id = pci_ids
                with self.subTest(kernel=kernel, pci_ids=pci_ids), self.assertRaises(ValueError):
                    package_builder.build(args)

    def test_live_validation_must_match_both_modules_and_hardware(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            args = args_for(root, validation_report=root / "validation.json")
            common = {
                "status": "passed", "rig": "osdogCore", "rig_id": 1, "gpu": "RTX 3070 Ti Laptop",
                "kernel": KERNEL, "architecture": "x86_64",
                "module_sha256": hashlib.sha256(args.module.read_bytes()).hexdigest(),
                "uvm_module_sha256": hashlib.sha256(args.uvm_module.read_bytes()).hexdigest(),
                "upstream_revision": UPSTREAM, "osdog_patch_sha256": "a" * 64,
                "tested_pci_ids": [PCI], "transactional_switch": True, "rollback": True,
                "nvml": False, "cuda": True, "miner": True,
            }
            mutations = (
                {"module_sha256": "0" * 64}, {"uvm_module_sha256": "0" * 64},
                {"kernel": "6.8.0-145-generic"}, {"upstream_revision": "0" * 40},
                {"osdog_patch_sha256": "0" * 64}, {"tested_pci_ids": []},
                {"transactional_switch": False}, {"rollback": False}, {"rig_id": 0},
                {"cuda": False}, {"miner": False},
            )
            for change in mutations:
                report = common | change
                args.validation_report.write_text(json.dumps(report))
                with mock.patch.object(package_builder, "run", side_effect=mocked_modinfo), self.subTest(change=change), self.assertRaises(ValueError):
                    package_builder.build(args)
            args.validation_report.write_text(json.dumps(common))
            with mock.patch.object(package_builder, "run", side_effect=mocked_modinfo):
                package, _ = package_builder.build(args)
            with tarfile.open(package, "r:gz") as archive:
                manifest = json.load(archive.extractfile("manifest.json"))
            self.assertEqual(manifest["live_validation"]["status"], "passed")
            self.assertEqual(manifest["live_validation"]["tested_pci_ids"], [PCI])
            self.assertEqual(manifest["live_validation"]["rig_id"], 1)
            self.assertFalse(manifest["live_validation"]["nvml"])

    def test_rejects_missing_uvm_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            args = args_for(root)
            args.uvm_module.unlink()
            with self.assertRaisesRegex(ValueError, "both nvidia.ko and nvidia_uvm.ko"):
                package_builder.build(args)


if __name__ == "__main__":
    unittest.main()
