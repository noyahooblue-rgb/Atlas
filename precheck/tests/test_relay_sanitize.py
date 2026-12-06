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
            "myApiKey: key_abc12345",
            "captchaKey=cap_882211",
            "CAPTCHA_KEY: cap_upper_77",
            "\"captchaKey\": \"ck_json_55\"",
            "<captchaKey>ck_xml_66</captchaKey>",
            "Authorization: Bearer abc12345",
            "Authorization: Basic dXNlcjpwYXNz",
            "验证码密钥: cap_sec_99887766",
            "令牌: github_pat_11ABCDEFGH012345678901234567890",
            "token: ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456",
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
            "前缀密钥sk-1234567890abcdefghij已失效",
            "旧令牌ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456需吊销",
            "凭证github_pat_11ABCDEFGH012345678901234567890在此",
            "云密钥AKIAIOSFODNN7EXAMPLE泄漏",
            "机器人xoxb-1234567890-1234567890-abcdef123456",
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

if __name__ == "__main__":
    unittest.main()
