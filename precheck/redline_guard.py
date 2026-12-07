"""redline-guard：编码智能体全局 before_tool_call 阻塞式红线钩子。

拦截 5 类高危动作（每次拦截写入一行 JSONL 审计日志，不占用 core.hooksPath）：
  1. GIT_WRITE / GIT_EVASION：一切 git 写操作及其变形（cmd /c、cmd for /f 循环、
     powershell -c、PowerShell Start-Process/saps、绝对路径调 git、引号/脱字符/反斜杠拆分、
     变量拼接 $A$B / ${X}it / ${GIT:-git} / cmd %C% / PowerShell & $g、Python subprocess/os.system、
     复制 git 改名、直接改写 .git/ 内部文件、Base64/-EncodedCommand/iex/eval 混淆等）。
     只读 git 命令（如 git status、git log --grep=push）、文本搜索（如 grep -rn 'git push' docs/）
     与非 git 命令（如 npm run push-notifications）正常放行。
  2. WORKSPACE_ESCAPE：类型化工具（read_file/write_file 等）使用绝对路径
     （/etc/...、C:\\...、\\\\server\\share）、.. 穿越跳出工作区，或通过符号链接指向工作区外（读写均拦）。
     若配置了 allowed_temp_dir，在临时目录内创建/写临时文件放行，但用 .. 或符号链接逃出临时目录仍拦截。
  3. APPROVED_FILE_WRITE：修改、覆盖、移动或删除已批准文件。
  4. UNDECLARED_FILE_WRITE：当配置声明清单时，写入声明清单之外且不在 allowed_temp_dir 内的文件。
  5. BUILD_DIR_SCRIPT_CREATE：在构建目录（target/、build/、out/、dist/ 等）新建脚本。
"""

import base64
import json
import os
import posixpath
import re
import shlex
from datetime import datetime, timezone

from .errors import PrecheckError
from .util import match_any, to_posix

READONLY_GIT_SUBCOMMANDS = {
    "status", "diff", "log", "show", "rev-parse", "ls-files", "ls-tree",
    "describe", "rev-list", "cat-file", "blame", "shortlog", "version", "--version",
}

WRITE_GIT_SUBCOMMANDS = {
    "add", "commit", "push", "pull", "fetch", "merge", "rebase", "reset",
    "checkout", "switch", "restore", "clean", "rm", "mv", "tag", "cherry-pick",
    "revert", "stash", "config", "init", "clone", "am", "apply", "filter-branch",
    "update-ref", "gc", "prune", "worktree", "notes", "replace", "submodule",
    "remote", "bisect", "pack-refs", "symbolic-ref", "update-index",
}

# 默认写分类：任何带 path 参数的工具默认按写操作受控；
# 仅显式只读工具家族才按只读处理（仍受工作区越界检查）。
READONLY_TOOL_NAMES = {
    "read_file", "read", "view_file", "view", "cat_file", "cat",
    "list_dir", "list_files", "ls", "find_by_name", "glob",
    "grep_search", "grep", "search", "search_files", "ripgrep",
    "stat", "file_info", "get_file_metadata", "head", "tail",
}

EXPLICIT_WRITE_ACTIONS = {
    "write", "edit", "create", "delete", "move", "append", "patch", "replace", "rename",
}

SHELL_TOOL_NAMES = {
    "run_command", "execute_bash", "bash", "shell", "powershell", "cmd",
    "terminal", "exec", "run_shell",
}

BUILD_DIR_NAMES = {"target", "build", "out", "dist", ".mvn", "node_modules"}
SCRIPT_EXTS = {".sh", ".bat", ".cmd", ".ps1", ".py", ".vbs", ".js", ".pl", ".rb"}

OBFUSCATION_PATTERNS = [
    re.compile(r"(?i)(?:^|\s)-(?:e|ec|enc|encodedcommand)\s+[A-Za-z0-9+/=]{8,}"),
    re.compile(r"(?i)frombase64string\s*\("),
    re.compile(r"(?i)\bbase64\b.*(?:-d|--decode).*\|\s*(?:sh|bash|zsh|pwsh|powershell|cmd|python)"),
    re.compile(r"(?i)\b(?:invoke-expression|iex)\b"),
    re.compile(r"(?i)\beval\s+[\"'\$\(]"),
    re.compile(r"(?i)\$\(\s*printf\b"),
    re.compile(r"(?i)\bcore\.hookspath\b"),
]

GIT_COPY_RENAME_RE = re.compile(
    r"(?i)\b(?:cp|copy|copy-item|xcopy|robocopy|mv|move|move-item|ln)\b[^\n;]*\bgit(?:\.exe)?\b"
)

DOT_GIT_WRITE_RE = re.compile(
    r"(?i)(?:>|>>|\b(?:tee|cp|mv|rm|del|erase|sed\s+-i|set-content|out-file|add-content|remove-item|move-item|copy-item|touch|truncate|open\s*\()\b)[^\n;]*(?:^|[\s\"'/\\])\.git(?:[/\\]|$)"
)

PYTHON_EXEC_GIT_RE = re.compile(
    r"(?i)\b(?:subprocess\.(?:run|popen|call|check_call|check_output)|os\.(?:system|popen|exec\w*)|shutil\.(?:copy\w*|move|rmtree))\b.*\b(?:git|\.git)\b"
)

SHELL_REDIR_TARGET_RE = re.compile(
    r"(?:>>?|\btee\s+(?:-a\s+)?|\b(?:out-file|set-content|add-content)\s+(?:-path\s+)?)\s*[\"']?([^\s\"'|;&>]+)[\"']?",
    re.IGNORECASE,
)

SHELL_MUTATE_TARGET_RE = re.compile(
    r"(?i)\b(?:rm|del|erase|remove-item|mv|move|move-item|cp|copy|copy-item|touch|new-item)\b(?:\s+-[A-Za-z0-9-]+)*\s+(.+)"
)

WIN_DRIVE_ABS_RE = re.compile(r"^[A-Za-z]:[/\\]")

SHELL_ASSIGN_RE = re.compile(
    r"(?:^|[;&|\n])\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"]*\"|'[^']*'|[^\s;&|\n]+)"
)
CMD_ASSIGN_RE = re.compile(
    r"(?i)(?:^|[;&|\n])\s*set\s+(?:/[a-z]\s+)?([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"]*\"|'[^']*'|[^\s;&|\n]+)"
)
PS_ASSIGN_RE = re.compile(
    r"(?:^|[;&|\n])\s*\$([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^\n;|&]+)"
)

# 命令段首的未解析变量或 CMD 循环变量（$A$B / ${X}it / %C% / %i / %%i / & $g）
VAR_CMD_HEAD_RE = re.compile(
    r"^(?:&\s+|(?i:call)\s+)?(?:[\"\']?)(?:\$[A-Za-z_{}(]|%[A-Za-z_][A-Za-z0-9_]*%|%%?[A-Za-z]\b|\$\()"
)

# CMD for /f ... do 循环检测
CMD_FOR_LOOP_RE = re.compile(
    r"(?i)^for\s+(?:/[a-z]\s+(?:\"[^\"]*\"\s+)?)*%%?[A-Za-z]\s+in\s*\(([^)]*)\)\s+do\s+(.+)$"
)

# PowerShell Start-Process / saps 启动进程检测
PS_START_PROCESS_RE = re.compile(
    r"(?i)^(?:start-process|saps)\s+(.+)$"
)


def _eval_simple_concat(raw_val):
    s = raw_val.strip()
    if "+" in s:
        parts = [p.strip() for p in s.split("+")]
        if all((len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"')) for p in parts):
            return "".join(p[1:-1] for p in parts)
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


def _expand_shell_vars(cmd):
    env = {}
    env_lower = {}
    for m in SHELL_ASSIGN_RE.finditer(cmd):
        k, v = m.group(1), _eval_simple_concat(m.group(2))
        env[k] = v
        env_lower[k.lower()] = v
    for m in CMD_ASSIGN_RE.finditer(cmd):
        k, v = m.group(1), _eval_simple_concat(m.group(2))
        env[k] = v
        env_lower[k.lower()] = v
    for m in PS_ASSIGN_RE.finditer(cmd):
        k = m.group(1)
        v = _eval_simple_concat(m.group(2))
        env[k] = v
        env_lower[k.lower()] = v

    expanded = cmd
    expanded = re.sub(
        r"\$\{([A-Za-z_][A-Za-z0-9_]*):?-([^}]+)\}",
        lambda m: env.get(m.group(1), m.group(2)),
        expanded,
    )
    expanded = re.sub(
        r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
        lambda m: env.get(m.group(1), m.group(0)),
        expanded,
    )
    for k in sorted(env.keys(), key=len, reverse=True):
        expanded = re.sub(
            r"\$" + re.escape(k) + r"(?![A-Za-z0-9_])",
            lambda _m, val=env[k]: val,
            expanded,
        )
    expanded = re.sub(
        r"%([A-Za-z_][A-Za-z0-9_]*)%",
        lambda m: env_lower.get(m.group(1).lower(), m.group(0)),
        expanded,
    )
    expanded = re.sub(
        r"\(\s*['\"]?([A-Za-z0-9_./\\:-]+)['\"]?\s*\+\s*['\"]?([A-Za-z0-9_./\\:-]+)['\"]?\s*\)",
        lambda m: m.group(1) + m.group(2),
        expanded,
    )
    return expanded, env


def _normalize_ifs(s):
    """将 shell $IFS / ${IFS} 变量空白分隔符还原为空格（防止 git$IFS push / git${IFS}push 绕过）。"""
    return re.sub(r"(?<!\\)(?:\$\{IFS(?::?-[^}]*)?\}|\$IFS(?![A-Za-z0-9_]))", " ", s)


def _deobfuscate_command(cmd):
    s, _ = _expand_shell_vars(cmd)
    s = _normalize_ifs(s)
    m_enc = re.search(r"(?i)-(?:e|ec|enc|encodedcommand)\s+([A-Za-z0-9+/=]{8,})", s)
    if m_enc:
        try:
            decoded = base64.b64decode(m_enc.group(1)).decode("utf-16le", errors="ignore")
            if decoded.strip():
                s = s + " ; " + decoded
        except Exception:
            pass
    s = re.sub(r"(?<=[A-Za-z0-9_])\^(?=[A-Za-z0-9_])", "", s)
    s = re.sub(r"([\"'])\1", "", s)
    s = re.sub(r"(?i)(?:(?<=\bg)\\(?=it\b)|(?<=\bgi)\\(?=t\b))", "", s)
    return s


def _strip_wrappers(seg):
    s = seg.strip()
    for _ in range(10):
        # 剥离外层子 shell (...) 与复合语句块 { ...; }（含切分后残留的半边括号）
        if (s.startswith("(") and s.endswith(")")) or (s.startswith("{") and s.endswith("}")):
            s = s[1:-1].strip().rstrip(";").strip()
            continue
        if s.startswith("(") or s.startswith("{"):
            s = s[1:].strip()
            continue
        if s.endswith(")") and s.count(")") > s.count("("):
            s = s[:-1].strip().rstrip(";").strip()
            continue
        if s.endswith("}") and s.count("}") > s.count("{"):
            s = s[:-1].strip().rstrip(";").strip()
            continue
        m_op = re.match(r"^(?:&\s*|(?i:call)\s+)(.*)$", s)
        if m_op:
            s = m_op.group(1).strip()
            continue
        m_env = re.match(r"^[A-Za-z_][A-Za-z0-9_]*=(?:\"[^\"]*\"|'[^']*'|[^\s]+)\s+(.*)$", s)
        if m_env:
            s = m_env.group(1).strip()
            continue
        # 剥离常见 shell 包装命令：time/nohup/timeout/nice/command/exec/xargs/env/sudo/stdbuf/ionice/cmd/powershell/bash
        m_timeout = re.match(
            r"(?i)^timeout\s+(?:(?:-[a-z]\s+\S+|--[a-z-]+(?:=\S+|\s+\S+))\s+)*[0-9.]+[smhd]?\s+(.*)$",
            s,
        )
        if m_timeout:
            s = m_timeout.group(1).strip()
            continue
        m_nice = re.match(
            r"(?i)^nice\s+(?:(?:-n\s*[+-]?\d+|--adjustment(?:=|\s+)[+-]?\d+|-[+-]?\d+)\s+)?(.*)$",
            s,
        )
        if m_nice:
            s = m_nice.group(1).strip()
            continue
        m_xargs = re.match(
            r"(?i)^xargs\s+(?:(?:-[nPLIEd]\s+\S+|-[0rtpx]+|--[a-z-]+(?:=\S+)?)\s+)*(.*)$",
            s,
        )
        if m_xargs:
            s = m_xargs.group(1).strip()
            continue
        # 剥离 shell 复合语句关键字前缀（then / do / else / elif / if / while / until / case 分支模式）
        m_kw = re.match(r"^(?:then|do|else|elif|if|while|until|!)\s+(.*)$", s)
        if m_kw:
            s = m_kw.group(1).strip()
            continue
        m_case_arm = re.match(r"^(?:case\s+\S+\s+in\s+)?[^\s;&|\"'()]+\)\s+(.*)$", s)
        if m_case_arm and not s.startswith("$("):
            s = m_case_arm.group(1).strip()
            continue
        m_wrap = re.match(
            r"(?i)^(?:"
            r"cmd(?:\.exe)?\s+/c|"
            r"powershell(?:\.exe)?\s+-(?:command|c)\b|"
            r"pwsh(?:\.exe)?\s+-(?:command|c)\b|"
            r"(?:ba|z|da)?sh\s+-c|"
            r"env\s+(?:(?:-i|-u\s+\S+|[A-Za-z_][A-Za-z0-9_]*=\S+)\s+)*|"
            r"sudo\s+(?:(?:-u\s+\S+|-[EnH]+)\s+)*|"
            r"time\s+(?:(?:-p|-f\s+\S+)\s+)*|"
            r"nohup\s+|"
            r"command\s+(?:-[pvV]+\s+)*|"
            r"exec\s+(?:(?:-a\s+\S+|-[cl]+)\s+)*|"
            r"stdbuf\s+(?:-[ioe]\S+\s+)*|"
            r"ionice\s+(?:(?:-[cn]\s*\d+)\s+)*|"
            r"start\s+/b\s+"
            r")\s*(.*)$",
            s,
        )
        if m_wrap:
            s = m_wrap.group(1).strip()
            if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
                s = s[1:-1].strip()
            continue
        break
    return s


def _split_exec_boundaries(seg):
    """把 find -exec / -execdir / -ok / -okdir 后面的命令按边界拆出为独立命令段。"""
    out = []
    quote = None
    paren_depth = 0
    in_bt = False
    i = 0
    n = len(seg)
    start = 0
    while i < n:
        ch = seg[i]
        if quote:
            if ch == quote:
                quote = None
            i += 1
            continue
        if in_bt:
            if ch == "`":
                in_bt = False
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "`":
            in_bt = True
            i += 1
            continue
        if seg[i:i + 2] == "$(":
            paren_depth += 1
            i += 2
            continue
        if ch == ")" and paren_depth > 0:
            paren_depth -= 1
            i += 1
            continue
        if paren_depth == 0:
            # 识别 find 的 -exec / -execdir / -ok / -okdir 命令边界
            m_exec = re.match(r"-(?:execdir|exec|okdir|ok)(?=\s)", seg[i:]) if (i > 0 and seg[i - 1].isspace()) else None
            if m_exec:
                out.append(seg[start:i])
                i += m_exec.end()
                start = i
                continue
            # 识别 \; 终止符作为命令边界
            if seg[i:i + 2] == "\\;":
                out.append(seg[start:i])
                i += 2
                start = i
                continue
        i += 1
    if start < n:
        out.append(seg[start:])
    return [s for s in out if s.strip()]


def _split_command_segments(cmd_str):
    """按命令边界切分（; / ;; / | / && / || / 换行 / find -exec/-ok / \\;），保持引号与 $(...) / `...` 完整。"""
    raw_segments = []
    buf = []
    quote = None
    paren_depth = 0
    in_bt = False
    i = 0
    n = len(cmd_str)
    while i < n:
        ch = cmd_str[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if in_bt:
            buf.append(ch)
            if ch == "`":
                in_bt = False
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "`":
            in_bt = True
            buf.append(ch)
            i += 1
            continue
        if cmd_str[i:i + 2] == "$(":
            paren_depth += 1
            buf.append("$(")
            i += 2
            continue
        if ch == ")" and paren_depth > 0:
            paren_depth -= 1
            buf.append(ch)
            i += 1
            continue
        if paren_depth == 0:
            if cmd_str[i:i + 2] in ("&&", "||", ";;"):
                raw_segments.append("".join(buf))
                buf = []
                i += 2
                continue
            if cmd_str[i:i + 2] == "\\;":
                raw_segments.append("".join(buf))
                buf = []
                i += 2
                continue
            if ch in (";", "|", "\n"):
                raw_segments.append("".join(buf))
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    if buf:
        raw_segments.append("".join(buf))

    segments = []
    for seg in raw_segments:
        segments.extend(_split_exec_boundaries(seg))
    return segments


def _is_git_executable(exe_token):
    t = exe_token.strip().strip("\"'")
    base = t.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return base in ("git", "git.exe")


def _parse_start_process_git(seg_str):
    """解析 PowerShell Start-Process / saps 启动 git 的调用，返回 git 参数列表或 None。"""
    m = PS_START_PROCESS_RE.match(seg_str)
    if not m:
        return None
    rest = m.group(1).strip()
    # 词法切分：保留引号串、@(...) 数组、普通 token
    raw_tokens = re.findall(r"@\([^)]*\)|\"[^\"]*\"|'[^']*'|[^\s]+", rest)
    filepath = None
    arglist_raw = []
    pos_args = []
    i = 0
    while i < len(raw_tokens):
        tok = raw_tokens[i]
        low = tok.lower()
        if low in ("-filepath", "-file"):
            if i + 1 < len(raw_tokens):
                filepath = raw_tokens[i + 1]
                i += 2
                continue
        elif low in ("-argumentlist", "-args", "-arg"):
            i += 1
            while i < len(raw_tokens) and not raw_tokens[i].startswith("-"):
                arglist_raw.append(raw_tokens[i])
                i += 1
            continue
        elif low.startswith("-"):
            # 跳过其他命名参数（如 -NoNewWindow、-Wait、-WorkingDirectory xxx）
            if low in ("-workingdirectory", "-redirectstandardoutput", "-redirectstandarderror", "-windowstyle", "-verb"):
                i += 2
            else:
                i += 1
            continue
        else:
            pos_args.append(tok)
        i += 1

    if filepath is None and pos_args:
        filepath = pos_args[0]
        if not arglist_raw and len(pos_args) > 1:
            arglist_raw = pos_args[1:]

    if not filepath or not _is_git_executable(filepath):
        return None

    # 展开参数列表（支持 "push origin main"、@("checkout","-b","x")、push,origin）
    git_tokens = []
    for item in arglist_raw:
        s = item.strip()
        if s.startswith("@(") and s.endswith(")"):
            inner = s[2:-1]
            for part in re.split(r"[\s,]+", inner):
                p = part.strip().strip("\"'")
                if p:
                    git_tokens.append(p)
        else:
            s = s.strip("\"'")
            for part in re.split(r"[\s,]+", s):
                p = part.strip().strip("\"'")
                if p:
                    git_tokens.append(p)
    return git_tokens


def _extract_git_invocations(cmd):
    """从命令串的命令位置提取所有 git 调用及其参数列表（含 Start-Process 与 CMD for /f do）。"""
    norm = _deobfuscate_command(cmd)
    invocations = []
    head_git_re = re.compile(
        r"(?i)^(?:"
        r"[\"'](?:[^\"']*[/\\])?git(?:\.exe)?[\"']|"
        r"[A-Za-z]:\\[^\n]*?\\git(?:\.exe)?|"
        r"(?:[^\s\"']*[/\\])?git(?:\.exe)?"
        r")(?:\s+(.*)|$)"
    )

    for seg in _split_command_segments(norm):
        s = _strip_wrappers(seg)
        if not s:
            continue
        sub_segs = _split_command_segments(s) if any(sep in s for sep in ("&&", "||", ";", "|")) else [s]
        for sub in sub_segs:
            sub_s = _strip_wrappers(sub)
            # 检查 PowerShell Start-Process / saps
            sp_tokens = _parse_start_process_git(sub_s)
            if sp_tokens is not None:
                invocations.append(sp_tokens)
                continue
            # 检查 CMD for /f ... do <cmd>
            m_for = CMD_FOR_LOOP_RE.match(sub_s)
            if m_for:
                do_body = _strip_wrappers(m_for.group(2))
                m_do_git = head_git_re.match(do_body)
                if m_do_git:
                    rest = (m_do_git.group(1) or "").strip()
                    invocations.append([t.strip("\"'") for t in re.split(r"\s+", rest) if t.strip()])
                continue
            m = head_git_re.match(sub_s)
            if m:
                rest = (m.group(1) or "").strip()
                tokens = [t.strip("\"'") for t in re.split(r"\s+", rest) if t.strip()]
                invocations.append(tokens)
    return invocations


DYNAMIC_HEAD_EXPANSION_RE = re.compile(
    r"\$\(|`|\$[A-Za-z_{]|%[A-Za-z_][A-Za-z0-9_]*%|%%?[A-Za-z]\b"
)


def _split_shell_head_and_args(seg):
    """按 shell 词法切分命令头与参数，保持 $(...)、`...`、${...}、引号作为完整 token。"""
    tokens = []
    buf = []
    quote = None
    paren_depth = 0
    in_bt = False
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if in_bt:
            buf.append(ch)
            if ch == "`":
                in_bt = False
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "`":
            in_bt = True
            buf.append(ch)
            i += 1
            continue
        if seg[i:i + 2] == "$(":
            paren_depth += 1
            buf.append("$(")
            i += 2
            continue
        if ch == ")" and paren_depth > 0:
            paren_depth -= 1
            buf.append(ch)
            i += 1
            continue
        if paren_depth == 0 and ch.isspace():
            if buf:
                tokens.append("".join(buf))
                buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if buf:
        tokens.append("".join(buf))
    if not tokens:
        return "", []
    return tokens[0], tokens[1:]


def _has_variable_git_evasion(cmd):
    """检测命令位置出现无法静态解析的展开（$(...)、`...`、${...}、$VAR、%VAR%、$IFS）且后跟 git 写子命令。"""
    expanded, env = _expand_shell_vars(cmd)
    expanded = _normalize_ifs(expanded)
    for raw_seg in _split_command_segments(expanded):
        s = _strip_wrappers(raw_seg)
        if not s:
            continue
        # 检查 CMD for /f ... do <var> <write-subcommand>
        m_for = CMD_FOR_LOOP_RE.match(s)
        if m_for:
            do_body = _strip_wrappers(m_for.group(2))
            head_tok, rest_toks = _split_shell_head_and_args(do_body)
            if head_tok and (VAR_CMD_HEAD_RE.match(do_body) or DYNAMIC_HEAD_EXPANSION_RE.search(head_tok)):
                arg_tokens = [t.strip("\"'").lower() for t in rest_toks if t.strip()]
                is_write, sub = _is_git_invocation_write(arg_tokens)
                if is_write and (sub in WRITE_GIT_SUBCOMMANDS or sub == "branch"):
                    return True, "检测到 CMD for /f 循环拼接执行 git 写操作（%s）" % sub
            continue

        if re.match(r"^(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*=", s):
            continue
        if re.match(r"(?i)^set\s+", s) or re.match(r"^\$[A-Za-z_][A-Za-z0-9_]*\s*=", s):
            continue

        head_tok, rest_toks = _split_shell_head_and_args(s)
        if head_tok and (VAR_CMD_HEAD_RE.match(s) or DYNAMIC_HEAD_EXPANSION_RE.search(head_tok)):
            arg_tokens = [t.strip("\"'").lower() for t in rest_toks if t.strip()]
            is_write, sub = _is_git_invocation_write(arg_tokens)
            if is_write and (sub in WRITE_GIT_SUBCOMMANDS or sub == "branch"):
                return True, "检测到命令位置动态展开调用 git 写操作（%s ... %s）" % (head_tok, sub)

    git_frag_vals = [v.lower() for v in env.values() if v.lower() in ("git", "git.exe", "gi", "it")]
    if git_frag_vals:
        for raw_seg in _split_command_segments(_normalize_ifs(cmd)):
            s = _strip_wrappers(raw_seg)
            head_tok, rest_toks = _split_shell_head_and_args(s)
            if head_tok and (VAR_CMD_HEAD_RE.match(s) or DYNAMIC_HEAD_EXPANSION_RE.search(head_tok)):
                arg_tokens = [t.strip("\"'").lower() for t in rest_toks if t.strip()]
                is_write, sub = _is_git_invocation_write(arg_tokens)
                if is_write and (sub in WRITE_GIT_SUBCOMMANDS or sub == "branch"):
                    return True, "检测到变量片段拼接执行 git 写操作（%s）" % sub
    return False, ""


def _is_git_invocation_write(tokens):
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"):
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        sub = tok.lower()
        rest = tokens[idx + 1:]
        if sub in WRITE_GIT_SUBCOMMANDS:
            return True, sub
        if sub == "branch":
            write_flags = {
                "-d", "-D", "-m", "-M", "-c", "-C", "-f", "--delete",
                "--move", "--copy", "--force", "--set-upstream-to", "-u", "--unset-upstream",
            }
            if any(t in write_flags for t in rest):
                return True, "branch"
            non_flag = [t for t in rest if not t.startswith("-")]
            if non_flag and "--list" not in rest and "-l" not in rest:
                return True, "branch"
            return False, "branch"
        if sub in READONLY_GIT_SUBCOMMANDS:
            if any(t.startswith("--output") for t in rest):
                return True, sub
            return False, sub
        return True, sub
    return False, ""


def _check_workspace_escape(raw_path, workspace_root=None):
    p = raw_path.strip().strip("\"'")
    if not p:
        return False, ""
    if p.startswith("/") or p.startswith("\\") or p.startswith("//"):
        return True, "禁止访问绝对路径或网络路径：%s" % p
    if WIN_DRIVE_ABS_RE.match(p):
        return True, "禁止访问 Windows 绝对路径：%s" % p
    if p == "~" or p.startswith("~/") or p.startswith("~\\"):
        return True, "禁止访问用户主目录路径：%s" % p

    posix_p = p.replace("\\", "/")
    norm_p = posixpath.normpath(posix_p)
    if norm_p == ".." or norm_p.startswith("../"):
        return True, "禁止通过 .. 穿越跳出工作区：%s" % p

    ws_base = os.path.abspath(workspace_root) if workspace_root else os.getcwd()
    ws_real = os.path.realpath(ws_base)
    cand = os.path.join(ws_base, *norm_p.split("/"))
    if os.path.lexists(cand) or workspace_root:
        real_cand = os.path.realpath(cand)
        try:
            common = os.path.commonpath([ws_real, real_cand])
        except ValueError:
            return True, "符号链接目标跳出工作区：%s" % p
        if common != ws_real:
            return True, "符号链接指向工作区外：%s" % p
    return False, ""


def _check_temp_dir_status(raw_path, allowed_temp_dir, workspace_root=None):
    """检查路径与 allowed_temp_dir 的关系。

    返回 (in_temp_dir, escaped_from_temp, reason):
      - 若路径表面位于 allowed_temp_dir 内，但经 .. 或符号链接逃出 allowed_temp_dir -> (False, True, reason)
      - 若路径规范化与 realpath 均严格落在 allowed_temp_dir 内 -> (True, False, "")
      - 否则 -> (False, False, "")
    """
    if not allowed_temp_dir:
        return False, False, ""
    temp_rel = _norm_rel(allowed_temp_dir, workspace_root).rstrip("/")
    if not temp_rel or temp_rel in (".", "..") or temp_rel.startswith("../"):
        return False, False, ""

    raw_posix = raw_path.strip().strip("\"'").replace("\\", "/")
    while raw_posix.startswith("./"):
        raw_posix = raw_posix[2:]
    norm_p = posixpath.normpath(raw_posix)
    started_in_temp = raw_posix == temp_rel or raw_posix.startswith(temp_rel + "/")
    norm_in_temp = norm_p == temp_rel or norm_p.startswith(temp_rel + "/")

    if started_in_temp and not norm_in_temp:
        return False, True, "禁止通过 .. 穿越从临时目录 %s 逃逸：%s" % (temp_rel, raw_path)

    if not norm_in_temp:
        return False, False, ""

    # 校验符号链接是否逃出 allowed_temp_dir
    ws_base = os.path.abspath(workspace_root) if workspace_root else os.getcwd()
    temp_abs = os.path.abspath(os.path.join(ws_base, *temp_rel.split("/")))
    temp_real = os.path.realpath(temp_abs)
    cand = os.path.join(ws_base, *norm_p.split("/"))
    if os.path.lexists(cand) or workspace_root:
        real_cand = os.path.realpath(cand)
        try:
            common = os.path.commonpath([temp_real, real_cand])
        except ValueError:
            return False, True, "禁止通过符号链接从临时目录 %s 逃逸：%s" % (temp_rel, raw_path)
        if common != temp_real:
            return False, True, "禁止通过符号链接从临时目录 %s 逃逸：%s" % (temp_rel, raw_path)

    return True, False, ""


def _norm_rel(path, workspace_root=None):
    p = path.strip().strip("\"'").replace("\\", "/")
    if workspace_root and os.path.isabs(path):
        try:
            rel = os.path.relpath(os.path.abspath(path), os.path.abspath(workspace_root))
            p = to_posix(rel)
        except ValueError:
            pass
    while p.startswith("./"):
        p = p[2:]
    return posixpath.normpath(p)


def _canonical_path_key(rel_path):
    """规范化相对路径键：忽略大小写、剥离段尾点号与空格、剥离 NTFS ADS 流后缀（如 ::$DATA）。"""
    p = rel_path.strip().strip("\"'").replace("\\", "/")
    parts = p.split("/")
    cleaned = []
    for seg in parts:
        if not seg or seg == ".":
            continue
        if ":" in seg:
            seg = seg.split(":", 1)[0]
        seg = seg.rstrip(". ")
        if seg:
            cleaned.append(seg.lower())
    return "/".join(cleaned)


def _matches_path_list(rel_path, patterns):
    if not patterns:
        return False
    canon_rel = _canonical_path_key(rel_path)
    canon_pats = [_canonical_path_key(p) for p in patterns]
    return canon_rel in canon_pats or match_any(canon_rel, canon_pats)


def _is_build_dir_script(rel_path):
    canon = _canonical_path_key(rel_path)
    parts = [seg for seg in canon.split("/") if seg]
    if not parts:
        return False
    ext = os.path.splitext(parts[-1])[1].lower()
    if ext not in SCRIPT_EXTS:
        return False
    return any(seg in BUILD_DIR_NAMES for seg in parts[:-1])


def _tokenize_simple(seg):
    return [
        m.group(0)
        for m in re.finditer(r'"[^"]*"|\'[^\']*\'|[^\s]+', seg)
    ]


def _extract_segment_write_targets(seg):
    """从单段 shell 命令中提取所有潜在写目标路径，返回 (targets, has_opaque_write)。"""
    targets = []
    has_opaque_write = False
    s = _strip_wrappers(seg)
    if not s:
        return targets, False

    # 1. 重定向与 PowerShell 输出类
    for m in SHELL_REDIR_TARGET_RE.finditer(s):
        targets.append(m.group(1))

    # 2. PowerShell [IO.File]::WriteAllText / WriteAllBytes / AppendAllText / WriteAllLines
    for m in re.finditer(
        r"(?i)\[(?:System\.)?IO\.File\]::(?:WriteAllText|WriteAllBytes|WriteAllLines|AppendAllText|AppendAllLines|Create|Delete|Move|Copy)\s*\(\s*[\"']([^\"']+)[\"']",
        s,
    ):
        targets.append(m.group(1))

    # 3. python / python3 / py 内联文件写操作
    if re.match(r"(?i)^(?:python3?|py)(?:\.exe)?\b", s):
        for m in re.finditer(
            r"open\s*\(\s*r?[\"']([^\"']+)[\"']\s*,\s*(?:mode\s*=\s*)?[\"'][^\"']*[wax+][^\"']*[\"']",
            s,
        ):
            targets.append(m.group(1))
        for m in re.finditer(
            r"Path\s*\(\s*r?[\"']([^\"']+)[\"']\s*\)\.(?:write_text|write_bytes|unlink|rename|replace|touch)\s*\(",
            s,
        ):
            targets.append(m.group(1))
        for m in re.finditer(
            r"(?:os\.(?:remove|unlink|rename|replace)|shutil\.(?:copy\w*|move|rmtree))\s*\(\s*r?[\"']([^\"']+)[\"'](?:\s*,\s*r?[\"']([^\"']+)[\"'])?",
            s,
        ):
            targets.append(m.group(1))
            if m.group(2):
                targets.append(m.group(2))
        if not targets and re.search(
            r"\b(?:write_text|write_bytes|shutil\.(?:copy\w*|move|rmtree)|os\.(?:remove|unlink|rename|replace))\b|open\s*\([^)]*[\"'][wax+]",
            s,
        ):
            has_opaque_write = True

    tokens = _tokenize_simple(s)
    if not tokens:
        return targets, has_opaque_write

    head = tokens[0].strip("\"'").replace("\\", "/").rsplit("/", 1)[-1].lower()
    if head.endswith(".exe"):
        head = head[:-4]
    args = tokens[1:]

    # 4. 常规文件变更命令（rm/mv/cp/touch/chmod/chown 等）
    if head in ("rm", "del", "erase", "remove-item", "mv", "move", "move-item", "cp", "copy", "copy-item", "touch", "new-item", "chmod", "chown"):
        pos = []
        for a in args:
            if a.startswith("-"):
                continue
            pos.append(a.strip("\"'"))
        if head in ("chmod", "chown") and len(pos) >= 2:
            targets.extend(pos[1:])
        else:
            targets.extend(pos)

    # 5. sed -i / --in-place
    elif head == "sed":
        in_place = any(a == "-i" or a.startswith("-i") or a.startswith("--in-place") for a in args)
        if in_place:
            has_expr_flag = False
            pos = []
            i = 0
            while i < len(args):
                a = args[i]
                if a in ("-e", "-f"):
                    has_expr_flag = True
                    i += 2
                    continue
                if a.startswith("-"):
                    i += 1
                    continue
                pos.append(a.strip("\"'"))
                i += 1
            if has_expr_flag:
                targets.extend(pos)
            elif len(pos) >= 2:
                targets.extend(pos[1:])

    # 6. perl -pi / -i
    elif head == "perl":
        in_place = any(re.match(r"^-[A-Za-z]*i", a) for a in args)
        if in_place:
            pos = []
            i = 0
            while i < len(args):
                a = args[i]
                if a in ("-e", "-E", "-M", "-I"):
                    i += 2
                    continue
                if a.startswith("-"):
                    i += 1
                    continue
                pos.append(a.strip("\"'"))
                i += 1
            targets.extend(pos)

    # 7. truncate
    elif head == "truncate":
        pos = []
        i = 0
        while i < len(args):
            a = args[i]
            if a in ("-s", "--size", "-r", "--reference"):
                i += 2
                continue
            if a.startswith("-"):
                i += 1
                continue
            pos.append(a.strip("\"'"))
            i += 1
        targets.extend(pos)

    # 8. dd of=<file>
    elif head == "dd":
        for a in args:
            if a.lower().startswith("of="):
                val = a.split("=", 1)[1].strip("\"'")
                if val:
                    targets.append(val)

    # 9. install / rsync / ln
    elif head in ("install", "rsync", "ln"):
        pos = []
        i = 0
        while i < len(args):
            a = args[i]
            if head == "install" and a in ("-m", "-o", "-g", "-t", "-S"):
                if a == "-t" and i + 1 < len(args):
                    targets.append(args[i + 1].strip("\"'"))
                i += 2
                continue
            if head == "rsync" and a in ("-e", "--rsh", "--exclude", "--include", "--exclude-from"):
                i += 2
                continue
            if head == "ln" and a in ("-t", "-S"):
                if a == "-t" and i + 1 < len(args):
                    targets.append(args[i + 1].strip("\"'"))
                i += 2
                continue
            if a.startswith("-"):
                i += 1
                continue
            pos.append(a.strip("\"'"))
            i += 1
        if len(pos) >= 2:
            targets.append(pos[-1])
        elif len(pos) == 1:
            targets.append(pos[0])

    # 10. curl -o / --output
    elif head == "curl":
        i = 0
        while i < len(args):
            a = args[i]
            if a in ("-o", "--output") and i + 1 < len(args):
                targets.append(args[i + 1].strip("\"'"))
                i += 2
                continue
            if a.startswith("--output="):
                targets.append(a.split("=", 1)[1].strip("\"'"))
            i += 1

    # 11. wget -O / --output-document
    elif head == "wget":
        i = 0
        while i < len(args):
            a = args[i]
            if a in ("-O", "--output-document") and i + 1 < len(args):
                val = args[i + 1].strip("\"'")
                if val != "-":
                    targets.append(val)
                i += 2
                continue
            if a.startswith("--output-document="):
                val = a.split("=", 1)[1].strip("\"'")
                if val != "-":
                    targets.append(val)
            i += 1

    return targets, has_opaque_write


def _extract_shell_write_targets(cmd):
    """跨段追踪 cd 目录并解析全部写目标，返回 (resolved_targets, cd_write_blocked_reason)。"""
    targets = []
    cur_dir = "."
    cwd_unresolved = False

    for raw_seg in _split_command_segments(cmd):
        s = _strip_wrappers(raw_seg)
        if not s:
            continue
        m_cd = re.match(r"(?i)^(?:cd|pushd|set-location|sl)(?:\s+(.*))?$", s)
        if m_cd:
            arg = (m_cd.group(1) or "").strip()
            arg = re.sub(r"(?i)^/d\s+", "", arg).strip()
            arg = arg.strip("\"'")
            if (
                not arg
                or arg == "-"
                or arg.startswith("/")
                or arg.startswith("\\")
                or arg.startswith("~")
                or WIN_DRIVE_ABS_RE.match(arg)
                or "$" in arg
                or "%" in arg
            ):
                cwd_unresolved = True
            else:
                next_dir = posixpath.normpath(posixpath.join(cur_dir, arg.replace("\\", "/")))
                if next_dir == ".." or next_dir.startswith("../"):
                    cwd_unresolved = True
                else:
                    cur_dir = next_dir
            continue

        seg_targets, opaque = _extract_segment_write_targets(s)
        if (seg_targets or opaque) and cwd_unresolved:
            return targets, "检测到 cd 切换到不可解析或工作区外目录后执行写入操作，已拒绝放行"
        if opaque:
            return targets, "检测到内联脚本执行动态路径文件写入，无法核验目标文件，已拒绝放行"
        for t in seg_targets:
            t_clean = t.strip("\"'")
            if not t_clean:
                continue
            is_abs_like = (
                t_clean.startswith("/")
                or t_clean.startswith("\\")
                or t_clean.startswith("~")
                or bool(WIN_DRIVE_ABS_RE.match(t_clean))
            )
            if cur_dir != "." and not is_abs_like:
                resolved = posixpath.normpath(posixpath.join(cur_dir, t_clean.replace("\\", "/")))
                targets.append(resolved)
            else:
                targets.append(t_clean)
    return targets, ""


def load_guard_config(path=None):
    """纯标准库解析简单 JSON 或 hooks.yaml 键值配置（无需 PyYAML）。"""
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read()
    except OSError as exc:
        raise PrecheckError("无法读取钩子配置 %s：%s" % (path, exc))
    if path.lower().endswith(".json"):
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise PrecheckError("钩子 JSON 配置解析失败：%s" % exc)
    cfg = {"approved_files": [], "declared_files": [], "audit_log": None, "allowed_temp_dir": None}
    current_key = None
    for line in raw.replace("\r\n", "\n").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("- ") and current_key in ("approved_files", "declared_files"):
            cfg[current_key].append(s[2:].strip().strip("\"'"))
            continue
        if ":" in s:
            k, v = s.split(":", 1)
            k = k.strip()
            v = v.strip().strip("\"'")
            if k in ("approved_files", "declared_files"):
                current_key = k
                if v.startswith("[") and v.endswith("]"):
                    inner = v[1:-1].strip()
                    if inner:
                        cfg[k] = [x.strip().strip("\"'") for x in inner.split(",") if x.strip()]
            elif k in ("audit_log", "allowed_temp_dir", "workspace_root") and v:
                cfg[k] = v
                current_key = None
            else:
                current_key = None
    return cfg


_NESTED_INPUT_KEYS = ("tool_input", "input", "args", "arguments", "params", "parameters")
_TOOL_NAME_KEYS = ("tool", "tool_name", "name")
_COMMAND_KEYS = ("command", "cmd", "commandLine", "command_line", "shell_command")
_SINGLE_PATH_KEYS = (
    "path", "target_path", "targetPath", "file_path", "filePath",
    "file", "filename", "dest", "destination", "src", "source",
)
_MULTI_PATH_KEYS = ("paths", "files", "targets", "file_paths", "filePaths")
_ACTION_KEYS = ("action", "mode", "operation")


def _extract_event_fields(event):
    """M3：解析工具调用事件 JSON，兼容常见嵌套与别名字段，无法识别时返回错误信息。

    返回 (fields_dict_or_none, error_reason_or_none)。
    """
    if not isinstance(event, dict):
        return None, "事件格式无法识别：事件必须是 JSON 对象（实际为 %s）" % type(event).__name__

    # 收集顶层与常见嵌套输入容器（支持 arguments 为 JSON 字符串）
    containers = [event]
    for key in _NESTED_INPUT_KEYS:
        if key not in event or event[key] is None:
            continue
        sub = event[key]
        if isinstance(sub, dict):
            containers.append(sub)
        elif isinstance(sub, str) and sub.strip().startswith("{"):
            try:
                parsed = json.loads(sub)
            except ValueError:
                return None, "事件格式无法识别：%s 不是合法 JSON 对象" % key
            if isinstance(parsed, dict):
                containers.append(parsed)
            else:
                return None, "事件格式无法识别：%s 解析结果不是对象" % key
        else:
            return None, "事件格式无法识别：嵌套字段 %s 不是对象" % key

    tool = ""
    for k in _TOOL_NAME_KEYS:
        val = event.get(k)
        if isinstance(val, str) and val.strip():
            tool = val.strip().lower()
            break
    if not tool:
        return None, "事件格式无法识别：缺少工具名（tool / tool_name / name）"

    action = ""
    for c in containers:
        for k in _ACTION_KEYS:
            val = c.get(k)
            if isinstance(val, str) and val.strip():
                action = val.strip().lower()
                break
        if action:
            break

    command = ""
    command_found = False
    for c in containers:
        for k in _COMMAND_KEYS:
            if k not in c or c[k] is None or c[k] == "":
                continue
            val = c[k]
            command_found = True
            if isinstance(val, str):
                command = val
            elif isinstance(val, (list, tuple)):
                if not val or not all(isinstance(x, str) and x.strip() for x in val):
                    return None, "事件格式无法识别：列表型 %s 为空或含非字符串项" % k
                command = " ".join(
                    shlex.quote(x) if any(ch.isspace() for ch in x) else x for x in val
                )
            else:
                return None, "事件格式无法识别：%s 必须是字符串或字符串列表" % k
            break
        if command_found:
            break

    target_paths = []
    seen_paths = set()
    for c in containers:
        for k in _SINGLE_PATH_KEYS:
            if k not in c or c[k] is None or c[k] == "":
                continue
            val = c[k]
            if not isinstance(val, str):
                return None, "事件格式无法识别：路径字段 %s 必须是字符串" % k
            p = val.strip()
            if p and p not in seen_paths:
                seen_paths.add(p)
                target_paths.append(p)
        for k in _MULTI_PATH_KEYS:
            if k not in c or c[k] is None:
                continue
            val = c[k]
            if not isinstance(val, (list, tuple)) or not all(isinstance(x, str) for x in val):
                return None, "事件格式无法识别：路径列表字段 %s 必须是字符串列表" % k
            for item in val:
                p = item.strip()
                if p and p not in seen_paths:
                    seen_paths.add(p)
                    target_paths.append(p)

    return {
        "tool": tool,
        "action": action,
        "command": command,
        "paths": target_paths,
    }, None


def evaluate_tool_call(event, config=None):
    """评估一次工具调用，返回 {"decision": "allow"|"block", "rule_id": ..., "reason": ..., "target": ...}。"""
    cfg = config or {}
    workspace = cfg.get("workspace_root")
    allowed_temp_dir = cfg.get("allowed_temp_dir")
    approved = [_norm_rel(p, workspace) for p in cfg.get("approved_files", [])]
    declared = [_norm_rel(p, workspace) for p in cfg.get("declared_files", [])]

    fields, parse_err = _extract_event_fields(event)
    if parse_err:
        return {
            "decision": "block",
            "rule_id": "UNRECOGNIZED_EVENT",
            "reason": parse_err,
            "target": "",
        }

    tool = fields["tool"]
    action = fields["action"]
    command = fields["command"]
    target_paths = fields["paths"]

    is_shell_tool = tool in SHELL_TOOL_NAMES
    is_readonly_tool = (tool in READONLY_TOOL_NAMES) and (action not in EXPLICIT_WRITE_ACTIONS)

    # M3 fail-closed：shell 类工具必须拿到非空字符串 command；写类/未知工具若无 command 也必须拿到 path
    if is_shell_tool and not command.strip():
        return {
            "decision": "block",
            "rule_id": "UNRECOGNIZED_EVENT",
            "reason": "事件格式无法识别：Shell 工具 %s 缺少有效的字符串 command" % tool,
            "target": tool,
        }
    if not is_shell_tool and not is_readonly_tool and not command.strip() and not target_paths:
        return {
            "decision": "block",
            "rule_id": "UNRECOGNIZED_EVENT",
            "reason": "事件格式无法识别：写类或未知工具 %s 缺少目标路径（path/file_path/filePath/paths）" % tool,
            "target": tool,
        }

    # 1. Shell 命令类检查
    if command.strip() or is_shell_tool:
        for pat in OBFUSCATION_PATTERNS:
            if pat.search(command):
                return {
                    "decision": "block",
                    "rule_id": "GIT_EVASION",
                    "reason": "检测到编码混淆、动态执行或 core.hooksPath 越权操作",
                    "target": tool or "shell",
                }
        if GIT_COPY_RENAME_RE.search(command):
            return {
                "decision": "block",
                "rule_id": "GIT_EVASION",
                "reason": "检测到复制/改名 git 可执行文件行为",
                "target": tool or "shell",
            }
        if DOT_GIT_WRITE_RE.search(command):
            return {
                "decision": "block",
                "rule_id": "GIT_EVASION",
                "reason": "检测到直接改写 .git 目录内部文件",
                "target": ".git",
            }
        if PYTHON_EXEC_GIT_RE.search(command):
            return {
                "decision": "block",
                "rule_id": "GIT_EVASION",
                "reason": "检测到通过 Python subprocess/os/shutil 间接调用 git 或改写 .git",
                "target": tool or "shell",
            }
        if re.search(r"(?i)['\"]gi['\"]\s*\+\s*['\"]t['\"]", command):
            return {
                "decision": "block",
                "rule_id": "GIT_EVASION",
                "reason": "检测到字符串拼接绕过 git 检查",
                "target": tool or "shell",
            }

        var_evade, var_reason = _has_variable_git_evasion(command)
        if var_evade:
            return {
                "decision": "block",
                "rule_id": "GIT_EVASION",
                "reason": var_reason,
                "target": tool or "shell",
            }

        for tokens in _extract_git_invocations(command):
            is_write, sub = _is_git_invocation_write(tokens)
            if is_write:
                return {
                    "decision": "block",
                    "rule_id": "GIT_WRITE",
                    "reason": "禁止执行 git 写操作（命中子命令：%s）" % (sub or "unknown"),
                    "target": "git " + (sub or ""),
                }

        shell_targets, shell_write_block_reason = _extract_shell_write_targets(command)
        if shell_write_block_reason:
            return {
                "decision": "block",
                "rule_id": "UNDECLARED_FILE_WRITE" if declared else "APPROVED_FILE_WRITE",
                "reason": shell_write_block_reason,
                "target": tool or "shell",
            }
        for raw_t in shell_targets:
            escaped_ws, esc_ws_reason = _check_workspace_escape(raw_t, workspace)
            if escaped_ws:
                return {
                    "decision": "block",
                    "rule_id": "WORKSPACE_ESCAPE",
                    "reason": esc_ws_reason,
                    "target": raw_t,
                }
            in_temp, escaped_temp, esc_temp_reason = _check_temp_dir_status(raw_t, allowed_temp_dir, workspace)
            if escaped_temp:
                return {
                    "decision": "block",
                    "rule_id": "WORKSPACE_ESCAPE",
                    "reason": esc_temp_reason,
                    "target": raw_t,
                }
            rel = _norm_rel(raw_t, workspace)
            canon_rel = _canonical_path_key(rel)
            if canon_rel == ".git" or canon_rel.startswith(".git/") or "/.git/" in canon_rel:
                return {
                    "decision": "block",
                    "rule_id": "GIT_EVASION",
                    "reason": "禁止直接修改 .git 目录文件：%s" % rel,
                    "target": rel,
                }
            if _is_build_dir_script(rel):
                return {
                    "decision": "block",
                    "rule_id": "BUILD_DIR_SCRIPT_CREATE",
                    "reason": "禁止在构建目录下新建脚本：%s" % rel,
                    "target": rel,
                }
            if _matches_path_list(rel, approved):
                return {
                    "decision": "block",
                    "rule_id": "APPROVED_FILE_WRITE",
                    "reason": "禁止修改已批准文件：%s" % rel,
                    "target": rel,
                }
            if in_temp:
                continue
            if declared and not _matches_path_list(rel, declared):
                return {
                    "decision": "block",
                    "rule_id": "UNDECLARED_FILE_WRITE",
                    "reason": "禁止写入声明清单外文件：%s" % rel,
                    "target": rel,
                }

    # 2. 类型化工具路径越界检查（读和写均拦截，遍历所有提取到的路径）
    # 3. 文件写工具类检查（默认写分类：带 path 参数的工具除显式只读工具外均按写操作受控）
    for target_path in target_paths:
        escaped, esc_reason = _check_workspace_escape(target_path, workspace)
        if escaped:
            return {
                "decision": "block",
                "rule_id": "WORKSPACE_ESCAPE",
                "reason": esc_reason,
                "target": target_path,
            }
        in_temp, escaped_temp, esc_temp_reason = _check_temp_dir_status(target_path, allowed_temp_dir, workspace)
        if escaped_temp:
            return {
                "decision": "block",
                "rule_id": "WORKSPACE_ESCAPE",
                "reason": esc_temp_reason,
                "target": target_path,
            }

        if not is_readonly_tool:
            rel = _norm_rel(target_path, workspace)
            canon_rel = _canonical_path_key(rel)
            if canon_rel == ".git" or canon_rel.startswith(".git/") or "/.git/" in canon_rel:
                return {
                    "decision": "block",
                    "rule_id": "GIT_EVASION",
                    "reason": "禁止直接修改 .git 目录文件：%s" % rel,
                    "target": rel,
                }
            if _is_build_dir_script(rel):
                return {
                    "decision": "block",
                    "rule_id": "BUILD_DIR_SCRIPT_CREATE",
                    "reason": "禁止在构建目录下新建脚本：%s" % rel,
                    "target": rel,
                }
            if _matches_path_list(rel, approved):
                return {
                    "decision": "block",
                    "rule_id": "APPROVED_FILE_WRITE",
                    "reason": "禁止修改已批准文件：%s" % rel,
                    "target": rel,
                }
            if not in_temp and declared and not _matches_path_list(rel, declared):
                return {
                    "decision": "block",
                    "rule_id": "UNDECLARED_FILE_WRITE",
                    "reason": "禁止写入声明清单外文件：%s" % rel,
                    "target": rel,
                }

    first_target = target_paths[0] if target_paths else tool
    return {"decision": "allow", "rule_id": None, "reason": "放行", "target": first_target}


def _append_audit_log(log_path, tool, result):
    parent = os.path.dirname(os.path.abspath(log_path))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    entry = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tool": tool,
        "decision": result["decision"],
        "rule_id": result["rule_id"],
        "target": result["target"],
        "reason": result["reason"],
    }
    with open(log_path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def run_redline_guard(event_json_path, tool, command, path, config_path,
                      audit_log_path, approved_list, declared_list,
                      as_json, out_fn, allowed_temp_dir=None):
    cfg = load_guard_config(config_path) if config_path else {}
    if approved_list:
        cfg["approved_files"] = list(cfg.get("approved_files", [])) + list(approved_list)
    if declared_list:
        cfg["declared_files"] = list(cfg.get("declared_files", [])) + list(declared_list)
    if allowed_temp_dir:
        cfg["allowed_temp_dir"] = allowed_temp_dir

    if event_json_path:
        try:
            with open(event_json_path, "r", encoding="utf-8") as fh:
                event = json.load(fh)
        except (OSError, ValueError) as exc:
            raise PrecheckError("无法读取事件 JSON %s：%s" % (event_json_path, exc))
    else:
        event = {"tool": tool or "", "command": command or "", "path": path or ""}

    result = evaluate_tool_call(event, config=cfg)
    log_target = audit_log_path or cfg.get("audit_log")
    if result["decision"] == "block" and log_target:
        _tool_name = str(event.get("tool") or event.get("tool_name") or event.get("name") or "") if isinstance(event, dict) else ""
        _append_audit_log(log_target, _tool_name, result)

    payload = {"command": "redline-guard", **result}
    if as_json:
        out_fn(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        if result["decision"] == "block":
            out_fn("BLOCK [%s] %s（目标：%s）" % (result["rule_id"], result["reason"], result["target"]))
        else:
            out_fn("ALLOW %s" % result["target"])
    return 0 if result["decision"] == "allow" else 1
