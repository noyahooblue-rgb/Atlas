"""sanitize：外带材料可配置脱敏扫描器（纯只读）。

检测类别（覆盖红线）：
  IP_ADDR           IPv4 / IPv6 地址（允许 LOOPBACK 占位字，支持与中文直接粘连）
  URL               http/https/ftp/ssh/git/ws/jdbc/file/s3/www 等链接（支持与中文粘连及 JSON \\/）
  HOSTNAME          内部或外部域名/主机名及显式 host= 声明（排除常见文件名与 Java 包名）
  EMAIL             邮箱地址
  ACCOUNT           显式标注的账号/用户名/工号/员工号/staff id（支持可配置正则）
  SECRET_TOKEN      密码/口令/密钥/凭据/captchaKey/Authorization Bearer/无赋值号自由文本密钥/
                    前缀式密钥值及按 . _ - 驼峰切词命中凭据词的键名赋值
  REAL_NAME         角色词+中文人名、英文角色词+双首字母大写人名，以及手机号、身份证号
  USER_PATH         含本机用户名的 Windows/Linux/macOS 路径（未替换为 <HOME>）
  CODE_RAW_BLOCK    外带材料中的源码围栏块（允许 file:line 形式引用）
  CUSTOM_KEYWORD    规则清单中额外配置的敏感词

扫描前还原通道（命中均报原文件 file:line 并标出还原方式）：
  raw               原始文本
  zero_width        剥离零宽字符（U+200B/200C/200D/2060/FEFF）
  nfkc              Unicode NFKC 归一化（全角转半角等）
  html_entity       HTML 实体还原（&#x..; / &#..; / &amp; 等）
  json_slash        JSON 转义斜杠 \\/ 还原为 /
  unicode_escape    \\uXXXX / \\xXX 转义还原
  url_decode        URL 百分号编码解码（最多 2 轮）
  base64_decode     疑似 Base64 片段解码（含 URL 安全字母表 - _、无补位 =、最短阈值 12 字符）
  line_join         相邻行拼接（检测被换行拆断的敏感项，仅报跨行边界命中）
"""

import base64
import html
import json
import os
import re
import unicodedata
from urllib.parse import unquote

from .errors import PrecheckError
from .gitleaks_engine import normalize_line_unified, scan_texts_with_gitleaks
from .util import to_posix

# 最短 Base64 片段解码阈值（字符数，解码后 >= 8 字节），与 precheck/README.md 一致
MIN_BASE64_TOKEN_LEN = 12

ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
HTML_ENTITY_RE = re.compile(r"&(?:#x[0-9a-fA-F]+|#\d+|amp|lt|gt|quot|apos|sol|colon|equals|commat|period);")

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

# 使用 ASCII 边界并在遇到中文字符时停止，确保与中文直接粘连也能精确命中
URL_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:https?|ftps?|ssh|git|wss?|s3|file|ldap|ldaps|smb|rdp|telnet)://[^\s<>\"'`)\u4e00-\u9fff\uff00-\uffef]+|"
    r"(?<![A-Za-z0-9_])jdbc:[a-z0-9_+.-]+://[^\s<>\"'`)\u4e00-\u9fff\uff00-\uffef]+|"
    r"(?<![A-Za-z0-9_])www\.[a-z0-9-]+(?:\.[a-z0-9-]+)+(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)

EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?![A-Za-z0-9._%+-])"
)

HOSTNAME_FQDN_RE = re.compile(
    r"(?<![A-Za-z0-9_./@-])"
    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*"
    r"\.(?:internal|corp|local|lan|intranet|intra|bank|com|cn|net|org|io|dev|gov|edu|cloud|svc|cluster|biz|info|co|uk|sg|hk)"
    r"(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
LABELED_HOST_RE = re.compile(
    r"(?i)(?:(?<![A-Za-z0-9_])(?:hostname|host_name|server_host|db_host|mq_host|proxy_host)(?![A-Za-z0-9_])|主机名|服务器地址)\s*[:=：]\s*[\"']?([A-Za-z0-9][A-Za-z0-9._-]{2,})[\"']?"
)

# 通用键值赋值（键名按 . _ - 驼峰切词判断是否为密码/凭据键）
GENERIC_KEY_ASSIGN_RE = re.compile(
    r"(?=(?<![A-Za-z0-9_])([\"']?)([A-Za-z][A-Za-z0-9_.-]{1,64})\1\s*[:=：]\s*[\"']?([^\s\"'<>`,;)}\u4e00-\u9fff\uff00-\uffef\]]{3,}))"
)
CN_SECRET_ASSIGN_RE = re.compile(
    r"(?:密码|口令|密钥|验证码密钥|动态口令密钥|令牌|凭据)\s*[:=：]\s*[\"']?([^\s\"'<>`,;)}\]\uff00-\uffef]{3,})[\"']?"
)
SECRET_XML_RE = re.compile(
    r"<([A-Za-z][A-Za-z0-9_.-]{1,64})>\s*([^<\s]{3,})\s*</\1>"
)

# 切词后命中的敏感词段与相邻双词段
SECRET_KEY_SINGLE_TOKENS = {
    "password", "passwd", "pwd", "pass", "passphrase",
    "secret", "secrets", "token", "tokens",
    "credential", "credentials", "cred", "creds",
    "apikey", "accesskey", "privatekey", "captchakey",
    "keystore", "truststore",
}
SECRET_KEY_BIGRAMS = {
    ("pass", "word"),
    ("api", "key"),
    ("access", "key"),
    ("private", "key"),
    ("secret", "key"),
    ("captcha", "key"),
    ("captcha", "secret"),
    ("captcha", "token"),
    ("captcha", "salt"),
    ("captcha", "sign"),
    ("verify", "key"),
    ("kaptcha", "key"),
    ("signing", "key"),
    ("encrypt", "key"),
    ("encryption", "key"),
    ("aes", "key"),
    ("des", "key"),
    ("hmac", "key"),
    ("otp", "secret"),
    ("totp", "secret"),
    ("client", "secret"),
    ("auth", "token"),
    ("access", "token"),
    ("refresh", "token"),
    ("session", "token"),
}
NON_SECRET_SUFFIX_TOKENS = {
    "count", "len", "length", "size", "limit", "max", "min",
    "timeout", "ttl", "expire", "expires", "expiry", "retry", "retries",
    "enabled", "enable", "disabled", "flag", "policy", "type", "alg", "algorithm",
    "header", "field", "name", "column", "path", "file", "dir", "url", "uri",
    "endpoint", "format", "regex", "pattern", "rule", "rules", "mode", "level",
    "version", "check", "checker", "validator", "scanner", "status", "state",
    "hint", "label", "desc", "description", "rate", "ratio",
}

# 无赋值号的自由文本密钥（中文 / 英文）
FREE_TEXT_SECRET_CN_RE = re.compile(
    r"(?:会话令牌|访问令牌|刷新令牌|认证令牌|接口密钥|验证码密钥|动态口令密钥|私钥|口令|密码|密钥|令牌|凭据)"
    r"\s+[\"'`]?([A-Za-z0-9._~+/=-]{6,})[\"'`]?"
)
FREE_TEXT_SECRET_EN_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(?:session[\s_-]?token|access[\s_-]?token|refresh[\s_-]?token|auth[\s_-]?token|"
    r"api[\s_-]?key|secret[\s_-]?key|private[\s_-]?key|captcha[\s_-]?key|credential|password|passwd|secret|token)"
    r"\s+[\"'`]?([A-Za-z0-9._~+/=-]{6,})[\"'`]?"
)

AUTH_HEADER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])Authorization\s*[:=]\s*[\"']?(?:Bearer|Basic|Token|ApiKey|Digest)\s+([^\s\"'<>]{3,})[\"']?"
)
BEARER_STANDALONE_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(?:Bearer|Basic)\s+([A-Za-z0-9._~+/=-]{6,})(?![A-Za-z0-9._~+/=-])"
)

# 常见前缀式密钥值（不依赖前面是否有空格或赋值号，允许紧贴中文/引号）
TOKEN_PATTERN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{12,}(?![A-Za-z0-9_])|"
    r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{12,}(?![A-Za-z0-9_])|"
    r"(?<![A-Za-z0-9_])sk-[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_-])|"
    r"(?<![A-Za-z0-9_])AIza[0-9A-Za-z_-]{16,}(?![A-Za-z0-9_-])|"
    r"(?<![A-Za-z0-9_])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9_])xox[baprs]-[A-Za-z0-9-]{8,}(?![A-Za-z0-9-])|"
    r"(?<![A-Za-z0-9_])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?![A-Za-z0-9_-])|"
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----"
)

LABELED_NAME_CN_RE = re.compile(
    r"(?:真实姓名|姓名|联系人|负责人|经办人|对接人|审批人姓名|审批人|复核人|提交人姓名|提交人|起草人|值班人|签字|签署人|(?i:(?<![A-Za-z0-9_])(?:owner|contact|assignee|author|reviewer|maintainer)(?![A-Za-z0-9_])))"
    r"\s*(?:[:=：为是]|\s)\s*[\"']?([\u4e00-\u9fff]{2,4})(?![\u4e00-\u9fff])"
)
LABELED_NAME_EN_RE = re.compile(
    r"(?i:(?<![A-Za-z0-9_])(?:owner|contact|contact[\s_-]?person|assignee|author|reviewer|maintainer|manager|lead|real[\s_-]?name|full[\s_-]?name|contact[\s_-]?name|handled[\s_-]?by|created[\s_-]?by|approved[\s_-]?by)(?![A-Za-z0-9_]))"
    r"\s*(?:[:=：]|\s)\s*[\"']?([A-Za-z]{2,20}\s+[A-Za-z]{2,20})[\"']?"
)
NON_NAME_EN_PAIRS = {
    "not set", "not applicable", "none assigned", "no data", "no one",
    "auto generated", "to be", "in progress", "not available", "tech lead", "project manager", "test lead", "dev lead", "team lead", "code owner",
}

CN_MOBILE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
CN_ID_CARD_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)

WIN_USER_PATH_RE = re.compile(
    r"(?i)[A-Za-z]:[\\/]Users[\\/](?!<HOME>(?:[\\/]|$)|Public(?:[\\/]|$)|Default(?:[\\/]|$))([^\\/\s\"'`\u4e00-\u9fff]+)"
)
UNIX_USER_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(?:home|Users)/(?!<HOME>(?:/|$)|runner(?:/|$)|ubuntu(?:/|$))([^/\s\"'`\u4e00-\u9fff]+)"
)

FENCE_OPEN_RE = re.compile(r"^\s{0,3}`{3,}\s*([A-Za-z0-9_+-]*)")

# 还原辅助正则
UNICODE_ESCAPE_RE = re.compile(r"(?:\\u[0-9a-fA-F]{4}|\\x[0-9a-fA-F]{2})")
URL_PERCENT_RE = re.compile(r"%[0-9a-fA-F]{2}")
# 允许出现在引号、JSON 值、key=val、中文旁边等上下文中的 Base64 片段（含 URL-safe - _ 与无补位 =）
BASE64_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9+_])([A-Za-z0-9+/_-]{%d,}={0,2})(?![A-Za-z0-9+/_-])" % MIN_BASE64_TOKEN_LEN
)
PURE_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

DEFAULT_STAFF_ID_PATTERNS = [
    r"(?:工号|员工号|员工编号|人员编号|职员号|柜员号|操作员号|操作员|账号|用户名|登录名|登录账号)\s*(?:[:=：#为是]|\s)\s*[\"']?([A-Za-z0-9._-]{3,24})[\"']?",
    r"(?i)(?<![A-Za-z0-9_])(?:staff[\s_-]?id|emp(?:loyee)?[\s_-]?(?:id|no|num|code)|worker[\s_-]?id|badge[\s_-]?(?:id|no)|user[\s_-]?id|login[\s_-]?id|account(?:[\s_-]?(?:id|no|name))?|username|user_name)(?![A-Za-z0-9_])\s*(?:[:=：#]|\s)\s*[\"']?([A-Za-z0-9._-]{3,24})[\"']?",
]

TRANSFORM_LABELS = {
    "raw": "",
    "zero_width": "经零宽字符剥离还原命中",
    "nfkc": "经 NFKC 归一化还原命中",
    "html_entity": "经 HTML 实体还原命中",
    "json_slash": "经 JSON 转义斜杠还原命中",
    "unicode_escape": "经 \\uXXXX 转义还原命中",
    "url_decode": "经 URL 百分号解码还原命中",
    "base64_decode": "经 Base64 解码还原命中",
    "pre_normalized": "经统一前置还原命中",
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


def _split_key_tokens(key_name):
    """按 . _ - 和驼峰边界切分键名，返回小写词段列表。"""
    parts = re.split(r"[._-]+", key_name.strip().strip("\"'"))
    tokens = []
    for p in parts:
        if not p:
            continue
        sub = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", p).split()
        for t in sub:
            if t:
                tokens.append(t.lower())
    return tokens


def _is_secret_key_name(key_name, val):
    """判断切词后的键名是否属于密码/凭据/密钥类（同时检查原始分隔词段与驼峰切词，覆盖大小写混写如 Db.PasS / CapTchA_kEy）。"""
    raw_parts = [p.lower() for p in re.split(r"[._-]+", key_name.strip().strip("\"'")) if p]
    camel_tokens = _split_key_tokens(key_name)
    if not raw_parts and not camel_tokens:
        return False
    for tok_seq in (raw_parts, camel_tokens):
        if len(tok_seq) >= 2 and tok_seq[-1] in NON_SECRET_SUFFIX_TOKENS:
            return False
    if (raw_parts == ["pass"] or camel_tokens == ["pass"]) and re.match(
        r"^(?:\d+(?:/\d+|%)?|true|false|ok|yes|no)$", val.strip(), re.IGNORECASE
    ):
        return False
    for tok_seq in (raw_parts, camel_tokens):
        for t in tok_seq:
            if t in SECRET_KEY_SINGLE_TOKENS:
                return True
        for i in range(len(tok_seq) - 1):
            if (tok_seq[i], tok_seq[i + 1]) in SECRET_KEY_BIGRAMS:
                return True
    return False


def _looks_like_free_text_secret_val(val):
    """用于无赋值号的英文自由文本密钥判定：避免 'token count'、'password policy' 误报。"""
    v = val.strip().strip("\"'`")
    if len(v) < 6:
        return False
    # 纯小写或首字母大写普通英文词（无数字、无符号）视为普通描述词而非密钥值
    if v.isalpha() and (v.islower() or v.istitle()):
        return False
    return True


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


def _try_decode_b64_token(cand):
    if len(cand) < MIN_BASE64_TOKEN_LEN or len(cand) > 4096:
        return None
    if PURE_HEX_RE.match(cand) or UUID_RE.match(cand):
        return None
    if cand.isalpha() and (cand.islower() or cand.isupper()):
        return None
    # 必须是合法长度余数（Base64 有效长度 % 4 != 1）
    stripped = cand.rstrip("=")
    if len(stripped) < MIN_BASE64_TOKEN_LEN or len(stripped) % 4 == 1:
        return None
    padded = stripped + ("=" * ((4 - len(stripped) % 4) % 4))
    decoders = (base64.urlsafe_b64decode, base64.b64decode) if ("-" in padded or "_" in padded) else (base64.b64decode, base64.urlsafe_b64decode)
    raw_bytes = None
    for dec in decoders:
        try:
            raw_bytes = dec(padded.encode("ascii"))
            break
        except Exception:
            continue
    if not raw_bytes or len(raw_bytes) < 8:
        return None
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None
    printable = sum(1 for ch in text if ch.isprintable() or ch in "\r\n\t")
    if printable / max(len(text), 1) < 0.90:
        return None
    return text


def _extract_base64_decoded_chunks(s):
    """从单行中提取疑似 Base64 片段（含 URL-safe 与无 = 补位及嵌在更长串里的段）并解码。"""
    decoded_list = []
    seen_cands = set()

    def _collect(cand):
        if cand in seen_cands:
            return
        seen_cands.add(cand)
        res = _try_decode_b64_token(cand)
        if res is not None:
            decoded_list.append(res)

    for m in BASE64_CANDIDATE_RE.finditer(s):
        whole = m.group(1)
        _collect(whole)
        # 若嵌在带 / 或 - 的更长串里（如 prefix/BASE64 或 prefix-BASE64），拆子段再试
        if "/" in whole or "-" in whole:
            for sub in re.split(r"[/]", whole):
                if len(sub) >= MIN_BASE64_TOKEN_LEN:
                    _collect(sub)
    return decoded_list


def _is_allowed_two_segment_code_ref(cand_lower, code_prefixes):
    """M4：只放行“前缀 + 恰好一个标签”的两段式代码引用（如 logger.info、self.dev、java.io），
    三段及以上（如 sys.core-bank.corp、os.prod.corp.internal）一律照报。"""
    parts = cand_lower.split(".")
    if len(parts) != 2:
        return False
    prefix_with_dot = parts[0] + "."
    return any(p.lower() == prefix_with_dot for p in code_prefixes)


def _scan_single_string(
    line,
    rel_path,
    lineno,
    transform,
    cfg_compiled,
    span_boundary=None,
):
    """在单段文本上执行所有内容类规则扫描。"""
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
        end_pos = match_obj.end()
        if end_pos == match_obj.start() and match_obj.lastindex:
            end_pos = match_obj.end(match_obj.lastindex)
        return match_obj.start() < b < end_pos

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
        if _is_allowed_two_segment_code_ref(cand_lower, code_prefixes):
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

    # 6. Secrets / Tokens / Credentials / Free-text secrets
    secret_hit = False
    for m in TOKEN_PATTERN_RE.finditer(line):
        if _crosses(m):
            _emit("SECRET_TOKEN", "检测到前缀式密钥/令牌/私钥凭证特征")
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
            if _crosses(m) and _is_secret_key_name(m.group(1), m.group(2)) and not _is_placeholder(m.group(2), allowed_placeholders):
                _emit("SECRET_TOKEN", "检测到 XML 敏感密钥/凭据配置")
                secret_hit = True
                break
    if not secret_hit:
        for m in CN_SECRET_ASSIGN_RE.finditer(line):
            if _crosses(m) and not _is_placeholder(m.group(1), allowed_placeholders):
                _emit("SECRET_TOKEN", "检测到中文敏感密码/密钥/令牌赋值")
                secret_hit = True
                break
    if not secret_hit:
        for m in GENERIC_KEY_ASSIGN_RE.finditer(line):
            if not _crosses(m):
                continue
            key_name = m.group(2)
            val = m.group(3)
            if _is_secret_key_name(key_name, val) and not _is_placeholder(val, allowed_placeholders):
                _emit("SECRET_TOKEN", "检测到密码/凭据/密钥/captchaKey/令牌赋值")
                secret_hit = True
                break
    if not secret_hit:
        for m in FREE_TEXT_SECRET_CN_RE.finditer(line):
            val = m.group(1)
            if _crosses(m) and not _is_placeholder(val, allowed_placeholders):
                _emit("SECRET_TOKEN", "检测到无赋值号的自由文本密钥/令牌")
                secret_hit = True
                break
    if not secret_hit:
        for m in FREE_TEXT_SECRET_EN_RE.finditer(line):
            val = m.group(1)
            if _crosses(m) and _looks_like_free_text_secret_val(val) and not _is_placeholder(val, allowed_placeholders):
                _emit("SECRET_TOKEN", "检测到无赋值号的自由文本密钥/令牌")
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
    seen = set()

    def _add_hits(new_hits):
        for h in new_hits:
            key = (h["line"], h["rule_id"])
            if key not in seen:
                seen.add(key)
                hits.append(h)

    lines = text.replace("\r\n", "\n").split("\n")
    in_fence = False

    for lineno, line in enumerate(lines, 1):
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

        # 通道 2：剥离零宽字符（U+200B/200C/200D/2060/FEFF）
        zw_line = ZERO_WIDTH_RE.sub("", line)
        if zw_line != line:
            _add_hits(_scan_single_string(zw_line, rel_path, lineno, "zero_width", compiled))

        # 通道 3：NFKC 归一化（全角转半角等）
        nfkc_line = unicodedata.normalize("NFKC", zw_line)
        if nfkc_line != zw_line:
            _add_hits(_scan_single_string(nfkc_line, rel_path, lineno, "nfkc", compiled))

        base_line = nfkc_line

        # 通道 4：HTML 实体还原（&#x..; / &#..; / &amp; 等）
        if HTML_ENTITY_RE.search(base_line):
            h_unesc = unicodedata.normalize("NFKC", html.unescape(base_line))
            if h_unesc != base_line:
                _add_hits(_scan_single_string(h_unesc, rel_path, lineno, "html_entity", compiled))
                base_line = h_unesc

        # 通道 5：JSON 转义斜杠 \/ 还原
        if r"\/" in base_line:
            js_line = base_line.replace(r"\/", "/")
            _add_hits(_scan_single_string(js_line, rel_path, lineno, "json_slash", compiled))
            base_line = js_line

        # 通道 6：\uXXXX / \xXX 转义还原
        if UNICODE_ESCAPE_RE.search(base_line):
            unesc = unicodedata.normalize("NFKC", _decode_unicode_escapes(base_line))
            if unesc != base_line:
                _add_hits(_scan_single_string(unesc, rel_path, lineno, "unicode_escape", compiled))

        # 通道 7：URL 百分号解码
        if URL_PERCENT_RE.search(base_line):
            udec = unicodedata.normalize("NFKC", _decode_url_percent(base_line))
            if udec != base_line:
                _add_hits(_scan_single_string(udec, rel_path, lineno, "url_decode", compiled))

        # 通道 7b：统一全量还原（JSON \"、CSV ""、\uXXXX、URL %XX 组合嵌套还原后再扫任意位置键值对）
        unified_line = normalize_line_unified(line)
        if unified_line not in (line, zw_line, nfkc_line, base_line):
            _add_hits(_scan_single_string(unified_line, rel_path, lineno, "pre_normalized", compiled))
            base_line = unified_line

        # 通道 8：Base64 片段解码（含 URL-safe 与无补位 =）
        for b64_text in _extract_base64_decoded_chunks(base_line):
            b64_norm = unicodedata.normalize("NFKC", ZERO_WIDTH_RE.sub("", b64_text))
            for sub in b64_norm.replace("\r\n", "\n").split("\n"):
                if sub.strip():
                    _add_hits(_scan_single_string(sub, rel_path, lineno, "base64_decode", compiled))

    # 通道 9：相邻行拼接（检测被换行拆断的敏感项，报起始行号，仅接受跨越行边界的命中；
    # 若该行或下一行已在单行通道命中同一规则，则去重不再重复报 line_join）
    single_line_seen = set(seen)

    def _add_join_hits(new_hits):
        for h in new_hits:
            if (h["line"], h["rule_id"]) in single_line_seen or (h["line"] + 1, h["rule_id"]) in single_line_seen:
                continue
            key = (h["line"], h["rule_id"])
            if key not in seen:
                seen.add(key)
                hits.append(h)

    for idx in range(len(lines) - 1):
        lineno = idx + 1
        left = normalize_line_unified(lines[idx]).rstrip()
        right = normalize_line_unified(lines[idx + 1]).lstrip()
        if not left or not right:
            continue
        left_clean = left[:-1].rstrip() if left.endswith("\\") else left
        joined_direct = left_clean + right
        _add_join_hits(
            _scan_single_string(
                joined_direct,
                rel_path,
                lineno,
                "line_join",
                compiled,
                span_boundary=len(left_clean),
            )
        )
        joined_space = left_clean + " " + right
        _add_join_hits(
            _scan_single_string(
                joined_space,
                rel_path,
                lineno,
                "line_join",
                compiled,
                span_boundary=len(left_clean),
            )
        )
        if len(joined_direct) >= MIN_BASE64_TOKEN_LEN:
            for b64_text in _extract_base64_decoded_chunks(joined_direct):
                b64_norm = unicodedata.normalize("NFKC", ZERO_WIDTH_RE.sub("", b64_text))
                for sub in b64_norm.replace("\r\n", "\n").split("\n"):
                    if sub.strip():
                        _add_join_hits(_scan_single_string(sub, rel_path, lineno, "base64_decode", compiled))

    hits.sort(key=lambda x: (x["line"], x["rule_id"]))
    return hits


# 仅放行显式后缀白名单且文件头魔数匹配的真二进制静态资源；
# 其余任何假后缀、未知二进制或含 NUL 文件一律拒绝；真二进制再抽可打印 ASCII 串复扫。
DEFAULT_ALLOWED_BINARY_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
})

PRINTABLE_ASCII_RUN_RE = re.compile(rb"[ -~]{6,}")


def _matches_binary_magic(ext, raw):
    """校验常见图片与字体文件头魔数，防止把含敏感文本的伪装文件改成 .png/.woff 绕过扫描。"""
    ext = ext.lower()
    if ext == ".png":
        return raw.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in (".jpg", ".jpeg"):
        return raw.startswith(b"\xff\xd8\xff")
    if ext == ".gif":
        return raw.startswith((b"GIF87a", b"GIF89a"))
    if ext == ".bmp":
        return raw.startswith(b"BM")
    if ext == ".ico":
        return raw.startswith((b"\x00\x00\x01\x00", b"\x00\x00\x02\x00"))
    if ext == ".webp":
        return len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    if ext == ".woff":
        return raw.startswith(b"wOFF")
    if ext == ".woff2":
        return raw.startswith(b"wOF2")
    if ext == ".ttf":
        return raw.startswith((b"\x00\x01\x00\x00", b"true"))
    if ext == ".otf":
        return raw.startswith(b"OTTO")
    if ext == ".eot":
        return len(raw) >= 36 and raw[34:36] == b"LP"
    return False


def _extract_printable_ascii_strings(raw, min_len=6):
    """类似 strings：从魔数校验通过的二进制中抽取长度 >= min_len 的可打印 ASCII 串。"""
    pat = PRINTABLE_ASCII_RUN_RE if min_len == 6 else re.compile(rb"[ -~]{%d,}" % min_len)
    runs = [m.group(0).decode("ascii") for m in pat.finditer(raw)]
    return "\n".join(runs)


def decode_file_candidates(raw, rel_path, allowed_binary_exts=None):
    """返回 (texts_list, status)：
      - 若后缀在白名单内，必须同时校验文件头魔数：
        * 魔数不符 -> ([], "rejected_binary")
        * 魔数符合 -> ([ascii_strings] 或 [], "allowed_binary")，抽取 >=6 字符可打印 ASCII 串复扫
      - 若含 NUL（且非 UTF-16 BOM）且不在白名单 -> ([], "rejected_binary")
      - 文本文件（含混编码文件）：按所有能解码的方式各生成一路文本（UTF-8 errors=replace、GBK、GB18030），
        去重后全部送审，任一路命中即拦；若三路严格解码均失败且无敏感命中仍按 undecodable 拒绝。
    """
    exts = DEFAULT_ALLOWED_BINARY_EXTS if allowed_binary_exts is None else frozenset(
        x.lower() if x.startswith(".") else "." + x.lower() for x in allowed_binary_exts
    )
    ext = os.path.splitext(rel_path)[1].lower()

    # 0. 白名单二进制后缀：无论是否含 NUL，一律强制校验文件头魔数
    if ext in exts:
        if _matches_binary_magic(ext, raw):
            ascii_text = _extract_printable_ascii_strings(raw, min_len=6)
            return ([ascii_text] if ascii_text else []), "allowed_binary"
        return [], "rejected_binary"

    # 1. BOM 识别（UTF-16LE / UTF-16BE / UTF-8-SIG）
    if raw.startswith(b"\xff\xfe") and not raw.startswith(b"\xff\xfe\x00\x00"):
        try:
            return [raw.decode("utf-16")], "utf-16-le"
        except UnicodeDecodeError:
            return [], "rejected_binary"
    if raw.startswith(b"\xfe\xff"):
        try:
            return [raw.decode("utf-16")], "utf-16-be"
        except UnicodeDecodeError:
            return [], "rejected_binary"

    body = raw
    has_utf8_bom = raw.startswith(b"\xef\xbb\xbf")
    if has_utf8_bom:
        body = raw[3:]

    # 2. 含 NUL 字节（非 UTF-16 BOM 且不在白名单）：一律拒绝
    if b"\x00" in body:
        return [], "rejected_binary"

    # 3. 多编码各扫一遍（M2）：UTF-8（严格或 errors=replace）、GBK、GB18030
    texts = []
    seen_texts = set()

    def _add_text(t):
        if t not in seen_texts:
            seen_texts.add(t)
            texts.append(t)

    strict_encs = []
    for enc in ("utf-8", "gbk", "gb18030"):
        try:
            decoded = body.decode(enc)
            strict_encs.append(enc)
            _add_text(decoded)
        except UnicodeDecodeError:
            continue

    if "utf-8" not in strict_encs:
        # 含非 UTF-8 字节（例如 UTF-8 中文里夹 GBK 字节）：补一路 UTF-8 errors=replace，
        # 确保文件中的 UTF-8 中文标签（密码=、账号=、负责人：）不会被 GBK 解码成乱码而漏检
        _add_text(body.decode("utf-8", errors="replace"))

    if not strict_encs:
        # 严格 UTF-8/GBK/GB18030 均失败：也补 GBK/GB18030 replace 以便先报真实敏感命中；
        # 若最终无命中仍按 undecodable 拒绝（fail-closed）
        _add_text(body.decode("gbk", errors="replace"))
        _add_text(body.decode("gb18030", errors="replace"))
        return texts, "undecodable"

    primary_status = "utf-8-sig" if (has_utf8_bom and "utf-8" in strict_encs) else strict_encs[0]
    return texts, primary_status


def decode_file_for_scan(raw, rel_path, allowed_binary_exts=None):
    """兼容旧接口：返回 (主文本或None, status)。"""
    texts, status = decode_file_candidates(raw, rel_path, allowed_binary_exts=allowed_binary_exts)
    if status in ("allowed_binary", "rejected_binary", "undecodable"):
        return None, status
    return (texts[0] if texts else ""), status


def scan_directory_detailed(
    target_dir,
    rules=None,
    require_gitleaks=False,
    gitleaks_bin=None,
    gitleaks_config=None,
):
    """递归扫描目录下所有文件，返回完整扫描集合与命中列表；绝不悄悄跳过未知二进制或乱码文件。"""
    if not os.path.isdir(target_dir):
        raise PrecheckError("扫描目录不存在：%s" % target_dir)
    cfg = rules or load_redline_rules()
    allowed_binary_exts = cfg.get("allowed_binary_extensions")

    all_files = []
    scanned_files = []
    allowed_binary_files = []
    rejected_files = []
    undecodable_files = []
    file_texts = []

    for root, dirs, files in os.walk(target_dir):
        dirs.sort()
        for name in sorted(files):
            full = os.path.join(root, name)
            rel = to_posix(os.path.relpath(full, target_dir))
            all_files.append(rel)
            try:
                with open(full, "rb") as fh:
                    raw = fh.read()
            except OSError as exc:
                raise PrecheckError("无法读取文件 %s：%s" % (full, exc))

            texts, status = decode_file_candidates(raw, rel, allowed_binary_exts=allowed_binary_exts)
            if status == "allowed_binary":
                allowed_binary_files.append(rel)
                for t in texts:
                    file_texts.append((rel, t))
            elif status == "rejected_binary":
                rejected_files.append("%s（非白名单二进制或文件头魔数不匹配）" % rel)
            elif status == "undecodable":
                undecodable_files.append("%s（无法按UTF-8/GBK/GB18030严格解码）" % rel)
                for t in texts:
                    file_texts.append((rel, t))
            else:
                scanned_files.append(rel)
                for t in texts:
                    file_texts.append((rel, t))

    if rejected_files:
        raise PrecheckError(
            "存在无法扫描的文件（拒绝悄悄跳过）：%s" % ", ".join(rejected_files)
        )

    raw_hits = []
    if require_gitleaks and file_texts:
        raw_hits.extend(
            scan_texts_with_gitleaks(
                file_texts,
                gitleaks_bin=gitleaks_bin,
                config_path=gitleaks_config,
                require_gitleaks=True,
            )
        )
    for rel, text in file_texts:
        raw_hits.extend(scan_text(text, rel, rules=cfg))

    all_hits = []
    seen_hits = set()
    for h in raw_hits:
        key = (h["file"], h["line"], h["rule_id"])
        if key not in seen_hits:
            seen_hits.add(key)
            all_hits.append(h)

    if undecodable_files and not all_hits:
        raise PrecheckError(
            "存在无法扫描的文件（拒绝悄悄跳过）：%s" % ", ".join(undecodable_files)
        )

    all_hits.sort(key=lambda x: (x["file"], x["line"], x["rule_id"]))
    return {
        "all_files": all_files,
        "scanned_files": scanned_files,
        "allowed_binary_files": allowed_binary_files,
        "hits": all_hits,
    }


def scan_directory(
    target_dir,
    rules=None,
    require_gitleaks=False,
    gitleaks_bin=None,
    gitleaks_config=None,
):
    """递归扫描目录下所有文本文件，返回 (扫描文件数, 命中列表)。

    当 require_gitleaks=True 时：
      - 第一道调用固定版本 gitleaks + gitleaks-extra.toml + 前置还原层（找不到 gitleaks 直接报错拒绝）；
      - 第二道调用自写规则 scan_text，两边任一命中即拦截。
    """
    res = scan_directory_detailed(
        target_dir,
        rules=rules,
        require_gitleaks=require_gitleaks,
        gitleaks_bin=gitleaks_bin,
        gitleaks_config=gitleaks_config,
    )
    return len(res["scanned_files"]), res["hits"]
