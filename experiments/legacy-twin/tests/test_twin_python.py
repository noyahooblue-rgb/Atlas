"""LOOP-B 仿真老系统 Python 侧全量自动化自测：
- 7 通道 × 3 剧本（normal / timeout / error）实测连通与切换
- 管理接口仅接受 application/json POST（缺 Content-Type 返回 415）
- 6 类启动故障开关全部产出精准分类的脱敏诊断包（6/6），且诊断包无敏感项
- Windows UTF-16LE BOM / UTF-8 BOM 日志自动解码 + Maven "Errors: 0" 不误报异常
- counts_unavailable 告警标记保留
- 启动前安全门禁 fail-closed（拦截 "true "/1/yes/on、冒号/空格分隔符、.url/.address/.endpoint/.hostname/.server 及 @ 绕过）
- JSON Schema 消费方契约：无参默认校验 22 场景基线通过，改坏任意下游字段立即变红
- 防误提交检查：干净仓库通过，注入安全绕过补丁立即拦截
- Linux 一键脚本 start-twin.sh DRY_RUN 实跑验证
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "stubs"))
sys.path.insert(0, os.path.join(ROOT, "contracts"))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import multi_channel_stubs as stubs  # noqa: E402
import contract_verify as cv  # noqa: E402
import collect_diagnostics as diag  # noqa: E402
import check_bypass_patch as bypass  # noqa: E402


class LegacyTwinPythonTests(unittest.TestCase):
    def setUp(self):
        # 使用端口 0 由系统分配本机空闲端口，避免并行冲突
        self.ctrl = stubs.StubController(
            ports={ch: 0 for ch in stubs.CHANNELS},
            admin_port=0,
            timeout_delay=0.15,
        )
        self.ports = self.ctrl.start_all()

    def tearDown(self):
        self.ctrl.stop_all()

    def _call_core_tcp(self, scenario="SC-01"):
        body = json.dumps({"scenario": scenario, "note": "中文GBK"}, ensure_ascii=False).encode("gbk")
        frame = ("%05d" % len(body)).encode("ascii") + body
        with socket.create_connection(("127.0.0.1", self.ports["core_tcp"]), timeout=2.0) as s:
            s.sendall(frame)
            head = s.recv(5)
            n = int(head.decode("ascii").strip())
            data = s.recv(n)
            return json.loads(data.decode("gbk"))

    def _call_http(self, channel, path, payload):
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.ports[channel], path),
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def _call_smtp(self):
        with socket.create_connection(("127.0.0.1", self.ports["smtp"]), timeout=2.0) as s:
            s.recv(256)
            s.sendall(b"HELO LOOPBACK\r\n")
            s.recv(256)
            s.sendall(b"DATA\r\n")
            s.recv(256)
            s.sendall(b"Subject: demo\r\n\r\nbody\r\n.\r\n")
            resp = s.recv(256).decode("utf-8")
            s.sendall(b"QUIT\r\n")
            return resp

    def _call_mq(self):
        with socket.create_connection(("127.0.0.1", self.ports["mq"]), timeout=2.0) as s:
            s.sendall(b"PUB demo.topic hello\n")
            return s.recv(256).decode("utf-8").strip()

    def _call_raw_tcp(self):
        with socket.create_connection(("127.0.0.1", self.ports["raw_tcp"]), timeout=2.0) as s:
            return s.recv(16)

    def test_all_7_channels_normal_timeout_error_modes(self):
        # 1. core_tcp
        self.assertEqual(self._call_core_tcp()["status"], "OK")
        self.ctrl.set_mode("core_tcp", "timeout")
        t0 = time.time()
        self.assertEqual(self._call_core_tcp()["status"], "OK")
        self.assertGreaterEqual(time.time() - t0, 0.12)
        self.ctrl.set_mode("core_tcp", "error")
        self.assertEqual(self._call_core_tcp()["status"], "ERROR")

        # 2 & 3. http_a / http_b
        for ch, path in (("http_a", "/service-a/check"), ("http_b", "/service-b/query")):
            st, body = self._call_http(ch, path, {"scenario": "SC-05"})
            self.assertEqual(st, 200)
            self.assertEqual(body["status"], "OK")
            self.ctrl.set_mode(ch, "timeout")
            t0 = time.time()
            self._call_http(ch, path, {"scenario": "SC-05"})
            self.assertGreaterEqual(time.time() - t0, 0.12)
            self.ctrl.set_mode(ch, "error")
            with self.assertRaises(urllib.error.HTTPError) as cm:
                self._call_http(ch, path, {"scenario": "SC-05"})
            self.assertEqual(cm.exception.code, 500)

        # 4. declarative + discovery
        st, body = self._call_http("declarative", "/discovery/resolve", {"service": "demo"})
        self.assertEqual(st, 200)
        self.assertEqual(body["host"], "LOOPBACK")
        self.ctrl.set_mode("declarative", "timeout")
        t0 = time.time()
        self._call_http("declarative", "/declarative/invoke", {"scenario": "SC-15"})
        self.assertGreaterEqual(time.time() - t0, 0.12)
        self.ctrl.set_mode("declarative", "error")
        with self.assertRaises(urllib.error.HTTPError):
            self._call_http("declarative", "/declarative/invoke", {"scenario": "SC-15"})

        # 5. smtp
        self.assertIn("250", self._call_smtp())
        self.ctrl.set_mode("smtp", "timeout")
        t0 = time.time()
        self._call_smtp()
        self.assertGreaterEqual(time.time() - t0, 0.12)
        self.ctrl.set_mode("smtp", "error")
        self.assertIn("550", self._call_smtp())

        # 6. mq
        self.assertEqual(self._call_mq(), "ACK OK")
        self.ctrl.set_mode("mq", "timeout")
        t0 = time.time()
        self._call_mq()
        self.assertGreaterEqual(time.time() - t0, 0.12)
        self.ctrl.set_mode("mq", "error")
        self.assertIn("ERR", self._call_mq())

        # 7. raw_tcp
        self.assertEqual(self._call_raw_tcp(), b"OK")
        self.ctrl.set_mode("raw_tcp", "timeout")
        t0 = time.time()
        self._call_raw_tcp()
        self.assertGreaterEqual(time.time() - t0, 0.12)
        self.ctrl.set_mode("raw_tcp", "error")
        self.assertEqual(self._call_raw_tcp(), b"")

        counts = self.ctrl.snapshot_counts()
        for ch in stubs.CHANNELS:
            self.assertGreaterEqual(counts[ch], 3)

    def test_admin_post_requires_application_json(self):
        req = urllib.request.Request(
            "http://127.0.0.1:%d/admin/reset" % self.ctrl.admin_port,
            data=b"{}",
            headers={"Content-Type": "text/plain"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=2.0)
        self.assertEqual(cm.exception.code, 415)

    def test_6_fault_categories_diagnostic_bundle_and_sanitization(self):
        categories = [
            "BYPASS_VALIDATION", "CRYPTO", "CONFIG", "LOGGING", "DEP_BUILD", "LOMBOK_ENV"
        ]
        with tempfile.TemporaryDirectory() as td:
            for cat in categories:
                log_file = os.path.join(td, "%s.log" % cat)
                with open(log_file, "w", encoding="utf-8") as fh:
                    fh.write(
                        "java.lang.IllegalStateException: [FAULT_CAT:%s] 模拟故障\n"
                        "  at com.demo.legacytwin.common.StartupFaultSwitches.checkAll(StartupFaultSwitches.java:20)\n"
                        "  detail password=Secret123 host=10.20.30.40 path=/home/alice/app\n" % cat
                    )
                out_dir = os.path.join(td, "diag_%s" % cat)
                bundle = diag.collect_bundle(log_file, out_dir, "18080,19001", "demo-app.jar:demo-common.jar", None, 1)
                self.assertEqual(bundle["fault_category"], cat)
                with open(os.path.join(out_dir, "diag-bundle.json"), "r", encoding="utf-8") as fh:
                    raw = fh.read()
                self.assertNotIn("Secret123", raw)
                self.assertNotIn("10.20.30.40", raw)
                self.assertNotIn("/home/alice", raw)
                self.assertIn("<HOME>", raw)

    def test_utf16le_bom_and_maven_errors_zero_not_misclassified(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. Normal Maven output with "Errors: 0" must NOT trigger exception capture
            ok_log = os.path.join(td, "mvn-ok.log")
            with open(ok_log, "wb") as fh:
                content = (
                    "[INFO] Running com.demo.legacytwin.e2e.DemoTwinE2eTest\n"
                    "[INFO] Tests run: 24, Failures: 0, Errors: 0, Skipped: 0\n"
                    "[INFO] BUILD SUCCESS\n"
                )
                fh.write(content.encode("utf-16"))  # writes UTF-16LE with BOM
            out_ok = os.path.join(td, "diag_ok")
            b_ok = diag.collect_bundle(ok_log, out_ok, "18080", "", None, 0)
            self.assertEqual(b_ok["status"], "STARTED")
            self.assertEqual(b_ok["fault_category"], "NONE")
            self.assertEqual(b_ok["first_exception_stack"], [])

            # 2. UTF-16LE BOM log with real fault must be decoded & classified accurately
            fail_log = os.path.join(td, "mvn-fail.log")
            with open(fail_log, "wb") as fh:
                content = (
                    "Exception in thread \"main\" java.lang.IllegalStateException: "
                    "[FAULT_CAT:CRYPTO] 加解密模块初始化失败\n"
                    "\tat com.demo.legacytwin.common.StartupFaultSwitches.checkAll(StartupFaultSwitches.java:26)\n"
                )
                fh.write(content.encode("utf-16"))
            out_fail = os.path.join(td, "diag_fail")
            counts_path = os.path.join(td, "counts.json")
            with open(counts_path, "w", encoding="utf-8") as fh:
                json.dump({"counts_unavailable": True, "error": "fetch_failed"}, fh)
            b_fail = diag.collect_bundle(fail_log, out_fail, "18080", "", counts_path, 1)
            self.assertEqual(b_fail["status"], "FAILED")
            self.assertEqual(b_fail["fault_category"], "CRYPTO")
            self.assertTrue(b_fail["counts_unavailable"])
            self.assertGreaterEqual(len(b_fail["first_exception_stack"]), 1)

    def test_prestart_guard_fail_closed_and_properties_separators(self):
        default_cfg = os.path.join(ROOT, "demo-app/src/main/resources/demo-twin.properties")
        self.assertEqual(diag.check_config_guard(default_cfg), [])

        with tempfile.TemporaryDirectory() as td:
            # 冒号/空格分隔符 + 非 false 布尔变体 + 多种 host-like 键
            bad = os.path.join(td, "bad.properties")
            with open(bad, "w", encoding="utf-8") as fh:
                fh.write(
                    "twin.channel.core_tcp.host: shared-db.invalid\n"
                    "twin.channel.http_a.url http://remote.invalid:8080/api\n"
                    "twin.channel.http_b.address=10.20.30.40\n"
                    "twin.channel.smtp.hostname=mail.remote.invalid\n"
                    "twin.channel.declarative.endpoint=http://localhost@evil.invalid:9000\n"
                    "twin.channel.mq.server=mq.remote.invalid:9092\n"
                    "twin.scheduler.enabled=true \n"
                    "twin.discovery.register: yes\n"
                )
            errs = diag.check_config_guard_python(bad)
            self.assertEqual(len(errs), 8)

            # brokers 逗号列表只要有一项非回环即拒绝
            mixed = os.path.join(td, "mixed_brokers.properties")
            with open(mixed, "w", encoding="utf-8") as fh:
                fh.write(
                    "twin.channel.mq.brokers=LOOPBACK:19006,remote-broker.invalid:19006\n"
                    "twin.scheduler.enabled=false\n"
                    "twin.discovery.register=false\n"
                )
            self.assertGreater(len(diag.check_config_guard_python(mixed)), 0)

            # "1" / "on" 同样必须拒绝
            for bad_bool in ("1", "on", "yes", "true ", ""):
                p = os.path.join(td, "bool_%s.properties" % (bad_bool.strip() or "empty"))
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write("twin.scheduler.enabled=%s\ntwin.discovery.register=false\n" % bad_bool)
                self.assertGreater(len(diag.check_config_guard_python(p)), 0, "Expected fail-closed for %r" % bad_bool)

    def test_consumer_contract_pass_and_downstream_change_turns_red(self):
        recorded = self._call_core_tcp("SC-01")
        schema = cv.infer_schema(recorded)
        self.assertEqual(cv.validate_against_schema(recorded, schema), [])

        # 改坏下游字段（字段改名/缺失） -> 契约变红
        broken = dict(recorded)
        broken.pop("code")
        broken["result_code"] = "0000"
        errs = cv.validate_against_schema(broken, schema)
        self.assertGreater(len(errs), 0)

        # 无参运行 contract_verify.py（手册第 5 步原样命令）必须退出 0
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "contracts", "contract_verify.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("CONTRACT_PASS", proc.stdout)

    def test_anti_commit_bypass_patch_detection(self):
        # 干净仓库零命中
        self.assertEqual(bypass.scan_dir(ROOT), [])
        with tempfile.TemporaryDirectory() as td:
            f = os.path.join(td, "Hack.java")
            with open(f, "w", encoding="utf-8") as fh:
                fh.write("// BYPASS_SECURITY_PATCH\n@BypassAuth\nclass Hack {}\n")
            hits = bypass.scan_dir(td)
            self.assertGreaterEqual(len(hits), 2)

    def test_sanitize_arbitrary_drive_unc_and_powershell_wrappers(self):
        sample_log = (
            "java.exe : Exception in thread \"main\" java.lang.IllegalStateException: [FAULT_CAT:CRYPTO] 加密初始化失败\n"
            "At D:\\a\\_temp\\f9b8c7d6.ps1:4 char:1\n"
            "+ & java -cp ...\n"
            "+ ~~~~~~~~~~~~~~\n"
            "    + CategoryInfo          : NotSpecified: (Exception...:String) [], RemoteException\n"
            "    + FullyQualifiedErrorId : NativeCommandError\n"
            "\tat com.demo.legacytwin.common.StartupFaultSwitches.checkAll(StartupFaultSwitches.java:26)\n"
            "\tconfig=D:\\corp\\secret\\twin.properties share=\\\\filesrv\\share\\ops\\dump.log\n"
        )
        cat, stack = diag.extract_first_exception(sample_log)
        self.assertEqual(cat, "CRYPTO")
        joined = "\n".join(stack)
        self.assertNotIn("D:\\", joined)
        self.assertNotIn("\\\\filesrv", joined)
        self.assertNotIn("CategoryInfo", joined)
        self.assertNotIn("FullyQualifiedErrorId", joined)
        self.assertNotIn("java.exe :", joined)
        self.assertIn("<PATH>/twin.properties", joined)
        self.assertIn("<PATH>/dump.log", joined)
        self.assertIn("[FAULT_CAT:CRYPTO] 加密初始化失败", joined)

    def test_start_twin_sh_dry_run_produces_sanitized_bundle(self):
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ)
            env["DRY_RUN"] = "1"
            proc = subprocess.run(
                ["bash", os.path.join(ROOT, "scripts/start-twin.sh"),
                 "demo-app/src/main/resources/demo-twin.properties", td],
                cwd=ROOT,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(os.path.isfile(os.path.join(td, "diag-bundle.json")))
            self.assertTrue(os.path.isfile(os.path.join(td, "diag-summary.txt")))


if __name__ == "__main__":
    unittest.main()
