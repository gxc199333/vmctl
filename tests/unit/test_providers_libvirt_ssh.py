"""libvirt / ssh 驱动测试：注入 fake runner/executor，守护"不产生自由文本命令"。

libvirt 驱动纯靠宿主机标准 virsh 工作（subprocess 不经 shell），这里不连真实
hypervisor、不 fork virsh：所有 virsh argv 由内存 FakeRunner 承接并断言。
"""
import unittest

from vmctl.model import (ActionSpec, LogSourceSpec, PowerState,
                         Resource, ResourceKind)
from vmctl.providers import build_provider, known_provider_types
from vmctl.providers.base import (CAP_ACTION, CAP_LIST, CAP_LOGS, CAP_POWER,
                                  CAP_SNAPSHOT, CAP_STATE,
                                  CapabilityNotSupported, ProviderError)
from vmctl.providers.libvirt import LibvirtProvider
from vmctl.providers.shell import ShellProvider


class FakeVirsh:
    """记录每次 argv，并模拟 start/shutdown 后的真实状态迁移。"""

    def __init__(self, responses=None, domstate_sequence=None):
        self.responses = responses or {}
        self.calls = []
        self.domstate_sequence = list(domstate_sequence or [])
        self.state = ""
        self.state_before_command = {}

    def __call__(self, argv):
        self.calls.append(list(argv))
        # argv 形态：["virsh", "-c", uri, verb, domain, *extra]
        verb = argv[3] if len(argv) > 3 else ""
        self.state_before_command[verb] = self.state
        if verb == "domstate" and "domstate" not in self.responses:
            if self.domstate_sequence:
                self.state = self.domstate_sequence.pop(0)
            return 0, self.state, ""
        result = self.responses.get(verb, (0, "", ""))
        if isinstance(result, Exception):
            raise result
        rc, out, err = result
        if rc == 0:
            if verb in ("start", "resume"):
                self.state = "running\n"
            elif verb in ("shutdown", "destroy"):
                self.state = "shut off\n"
        return result


def make_resource(rid="l1-1", domain="demo-L1-1", os_name="linux"):
    return Resource(
        id=rid, kind=ResourceKind.VM, provider="kvm", groups=["l1"],
        address="192.0.2.11:8080",
        extra={"domain": domain, "ip": "192.0.2.11", "os": os_name})


class RegistryTests(unittest.TestCase):
    def test_builtin_types_registered(self):
        self.assertEqual(set(known_provider_types()),
                         {"kvm", "docker", "shell"})

    def test_unknown_type_raises(self):
        with self.assertRaises(Exception):
            build_provider("vcenter", "p", {})


class LibvirtProviderTests(unittest.TestCase):
    def _provider(self, responses=None, domstate_sequence=None):
        runner = FakeVirsh(responses, domstate_sequence)
        provider = LibvirtProvider("kvm", {
            "uri": "qemu:///system",
            "snapshot_prefix": "base",
            "snapshot_keep": 1,
            "start_timeout": 2,
            "shutdown_timeout": 2,
            "destroy_timeout": 2,
            "state_poll_interval": 0.05,
        }, runner=runner)
        provider.bind_resources([make_resource(), make_resource("io", "demo-bmv2")])
        return provider, runner

    def test_capability_set_excludes_action_and_logs(self):
        provider, _ = self._provider()
        for cap in (CAP_LIST, CAP_STATE, CAP_POWER, CAP_SNAPSHOT):
            self.assertTrue(provider.supports(cap), cap)
        # 脚本动作与日志采集归 ssh provider，libvirt 不声明这两项能力。
        self.assertFalse(provider.supports(CAP_ACTION))
        self.assertFalse(provider.supports(CAP_LOGS))

    def test_bind_and_list_resources_echoes_profile(self):
        provider, _ = self._provider()
        ids = {r.id for r in provider.list_resources()}
        self.assertEqual(ids, {"l1-1", "io"})

    def test_unbound_resource_rejected(self):
        provider = LibvirtProvider("kvm", {"uri": "qemu:///system"})
        with self.assertRaises(CapabilityNotSupported):
            provider.get_state("ghost")

    def test_get_state_runs_domstate_and_maps(self):
        provider, runner = self._provider({"domstate": (0, "running\n", "")})
        self.assertEqual(provider.get_state("l1-1"), PowerState.RUNNING)
        argv = runner.calls[0]
        self.assertEqual(argv[:5],
                         ["virsh", "-c", "qemu:///system", "domstate", "demo-L1-1"])

    def test_get_state_maps_all_known_states(self):
        for text, expected in (("shut off", PowerState.STOPPED),
                               ("paused", PowerState.PAUSED),
                               ("crashed", PowerState.CRASHED)):
            provider, _ = self._provider({"domstate": (0, text + "\n", "")})
            self.assertEqual(provider.get_state("l1-1"), expected)

    def test_get_state_degrades_to_unknown_on_error(self):
        provider, _ = self._provider({"domstate": (1, "", "failed to connect")})
        self.assertEqual(provider.get_state("l1-1"), PowerState.UNKNOWN)

    def test_unknown_state_text_becomes_unknown(self):
        provider, _ = self._provider({"domstate": (0, "zombie\n", "")})
        self.assertEqual(provider.get_state("l1-1"), PowerState.UNKNOWN)

    def test_power_on_uses_start_verb(self):
        provider, runner = self._provider()
        provider.power_on("l1-1")
        self.assertEqual(runner.calls[0],
                         ["virsh", "-c", "qemu:///system", "start", "demo-L1-1"])

    def test_power_on_already_running_is_idempotent(self):
        provider, runner = self._provider({
            "start": (1, "", "error: Domain is already active"),
            "domstate": (0, "running\n", ""),
        })
        provider.power_on("l1-1")
        verbs = [call[3] for call in runner.calls]
        self.assertEqual(verbs, ["start", "domstate"])

    def test_power_off_prefers_graceful_shutdown(self):
        provider, runner = self._provider()
        provider.power_off("l1-1")
        self.assertEqual(runner.calls[0],
                         ["virsh", "-c", "qemu:///system",
                          "shutdown", "demo-L1-1"])
        verbs = [call[3] for call in runner.calls]
        self.assertEqual(verbs, ["shutdown", "domstate"])
        self.assertNotIn("destroy", verbs)

    def test_power_off_waits_for_shutoff_before_later_start(self):
        provider, runner = self._provider(domstate_sequence=[
            "running\n", "running\n", "shut off\n"])
        provider.power_off("l1-1")
        provider.power_on("l1-1")
        verbs = [call[3] for call in runner.calls]
        self.assertNotIn("destroy", verbs)
        # 回归：shutdown 刚返回时域可能仍 running，必须等真实 shut off 后才能 start。
        self.assertEqual(runner.state_before_command["start"], "shut off\n")

    def test_power_off_falls_back_to_destroy(self):
        provider, runner = self._provider(
            {"shutdown": (1, "", "not running"), "destroy": (0, "", "")})
        provider.power_off("l1-1")
        verbs = [call[3] for call in runner.calls]
        self.assertEqual(verbs,
                         ["shutdown", "domstate", "destroy", "domstate"])
        self.assertEqual(runner.calls[2],
                         ["virsh", "-c", "qemu:///system",
                          "destroy", "demo-L1-1"])

    def test_power_recovery_commands_allowed_after_cancel(self):
        provider, runner = self._provider()
        provider.begin_task()
        try:
            provider.cancel_current()
            provider.begin_power_recovery()
            try:
                provider.power_on("l1-1")
            finally:
                provider.end_power_recovery()
            self.assertEqual(runner.calls[0][3], "start")
            # 放行仅限恢复窗口；窗口结束后，后续业务命令仍被停止标志拦截。
            with self.assertRaises(ProviderError):
                provider.power_off("l1-1")
        finally:
            provider.end_task()

    def test_restart_uses_reboot_verb(self):
        provider, runner = self._provider()
        provider.restart("l1-1")
        self.assertEqual(runner.calls[0][3], "reboot")

    def test_nonzero_rc_raises_provider_error(self):
        provider, _ = self._provider({"start": (1, "", "domain already active")})
        with self.assertRaises(ProviderError):
            provider.power_on("l1-1")

    # —— 快照 ——
    def test_snapshot_uses_create_as_with_name(self):
        provider, runner = self._provider()
        provider.snapshot("l1-1", "base-new")
        self.assertEqual(runner.calls[0],
                         ["virsh", "-c", "qemu:///system",
                          "snapshot-create-as", "demo-L1-1", "base-new"])

    def test_revert_requires_explicit_name(self):
        provider, _ = self._provider()
        with self.assertRaises(CapabilityNotSupported):
            provider.revert("l1-1")

    def test_revert_uses_snapshot_revert(self):
        provider, runner = self._provider()
        provider.revert("l1-1", "base-new")
        self.assertEqual(runner.calls[0],
                         ["virsh", "-c", "qemu:///system",
                          "snapshot-revert", "demo-L1-1", "base-new"])

    def test_list_snapshots_parses_name_lines(self):
        provider, runner = self._provider(
            {"snapshot-list": (0, "base-new\nbase-old\n\n", "")})
        self.assertEqual(provider.list_snapshots("l1-1"),
                         ["base-new", "base-old"])
        self.assertEqual(runner.calls[0],
                         ["virsh", "-c", "qemu:///system",
                          "snapshot-list", "demo-L1-1", "--name"])

    def test_delete_snapshot_uses_delete_verb(self):
        provider, runner = self._provider()
        provider.delete_snapshot("l1-1", "base-old")
        self.assertEqual(runner.calls[0],
                         ["virsh", "-c", "qemu:///system",
                          "snapshot-delete", "demo-L1-1", "base-old"])

    def test_verb_whitelist_rejects_unknown_verb(self):
        # 白名单之外的动词无法经公开方法触达；直接验证 _virsh 的 fail-close。
        provider, _ = self._provider()
        with self.assertRaises(ProviderError):
            provider._virsh("dumpxml", "demo-L1-1")

    def test_domain_is_independent_argv_no_shell(self):
        # domain 作为独立 argv 元素，即便含特殊字符也不经过 shell 拼接。
        weird = make_resource("w1", "dom; rm -rf /")
        provider, runner = self._provider()
        provider.bind_resources([weird])
        provider.power_on("w1")
        self.assertEqual(runner.calls[0][-1], "dom; rm -rf /")
        self.assertNotIn(";", " ".join(runner.calls[0][:4]))


class ShellProviderTests(unittest.TestCase):
    def _resource(self, rid, os_name="linux", kind=ResourceKind.NODE):
        return Resource(id=rid, kind=kind, provider="ssh-1", groups=["g"],
                        address="192.0.2.50:22",
                        extra={"ip": "192.0.2.50", "os": os_name,
                               "container": "demo-web"})

    def _provider(self, resources):
        p = ShellProvider(
            "ssh-1", {"host": "{{ip}}", "user": "root", "port": 22})
        p.bind_resources(resources)
        return p

    def test_list_returns_bound_resources(self):
        p = self._provider([self._resource("h1")])
        self.assertEqual([r.id for r in p.list_resources()], ["h1"])

    def test_run_action_uses_executor(self):
        captured = {}

        def fake_exec(argv, env):
            captured["argv"] = argv
            return 0, "done"

        p = self._provider([self._resource("h1")])
        action = ActionSpec(
            name="check", label="自检", kinds=[ResourceKind.NODE],
            args=["echo", "{{ip}}"])
        rc, out = p.run_action(self._resource("h1"), action, fake_exec)
        self.assertEqual((rc, out), (0, "done"))
        self.assertIn("192.0.2.50", captured["argv"][-1])

    def test_run_action_passes_static_params_into_rendering(self):
        # run_action 接收 params 并透传到动作参数渲染 {{params.xxx}}。
        captured = {}

        def fake_exec(argv, env):
            captured["argv"] = argv
            return 0, "ok"

        p = self._provider([self._resource("h1")])
        action = ActionSpec(
            name="deploy", label="部署", kinds=[ResourceKind.NODE],
            args=["deploy", "--version", "{{params.version}}", "{{ip}}"])
        rc, out = p.run_action(
            self._resource("h1"), action, fake_exec,
            params={"version": "v2.3.1"})
        self.assertEqual((rc, out), (0, "ok"))
        self.assertIn("--version", captured["argv"])
        self.assertIn("v2.3.1", captured["argv"])
        self.assertIn("192.0.2.50", captured["argv"][-1])
        self.assertNotIn("{{params.version}}", captured["argv"])

    def test_windows_rejects_exec(self):
        win = self._resource("w1", os_name="windows")
        p = self._provider([win])
        action = ActionSpec(
            name="check", label="自检", kinds=[ResourceKind.VM],
            args=["check"])
        with self.assertRaises(CapabilityNotSupported):
            p.run_action(win, action, lambda a, e: (0, ""))

    def test_windows_rejects_log_collection(self):
        win = self._resource("w1", os_name="windows")
        p = self._provider([win])
        src = LogSourceSpec(key="a", label="a", backend="file",
                            target="/var/log/a")
        with self.assertRaises(CapabilityNotSupported):
            p.build_log_command(win, src)

    def test_linux_log_command_allowed(self):
        host = self._resource("h1")
        p = self._provider([host])
        src = LogSourceSpec(key="a", label="a", backend="file",
                            target="/var/log/a")
        argv = p.build_log_command(host, src)
        self.assertEqual(argv[0], "ssh")
        self.assertIn("tail -n 200 /var/log/a", argv[-1])


if __name__ == "__main__":
    unittest.main()
