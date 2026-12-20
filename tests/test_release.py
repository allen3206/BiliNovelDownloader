"""合成八檔發行包，不讀取工具目錄中的實際 EXE，不啟動 PyInstaller。"""
import hashlib
import importlib.util
import os
import subprocess
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location(
    "release_check", Path(__file__).resolve().parents[1] / "packaging/release_check.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()
        patcher = patch.object(release, "ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.version = self.root / "version.txt"
        self.version.write_text("v1.2.3\n")
        self.info = release.build_info()
        self.zip = self.root / self.info["zip"]
        self.files = release.payload(self.info["kernel"])
        for name, path in self.files.items():
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"SYNTHETIC:" + name.encode())
        self.kernel = "tools/" + self.info["kernel"]["filename"]
        self.info["kernel"]["sha256"] = hashlib.sha256(self.files[self.kernel].read_bytes()).hexdigest()

    def write(self, extra=None, missing=None):
        with zipfile.ZipFile(self.zip, "w") as archive:
            for name, path in self.files.items():
                if name != missing:
                    archive.write(path, name)
            if extra:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", UserWarning)
                    archive.writestr(extra, b"extra")

    def test_offline_check_isolated_from_build_path_and_fails_closed(self):
        exe = self.files["BiliNovelDownloader.exe"]
        with patch.dict(os.environ, PATH="external-dll-dir"), patch.object(
                release.subprocess, "run", side_effect=subprocess.CalledProcessError(1, str(exe))) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                release.check_executable(exe)
            self.assertEqual(os.environ["PATH"], "external-dll-dir")
            args, kwargs = run.call_args
            self.assertEqual(args[0], [str(exe), "--check-resources"])
            self.assertEqual(kwargs["cwd"], exe.parent)
            self.assertNotIn("external-dll-dir", kwargs["env"]["PATH"])
            self.assertTrue(kwargs["check"])

    def test_exact_whitelist_and_hash(self):
        self.write()
        self.assertEqual(len(self.files), 8)
        self.assertEqual(release.verify_zip(self.zip, self.info), hashlib.sha256(self.zip.read_bytes()).hexdigest())
        self.info["kernel"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            release.verify_zip(self.zip, self.info)

    def test_no_extra_missing_duplicate_or_unsafe_names(self):
        for name in ("../extra", "tools/other.exe", ".bnd-work/work", "readme.txt"):
            with self.subTest(name=name):
                self.write(extra=name)
                with self.assertRaises(ValueError):
                    release.verify_zip(self.zip, self.info)
        self.write(missing="LICENSE.txt")
        with self.assertRaises(ValueError):
            release.verify_zip(self.zip, self.info)

    def test_reject_extra_bytes_outside_zip(self):
        self.write()
        package = self.zip.read_bytes()
        for data in (b"unexpected" + package, package + b"unexpected"):
            self.zip.write_bytes(data)
            with self.assertRaisesRegex(ValueError, "ZIP"):
                release.verify_zip(self.zip, self.info)

    def test_tag_and_zip_version_strict(self):
        for tag in ("v1.2.4", "1.2.3", "v1.2.3-alpha", "v1.2.3\n"):
            with self.assertRaises(ValueError):
                release.build_info(tag)
        self.version.write_text("v1.2.3\nv1.2.4")
        with self.assertRaises(ValueError):
            release.build_info()
        with self.assertRaisesRegex(ValueError, "版本"):
            release.verify_zip(self.root / "other.zip", self.info)

    def test_same_size_changed_content_and_bad_crc(self):
        self.write()
        good = self.zip.read_bytes()
        old = self.files["readme.txt"].read_bytes()
        self.zip.write_bytes(good.replace(old, old.lower()))
        with self.assertRaises(zipfile.BadZipFile):
            release.verify_zip(self.zip, self.info)
        self.zip.write_bytes(good)
        self.files["readme.txt"].write_bytes(old.lower())
        with self.assertRaisesRegex(ValueError, "來源不符"):
            release.verify_zip(self.zip, self.info)

    def test_embedded_resources_must_match(self):
        dictionary = self.root / "dicts"
        dictionary.mkdir()
        embedded = {"version.txt": self.version.read_bytes()}
        for name in ("icon.ico", "kernels.json"):
            (self.root / name).write_bytes(b"placeholder")
            embedded[name] = b"placeholder"
        for name in ("s2tw.json", "TWVariants.ocd2"):
            (dictionary / name).write_bytes(b"test")
            embedded["opencc\\clib\\share\\opencc\\" + name] = b"test"
        reader = Mock(toc=embedded, extract=embedded.__getitem__)
        release.verify_resources(reader, dictionary)
        embedded["version.txt"] = b"v1.2.2"
        with self.assertRaisesRegex(ValueError, "version.txt"):
            release.verify_resources(reader, dictionary)
        embedded["version.txt"] = self.version.read_bytes()
        del embedded["kernels.json"]
        with self.assertRaisesRegex(ValueError, "kernels.json"):
            release.verify_resources(reader, dictionary)
