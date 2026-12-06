"""sanitize：外带材料可配置脱敏扫描器（纯只读）。

检测类别（覆盖红线）：
  IP_ADDR           IPv4 / IPv6 地址（允许 LOOPBACK 占位字）
  URL               http/https/ftp/ssh/git/ws/jdbc/file/s3/www 等链接
  HOSTNAME          内部或外部域名/主机名及显式 host= 声明（排除常见文件名与 Java 包名）
  EMAIL             邮箱地址
  ACCOUNT           显式标注的账号/用户名/工号/员工号/staff id（支持可配置正则）
  SECRET_TOKEN      密码/口令/密钥/captchaKey/Authorization Bearer/含敏感词变量赋值及凭证特征
  REAL_NAME         角色词+中文人名、英文角色词+双首字母大写人名，以及手机号、身份证号
  USER_PATH         含本机用户名的 Windows/Linux/macOS 路径（未替换为 <HOME>）
  CODE_RAW_BLOCK    外带材料中的源码围栏块（允许 file:line 形式引用）
  CUSTOM_KEYWORD    规则清单中额外配置的敏感词

扫描前还原通道（命中均报原文件 file:line 并标出还原方式）：
  raw               原始文本
  nfkc              Unicode NFKC 归一化（全角转半角等）
  unicode_escape    \\uXXXX / \\xXX 转义还原
  url_decode        URL 百分号编码解码（最多 2 轮）
  base64_decode     疑似 Base64 片段解码
  line_join         相邻行拼接（检测被换行拆断的敏感项，仅报跨行边界命中）
"""

import base64
import json
import os
import re
import unicodedata
from urllib.parse import unquote

from .errors import PrecheckError
from .util import to_posix

IPV4_RE = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
    r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
    r"(?![A-Za-z0-9_.])"
)
IPV4_VERSION_CTX_RE = re.compile(
    r"(?i)(?:version|ver|v|plugin|release|spotbugs|maven|junit|pitest|mockito|powermock|lombok|wiremock|toxiproxy|jdk|jre|java|python|spring|netty|build)\s*[:=@vV]?\s*$"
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

# 含敏感关键词的变量名赋值（子串匹配：db_password / access_token / captchaKey / myApiKey / redisPwd 等）
SECRET_KEY_ASSIGN_RE = re.compile(
    r"(?i)"
    r"(?:[\"']?("
    r"[A-Za-z0-9_.-]*(?:password|passwd|pwd|token|secret|api[_-]?key|access[_-]?key|private[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|session[_-]?token|captcha[_-]?(?:key|secret|token|salt|sign)?|verify[_-]?code[_-]?key|kaptcha[_-]?key|otp[_-]?secret|totp[_-]?secret|signing[_-]?key|encrypt(?:ion)?[_-]?key)[A-Za-z0-9_.-]*"
    r")[\"']?|"
    r"(?:密码|口令|密钥|验证码密钥|动态口令密钥|令牌))"
    r"\s*[:=：]\s*[\"']?([^\s\"'<>`,;)}\]]{3,})[\"']?"
)

# XML 标签形式的敏感键（如 <captchaKey>xxx</captchaKey> / <password>xxx</password>）
SECRET_XML_RE = re.compile(
    r"(?i)<([A-Za-z0-9_.-]*(?:password|passwd|pwd|token|secret|api[_-]?key|access[_-]?key|captcha[_-]?key)[A-Za-z0-9_.-]*)>"
    r"\s*([^<\s]{3,})\s*</\1>"
)

# 非敏感的元数据/统计/配置后缀（防止 token_count=12、password_policy=strict 误报）
NON_SECRET_KEY_SUFFIX_RE = re.compile(
    r"(?i)(?:_|-)?(?:count|len|length|size|limit|max|min|timeout|ttl|expire|expires|expiry|retry|retries|enabled|enable|disabled|flag|policy|type|alg|algorithm|header|field|name|column|path|file|dir|url|uri|endpoint|format|regex|pattern|rule|rules|mode|level|version|check|checker|validator|scanner|status|state|hint|label|desc|description)$"
)

AUTH_HEADER_RE = re.compile(
    r"(?i)\bAuthorization\s*[:=]\s*[\"']?(?:Bearer|Basic|Token|ApiKey|Digest)\s+([^\s\"'<>]{3,})[\"']?"
)

BEARER_STANDALONE_RE = re.compile(
    r"(?i)\b(?:Bearer|Basic)\s+([A-Za-z0-9._~+/=-]{6,})\b"
)

TOKEN_PATTERN_RE = re.compile(
    r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|"
    r"\bgithub_pat_[A-Za-z0-9_]{20,}\b|"
    r"\bsk-[A-Za-z0-9_-]{16,}\b|"
    r"\bAIza[0-9A-Za-z_-]{20,}\b|"
    r"\bAKIA[0-9A-Z]{16}\b|"
    r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b|"
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b|"
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----"
)

LABELED_NAME_CN_RE = re.compile(
    r"(?:真实姓名|姓名|联系人|负责人|经办人|对接人|审批人姓名|审批人|复核人|提交人姓名|提交人|起草人|值班人|签字|签署人|(?i:\b(?:owner|contact|assignee|author|reviewer|maintainer)\b))"
    r"\s*(?:[:=：为是]|\s)\s*[\"']?([\u4e00-\u9fff]{2,4})(?![\u4e00-\u9fff])"
)
# 英文角色词忽略大小写，但人名部分严格要求首字母大写的两个词
LABELED_NAME_EN_RE = re.compile(
    r"(?i:\b(?:owner|contact|contact[\s_-]?person|assignee|author|reviewer|maintainer|manager|lead|real[\s_-]?name|full[\s_-]?name|contact[\s_-]?name|handled[\s_-]?by|created[\s_-]?by|approved[\s_-]?by)\b)"
    r"\s*(?:[:=：]|\s)\s*[\"']?([A-Z][a-z]{1,20}\s+[A-Z][a-z]{1,20})[\"']?"
)
NON_NAME_EN_PAIRS = {
    "not set", "not applicable", "none assigned", "no data", "no one",
    "auto generated", "to be", "in progress", "not available",
}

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

# 还原辅助正则
UNICODE_ESCAPE_RE = re.compile(r"(?:\\u[0-9a-fA-F]{4}|\\x[0-9a-fA-F]{2})")
URL_PERCENT_RE = re.compile(r"%[0-9a-fA-F]{2}")
BASE64_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9+/_=-])([A-Za-z0-9+/_-]{16,}={0,2})(?![A-Za-z0-9+/_=-])")
PURE_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

DEFAULT_STAFF_ID_PATTERNS = [
    r"(?:工号|员工号|员工编号|人员编号|职员号|柜员号|操作员号|操作员|账号|用户名|登录名|登录账号)\s*(?:[:=：#为是]|\s)\s*[\"']?([A-Za-z0-9._-]{3,24})[\"']?",
    r"(?i)\b(?:staff[\s_-]?id|emp(?:loyee)?[\s_-]?(?:id|no|num|code)|worker[\s_-]?id|badge[\s_-]?(?:id|no)|user[\s_-]?id|login[\s_-]?id|account(?:[\s_-]?(?:id|no|name))?|username|user_name)\b\s*(?:[:=：#]|\s)\s*[\"']?([A-Za-z0-9._-]{3,24})[\"']?",
]

TRANSFORM_LABELS = {
    "raw": "",
    "nfkc": "经 NFKC 归一化还原命中",
    "unicode_escape": "经 \\uXXXX 转义还原命中",
    "url_decode": "经 URL 百分号解码还原命中",
    "base64_decode": "经 Base64 解码还原命中",
    "line_join": "经相邻行拼接还原命中",
}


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
    """严格收紧占位符豁免：仅豁免规则文件中显式列出的完整占位值。"""
    v = val.strip().strip("\"'`")
    if not v:
        return True
    return v.upper() in allowed_upper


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


def _extract_base64_decoded_chunks(s):
    """从单行中提取疑似 Base64 片段并尝试解码为可打印 UTF-8 文本。"""
    decoded_list = []
    for m in BASE64_CANDIDATE_RE.finditer(s):
        cand = m.group(1)
        if len(cand) < 16 or len(cand) > 4096:
            continue
        # 跳过纯 hex（git hash / sha256 / md5）与 UUID
        if PURE_HEX_RE.match(cand) or UUID_RE.match(cand):
            continue
        # 跳过纯小写/纯大写英文单词（无数字/符号且无混合大小写且无 =）
        if cand.isalpha() and (cand.islower() or cand.isupper()):
            continue
        padded = cand + ("=" * ((4 - len(cand) % 4) % 4))
        raw_bytes = None
        for decoder in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                raw_bytes = decoder(padded.encode("ascii"))
                break
            except Exception:
                continue
        if not raw_bytes or len(raw_bytes) < 6:
            continue
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            continue
        printable = sum(1 for ch in text if ch.isprintable() or ch in "\r\n\t")
        if printable / max(len(text), 1) < 0.88:
            continue
        decoded_list.append(text)
    return decoded_list


def _scan_single_string(
    line,
    rel_path,
    lineno,
    transform,
    cfg_compiled,
    span_boundary=None,
):
    """在单段文本上执行所有内容类规则扫描。

    若 span_boundary=(b_start, b_end) 非空，则只接受跨越或触及拼接边界的命中，
    避免相邻行拼接重复报或误报。
    """
    hits = []
    allowed_placeholders = cfg_compiled["allowed_placeholders"]
    allowed_roles = cfg_compiled["allowed_roles"]
    ignore_exts = cfg_compiled["ignore_exts"]
    code_prefixes = cfg_compiled["code_prefixes"]
    custom_kw = cfg_compiled["custom_kw"]
    staff_res = cfg_compiled["staff_res"]

    def _crosses(match_obj):
        if span_boundary is None:
            return True
        b = span_boundary
        return match_obj.start() < b < match_obj.end()

    def _emit(rule_id, detail):
        label = TRANSFORM_LABELS.get(transform, "")
        full_detail = "%s（%s）" % (detail, label) if label else detail
        hits.append({
            "file": rel_path,
            "line": lineno,
            "rule_id": rule_id,
            "transform": transform,
            "detail": full_detail,
        })

    # 1. URL
    for m in URL_RE.finditer(line):
        if _crosses(m):
            _emit("URL", "检测到外链或协议 URL")
            break

    # 2. IPv4 / IPv6
    ip_hit = False
    for m in IPV4_RE.finditer(line):
        if not _crosses(m):
            continue
        prefix = line[:m.start()]
        if IPV4_VERSION_CTX_RE.search(prefix):
            continue
        _emit("IP_ADDR", "检测到 IPv4 地址（回环地址请改写为 LOOPBACK）")
        ip_hit = True
        break
    if not ip_hit:
        for m in IPV6_RE.finditer(line):
            if _crosses(m):
                _emit("IP_ADDR", "检测到 IPv6 地址（回环地址请改写为 LOOPBACK）")
                break

    # 3. Email
    for m in EMAIL_RE.finditer(line):
        if _crosses(m):
            _emit("EMAIL", "检测到邮箱地址")
            break

    # 4. Hostname / FQDN
    host_hit = False
    for m in HOSTNAME_FQDN_RE.finditer(line):
        if not _crosses(m):
            continue
        cand = m.group(0)
        cand_lower = cand.lower()
        ext = cand_lower.rsplit(".", 1)[-1]
        if ext in ignore_exts:
            continue
        if any(cand_lower.startswith(p.lower()) for p in code_prefixes):
            continue
        _emit("HOSTNAME", "检测到域名或主机名")
        host_hit = True
        break
    if not host_hit:
        for m in LABELED_HOST_RE.finditer(line):
            if not _crosses(m):
                continue
            val = m.group(1)
            if not _is_placeholder(val, allowed_placeholders):
                _emit("HOSTNAME", "检测到显式标注的主机名")
                break

    # 5. Account / Staff ID (可配置正则)
    acc_hit = False
    for pat in staff_res:
        for m in pat.finditer(line):
            if not _crosses(m):
                continue
            val = m.group(1) if m.lastindex else m.group(0)
            if not _is_placeholder(val, allowed_placeholders):
                _emit("ACCOUNT", "检测到账号/用户名/工号字段")
                acc_hit = True
                break
        if acc_hit:
            break

    # 6. Secrets / Tokens / Authorization Bearer / CaptchaKey / 变量赋值
    secret_hit = False
    for m in TOKEN_PATTERN_RE.finditer(line):
        if _crosses(m):
            _emit("SECRET_TOKEN", "检测到令牌/密钥/私钥凭证特征")
            secret_hit = True
            break
    if not secret_hit:
        for m in AUTH_HEADER_RE.finditer(line):
            if _crosses(m) and not _is_placeholder(m.group(1), allowed_placeholders):
                _emit("SECRET_TOKEN", "检测到 Authorization 认证凭据")
                secret_hit = True
                break
    if not secret_hit:
        for m in BEARER_STANDALONE_RE.finditer(line):
            if _crosses(m) and not _is_placeholder(m.group(1), allowed_placeholders):
                _emit("SECRET_TOKEN", "检测到 Bearer/Basic 认证令牌")
                secret_hit = True
                break
    if not secret_hit:
        for m in SECRET_XML_RE.finditer(line):
            if _crosses(m) and not _is_placeholder(m.group(2), allowed_placeholders):
                _emit("SECRET_TOKEN", "检测到 XML 敏感密钥/口令配置")
                secret_hit = True
                break
    if not secret_hit:
        for m in SECRET_KEY_ASSIGN_RE.finditer(line):
            if not _crosses(m):
                continue
            key_name = m.group(1) or ""
            val = m.group(2)
            if key_name and NON_SECRET_KEY_SUFFIX_RE.search(key_name):
                continue
            if not _is_placeholder(val, allowed_placeholders):
                _emit("SECRET_TOKEN", "检测到密码/密钥/captchaKey/令牌赋值")
                secret_hit = True
                break

    # 7. Real name / Phone / ID card
    name_hit = False
    for m in LABELED_NAME_CN_RE.finditer(line):
        if not _crosses(m):
            continue
        val = m.group(1)
        if val not in allowed_roles and not _is_placeholder(val, allowed_placeholders):
            _emit("REAL_NAME", "检测到中文真实姓名字段")
            name_hit = True
            break
    if not name_hit:
        for m in LABELED_NAME_EN_RE.finditer(line):
            if not _crosses(m):
                continue
            val = m.group(1)
            if val.lower() not in NON_NAME_EN_PAIRS and not _is_placeholder(val, allowed_placeholders):
                _emit("REAL_NAME", "检测到英文真实姓名字段")
                name_hit = True
                break
    if not name_hit:
        for m in CN_MOBILE_RE.finditer(line):
            if _crosses(m):
                _emit("REAL_NAME", "检测到手机号等个人身份信息")
                name_hit = True
                break
    if not name_hit:
        for m in CN_ID_CARD_RE.finditer(line):
            if _crosses(m):
                _emit("REAL_NAME", "检测到身份证号等个人身份信息")
                break

    # 8. Local user path not sanitized to <HOME>
    for pat in (WIN_USER_PATH_RE, UNIX_USER_PATH_RE):
        for m in pat.finditer(line):
            if _crosses(m):
                _emit("USER_PATH", "检测到含本机用户名的路径（请替换为 <HOME>）")
                break
        else:
            continue
        break

    # 9. Custom forbidden keywords
    for kw in custom_kw:
        idx = line.find(kw)
        if idx != -1:
            if span_boundary is None or (idx < span_boundary < idx + len(kw)):
                _emit("CUSTOM_KEYWORD", "命中自定义禁用词规则")
                break

    return hits


def _compile_cfg(cfg):
    raw_staff = cfg.get("staff_id_patterns") or DEFAULT_STAFF_ID_PATTERNS
    staff_res = []
    for p in raw_staff:
        try:
            staff_res.append(re.compile(p))
        except re.error as exc:
            raise PrecheckError("无效的 staff_id_patterns 正则 %r：%s" % (p, exc))
    return {
        "allowed_placeholders": set(x.upper() for x in cfg.get("allowed_placeholder_values", [])),
        "allowed_roles": set(cfg.get("allowed_role_titles", [])),
        "ignore_exts": set(x.lower() for x in cfg.get("allowed_host_suffixes_ignore_exts", [])),
        "code_prefixes": tuple(cfg.get("allowed_code_prefixes", [])),
        "forbid_code": bool(cfg.get("forbid_code_blocks", True)),
        "code_langs": set(x.lower() for x in cfg.get("code_block_languages", [])),
        "custom_kw": [k for k in cfg.get("custom_forbidden_keywords", []) if k],
        "staff_res": staff_res,
    }


def scan_text(text, rel_path, rules=None):
    """扫描单段文本，返回命中列表（每项含 file, line, rule_id, transform, detail）。"""
    cfg = rules or load_redline_rules()
    compiled = _compile_cfg(cfg)

    hits = []
    seen = set()  # (line, rule_id) 去重，保留首个命中通道（优先 raw）

    def _add_hits(new_hits):
        for h in new_hits:
            key = (h["line"], h["rule_id"])
            if key not in seen:
                seen.add(key)
                hits.append(h)

    lines = text.replace("\r\n", "\n").split("\n")
    in_fence = False

    for lineno, line in enumerate(lines, 1):
        # 围栏代码块检测
        fm = FENCE_OPEN_RE.match(line)
        if fm:
            lang = fm.group(1).strip().lower()
            if not in_fence:
                in_fence = True
                if compiled["forbid_code"] and lang in compiled["code_langs"]:
                    _add_hits([{
                        "file": rel_path,
                        "line": lineno,
                        "rule_id": "CODE_RAW_BLOCK",
                        "transform": "raw",
                        "detail": "检测到源码围栏块（```%s），外带材料请改用 file:line 引用" % lang,
                    }])
            else:
                in_fence = False
            continue

        # 通道 1：原始行
        _add_hits(_scan_single_string(line, rel_path, lineno, "raw", compiled))

        # 通道 2：NFKC 归一化（全角转半角等）
        nfkc_line = unicodedata.normalize("NFKC", line)
        if nfkc_line != line:
            _add_hits(_scan_single_string(nfkc_line, rel_path, lineno, "nfkc", compiled))

        base_line = nfkc_line

        # 通道 3：\uXXXX / \xXX 转义还原
        if UNICODE_ESCAPE_RE.search(base_line):
            unesc = unicodedata.normalize("NFKC", _decode_unicode_escapes(base_line))
            if unesc != base_line:
                _add_hits(_scan_single_string(unesc, rel_path, lineno, "unicode_escape", compiled))

        # 通道 4：URL 百分号解码
        if URL_PERCENT_RE.search(base_line):
            udec = unicodedata.normalize("NFKC", _decode_url_percent(base_line))
            if udec != base_line:
                _add_hits(_scan_single_string(udec, rel_path, lineno, "url_decode", compiled))

        # 通道 5：Base64 片段解码
        for b64_text in _extract_base64_decoded_chunks(base_line):
            b64_norm = unicodedata.normalize("NFKC", b64_text)
            for sub in b64_norm.replace("\r\n", "\n").split("\n"):
                if sub.strip():
                    _add_hits(_scan_single_string(sub, rel_path, lineno, "base64_decode", compiled))

    # 通道 6：相邻行拼接（检测被换行拆断的敏感项，报起始行号，仅接受跨越行边界的命中）
    for idx in range(len(lines) - 1):
        lineno = idx + 1
        left = unicodedata.normalize("NFKC", lines[idx]).rstrip()
        right = unicodedata.normalize("NFKC", lines[idx + 1]).lstrip()
        if not left or not right:
            continue
        # 若行尾有续行符 \，先剥离再拼
        left_clean = left[:-1].rstrip() if left.endswith("\\") else left
        joined_direct = left_clean + right
        _add_hits(
            _scan_single_string(
                joined_direct,
                rel_path,
                lineno,
                "line_join",
                compiled,
                span_boundary=len(left_clean),
            )
        )
        # 同时尝试去空白后做 base64 解码（防多行折断的 base64）
        if len(joined_direct) >= 16:
            for b64_text in _extract_base64_decoded_chunks(joined_direct):
                b64_norm = unicodedata.normalize("NFKC", b64_text)
                for sub in b64_norm.replace("\r\n", "\n").split("\n"):
                    if sub.strip():
                        _add_hits(_scan_single_string(sub, rel_path, lineno, "base64_decode", compiled))

    hits.sort(key=lambda x: (x["line"], x["rule_id"]))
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
