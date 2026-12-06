"""gitleaks_engine：固定版本 gitleaks 命令行引擎 + 薄前置还原层 + 精准行号映射。

设计原则（仅用 Python 标准库调用本地 gitleaks 可执行文件）：
  1. 固定官方 release 版本与 SHA-256（MIT 协议，不使用付费 Action）。
  2. 前置还原层处理 gitleaks 不覆盖的文本变形：
     - 去零宽字符（U+200B/200C/200D/2060/FEFF）
     - Unicode NFKC 全角转半角
     - HTML 实体还原（&#x..; / &#..; / &amp; 等）
     - JSON 转义斜杠 \\/ 与转义引号 \\"
     - CSV 双引号 ""
     - \\uXXXX / \\xXX 转义还原
     - URL 百分号编码还原（最多 2 轮）
     - 标签与值分两行时拼接（空格拼接 + 直接拼接，位置映射回前一行）
  3. 还原后的文本喂给 `gitleaks stdin --max-decode-depth 5 -c precheck/rules/gitleaks-extra.toml -f json -r -`，
     将命中行号精确映射回原文件 file:line。
  4. 找不到 gitleaks 可执行文件时，默认 fail-closed 报错拒绝打包，绝不悄悄退回放行。
"""

import html
import json
import os
import re
import shutil
import subprocess
import unicodedata
from urllib.parse import unquote

from .errors import PrecheckError

GITLEAKS_VERSION = "8.30.1"
GITLEAKS_LINUX_X64_TARBALL = "gitleaks_8.30.1_linux_x64.tar.gz"
GITLEAKS_LINUX_X64_SHA256 = "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"
GITLEAKS_WINDOWS_X64_ZIP = "gitleaks_8.30.1_windows_x64.zip"
GITLEAKS_WINDOWS_X64_SHA256 = "d29144deff3a68aa93ced33dddf84b7fdc26070add4aa0f4513094c8332afc4e"

ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
UNICODE_ESCAPE_RE = re.compile(r"(?:\\u[0-9a-fA-F]{4}|\\x[0-9a-fA-F]{2})")
URL_PERCENT_RE = re.compile(r"%[0-9a-fA-F]{2}")


def default_gitleaks_config_path():
    return os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "rules",
        "gitleaks-extra.toml",
    )


def find_gitleaks_binary(explicit_path=None):
    """按优先级查找 gitleaks 可执行文件：显式参数 -> 环境变量 -> PATH -> ~/.local/bin。"""
    candidates = []
    if explicit_path:
        candidates.append(explicit_path)
    for env_key in ("PRECHECK_GITLEAKS_BIN", "GITLEAKS_BIN"):
        val = os.environ.get(env_key)
        if val:
            candidates.append(val)
    found_in_path = shutil.which("gitleaks")
    if found_in_path:
        candidates.append(found_in_path)
    home = os.path.expanduser("~")
    for name in ("gitleaks", "gitleaks.exe"):
        candidates.append(os.path.join(home, ".local", "bin", name))
        candidates.append(os.path.join(home, "bin", name))

    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _decode_unicode_escapes(s):
    def _repl(m):
        tok = m.group(0)
        try:
            return chr(int(tok[2:], 16))
        except ValueError:
            return tok

    return UNICODE_ESCAPE_RE.sub(_repl, s)


def _decode_url_percent(s):
    cur = s
    for _ in range(2):
        nxt = unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def normalize_line_unified(line):
    """统一前置还原单行文本（最多 2 轮直至稳定），处理所有包裹与转义变形。"""
    cur = line
    for _ in range(2):
        nxt = ZERO_WIDTH_RE.sub("", cur)
        nxt = unicodedata.normalize("NFKC", nxt)
        if "&" in nxt:
            nxt = html.unescape(nxt)
        if "\\/" in nxt:
            nxt = nxt.replace("\\/", "/")
        if '\\"' in nxt:
            nxt = nxt.replace('\\"', '"')
        if '""' in nxt:
            nxt = nxt.replace('""', '"')
        if "\\u" in nxt or "\\x" in nxt:
            nxt = _decode_unicode_escapes(nxt)
        if URL_PERCENT_RE.search(nxt):
            nxt = _decode_url_percent(nxt)
        # 剥离可能由转义产生的内部换行，确保单行映射不被破坏
        nxt = nxt.replace("\r", " ").replace("\n", " ")
        if nxt == cur:
            break
        cur = nxt
    return cur


def build_gitleaks_stdin_stream(file_texts):
    """把多文件原始文本展开为 (stdin_text, line_map) 以便一次调用 gitleaks stdin。

    line_map[idx] = (rel_path, original_lineno, transform_tag)
    """
    out_lines = []
    line_map = []

    for rel_path, text in file_texts:
        raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        norm_lines = [normalize_line_unified(ln) for ln in raw_lines]

        for idx, raw_ln in enumerate(raw_lines):
            lineno = idx + 1
            safe_raw = raw_ln.replace("\r", " ").replace("\n", " ")
            out_lines.append(safe_raw)
            line_map.append((rel_path, lineno, "raw", None))

            norm_ln = norm_lines[idx]
            if norm_ln != safe_raw:
                out_lines.append(norm_ln)
                line_map.append((rel_path, lineno, "pre_normalized", None))

            # 相邻两行拼接（覆盖“标签在上一行、值在下一行开头”及换行拆断）
            if idx + 1 < len(norm_lines):
                left = norm_ln.rstrip()
                right = norm_lines[idx + 1].lstrip()
                if left and right:
                    out_lines.append(left + " " + right)
                    line_map.append((rel_path, lineno, "line_join", len(left)))
                    out_lines.append(left + right)
                    line_map.append((rel_path, lineno, "line_join", len(left)))

    return "\n".join(out_lines) + ("\n" if out_lines else ""), line_map


def scan_texts_with_gitleaks(
    file_texts,
    gitleaks_bin=None,
    config_path=None,
    require_gitleaks=True,
    max_decode_depth=5,
):
    """调用 gitleaks stdin 扫描文本集合，并将命中精确映射回 (file, line)。"""
    bin_path = find_gitleaks_binary(gitleaks_bin)
    if not bin_path:
        if require_gitleaks:
            raise PrecheckError(
                "未找到 gitleaks 可执行程序（需安装 v%s 并核对 SHA-256，或通过 --gitleaks-bin / GITLEAKS_BIN 指定路径）；已拒绝打包"
                % GITLEAKS_VERSION
            )
        return []

    cfg_path = config_path or default_gitleaks_config_path()
    if not os.path.isfile(cfg_path):
        raise PrecheckError("gitleaks 规则配置文件不存在：%s" % cfg_path)

    stdin_text, line_map = build_gitleaks_stdin_stream(file_texts)
    if not stdin_text.strip():
        return []

    cmd = [
        bin_path,
        "stdin",
        "--no-banner",
        "--no-color",
        "-l", "error",
        "--redact=100",
        "--max-decode-depth", str(max_decode_depth),
        "-c", cfg_path,
        "-f", "json",
        "-r", "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PrecheckError("执行 gitleaks 扫描失败：%s" % exc)

    # gitleaks 退出码：0=无命中，1=有命中，其他=配置或运行错误
    if proc.returncode not in (0, 1):
        err_msg = (proc.stderr or proc.stdout or "").strip()
        raise PrecheckError("gitleaks 运行异常（退出码 %d）：%s" % (proc.returncode, err_msg))

    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        return []

    try:
        findings = json.loads(raw_out)
    except ValueError as exc:
        raise PrecheckError("无法解析 gitleaks JSON 输出：%s" % exc)

    if not isinstance(findings, list):
        return []

    hits = []
    seen = set()
    for item in findings:
        start_line = int(item.get("StartLine", 1))
        map_idx = max(0, min(start_line - 1, len(line_map) - 1))
        rel_path, orig_lineno, transform_tag, boundary = line_map[map_idx]
        if boundary is not None:
            start_col = int(item.get("StartColumn", 1))
            end_col = int(item.get("EndColumn", 0))
            # gitleaks StartColumn/EndColumn 按字节或字符计，跨界要求起点在边界左侧且终点在边界右侧
            if not (start_col <= boundary < end_col):
                continue
        rule_id = str(item.get("RuleID", "unknown"))
        desc = str(item.get("Description", rule_id))
        key = (rel_path, orig_lineno, "GITLEAKS:" + rule_id)
        if key in seen:
            continue
        seen.add(key)
        hits.append({
            "file": rel_path,
            "line": orig_lineno,
            "rule_id": "GITLEAKS:" + rule_id,
            "engine": "gitleaks",
            "transform": transform_tag,
            "detail": "gitleaks 命中 [%s] %s（通道：%s）" % (rule_id, desc, transform_tag),
        })
    return hits
