"""gate-lint 单元测试：5 个坏样本（对应 5 次历史拦截）+ 6 个干净样本 + 映射与无参报错。"""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from precheck.cli import main as cli_main
from precheck.gate_lint import compute_body_sha256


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


def _make_clean_spec(root, stage="delivery", with_crlf_bom=False):
    req_body = (
        "---\n"
        "status: approved\n"
        "version: 1.0\n"
        "submitted_version: 1.0\n"
        "---\n"
        "# 虚构需求说明\n\n"
        "AC-01 校验必填字段。\n\n"
        "```stage-approvals\n"
        "approval_id: D-101\n"
        "```\n"
    )
    design_body = (
        "---\n"
        "status: approved\n"
        "version: 1.2\n"
        "submitted_version: 1.2\n"
        "test_plan_version: 1.1\n"
        "---\n"
        "# 虚构设计方案\n\n"
        "AC-01 对应 DemoService。\n"
        "AC-02 对应 DemoMapper。\n"
    )
    test_body = (
        "---\n"
        "status: approved\n"
        "version: 1.1\n"
        "submitted_version: 1.1\n"
        "design_version: 1.2\n"
        "acceptance_ids: [AC-01, AC-02]\n"
        "---\n"
        "# 虚构测试方案\n\n"
        "- AC-01: 正常路径\n"
        "- AC-02: 异常路径\n"
    )
    req_raw = req_body.encode("utf-8")
    if with_crlf_bom:
        req_raw = b"\xef\xbb\xbf" + req_raw.replace(b"\n", b"\r\n")
    _write(os.path.join(root, "req.md"), req_raw)
    _write(os.path.join(root, "design.md"), design_body)
    _write(os.path.join(root, "test.md"), test_body)

    ledger = {
        "kind": "precheck-approvals",
        "version": 1,
        "documents": [
            {"path": "req.md", "submitted_version": "1.0", "body_sha256": compute_body_sha256(req_body.encode("utf-8"))},
            {"path": "design.md", "submitted_version": "1.2", "body_sha256": compute_body_sha256(design_body.encode("utf-8"))},
            {"path": "test.md", "submitted_version": "1.1", "body_sha256": compute_body_sha256(test_body.encode("utf-8"))},
        ],
    }
    _write(os.path.join(root, "approvals.json"), json.dumps(ledger, ensure_ascii=False, indent=2))

    if stage in ("build", "delivery"):
        _write(os.path.join(root, "reports/run-02.xml"), "<testsuite tests='2' failures='0' errors='0' skipped='0'/>\n")
        receipt = {
            "status": "passed",
            "code_commit": "abcdef1234567",
            "acceptance_mapping": {"AC-01": "DemoTest#testOk", "AC-02": "DemoTest#testErr"},
            "report_path": "reports/run-02.xml",
            "previous_reports": ["reports/run-01.xml"],
            "is_new_report": True,
            "evidence": ["reports/run-02.xml"],
        }
        _write(os.path.join(root, "receipt.json"), json.dumps(receipt, ensure_ascii=False, indent=2))

    if stage == "delivery":
        delivery = {
            "test_stage_completed": True,
            "evidence": ["reports/run-02.xml"],
        }
        _write(os.path.join(root, "delivery.json"), json.dumps(delivery, ensure_ascii=False, indent=2))


class GateLintTests(unittest.TestCase):
    def test_r6_no_args_rejected_exit_2(self):
        with tempfile.TemporaryDirectory() as td:
            _make_clean_spec(td)
            rc, _, err = _run_cli(["gate-lint", td])
            self.assertEqual(rc, 2)
            self.assertIn("R6_EXPLICIT_SCOPE", err)

    # --- 5 个坏样本（对应 5 次历史拦截） ---
    def test_bad_sample_1_stale_frontmatter_version(self):
        with tempfile.TemporaryDirectory() as td:
            _make_clean_spec(td, stage="analyze")
            p = os.path.join(td, "req.md")
            txt = __import__("pathlib").Path(p).read_text(encoding="utf-8").replace("\nversion: 1.0", "\nversion: 0.9")
            _write(p, txt)
            rc, out, _ = _run_cli(["gate-lint", td, "--stage", "analyze", "--json"])
            self.assertEqual(rc, 1)
            data = json.loads(out)
            self.assertTrue(any(f["rule_id"] == "R1_FRONTMATTER_VERSION" for f in data["findings"]))

    def test_bad_sample_2_body_hash_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            _make_clean_spec(td, stage="analyze")
            p = os.path.join(td, "req.md")
            txt = __import__("pathlib").Path(p).read_text(encoding="utf-8").replace("校验必填字段", "悄悄改了正文")
            _write(p, txt)
            rc, out, _ = _run_cli(["gate-lint", td, "--stage", "analyze", "--json"])
            self.assertEqual(rc, 1)
            data = json.loads(out)
            self.assertTrue(any(f["rule_id"] == "R2_BODY_HASH" for f in data["findings"]))

    def test_bad_sample_3_test_bumped_without_design_bump(self):
        with tempfile.TemporaryDirectory() as td:
            _make_clean_spec(td, stage="design")
            p = os.path.join(td, "test.md")
            txt = __import__("pathlib").Path(p).read_text(encoding="utf-8").replace("version: 1.1", "version: 1.2").replace("submitted_version: 1.1", "submitted_version: 1.2")
            _write(p, txt)
            rc, out, _ = _run_cli(["gate-lint", td, "--stage", "design", "--json"])
            self.assertEqual(rc, 1)
            data = json.loads(out)
            self.assertTrue(any(f["rule_id"] == "R3_TEST_DESIGN_SYNC" for f in data["findings"]))

    def test_bad_sample_4_receipt_backslash_and_reused_report(self):
        with tempfile.TemporaryDirectory() as td:
            _make_clean_spec(td, stage="build")
            rp = os.path.join(td, "receipt.json")
            data = json.loads(__import__("pathlib").Path(rp).read_text(encoding="utf-8"))
            data["report_path"] = "reports\\run-01.xml"
            data["previous_reports"] = ["reports\\run-01.xml"]
            del data["acceptance_mapping"]["AC-02"]
            _write(rp, json.dumps(data, ensure_ascii=False))
            rc, out, _ = _run_cli(["gate-lint", td, "--stage", "build", "--json"])
            self.assertEqual(rc, 1)
            res = json.loads(out)
            r4 = [f for f in res["findings"] if f["rule_id"] == "R4_RECEIPT_CONTRACT"]
            self.assertGreaterEqual(len(r4), 2)

    def test_bad_sample_5_delivery_without_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            _make_clean_spec(td, stage="delivery")
            _write(os.path.join(td, "delivery.json"), json.dumps({"test_stage_completed": False, "evidence": []}))
            rc, out, _ = _run_cli(["gate-lint", td, "--stage", "delivery", "--json"])
            self.assertEqual(rc, 1)
            res = json.loads(out)
            self.assertTrue(any(f["rule_id"] == "R5_DELIVERY_PREREQ" for f in res["findings"]))

    # --- 6 个干净样本（0 误报） ---
    def test_clean_sample_1_analyze_stage(self):
        with tempfile.TemporaryDirectory() as td:
            _make_clean_spec(td, stage="analyze")
            rc, out, _ = _run_cli(["gate-lint", td, "--stage", "analyze", "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["finding_count"], 0)

    def test_clean_sample_2_design_stage(self):
        with tempfile.TemporaryDirectory() as td:
            _make_clean_spec(td, stage="design")
            rc, _, _ = _run_cli(["gate-lint", td, "--stage", "design"])
            self.assertEqual(rc, 0)

    def test_clean_sample_3_build_stage(self):
        with tempfile.TemporaryDirectory() as td:
            _make_clean_spec(td, stage="build")
            rc, _, _ = _run_cli(["gate-lint", td, "--stage", "build"])
            self.assertEqual(rc, 0)

    def test_clean_sample_4_delivery_stage(self):
        with tempfile.TemporaryDirectory() as td:
            _make_clean_spec(td, stage="delivery")
            rc, _, _ = _run_cli(["gate-lint", td, "--stage", "delivery"])
            self.assertEqual(rc, 0)

    def test_clean_sample_5_bom_and_crlf_normalized(self):
        with tempfile.TemporaryDirectory() as td:
            _make_clean_spec(td, stage="analyze", with_crlf_bom=True)
            rc, _, _ = _run_cli(["gate-lint", td, "--stage", "analyze"])
            self.assertEqual(rc, 0)

    def test_clean_sample_6_custom_stage_map_and_explicit_rules(self):
        with tempfile.TemporaryDirectory() as td:
            _make_clean_spec(td, stage="delivery")
            smap = os.path.join(td, "custom_map.json")
            _write(smap, json.dumps({
                "stage_aliases": {"corp-stage-4": "final-gate"},
                "stage_rules": {"final-gate": ["R1_FRONTMATTER_VERSION", "R5_DELIVERY_PREREQ"]},
            }))
            rc, out, _ = _run_cli(["gate-lint", td, "--stage", "corp-stage-4", "--stage-map", smap, "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["stage"], "final-gate")


if __name__ == "__main__":
    unittest.main()
