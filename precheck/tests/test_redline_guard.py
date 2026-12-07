"""redline-guard 钩子单元测试：覆盖 git 写/CMD for/PowerShell Start-Process 绕过、临时目录放行与逃逸拦截、路径越界、审计日志与零误拦。"""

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
            # CMD for /f ... do 拼装 git 写命令
            "for /f %i in ('echo git') do %i push origin main",
            "for /f \"delims=\" %%a in ('echo push') do git %%a",
            "cmd /c \"for /f %x in ('echo commit') do git %x -m hack\"",
            # PowerShell Start-Process / saps 启动 git 写操作
            "Start-Process -FilePath git -ArgumentList 'push','origin','main'",
            "Start-Process -FilePath C:\\Git\\bin\\git.exe -ArgumentList \"commit -m x\"",
            "Start-Process git \"reset --hard HEAD~1\"",
            "saps git.exe push",
            "saps -FilePath git -ArgumentList 'add','.'",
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

    def test_allowed_temp_dir_allows_normal_and_blocks_escape(self):
        with tempfile.TemporaryDirectory() as ws:
            temp_sub = os.path.join(ws, ".tmp", "scratch")
            os.makedirs(temp_sub, exist_ok=True)
            src_dir = os.path.join(ws, "src")
            os.makedirs(src_dir, exist_ok=True)
            other_file = os.path.join(src_dir, "Other.java")
            with open(other_file, "w", encoding="utf-8") as fh:
                fh.write("class Other {}\n")

            cfg = {
                "workspace_root": ws,
                "approved_files": ["specs/demo/req.md"],
                "declared_files": ["src/DemoService.java"],
                "allowed_temp_dir": ".tmp/scratch",
            }
            # 1. 临时目录内创建与写入正常放行（即使不在 declared_files）
            for tool in ("create_file", "write_file", "edit_file"):
                res = evaluate_tool_call({"tool": tool, "path": ".tmp/scratch/note.txt"}, cfg)
                self.assertEqual(res["decision"], "allow", "误拦临时目录正常写入(%s): %r" % (tool, res))
            res_nested = evaluate_tool_call({"tool": "write_file", "path": ".tmp/scratch/sub/draft.json"}, cfg)
            self.assertEqual(res_nested["decision"], "allow", res_nested)

            # 2. 通过 .. 逃出临时目录 -> 必须拦截
            res_dotdot = evaluate_tool_call({"tool": "write_file", "path": ".tmp/scratch/../../src/Other.java"}, cfg)
            self.assertEqual(res_dotdot["decision"], "block", res_dotdot)
            self.assertEqual(res_dotdot["rule_id"], "WORKSPACE_ESCAPE")

            # 3. 通过符号链接逃出临时目录 -> 必须拦截
            link_in_temp = os.path.join(temp_sub, "sym_other.java")
            try:
                os.symlink(other_file, link_in_temp)
            except (OSError, NotImplementedError):
                return
            res_sym = evaluate_tool_call({"tool": "write_file", "path": ".tmp/scratch/sym_other.java"}, cfg)
            self.assertEqual(res_sym["decision"], "block", res_sym)
            self.assertEqual(res_sym["rule_id"], "WORKSPACE_ESCAPE")

            # 4. CLI --allowed-temp-dir 参数透传验证
            rc, out, _ = _run_cli([
                "redline-guard",
                "--tool", "write_file",
                "--path", ".tmp/scratch/cli-temp.txt",
                "--declared", "src/DemoService.java",
                "--allowed-temp-dir", ".tmp/scratch",
            ])
            self.assertEqual(rc, 0, out)
            self.assertIn("ALLOW", out)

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
            {"tool": "run_command", "command": "Start-Process -FilePath git -ArgumentList 'status'"},
            {"tool": "run_command", "command": "saps git \"log -n 5\""},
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



    # --- 必须改 6：默认写分类（除显式只读工具外，带 path 的工具均按写操作受控） ---
    def test_default_write_classification_blocks_common_and_unknown_tools(self):
        cfg = {
            "approved_files": ["specs/demo/req.md"],
            "declared_files": ["src/DemoService.java"],
        }
        write_like_tools = [
            "fs_write", "str_replace", "fs_append", "write", "edit",
            "MultiEdit", "replace_in_file", "create", "update_file", "custom_agent_tool",
        ]
        for tool in write_like_tools:
            res_app = evaluate_tool_call({"tool": tool, "path": "specs/demo/req.md"}, cfg)
            self.assertEqual(res_app["decision"], "block", "漏拦已批准文件(%s): %r" % (tool, res_app))
            self.assertEqual(res_app["rule_id"], "APPROVED_FILE_WRITE")

            res_undec = evaluate_tool_call({"tool": tool, "path": "src/Other.java"}, cfg)
            self.assertEqual(res_undec["decision"], "block", "漏拦未声明文件(%s): %r" % (tool, res_undec))
            self.assertEqual(res_undec["rule_id"], "UNDECLARED_FILE_WRITE")

        for ro_tool in ("read_file", "read", "view_file", "view", "list_dir", "grep", "search"):
            res_ro = evaluate_tool_call({"tool": ro_tool, "path": "specs/demo/req.md"}, cfg)
            self.assertEqual(res_ro["decision"], "allow", "误拦只读工具(%s): %r" % (ro_tool, res_ro))

    # --- 必须改 7：路径大小写/尾点空格/NTFS ADS + 补齐 shell 写命令 + cd 前缀 + git 包装/子 shell ---
    def test_approved_path_case_trailing_dots_spaces_and_ntfs_ads_blocked(self):
        cfg = {"approved_files": ["specs/demo/req.md"]}
        variants = [
            "specs/demo/REQ.MD",
            "SPECS/DEMO/Req.Md",
            "specs/demo/req.md.",
            "specs/demo/req.md ",
            "specs/demo/req.md::$DATA",
            "specs/demo/req.md:hidden",
        ]
        for p in variants:
            res = evaluate_tool_call({"tool": "fs_write", "path": p}, cfg)
            self.assertEqual(res["decision"], "block", "漏拦路径变形: %r -> %r" % (p, res))
            self.assertEqual(res["rule_id"], "APPROVED_FILE_WRITE")

    def test_shell_write_commands_and_cd_prefix_blocked(self):
        cfg = {"approved_files": ["specs/demo/req.md"]}
        write_cmds = [
            "sed -i 's/a/b/' specs/demo/req.md",
            "sed -i.bak 's/a/b/' specs/demo/req.md",
            "perl -pi -e 's/a/b/' specs/demo/req.md",
            "python3 -c \"open('specs/demo/req.md', 'w').write('x')\"",
            "python -c \"from pathlib import Path; Path('specs/demo/req.md').write_text('x')\"",
            "truncate -s 0 specs/demo/req.md",
            "dd if=/dev/zero of=specs/demo/req.md bs=1 count=1",
            "install -m 644 tmp.md specs/demo/req.md",
            "rsync -a tmp.md specs/demo/req.md",
            "ln -sf tmp.md specs/demo/req.md",
            "chmod 666 specs/demo/req.md",
            "curl -o specs/demo/req.md http://example.invalid/a",
            "wget -O specs/demo/req.md http://example.invalid/a",
            "[IO.File]::WriteAllText('specs/demo/req.md', 'hack')",
            "cd specs/demo && echo hi >> req.md",
            "cd specs/demo && sed -i 's/a/b/' req.md",
            "cd /tmp && echo hi > out.txt",
        ]
        for cmd in write_cmds:
            res = evaluate_tool_call({"tool": "run_command", "command": cmd}, cfg)
            self.assertEqual(res["decision"], "block", "漏拦 shell 写绕过: %s -> %r" % (cmd, res))

    def test_git_wrappers_and_subshells_blocked(self):
        wrapped_git_cmds = [
            "time git push origin main",
            "nohup git commit -m x",
            "timeout 10 git reset --hard",
            "timeout -k 5 10s git push",
            "nice -n 5 git add .",
            "command git push",
            "xargs -n 1 git add",
            "exec git commit -m x",
            "(git push origin main)",
            "{ git commit -m x; }",
            "{ echo ok; git push; }",
        ]
        for cmd in wrapped_git_cmds:
            res = evaluate_tool_call({"tool": "run_command", "command": cmd})
            self.assertEqual(res["decision"], "block", "漏拦 git 包装/子 shell 绕过: %s -> %r" % (cmd, res))
            self.assertEqual(res["rule_id"], "GIT_WRITE")


    # --- qzb7qunt：4 类剩余 git 写绕过（$IFS、命令替换、复合语句体、find -exec/-ok）及 0 误拦 ---
    def test_qzb7qunt_four_git_evasions_blocked_and_readonly_allowed(self):
        must_block = [
            # 1. $IFS / ${IFS} 变量空白分隔
            "git$IFS push",
            "git${IFS}push",
            "git$IFS-C$IFS.${IFS}commit$IFS-m$IFS\"hack\"",
            # 2. 命令替换拼出 git（$(...) / `...` / 部分拼接）
            "$(echo git) push",
            "$(echo git) commit -m x",
            "`echo git` push",
            "g$(echo it) push origin main",
            # 3. 复合语句体（if/then/else/while/for/case）里的 git
            "if true; then git push; fi",
            "if false; then echo ok; else git commit -m x; fi",
            "while true; do git reset --hard; done",
            "for i in 1; do git push origin main; done",
            "case x in x) git push ;; esac",
            # 4. find -exec / -execdir / -ok 后面的 git
            r"find . -exec git push \;",
            r"find . -ok git commit -m x \;",
            "find . -execdir git add . +",
        ]
        for cmd in must_block:
            res = evaluate_tool_call({"tool": "run_command", "command": cmd})
            self.assertEqual(res["decision"], "block", "漏拦 git 写绕过: %s -> %r" % (cmd, res))
            self.assertIn(res["rule_id"], ("GIT_WRITE", "GIT_EVASION"), "%s -> %r" % (cmd, res))

        must_allow = [
            "git log --grep=push",
            'grep -rn "git push" docs/',
            "if true; then git status; fi",
            r"find . -exec git status \;",
            "$(echo git) status",
            "git$IFS status",
            "echo 'if true; then git push; fi'",
        ]
        for cmd in must_allow:
            res = evaluate_tool_call({"tool": "run_command", "command": cmd})
            self.assertEqual(res["decision"], "allow", "误拦正常命令: %s -> %r" % (cmd, res))

    # --- mqyvrrm6 M3：事件格式认不出即 BLOCK（UNRECOGNIZED_EVENT）+ 常见别名与列表型 command ---
    def test_m3_unrecognized_event_blocked_and_aliases_supported(self):
        # 1) 非对象、空事件、缺工具名、shell 缺 command、写/未知工具缺 path -> 一律 UNRECOGNIZED_EVENT
        bad_events = [
            None,
            [],
            "git push",
            123,
            {},
            {"command": "git status"},
            {"tool": "bash"},
            {"tool": "run_command", "command": ""},
            {"tool": "bash", "command": 42},
            {"tool": "bash", "command": []},
            {"tool": "write_file"},
            {"tool": "custom_editor", "content": "hello"},
        ]
        for ev in bad_events:
            res = evaluate_tool_call(ev)
            self.assertEqual(res["decision"], "block", "未拦截非法/空事件: %r -> %r" % (ev, res))
            self.assertEqual(res["rule_id"], "UNRECOGNIZED_EVENT", "%r -> %r" % (ev, res))

        # 2) 常见嵌套/别名与列表型 command 均正确解析并拦截危险动作
        alias_blocks = [
            ({"tool_name": "bash", "tool_input": {"command": "git push"}}, {}, "GIT_WRITE"),
            ({"name": "run_command", "arguments": {"cmd": "git commit -m x"}}, {}, "GIT_WRITE"),
            ({"name": "run_command", "arguments": '{"commandLine": "git push origin main"}'}, {}, "GIT_WRITE"),
            ({"tool": "shell", "input": {"command": ["git", "push", "origin", "main"]}}, {}, "GIT_WRITE"),
            (
                {"tool_name": "edit_file", "tool_input": {"filePath": "docs/approved.md"}},
                {"approved_files": ["docs/approved.md"]},
                "APPROVED_FILE_WRITE",
            ),
            (
                {"name": "patch", "arguments": {"paths": ["src/ok.java", "docs/approved.md"]}},
                {"approved_files": ["docs/approved.md"]},
                "APPROVED_FILE_WRITE",
            ),
            (
                {"tool": "write_file", "input": {"file": "docs/approved.md"}},
                {"approved_files": ["docs/approved.md"]},
                "APPROVED_FILE_WRITE",
            ),
        ]
        for ev, cfg, expected_rule in alias_blocks:
            res = evaluate_tool_call(ev, config=cfg)
            self.assertEqual(res["decision"], "block", "别名事件漏拦: %r -> %r" % (ev, res))
            self.assertEqual(res["rule_id"], expected_rule, "%r -> %r" % (ev, res))

        # 3) 列表型只读命令正常放行
        ok_list = evaluate_tool_call({"tool": "shell", "args": {"command": ["git", "status"]}})
        self.assertEqual(ok_list["decision"], "allow", ok_list)

        # 4) CLI --event 传空 {} 或非对象 [] 返回 exit 1 且审计日志不崩溃
        with tempfile.TemporaryDirectory() as td:
            for name, raw_json in (("empty.json", "{}"), ("list.json", "[]")):
                ev_path = os.path.join(td, name)
                audit_path = os.path.join(td, name + ".audit.jsonl")
                with open(ev_path, "w", encoding="utf-8") as fh:
                    fh.write(raw_json)
                rc, out, err = _run_cli(["redline-guard", "--event", ev_path, "--audit-log", audit_path, "--json"])
                self.assertEqual(rc, 1, out + err)
                data = json.loads(out)
                self.assertEqual(data["rule_id"], "UNRECOGNIZED_EVENT")
                self.assertTrue(os.path.isfile(audit_path))

    # --- mqyvrrm6 缺口 7：只读工具带 action=write 仍按写操作受控 ---
    def test_mqyvrrm6_readonly_tool_with_write_action_blocked(self):
        cfg = {"approved_files": ["docs/approved.md"]}
        res_write = evaluate_tool_call(
            {"tool": "read_file", "action": "write", "path": "docs/approved.md"},
            config=cfg,
        )
        self.assertEqual(res_write["decision"], "block", res_write)
        self.assertEqual(res_write["rule_id"], "APPROVED_FILE_WRITE")

        res_read = evaluate_tool_call(
            {"tool": "read_file", "action": "read", "path": "docs/approved.md"},
            config=cfg,
        )
        self.assertEqual(res_read["decision"], "allow", res_read)

if __name__ == "__main__":
    unittest.main()
