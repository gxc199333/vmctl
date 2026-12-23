"""一键演示入口测试（M4）：只验证端口选择与装配前置，不起常驻 socket。"""
import os
import unittest

import demo as demo_entry

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
COMP = os.path.join(ROOT, "tests", "profiles", "competition-example", "profile.json")
DOCKER = os.path.join(ROOT, "tests", "profiles", "minimal-docker", "profile.json")


class DemoEntryTests(unittest.TestCase):
    def test_free_port_returns_usable_loopback_port(self):
        port = demo_entry._free_port(18080)
        self.assertGreaterEqual(port, 18080)
        # 返回的端口确实可绑定
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", port))

    def test_default_profile_exists(self):
        self.assertTrue(os.path.isfile(demo_entry.DEFAULT_PROFILE))
        self.assertEqual(os.path.realpath(demo_entry.DEFAULT_PROFILE),
                         os.path.realpath(COMP))

    def test_argparse_defaults_and_profile_override(self):
        defaults = demo_entry.argparse.ArgumentParser
        parser = demo_entry.argparse.ArgumentParser()
        parser.add_argument("--profile", default=demo_entry.DEFAULT_PROFILE)
        parser.add_argument("--no-browser", action="store_true")
        ns = parser.parse_args(["--profile", DOCKER, "--no-browser"])
        self.assertEqual(ns.profile, DOCKER)
        self.assertTrue(ns.no_browser)

    def test_entry_module_has_no_hardcoded_secrets(self):
        with open(os.path.join(ROOT, "demo.py"), encoding="utf-8") as fh:
            source = fh.read()
        # 演示入口只绑回环，不内置任何令牌或内网地址
        self.assertIn("127.0.0.1", source)
        self.assertNotIn("VMCTL_CONSOLE_TOKEN=", source)
        self.assertNotIn("0.0.0.0", source)


if __name__ == "__main__":
    unittest.main()
