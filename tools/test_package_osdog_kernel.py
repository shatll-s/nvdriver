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


class PackageBuilderTest(unittest.TestCase):
    def test_pci_id_requires_full_nvidia_tuple(self):
        self.assertEqual(
            package_builder.parse_pci_id("10DE:24A0:10DE:0000"),
            {"vendor": "10de", "device": "24a0", "subvendor": "10de", "subdevice": "0000"},
        )
        for value in ("10de:24a0", "1002:744c:1002:0001", "xx:24a0:10de:0000"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                package_builder.parse_pci_id(value)

    def test_build_is_reproducible_and_contains_only_module_and_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            module = root / "nvidia_rs.ko"
            module.write_bytes(b"module fixture\x00" * 32)
            output = root / "nvdriver.tar.gz"
            args = argparse.Namespace(
                module=module,
                kernel="6.8.0-146-generic",
                arch="x86_64",
                pci_id=["10de:24a0:10de:0000"],
                output=output,
            )

            def mocked_run(*command):
                if command[:3] == ("modinfo", "-F", "name"):
                    return "nvidia_rs"
                if command[:3] == ("modinfo", "-F", "vermagic"):
                    return "6.8.0-146-generic SMP preempt mod_unload modversions"
                if command[:3] == ("modinfo", "-F", "version"):
                    return "0.2.0"
                if command[:2] == ("git", "rev-parse"):
                    return "0123456789abcdef"
                raise AssertionError(command)

            with mock.patch.object(package_builder, "run", side_effect=mocked_run):
                package, sidecar = package_builder.build(args)
                first_hash = hashlib.sha256(package.read_bytes()).hexdigest()
                package_builder.build(args)

            self.assertEqual(hashlib.sha256(package.read_bytes()).hexdigest(), first_hash)
            envelope = json.loads(sidecar.read_text())
            self.assertEqual(envelope["sha256"], first_hash)
            self.assertEqual(envelope["package"]["module_version"], "0.2.0")
            self.assertEqual(envelope["package"]["userland_and_firmware"]["required_version"], "580.178.04")
            with tarfile.open(package, "r:gz") as archive:
                self.assertEqual(archive.getnames(), ["manifest.json", "nvidia_rs.ko"])
                embedded = json.load(archive.extractfile("manifest.json"))
                self.assertEqual(embedded["kernel_release"], "6.8.0-146-generic")
                self.assertEqual(archive.extractfile("nvidia_rs.ko").read(), module.read_bytes())

    def test_rejects_unsafe_kernel_and_duplicate_cards(self):
        with tempfile.TemporaryDirectory() as tmp:
            module = pathlib.Path(tmp) / "nvidia_rs.ko"
            module.write_bytes(b"fixture")
            for kernel, pci_ids in (
                ("../../etc", ["10de:24a0:10de:0000"]),
                ("6.8.0", ["10de:24a0:10de:0000", "10de:24a0:10de:0000"]),
            ):
                args = argparse.Namespace(module=module, kernel=kernel, arch="x86_64", pci_id=pci_ids,
                                          output=pathlib.Path(tmp) / "out.tar.gz")
                with self.subTest(kernel=kernel, pci_ids=pci_ids), self.assertRaises(ValueError):
                    package_builder.build(args)


if __name__ == "__main__":
    unittest.main()
