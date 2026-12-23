"""参数渲染、SSH 通道、provider 动作与日志处理规则边界测试。"""
import os
import sys
import unittest

from vmctl.log_processors import identity, resolve_processors
from vmctl.model import (ActionSpec, LogSourceSpec, ProfileError, Resource,
                         ResourceKind)
from vmctl.providers.base import (BaseProvider, CapabilityNotSupported,
                                  ProviderError)
from vmctl.providers.docker import DockerProvider
from vmctl.transports import SshTransport, default_executor, render_args


def make_container():
    return Resource(
        id="web", kind=ResourceKind.CONTAINER, provider="docker-host",
        groups=["app"], extra={"ip": "192.0.2.50", "container": "demo-web"})


class RenderTests(unittest.TestCase):
    def test_render_uses_resource_fields(self):
        self.assertEqual(
            render_args(["docker", "restart", "{{container}}"], make_container()),
            ["docker", "restart", "demo-web"])

    def test_unknown_field_fails_closed(self):
        with self.assertRaises(ProfileError):
            render_args(["echo", "{{injected}}"], make_container())

    def test_no_arbitrary_expression_eval(self):
        # 非占位符文本原样保留，不做 shell/模板求值。
        self.assertEqual(render_args(["echo", "$(whoami)"], make_container()),
                         ["echo", "$(whoami)"])

    def test_builtin_fields_renderable(self):
        self.assertEqual(render_args(["{{id}}"], make_container()), ["web"])

    def test_render_params_template_vars(self):
        # {{params.xxx}} 从运行期参数字典取值
        self.assertEqual(
            render_args(
                ["docker", "restart", "-t", "{{params.timeout}}"],
                make_container(), params={"timeout": "30"}),
            ["docker", "restart", "-t", "30"])

    def test_render_missing_param_fails_closed(self):
        # 缺失参数：fail-close 抛 ProfileError，消息含"缺少运行期参数"
        with self.assertRaises(ProfileError) as ctx:
            render_args(["echo", "{{params.version}}"], make_container(),
                        params={"other": "x"})
        self.assertIn("缺少运行期参数", str(ctx.exception))

    def test_render_empty_param_fails_closed(self):
        # 空串参数同样 fail-close，绝不渲染成空串下发
        with self.assertRaises(ProfileError):
            render_args(["echo", "{{params.version}}"], make_container(),
                        params={"version": ""})

    def test_render_dotted_param_name(self):
        # 占位符正则允许点号：params 后的多级名整体作为 key 查找
        with self.assertRaises(ProfileError):
            render_args(["echo", "{{params.app.version}}"],
                        make_container(), params={})
        rendered = render_args(
            ["echo", "{{params.app.version}}"], make_container(),
            params={"app.version": "v9"})
        self.assertEqual(rendered, ["echo", "v9"])

    def test_rendered_args_are_argv_without_shell_injection(self):
        # 恶意值只作为 argv 元素原样存在，不产生 shell 拼接/命令替换
        malicious = "x; rm -rf / && $(reboot)"
        argv = render_args(
            ["docker", "restart", "{{params.tag}}"],
            make_container(), params={"tag": malicious})
        self.assertEqual(argv, ["docker", "restart", malicious])
        # 没有任何元素被拆词，注入片段仍锁在单个参数内
        self.assertEqual(len(argv), 3)
        self.assertNotIn("&&", argv[0])


class TransportTests(unittest.TestCase):
    def test_ssh_builds_argv(self):
        t = SshTransport(user="root", key="/k/id_ed25519")
        action = ActionSpec(
            name="check", label="自检", kinds=[ResourceKind.VM],
            script="scripts/deploy.sh",
            remote_dir="/opt/demo", args=["check"])
        vm = Resource(id="l1", kind=ResourceKind.VM, provider="kvm",
                      extra={"ip": "192.0.2.11"})
        req = t.build(action, vm)
        self.assertEqual(req.argv[0], "ssh")
        self.assertIn("-i", req.argv)
        self.assertTrue(req.argv[-1].startswith("cd /opt/demo && bash"))
        self.assertIn("check", req.argv[-1])

    def test_docker_provider_rejects_non_docker_prefix(self):
        bad = ActionSpec(name="x", label="x",
                         kinds=[ResourceKind.CONTAINER],
                         args=["rm", "-rf", "/"])
        with self.assertRaises(ProviderError):
            DockerProvider("docker-host", {"host": "{{ip}}"}).run_action(
                make_container(), bad, lambda argv, env: (0, "", ""))

    def test_docker_provider_renders_container(self):
        action = ActionSpec(
            name="restart", label="重启",
            kinds=[ResourceKind.CONTAINER],
            args=["docker", "restart", "{{container}}"])
        captured = {}

        def fake_exec(argv, env):
            captured["argv"] = argv
            return 0, "ok"

        DockerProvider("docker-host", {"host": "{{ip}}"}).run_action(
            make_container(), action, fake_exec)
        self.assertIn("docker restart demo-web", captured["argv"][-1])

    def test_docker_provider_run_accepts_params(self):
        action = ActionSpec(
            name="restart", label="重启",
            kinds=[ResourceKind.CONTAINER],
            args=["docker", "restart", "-t",
                  "{{params.timeout}}", "{{container}}"])
        provider = DockerProvider("docker-host", {"host": "{{ip}}"})
        captured = {}

        def fake_exec(argv, env):
            captured["argv"] = argv
            return 0, "ok"

        rc, out = provider.run_action(action=action, resource=make_container(),
                                      executor=fake_exec,
                                      params={"timeout": "10"})
        self.assertEqual((rc, out), (0, "ok"))
        self.assertIn("docker restart -t 10 demo-web",
                      captured["argv"][-1])

    def test_ssh_build_accepts_params(self):
        action = ActionSpec(
            name="deploy", label="下发", kinds=[ResourceKind.NODE],
            args=["deploy", "--version", "{{params.version}}"])
        node = Resource(id="n1", kind=ResourceKind.NODE, provider="ssh-1",
                        extra={"ip": "192.0.2.50"})
        req = SshTransport().build(action, node,
                                   params={"version": "2026.1"})
        self.assertIn("2026.1", req.argv[-1])
        self.assertNotIn("{{params.version}}", req.argv[-1])

    def test_run_with_injected_executor(self):
        captured = {}

        def fake_exec(argv, env):
            captured["argv"] = argv
            return 0, "ok"

        provider = DockerProvider(
            "docker-host", {"host": "{{ip}}", "user": "root"})
        action = ActionSpec(
            name="restart", label="重启",
            kinds=[ResourceKind.CONTAINER],
            args=["docker", "restart", "{{container}}"])
        rc, out = provider.run_action(make_container(), action, fake_exec)
        self.assertEqual((rc, out), (0, "ok"))
        self.assertIn("demo-web", captured["argv"][-1])

    def test_base_provider_does_not_run_actions(self):
        provider = BaseProvider("p", {})
        vm_action = ActionSpec(
            name="check", label="自检", kinds=[ResourceKind.VM],
            args=["check"])
        vm = Resource(id="vm-1", kind=ResourceKind.VM, provider="p")
        with self.assertRaises(CapabilityNotSupported):
            provider.run_action(vm, vm_action,
                                lambda a, e: (0, ""))


class LogProcessorTests(unittest.TestCase):
    def setUp(self):
        self.provider = BaseProvider("p", {"user": "root"})

    def test_empty_chain_is_identity(self):
        self.assertIs(resolve_processors([]), identity)
        src = LogSourceSpec(key="a", label="a", backend="file",
                            target="/var/log/a", processors=[])
        lines = ["raw1", "raw2"]
        self.assertEqual(
            self.provider.read_log_source(make_container(), src, lines), lines)

    def test_declared_processor_only_rewrites_that_source(self):
        src = LogSourceSpec(
            key="web", label="web", backend="docker", target="demo-web",
            processors=[{"type": "drop_lines_containing", "text": "[AUDIT]"}])
        raw = ["normal", "[AUDIT] secret", "another"]
        self.assertEqual(
            self.provider.read_log_source(make_container(), src, raw),
            ["normal", "another"])

    def test_unknown_processor_raises(self):
        with self.assertRaises(ProfileError):
            resolve_processors([{"type": "nope"}])

    def test_xhh_decode(self):
        src = LogSourceSpec(
            key="a", label="a", backend="file", target="f",
            processors=[{"type": "decode_hex_escapes"}])
        self.assertEqual(
            self.provider.read_log_source(make_container(), src,
                                          ["user\\x3droot"]),
            ["user=root"])

    def test_log_command_fixed_by_backend_and_rendered(self):
        src = LogSourceSpec(key="web", label="web", backend="docker",
                            target="{{container}}", tail_lines=50)
        argv = self.provider.build_log_command(make_container(), src)
        self.assertEqual(argv[0], "ssh")
        self.assertIn("docker logs --tail 50 demo-web", argv[-1])

    def test_log_command_unknown_backend(self):
        src = LogSourceSpec(key="x", label="x", backend="journald", target="x")
        with self.assertRaises(CapabilityNotSupported):
            self.provider.build_log_command(make_container(), src)


class PayloadProcessorTests(unittest.TestCase):
    def decode_tagged(self, lines):
        process = resolve_processors([{
            "type": "decode_tagged_payload",
            "tags": ["[SQL]", "[ROW]", "[UDF]", "[ERR]"],
            "decode_json": True,
        }])
        return process(lines)

    def test_decode_only_touches_tagged_lines_and_reassembles_utf8(self):
        raw = ["普通日志 \\x3d 不动",
               "[SQL] \"select '\\xe4\\xb8\\xad'\""]
        out = self.decode_tagged(raw)
        self.assertEqual(out[0], "普通日志 \\x3d 不动")  # 无标签行零改写
        # json 字符串解包 + \\xHH 经 latin-1/utf-8 重组出中文
        self.assertEqual(out[1], "[SQL] select '中'")

    def test_decode_row_json_emits_nonascii(self):
        out = self.decode_tagged(['[ROW] {"name":"\\xe4\\xb8\\xad"}'])
        self.assertEqual(out[0], '[ROW] {"name": "中"}')

    def test_decode_udf_and_err_tags_recognized(self):
        self.assertEqual(self.decode_tagged(['[ERR] "x\\x3dy"']),
                         ['[ERR] x=y'])
        self.assertEqual(self.decode_tagged(['[UDF] "a\\x3db"']),
                         ['[UDF] a=b'])

    def test_decode_malformed_json_keeps_unescaped_text(self):
        line = '[SQL] "broken\\x3d'
        out = self.decode_tagged([line])
        # 反转义仍生效，JSON 解包失败不丢行（原文本就无收尾引号）
        self.assertEqual(out[0], '[SQL] "broken=')

    def test_decode_line_without_separator_unchanged(self):
        line = '[SQL]no-space-after-tag'
        self.assertEqual(self.decode_tagged([line]), [line])

    def test_remove_text_can_remove_first_marker_only(self):
        process = resolve_processors([
            {"type": "remove_text", "text": "[AUDIT]", "first_only": True}])
        out = process(["x [AUDIT] y [AUDIT] z"])
        self.assertEqual(out, ["x  y [AUDIT] z"])

    def test_remove_pattern_removes_matching_segments(self):
        line = ("2026 [php:notice] [pid 123:tid 4] PHP message: "
                "[AUDIT] [SQL] q")
        process = resolve_processors([{
            "type": "remove_pattern",
            "pattern": (r"\[php:[a-z]+\] "
                        r"|\[pid [0-9]+(?::tid [0-9]+)?\] "
                        r"|PHP message: "),
        }])
        out = process([line])
        self.assertEqual(out[0], "2026 [AUDIT] [SQL] q")

    def test_prefix_lines_skips_timestamps_continuations_and_existing_prefix(self):
        raw = ["2026-01-01 mysqld started",   # 数字开头：时间戳行
               "  continuation line",        # 空白开头：续行
               "",                           # 空行
               "cat:/etc/passwd: ok",        # 裸命令输出
               "[UDF] already tagged"]       # 已带前缀
        process = resolve_processors([{
            "type": "prefix_lines",
            "prefix": "[UDF] ",
            "skip_if_matches": r"^(?:$|\s|\d|\[UDF\])",
        }])
        out = process(raw)
        self.assertEqual(out[0], "2026-01-01 mysqld started")
        self.assertEqual(out[1], "  continuation line")
        self.assertEqual(out[2], "")
        self.assertEqual(out[3], "[UDF] cat:/etc/passwd: ok")
        self.assertEqual(out[4], "[UDF] already tagged")  # 不重复添加

    def test_chain_composes_text_and_pattern_processors(self):
        chain = resolve_processors([
            {"type": "remove_text", "text": "[AUDIT]", "first_only": True},
            {"type": "remove_pattern",
             "pattern": (r"\[php:[a-z]+\] "
                         r"|\[pid [0-9]+\] "
                         r"|PHP message: ")},
        ])
        out = chain(["[php:warn] [pid 7] PHP message: [AUDIT] [SQL] q"])
        # 定向移除各标记段，残留前置空格属正常（处理规则不做空白规整）
        self.assertEqual(out, [" [SQL] q"])


class DefaultExecutorTests(unittest.TestCase):
    def test_stdout_and_stderr_are_streamed_in_order(self):
        code = ("import sys; print('alpha', flush=True); "
                "print('beta', file=sys.stderr, flush=True)")
        lines = []
        rc, output = default_executor(
            [sys.executable, "-c", code], dict(os.environ),
            on_output=lines.append)
        self.assertEqual(rc, 0)
        self.assertEqual(lines, ["alpha\n", "beta\n"])
        self.assertEqual(output, "alpha\nbeta\n")


if __name__ == "__main__":
    unittest.main()
