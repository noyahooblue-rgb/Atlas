"""approve-record / approve-verify 单元测试：正文篡改、台账篡改、审批块交叉核对与合法通过样本。"""

import io
import json
import os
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
    mode = "wb" if isinstance(content, bytes) else "w"
    kwargs = {} if isinstance(content, bytes) else {"encoding": "utf-8", "newline": "\n"}
    with open(path, mode, **kwargs) as fh:
        fh.write(content)


class ApprovalsTests(unittest.TestCase):
    def _setup_recorded(self, td, include_block=True):
        doc_rel = "docs/design.md"
        doc_path = os.path.join(td, "docs", "design.md")
        body = "# 虚构设计\n\n金额精度保持两位小数。\n"
        if include_block:
            content = (
                body
                + "\n```stage-approvals\n"
                + "approval_id: D-201\n"
                + "approver: 技术负责人\n"
                + "approved_date: 2026-12-06\n"
                + "scope: docs/design.md\n"
                + "```\n"
            )
        else:
            content = body
        _write(doc_path, content)
        ledger = os.path.join(td, "approvals.json")
        rc, _, err = _run_cli([
            "approve-record", ledger,
            "--doc", doc_rel,
            "--approval-id", "D-201",
            "--approver", "技术负责人",
            "--date", "2026-12-06",
            "--code-commit", "1111111abcdef",
            "--spec-commit", "2222222abcdef",
            "--base", td,
        ])
        self.assertEqual(rc, 0, err)
        return ledger, doc_path

    def test_clean_verify_and_bom_crlf_only_pass(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            # 1. 原样通过
            rc, out, _ = _run_cli([
                "approve-verify", ledger, "--base", td,
                "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef", "--json"
            ])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out)["valid"])

            # 2. 仅增加 UTF-8 BOM + CRLF，正文与审批块内容均不变 -> 仍通过
            updated = (
                b"\xef\xbb\xbf"
                + (
                    "# 虚构设计\r\n\r\n"
                    "金额精度保持两位小数。\r\n\r\n"
                    "```stage-approvals\r\n"
                    "approval_id: D-201\r\n"
                    "approver: 技术负责人\r\n"
                    "approved_date: 2026-12-06\r\n"
                    "scope: docs/design.md\r\n"
                    "```\r\n"
                ).encode("utf-8")
            )
            _write(doc_path, updated)
            rc2, out2, _ = _run_cli([
                "approve-verify", ledger, "--base", td,
                "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef"
            ])
            self.assertEqual(rc2, 0, out2)

    # --- 10 个正文/提交/台账篡改样本 ---
    def test_tamper_01_body_word_modified(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            txt = __import__("pathlib").Path(doc_path).read_text(encoding="utf-8").replace("两位小数", "四位小数")
            _write(doc_path, txt)
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td, "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef"])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)

    def test_tamper_02_single_space_added(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            txt = __import__("pathlib").Path(doc_path).read_text(encoding="utf-8").replace("两位小数。", "两位小数。 ")
            _write(doc_path, txt)
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td, "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef"])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)

    def test_tamper_03_fullwidth_to_halfwidth_punctuation(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            txt = __import__("pathlib").Path(doc_path).read_text(encoding="utf-8").replace("。", ".")
            _write(doc_path, txt)
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td, "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef"])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)

    def test_tamper_04_trailing_blank_line_added(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            txt = __import__("pathlib").Path(doc_path).read_text(encoding="utf-8") + "\n"
            _write(doc_path, txt)
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td, "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef"])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)

    def test_tamper_05_file_renamed_or_moved(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            os.rename(doc_path, os.path.join(td, "docs", "design-renamed.md"))
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td, "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef"])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)

    def test_tamper_06_file_deleted(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            os.remove(doc_path)
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td, "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef"])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)

    def test_tamper_07_code_commit_changed(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, _ = self._setup_recorded(td)
            rc, out, _ = _run_cli([
                "approve-verify", ledger, "--base", td,
                "--code-commit", "9999999abcdef", "--spec-commit", "2222222abcdef"
            ])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)

    def test_tamper_08_spec_commit_changed(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, _ = self._setup_recorded(td)
            rc, out, _ = _run_cli([
                "approve-verify", ledger, "--base", td,
                "--code-commit", "1111111abcdef", "--spec-commit", "8888888abcdef"
            ])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)

    def test_tamper_09_ledger_approval_id_modified(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, _ = self._setup_recorded(td)
            data = json.loads(__import__("pathlib").Path(ledger).read_text(encoding="utf-8"))
            data["approval_id"] = "D-999"
            _write(ledger, json.dumps(data, ensure_ascii=False))
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td, "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef"])
            self.assertEqual(rc, 1)
            self.assertIn("台账被改", out)

    def test_tamper_10_ledger_approver_and_date_modified(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, _ = self._setup_recorded(td)
            data = json.loads(__import__("pathlib").Path(ledger).read_text(encoding="utf-8"))
            data["approver"] = "伪造审批人"
            data["approved_date"] = "2026-12-01"
            _write(ledger, json.dumps(data, ensure_ascii=False))
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td, "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef"])
            self.assertEqual(rc, 1)
            self.assertIn("台账被改", out)

    # --- 审批块交叉核对篡改样本（修改范围/批准人/日期/批准号、整块删除、从无到有新增） ---
    def test_tamper_11_approval_block_scope_modified(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            txt = __import__("pathlib").Path(doc_path).read_text(encoding="utf-8").replace(
                "scope: docs/design.md", "scope: docs/design.md, src/all.java"
            )
            _write(doc_path, txt)
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td, "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef"])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)
            self.assertIn("审批块被改", out)

    def test_tamper_12_approval_block_approver_1char_modified(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            txt = __import__("pathlib").Path(doc_path).read_text(encoding="utf-8").replace(
                "approver: 技术负责人", "approver: 技术负责B"
            )
            _write(doc_path, txt)
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td, "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef"])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)
            self.assertIn("审批块被改", out)

    def test_tamper_13_approval_block_date_modified(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            txt = __import__("pathlib").Path(doc_path).read_text(encoding="utf-8").replace(
                "approved_date: 2026-12-06", "approved_date: 2026-12-07"
            )
            _write(doc_path, txt)
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td, "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef"])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)
            self.assertIn("审批块被改", out)

    def test_tamper_14_approval_block_id_modified(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            txt = __import__("pathlib").Path(doc_path).read_text(encoding="utf-8").replace(
                "approval_id: D-201", "approval_id: D-202"
            )
            _write(doc_path, txt)
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td, "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef"])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)
            self.assertIn("审批块被改", out)

    def test_tamper_15_approval_block_deleted(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            _write(doc_path, "# 虚构设计\n\n金额精度保持两位小数。\n\n")
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td, "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef"])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)
            self.assertIn("审批块被改", out)

    def test_tamper_16_approval_block_added_from_none(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td, include_block=False)
            txt = __import__("pathlib").Path(doc_path).read_text(encoding="utf-8") + (
                "```stage-approvals\n"
                "approval_id: D-999\n"
                "```\n"
            )
            _write(doc_path, txt)
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td, "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef"])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)
            self.assertIn("审批块被改", out)



    # --- 必须改 4：单一围栏解析器差分测试（4 空格缩进闭合围栏、其他代码块内嵌套） ---
    def test_single_parser_differential_4space_closing_fence_and_nested_fence(self):
        with tempfile.TemporaryDirectory() as td:
            doc_rel = "docs/diff_fence.md"
            doc_path = os.path.join(td, "docs", "diff_fence.md")
            content = (
                "# 正文\n\n"
                "````markdown\n"
                "```stage-approvals\n"
                "not_a_real_block: true\n"
                "```\n"
                "````\n\n"
                "```stage-approvals\n"
                "approval_id: D-301\n"
                "    ```\n"
                "approver: 技术负责人\n"
                "```\n"
            )
            _write(doc_path, content)
            ledger = os.path.join(td, "approvals.json")
            rc, _, err = _run_cli([
                "approve-record", ledger,
                "--doc", doc_rel,
                "--approval-id", "D-301",
                "--approver", "技术负责人",
                "--date", "2026-12-06",
                "--code-commit", "1111111abcdef",
                "--spec-commit", "2222222abcdef",
                "--base", td,
            ])
            self.assertEqual(rc, 0, err)

            # 修改 4 空格缩进伪闭合围栏之后、真正闭合围栏之前的审批块内容 -> 必须报审批块被改（而非正文/审批块解析器口径分裂）
            modified = content.replace("approver: 技术负责人", "approver: 篡改者")
            _write(doc_path, modified)
            rc2, out2, _ = _run_cli([
                "approve-verify", ledger, "--base", td,
                "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef",
            ])
            self.assertEqual(rc2, 1)
            self.assertIn("批准已作废", out2)
            self.assertIn("审批块被改", out2)

    # --- 必须改 5：approve-verify 提交号真绑定（不可缺省、不可空串、不可短前缀绕过） ---
    def test_commit_binding_required_and_min_7char_prefix_enforced(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, _ = self._setup_recorded(td)

            # 1. 缺省 --code-commit / --spec-commit -> 非零退出 + 未核对提交绑定
            rc1, out1, _ = _run_cli(["approve-verify", ledger, "--base", td])
            self.assertEqual(rc1, 1)
            self.assertIn("未核对提交绑定", out1)

            # 2. 空串 -> 非零退出 + 未核对提交绑定
            rc2, out2, _ = _run_cli([
                "approve-verify", ledger, "--base", td,
                "--code-commit", "", "--spec-commit", "",
            ])
            self.assertEqual(rc2, 1)
            self.assertIn("未核对提交绑定", out2)

            # 3. 1 位 / 6 位短前缀 -> 非零退出 + 未核对提交绑定
            for short_sha in ("1", "111111"):
                rc3, out3, _ = _run_cli([
                    "approve-verify", ledger, "--base", td,
                    "--code-commit", short_sha, "--spec-commit", "2222222abcdef",
                ])
                self.assertEqual(rc3, 1, "短前缀 %s 不得通过" % short_sha)
                self.assertIn("未核对提交绑定", out3)

            # 4. 合法 7 位前缀 -> 通过
            rc4, out4, _ = _run_cli([
                "approve-verify", ledger, "--base", td,
                "--code-commit", "1111111", "--spec-commit", "2222222",
            ])
            self.assertEqual(rc4, 0, out4)

if __name__ == "__main__":
    unittest.main()
