#!/usr/bin/env python3
"""分包装安装 / 无线调试配对 / 截屏 的离线测试。

不连电视、不需要 adb 与 aapt：命令序列和判定逻辑都用替身验证。
跑法：python3 -m unittest tests.install_packages
"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

# app.py 在 import 时就算出 DATA 路径，所以必须先设环境变量
_TMP = Path(tempfile.mkdtemp(prefix="tvtest-"))
os.environ["DATA_DIR"] = str(_TMP)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32

# app 是单例模块，别的测试文件会直接改它的全局函数（abi_select 就把 apk_identity
# 换成了假实现且不还原）。这里在 import 时（还没跑任何用例）抓一份真身，每个用例
# 前后都重置，保证这三个文件放在一起跑也不互相污染。
_REAL = {name: getattr(app, name) for name in ("adb", "adb_bytes", "adb_tool", "apk_identity", "prop")}


def reset_app():
    for name, func in _REAL.items():
        setattr(app, name, func)
    app._IDENT_CACHE.clear()


def make_zip(path, entries):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def fake_apk(path, abis=()):
    entries = {f"lib/{a}/libfoo.so": b"\x7fELF" * 10 for a in abis}
    entries["AndroidManifest.xml"] = b"binary-xml"
    make_zip(path, entries)


class PackageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = _TMP / "src"
        cls.dir.mkdir(parents=True, exist_ok=True)
        cls.base = cls.dir / "base.apk"
        fake_apk(cls.base, abis=["arm64-v8a"])
        split = cls.dir / "config.arm64_v8a.apk"
        fake_apk(split, abis=["arm64-v8a"])
        cls.xapk = cls.dir / "Demo_TV_1.2.3.xapk"
        with zipfile.ZipFile(cls.xapk, "w") as zf:
            zf.writestr("manifest.json", json.dumps({"package_name": "com.demo.tv", "version_name": "1.2.3"}))
            zf.write(cls.base, "base.apk")
            zf.write(split, "config.arm64_v8a.apk")
            zf.writestr("Android/obb/main.123.com.demo.tv.obb", b"OBB" * 100)
    def setUp(self):
        reset_app()
        # aapt 替身：只要有 base.apk 就能读出包信息
        app.adb_tool = lambda *a, **k: (
            0,
            "package: name='com.demo.tv'\nversionName='1.2.3'\napplication-label:'Demo'\n",
        )

    def tearDown(self):
        reset_app()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(_TMP, ignore_errors=True)

    # ── 拆包 ───────────────────────────────────────────────
    def test_unpack_splits_and_obb(self):
        work, apks, obbs, pkg = app.unpack_package(self.xapk)
        self.assertEqual([p.name for p in apks[1:]], ["config.arm64_v8a.apk"])
        self.assertEqual(apks[0].name, "base.apk", "base 必须排第一")
        self.assertEqual(len(obbs), 1)
        self.assertEqual(pkg, "com.demo.tv")
        self.assertTrue(work.is_dir())

    def test_unpack_is_cached(self):
        work, _, _, _ = app.unpack_package(self.xapk)
        stamp = work.stat().st_mtime_ns
        work2, apks2, _, pkg2 = app.unpack_package(self.xapk)
        self.assertEqual(work2, work, "同一个包只解一次")
        self.assertEqual(work2.stat().st_mtime_ns, stamp)
        self.assertEqual(len(apks2), 2)
        self.assertEqual(pkg2, "com.demo.tv")

    def test_identity_reads_container(self):
        ident = app.apk_identity(self.xapk)
        self.assertEqual(ident["package"], "com.demo.tv")
        self.assertEqual(ident["version"], "1.2.3")

    # ── 架构预检 ───────────────────────────────────────────
    def test_required_abis(self):
        self.assertEqual(app.apk_required_abis(self.base), {"arm64-v8a"})

    def test_abi_blocked_on_32bit(self):
        app.prop = lambda address, name: {"ro.product.cpu.abilist": "armeabi-v7a,armeabi"}.get(name, "")
        msg = app.abi_conflict("1.2.3.4:5555", [self.base])
        self.assertIn("64 位", msg)
        self.assertIn("32 位", msg)

    def test_abi_ok_on_64bit(self):
        app.prop = lambda address, name: {"ro.product.cpu.abilist": "arm64-v8a,armeabi-v7a"}.get(name, "")
        self.assertEqual(app.abi_conflict("1.2.3.4:5555", [self.base]), "")

    def test_abi_unknown_device_passes(self):
        app.prop = lambda address, name: ""
        self.assertEqual(app.abi_conflict("1.2.3.4:5555", [self.base]), "")

    # ── 安装命令序列 ───────────────────────────────────────
    def test_single_apk_uses_install(self):
        calls = []
        app.prop = lambda address, name: {"ro.product.cpu.abilist": "arm64-v8a"}.get(name, "")
        app.adb = lambda *a, **k: (calls.append(list(a)), (0, "Success"))[1]
        code, out = app.install_apks("1.2.3.4:5555", [self.base], [], "com.demo.tv")
        self.assertEqual(code, 0)
        self.assertEqual(calls[0][2:4], ["install", "-r"])

    def test_multi_apk_uses_install_multiple(self):
        calls = []
        app.prop = lambda address, name: {"ro.product.cpu.abilist": "arm64-v8a"}.get(name, "")
        app.adb = lambda *a, **k: (calls.append(list(a)), (0, "Success"))[1]
        _work, apks, obbs, _pkg = app.unpack_package(self.xapk)
        app.install_apks("1.2.3.4:5555", apks, obbs, "com.demo.tv")
        first = calls[0]
        self.assertEqual(first[2:4], ["install-multiple", "-r"])
        self.assertTrue(first[4].endswith("base.apk"))
        self.assertTrue(any(a.endswith("config.arm64_v8a.apk") for a in first))
        push = [c for c in calls if c[2] == "push"]
        self.assertTrue(push, "obb 要推过去")
        self.assertIn("/sdcard/Android/obb/com.demo.tv/", push[0][4])

    def test_signature_conflict_uninstalls_then_retries(self):
        seq = []

        def adb(*a, **k):
            seq.append(list(a))
            if a[2] == "install" and len(seq) == 1:
                return 1, "Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: signatures do not match]"
            return 0, "Success"

        app.prop = lambda address, name: {"ro.product.cpu.abilist": "arm64-v8a"}.get(name, "")
        app.adb = adb
        code, out = app.install_apks("1.2.3.4:5555", [self.base], [], "com.demo.tv")
        self.assertIn("Success", out)
        self.assertTrue(any(c[2:5] == ["shell", "pm", "uninstall"] for c in seq))

    def test_abi_mismatch_never_calls_install(self):
        calls = []
        app.adb = lambda *a, **k: (calls.append(list(a)), (0, "Success"))[1]
        app.prop = lambda address, name: {"ro.product.cpu.abilist": "armeabi-v7a"}.get(name, "")
        code, out = app.install_package("1.2.3.4:5555", self.xapk)
        self.assertNotEqual(code, 0)
        self.assertIn("NO_MATCHING_ABIS", out)
        self.assertFalse([c for c in calls if "install" in c], "架构不符不能发安装命令")

    def test_install_package_single_apk(self):
        calls = []
        app.adb = lambda *a, **k: (calls.append(list(a)), (0, "Success"))[1]
        app.prop = lambda address, name: {"ro.product.cpu.abilist": "arm64-v8a"}.get(name, "")
        code, _out = app.install_package("1.2.3.4:5555", self.base)
        self.assertEqual(code, 0)
        self.assertEqual(calls[0][2], "install")

    def test_install_package_rejects_other_files(self):
        code, out = app.install_package("1.2.3.4:5555", self.dir / "note.txt")
        self.assertEqual(code, 1)
        self.assertIn("不支持", out)


class PairTests(unittest.TestCase):
    def setUp(self):
        reset_app()

    def tearDown(self):
        reset_app()

    def test_pair_success_then_connect(self):
        def adb(*a, **k):
            if a[0] == "pair":
                return 0, "Successfully paired to 1.2.3.4:41234 [guid=adb-xxx]"
            if a[0] == "devices":
                return 0, "List of devices attached\n1.2.3.4:5555\tdevice\n"
            return 0, "connected to 1.2.3.4:5555"

        app.adb = adb
        ok, text = app.pair_device("1.2.3.4", "41234", "123456")
        self.assertTrue(ok)
        self.assertIn("已连上 5555", text)

    def test_pair_rejects_bad_port_and_code(self):
        app.adb = lambda *a, **k: (0, "")
        ok, text = app.pair_device("1.2.3.4", "41a34", "123456")
        self.assertFalse(ok)
        self.assertIn("端口", text)
        ok, text = app.pair_device("1.2.3.4", "41234", "12")
        self.assertFalse(ok)
        self.assertIn("6 位", text)

    def test_pair_wrong_code_is_human(self):
        app.adb = lambda *a, **k: (1, "Failed to authenticate")
        ok, text = app.pair_device("1.2.3.4", "41234", "000000")
        self.assertFalse(ok)
        self.assertIn("配对码", text)

    def test_pair_unreachable_is_human(self):
        app.adb = lambda *a, **k: (1, "error: protocol fault (couldn't read status message)")
        ok, text = app.pair_device("1.2.3.4", "41234", "123456")
        self.assertFalse(ok)
        self.assertIn("配对端口", text)


class ScreenshotTests(unittest.TestCase):
    def setUp(self):
        reset_app()

    def tearDown(self):
        reset_app()

    def test_exec_out_png(self):
        app.adb_bytes = lambda *a, **k: (0, PNG, "")
        data, err = app.screenshot("1.2.3.4:5555")
        self.assertEqual(data, PNG)
        self.assertEqual(err, "")

    def test_fallback_pull(self):
        app.adb_bytes = lambda *a, **k: (0, b"", "")

        def adb(*a, **k):
            if a[2] == "pull":
                Path(a[4]).write_bytes(PNG)
                return 0, "1 file pulled"
            return 0, ""

        app.adb = adb
        data, err = app.screenshot("1.2.3.4:5555")
        self.assertEqual(data, PNG, err)


class CacheTests(unittest.TestCase):
    def setUp(self):
        reset_app()
        app.adb_tool = lambda *a, **k: (0, "package: name='com.cache.tv'\nversionName='1.0'\n")

    def tearDown(self):
        reset_app()

    def test_cache_accepts_container_and_blocks_traversal(self):
        app.CACHE.mkdir(parents=True, exist_ok=True)
        src = _TMP / "cache-src.xapk"
        with zipfile.ZipFile(src, "w") as zf:
            zf.writestr("manifest.json", json.dumps({"package_name": "com.cache.tv"}))
            zf.writestr("base.apk", b"PK\x03\x04fake")
        shutil.copy(src, app.CACHE / "uploaded.xapk")
        self.assertIsNotNone(app.cache_file("uploaded.xapk"))
        self.assertIsNone(app.cache_file("../../etc/passwd"))
        self.assertTrue(any(r["file"] == "uploaded.xapk" for r in app.cache_rows()))


class ReasonTests(unittest.TestCase):
    def test_vendor_restriction(self):
        self.assertIn("禁止安装第三方应用", app.install_reason("Failure [INSTALL_FAILED_USER_RESTRICTED]"))

    def test_missing_split(self):
        self.assertIn(".xapk", app.install_reason("Failure [INSTALL_FAILED_MISSING_SPLIT]"))

    def test_no_storage(self):
        self.assertIn("存储空间", app.install_reason("Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]"))

    def test_old_sdk(self):
        self.assertIn("安卓版本", app.install_reason("Failure [INSTALL_FAILED_OLDER_SDK]"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
