"""DockerProvider 单元测试（M3）。

全部用内存 fake 执行器承接 SSH 调用，不连真实 docker / 不 fork，符合纯 mock 约束。
冻结的契约：
  - 固定动词 + 参数化容器名，命令经 ssh 下发，无自由文本注入面；
  - docker ps/inspect 状态映射到统一 PowerState；
  - compose 强制重建、reset 明确拒绝；
  - 只承接 docker 通道动作且限定命令前缀；
  - 日志命令只读（docker logs/tail/ls），未声明 processors 时原样返回。
"""
import os
import unittest

from vmctl.model import (ActionSpec, LogSourceSpec, PowerState,
                         Resource, ResourceKind)
from vmctl.providers import build_provider, known_provider_types
from vmctl.providers.base import (CAP_ACTION, CAP_LIST, CAP_LOGS, CAP_POWER,
                                  CAP_STATE,
                                  CapabilityNotSupported, ProviderError)
from vmctl.providers.docker import DockerProvider

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DOCKER_PROFILE = os.path.join(ROOT, "tests", "profiles", "minimal-docker", "profile.json")


class FakeSsh:
    """记录每次 (argv, env)，按预置脚本返回 (rc, stdout)。"""

    def __init__(self, script=None):
        self.calls = []
        self.script = script or {}

    def __call__(self, argv, env):
        self.calls.append((list(argv), dict(env)))
        remote = argv[-1]
        for key, (rc, out) in self.script.items():
            if key in remote:
                return rc, out
        return 0, ""

    @property
    def remotes(self):
        return [a[-1] for a, _ in self.calls]


def make_resource(rid="web", extra=None):
    return Resource(
        id=rid, kind=ResourceKind.CONTAINER, provider="docker-host",
        groups=["app"], address="192.0.2.50:80",
        extra=dict({"container": "demo-" + rid}, **(extra or {})))


def make_provider(executor=None):
    return DockerProvider("docker-host", {
        "type": "docker", "host": "192.0.2.50", "user": "root", "port": 22},
        executor=executor)


class DockerProviderTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeSsh()
        self.provider = make_provider(self.fake)
        self.web = make_resource("web")
        self.cache = make_resource("cache", {"container": "demo-redis"})
        self.provider.bind_resources([self.web, self.cache])

    def test_registered_as_builtin_type(self):
        self.assertIn("docker", known_provider_types())
        self.assertIsInstance(
            build_provider("docker", "d", {"host": "h"}), DockerProvider)

    def test_capability_set(self):
        for cap in (CAP_LIST, CAP_STATE, CAP_POWER,
                    CAP_ACTION, CAP_LOGS):
            self.assertTrue(self.provider.supports(cap), cap)
        # 容器无 VM 式 commit 快照/回滚语义，能力表不得声明快照。
        self.assertFalse(self.provider.supports("snapshot"))

    # —— 执行通道 ——
    def test_commands_go_over_ssh_with_fixed_verb(self):
        self.provider.power_on("web")
        argv, env = self.fake.calls[0]
        self.assertEqual(argv[0], "ssh")
        self.assertIn("root@192.0.2.50", argv)
        self.assertEqual(argv[-1], "docker start demo-web")
        self.assertEqual(env, {})  # 未配置 DOCKER_HOST 时不注入环境变量

    def test_local_provider_executes_docker_without_ssh(self):
        provider = DockerProvider(
            "docker-local", {"type": "docker"}, executor=self.fake)
        provider.bind_resources([self.web])
        provider.power_on("web")
        argv, _ = self.fake.calls[0]
        self.assertEqual(argv, ["docker", "start", "demo-web"])
        self.assertNotIn("ssh", argv)

    def test_docker_host_env_passed_through(self):
        provider = DockerProvider("d", {"host": "h",
                                        "docker_host": "ssh://gw:2376"},
                                  executor=self.fake)
        provider.bind_resources([self.web])
        provider.power_off("web")
        _, env = self.fake.calls[0]
        self.assertEqual(env, {"DOCKER_HOST": "ssh://gw:2376"})

    def test_unbound_resource_rejected(self):
        with self.assertRaises(ProviderError):
            provider = make_provider(self.fake)
            provider.power_on("ghost")

    def test_missing_executor_rejected(self):
        provider = make_provider(None)
        provider.bind_resources([self.web])
        with self.assertRaises(ProviderError):
            provider.power_on("web")

    def test_nonzero_rc_raises_provider_error(self):
        fake = FakeSsh({"docker stop": (1, "No such container")})
        provider = make_provider(fake)
        provider.bind_resources([self.web])
        with self.assertRaises(ProviderError):
            provider.power_off("web")

    # —— 状态 / 清单 ——
    def test_get_state_maps_docker_status(self):
        fake = FakeSsh({"inspect": (0, "running\n")})
        provider = make_provider(fake)
        provider.bind_resources([self.web])
        self.assertEqual(provider.get_state("web"), PowerState.RUNNING)
        self.assertIn("docker inspect -f '{{.State.Status}}' demo-web",
                      fake.remotes[0])

    def test_unknown_status_becomes_unknown_not_silent(self):
        fake = FakeSsh({"inspect": (0, "zombie\n")})
        provider = make_provider(fake)
        provider.bind_resources([self.web])
        self.assertEqual(provider.get_state("web"), PowerState.UNKNOWN)

    def test_list_resources_backfills_state_from_single_ps(self):
        ps_out = "demo-web\trunning\ndemo-redis\texited\n"
        fake = FakeSsh({"docker ps": (0, ps_out)})
        provider = make_provider(fake)
        provider.bind_resources([self.web, self.cache])
        resources = {r.id: r for r in provider.list_resources()}
        self.assertEqual(resources["web"].state, PowerState.RUNNING)
        self.assertEqual(resources["cache"].state, PowerState.STOPPED)
        # 只做一次批量观测，不逐个 inspect
        self.assertEqual(len(fake.calls), 1)
        self.assertIn("--format", fake.calls[0][0][-1])

    def test_list_marks_missing_container_unknown(self):
        fake = FakeSsh({"docker ps": (0, "demo-web\trunning\n")})
        provider = make_provider(fake)
        provider.bind_resources([self.web, self.cache])
        resources = {r.id: r for r in provider.list_resources()}
        self.assertEqual(resources["cache"].state, PowerState.UNKNOWN)

    def test_list_survives_ps_failure_with_unknown(self):
        fake = FakeSsh({"docker ps": (1, "daemon down")})
        provider = make_provider(fake)
        provider.bind_resources([self.web])
        resources = provider.list_resources()
        self.assertEqual(resources[0].state, PowerState.UNKNOWN)

    # —— 电源 ——
    def test_power_restart_events(self):
        for method, step in (
                (self.provider.power_on, "docker-start"),
                (self.provider.power_off, "docker-stop"),
                (self.provider.restart, "docker-restart")):
            events = method("web")
            self.assertEqual(events[0].state, "ok")
            self.assertEqual(events[0].resource, "web")
            self.assertEqual(events[0].step, step)

    # —— 重建 / reset ——
    def test_static_type_capabilities_state_and_power(self):
        from vmctl.capabilities import TYPE_CAPABILITIES
        self.assertEqual(TYPE_CAPABILITIES["docker"],
                         frozenset({CAP_STATE, CAP_POWER}))

    def test_rebuild_requires_compose_dir(self):
        with self.assertRaises(CapabilityNotSupported):
            self.provider.rebuild("web")

    def test_rebuild_runs_compose_force_recreate_in_dir(self):
        res = make_resource("web", {"compose_dir": "/opt/stack",
                                    "compose_project": "demo"})
        provider = make_provider(self.fake)
        provider.bind_resources([res])
        events = provider.rebuild("web")
        cmd = self.fake.remotes[0]
        self.assertIn("cd /opt/stack", cmd)
        self.assertIn("docker compose -p demo up -d --force-recreate", cmd)
        self.assertEqual(events[0].step, "docker-compose-recreate")

    def test_rebuild_failure_raises(self):
        fake = FakeSsh({"docker compose": (1, "build failed")})
        res = make_resource("web", {"compose_dir": "/opt/stack"})
        provider = make_provider(fake)
        provider.bind_resources([res])
        with self.assertRaises(ProviderError):
            provider.rebuild("web")

    def test_reset_is_explicitly_unsupported(self):
        with self.assertRaises(CapabilityNotSupported):
            self.provider.reset("web")

    # —— 动作白名单 ——
    def _docker_action(self, args):
        return ActionSpec(
            name="x", label="x", kinds=[ResourceKind.CONTAINER],
            args=args)

    def test_run_action_renders_template_and_executes(self):
        action = self._docker_action(["docker", "restart", "{{container}}"])
        rc, _ = self.provider.run_action(self.web, action, self.fake)
        self.assertEqual(rc, 0)
        self.assertEqual(self.fake.remotes[-1], "docker restart demo-web")

    def test_run_action_renders_static_params(self):
        # 新契约：params 关键字透传，{{params.timeout}} 被替换进 docker 命令。
        action = self._docker_action(
            ["docker", "restart", "-t", "{{params.timeout}}", "{{container}}"])
        rc, _ = self.provider.run_action(
            self.web, action, self.fake, params={"timeout": "30"})
        self.assertEqual(rc, 0)
        self.assertEqual(self.fake.remotes[-1],
                         "docker restart -t 30 demo-web")
        self.assertNotIn("{{params.timeout}}", self.fake.remotes[-1])

    def test_run_action_rejects_non_whitelisted_prefix(self):
        bad = self._docker_action(["rm", "-rf", "/"])
        with self.assertRaises(ProviderError):
            self.provider.run_action(self.web, bad, self.fake)

    def test_run_action_rejects_wrong_kind(self):
        vm_action = ActionSpec(
            name="x", label="x", kinds=[ResourceKind.VM],
            args=["docker", "ps"])
        with self.assertRaises(CapabilityNotSupported):
            self.provider.run_action(self.web, vm_action, self.fake)

    def test_missing_template_field_fails_closed(self):
        from vmctl.model import ProfileError
        action = self._docker_action(["docker", "logs", "{{nope}}"])
        with self.assertRaises(ProfileError):
            self.provider.run_action(self.web, action, self.fake)

    # —— 日志 ——
    def test_docker_logs_command_is_read_only(self):
        spec = LogSourceSpec(key="out", label="out", backend="docker",
                             target="{{container}}", tail_lines=100)
        argv = self.provider.build_log_command(self.web, spec)
        self.assertEqual(argv[0], "ssh")
        self.assertEqual(argv[-1], "docker logs --tail 100 demo-web 2>&1")

    def test_file_and_outfiles_backends(self):
        f = LogSourceSpec(key="f", label="f", backend="file",
                          target="/var/log/app.log", tail_lines=50)
        self.assertEqual(self.provider.build_log_command(self.web, f)[-1],
                         "tail -n 50 /var/log/app.log")
        o = LogSourceSpec(key="o", label="o", backend="outfiles",
                          target="/out")
        self.assertEqual(self.provider.build_log_command(self.web, o)[-1],
                         "ls -lh /out")

    def test_unknown_log_backend_rejected(self):
        bad = LogSourceSpec(key="b", label="b", backend="tail", target="x")
        with self.assertRaises(CapabilityNotSupported):
            self.provider.build_log_command(self.web, bad)

    def test_read_log_source_default_identity(self):
        spec = LogSourceSpec(key="out", label="out", backend="docker",
                             target="{{container}}")
        lines = ["raw-1", "raw-2"]
        self.assertEqual(
            self.provider.read_log_source(self.web, spec, lines), lines)


class DockerProfileAssemblyTests(unittest.TestCase):
    def test_minimal_docker_profile_loads_with_native_provider(self):
        from vmctl.profile import Profile
        profile = Profile.load(DOCKER_PROFILE)
        conf = profile.providers["docker-host"]
        # 装配阶段不连真实主机：注入内存 fake，回一个空的 docker ps 即视为可枚举
        provider = build_provider(conf["type"], "docker-host", conf)
        provider._executor = FakeSsh({"docker ps": (0, "")})
        provider.bind_resources(list(profile.resources.values()))
        # 两个容器资源都能经新驱动枚举（观测不到状态时回 UNKNOWN，不报错）
        self.assertEqual(
            {r.id for r in provider.list_resources()}, {"web", "cache"})
        # 资源声明了 compose_dir，重建路径可用
        self.assertTrue(
            all(r.extra.get("compose_dir")
                for r in profile.resources.values()))


if __name__ == "__main__":
    unittest.main()
