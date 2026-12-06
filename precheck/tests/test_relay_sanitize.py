"""relay pack/unpack 与 sanitize 脱敏扫描测试（含高召回与低误报验证）。"""

import io
import json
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
            "password=MyStr0ngPass!99",
            "验证码密钥: cap_sec_99887766",
            "令牌: github_pat_11ABCDEFGH012345678901234567890",
            "token: ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456",
            "真实姓名: 张三丰",
            "联系电话 13800138000",
            "路径 C:\\Users\\zhangsan\\project\\demo",
            "路径 /home/lisi/work/repo",
            "```java\npublic class Demo {}\n```",
        ]
        for idx, s in enumerate(samples):
            hits = scan_text(s, "sample_%d.md" % idx)
            self.assertGreater(len(hits), 0, "漏检样本 #%d: %s" % (idx, s))

    def test_clean_texts_zero_false_positives(self):
        clean_samples = [
            "所有服务仅监听 LOOPBACK 端口，不连接外部共享环境。",
            "参考代码位置见 DemoService.java:42 与 DemoMapper.xml:18。",
            "路径占位统一写为 C:\\Users\\<HOME>\\work 与 /home/<HOME>/work。",
            "审批角色：技术负责人，批准号 D-105，状态已通过。",
            "版本锁定：JDK 8、Maven 3.2.5、Surefire 2.12.4、JUnit 4.13.2、SpotBugs 4.10.5。",
            "包名采用全虚构 com.demo.legacytwin.service，文件为 demo_config.json。",
            "密码: <SECRET>，账号: <USER>，主机名: LOOPBACK。",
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

            # 清理敏感文件后打包并解包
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
