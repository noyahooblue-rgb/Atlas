"""路径注入与 Windows 路径（空格、反斜杠）安全防护测试。"""

import io
import json
import os
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout

from precheck.cli import main as cli_main


def _run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli_main(argv)
    return rc, out.getvalue(), err.getvalue()


class PathInjectionTests(unittest.TestCase):
    def test_whitelist_base_option_injection_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            decl = os.path.join(td, "declared.txt")
            with open(decl, "w", encoding="utf-8") as fh:
                fh.write("a.txt\n")
            evil_out = os.path.join(td, "pwned.txt")
            rc, _, err = _run_cli([
                "whitelist-check", td, "--declared", decl,
                "--base=--output=%s" % evil_out,
            ])
            self.assertEqual(rc, 2)
            self.assertFalse(os.path.exists(evil_out))
            self.assertIn("不能以 - 开头", err)

    def test_approve_verify_base_injection_and_traversal_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = os.path.join(td, "approvals.json")
            with open(ledger, "w", encoding="utf-8") as fh:
                json.dump({
                    "kind": "precheck-approvals",
                    "version": 1,
                    "approval_id": "D-301",
                    "approver": "技术负责人",
                    "approved_date": "2026-12-06",
                    "code_commit": "abcdef1234567",
                    "spec_commit": "abcdef1234567",
                    "strip_fenced": ["stage-approvals"],
                    "documents": [{"path": "../../etc/passwd", "body_sha256": "0" * 64, "size": 1}],
                    "ledger_sha256": "0" * 64,
                }, fh)
            rc, _, _ = _run_cli(["approve-verify", ledger, "--base=--output=evil"])
            self.assertEqual(rc, 2)
            rc2, out2, _ = _run_cli(["approve-verify", ledger, "--base", td])
            self.assertEqual(rc2, 1)
            self.assertIn("路径穿越", out2)

    def test_relay_unpack_blocks_zip_slip(self):
        with tempfile.TemporaryDirectory() as td:
            zpath = os.path.join(td, "evil.zip")
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("../escape.txt", "boom")
            rc, _, err = _run_cli(["relay", "unpack", zpath, "-o", os.path.join(td, "inbox")])
            self.assertEqual(rc, 2)
            self.assertIn("Zip Slip", err)


if __name__ == "__main__":
    unittest.main()
