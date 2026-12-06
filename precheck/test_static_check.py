"""test-static-check：测试代码静态安全检查（纯只读）。

扫描测试源码（.java / .kt / .groovy / .py）中的沙箱逃逸与越权模式：
  TEST_RUNTIME_EXEC     Runtime.getRuntime().exec / Runtime.exec / 反射调用 Runtime
  TEST_PROCESS_BUILDER  ProcessBuilder / java.lang.ProcessBuilder / subprocess 进程执行
  TEST_NETWORK_SOCKET   Socket / ServerSocket / DatagramSocket / SocketChannel /
                        URL.openStream / URL.openConnection / HttpURLConnection / URLConnection /
                        InetAddress DNS 解析（getByName / getAllByName / getByAddress / isReachable）
  TEST_OUTSIDE_WRITE    工作区外文件写入（绝对路径、父目录穿越 ..、user.home 等）
"""

import json
import os
import re

from .errors import PrecheckError
from .gate_lint import _safe_write_new_file
from .util import to_posix

SCAN_EXTS = {".java", ".kt", ".groovy", ".py"}

RULES = [
    (
        "TEST_RUNTIME_EXEC",
        re.compile(
            r"\bRuntime\s*\.\s*getRuntime\s*\(\s*\)\s*\.\s*exec\b|"
            r"\bRuntime\.exec\b|"
            r"Class\.forName\s*\(\s*[\"']java\.lang\.Runtime[\"']\s*\)"
        ),
        "测试代码禁止调用 Runtime.exec 执行外部进程",
    ),
    (
        "TEST_PROCESS_BUILDER",
        re.compile(
            r"\bnew\s+ProcessBuilder\b|\bjava\.lang\.ProcessBuilder\b|\bProcessBuilder\s*\("
        ),
        "测试代码禁止使用 ProcessBuilder 启动子进程",
    ),
    (
        "TEST_NETWORK_SOCKET",
        re.compile(
            r"\bnew\s+(?:java\.net\.)?(?:Socket|ServerSocket|DatagramSocket)\s*\(|"
            r"\bSocketChannel\.open\s*\(|"
            r"\b(?:java\.net\.)?Socket\b\s+\w+\s*=|"
            r"\bnew\s+(?:java\.net\.)?URL\s*\([^\n]*\)\s*\.\s*(?:openStream|openConnection)\s*\(|"
            r"\.\s*(?:openStream|openConnection)\s*\(|"
            r"\b(?:java\.net\.)?(?:HttpURLConnection|HttpsURLConnection|URLConnection)\b|"
            r"\b(?:java\.net\.)?Inet(?:4|6)?Address\s*\.\s*(?:getByName|getAllByName|getByAddress|getLocalHost)\s*\(|"
            r"\b(?:java\.net\.)?Inet(?:4|6)?Address\b[^\n]*\.\s*(?:isReachable|getHostName|getCanonicalHostName)\s*\(|"
            r"\bnew\s+(?:java\.net\.)?(?:InetSocketAddress|MulticastSocket)\s*\(|"
            r"\b(?:java\.net\.)?InetSocketAddress\s*\.\s*createUnresolved\s*\("
        ),
        "测试代码禁止直接打开底层网络 Socket、URL 网络连接或发起 DNS 解析",
    ),
    (
        "TEST_OUTSIDE_WRITE",
        re.compile(
            r"(?:\bFiles\.write\w*\b|\bnew\s+FileWriter\b|\bnew\s+FileOutputStream\b|\bnew\s+PrintWriter\b|\bnew\s+RandomAccessFile\b|\bopen\s*\()"
            r"[^\n]*(?:"
            r"[\"'](?:/etc/|/tmp/|/var/|/usr/|/home/|[A-Za-z]:\\\\|[A-Za-z]:/|\.\.[/\\])|"
            r"System\.getProperty\s*\(\s*[\"']user\.home[\"']\s*\)|"
            r"os\.path\.expanduser"
            r")"
        ),
        "测试代码禁止向工作区外路径写入文件",
    ),
]


def _strip_comments_preserve_lines(text, ext):
    """去除注释同时严格保留行号，避免注释里的说明文字造成误报。"""
    if ext == ".py":
        out = []
        for line in text.replace("\r\n", "\n").split("\n"):
            if line.lstrip().startswith("#"):
                out.append("")
            else:
                out.append(line)
        return "\n".join(out)
    chars = list(text.replace("\r\n", "\n"))
    n = len(chars)
    i = 0
    in_str = False
    while i < n:
        c = chars[i]
        if in_str:
            if c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            i += 1
            continue
        if c == "/" and i + 1 < n and chars[i + 1] == "/":
            while i < n and chars[i] != "\n":
                chars[i] = " "
                i += 1
            continue
        if c == "/" and i + 1 < n and chars[i + 1] == "*":
            chars[i] = " "
            chars[i + 1] = " "
            i += 2
            while i < n:
                if chars[i] == "*" and i + 1 < n and chars[i + 1] == "/":
                    chars[i] = " "
                    chars[i + 1] = " "
                    i += 2
                    break
                if chars[i] != "\n":
                    chars[i] = " "
                i += 1
            continue
        i += 1
    return "".join(chars)


def scan_test_file(path, rel_path):
    ext = os.path.splitext(path)[1].lower()
    if ext not in SCAN_EXTS:
        return []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
    except OSError as exc:
        raise PrecheckError("无法读取测试文件 %s：%s" % (path, exc))

    cleaned = _strip_comments_preserve_lines(raw, ext)
    hits = []
    for lineno, line in enumerate(cleaned.split("\n"), 1):
        for rule_id, pat, msg in RULES:
            if pat.search(line):
                hits.append({
                    "file": rel_path,
                    "line": lineno,
                    "rule_id": rule_id,
                    "message": msg,
                })
    return hits


def run_test_static_check(paths, output_path, as_json, out_fn):
    files = []
    for p in paths:
        if not os.path.exists(p):
            raise PrecheckError("目标路径不存在：%s" % p)
        if os.path.isfile(p):
            files.append((to_posix(os.path.basename(p)), p))
        else:
            for root, dirs, names in os.walk(p):
                dirs.sort()
                for name in sorted(names):
                    if os.path.splitext(name)[1].lower() in SCAN_EXTS:
                        full = os.path.join(root, name)
                        rel = to_posix(os.path.relpath(full, p))
                        files.append((rel, full))

    hits = []
    for rel, full in files:
        hits.extend(scan_test_file(full, rel))

    passed = len(hits) == 0
    payload = {
        "command": "test-static-check",
        "passed": passed,
        "scanned_files": len(files),
        "hit_count": len(hits),
        "hits": hits,
    }
    if as_json:
        rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    else:
        lines = [
            "test-static-check 结果：%s（扫描文件=%d，命中=%d）"
            % ("PASS" if passed else "FAIL", len(files), len(hits))
        ]
        for h in hits:
            lines.append("  - %s:%d [%s] %s" % (h["file"], h["line"], h["rule_id"], h["message"]))
        rendered = "\n".join(lines)

    if output_path:
        _safe_write_new_file(output_path, rendered + "\n")
    out_fn(rendered)
    return 0 if passed else 1
