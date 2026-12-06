"""sanitize：外带材料可配置脱敏扫描器（纯只读）。

检测类别（覆盖红线）：
  IP_ADDR           IPv4 / IPv6 地址（允许 LOOPBACK 占位字）
  URL               http/https/ftp/ssh/git/ws/jdbc/file/s3/www 等链接
  HOSTNAME          内部或外部域名/主机名及显式 host= 声明（排除常见文件名与 Java 包名）
  EMAIL             邮箱地址
  ACCOUNT           显式标注的账号/用户名/工号/登录名
  SECRET_TOKEN      密码/口令/密钥/验证码密钥/令牌及常见云/Git/JWT/PEM 凭证特征
  REAL_NAME         显式标注的真实姓名/联系人，以及手机号、身份证号
  USER_PATH         含本机用户名的 Windows/Linux/macOS 路径（未替换为 <HOME>）
  CODE_RAW_BLOCK    外带材料中的源码围栏块（允许 file:line 形式引用）
  CUSTOM_KEYWORD    规则清单中额外配置的敏感词
"""

import json
import os
import re

from .errors import PrecheckError
from .util import to_posix

IPV4_RE = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
    r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
    r"(?![A-Za-z0-9_.])"
)
IPV4_VERSION_CTX_RE = re.compile(
    r"(?i)(?:version|ver|v|plugin|release|spotbugs|maven|junit|pitest|mockito|powermock|lombok|wiremock|toxiproxy|jdk|jre|java|python)\s*[:=@vV]?\s*$"
)
IPV6_RE = re.compile(
    r"(?<![A-Za-z0-9:])(?:"
    r"(?:[0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4}|"
    r"(?:[0-9a-fA-F]{1,4}:){1,6}:[0-9a-fA-F]{1,4}|"
    r"(?:fe80|fc00|fd00|2001):[0-9a-fA-F:]{2,}|"
    r"::1"
    r")(?![A-Za-z0-9:])"
)

URL_RE = re.compile(
    r"\b(?:https?|ftps?|ssh|git|wss?|s3|file|ldap|ldaps|smb|rdp|telnet)://[^\s<>\"'`)]+|"
    r"\bjdbc:[a-z0-9_+.-]+://[^\s<>\"'`)]+|"
    r"\bwww\.[a-z0-9-]+(?:\.[a-z0-9-]+)+\b",
    re.IGNORECASE,
)

EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?![A-Za-z0-9._%+-])"
)

HOSTNAME_FQDN_RE = re.compile(
    r"(?<![A-Za-z0-9_./@-])"
    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+"
    r"\.(?:internal|corp|local|lan|intranet|intra|bank|com|cn|net|org|io|dev|gov|edu|cloud|svc|cluster|biz|info|co|uk|sg|hk)"
    r"(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
LABELED_HOST_RE = re.compile(
    r"(?i)(?:\b(?:hostname|host_name|server_host|db_host|mq_host|proxy_host)\b|主机名|服务器地址)\s*[:=：]\s*[\"']?([A-Za-z0-9][A-Za-z0-9._-]{2,})[\"']?"
)

LABELED_ACCOUNT_RE = re.compile(
    r"(?i)(?:\b(?:account|username|user_name|login_id|user_id|emp_id|staff_id)\b|账号|用户名|工号|登录名)\s*[:=：]\s*[\"']?([A-Za-z0-9._-]{3,})[\"']?"
)

LABELED_SECRET_RE = re.compile(
    r"(?i)(?:\b(?:password|passwd|pwd|secret|secret_key|api_key|apikey|access_key|private_key|auth_token|access_token|refresh_token|captcha_key|captcha_secret|verify_code_key|otp_secret|totp_secret|session_token|client_secret)\b|"
    r"密码|口令|密钥|验证码密钥|动态口令密钥|令牌)\s*[:=：]\s*[\"']?([^\s\"'<>]{4,})[\"']?"
)

TOKEN_PATTERN_RE = re.compile(
    r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|"
    r"\bgithub_pat_[A-Za-z0-9_]{20,}\b|"
    r"\bsk-[A-Za-z0-9_-]{16,}\b|"
    r"\bAIza[0-9A-Za-z_-]{20,}\b|"
    r"\bAKIA[0-9A-Z]{16}\b|"
    r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b|"
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b|"
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----|"
    r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}\b|"
    r"\bBasic\s+[A-Za-z0-9+/=]{16,}\b"
)

LABELED_NAME_CN_RE = re.compile(
    r"(?:真实姓名|姓名|联系人|审批人姓名|提交人姓名)\s*[:=：]\s*([\u4e00-\u9fff]{2,4})(?![\u4e00-\u9fff])"
)
LABELED_NAME_EN_RE = re.compile(
    r"(?i)\b(?:real_name|full_name|contact_name)\b\s*[:=：]\s*[\"']?([A-Z][a-z]{1,20}\s+[A-Z][a-z]{1,20})[\"']?"
)
CN_MOBILE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
CN_ID_CARD_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)

WIN_USER_PATH_RE = re.compile(
    r"(?i)[A-Za-z]:[\\/]Users[\\/](?!<HOME>(?:[\\/]|$)|Public(?:[\\/]|$)|Default(?:[\\/]|$))([^\\/\s\"'`]+)"
)
UNIX_USER_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(?:home|Users)/(?!<HOME>(?:/|$)|runner(?:/|$)|ubuntu(?:/|$))([^/\s\"'`]+)"
)

FENCE_OPEN_RE = re.compile(r"^\s{0,3}`{3,}\s*([A-Za-z0-9_+-]*)")


def default_rules_path():
    return os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "rules",
        "default_redline_rules.json",
    )


def load_redline_rules(path=None):
    target = path or default_rules_path()
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise PrecheckError("无法读取脱敏规则文件 %s：%s" % (target, exc))
    if not isinstance(data, dict):
        raise PrecheckError("脱敏规则文件格式错误：%s" % target)
    return data


def _is_placeholder(val, allowed_upper):
    v = val.strip().strip("\"'`")
    if not v:
        return True
    if v.upper() in allowed_upper:
        return True
    if v.startswith("<") and v.endswith(">"):
        return True
    if set(v) <= {"*", "x", "X", "?"}:
        return True
    return False


def scan_text(text, rel_path, rules=None):
    """扫描单段文本，返回命中列表（每项含 file, line, rule_id, detail）。"""
    cfg = rules or load_redline_rules()
    allowed_placeholders = set(x.upper() for x in cfg.get("allowed_placeholder_values", []))
    allowed_roles = set(cfg.get("allowed_role_titles", []))
    ignore_exts = set(x.lower() for x in cfg.get("allowed_host_suffixes_ignore_exts", []))
    code_prefixes = tuple(cfg.get("allowed_code_prefixes", []))
    forbid_code = bool(cfg.get("forbid_code_blocks", True))
    code_langs = set(x.lower() for x in cfg.get("code_block_languages", []))
    custom_kw = [k for k in cfg.get("custom_forbidden_keywords", []) if k]

    hits = []
    lines = text.replace("\r\n", "\n").split("\n")
    in_fence = False

    for lineno, line in enumerate(lines, 1):
        # 围栏代码块检测
        fm = FENCE_OPEN_RE.match(line)
        if fm:
            lang = fm.group(1).strip().lower()
            if not in_fence:
                in_fence = True
                if forbid_code and lang in code_langs:
                    hits.append({
                        "file": rel_path,
                        "line": lineno,
                        "rule_id": "CODE_RAW_BLOCK",
                        "detail": "检测到源码围栏块（```%s），外带材料请改用 file:line 引用" % lang,
                    })
            else:
                in_fence = False
            continue

        # 1. URL
        if URL_RE.search(line):
            hits.append({
                "file": rel_path,
                "line": lineno,
                "rule_id": "URL",
                "detail": "检测到外链或协议 URL",
            })

        # 2. IPv4 / IPv6
        for m in IPV4_RE.finditer(line):
            prefix = line[:m.start()]
            if IPV4_VERSION_CTX_RE.search(prefix):
                continue
            hits.append({
                "file": rel_path,
                "line": lineno,
                "rule_id": "IP_ADDR",
                "detail": "检测到 IPv4 地址（回环地址请改写为 LOOPBACK）",
            })
            break
        else:
            if IPV6_RE.search(line):
                hits.append({
                    "file": rel_path,
                    "line": lineno,
                    "rule_id": "IP_ADDR",
                    "detail": "检测到 IPv6 地址（回环地址请改写为 LOOPBACK）",
                })

        # 3. Email
        if EMAIL_RE.search(line):
            hits.append({
                "file": rel_path,
                "line": lineno,
                "rule_id": "EMAIL",
                "detail": "检测到邮箱地址",
            })

        # 4. Hostname / FQDN
        host_hit = False
        for m in HOSTNAME_FQDN_RE.finditer(line):
            cand = m.group(0)
            cand_lower = cand.lower()
            ext = cand_lower.rsplit(".", 1)[-1]
            if ext in ignore_exts:
                continue
            if any(cand_lower.startswith(p.lower()) for p in code_prefixes):
                continue
            # 排除已是 URL 或 Email 内部的一部分（不重复报或允许同时报；保持精准）
            hits.append({
                "file": rel_path,
                "line": lineno,
                "rule_id": "HOSTNAME",
                "detail": "检测到域名或主机名",
            })
            host_hit = True
            break
        if not host_hit:
            for m in LABELED_HOST_RE.finditer(line):
                val = m.group(1)
                if not _is_placeholder(val, allowed_placeholders):
                    hits.append({
                        "file": rel_path,
                        "line": lineno,
                        "rule_id": "HOSTNAME",
                        "detail": "检测到显式标注的主机名",
                    })
                    break

        # 5. Labeled Account
        for m in LABELED_ACCOUNT_RE.finditer(line):
            val = m.group(1)
            if not _is_placeholder(val, allowed_placeholders):
                hits.append({
                    "file": rel_path,
                    "line": lineno,
                    "rule_id": "ACCOUNT",
                    "detail": "检测到账号/用户名/工号字段",
                })
                break

        # 6. Secrets / Tokens / Captcha keys
        secret_hit = False
        if TOKEN_PATTERN_RE.search(line):
            hits.append({
                "file": rel_path,
                "line": lineno,
                "rule_id": "SECRET_TOKEN",
                "detail": "检测到令牌/密钥/私钥凭证特征",
            })
            secret_hit = True
        if not secret_hit:
            for m in LABELED_SECRET_RE.finditer(line):
                val = m.group(1)
                if not _is_placeholder(val, allowed_placeholders):
                    hits.append({
                        "file": rel_path,
                        "line": lineno,
                        "rule_id": "SECRET_TOKEN",
                        "detail": "检测到密码/密钥/验证码密钥/令牌字段",
                    })
                    break

        # 7. Real name / Phone / ID card
        name_hit = False
        for m in LABELED_NAME_CN_RE.finditer(line):
            val = m.group(1)
            if val not in allowed_roles and not _is_placeholder(val, allowed_placeholders):
                hits.append({
                    "file": rel_path,
                    "line": lineno,
                    "rule_id": "REAL_NAME",
                    "detail": "检测到真实姓名字段",
                })
                name_hit = True
                break
        if not name_hit:
            for m in LABELED_NAME_EN_RE.finditer(line):
                val = m.group(1)
                if not _is_placeholder(val, allowed_placeholders):
                    hits.append({
                        "file": rel_path,
                        "line": lineno,
                        "rule_id": "REAL_NAME",
                        "detail": "检测到英文真实姓名字段",
                    })
                    name_hit = True
                    break
        if not name_hit and (CN_MOBILE_RE.search(line) or CN_ID_CARD_RE.search(line)):
            hits.append({
                "file": rel_path,
                "line": lineno,
                "rule_id": "REAL_NAME",
                "detail": "检测到手机号或身份证号等个人身份信息",
            })

        # 8. Local user path not sanitized to <HOME>
        if WIN_USER_PATH_RE.search(line) or UNIX_USER_PATH_RE.search(line):
            hits.append({
                "file": rel_path,
                "line": lineno,
                "rule_id": "USER_PATH",
                "detail": "检测到含本机用户名的路径（请替换为 <HOME>）",
            })

        # 9. Custom forbidden keywords
        for kw in custom_kw:
            if kw in line:
                hits.append({
                    "file": rel_path,
                    "line": lineno,
                    "rule_id": "CUSTOM_KEYWORD",
                    "detail": "命中自定义禁用词规则",
                })
                break

    return hits


def scan_directory(target_dir, rules=None):
    """递归扫描目录下所有文本文件，返回 (扫描文件数, 命中列表)。"""
    if not os.path.isdir(target_dir):
        raise PrecheckError("扫描目录不存在：%s" % target_dir)
    cfg = rules or load_redline_rules()
    file_count = 0
    all_hits = []
    for root, dirs, files in os.walk(target_dir):
        dirs.sort()
        for name in sorted(files):
            full = os.path.join(root, name)
            rel = to_posix(os.path.relpath(full, target_dir))
            try:
                with open(full, "rb") as fh:
                    raw = fh.read()
            except OSError as exc:
                raise PrecheckError("无法读取文件 %s：%s" % (full, exc))
            if b"\x00" in raw[:8192]:
                continue
            file_count += 1
            text = raw.decode("utf-8", errors="replace")
            all_hits.extend(scan_text(text, rel, rules=cfg))
    return file_count, all_hits
