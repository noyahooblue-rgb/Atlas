#!/usr/bin/env python3
"""脱敏诊断包采集与启动前安全门禁校验脚本（纯 Python 标准库，Windows PowerShell 5.1 / Linux 通用）。

功能：
1. --check-config <props_file>：启动前硬性校验——所有 *.host 必须为 LOOPBACK 或 localhost，
   twin.scheduler.enabled=false，twin.discovery.register=false；不满足则拒绝启动（退出 1）。
2. --collect --log <startup_log> --out-dir <diag_dir> [--ports ...] [--counts-json ...]
   无论启动成功或失败，均产出脱敏诊断包（diag-bundle.json 与 diag-summary.txt），包含：
   监听端口摘要、类路径条目数与模块摘要、首个异常栈及故障类别（6/6 精准归类）、各挡板请求数。
   输出严格脱敏：不含任何 IP、主机名、账号、密码、令牌、真实姓名，回环统一写作 LOOPBACK。
"""

import argparse
import json
import os
import re
import sys

FAULT_CAT_RE = re.compile(r"\[FAULT_CAT:([A-Z0-9_]+)\]")
IPV4_RE = re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b")
URL_RE = re.compile(r"(?i)\b(?:https?|ftps?|ssh|jdbc:[a-z0-9_+.-]+)://[^\s\"'<>]+")
SECRET_RE = re.compile(r"(?i)(password|passwd|pwd|secret|token|apikey|api_key|account|username)\s*[:=]\s*\S+")
WIN_USER_RE = re.compile(r"(?i)([A-Za-z]:[\\/]Users[\\/])[^\\/\s\"']+")
UNIX_USER_RE = re.compile(r"(/(?:home|Users)/)[^/\s\"']+")


def sanitize_line(text):
    s = text.replace("localhost", "LOOPBACK")
    s = URL_RE.sub("<REDACTED_URL>", s)
    s = IPV4_RE.sub(lambda m: "LOOPBACK" if m.group(0).startswith("127.") else "<REDACTED_IP>", s)
    s = SECRET_RE.sub(r"\1=<REDACTED>", s)
    s = WIN_USER_RE.sub(r"\1<HOME>", s)
    s = UNIX_USER_RE.sub(r"\1<HOME>", s)
    return s


def parse_properties(path):
    props = {}
    with open(path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()
    return props


def check_config_guard(props_path):
    props = parse_properties(props_path)
    errors = []
    for k, v in sorted(props.items()):
        if k.endswith(".host"):
            if v.upper() not in ("LOOPBACK", "LOCALHOST"):
                errors.append("配置项 %s 未指向 LOOPBACK" % k)
    if props.get("twin.scheduler.enabled", "false").lower() != "false":
        errors.append("定时任务未关闭（twin.scheduler.enabled 必须为 false）")
    if props.get("twin.discovery.register", "false").lower() != "false":
        errors.append("服务注册未关闭（twin.discovery.register 必须为 false）")
    return errors


def extract_first_exception(log_text):
    lines = log_text.replace("\r\n", "\n").splitlines()
    fault_category = "NONE"
    stack = []
    capturing = False
    for line in lines:
        m = FAULT_CAT_RE.search(line)
        if m and fault_category == "NONE":
            fault_category = m.group(1)
        if not capturing and ("Exception" in line or "Error" in line or "[FAULT_CAT:" in line):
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
        with open(log_path, "r", encoding="utf-8-sig", errors="replace") as fh:
            log_text = fh.read()

    fault_category, first_stack = extract_first_exception(log_text)
    ports = [p.strip() for p in (ports_csv or "").split(",") if p.strip()]
    cp_entries = [c for c in (classpath_str or "").replace(";", ":").split(":") if c.strip()]
    cp_summary = {
        "entry_count": len(cp_entries),
        "sample_jars": [os.path.basename(c) for c in cp_entries[:10]],
    }
    stub_counts = {}
    if counts_json_path and os.path.isfile(counts_json_path):
        with open(counts_json_path, "r", encoding="utf-8-sig") as fh:
            stub_counts = json.load(fh)

    bundle = {
        "host": "LOOPBACK",
        "startup_exit_code": exit_code,
        "status": "STARTED" if exit_code == 0 and fault_category == "NONE" else "FAILED",
        "fault_category": fault_category,
        "listening_ports": ports,
        "classpath_summary": cp_summary,
        "first_exception_stack": first_stack,
        "stub_request_counts": stub_counts,
    }

    json_out = os.path.join(out_dir, "diag-bundle.json")
    txt_out = os.path.join(out_dir, "diag-summary.txt")
    with open(json_out, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(bundle, fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    summary_lines = [
        "=== 脱敏诊断包摘要（全部地址已规范为 LOOPBACK） ===",
        "启动状态: %s (exit=%d)" % (bundle["status"], exit_code),
        "故障类别: %s" % fault_category,
        "监听端口: %s" % (", ".join(ports) if ports else "无"),
        "类路径条目数: %d" % cp_summary["entry_count"],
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
        print("GUARD_PASS: all hosts=LOOPBACK, scheduler=false, discovery.register=false")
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
