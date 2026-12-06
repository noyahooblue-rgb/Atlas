"""relay pack / relay unpack：一键往返打包、gitleaks+自写双引擎脱敏拦截与一屏决策卡生成。

- relay pack <outbox_dir> -o <bundle_zip> [--rules FILE] [--gitleaks-bin PATH] [--gitleaks-config FILE] [--card-out FILE] [--meta FILE]
  打包前强制执行 gitleaks（第一道）+ 自写规则（第二道）双引擎脱敏扫描：
  * 机器上找不到 gitleaks 可执行程序时直接拒绝打包并提示（绝不悄悄退回只用自写规则放行）；
  * 任一引擎命中红线立即拒绝打包并列出 file:line（退出码 1）；
  * 扫描通过后生成确定性 zip 归档并同步生成行数受控的“一屏决策卡”。
- relay unpack <bundle_zip> -o <inbox_dir> [--rules FILE] [--gitleaks-bin PATH] [--gitleaks-config FILE]
  先校验 zip 成员无路径穿越（Zip Slip 防护），解包到指定新目录后再执行双引擎脱敏复检。
"""

import json
import os
import zipfile

from .errors import PrecheckError
from .gate_lint import _safe_write_new_file
from .sanitize import load_redline_rules, scan_directory
from .util import to_posix

DEFAULT_CARD_MAX_LINES = 35


def build_decision_card(meta, file_count, max_lines=DEFAULT_CARD_MAX_LINES):
    """生成严格控行的“一屏决策卡”（默认不超过 35 行）。"""
    m = meta or {}
    conclusion = str(m.get("conclusion", "建议放行（待人工确认）")).strip()
    risk = str(m.get("risk_level", "低")).strip()
    checks = m.get("machine_checks", [
        {"name": "脱敏红线扫描", "status": "GREEN", "note": "已扫描 %d 个文件，0 命中" % file_count}
    ])
    decisions = m.get("decisions", [])
    line_reviews = m.get("line_reviews", [])

    lines = [
        "# 一屏决策卡",
        "- 结论：%s" % conclusion,
        "- 风险等级：%s" % risk,
        "## 机器检查红绿汇总",
    ]
    for chk in checks[:6]:
        lines.append("- [%s] %s：%s" % (
            chk.get("status", "GREEN"), chk.get("name", "检查项"), chk.get("note", "通过")
        ))
    lines.append("## 判断题（需人定）")
    if not decisions:
        lines.append("- 无")
    else:
        for d in decisions[:3]:
            lines.append("- %s | A: %s | B: %s | 倾向: %s" % (
                d.get("topic", "待定项"),
                d.get("option_a", "-"),
                d.get("option_b", "-"),
                d.get("preference", "-"),
            ))
    lines.append("## 需要逐行看的改动")
    if not line_reviews:
        lines.append("- 无")
    else:
        for lr in line_reviews[:5]:
            lines.append("- %s" % lr)

    if len(lines) > max_lines:
        lines = lines[:max_lines - 1] + ["- （已按一屏上限 %d 行截断）" % max_lines]
    return "\n".join(lines) + "\n"


def _load_meta_if_given(meta_path):
    if not meta_path:
        return {}
    try:
        with open(meta_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise PrecheckError("无法读取决策卡元数据 %s：%s" % (meta_path, exc))
    if not isinstance(data, dict):
        raise PrecheckError("决策卡元数据必须为 JSON 对象：%s" % meta_path)
    return data


def run_relay_pack(outbox_dir, output_zip, rules_path, card_out, meta_path,
                   max_card_lines, as_json, out_fn,
                   gitleaks_bin=None, gitleaks_config=None):
    if not os.path.isdir(outbox_dir):
        raise PrecheckError("outbox 目录不存在：%s" % outbox_dir)
    if os.path.exists(output_zip):
        raise PrecheckError("输出打包文件已存在（只允许写新文件）：%s" % output_zip)

    rules = load_redline_rules(rules_path)
    file_count, hits = scan_directory(
        outbox_dir,
        rules=rules,
        require_gitleaks=True,
        gitleaks_bin=gitleaks_bin,
        gitleaks_config=gitleaks_config,
    )

    if hits:
        payload = {
            "command": "relay pack",
            "passed": False,
            "refused": True,
            "scanned_files": file_count,
            "hit_count": len(hits),
            "hits": hits,
        }
        if as_json:
            out_fn(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            lines = ["relay pack 已拒绝打包：脱敏检查命中 %d 处" % len(hits)]
            for h in hits:
                lines.append("  - %s:%d [%s] %s" % (h["file"], h["line"], h["rule_id"], h["detail"]))
            out_fn("\n".join(lines))
        return 1

    meta = _load_meta_if_given(meta_path)
    card_text = build_decision_card(meta, file_count, max_lines=max_card_lines or DEFAULT_CARD_MAX_LINES)

    parent = os.path.dirname(os.path.abspath(output_zip))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)

    packed_files = []
    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(outbox_dir):
            dirs.sort()
            for name in sorted(files):
                full = os.path.join(root, name)
                rel = to_posix(os.path.relpath(full, outbox_dir))
                zf.write(full, arcname=rel)
                packed_files.append(rel)
        if "decision-card.md" not in packed_files:
            zf.writestr("decision-card.md", card_text.encode("utf-8"))
            packed_files.append("decision-card.md")

    if card_out:
        _safe_write_new_file(card_out, card_text)

    payload = {
        "command": "relay pack",
        "passed": True,
        "bundle": to_posix(output_zip),
        "card_out": to_posix(card_out) if card_out else None,
        "scanned_files": file_count,
        "packed_files": packed_files,
        "card_lines": len(card_text.splitlines()),
    }
    if as_json:
        out_fn(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        out_fn(
            "relay pack 完成：%s（已扫描 %d 个文件，0 敏感命中，打包 %d 个文件，决策卡 %d 行）"
            % (output_zip, file_count, len(packed_files), len(card_text.splitlines()))
        )
    return 0


def run_relay_unpack(bundle_zip, inbox_dir, rules_path, as_json, out_fn,
                     gitleaks_bin=None, gitleaks_config=None):
    if not os.path.isfile(bundle_zip):
        raise PrecheckError("打包文件不存在：%s" % bundle_zip)
    if os.path.exists(inbox_dir) and os.listdir(inbox_dir):
        raise PrecheckError("目标 inbox 目录非空（请指定新目录或空目录）：%s" % inbox_dir)

    inbox_abs = os.path.abspath(inbox_dir)
    try:
        with zipfile.ZipFile(bundle_zip, "r") as zf:
            infos = zf.infolist()
            for info in infos:
                name = info.filename.replace("\\", "/")
                parts = [p for p in name.split("/") if p]
                if name.startswith("/") or ".." in parts or ":" in name:
                    raise PrecheckError("压缩包包含非法路径（Zip Slip 拦截）：%s" % info.filename)
                target = os.path.abspath(os.path.join(inbox_abs, *parts))
                if os.path.commonpath([inbox_abs, target]) != inbox_abs:
                    raise PrecheckError("压缩包成员越界：%s" % info.filename)
            os.makedirs(inbox_abs, exist_ok=True)
            for info in infos:
                if info.is_dir():
                    continue
                parts = [p for p in info.filename.replace("\\", "/").split("/") if p]
                target = os.path.abspath(os.path.join(inbox_abs, *parts))
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with zf.open(info, "r") as src, open(target, "wb") as dst:
                    dst.write(src.read())
    except zipfile.BadZipFile as exc:
        raise PrecheckError("无效的 zip 文件 %s：%s" % (bundle_zip, exc))

    rules = load_redline_rules(rules_path)
    file_count, hits = scan_directory(
        inbox_abs,
        rules=rules,
        require_gitleaks=True,
        gitleaks_bin=gitleaks_bin,
        gitleaks_config=gitleaks_config,
    )

    payload = {
        "command": "relay unpack",
        "passed": len(hits) == 0,
        "inbox": to_posix(inbox_dir),
        "scanned_files": file_count,
        "hit_count": len(hits),
        "hits": hits,
    }
    if as_json:
        out_fn(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        if hits:
            lines = ["relay unpack 复检不通过：发现 %d 处敏感命中" % len(hits)]
            for h in hits:
                lines.append("  - %s:%d [%s] %s" % (h["file"], h["line"], h["rule_id"], h["detail"]))
            out_fn("\n".join(lines))
        else:
            out_fn("relay unpack 完成：%s（共解包并复检 %d 个文本文件，0 敏感命中）" % (inbox_dir, file_count))
    return 0 if not hits else 1
