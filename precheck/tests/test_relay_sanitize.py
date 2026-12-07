"""relay pack/unpack 与 sanitize 脱敏扫描测试（覆盖多通道还原、6 类定点补漏、收紧豁免与零误报）。"""

import base64
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from precheck.cli import main as cli_main
from precheck.gitleaks_engine import scan_texts_with_gitleaks
from precheck.sanitize import scan_text


def _run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli_main(argv)
    return rc, out.getvalue(), err.getvalue()


def _write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)


class RelaySanitizeTests(unittest.TestCase):
    def test_sensitive_variants_all_caught(self):
        samples = [
            "地址 10.24.1.88 端口 8080",
            "回环写法错误 127.0.0.1:9000",
            "内网链接 https://portal.example.org/docs/a",
            "数据库 jdbc:mysql://db01.internal:3306/demo",
            "主机名: app-node-01.corp",
            "联系人邮箱 alice.demo@example.net",
            "账号: emp_88421",
            "工号 E90231",
            "员工号：A008812",
            "staff id S99201",
            "password=MyStr0ngPass!99",
            "db_password=alpha_beta_9",
            "access_token: tok_99112233",
            "redisPwd = rpass_88",
            "myApi" + "Key: " + "key_" + "abc12345",
            "captchaKey=cap_882211",
            "CAPTCHA_KEY: cap_upper_77",
            "\"captchaKey\": \"ck_json_55\"",
            "<captchaKey>ck_xml_66</captchaKey>",
            "Authorization: Bearer abc12345",
            "Authorization: Basic dXNlcjpwYXNz",
            "验证码密钥: cap_sec_99887766",
            "令牌: " + "github_" + "pat_11ABCDEFGH012345678901234567890",
            "token: " + "ghp_" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ123456",
            "真实姓名: 张三丰",
            "负责人：李明远",
            "经办人 王晓东",
            "owner: Alice Smith",
            "contact: Bob Johnson",
            "联系电话 13800138000",
            "路径 C:\\Users\\zhangsan\\project\\demo",
            "路径 /home/lisi/work/repo",
            "```java\npublic class Demo {}\n```",
        ]
        for idx, s in enumerate(samples):
            hits = scan_text(s, "sample_%d.md" % idx)
            self.assertGreater(len(hits), 0, "漏检样本 #%d: %s" % (idx, s))

    def test_rework2_six_categories_all_caught(self):
        # 1. 键名拆词（. / _ / - / 驼峰）匹配 credential(s) / pass / pwd / password
        key_samples = [
            "spring.datasource.pass=MyDbPass99",
            "app.auth.password: SecVal_88",
            "redis.cluster.pwd = rpwd_7711",
            "admin_pwd=AdminSec88",
            "pass_word: PwVal_1234",
            "userPass=CamelPass77",
            "service.credential=cred_998877",
            "api-credentials: creds_abc123",
            "\"db.pass\": \"jsonPass88\"",
        ]
        for s in key_samples:
            hits = scan_text(s, "key_split.md")
            self.assertTrue(any(h["rule_id"] == "SECRET_TOKEN" for h in hits), "漏检键名拆词: %s -> %s" % (s, hits))

        # 2. 无 =/: 自由文本口令/令牌 + 固定前缀令牌无视前文
        freetext_samples = [
            "请使用会话令牌 tok_9988776655 登录",
            "临时口令 MyTempPass8899 请妥善保管",
            "token abc123456789",
            "前缀密钥" + "sk-" + "1234567890abcdefghij已失效",
            "旧令牌" + "ghp_" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ123456需吊销",
            "凭证" + "github_" + "pat_11ABCDEFGH012345678901234567890在此",
            "云密钥" + "AKIA" + "IOSFODNN7EXAMPLE泄漏",
            "机器人" + "xoxb-" + "1234567890-1234567890-abcdef123456",
        ]
        for s in freetext_samples:
            hits = scan_text(s, "freetext.md")
            self.assertTrue(any(h["rule_id"] == "SECRET_TOKEN" for h in hits), "漏检自由文本/前缀令牌: %s -> %s" % (s, hits))

        # 3. 中文直连 URL / 主机名 / IP（无空格无标点）
        cjk_adjacent = [
            ("请访问https://portal.example.org/docs/v1查看详情", "URL"),
            ("目标地址10.24.1.88端口未开放", "IP_ADDR"),
            ("节点db01.internal状态异常", "HOSTNAME"),
            ("接口位于http://app-node-01.corp:8080/api下面", "URL"),
        ]
        for s, expected_rule in cjk_adjacent:
            hits = scan_text(s, "cjk_adj.md")
            self.assertTrue(any(h["rule_id"] == expected_rule for h in hits), "漏检中文直连(%s): %s -> %s" % (expected_rule, s, hits))

        # 4. JSON 转义斜杠 \/
        json_slash = '{"endpoint": "https:\\/\\/portal.example.org\\/api\\/v2", "jdbc": "http:\\/\\/10.24.1.88\\/health"}'
        hits_js = scan_text(json_slash, "json_slash.json")
        self.assertTrue(any(h["rule_id"] == "URL" and h["transform"] == "json_slash" for h in hits_js), hits_js)

        # 5. Base64 URL-safe (-/_)、无 = 补位、嵌在引号或长串内
        raw_secret = b"https://portal.example.org/a?k=1&v=2"
        urlsafe_unpadded = base64.urlsafe_b64encode(raw_secret).decode("ascii").rstrip("=")
        b64_cases = [
            '{"payload":"%s"}' % urlsafe_unpadded,
            "data:text/plain;base64,%s" % urlsafe_unpadded,
            "prefix=%s&end=1" % base64.b64encode(b"db_password=UnpaddedSec9").decode("ascii").rstrip("="),
        ]
        for s in b64_cases:
            hits = scan_text(s, "b64_ext.md")
            self.assertTrue(any(h["transform"] == "base64_decode" for h in hits), "漏检 Base64 变体: %s -> %s" % (s, hits))

        # 6. 零宽字符拆字 + HTML 实体还原
        zw_samples = [
            ("pass\u200bword=Real\u200cSecret99", "SECRET_TOKEN", "zero_width"),
            ("10.\u200d24.1\u2060.88", "IP_ADDR", "zero_width"),
            ("htt\ufeffps://portal.example.org/api", "URL", "zero_width"),
            ("&#x70;assword=HtmlSec9988", "SECRET_TOKEN", "html_entity"),
            ("&#112;assword=DecHtmlSec77", "SECRET_TOKEN", "html_entity"),
            ("https:&#x2F;&#x2F;portal.example.org&#x2F;docs", "URL", "html_entity"),
        ]
        for s, rule_id, transform in zw_samples:
            hits = scan_text(s, "zw_html.md")
            self.assertTrue(
                any(h["rule_id"] == rule_id and h["transform"] == transform for h in hits),
                "漏检(%s/%s): %r -> %s" % (rule_id, transform, s, hits),
            )

    def test_transform_restoration_channels(self):
        # 1. NFKC 全角转半角（含全角 captchaKey 与全角 IP）
        fullwidth_captcha = "ｃａｐｔｃｈａＫｅｙ＝ｓｅｃｒｅｔ９９８８"
        h1 = scan_text(fullwidth_captcha, "fw.md")
        self.assertTrue(any(h["rule_id"] == "SECRET_TOKEN" and h["transform"] == "nfkc" for h in h1), h1)

        fullwidth_ip = "地址 １０．２０．３０．４０"
        h1b = scan_text(fullwidth_ip, "fw_ip.md")
        self.assertTrue(any(h["rule_id"] == "IP_ADDR" and h["transform"] == "nfkc" for h in h1b), h1b)

        # 2. 相邻行拼接（换行拆断 IP / URL / 赋值）
        split_ip = "服务地址\n10.24.\n1.88\n结束"
        h2 = scan_text(split_ip, "split.md")
        self.assertTrue(any(h["rule_id"] == "IP_ADDR" and h["line"] == 2 and h["transform"] == "line_join" for h in h2), h2)

        split_secret = "配置项\ndb_pass\nword=myRealPass99\n"
        h2b = scan_text(split_secret, "split_s.md")
        self.assertTrue(any(h["rule_id"] == "SECRET_TOKEN" and h["line"] == 2 and h["transform"] == "line_join" for h in h2b), h2b)

        # 3. Base64 解码
        b64_payload = base64.b64encode(b"db_password=RealSecret9988").decode("ascii")
        h3 = scan_text("备注载荷：" + b64_payload, "b64.md")
        self.assertTrue(any(h["rule_id"] == "SECRET_TOKEN" and h["line"] == 1 and h["transform"] == "base64_decode" for h in h3), h3)

        # 4. URL 百分号解码
        url_enc = "https%3A%2F%2Fportal.corp.internal%2Fapi"
        h4 = scan_text("入口：" + url_enc, "uenc.md")
        self.assertTrue(any(h["rule_id"] == "URL" and h["line"] == 1 and h["transform"] == "url_decode" for h in h4), h4)

        # 5. \uXXXX 转义还原
        uesc = r"\u0070\u0061\u0073\u0073\u0077\u006f\u0072\u0064=RealPass123"
        h5 = scan_text(uesc, "uesc.md")
        self.assertTrue(any(h["rule_id"] == "SECRET_TOKEN" and h["line"] == 1 and h["transform"] == "unicode_escape" for h in h5), h5)

    def test_placeholder_exemption_tightened(self):
        # fake- / dummy- / example 开头不得自动豁免
        must_catch = [
            "password=fake-password-123",
            "api_key=dummy-key-999",
            "access_token=example_token_abc",
            "captchaKey=exampleKey01",
            "Authorization: Bearer fake-token-abc",
            "工号: dummy001",
        ]
        for s in must_catch:
            hits = scan_text(s, "tight.md")
            self.assertGreater(len(hits), 0, "占位符收紧后应拦截: %s" % s)

        # 仅显式列出的占位值才豁免
        must_allow = [
            "密码: <SECRET>，账号: <USER>，主机名: LOOPBACK，令牌: <TOKEN>",
            "Authorization: Bearer <TOKEN>",
            "captchaKey=***",
            "db_password=REDACTED",
        ]
        for s in must_allow:
            hits = scan_text(s, "allow_ph.md")
            self.assertEqual(len(hits), 0, "显式占位值不应误报: %s -> %s" % (s, hits))

    def test_clean_texts_zero_false_positives(self):
        clean_samples = [
            "所有服务仅监听 LOOPBACK 端口，不连接外部共享环境。",
            "参考代码位置见 DemoService.java:42 与 DemoMapper.xml:18。",
            "路径占位统一写为 C:\\Users\\<HOME>\\work 与 /home/<HOME>/work。",
            "审批角色：技术负责人，批准号 D-105，状态已通过。",
            "版本锁定：JDK 8、Maven 3.2.5、Surefire 2.12.4、JUnit 4.13.2、SpotBugs 4.10.5、version 1.2.3.4。",
            "日期 2026-12-06 与 2026/12/06，时间 18:50:04，端口 :8080 与 18080。",
            "包名采用全虚构 com.demo.legacytwin.service，文件为 demo_config.json。",
            "git 哈希 2dbb13da5b6a34aee6d89a3f0a670800ef8beff2，短哈希 78a9b87。",
            "sha256: be5a09bacc11965758137944998893ae005a6c79c139ec6f8f5b3279c1e5a669。",
            "请求 UUID 为 550e8400-e29b-41d4-a716-446655440000。",
            "样式颜色 #ff00aa 与 rgb(255, 128, 0)，覆盖率 98.5%，坐标 (1.3521, 103.8198)。",
            "配置项 token_count=12、password_min_length=8、secret_mode=strict。",
            "本轮修改 2 个文件共 18 行，测试 87/87 全部通过。",
            "回归检查 pass: 87/87，bypass: true，compass_mode=north。",
            "本文档说明 token policy 与 password rotation 流程，不含真实凭据。",
            "请参考 HTML 实体 &amp; 与 &lt;tag&gt; 的转义规范。",
        ]
        for idx, s in enumerate(clean_samples):
            hits = scan_text(s, "clean_%d.md" % idx)
            self.assertEqual(len(hits), 0, "误报干净样本 #%d: %s -> %s" % (idx, s, hits))

    def test_relay_pack_refuses_dirty_and_packs_clean_with_card(self):
        with tempfile.TemporaryDirectory() as td:
            outbox = os.path.join(td, "outbox")
            _write(os.path.join(outbox, "summary.md"), "测试通过，仅监听 LOOPBACK。\n")
            _write(os.path.join(outbox, "leak.md"), "异常地址 192.168.10.5\n")
            bundle = os.path.join(td, "bundle.zip")

            rc, out, _ = _run_cli(["relay", "pack", outbox, "-o", bundle])
            self.assertEqual(rc, 1)
            self.assertIn("leak.md:1", out)
            self.assertFalse(os.path.exists(bundle))

            os.remove(os.path.join(outbox, "leak.md"))
            card = os.path.join(td, "card.md")
            rc2, _, err2 = _run_cli(["relay", "pack", outbox, "-o", bundle, "--card-out", card])
            self.assertEqual(rc2, 0, err2)
            self.assertTrue(os.path.isfile(bundle))
            self.assertTrue(os.path.isfile(card))
            with open(card, "r", encoding="utf-8") as _fh:
                self.assertLessEqual(len(_fh.readlines()), 35)

            inbox = os.path.join(td, "inbox")
            rc3, _, err3 = _run_cli(["relay", "unpack", bundle, "-o", inbox])
            self.assertEqual(rc3, 0, err3)
            self.assertTrue(os.path.isfile(os.path.join(inbox, "decision-card.md")))



    def test_rework3_wrapped_variants_both_engines(self):
        wrapped_positives = [
            ("midline_kv", "detail: xxx.pass: MyRealPass99"),
            ("midline_captcha", "detail=captcha_key: cap_998877"),
            ("mixed_case_pass", "Db.PasS=RealPass88"),
            ("mixed_case_captcha", "CapTchA_kEy: CapVal77"),
            ("mixed_case_token", "RefResH_tOkeN=TokVal6655"),
            ("json_escaped_quotes", r'{"msg": "db.pass: \"RealJsonPass99\""}'),
            ("csv_doubled_quotes", '1,"detail: admin_pwd=""CsvPass88""",ok'),
            ("url_encoded_kv", "payload=db.pass%3A%20%22UrlPass77%22"),
            ("unicode_escaped_kv", r"\u0064\u0062\u002e\u0070\u0061\u0073\u0073\u003a\u0020RealUniPass66"),
            ("two_line_staff", "员工编号\nE90231"),
            ("two_line_pass", "db_pass\nword=TwoLinePass55"),
            ("mixed_case_en_name", "owner: oWen exAmpLe"),
        ]
        for tag, txt in wrapped_positives:
            gl_hits = scan_texts_with_gitleaks([(tag + ".md", txt)], require_gitleaks=True)
            self.assertGreater(len(gl_hits), 0, "gitleaks 引擎漏检包裹变形 %s: %s" % (tag, txt))
            py_hits = scan_text(txt, tag + ".md")
            self.assertGreater(len(py_hits), 0, "自写第二道漏检包裹变形 %s: %s" % (tag, txt))

        # 已脱敏占位值（如 <redacted>、***）仍保持不误报
        for ph in ("密码: <redacted>", "token: ***", "db.pass: <SECRET>"):
            self.assertEqual(len(scan_texts_with_gitleaks([("ph.md", ph)], require_gitleaks=True)), 0, ph)
            self.assertEqual(len(scan_text(ph, "ph.md")), 0, ph)

    def test_gitleaks_line_mapping_accuracy(self):
        doc = "\n".join([
            "第一行安全说明，仅监听 LOOPBACK。",
            '第二行 {"msg": "db.pass: \"MappedPass99\""}',
            "第三行安全内容。",
            "第四行普通说明。",
            "员工编号",
            "E90888",
            "第七行结束。",
        ])
        hits = scan_texts_with_gitleaks([("mapped.md", doc)], require_gitleaks=True)
        hit_lines = {h["line"] for h in hits}
        self.assertIn(2, hit_lines, hits)
        self.assertIn(5, hit_lines, hits)
        self.assertNotIn(1, hit_lines, hits)
        self.assertNotIn(7, hit_lines, hits)

    def test_gitleaks_missing_refuses_relay_pack(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            outbox = os.path.join(td, "outbox")
            _write(os.path.join(outbox, "clean.md"), "仅监听 LOOPBACK。\n")
            bundle = os.path.join(td, "bundle.zip")
            with mock.patch("precheck.gitleaks_engine.find_gitleaks_binary", return_value=None):
                rc, _, err = _run_cli(["relay", "pack", outbox, "-o", bundle])
            self.assertEqual(rc, 2)
            self.assertIn("gitleaks", err)
            self.assertFalse(os.path.exists(bundle))


    def test_utf16_le_be_and_gbk_files_scanned_not_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. UTF-16LE with BOM containing secret -> must be caught, NOT skipped
            ob1 = os.path.join(td, "ob_utf16le")
            os.makedirs(ob1, exist_ok=True)
            with open(os.path.join(ob1, "note_le.txt"), "wb") as fh:
                fh.write("密码: Utf16LeSecret99\n".encode("utf-16"))
            rc1, out1, _ = _run_cli(["relay", "pack", ob1, "-o", os.path.join(td, "b1.zip")])
            self.assertEqual(rc1, 1, out1)
            self.assertIn("note_le.txt:1", out1)
            self.assertFalse(os.path.exists(os.path.join(td, "b1.zip")))

            # 2. UTF-16BE with BOM containing IP -> must be caught
            ob2 = os.path.join(td, "ob_utf16be")
            os.makedirs(ob2, exist_ok=True)
            with open(os.path.join(ob2, "note_be.txt"), "wb") as fh:
                fh.write(b"\xfe\xff" + "地址 10.24.1.88\n".encode("utf-16-be"))
            rc2, out2, _ = _run_cli(["relay", "pack", ob2, "-o", os.path.join(td, "b2.zip")])
            self.assertEqual(rc2, 1, out2)
            self.assertIn("note_be.txt:1", out2)

            # 3. GBK-encoded Chinese sensitive text -> must decode via GBK fallback and catch
            ob3 = os.path.join(td, "ob_gbk")
            os.makedirs(ob3, exist_ok=True)
            with open(os.path.join(ob3, "gbk_doc.txt"), "wb") as fh:
                fh.write("真实姓名：张三丰\n".encode("gbk"))
            rc3, out3, _ = _run_cli(["relay", "pack", ob3, "-o", os.path.join(td, "b3.zip")])
            self.assertEqual(rc3, 1, out3)
            self.assertIn("gbk_doc.txt:1", out3)

            # 4. Clean UTF-16LE + clean GBK -> pass and pack
            ob4 = os.path.join(td, "ob_clean_enc")
            os.makedirs(ob4, exist_ok=True)
            with open(os.path.join(ob4, "clean_le.txt"), "wb") as fh:
                fh.write("服务仅监听 LOOPBACK。\n".encode("utf-16"))
            with open(os.path.join(ob4, "clean_gbk.txt"), "wb") as fh:
                fh.write("审批角色：技术负责人，状态通过。\n".encode("gbk"))
            rc4, out4, err4 = _run_cli(["relay", "pack", ob4, "-o", os.path.join(td, "b4.zip")])
            self.assertEqual(rc4, 0, out4 + err4)

    def test_non_allowlisted_nul_binary_refused_and_allowlisted_png_allowed(self):
        with tempfile.TemporaryDirectory() as td:
            ob_bad = os.path.join(td, "ob_bad")
            os.makedirs(ob_bad, exist_ok=True)
            _write(os.path.join(ob_bad, "clean.md"), "仅监听 LOOPBACK。\n")
            with open(os.path.join(ob_bad, "hidden.bin"), "wb") as fh:
                fh.write(b"\x00\x01\x02password=SecretInBin99")
            bundle_bad = os.path.join(td, "bad.zip")
            rc, _, err = _run_cli(["relay", "pack", ob_bad, "-o", bundle_bad])
            self.assertEqual(rc, 2)
            self.assertIn("hidden.bin", err)
            self.assertFalse(os.path.exists(bundle_bad))

            # 显式白名单二进制（.png）允许通过
            ob_ok = os.path.join(td, "ob_ok")
            os.makedirs(ob_ok, exist_ok=True)
            _write(os.path.join(ob_ok, "clean.md"), "仅监听 LOOPBACK。\n")
            with open(os.path.join(ob_ok, "logo.png"), "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            bundle_ok = os.path.join(td, "ok.zip")
            rc2, _, err2 = _run_cli(["relay", "pack", ob_ok, "-o", bundle_ok])
            self.assertEqual(rc2, 0, err2)
            self.assertTrue(os.path.isfile(bundle_ok))

    def test_gitleaks_inline_allow_comment_cannot_bypass(self):
        txt = "password=BypassAttempt99 # gitleaks:allow\n"
        gl_hits = scan_texts_with_gitleaks([("bypass.md", txt)], require_gitleaks=True)
        self.assertGreater(len(gl_hits), 0, "gitleaks:allow 行内注释不得绕过扫描")

        with tempfile.TemporaryDirectory() as td:
            ob = os.path.join(td, "ob")
            _write(os.path.join(ob, "bypass.md"), txt)
            bundle = os.path.join(td, "b.zip")
            rc, out, _ = _run_cli(["relay", "pack", ob, "-o", bundle])
            self.assertEqual(rc, 1, out)
            self.assertFalse(os.path.exists(bundle))

    def test_gitleaks_fail_closed_error_paths_and_explicit_bin_no_fallback(self):
        import subprocess
        from unittest import mock
        from precheck.errors import PrecheckError
        from precheck.gitleaks_engine import find_gitleaks_binary

        # 1. 显式传入无效 --gitleaks-bin 直接报错，绝不回退 PATH/~/.local/bin
        with self.assertRaises(PrecheckError):
            find_gitleaks_binary("/nonexistent/path/to/gitleaks-invalid")

        # 2. 版本不匹配 -> 拒绝
        ver_mismatch = subprocess.CompletedProcess(["gitleaks", "version"], 0, stdout="8.29.0\n", stderr="")
        with mock.patch("precheck.gitleaks_engine.subprocess.run", return_value=ver_mismatch):
            with self.assertRaises(PrecheckError):
                scan_texts_with_gitleaks([("a.md", "hello")], require_gitleaks=True)

        # 3. 退出码 1 但 stdout 为空 / 空列表 -> 拒绝
        ver_ok = subprocess.CompletedProcess(["gitleaks", "version"], 0, stdout="8.30.1\n", stderr="")
        for bad_proc in (
            subprocess.CompletedProcess(["gitleaks"], 1, stdout="", stderr=""),
            subprocess.CompletedProcess(["gitleaks"], 1, stdout="[]", stderr=""),
            subprocess.CompletedProcess(["gitleaks"], 0, stdout="null", stderr=""),
            subprocess.CompletedProcess(["gitleaks"], 0, stdout="{}", stderr=""),
            subprocess.CompletedProcess(["gitleaks"], 0, stdout="", stderr=""),
            subprocess.CompletedProcess(["gitleaks"], 0, stdout="not-json", stderr=""),
            subprocess.CompletedProcess(["gitleaks"], 0, stdout='[{"RuleID":"x"}]', stderr=""),
            subprocess.CompletedProcess(["gitleaks"], 2, stdout="", stderr="config error"),
        ):
            with mock.patch("precheck.gitleaks_engine.subprocess.run", side_effect=[ver_ok, bad_proc]):
                with self.assertRaises(PrecheckError, msg="未拦截异常返回: %r" % (bad_proc,)):
                    scan_texts_with_gitleaks([("a.md", "hello")], require_gitleaks=True)

        # 4. 超时 -> 拒绝
        with mock.patch(
            "precheck.gitleaks_engine.subprocess.run",
            side_effect=[ver_ok, subprocess.TimeoutExpired(["gitleaks"], 120)],
        ):
            with self.assertRaises(PrecheckError):
                scan_texts_with_gitleaks([("a.md", "hello")], require_gitleaks=True)

    def test_global_allowlist_anchored_and_code_names_exempt_and_line_join_dedup(self):
        # 全局 allowlist 锚定后，包含 REDACTED 子串的真实密码仍必须命中
        hits_sub = scan_texts_with_gitleaks([("sub.md", "password=MyRealPass_REDACTED")], require_gitleaks=True)
        self.assertGreater(len(hits_sub), 0, "未锚定全局白名单导致含 REDACTED 子串的密钥被放行")

        # 常见代码前缀如 logger.info / self.dev 不应被 hostname 规则误报
        hits_code = scan_texts_with_gitleaks(
            [("code.md", "调用 logger.info 输出日志，设置 self.dev = true。")],
            require_gitleaks=True,
        )
        self.assertEqual(len(hits_code), 0, "代码名被误报: %s" % hits_code)

        # line_join 同位置去重：第 1 行已单行命中时，不因第 1+2 行拼接重复报 2 次同规则
        doc = "password=LineOneSecret99\n普通第二行内容\n"
        gl_hits = scan_texts_with_gitleaks([("dedup.md", doc)], require_gitleaks=True)
        rule_lines = [(h["rule_id"], h["line"]) for h in gl_hits]
        self.assertEqual(len(rule_lines), len(set(rule_lines)), gl_hits)

    def test_relay_pack_no_overwrite_custom_override_sha256_and_unpack_security(self):
        import json
        import zipfile
        from precheck.errors import PrecheckError
        from precheck.relay import run_relay_unpack

        with tempfile.TemporaryDirectory() as td:
            outbox = os.path.join(td, "outbox")
            _write(os.path.join(outbox, "clean.md"), "仅监听 LOOPBACK。\n")
            bundle = os.path.join(td, "bundle.zip")

            # 1. 自定义 rules 醒目提示并输出 SHA-256
            custom_rules = os.path.join(td, "custom_rules.json")
            with open("precheck/rules/default_redline_rules.json", "r", encoding="utf-8") as src_fh:
                _write(custom_rules, src_fh.read())
            rc, out, err = _run_cli(["relay", "pack", outbox, "-o", bundle, "--rules", custom_rules, "--json"])
            self.assertEqual(rc, 0, out + err)
            payload = json.loads(out)
            self.assertEqual(len(payload["custom_overrides"]), 1)
            self.assertEqual(payload["custom_overrides"][0]["kind"], "rules")
            self.assertEqual(len(payload["custom_overrides"][0]["sha256"]), 64)

            # 2. 拒绝覆盖已有输出 zip（退出码 2）
            orig_size = os.path.getsize(bundle)
            rc_ov, _, err_ov = _run_cli(["relay", "pack", outbox, "-o", bundle])
            self.assertEqual(rc_ov, 2)
            self.assertIn("已存在", err_ov)
            self.assertEqual(os.path.getsize(bundle), orig_size)

            # 3. relay unpack 脏压缩包 -> 退出码 1
            dirty_zip = os.path.join(td, "dirty.zip")
            with zipfile.ZipFile(dirty_zip, "w") as zf:
                zf.writestr("leak.md", "地址 10.24.1.88\n")
            rc_dirty, out_dirty, _ = _run_cli(["relay", "unpack", dirty_zip, "-o", os.path.join(td, "inbox_dirty")])
            self.assertEqual(rc_dirty, 1, out_dirty)
            self.assertIn("leak.md:1", out_dirty)

            # 4. relay unpack 符号链接成员 -> 退出码 2
            sym_zip = os.path.join(td, "sym.zip")
            with zipfile.ZipFile(sym_zip, "w") as zf:
                zi = zipfile.ZipInfo("link.txt")
                zi.external_attr = (0o120777 << 16)
                zf.writestr(zi, "/etc/passwd")
            rc_sym, _, err_sym = _run_cli(["relay", "unpack", sym_zip, "-o", os.path.join(td, "inbox_sym")])
            self.assertEqual(rc_sym, 2)
            self.assertIn("符号链接", err_sym)

            # 5. relay unpack 超过文件数或大小上限 -> 抛错拒绝
            big_zip = os.path.join(td, "big.zip")
            with zipfile.ZipFile(big_zip, "w") as zf:
                zf.writestr("a.txt", "x" * 2048)
            with self.assertRaises(PrecheckError):
                run_relay_unpack(big_zip, os.path.join(td, "inbox_big"), None, False, lambda _s: None, max_bytes=1024)
            with self.assertRaises(PrecheckError):
                run_relay_unpack(big_zip, os.path.join(td, "inbox_cnt"), None, False, lambda _s: None, max_files=0)

    def test_m1_binary_magic_required_and_strings_scanned(self):
        with tempfile.TemporaryDirectory() as td:
            # 1) 伪装后缀（.png/.PNG/.woff 存含密码文本，带或不带 NUL）一律拒绝
            for fname, payload in (
                ("fake_nul.png", b"\x00password=FakePngPass99\n"),
                ("fake_upper.PNG", b"password=FakeUpperPng99\n"),
                ("fake_font.woff", b"\x00db_pass=FakeWoffPass88\n"),
                ("fake_ttf.ttf", b"not-a-ttf-header\x00secret=BadTtf77\n"),
            ):
                ob = os.path.join(td, "ob_" + fname.replace(".", "_"))
                os.makedirs(ob, exist_ok=True)
                with open(os.path.join(ob, fname), "wb") as fh:
                    fh.write(payload)
                rc, _, err = _run_cli(["relay", "pack", ob, "-o", os.path.join(td, fname + ".zip")])
                self.assertEqual(rc, 2, "假魔数二进制未拒绝: %s -> %s" % (fname, err))
                self.assertIn(fname, err)

            # 2) 真魔数 PNG 里夹带可打印 ASCII 密码（>=6 字符）必须经 strings 复扫拦住
            ob_embed = os.path.join(td, "ob_embed")
            os.makedirs(ob_embed, exist_ok=True)
            with open(os.path.join(ob_embed, "secret.png"), "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00password=HiddenPngSecret99\x00")
            rc_e, out_e, err_e = _run_cli(["relay", "pack", ob_embed, "-o", os.path.join(td, "embed.zip")])
            self.assertEqual(rc_e, 1, "真魔数 PNG 内嵌密码未被 strings 复扫拦住: %s %s" % (out_e, err_e))

            # 3) 干净真魔数图片/字体全部放行
            ob_clean = os.path.join(td, "ob_clean")
            os.makedirs(ob_clean, exist_ok=True)
            _write(os.path.join(ob_clean, "clean.md"), "仅监听 LOOPBACK。\n")
            for fname, hdr in (
                ("ok.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"),
                ("ok.jpg", b"\xff\xd8\xff\xe0\x00\x10JFIF\x00"),
                ("ok.gif", b"GIF89a\x01\x00\x01\x00\x00"),
                ("ok.bmp", b"BM\x00\x00\x00\x00"),
                ("ok.webp", b"RIFF\x10\x00\x00\x00WEBP\x00"),
                ("ok.woff", b"wOFF\x00\x01\x00\x00"),
                ("ok.woff2", b"wOF2\x00\x01\x00\x00"),
                ("ok.ttf", b"\x00\x01\x00\x00\x00\x0c"),
                ("ok.otf", b"OTTO\x00\x0c\x00\x00"),
            ):
                with open(os.path.join(ob_clean, fname), "wb") as fh:
                    fh.write(hdr)
            rc_c, out_c, err_c = _run_cli(["relay", "pack", ob_clean, "-o", os.path.join(td, "clean.zip")])
            self.assertEqual(rc_c, 0, "合法魔数静态资源被误拦: %s %s" % (out_c, err_c))

    def test_m2_mixed_utf8_and_gbk_encoding_both_scanned(self):
        from precheck.sanitize import scan_directory
        with tempfile.TemporaryDirectory() as td:
            ob = os.path.join(td, "ob_mixed")
            os.makedirs(ob, exist_ok=True)
            # UTF-8 中文敏感标签（密码=、账号=、负责人：）中夹入一对 GBK 字节，强制触发混编码多路扫描
            mixed_bytes = (
                "密码=MixedSecret99\n".encode("utf-8")
                + "测试".encode("gbk")
                + b"\n"
                + "账号=emp_mixed01\n".encode("utf-8")
                + "负责人：张伟\n".encode("utf-8")
                + "工号=GbkUser88\n".encode("gbk")
            )
            with open(os.path.join(ob, "mixed.txt"), "wb") as fh:
                fh.write(mixed_bytes)

            # 自写引擎 + gitleaks 均必须检出中文标签
            _, hits_self = scan_directory(ob, require_gitleaks=False)
            self_lines = {h["line"] for h in hits_self}
            self.assertTrue({1, 3, 4, 5}.issubset(self_lines), "混编码自写引擎漏检行: %r" % (hits_self,))

            _, hits_both = scan_directory(ob, require_gitleaks=True)
            gl_rules = [h["rule_id"] for h in hits_both if h["rule_id"].startswith("GITLEAKS:")]
            self.assertGreater(len(gl_rules), 0, "混编码 gitleaks 未命中: %r" % (hits_both,))

            rc, out, err = _run_cli(["relay", "pack", ob, "-o", os.path.join(td, "mixed.zip")])
            self.assertEqual(rc, 1, "混编码文件未被 relay pack 拒绝: %s %s" % (out, err))

    def test_m4_two_segment_code_prefix_only_blocks_three_segment_domains(self):
        # 7 个三段及以上内网域名：自写引擎与 gitleaks 都必须拦截
        bad_domains = [
            "sys.core-bank.corp",
            "os.prod.corp.internal",
            "json.prod.corp",
            "java.core.corp",
            "io.corebank.com",
            "log.prod-ops.corp",
            "self.prod.corp",
        ]
        for dom in bad_domains:
            line = "目标节点为 %s 请核对。" % dom
            hits_self = scan_text(line, "m4.md")
            self.assertTrue(
                any(h["rule_id"] == "HOSTNAME" for h in hits_self),
                "M4 自写引擎漏拦三段域名 %s: %r" % (dom, hits_self),
            )
            hits_gl = scan_texts_with_gitleaks([("m4.md", line)], require_gitleaks=True)
            self.assertTrue(
                any("precheck-internal-hostname" in h["rule_id"] for h in hits_gl),
                "M4 gitleaks 漏拦三段域名 %s: %r" % (dom, hits_gl),
            )

        # 两段式代码引用（前缀 + 恰好一个标签）保持 0 误拦
        ok_code_refs = "使用 logger.info、self.dev、java.io 与 java.net 输出日志。\n"
        self.assertEqual(scan_text(ok_code_refs, "ok.md"), [])
        self.assertEqual(scan_texts_with_gitleaks([("ok.md", ok_code_refs)], require_gitleaks=True), [])

    def test_mqyvrrm6_gitleaks_and_override_warning_gaps(self):
        import subprocess
        from unittest import mock
        from precheck.errors import PrecheckError
        from precheck.gitleaks_engine import GITLEAKS_VERSION, file_sha256, verify_gitleaks_version

        # 缺口 1：去掉 gitleaks 版本校验 -> 伪造 version=8.29.0、stdin=[] 时仍必须拒绝
        def _fake_wrong_ver(cmd, **kwargs):
            if len(cmd) > 1 and cmd[1] == "version":
                return subprocess.CompletedProcess(cmd, 0, stdout="8.29.0\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="[]\n", stderr="")

        with mock.patch("precheck.gitleaks_engine.subprocess.run", side_effect=_fake_wrong_ver):
            with self.assertRaises(PrecheckError):
                scan_texts_with_gitleaks([("a.md", "hello")], require_gitleaks=True)

        # 缺口 2：版本比较恒通过 -> 直接测 verify_gitleaks_version 拒绝不匹配版本、放行匹配版本
        with mock.patch(
            "precheck.gitleaks_engine.subprocess.run",
            return_value=subprocess.CompletedProcess(["gitleaks", "version"], 0, stdout="9.9.9\n", stderr=""),
        ):
            with self.assertRaises(PrecheckError):
                verify_gitleaks_version("gitleaks", expected_version=GITLEAKS_VERSION)
        with mock.patch(
            "precheck.gitleaks_engine.subprocess.run",
            return_value=subprocess.CompletedProcess(["gitleaks", "version"], 0, stdout="v%s\n" % GITLEAKS_VERSION, stderr=""),
        ):
            self.assertEqual(verify_gitleaks_version("gitleaks", expected_version=GITLEAKS_VERSION), GITLEAKS_VERSION)

        # 缺口 3：退出码 >= 2 但 stdout 是合法 JSON 列表 -> 仍必须拒绝
        ver_ok = subprocess.CompletedProcess(["gitleaks", "version"], 0, stdout="%s\n" % GITLEAKS_VERSION, stderr="")
        for rc2_stdout in ("[]", '[{"RuleID":"x","StartLine":1,"Description":"x"}]'):
            bad_rc2 = subprocess.CompletedProcess(["gitleaks"], 2, stdout=rc2_stdout, stderr="")
            with mock.patch("precheck.gitleaks_engine.subprocess.run", side_effect=[ver_ok, bad_rc2]):
                with self.assertRaises(PrecheckError):
                    scan_texts_with_gitleaks([("a.md", "hello")], require_gitleaks=True)

        # 缺口 4：命中项不是对象（如字符串/整数列表）-> 必须按 fail-closed 拒绝
        non_obj = subprocess.CompletedProcess(["gitleaks"], 1, stdout='["not-a-dict"]', stderr="")
        with mock.patch("precheck.gitleaks_engine.subprocess.run", side_effect=[ver_ok, non_obj]):
            with self.assertRaises(PrecheckError):
                scan_texts_with_gitleaks([("a.md", "hello")], require_gitleaks=True)

        # 缺口 5：去掉 --redact -> 断言实际传给 gitleaks stdin 的命令包含 --redact=100
        seen_cmds = []

        def _capture_cmd(cmd, **kwargs):
            seen_cmds.append(list(cmd))
            if len(cmd) > 1 and cmd[1] == "version":
                return ver_ok
            return subprocess.CompletedProcess(cmd, 0, stdout="[]\n", stderr="")

        with mock.patch("precheck.gitleaks_engine.subprocess.run", side_effect=_capture_cmd):
            scan_texts_with_gitleaks([("a.md", "hello")], require_gitleaks=True)
        stdin_cmds = [c for c in seen_cmds if len(c) > 1 and c[1] == "stdin"]
        self.assertEqual(len(stdin_cmds), 1)
        self.assertTrue(
            any(arg.startswith("--redact") for arg in stdin_cmds[0]),
            "gitleaks stdin 缺少 --redact 参数: %r" % (stdin_cmds[0],),
        )

        # 缺口 6：非默认配置提示行（文本输出必须包含 [注意] 使用了非默认 rules 及 SHA-256）
        with tempfile.TemporaryDirectory() as td:
            ob = os.path.join(td, "ob")
            os.makedirs(ob, exist_ok=True)
            _write(os.path.join(ob, "clean.md"), "仅监听 LOOPBACK。\n")
            custom_rules = os.path.join(td, "custom_rules.json")
            with open("precheck/rules/default_redline_rules.json", "r", encoding="utf-8") as src_fh:
                _write(custom_rules, src_fh.read())
            expected_sha = file_sha256(custom_rules)
            rc, out, err = _run_cli(["relay", "pack", ob, "-o", os.path.join(td, "b.zip"), "--rules", custom_rules])
            self.assertEqual(rc, 0, out + err)
            self.assertIn("[注意] 使用了非默认 rules：", out)
            self.assertIn(expected_sha, out)

if __name__ == "__main__":
    unittest.main()
