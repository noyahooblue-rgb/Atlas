"""gate-lint：规格工作流门禁预演（纯只读）。

覆盖 6 条门禁规则：
  R1_FRONTMATTER_VERSION  被批准文件 frontmatter version 必须等于 submitted_version
  R2_BODY_HASH            剥离审批块 + 两步规范化（去 BOM、统一 LF）后的正文 sha256 一致
  R3_TEST_DESIGN_SYNC     改测试方案必须同步升级设计版本
  R4_RECEIPT_CONTRACT     回执与测试方案验收映射一致，报告路径为新文件且使用正斜杠
  R5_DELIVERY_PREREQ      交付阶段要求测试/构建阶段已完成且证据非空
  R6_EXPLICIT_SCOPE       必须显式指定 --stage 或 --rules，不提供无参全量模式

阶段名与规则集的映射全部来自可配置阶段映射文件，不在规则逻辑里写死阶段名。
"""

import hashlib
import json
import os
import re

from .errors import PrecheckError
from .fingerprint import read_file_bytes, strip_bom, strip_fenced_blocks
from .util import to_posix

ALL_RULE_IDS = (
    "R1_FRONTMATTER_VERSION",
    "R2_BODY_HASH",
    "R3_TEST_DESIGN_SYNC",
    "R4_RECEIPT_CONTRACT",
    "R5_DELIVERY_PREREQ",
)

RULE_NAMES = {
    "R1_FRONTMATTER_VERSION": "批准文件版本与提交版本一致",
    "R2_BODY_HASH": "剥离审批块后的两步规范化正文哈希一致",
    "R3_TEST_DESIGN_SYNC": "修改测试方案同步升级设计版本",
    "R4_RECEIPT_CONTRACT": "回执验收映射一致且报告路径为新文件与正斜杠",
    "R5_DELIVERY_PREREQ": "交付前测试阶段已完成且证据非空",
    "R6_EXPLICIT_SCOPE": "必须显式指定阶段或规则集（禁止无参全量模式）",
}

DEFAULT_APPROVAL_FENCES = ("stage-approvals",)


def default_stage_map_path():
    return os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "rules",
        "default_stage_map.json",
    )


def load_stage_map(path=None):
    target = path or default_stage_map_path()
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise PrecheckError("无法读取阶段映射文件 %s：%s" % (target, exc))
    if not isinstance(data, dict) or "stage_rules" not in data:
        raise PrecheckError("阶段映射文件缺少 stage_rules 字段：%s" % target)
    return data


def normalize_body_two_step(data):
    """严格两步规范化：1) 去 UTF-8 BOM；2) 统一 CRLF -> LF。不做其他修改。"""
    return strip_bom(data).replace(b"\r\n", b"\n")


def compute_body_sha256(data, strip_fenced=DEFAULT_APPROVAL_FENCES):
    body, _, _ = strip_fenced_blocks(data, strip_fenced or ())
    norm = normalize_body_two_step(body)
    return hashlib.sha256(norm).hexdigest()


def parse_frontmatter(text):
    """解析 Markdown 顶部 YAML-like frontmatter（纯标准库，支持单行键值与简单列表）。"""
    clean = text.lstrip("\ufeff").replace("\r\n", "\n")
    if not clean.startswith("---\n"):
        return {}
    end = clean.find("\n---", 4)
    if end == -1:
        return {}
    block = clean[4:end]
    result = {}
    current_list_key = None
    for raw_line in block.split("\n"):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("- ") and current_list_key is not None:
            result[current_list_key].append(line[2:].strip().strip("\"'"))
            continue
        current_list_key = None
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        key = key.strip()
        val = val.strip()
        if not val:
            result[key] = []
            current_list_key = key
        elif val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            if not inner:
                result[key] = []
            else:
                result[key] = [
                    item.strip().strip("\"'")
                    for item in inner.split(",")
                    if item.strip()
                ]
        else:
            unquoted = val.strip("\"'")
            if unquoted.lower() == "true":
                result[key] = True
            elif unquoted.lower() == "false":
                result[key] = False
            else:
                result[key] = unquoted
    return result


def _parse_version_tuple(ver):
    if ver is None:
        return None
    s = str(ver).strip().lstrip("vV")
    parts = re.findall(r"\d+", s)
    if not parts:
        return None
    return tuple(int(p) for p in parts)


def _read_json_if_exists(path):
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError) as exc:
        raise PrecheckError("无法解析 JSON 文件 %s：%s" % (path, exc))


def _collect_md_files(spec_dir):
    found = []
    for root, dirs, files in os.walk(spec_dir):
        dirs.sort()
        for name in sorted(files):
            if name.lower().endswith(".md"):
                full = os.path.join(root, name)
                rel = to_posix(os.path.relpath(full, spec_dir))
                found.append((rel, full))
    return found


def _check_r1_frontmatter_version(spec_dir, md_files, ledger):
    findings = []
    ledger_docs = {}
    if isinstance(ledger, dict):
        for entry in ledger.get("documents", []):
            if isinstance(entry, dict) and entry.get("path"):
                ledger_docs[to_posix(entry["path"])] = entry

    for rel, full in md_files:
        raw = read_file_bytes(full)
        fm = parse_frontmatter(raw.decode("utf-8", errors="replace"))
        if not fm:
            continue
        status = str(fm.get("status", "")).lower()
        is_approved = status == "approved" or fm.get("approved") is True or rel in ledger_docs
        if not is_approved:
            continue
        fm_ver = fm.get("version")
        sub_ver = fm.get("submitted_version")
        if sub_ver is None and rel in ledger_docs:
            sub_ver = ledger_docs[rel].get("submitted_version")
        if fm_ver is None or sub_ver is None:
            findings.append({
                "rule_id": "R1_FRONTMATTER_VERSION",
                "rule_name": RULE_NAMES["R1_FRONTMATTER_VERSION"],
                "file": rel,
                "message": "已批准文档缺少 version 或 submitted_version 字段（version=%r, submitted_version=%r）" % (fm_ver, sub_ver),
                "fix": "在 %s 的 frontmatter 中补齐 version 并使其与 submitted_version 一致" % rel,
            })
        elif str(fm_ver).strip() != str(sub_ver).strip():
            findings.append({
                "rule_id": "R1_FRONTMATTER_VERSION",
                "rule_name": RULE_NAMES["R1_FRONTMATTER_VERSION"],
                "file": rel,
                "message": "版本过期：frontmatter version (%s) != submitted_version (%s)" % (fm_ver, sub_ver),
                "fix": "将 %s 的 frontmatter version 更新为 %s 并重新核对批准记录" % (rel, sub_ver),
            })
    return findings


def _check_r2_body_hash(spec_dir, md_files, ledger, strip_fenced):
    findings = []
    ledger_docs = {}
    if isinstance(ledger, dict):
        for entry in ledger.get("documents", []):
            if isinstance(entry, dict) and entry.get("path"):
                ledger_docs[to_posix(entry["path"])] = entry

    for rel, full in md_files:
        raw = read_file_bytes(full)
        fm = parse_frontmatter(raw.decode("utf-8", errors="replace"))
        expected = None
        if rel in ledger_docs and ledger_docs[rel].get("body_sha256"):
            expected = str(ledger_docs[rel]["body_sha256"]).strip().lower()
        elif fm.get("body_sha256"):
            expected = str(fm["body_sha256"]).strip().lower()
        if not expected:
            continue
        actual = compute_body_sha256(raw, strip_fenced=strip_fenced)
        if actual != expected:
            findings.append({
                "rule_id": "R2_BODY_HASH",
                "rule_name": RULE_NAMES["R2_BODY_HASH"],
                "file": rel,
                "message": "正文哈希不一致（期望 %s，实际 %s；规则：剥离审批块后去 BOM、统一 LF）" % (expected[:12], actual[:12]),
                "fix": "恢复 %s 正文改动或重新走批准流程并刷新 body_sha256" % rel,
            })
    return findings


def _find_doc(md_files, candidates):
    for rel, full in md_files:
        base = os.path.basename(rel).lower()
        if base in candidates:
            return rel, full
    return None, None


def _check_r3_test_design_sync(spec_dir, md_files):
    findings = []
    design_rel, design_full = _find_doc(md_files, ("design.md",))
    test_rel, test_full = _find_doc(md_files, ("test.md", "test-plan.md"))
    if not test_full or not design_full:
        return findings

    design_fm = parse_frontmatter(read_file_bytes(design_full).decode("utf-8", errors="replace"))
    test_fm = parse_frontmatter(read_file_bytes(test_full).decode("utf-8", errors="replace"))

    design_ver = _parse_version_tuple(design_fm.get("version"))
    test_ver = _parse_version_tuple(test_fm.get("version"))
    linked_design_ver = _parse_version_tuple(test_fm.get("design_version"))
    synced_test_ver = _parse_version_tuple(design_fm.get("test_plan_version"))

    if test_ver is not None and synced_test_ver is not None and test_ver > synced_test_ver:
        findings.append({
            "rule_id": "R3_TEST_DESIGN_SYNC",
            "rule_name": RULE_NAMES["R3_TEST_DESIGN_SYNC"],
            "file": design_rel,
            "message": "测试方案 %s 已升级至 %s，但设计文档 %s 仅同步到 test_plan_version=%s" % (
                test_rel, test_fm.get("version"), design_rel, design_fm.get("test_plan_version")),
            "fix": "同步升级 %s 的 version 与 test_plan_version 至 %s" % (design_rel, test_fm.get("version")),
        })
    elif linked_design_ver is not None and design_ver is not None and linked_design_ver != design_ver:
        findings.append({
            "rule_id": "R3_TEST_DESIGN_SYNC",
            "rule_name": RULE_NAMES["R3_TEST_DESIGN_SYNC"],
            "file": test_rel,
            "message": "测试方案声明的 design_version (%s) 与设计文档当前 version (%s) 不一致" % (
                test_fm.get("design_version"), design_fm.get("version")),
            "fix": "修改测试方案时同步升级 %s 的 version，并更新 %s 中的 design_version" % (design_rel, test_rel),
        })
    elif test_fm.get("modified") is True and design_fm.get("bumped_with_test") is False:
        findings.append({
            "rule_id": "R3_TEST_DESIGN_SYNC",
            "rule_name": RULE_NAMES["R3_TEST_DESIGN_SYNC"],
            "file": design_rel,
            "message": "测试方案已修改，但设计文档未同步升版",
            "fix": "提升 %s 的 version 并标记同步" % design_rel,
        })
    return findings


def _extract_acceptance_ids(md_files):
    ids = set()
    for name_set in (("test.md", "test-plan.md"), ("design.md",)):
        _, full = _find_doc(md_files, name_set)
        if not full:
            continue
        text = read_file_bytes(full).decode("utf-8", errors="replace")
        fm = parse_frontmatter(text)
        fm_ids = fm.get("acceptance_ids")
        if isinstance(fm_ids, list):
            for item in fm_ids:
                if item:
                    ids.add(str(item).strip())
        for m in re.finditer(r"\bAC-\d{2,}\b", text):
            ids.add(m.group(0))
        if ids:
            break
    return sorted(ids)


def _check_r4_receipt_contract(spec_dir, md_files):
    findings = []
    receipt_path = os.path.join(spec_dir, "receipt.json")
    receipt = _read_json_if_exists(receipt_path)
    if receipt is None:
        findings.append({
            "rule_id": "R4_RECEIPT_CONTRACT",
            "rule_name": RULE_NAMES["R4_RECEIPT_CONTRACT"],
            "file": "receipt.json",
            "message": "缺少测试回执文件 receipt.json",
            "fix": "在规格目录下生成 receipt.json，包含 acceptance_mapping 与新报告路径",
        })
        return findings

    expected_ids = _extract_acceptance_ids(md_files)
    mapping = receipt.get("acceptance_mapping", {})
    if isinstance(mapping, list):
        mapped_ids = set(str(x).strip() for x in mapping if x)
    elif isinstance(mapping, dict):
        mapped_ids = set(str(k).strip() for k in mapping.keys())
    else:
        mapped_ids = set()

    missing_ids = [aid for aid in expected_ids if aid not in mapped_ids]
    if missing_ids:
        findings.append({
            "rule_id": "R4_RECEIPT_CONTRACT",
            "rule_name": RULE_NAMES["R4_RECEIPT_CONTRACT"],
            "file": "receipt.json",
            "message": "回执缺少验收映射项：%s" % ", ".join(missing_ids),
            "fix": "在 receipt.json 的 acceptance_mapping 中补齐上述验收编号并绑定测试结果",
        })

    prev_reports = set(receipt.get("previous_reports", []))
    report_paths = receipt.get("report_paths", [])
    if receipt.get("report_path"):
        report_paths = list(report_paths) + [receipt["report_path"]]
    if not report_paths:
        findings.append({
            "rule_id": "R4_RECEIPT_CONTRACT",
            "rule_name": RULE_NAMES["R4_RECEIPT_CONTRACT"],
            "file": "receipt.json",
            "message": "回执未填写 report_path / report_paths",
            "fix": "填写本次新生成的测试报告相对路径（使用正斜杠 /）",
        })
    for rp in report_paths:
        rp_str = str(rp)
        if "\\" in rp_str:
            findings.append({
                "rule_id": "R4_RECEIPT_CONTRACT",
                "rule_name": RULE_NAMES["R4_RECEIPT_CONTRACT"],
                "file": "receipt.json",
                "message": "报告路径包含反斜杠：%s" % rp_str,
                "fix": "将报告路径统一改为正斜杠（/）格式",
            })
        if rp_str in prev_reports or receipt.get("is_new_report") is False:
            findings.append({
                "rule_id": "R4_RECEIPT_CONTRACT",
                "rule_name": RULE_NAMES["R4_RECEIPT_CONTRACT"],
                "file": "receipt.json",
                "message": "报告路径复用了旧文件：%s" % rp_str,
                "fix": "重新运行测试生成新报告文件并更新 receipt.json 中的路径",
            })
    return findings


def _check_r5_delivery_prereq(spec_dir):
    findings = []
    delivery_path = os.path.join(spec_dir, "delivery.json")
    receipt_path = os.path.join(spec_dir, "receipt.json")
    delivery = _read_json_if_exists(delivery_path)
    receipt = _read_json_if_exists(receipt_path)

    test_done = False
    if isinstance(delivery, dict) and delivery.get("test_stage_completed") is True:
        test_done = True
    elif isinstance(receipt, dict) and str(receipt.get("status", "")).lower() in ("passed", "completed", "done"):
        test_done = True

    if not test_done:
        findings.append({
            "rule_id": "R5_DELIVERY_PREREQ",
            "rule_name": RULE_NAMES["R5_DELIVERY_PREREQ"],
            "file": "delivery.json" if delivery is not None else "receipt.json",
            "message": "交付阶段前置条件未满足：测试阶段尚未标记完成",
            "fix": "先完成测试阶段并在 receipt.json / delivery.json 中记录通过状态",
        })

    evidence = []
    if isinstance(delivery, dict) and isinstance(delivery.get("evidence"), list):
        evidence = delivery["evidence"]
    elif isinstance(receipt, dict) and isinstance(receipt.get("evidence"), list):
        evidence = receipt["evidence"]

    if not evidence:
        findings.append({
            "rule_id": "R5_DELIVERY_PREREQ",
            "rule_name": RULE_NAMES["R5_DELIVERY_PREREQ"],
            "file": "delivery.json" if delivery is not None else "receipt.json",
            "message": "交付证据清单为空",
            "fix": "在 delivery.json 的 evidence 字段中列出本次非空测试/审查证据文件",
        })
    else:
        for ev in evidence:
            ev_rel = str(ev).replace("\\", "/")
            ev_full = os.path.join(spec_dir, ev_rel)
            if not os.path.isfile(ev_full) or os.path.getsize(ev_full) == 0:
                findings.append({
                    "rule_id": "R5_DELIVERY_PREREQ",
                    "rule_name": RULE_NAMES["R5_DELIVERY_PREREQ"],
                    "file": ev_rel,
                    "message": "交付证据文件缺失或为空：%s" % ev_rel,
                    "fix": "生成非空证据文件 %s 后重新执行门禁检查" % ev_rel,
                })
    return findings


def _resolve_active_rules(stage, rules_arg, stage_map):
    if not stage and not rules_arg:
        raise PrecheckError(
            "[R6_EXPLICIT_SCOPE] 必须显式指定 --stage 或 --rules（无不带参数的全量模式）"
        )
    active = []
    canonical_stage = None
    if stage:
        aliases = stage_map.get("stage_aliases", {})
        stage_rules = stage_map.get("stage_rules", {})
        key = stage.strip()
        canonical_stage = aliases.get(key, key)
        if canonical_stage not in stage_rules:
            raise PrecheckError(
                "未知阶段 '%s'；允许阶段见阶段映射文件：%s"
                % (stage, ", ".join(sorted(stage_rules.keys())))
            )
        for r in stage_rules[canonical_stage]:
            if r not in active:
                active.append(r)
    if rules_arg:
        for chunk in rules_arg:
            for item in chunk.split(","):
                rid = item.strip()
                if not rid:
                    continue
                if rid not in ALL_RULE_IDS:
                    raise PrecheckError(
                        "未知规则 '%s'；可选：%s" % (rid, ", ".join(ALL_RULE_IDS))
                    )
                if rid not in active:
                    active.append(rid)
    return canonical_stage, active


def _safe_write_new_file(out_path, content):
    norm = os.path.normpath(out_path)
    if os.path.exists(norm):
        raise PrecheckError("输出文件已存在（只允许写新文件）：%s" % out_path)
    parent = os.path.dirname(os.path.abspath(norm))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    try:
        with open(norm, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
    except OSError as exc:
        raise PrecheckError("无法写入输出文件 %s：%s" % (out_path, exc))


def run_gate_lint(spec_dir, stage, rules_arg, stage_map_path, output_path,
                  as_json, out_fn, strip_fenced=None):
    stage_map = load_stage_map(stage_map_path)
    canonical_stage, active_rules = _resolve_active_rules(stage, rules_arg, stage_map)

    if not os.path.isdir(spec_dir):
        raise PrecheckError("规格目录不存在：%s" % spec_dir)

    fences = tuple(strip_fenced) if strip_fenced else DEFAULT_APPROVAL_FENCES
    md_files = _collect_md_files(spec_dir)
    ledger = _read_json_if_exists(os.path.join(spec_dir, "approvals.json"))

    findings = []
    if "R1_FRONTMATTER_VERSION" in active_rules:
        findings.extend(_check_r1_frontmatter_version(spec_dir, md_files, ledger))
    if "R2_BODY_HASH" in active_rules:
        findings.extend(_check_r2_body_hash(spec_dir, md_files, ledger, fences))
    if "R3_TEST_DESIGN_SYNC" in active_rules:
        findings.extend(_check_r3_test_design_sync(spec_dir, md_files))
    if "R4_RECEIPT_CONTRACT" in active_rules:
        findings.extend(_check_r4_receipt_contract(spec_dir, md_files))
    if "R5_DELIVERY_PREREQ" in active_rules:
        findings.extend(_check_r5_delivery_prereq(spec_dir))

    passed = len(findings) == 0
    payload = {
        "command": "gate-lint",
        "spec_dir": to_posix(os.path.abspath(spec_dir)),
        "stage": canonical_stage,
        "rules_checked": active_rules,
        "passed": passed,
        "finding_count": len(findings),
        "findings": findings,
    }

    if as_json:
        rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    else:
        lines = [
            "gate-lint 结果：%s（阶段=%s，规则数=%d，命中=%d）"
            % ("PASS" if passed else "FAIL",
               canonical_stage or "-", len(active_rules), len(findings))
        ]
        for idx, item in enumerate(findings, 1):
            lines.append(
                "  [%d] %s (%s) | 文件: %s\n      原因: %s\n      修复: %s"
                % (idx, item["rule_id"], item["rule_name"],
                   item["file"], item["message"], item["fix"])
            )
        rendered = "\n".join(lines)

    if output_path:
        _safe_write_new_file(output_path, rendered + "\n")
    out_fn(rendered)
    return 0 if passed else 1
