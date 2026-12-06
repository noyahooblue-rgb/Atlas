"""approve-record / approve-verify：批准台账与版本绑定防篡改（纯只读复核）。

核心口径：
- 批准号必须匹配 ^D-\\d{3,}$。
- 正文哈希严格两步规范化：去 UTF-8 BOM、统一 CRLF -> LF（剥离审批块后计算）。
  除此之外任何改动（包括空格、末尾空行、全角/半角标点）均视为正文变化，报“批准已作废”。
- 批准绑定文件路径：文件改名或移动即原路径缺失，报“批准已作废”。
- 审批块（如 ```stage-approvals）本身改动不影响正文哈希；但台账里的登记字段
  （批准号、批准人、日期、双仓提交号、文档哈希记录等）被篡改时，报“台账被改”。
"""

import hashlib
import json
import os
import re
import subprocess
from datetime import date

from .diffstat import _git_env
from .errors import PrecheckError
from .fingerprint import read_file_bytes
from .gate_lint import (
    DEFAULT_APPROVAL_FENCES,
    compute_body_sha256,
    _safe_write_new_file,
)
from .util import to_posix

APPROVAL_ID_RE = re.compile(r"^D-\d{3,}$")
COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
LEDGER_KIND = "precheck-approvals"
LEDGER_VERSION = 1


def _validate_base_dir(base):
    if base is None:
        return None
    if not base.strip():
        raise PrecheckError("--base 不能为空")
    if base.startswith("-"):
        raise PrecheckError("--base 不能以 - 开头：%s" % base)
    if not os.path.isdir(base):
        raise PrecheckError("--base 目录不存在：%s" % base)
    return os.path.abspath(base)


def _safe_join_under_base(base_abs, rel_posix):
    norm_rel = rel_posix.replace("\\", "/").lstrip("/")
    parts = [p for p in norm_rel.split("/") if p]
    if ".." in parts or os.path.isabs(rel_posix):
        raise PrecheckError("非法相对路径（检测到路径穿越）：%s" % rel_posix)
    joined = os.path.abspath(os.path.join(base_abs, *parts))
    try:
        common = os.path.commonpath([base_abs, joined])
    except ValueError:
        raise PrecheckError("路径越界：%s" % rel_posix)
    if common != base_abs:
        raise PrecheckError("路径越界：%s" % rel_posix)
    return joined


def _canonical_ledger_seal(record):
    """对台账登记核心字段做规范 JSON 的 SHA-256 密封，用于检测“台账被改”。"""
    core = {
        "kind": record.get("kind"),
        "version": record.get("version"),
        "approval_id": record.get("approval_id"),
        "approver": record.get("approver"),
        "approved_date": record.get("approved_date"),
        "code_commit": record.get("code_commit"),
        "spec_commit": record.get("spec_commit"),
        "strip_fenced": record.get("strip_fenced", []),
        "documents": record.get("documents", []),
    }
    raw = json.dumps(core, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _resolve_repo_head(repo_dir):
    if not repo_dir:
        return None
    if repo_dir.startswith("-"):
        raise PrecheckError("仓库路径不能以 - 开头：%s" % repo_dir)
    if not os.path.isdir(repo_dir):
        raise PrecheckError("仓库目录不存在：%s" % repo_dir)
    try:
        proc = subprocess.run(
            ["git", "-C", repo_dir, "rev-parse", "HEAD"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_git_env(),
        )
    except OSError as exc:
        raise PrecheckError("无法执行 git：%s" % exc)
    if proc.returncode != 0:
        raise PrecheckError(
            "读取仓库 HEAD 失败（%s）：%s"
            % (repo_dir, proc.stderr.decode("utf-8", errors="replace").strip())
        )
    return proc.stdout.decode("utf-8", errors="replace").strip()


def run_approve_record(ledger_path, doc_paths, approval_id, approver,
                       approved_date, code_commit, spec_commit, base_dir,
                       strip_fenced, as_json, out_fn):
    if not APPROVAL_ID_RE.match(approval_id or ""):
        raise PrecheckError("批准号格式非法（必须匹配 D-\\d{3,}）：%s" % approval_id)
    if not approver or not approver.strip():
        raise PrecheckError("必须指定 --approver（批准角色/岗位）")
    if not COMMIT_SHA_RE.match(code_commit or ""):
        raise PrecheckError("code_commit 不是有效的 Git 提交号：%s" % code_commit)
    if not COMMIT_SHA_RE.match(spec_commit or ""):
        raise PrecheckError("spec_commit 不是有效的 Git 提交号：%s" % spec_commit)
    if not doc_paths:
        raise PrecheckError("至少需要指定一个 --doc 文件")

    base_abs = _validate_base_dir(base_dir) if base_dir else os.path.abspath(os.getcwd())
    fences = list(strip_fenced) if strip_fenced else list(DEFAULT_APPROVAL_FENCES)
    rec_date = approved_date or date.today().isoformat()

    docs = []
    seen = set()
    for raw_doc in doc_paths:
        if os.path.isabs(raw_doc):
            full = os.path.abspath(raw_doc)
            try:
                rel = to_posix(os.path.relpath(full, base_abs))
            except ValueError:
                rel = to_posix(os.path.basename(full))
            if rel.startswith(".."):
                raise PrecheckError("文档不在 --base 目录下：%s" % raw_doc)
        else:
            rel = to_posix(raw_doc)
            full = _safe_join_under_base(base_abs, rel)
        if not os.path.isfile(full):
            raise PrecheckError("待批准文档不存在：%s" % raw_doc)
        if rel in seen:
            continue
        seen.add(rel)
        data = read_file_bytes(full)
        body_hash = compute_body_sha256(data, strip_fenced=fences)
        docs.append({
            "path": rel,
            "body_sha256": body_hash,
            "size": len(data),
        })

    docs.sort(key=lambda d: d["path"])
    record = {
        "kind": LEDGER_KIND,
        "version": LEDGER_VERSION,
        "approval_id": approval_id,
        "approver": approver.strip(),
        "approved_date": rec_date,
        "code_commit": code_commit.lower(),
        "spec_commit": spec_commit.lower(),
        "strip_fenced": fences,
        "documents": docs,
    }
    record["ledger_sha256"] = _canonical_ledger_seal(record)

    rendered_ledger = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
    _safe_write_new_file(ledger_path, rendered_ledger)

    if as_json:
        out_fn(json.dumps({"command": "approve-record", "ledger": to_posix(ledger_path), "record": record}, ensure_ascii=False, indent=2))
    else:
        out_fn(
            "approve-record 已写入台账 %s（批准号=%s，文档数=%d，code=%s，spec=%s）"
            % (ledger_path, approval_id, len(docs), code_commit[:10], spec_commit[:10])
        )
    return 0


def run_approve_verify(ledger_path, base_dir, code_commit, spec_commit,
                       code_repo, spec_repo, output_path, as_json, out_fn):
    try:
        with open(ledger_path, "r", encoding="utf-8") as fh:
            record = json.load(fh)
    except (OSError, ValueError) as exc:
        raise PrecheckError("无法读取批准台账 %s：%s" % (ledger_path, exc))

    if not isinstance(record, dict) or record.get("kind") != LEDGER_KIND:
        raise PrecheckError("不是有效的 precheck-approvals 台账：%s" % ledger_path)

    base_abs = _validate_base_dir(base_dir) if base_dir else os.path.dirname(os.path.abspath(ledger_path))
    reasons = []
    ledger_tampered = False

    # 1. 台账完整性校验（批准号/批准人/日期/双仓提交号/文档表任一被手改 -> 台账被改）
    expected_seal = record.get("ledger_sha256")
    actual_seal = _canonical_ledger_seal(record)
    if not expected_seal or expected_seal != actual_seal:
        ledger_tampered = True
        reasons.append({
            "type": "ledger_tampered",
            "label": "台账被改",
            "detail": "approvals.json 登记字段或摘要与密封指纹不一致（期望 %s，实际 %s）"
                      % (str(expected_seal)[:12], actual_seal[:12]),
        })

    if not APPROVAL_ID_RE.match(str(record.get("approval_id", ""))):
        ledger_tampered = True
        reasons.append({
            "type": "ledger_tampered",
            "label": "台账被改",
            "detail": "批准号不符合 D-\\d{3,} 规范：%r" % (record.get("approval_id"),),
        })

    # 2. 双仓提交号核对
    cur_code = code_commit.lower() if code_commit else (_resolve_repo_head(code_repo).lower() if code_repo else None)
    cur_spec = spec_commit.lower() if spec_commit else (_resolve_repo_head(spec_repo).lower() if spec_repo else None)
    rec_code = str(record.get("code_commit", "")).lower()
    rec_spec = str(record.get("spec_commit", "")).lower()

    if cur_code and not (cur_code == rec_code or cur_code.startswith(rec_code) or rec_code.startswith(cur_code)):
        reasons.append({
            "type": "code_commit_changed",
            "label": "批准已作废",
            "detail": "代码仓提交号已变化（批准时 %s，当前 %s）" % (rec_code[:12], cur_code[:12]),
        })
    if cur_spec and not (cur_spec == rec_spec or cur_spec.startswith(rec_spec) or rec_spec.startswith(cur_spec)):
        reasons.append({
            "type": "spec_commit_changed",
            "label": "批准已作废",
            "detail": "规格仓提交号已变化（批准时 %s，当前 %s）" % (rec_spec[:12], cur_spec[:12]),
        })

    # 3. 逐文件校验路径存在性与两步规范化正文哈希
    fences = record.get("strip_fenced", list(DEFAULT_APPROVAL_FENCES))
    doc_results = []
    for entry in record.get("documents", []):
        rel = to_posix(entry.get("path", ""))
        expected_hash = str(entry.get("body_sha256", "")).lower()
        try:
            full = _safe_join_under_base(base_abs, rel)
        except PrecheckError as exc:
            reasons.append({
                "type": "path_invalid",
                "label": "批准已作废",
                "file": rel,
                "detail": str(exc),
            })
            doc_results.append({"path": rel, "status": "invalid_path"})
            continue

        if not os.path.isfile(full):
            reasons.append({
                "type": "file_missing",
                "label": "批准已作废",
                "file": rel,
                "detail": "原批准路径缺失（文件被删除、改名或移动）：%s" % rel,
            })
            doc_results.append({"path": rel, "status": "missing"})
            continue

        actual_hash = compute_body_sha256(read_file_bytes(full), strip_fenced=fences)
        if actual_hash != expected_hash:
            reasons.append({
                "type": "body_changed",
                "label": "批准已作废",
                "file": rel,
                "detail": "正文发生变化（期望 %s，实际 %s；仅允许去 BOM 与 CRLF->LF）"
                          % (expected_hash[:12], actual_hash[:12]),
            })
            doc_results.append({"path": rel, "status": "changed"})
        else:
            doc_results.append({"path": rel, "status": "ok"})

    valid = len(reasons) == 0
    status_label = "有效" if valid else ("台账被改" if ledger_tampered else "批准已作废")
    payload = {
        "command": "approve-verify",
        "ledger": to_posix(os.path.abspath(ledger_path)),
        "approval_id": record.get("approval_id"),
        "valid": valid,
        "status": status_label,
        "ledger_tampered": ledger_tampered,
        "documents": doc_results,
        "reasons": reasons,
    }

    if as_json:
        rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    else:
        lines = [
            "approve-verify 结果：%s（批准号=%s，文档数=%d）"
            % (status_label, record.get("approval_id"), len(doc_results))
        ]
        for r in reasons:
            lines.append("  - [%s] %s" % (r["label"], r["detail"]))
        rendered = "\n".join(lines)

    if output_path:
        _safe_write_new_file(output_path, rendered + "\n")
    out_fn(rendered)
    return 0 if valid else 1
