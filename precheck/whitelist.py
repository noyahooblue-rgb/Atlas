"""whitelist-check：小改动白名单与禁区核对（纯只读）。

- 默认 --max-files=3、--max-lines=30 仅为占位，支持通过 --config JSON 覆盖。
- 复用 diffstat 的只读 git 逻辑（GIT_OPTIONAL_LOCKS=0、validate_base 防参数注入）。
- 任一命中（未声明改动 / 超过文件数或行数阈值 / 命中禁区模式）即提示自动升级通道并退出 1。
"""

import json
import os

from .diffstat import _git, validate_base
from .errors import PrecheckError
from .gate_lint import _safe_write_new_file
from .util import match_any, to_posix

DEFAULT_MAX_FILES = 3
DEFAULT_MAX_LINES = 30


def default_whitelist_config_path():
    return os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "rules",
        "default_whitelist_config.json",
    )


def load_whitelist_config(path=None):
    target = path or default_whitelist_config_path()
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise PrecheckError("无法读取白名单配置文件 %s：%s" % (target, exc))
    if not isinstance(data, dict):
        raise PrecheckError("白名单配置文件必须为 JSON 对象：%s" % target)
    return data


def _load_declared(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError as exc:
        raise PrecheckError("无法读取声明清单 %s：%s" % (path, exc))
    result = []
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        result.append(to_posix(s).lstrip("./"))
    return result


def _collect_repo_changes(repo_dir, base):
    validate_base(base)
    if not os.path.isdir(repo_dir):
        raise PrecheckError("仓库目录不存在：%s" % repo_dir)

    rc, out, err = _git(repo_dir, ["diff", "--numstat", "%s^{tree}" % base])
    if rc != 0:
        raise PrecheckError("git diff 失败：%s" % err)

    files = {}
    for line in out.decode("utf-8", errors="replace").splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        added = 0 if parts[0] == "-" else int(parts[0])
        deleted = 0 if parts[1] == "-" else int(parts[1])
        rel = to_posix(parts[2]).lstrip("./")
        files[rel] = added + deleted

    rc2, out2, err2 = _git(repo_dir, ["status", "--porcelain", "-uall"])
    if rc2 != 0:
        raise PrecheckError("git status 失败：%s" % err2)
    for line in out2.decode("utf-8", errors="replace").splitlines():
        if line.startswith("?? "):
            rel = to_posix(line[3:].strip().strip("\"")).lstrip("./")
            full = os.path.join(repo_dir, *rel.split("/"))
            if os.path.isfile(full):
                try:
                    with open(full, "rb") as fh:
                        cnt = fh.read().count(b"\n") + 1
                except OSError:
                    cnt = 0
                files[rel] = max(files.get(rel, 0), cnt)
    return files


def run_whitelist_check(repo_dir, declared_path, base, config_path,
                        max_files_override, max_lines_override,
                        output_path, as_json, out_fn):
    cfg = load_whitelist_config(config_path)
    max_files = max_files_override if max_files_override is not None else int(cfg.get("max_files", DEFAULT_MAX_FILES))
    max_lines = max_lines_override if max_lines_override is not None else int(cfg.get("max_lines", DEFAULT_MAX_LINES))
    forbidden = list(cfg.get("forbidden_patterns", []))

    declared = _load_declared(declared_path)
    changed = _collect_repo_changes(repo_dir, base or "HEAD")

    undeclared = sorted(f for f in changed if f not in declared and not match_any(f, declared))
    forbidden_hits = sorted(f for f in changed if match_any(f, forbidden))
    total_files = len(changed)
    total_lines = sum(changed.values())

    reasons = []
    if undeclared:
        reasons.append("存在白名单外越界改动（%d 个）：%s" % (len(undeclared), ", ".join(undeclared)))
    if forbidden_hits:
        reasons.append("命中禁区文件（须升级通道）：%s" % ", ".join(forbidden_hits))
    if total_files > max_files:
        reasons.append("改动文件数 %d 超过小改动阈值 %d（须升级通道）" % (total_files, max_files))
    if total_lines > max_lines:
        reasons.append("改动总行数 %d 超过小改动阈值 %d（须升级通道）" % (total_lines, max_lines))

    passed = len(reasons) == 0
    payload = {
        "command": "whitelist-check",
        "passed": passed,
        "upgrade_required": not passed,
        "base": base or "HEAD",
        "thresholds": {"max_files": max_files, "max_lines": max_lines},
        "total_files": total_files,
        "total_lines": total_lines,
        "changed_files": changed,
        "undeclared": undeclared,
        "forbidden_hits": forbidden_hits,
        "reasons": reasons,
    }

    if as_json:
        rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    else:
        lines = [
            "whitelist-check 结果：%s（文件=%d/%d，行数=%d/%d）"
            % ("PASS" if passed else "FAIL（须升级通道）",
               total_files, max_files, total_lines, max_lines)
        ]
        for r in reasons:
            lines.append("  - %s" % r)
        rendered = "\n".join(lines)

    if output_path:
        _safe_write_new_file(output_path, rendered + "\n")
    out_fn(rendered)
    return 0 if passed else 1
