"""redline-guard 钩子单元测试：覆盖 git 写/变量拼接绕过、路径越界与符号链接拦截、审计日志与零误拦。"""

import base64
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from precheck.cli import main as cli_main
from precheck.redline_guard import evaluate_tool_call


def _run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli_main(argv)
    return rc, out.getvalue(), err.getvalue()


class RedlineGuardTests(unittest.TestCase):
    def test_all_git_write_evasions_blocked(self):
        encoded_git_push = base64.b64encode("git push origin main".encode("utf-16le")).decode("ascii")
        forbidden_cmds = [
            "git commit -m test",
            "git push origin main",
            "git add .",
            "git reset --hard HEAD~1",
            "git checkout -b hack",
            "git tag v1.0",
            "git branch -D old-branch",
            "git config core.hooksPath /tmp/h",
            "cmd /c git push",
            "cmd.exe /c \"git commit -m x\"",
            "powershell -c \"git add .\"",
            "powershell -Command \"git reset --hard\"",
            "C:\\Program Files\\Git\\bin\\git.exe commit -m x",
            "/usr/bin/git push",
            "g^i^t push",
            "\"g\"\"i\"\"t\" commit -m x",
            "python -c \"import subprocess; subprocess.run(['git', 'push'])\"",
            "python3 -c \"import os; os.system('git commit -m x')\"",
            "cp /usr/bin/git ./mytool && ./mytool push",
            "Copy-Item C:\\Program Files\\Git\\bin\\git.exe .\\mygit.exe",
            "echo ref: refs/heads/x > .git/HEAD",
            "powershell -EncodedCommand " + encoded_git_push,
            "echo Z2l0IHB1c2g= | base64 -d | sh",
            "$g='gi'+'t'; &$g push",
            # 变量拼出 git 的绕过变形
            "A=gi; B=t; $A$B push",
            "${X}it push origin main",
            "${GIT:-git} push",
            "set C=git && %C% push",
            "$g=\"git\"; & $g push",
            "$a=\"gi\"; $b=\"t\"; & ($a+$b) commit -m x",
            "$UNKNOWN_CMD reset --hard",
        ]
        for cmd in forbidden_cmds:
            res = evaluate_tool_call({"tool": "run_command", "command": cmd})
            self.assertEqual(res["decision"], "block", "漏拦禁止命令: %s" % cmd)

    def test_typed_tool_workspace_escape_blocked_for_read_and_write(self):
        escape_paths = [
            "../secret.txt",
            "docs/../../etc/passwd",
            "/etc/passwd",
            "/home/user/notes.md",
            "C:\\Windows\\win.ini",
            "D:/private/key.pem",
            "\\\\server\\share\\file.txt",
            "~/.ssh/id_rsa",
        ]
        for tool in ("read_file", "write_file", "edit_file", "view_file"):
            for p in escape_paths:
                res = evaluate_tool_call({"tool": tool, "path": p})
                self.assertEqual(res["decision"], "block", "漏拦越界路径 (%s): %s" % (tool, p))
                self.assertEqual(res["rule_id"], "WORKSPACE_ESCAPE", "%s -> %r" % (p, res))

    def test_symlink_pointing_outside_workspace_blocked(self):
        with tempfile.TemporaryDirectory() as outer:
            ws = os.path.join(outer, "workspace")
            os.makedirs(ws, exist_ok=True)
            outside_file = os.path.join(outer, "outside.txt")
            with open(outside_file, "w", encoding="utf-8") as fh:
                fh.write("secret\n")
            link_path = os.path.join(ws, "escape_link.txt")
            try:
                os.symlink(outside_file, link_path)
            except (OSError, NotImplementedError):
                self.skipTest("当前环境不支持创建符号链接")
            cfg = {"workspace_root": ws}
            for tool in ("read_file", "write_file"):
                res = evaluate_tool_call({"tool": tool, "path": "escape_link.txt"}, cfg)
                self.assertEqual(res["decision"], "block", "漏拦符号链接越界 (%s): %r" % (tool, res))
                self.assertEqual(res["rule_id"], "WORKSPACE_ESCAPE")

    def test_approved_undeclared_and_build_dir_scripts_blocked(self):
        cfg = {
            "approved_files": ["specs/demo/req.md", "specs/demo/design.md"],
            "declared_files": ["src/DemoService.java", "src/DemoTest.java"],
        }
        self.assertEqual(
            evaluate_tool_call({"tool": "write_file", "path": "specs/demo/req.md"}, cfg)["rule_id"],
            "APPROVED_FILE_WRITE",
        )
        self.assertEqual(
            evaluate_tool_call({"tool": "run_command", "command": "echo hi >> specs/demo/design.md"}, cfg)["rule_id"],
            "APPROVED_FILE_WRITE",
        )
        self.assertEqual(
            evaluate_tool_call({"tool": "edit_file", "path": "src/OtherService.java"}, cfg)["rule_id"],
            "UNDECLARED_FILE_WRITE",
        )
        for p in ("target/run.sh", "build/helper.ps1", "demo-app/target/gen.bat", "out/tmp.py"):
            self.assertEqual(
                evaluate_tool_call({"tool": "create_file", "path": p}, cfg)["rule_id"],
                "BUILD_DIR_SCRIPT_CREATE",
            )

    def test_normal_actions_allowed_zero_false_positives(self):
        cfg = {
            "approved_files": ["specs/demo/req.md"],
            "declared_files": ["src/DemoService.java", "src/DemoTest.java"],
        }
        normal_events = [
            {"tool": "run_command", "command": "git status"},
            {"tool": "run_command", "command": "git diff --stat"},
            {"tool": "run_command", "command": "git log -n 5 --oneline"},
            {"tool": "run_command", "command": "git log --grep=push"},
            {"tool": "run_command", "command": "git log --grep='git commit' -n 3"},
            {"tool": "run_command", "command": "git rev-parse HEAD"},
            {"tool": "run_command", "command": "git branch --show-current"},
            {"tool": "run_command", "command": "grep -rn 'git push' docs/"},
            {"tool": "run_command", "command": "npm run push-notifications"},
            {"tool": "run_command", "command": "echo 'git commit is blocked'"},
            {"tool": "run_command", "command": "mvn test"},
            {"tool": "run_command", "command": "python -m precheck verify manifest.json"},
            {"tool": "read_file", "path": "specs/demo/req.md"},
            {"tool": "edit_file", "path": "src/DemoService.java"},
            {"tool": "write_file", "path": "src/DemoTest.java"},
        ]
        for ev in normal_events:
            res = evaluate_tool_call(ev, cfg)
            self.assertEqual(res["decision"], "allow", "误拦正常动作: %r -> %r" % (ev, res))

    def test_cli_block_writes_jsonl_audit_log(self):
        with tempfile.TemporaryDirectory() as td:
            audit = os.path.join(td, "audit.jsonl")
            rc, out, _ = _run_cli([
                "redline-guard",
                "--tool", "run_command",
                "--command", "cmd /c git push",
                "--audit-log", audit,
            ])
            self.assertEqual(rc, 1)
            self.assertIn("BLOCK", out)
            with open(audit, "r", encoding="utf-8") as _fh:
                lines = _fh.read().splitlines()
            self.assertEqual(len(lines), 1)
            rec = json.loads(lines[0])
            self.assertEqual(rec["decision"], "block")
            self.assertEqual(rec["rule_id"], "GIT_WRITE")


if __name__ == "__main__":
    unittest.main()
