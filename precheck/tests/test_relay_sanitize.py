"""relay pack/unpack 与 sanitize 脱敏扫描测试（覆盖多通道还原、扩展类别、收紧豁免与零误报）。"""

import base64
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from precheck.cli import main as cli_main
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


if __name__ == "__main__":
    unittest.main()
