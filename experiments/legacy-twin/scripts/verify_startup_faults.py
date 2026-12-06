#!/usr/bin/env python3
"""在真实 Java 进程上逐个打开 6 类启动故障开关，验证脱敏诊断包精确归类（6/6），
并在全部开关关闭时验证真实 Java 进程一次启动成功。"""

import json
import os
import subprocess
import sys
import tempfile

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(SCRIPT_DIR)

FAULTS = [
    ("fault.bypass.validation", "BYPASS_VALIDATION"),
    ("fault.crypto.init", "CRYPTO"),
    ("fault.config.missing", "CONFIG"),
    ("fault.logging.appender", "LOGGING"),
    ("fault.dep.build", "DEP_BUILD"),
    ("fault.lombok.env", "LOMBOK_ENV"),
]


def build_classpath():
    entries = [
        os.path.join(ROOT_DIR, "demo-common", "target", "classes"),
        os.path.join(ROOT_DIR, "demo-protocol", "target", "classes"),
        os.path.join(ROOT_DIR, "demo-clients", "target", "classes"),
        os.path.join(ROOT_DIR, "demo-app", "target", "classes"),
    ]
    for e in entries:
        if not os.path.isdir(e):
            raise RuntimeError("Missing compiled classes directory: %s (run mvn test-compile first)" % e)
    return os.pathsep.join(entries)


def run_java_once(cp, extra_props=None):
    cmd = ["java", "-cp", cp]
    for k, v in (extra_props or {}).items():
        cmd.append("-D%s=%s" % (k, v))
    cmd.extend(["com.demo.legacytwin.app.DemoTwinApplication", "--once"])
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30)


def main():
    cp = build_classpath()
    collect_script = os.path.join(SCRIPT_DIR, "collect_diagnostics.py")

    # 1. 验证全部开关关闭时真 Java 进程正常启动并退出 0
    ok_proc = run_java_once(cp)
    if ok_proc.returncode != 0 or "DEMO_TWIN_STARTED" not in ok_proc.stdout:
        sys.stderr.write("CLEAN_START_FAILED rc=%d\nSTDOUT:\n%s\nSTDERR:\n%s\n" % (
            ok_proc.returncode, ok_proc.stdout, ok_proc.stderr
        ))
        return 1
    print("[PASS] Clean Java 8 process start: %s" % ok_proc.stdout.strip())

    # 2. 逐个打开 6 类启动故障开关，验证真 Java 进程失败且诊断包精确归类（6/6）
    passed = 0
    with tempfile.TemporaryDirectory() as td:
        for prop_key, expected_cat in FAULTS:
            proc = run_java_once(cp, {prop_key: "true"})
            if proc.returncode == 0:
                sys.stderr.write("[FAIL] %s did not fail Java startup\n" % prop_key)
                return 1
            log_path = os.path.join(td, "%s.log" % expected_cat)
            with open(log_path, "w", encoding="utf-8") as fh:
                fh.write(proc.stdout + "\n" + proc.stderr)
            out_dir = os.path.join(td, "diag_" + expected_cat)
            cproc = subprocess.run(
                [
                    sys.executable,
                    collect_script,
                    "--collect",
                    "--log", log_path,
                    "--out-dir", out_dir,
                    "--classpath", cp,
                    "--exit-code", str(proc.returncode),
                ],
                capture_output=True,
                text=True,
            )
            if cproc.returncode != 0:
                sys.stderr.write("[FAIL] collect_diagnostics failed for %s: %s\n" % (expected_cat, cproc.stderr))
                return 1
            with open(os.path.join(out_dir, "diag-bundle.json"), "r", encoding="utf-8") as fh:
                bundle = json.load(fh)
            got_cat = bundle.get("fault_category")
            if got_cat != expected_cat:
                sys.stderr.write("[FAIL] %s expected=%s got=%s\n" % (prop_key, expected_cat, got_cat))
                return 1
            if bundle.get("status") != "FAILED":
                sys.stderr.write("[FAIL] %s bundle status expected=FAILED got=%s\n" % (prop_key, bundle.get("status")))
                return 1
            passed += 1
            print("[PASS] (%d/6) %s -> Java exit=%d -> diag fault_category=%s" % (
                passed, prop_key, proc.returncode, got_cat
            ))

    print("ALL_6_STARTUP_FAULTS_VERIFIED_ON_REAL_JAVA (6/6)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
