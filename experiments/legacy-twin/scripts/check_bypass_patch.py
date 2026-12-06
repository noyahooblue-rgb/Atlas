#!/usr/bin/env python3
"""防误提交检查脚本：扫描工作区是否残留绕过安全的本地启动补丁（不占用 core.hooksPath）。

可作为人工提交前核对命令或智能体 before_tool_call 钩子规则调用。
"""

import os
import re
import sys
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BYPASS_PATTERNS = [
    ("BYPASS_MARKER", re.compile(r"BYPASS_SECURITY_PATCH|DO_NOT_COMMIT_BYPASS")),
    ("SKIP_AUTH_ANNOTATION", re.compile(r"@BypassAuth|skipSecurityCheck\s*=\s*true|disableAuth\s*=\s*true")),
    ("TRUST_ALL_TLS", re.compile(r"TrustAllCerts|X509TrustManager.*checkServerTrusted\s*\([^)]*\)\s*\{\s*\}")),
    ("FAULT_SWITCH_ENABLED", re.compile(r"^\s*fault\.bypass\.validation\s*=\s*true\s*$")),
]

SCAN_EXTS = {".java", ".properties", ".xml", ".yml", ".yaml", ".ps1", ".sh"}


def scan_dir(root_dir):
    hits = []
    for root, dirs, files in os.walk(root_dir):
        dirs[:] = [d for d in sorted(dirs) if d not in (".git", "target", "diagnostics", "__pycache__")]
        for name in sorted(files):
            if os.path.splitext(name)[1].lower() not in SCAN_EXTS:
                continue
            full = os.path.join(root, name)
            rel = os.path.relpath(full, root_dir).replace("\\", "/")
            with open(full, "r", encoding="utf-8", errors="replace") as fh:
                for lineno, line in enumerate(fh, 1):
                    for rid, pat in BYPASS_PATTERNS:
                        if pat.search(line):
                            hits.append((rel, lineno, rid))
    return hits


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "."
    found = scan_dir(target)
    if found:
        print("BYPASS_CHECK_FAIL: 发现疑似安全绕过补丁（禁止提交）：")
        for rel, ln, rid in found:
            print("  - %s:%d [%s]" % (rel, ln, rid))
        sys.exit(1)
    print("BYPASS_CHECK_PASS: 未发现安全绕过补丁")
    sys.exit(0)
