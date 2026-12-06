"""gitleaks_engine：固定版本 gitleaks 命令行引擎 + 薄前置还原层 + 精准行号映射。

设计原则（Python 侧仅用标准库调用本地固定版本 gitleaks 可执行文件）：
  1. 固定官方 release 版本（8.30.1）与 SHA-256（MIT 协议，不使用付费 Action），
     每次调用均校验 `gitleaks version` 等于固定版本。
  2. 显式传入 `--gitleaks-bin` 无效时直接报错，绝不悄悄回退到 PATH 或 ~/.local/bin。
  3. 强制传入 `--ignore-gitleaks-allow`，禁用行内 `gitleaks:allow` 注释绕过。
  4. 严格 fail-closed：退出码 1 必须得到非空 JSON 列表，退出码 0 必须得到空 JSON 列表，
     其余（null、{}、空输出、解析失败、超时、退出码 >= 2）一律抛错拒绝。
  5. 前置还原层处理 gitleaks 不覆盖的文本变形：
     - 去零宽字符（U+200B/200C/200D/2060/FEFF）
     - Unicode NFKC 全角转半角
     - HTML 实体还原（&#x..; / &#..; / &amp; 等）
     - JSON 转义斜杠 \\/ 与转义引号 \\"
     - CSV 双引号 ""
     - \\uXXXX / \\xXX 转义还原
     - URL 百分号编码还原（最多 2 轮）
     - 标签与值分两行时拼接（空格拼接 + 直接拼接，位置映射回前一行，并去重同位置命中）
"""

import hashlib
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


def file_sha256(path):
    """计算指定文件的 SHA-256 十六进制摘要。"""
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
    except OSError as exc:
        raise PrecheckError("无法读取文件计算 SHA-256（%s）：%s" % (path, exc))
    return h.hexdigest()


def find_gitleaks_binary(explicit_path=None):
    """按优先级查找 gitleaks 可执行文件。

    若显式传入 explicit_path 且无效或不可执行，直接抛 PrecheckError，
    绝不回退到环境变量、PATH 或 ~/.local/bin。
    """
    if explicit_path is not None and str(explicit_path).strip():
        cand = str(explicit_path).strip()
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
        raise PrecheckError(
            "显式指定的 --gitleaks-bin 无效或不可执行（拒绝回退到默认路径）：%s" % cand
        )

    candidates = []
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


def verify_gitleaks_version(bin_path, expected_version=GITLEAKS_VERSION):
    """核对 gitleaks 可执行文件版本是否等于固定版本，不一致则抛 PrecheckError。"""
    try:
        proc = subprocess.run(
            [bin_path, "version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PrecheckError("校验 gitleaks 版本失败（%s）：%s" % (bin_path, exc))

    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or "").strip()
        raise PrecheckError(
            "校验 gitleaks 版本异常（退出码 %d，路径 %s）：%s"
            % (proc.returncode, bin_path, err_msg)
        )

    raw_ver = (proc.stdout or "").strip()
    actual = raw_ver.lstrip("vV").strip()
    if actual != expected_version:
        raise PrecheckError(
            "gitleaks 版本不匹配（期望 %s，实际 %r，路径 %s）；已拒绝继续"
            % (expected_version, raw_ver, bin_path)
        )
    return actual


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

    line_map[idx] = (rel_path, original_lineno, transform_tag, boundary)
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

    verify_gitleaks_version(bin_path, GITLEAKS_VERSION)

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
        "--ignore-gitleaks-allow",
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

    # 严格 fail-closed：
    # 退出码 0 必须得到空 JSON 列表 []；
    # 退出码 1 必须得到非空 JSON 列表；
    # 其余（退出码 >= 2、空 stdout、null、{}、坏 JSON、超时）一律抛错拒绝。
    if proc.returncode not in (0, 1):
        err_msg = (proc.stderr or proc.stdout or "").strip()
        raise PrecheckError("gitleaks 运行异常（退出码 %d）：%s" % (proc.returncode, err_msg))

    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        raise PrecheckError(
            "gitleaks 输出为空（退出码 %d），按 fail-closed 拒绝放行" % proc.returncode
        )

    try:
        findings = json.loads(raw_out)
    except ValueError as exc:
        raise PrecheckError("无法解析 gitleaks JSON 输出：%s" % exc)

    if not isinstance(findings, list):
        raise PrecheckError(
            "gitleaks JSON 输出格式异常（期望列表，实际 %s），按 fail-closed 拒绝放行"
            % type(findings).__name__
        )

    if proc.returncode == 0 and len(findings) != 0:
        raise PrecheckError(
            "gitleaks 退出码为 0 但返回 %d 条命中，按 fail-closed 拒绝放行" % len(findings)
        )
    if proc.returncode == 1 and len(findings) == 0:
        raise PrecheckError(
            "gitleaks 退出码为 1 但命中列表为空，按 fail-closed 拒绝放行"
        )

    # 分两轮映射：先收集单行命中（raw/pre_normalized），再收集跨行命中（line_join），
    # 若某跨行命中与该行或下一行的单行命中同属同一 (file, rule_id) 则去重，只报 1 行。
    hits = []
    seen = set()
    single_line_hits = set()
    join_candidates = []

    for item in findings:
        if not isinstance(item, dict):
            raise PrecheckError("gitleaks JSON 命中项格式异常（非对象），按 fail-closed 拒绝放行")
        start_line = int(item.get("StartLine", 1))
        map_idx = max(0, min(start_line - 1, len(line_map) - 1))
        rel_path, orig_lineno, transform_tag, boundary = line_map[map_idx]
        if boundary is not None:
            join_candidates.append((item, rel_path, orig_lineno, transform_tag, boundary))
            continue
        rule_id = str(item.get("RuleID", "unknown"))
        desc = str(item.get("Description", rule_id))
        full_rule = "GITLEAKS:" + rule_id
        key = (rel_path, orig_lineno, full_rule)
        if key in seen:
            continue
        seen.add(key)
        single_line_hits.add(key)
        hits.append({
            "file": rel_path,
            "line": orig_lineno,
            "rule_id": full_rule,
            "engine": "gitleaks",
            "transform": transform_tag,
            "detail": "gitleaks 命中 [%s] %s（通道：%s）" % (rule_id, desc, transform_tag),
        })

    for item, rel_path, orig_lineno, transform_tag, boundary in join_candidates:
        start_col = int(item.get("StartColumn", 1))
        end_col = int(item.get("EndColumn", 0))
        if not (start_col <= boundary < end_col):
            continue
        rule_id = str(item.get("RuleID", "unknown"))
        desc = str(item.get("Description", rule_id))
        full_rule = "GITLEAKS:" + rule_id
        # 若前一行或后一行已作为单行命中同一规则，不再重复报 line_join
        if (rel_path, orig_lineno, full_rule) in single_line_hits or (
            rel_path, orig_lineno + 1, full_rule
        ) in single_line_hits:
            continue
        key = (rel_path, orig_lineno, full_rule)
        if key in seen:
            continue
        seen.add(key)
        hits.append({
            "file": rel_path,
            "line": orig_lineno,
            "rule_id": full_rule,
            "engine": "gitleaks",
            "transform": transform_tag,
            "detail": "gitleaks 命中 [%s] %s（通道：%s）" % (rule_id, desc, transform_tag),
        })

    return hits
