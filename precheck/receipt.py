"""receipt-check：测试回执与验收映射核对（纯只读）。

校验：
- 回执绑定有效 code_commit（若传 --code-commit 则须一致）；
- 测试方案中全部 AC-xx 验收编号均在回执 acceptance_mapping 中有映射；
- 所有报告路径使用正斜杠 / 且不得复用历史报告路径；
- failures == 0、errors == 0，且验收映射用例 skipped == 0（历史遗留跳过单列不阻塞）。
"""

import json
import os
import re

from .approvals import COMMIT_SHA_RE
from .errors import PrecheckError
from .gate_lint import _safe_write_new_file, parse_frontmatter
from .util import to_posix


def _extract_ids_from_plan(plan_path):
    try:
        with open(plan_path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        raise PrecheckError("无法读取测试方案 %s：%s" % (plan_path, exc))
    ids = set()
    fm = parse_frontmatter(text)
    if isinstance(fm.get("acceptance_ids"), list):
        for item in fm["acceptance_ids"]:
            if item:
                ids.add(str(item).strip())
    for m in re.finditer(r"\bAC-\d{2,}\b", text):
        ids.add(m.group(0))
    return sorted(ids)


def run_receipt_check(receipt_path, test_plan_path, expected_commit,
                      output_path, as_json, out_fn):
    try:
        with open(receipt_path, "r", encoding="utf-8") as fh:
            receipt = json.load(fh)
    except (OSError, ValueError) as exc:
        raise PrecheckError("无法读取回执文件 %s：%s" % (receipt_path, exc))
    if not isinstance(receipt, dict):
        raise PrecheckError("回执文件必须为 JSON 对象：%s" % receipt_path)

    reasons = []
    rec_commit = str(receipt.get("code_commit", "")).strip()
    if not COMMIT_SHA_RE.match(rec_commit):
        reasons.append("回执缺少有效的 code_commit（Git 提交号）")
    elif expected_commit:
        exp = expected_commit.strip().lower()
        got = rec_commit.lower()
        if not (got == exp or got.startswith(exp) or exp.startswith(got)):
            reasons.append("回执绑定的 code_commit (%s) 与期望 (%s) 不一致" % (got[:12], exp[:12]))

    expected_ids = _extract_ids_from_plan(test_plan_path)
    mapping = receipt.get("acceptance_mapping", {})
    if not isinstance(mapping, dict):
        reasons.append("回执 acceptance_mapping 必须为对象映射")
        mapping = {}

    missing_ids = [aid for aid in expected_ids if aid not in mapping]
    if missing_ids:
        reasons.append("回执缺少验收映射编号：%s" % ", ".join(missing_ids))

    prev_reports = set(receipt.get("previous_reports", []))
    report_paths = list(receipt.get("report_paths", []))
    if receipt.get("report_path"):
        report_paths.append(receipt["report_path"])
    if not report_paths:
        reasons.append("回执未声明测试报告路径")
    for rp in report_paths:
        s = str(rp)
        if "\\" in s:
            reasons.append("报告路径含反斜杠（必须使用正斜杠 /）：%s" % s)
        if s in prev_reports or receipt.get("is_new_report") is False:
            reasons.append("报告路径复用了旧报告文件：%s" % s)

    failures = int(receipt.get("failures", 0))
    errors = int(receipt.get("errors", 0))
    mapped_skipped = int(receipt.get("mapped_skipped", receipt.get("skipped", 0)))
    if failures > 0 or errors > 0:
        reasons.append("存在未通过用例（failures=%d, errors=%d）" % (failures, errors))
    if mapped_skipped > 0:
        reasons.append("验收映射用例存在跳过（mapped_skipped=%d）" % mapped_skipped)

    passed = len(reasons) == 0
    payload = {
        "command": "receipt-check",
        "passed": passed,
        "receipt": to_posix(receipt_path),
        "code_commit": rec_commit,
        "expected_ids": expected_ids,
        "missing_ids": missing_ids,
        "reasons": reasons,
    }
    if as_json:
        rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    else:
        lines = ["receipt-check 结果：%s（验收项=%d，异常=%d）"
                 % ("PASS" if passed else "FAIL", len(expected_ids), len(reasons))]
        for r in reasons:
            lines.append("  - %s" % r)
        rendered = "\n".join(lines)

    if output_path:
        _safe_write_new_file(output_path, rendered + "\n")
    out_fn(rendered)
    return 0 if passed else 1
