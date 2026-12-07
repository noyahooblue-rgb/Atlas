"""whitelist-check、receipt-check、skill-backup/restore 单元测试。"""

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from precheck.cli import main as cli_main


def _run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli_main(argv)
    return rc, out.getvalue(), err.getvalue()


def _write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)


def _init_git_repo(repo_dir):
    subprocess.run(["git", "init", repo_dir], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    subprocess.run(["git", "-C", repo_dir, "config", "user.email", "demo@local.invalid"], check=True)
    subprocess.run(["git", "-C", repo_dir, "config", "user.name", "Demo"], check=True)
    _write(os.path.join(repo_dir, "src/DemoA.java"), "class DemoA {}\n")
    _write(os.path.join(repo_dir, "src/security/Auth.java"), "class Auth {}\n")
    subprocess.run(["git", "-C", repo_dir, "add", "."], check=True)
    subprocess.run(["git", "-C", repo_dir, "commit", "-m", "init"], check=True, stdout=subprocess.PIPE)


class WhitelistReceiptBackupTests(unittest.TestCase):
    def test_whitelist_pass_and_config_override_and_escalations(self):
        with tempfile.TemporaryDirectory() as td:
            repo = os.path.join(td, "repo")
            _init_git_repo(repo)
            declared = os.path.join(td, "declared.txt")
            _write(declared, "src/DemoA.java\n")

            # 小改动通过
            _write(os.path.join(repo, "src/DemoA.java"), "class DemoA { int x = 1; }\n")
            rc, _, err = _run_cli(["whitelist-check", repo, "--declared", declared])
            self.assertEqual(rc, 0, err)

            # 配置文件覆盖阈值（max_lines=1）触发升级
            cfg = os.path.join(td, "wl_cfg.json")
            _write(cfg, json.dumps({"max_files": 3, "max_lines": 1, "forbidden_patterns": ["**/security/**"]}))
            rc2, out2, _ = _run_cli(["whitelist-check", repo, "--declared", declared, "--config", cfg])
            self.assertEqual(rc2, 1)
            self.assertIn("超过小改动阈值", out2)

            # 触碰禁区文件触发升级
            _write(declared, "src/DemoA.java\nsrc/security/Auth.java\n")
            _write(os.path.join(repo, "src/security/Auth.java"), "class Auth { boolean ok = true; }\n")
            rc3, out3, _ = _run_cli(["whitelist-check", repo, "--declared", declared])
            self.assertEqual(rc3, 1)
            self.assertIn("命中禁区", out3)

    def test_receipt_check_pass_and_fail(self):
        with tempfile.TemporaryDirectory() as td:
            plan = os.path.join(td, "test.md")
            _write(plan, "# 测试方案\n- AC-01: 正常\n- AC-02: 异常\n")
            rec = os.path.join(td, "receipt.json")
            _write(rec, json.dumps({
                "code_commit": "abcdef1234567",
                "acceptance_mapping": {"AC-01": "T1", "AC-02": "T2"},
                "report_path": "reports/new-run.xml",
                "previous_reports": ["reports/old-run.xml"],
                "failures": 0,
                "errors": 0,
                "mapped_skipped": 0,
                "legacy_skipped": 2,
            }))
            rc, _, err = _run_cli(["receipt-check", rec, "--test-plan", plan, "--code-commit", "abcdef1234567"])
            self.assertEqual(rc, 0, err)

            # 提交号不符 + 反斜杠路径 -> 失败
            rc2, out2, _ = _run_cli(["receipt-check", rec, "--test-plan", plan, "--code-commit", "9999999999999"])
            self.assertEqual(rc2, 1)
            self.assertIn("不一致", out2)

    def test_skill_backup_and_verified_restore_and_tamper_reject(self):
        with tempfile.TemporaryDirectory() as td:
            sdir = os.path.join(td, "my skill dir")
            _write(os.path.join(sdir, "SKILL.md"), "# Demo Skill\n")
            _write(os.path.join(sdir, "sub/helper.txt"), "hello\n")

            zpath = os.path.join(td, "backup.zip")
            mpath = os.path.join(td, "manifest.json")
            rc, _, err = _run_cli(["skill-backup", sdir, "-o", zpath, "--manifest", mpath])
            self.assertEqual(rc, 0, err)

            target = os.path.join(td, "restored")
            rc2, _, err2 = _run_cli(["skill-restore", zpath, "--manifest", mpath, "--target", target])
            self.assertEqual(rc2, 0, err2)
            self.assertTrue(os.path.isfile(os.path.join(target, "sub/helper.txt")))

            # 篡改清单中的文件哈希 -> 拒绝还原
            with open(mpath, "r", encoding="utf-8") as _fh:
                mdata = json.load(_fh)
            mdata["files"][0]["sha256"] = "0" * 64
            _write(mpath, json.dumps(mdata))
            rc3, out3, _ = _run_cli(["skill-restore", zpath, "--manifest", mpath, "--target", os.path.join(td, "bad")])
            self.assertEqual(rc3, 1)
            self.assertIn("拒绝还原", out3)


if __name__ == "__main__":
    unittest.main()
