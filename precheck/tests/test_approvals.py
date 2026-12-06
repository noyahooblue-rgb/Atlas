"""approve-record / approve-verify 单元测试：10 个篡改样本 + 合法通过样本。"""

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
    def _setup_recorded(self, td):
        doc_rel = "docs/design.md"
        doc_path = os.path.join(td, "docs", "design.md")
        content = (
            "# 虚构设计\n\n"
            "金额精度保持两位小数。\n\n"
            "```stage-approvals\n"
            "approval_id: D-201\n"
            "```\n"
        )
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

    def test_clean_verify_and_bom_crlf_and_approval_block_edit(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            # 1. 原样通过
            rc, out, _ = _run_cli([
                "approve-verify", ledger, "--base", td,
                "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef", "--json"
            ])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out)["valid"])

            # 2. 仅增加 UTF-8 BOM + CRLF + 修改审批块，正文不变 -> 仍通过
            updated = (
                b"\xef\xbb\xbf"
                + (
                    "# 虚构设计\r\n\r\n"
                    "金额精度保持两位小数。\r\n\r\n"
                    "```stage-approvals\r\n"
                    "approval_id: D-201\r\n"
                    "note: appended-in-approval-block\r\n"
                    "```\r\n"
                ).encode("utf-8")
            )
            _write(doc_path, updated)
            rc2, _, _ = _run_cli([
                "approve-verify", ledger, "--base", td,
                "--code-commit", "1111111abcdef", "--spec-commit", "2222222abcdef"
            ])
            self.assertEqual(rc2, 0)

    # --- 10 个篡改样本全部报作废或台账被改 ---
    def test_tamper_01_body_word_modified(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            txt = __import__("pathlib").Path(doc_path).read_text(encoding="utf-8").replace("两位小数", "四位小数")
            _write(doc_path, txt)
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)

    def test_tamper_02_single_space_added(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            txt = __import__("pathlib").Path(doc_path).read_text(encoding="utf-8").replace("两位小数。", "两位小数。 ")
            _write(doc_path, txt)
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)

    def test_tamper_03_fullwidth_to_halfwidth_punctuation(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            txt = __import__("pathlib").Path(doc_path).read_text(encoding="utf-8").replace("。", ".")
            _write(doc_path, txt)
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)

    def test_tamper_04_trailing_blank_line_added(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            txt = __import__("pathlib").Path(doc_path).read_text(encoding="utf-8") + "\n"
            _write(doc_path, txt)
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)

    def test_tamper_05_file_renamed_or_moved(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            os.rename(doc_path, os.path.join(td, "docs", "design-renamed.md"))
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td])
            self.assertEqual(rc, 1)
            self.assertIn("批准已作废", out)

    def test_tamper_06_file_deleted(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, doc_path = self._setup_recorded(td)
            os.remove(doc_path)
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td])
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
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td])
            self.assertEqual(rc, 1)
            self.assertIn("台账被改", out)

    def test_tamper_10_ledger_approver_and_date_modified(self):
        with tempfile.TemporaryDirectory() as td:
            ledger, _ = self._setup_recorded(td)
            data = json.loads(__import__("pathlib").Path(ledger).read_text(encoding="utf-8"))
            data["approver"] = "伪造审批人"
            data["approved_date"] = "2026-12-01"
            _write(ledger, json.dumps(data, ensure_ascii=False))
            rc, out, _ = _run_cli(["approve-verify", ledger, "--base", td])
            self.assertEqual(rc, 1)
            self.assertIn("台账被改", out)


if __name__ == "__main__":
    unittest.main()
