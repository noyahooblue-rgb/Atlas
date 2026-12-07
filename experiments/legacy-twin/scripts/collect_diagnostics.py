#!/usr/bin/env python3
"""脱敏诊断包采集与启动前安全门禁校验脚本（纯 Python 标准库，Windows PowerShell 5.1 / Linux 通用）。

功能：
1. --check-config <props_file>：启动前安全门禁（fail-closed）：
   - 优先直接调用 Java 唯一事实源 `com.demo.legacytwin.common.SafetyConfigValidator`；
   - 若尚未编译 Java 类文件，则回退到与 Java `Properties` 完全一致的 fail-closed Python 解析与校验
     （支持 = / : / 空白分隔符、# / ! 注释，覆盖 .host/.hostname/.address/.addr/.url/.uri/.endpoint/.server/.broker/.target，
     且 twin.scheduler.enabled / twin.discovery.register 仅在去空白后严格为 false 时放行）。
2. --collect --log <startup_log> --out-dir <diag_dir> [--ports ...] [--counts-json ...]
   无论启动成功或失败，均自动识别日志编码（UTF-8 / UTF-8-BOM / UTF-16LE / UTF-16BE），
   仅对真实异常栈或 [FAULT_CAT:...] / [ERROR] 归类，不误把 Maven "Errors: 0" 当异常。
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(SCRIPT_DIR)

FAULT_CAT_RE = re.compile(r"\[FAULT_CAT:([A-Z0-9_]+)\]")
EXCEPTION_TRIGGER_RE = re.compile(
    r"(\[FAULT_CAT:[A-Z0-9_]+\]|\[ERROR\]|^\s*Caused by:|^\s*Exception in thread\b|\b[A-Za-z0-9_$.]+(?:Exception|Error)\s*:)"
)
IPV4_RE = re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b")
URL_RE = re.compile(r"(?i)\b(?:https?|ftps?|ssh|jdbc:[a-z0-9_+.-]+)://[^\s\"'<>]+")
SECRET_RE = re.compile(r"(?i)(password|passwd|pwd|secret|token|apikey|api_key|account|username)\s*[:=]\s*\S+")
WIN_USER_RE = re.compile(r"(?i)([A-Za-z]:[\\/]Users[\\/])[^\\/\s\"']+")
UNC_PATH_RE = re.compile(r"\\\\[^\\/\s\"':<>|]+\\[^\\/\s\"':<>|]+(?:[\\/][^\s\"':<>|]+)*")
WIN_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"':<>|]+")
UNIX_USER_RE = re.compile(r"(/(?:home|Users)/)[^/\s\"']+")
PS_WRAPPER_DROP_RE = re.compile(
    r"^\s*(?:At\s+\S+.*\bchar:\d+|(?:\+\s*)?CategoryInfo\s*:|(?:\+\s*)?FullyQualifiedErrorId\s*:|\+\s+&|\+\s+~+\s*$)"
)
PS_JAVA_PREFIX_RE = re.compile(r"^\s*java(?:\.exe)?\s*:\s*")

LOOPBACK_HOSTS = {"loopback", "localhost", "127.0.0.1", "::1", "[::1]"}
HOST_KEY_SUFFIXES = (
    ".host", ".hostname", ".address", ".addr", ".url", ".uri",
    ".endpoint", ".server", ".servers", ".broker", ".brokers", ".target",
)
HOST_KEY_EXACT = {
    "host", "hostname", "address", "addr", "url", "uri", "endpoint", "server", "broker", "target"
}


def _replace_with_path_basename(match):
    raw = match.group(0).rstrip(".,;)]}")
    suffix = match.group(0)[len(raw):]
    parts = [seg for seg in re.split(r"[\\/]+", raw) if seg]
    fname = parts[-1] if parts else "file"
    return "<PATH>/" + fname + suffix


def sanitize_line(text):
    s = text.replace("localhost", "LOOPBACK")
    s = URL_RE.sub("<REDACTED_URL>", s)
    s = IPV4_RE.sub(lambda m: "LOOPBACK" if m.group(0).startswith("127.") else "<REDACTED_IP>", s)
    s = SECRET_RE.sub(r"\1=<REDACTED>", s)
    s = UNC_PATH_RE.sub(_replace_with_path_basename, s)
    s = WIN_DRIVE_PATH_RE.sub(_replace_with_path_basename, s)
    s = UNIX_USER_RE.sub(r"\1<HOME>", s)
    return s


def read_text_auto_encoding(path):
    """按 BOM（含 UTF-16LE/BE 与 UTF-8-SIG）及无 BOM UTF-16 特征自动解码，兼容 PowerShell 5.1 输出。"""
    with open(path, "rb") as fh:
        raw = fh.read()
    if raw.startswith(b"\xff\xfe"):
        return raw.decode("utf-16", errors="replace")
    if raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    # 无 BOM UTF-16LE 启发式检测（如某些 Windows 重定向场景）
    if len(raw) >= 4 and b"\x00" in raw[:64]:
        even_nulls = sum(1 for i in range(0, min(len(raw), 64), 2) if raw[i] == 0)
        odd_nulls = sum(1 for i in range(1, min(len(raw), 64), 2) if raw[i] == 0)
        if odd_nulls > even_nulls * 2:
            return raw.decode("utf-16-le", errors="replace")
        if even_nulls > odd_nulls * 2:
            return raw.decode("utf-16-be", errors="replace")
    return raw.decode("utf-8", errors="replace")


def parse_properties(path):
    """兼容 Java java.util.Properties.load() 的解析器：支持 =、:、空白分隔符以及 #/! 注释。"""
    props = {}
    text = read_text_auto_encoding(path)
    for raw in text.replace("\r\n", "\n").splitlines():
        line = raw.lstrip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        key_chars = []
        i = 0
        n = len(line)
        escaped = False
        while i < n:
            ch = line[i]
            if escaped:
                key_chars.append(ch)
                escaped = False
                i += 1
                continue
            if ch == "\\":
                escaped = True
                i += 1
                continue
            if ch in ("=", ":", " ", "\t", "\f"):
                break
            key_chars.append(ch)
            i += 1
        key = "".join(key_chars).strip()
        # 跳过空白与至多一个 = 或 :
        while i < n and line[i] in (" ", "\t", "\f"):
            i += 1
        if i < n and line[i] in ("=", ":"):
            i += 1
            while i < n and line[i] in (" ", "\t", "\f"):
                i += 1
        val = line[i:].strip()
        if key:
            props[key] = val
    return props


def is_host_like_key(key):
    lower = (key or "").strip().lower()
    if lower in HOST_KEY_EXACT:
        return True
    return any(lower.endswith(sfx) for sfx in HOST_KEY_SUFFIXES)


def _strip_port(host_port):
    if host_port.startswith("["):
        close = host_port.find("]")
        if close < 0:
            return None
        after = host_port[close + 1:]
        if after and not re.match(r"^:\d+$", after):
            return None
        return host_port[: close + 1]
    if host_port == "::1":
        return "::1"
    colon = host_port.find(":")
    if colon < 0:
        return host_port
    if host_port.find(":", colon + 1) >= 0:
        return None
    port_str = host_port[colon + 1:]
    if not port_str.isdigit():
        return None
    return host_port[:colon]


def is_loopback_value(raw_val):
    if raw_val is None:
        return False
    val = raw_val.strip()
    if not val:
        return False
    if val.lower() in LOOPBACK_HOSTS:
        return True
    if "@" in val:
        return False
    if "://" in val:
        parsed = urllib.parse.urlparse(val)
        if parsed.username or parsed.password:
            return False
        host = (parsed.hostname or "").lower()
        return host in LOOPBACK_HOSTS
    for part in val.split(","):
        item = part.strip()
        if not item:
            return False
        host_only = _strip_port(item)
        if not host_only or host_only.lower() not in LOOPBACK_HOSTS:
            return False
    return True


def check_config_guard_python(props_path):
    """与 Java SafetyConfigValidator 完全等价的 fail-closed Python 校验。"""
    props = parse_properties(props_path)
    errors = []
    for k, v in sorted(props.items()):
        if is_host_like_key(k):
            if not is_loopback_value(v):
                errors.append("安全门禁拒绝启动：配置项 %s 未指向本机回环（LOOPBACK）" % k)
    if props.get("twin.scheduler.enabled", "false").strip().lower() != "false":
        errors.append("安全门禁拒绝启动：twin.scheduler.enabled 必须显式为 false")
    if props.get("twin.discovery.register", "false").strip().lower() != "false":
        errors.append("安全门禁拒绝启动：twin.discovery.register 必须显式为 false")
    return errors


def check_config_guard(props_path, prefer_java=True):
    """启动前安全门禁：优先调用 Java 单一事实源 SafetyConfigValidator，不可用时回退等价 Python 校验。"""
    if not os.path.isfile(props_path):
        return ["安全门禁拒绝启动：配置文件不存在: %s" % props_path]

    common_classes = os.path.join(ROOT_DIR, "demo-common", "target", "classes")
    validator_class = os.path.join(
        common_classes, "com", "demo", "legacytwin", "common", "SafetyConfigValidator.class"
    )
    if prefer_java and shutil.which("java") and os.path.isfile(validator_class):
        proc = subprocess.run(
            ["java", "-cp", common_classes, "com.demo.legacytwin.common.SafetyConfigValidator", props_path],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode == 0:
            return []
        lines = [ln.strip() for ln in (proc.stderr or proc.stdout).splitlines() if ln.strip()]
        return lines or ["安全门禁拒绝启动：Java SafetyConfigValidator 校验失败（exit=%d）" % proc.returncode]

    return check_config_guard_python(props_path)


def extract_first_exception(log_text):
    lines = log_text.replace("\r\n", "\n").splitlines()
    fault_category = "NONE"
    stack = []
    capturing = False
    for raw_line in lines:
        if PS_WRAPPER_DROP_RE.match(raw_line):
            continue
        line = PS_JAVA_PREFIX_RE.sub("", raw_line)
        if not line.strip():
            continue
        m = FAULT_CAT_RE.search(line)
        if m and fault_category == "NONE":
            fault_category = m.group(1)
        if not capturing and EXCEPTION_TRIGGER_RE.search(line):
            capturing = True
        if capturing:
            stack.append(sanitize_line(line))
            if len(stack) >= 20:
                break
    return fault_category, stack


def collect_bundle(log_path, out_dir, ports_csv, classpath_str, counts_json_path, exit_code):
    os.makedirs(out_dir, exist_ok=True)
    log_text = ""
    if log_path and os.path.isfile(log_path):
        log_text = read_text_auto_encoding(log_path)

    fault_category, first_stack = extract_first_exception(log_text)
    ports = [p.strip() for p in (ports_csv or "").split(",") if p.strip()]
    cp_entries = [c for c in (classpath_str or "").replace(";", ":").split(":") if c.strip()]
    cp_summary = {
        "entry_count": len(cp_entries),
        "sample_jars": [os.path.basename(c) for c in cp_entries[:10]],
    }
    stub_counts = {}
    counts_unavailable = False
    if counts_json_path and os.path.isfile(counts_json_path):
        try:
            loaded = json.loads(read_text_auto_encoding(counts_json_path))
            if isinstance(loaded, dict):
                if loaded.get("counts_unavailable"):
                    counts_unavailable = True
                stub_counts = loaded
            else:
                counts_unavailable = True
                stub_counts = {"counts_unavailable": True}
        except ValueError:
            counts_unavailable = True
            stub_counts = {"counts_unavailable": True}

    bundle = {
        "host": "LOOPBACK",
        "startup_exit_code": exit_code,
        "status": "STARTED" if exit_code == 0 and fault_category == "NONE" else "FAILED",
        "fault_category": fault_category,
        "listening_ports": ports,
        "classpath_summary": cp_summary,
        "first_exception_stack": first_stack,
        "stub_request_counts": stub_counts,
        "counts_unavailable": counts_unavailable,
    }

    json_out = os.path.join(out_dir, "diag-bundle.json")
    txt_out = os.path.join(out_dir, "diag-summary.txt")
    with open(json_out, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(bundle, fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    summary_lines = [
        "=== 脱敏诊断包摘要（仅覆盖已知回环/IP/URL/凭据键/绝对路径规则脱敏） ===",
        "启动状态: %s (exit=%d)" % (bundle["status"], exit_code),
        "故障类别: %s" % fault_category,
        "监听端口: %s" % (", ".join(ports) if ports else "无"),
        "类路径条目数: %d" % cp_summary["entry_count"],
        "挡板计数可用: %s" % ("否 (counts_unavailable)" if counts_unavailable else "是"),
        "挡板请求计数: %s" % json.dumps(stub_counts, ensure_ascii=False, sort_keys=True),
        "首个异常栈:",
    ] + (["  " + ln for ln in first_stack] if first_stack else ["  无"])

    with open(txt_out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(summary_lines) + "\n")

    return bundle


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description="启动前安全检查与脱敏诊断包采集")
    p.add_argument("--check-config", default=None, help="校验 demo-twin.properties 安全性")
    p.add_argument("--collect", action="store_true", help="采集脱敏诊断包")
    p.add_argument("--log", default=None, help="启动日志路径")
    p.add_argument("--out-dir", default="diagnostics", help="诊断包输出目录")
    p.add_argument("--ports", default="18080,19001,19002,19003,19004,19005,19006,19007")
    p.add_argument("--classpath", default="")
    p.add_argument("--counts-json", default=None)
    p.add_argument("--exit-code", type=int, default=0)
    args = p.parse_args(argv)

    if args.check_config:
        errs = check_config_guard(args.check_config)
        if errs:
            for e in errs:
                sys.stderr.write("GUARD_BLOCK: %s\n" % e)
            return 1
        print("GUARD_PASS: all host-like keys=LOOPBACK, scheduler=false, discovery.register=false")
        return 0

    if args.collect:
        bundle = collect_bundle(
            args.log, args.out_dir, args.ports, args.classpath, args.counts_json, args.exit_code
        )
        print("DIAG_BUNDLE_READY status=%s fault_category=%s" % (bundle["status"], bundle["fault_category"]))
        return 0

    p.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
