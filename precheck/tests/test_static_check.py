"""test-static-check 单元测试：检出 Runtime.exec / ProcessBuilder / Socket / Java 8 URL/HttpURLConnection / 越界写文件，忽略注释。"""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from precheck.cli import main as cli_main


def _run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli_main(argv)
    return rc, out.getvalue(), err.getvalue()


def _write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)


class TestStaticCheckTests(unittest.TestCase):
    def test_detects_all_four_forbidden_patterns(self):
        with tempfile.TemporaryDirectory() as td:
            bad = os.path.join(td, "BadTest.java")
            _write(bad, "\n".join([
                "public class BadTest {",
                "  void t1() throws Exception { Runtime.getRuntime().exec(\"calc\"); }",
                "  void t2() { new ProcessBuilder(\"cmd\", \"/c\", \"dir\"); }",
                "  void t3() throws Exception { new java.net.Socket(\"LOOPBACK\", 8080); }",
                "  void t4() throws Exception { java.nio.file.Files.write(java.nio.file.Paths.get(\"../../etc/x\"), new byte[0]); }",
                "}",
            ]))
            rc, out, _ = _run_cli(["test-static-check", td, "--json"])
            self.assertEqual(rc, 1)
            data = json.loads(out)
            rules = {h["rule_id"] for h in data["hits"]}
            self.assertEqual(rules, {
                "TEST_RUNTIME_EXEC",
                "TEST_PROCESS_BUILDER",
                "TEST_NETWORK_SOCKET",
                "TEST_OUTSIDE_WRITE",
            })

    def test_detects_java8_url_and_urlconnection_patterns(self):
        with tempfile.TemporaryDirectory() as td:
            bad_url = os.path.join(td, "BadUrlTest.java")
            _write(bad_url, "\n".join([
                "import java.net.HttpURLConnection;",
                "import java.net.URL;",
                "import java.net.URLConnection;",
                "public class BadUrlTest {",
                "  void a() throws Exception { new URL(\"http://LOOPBACK:8080/x\").openStream(); }",
                "  void b() throws Exception { URLConnection c = new URL(\"http://LOOPBACK:8080/y\").openConnection(); }",
                "  void c(HttpURLConnection conn) { conn.disconnect(); }",
                "}",
            ]))
            rc, out, _ = _run_cli(["test-static-check", td, "--json"])
            self.assertEqual(rc, 1)
            data = json.loads(out)
            hits = [h for h in data["hits"] if h["rule_id"] == "TEST_NETWORK_SOCKET"]
            hit_lines = {h["line"] for h in hits}
            self.assertTrue({5, 6, 7}.issubset(hit_lines), data)

    def test_clean_test_and_comments_pass(self):
        with tempfile.TemporaryDirectory() as td:
            good = os.path.join(td, "GoodTest.java")
            _write(good, "\n".join([
                "// 注意：禁止使用 Runtime.getRuntime().exec 或 ProcessBuilder 或 new Socket()",
                "// 同样禁止 new URL(...).openStream() 与 HttpURLConnection / URLConnection",
                "/* Files.write(\"/etc/passwd\") 仅作文档说明 */",
                "public class GoodTest {",
                "  void testAdd() { int a = 1 + 1; assert a == 2; }",
                "}",
            ]))
            rc, out, _ = _run_cli(["test-static-check", td, "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["hit_count"], 0)



    def test_detects_java8_inetaddress_dns_resolution(self):
        with tempfile.TemporaryDirectory() as td:
            bad = os.path.join(td, "DnsTest.java")
            _write(bad, "\n".join([
                "import java.net.InetAddress;",
                "public class DnsTest {",
                "  void t1() throws Exception { InetAddress.getByName(\"demo.internal\"); }",
                "  void t2() throws Exception { InetAddress.getAllByName(\"demo.internal\"); }",
                "  void t3() throws Exception { InetAddress.getLocalHost(); }",
                "  void t4(InetAddress a) throws Exception { a.isReachable(1000); }",
                "  void t5() { new java.net.InetSocketAddress(\"demo.internal\", 8080); }",
                "  void t6() { java.net.InetSocketAddress.createUnresolved(\"demo.internal\", 8080); }",
                "  void t7() throws Exception { new java.net.MulticastSocket(); }",
                "}",
            ]))
            rc, out, _ = _run_cli(["test-static-check", td, "--json"])
            self.assertEqual(rc, 1)
            data = json.loads(out)
            hit_lines = {h["line"] for h in data["hits"]}
            self.assertTrue({3, 4, 5, 6, 7, 8, 9}.issubset(hit_lines), data["hits"])

if __name__ == "__main__":
    unittest.main()
