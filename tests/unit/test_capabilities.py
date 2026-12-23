"""内置能力动作（vm.*）单元测试：能力目录、RealEngine 选路与快照编排。

不连真实 virsh：用内存 FakeCapProvider 承接电源/快照方法，记录调用顺序。
覆盖：
  - capabilities 目录自描述与静态能力推导；
  - 单资源电源动作、snapshot/revert 多阶段事件顺序与 keep 清理；
  - 无能力通道 fail-close、protected fail-close、无基线快照 fail；
  - 工作流中按能力 skip（windows 仅 ssh、无快照能力的节点被跳过）。
"""
import unittest

from vmctl import capabilities as caps
from vmctl.model import PowerState
from vmctl.profile import Profile
from vmctl.providers.base import (CAP_ACTION, CAP_LOGS, CAP_POWER,
                                  CAP_SNAPSHOT, CAP_STATE, CAP_LIST)
from vmctl.runtime import RealEngine
from vmctl.tasks import TaskManager


class FakeCapProvider:
    """记录类型化能力调用的假 provider；snapshots 为域内存快照名列表。"""

    def __init__(self, name, capabilities, snapshots=None, snapshot_keep=3,
                 fail_method=None, state=PowerState.STOPPED,
                 reachable=True, config=None):
        self.name = name
        self._capabilities = set(capabilities)
        self.calls = []
        self.snapshots = dict(snapshots or {})
        self.snapshot_prefix = "base"
        self.snapshot_keep = snapshot_keep
        self.fail_method = fail_method
        self.state = state
        self.reachable = reachable
        self.config = dict(config or {})

    def supports(self, capability):
        return capability in self._capabilities

    def get_state(self, rid):
        self.calls.append(("get_state", rid))
        return self.state

    def check_reachable(self, resource):
        self.calls.append(("check_reachable", resource.id))
        return self.reachable

    def _check(self, method):
        if self.fail_method == method:
            raise RuntimeError("simulated %s failure" % method)

    def power_off(self, rid):
        self.calls.append(("power_off", rid))
        self._check("power_off")
        self.state = PowerState.STOPPED

    def power_on(self, rid):
        self.calls.append(("power_on", rid))
        self._check("power_on")
        self.state = PowerState.RUNNING

    def restart(self, rid):
        self.calls.append(("restart", rid))
        self._check("restart")

    def snapshot(self, rid, name):
        self.calls.append(("snapshot", rid, name))
        self._check("snapshot")
        self.snapshots.setdefault(rid, []).append(name)

    def revert(self, rid, name):
        self.calls.append(("revert", rid, name))
        self._check("revert")
        if name not in self.snapshots.get(rid, []):
            raise RuntimeError("snapshot not found")

    def list_snapshots(self, rid):
        return list(self.snapshots.get(rid, []))

    def delete_snapshot(self, rid, name):
        self.calls.append(("delete_snapshot", rid, name))
        self.snapshots[rid].remove(name)


def make_profile():
    return Profile({
        "version": 1,
        "console": {"bind": "127.0.0.1", "port": 18080},
        "providers": {
            "kvm": {"type": "kvm", "uri": "qemu:///system"},
            "shell": {"type": "shell", "host": "192.0.2.10"},
        },
        "groups": {"grp": ["lin", "win", "guard"]},
        "resources": {
            "lin": {"kind": "vm", "provider": ["kvm", "shell"],
                    "groups": ["grp"], "domain": "d-lin",
                    "address": "192.0.2.10:8080"},
            "win": {"kind": "vm", "provider": ["shell"], "groups": ["grp"],
                    "domain": "d-win", "os": "windows",
                    "address": "192.0.2.11:3306"},
            "guard": {"kind": "vm", "provider": ["kvm"], "groups": ["grp"],
                      "domain": "d-guard", "protected": True,
                      "address": "192.0.2.12:8888"},
        },
        "actions": {},
        "workflows": {
            "revert-all": {"label": "批量回滚", "steps": [
                {"action": "vm.revert", "target": "grp",
                 "target_type": "group"}]},
        },
    })


class CapabilityCatalogTests(unittest.TestCase):
    def test_builtin_names_use_vm_namespace(self):
        self.assertEqual(
            caps.builtin_action_names(),
            ["vm.power-on", "vm.power-off", "vm.restart",
             "vm.snapshot", "vm.revert", "vm.rollback", "vm.verify"])
        self.assertTrue(all(n.startswith(caps.BUILTIN_PREFIX)
                            for n in caps.builtin_action_names()))

    def test_describe_for_config_is_self_describing(self):
        view = {a["name"]: a for a in caps.describe_for_config()}
        self.assertTrue(view["vm.snapshot"]["dangerous"])
        self.assertEqual(view["vm.snapshot"]["kinds"], ["vm"])
        self.assertEqual(view["vm.snapshot"]["capability"], CAP_SNAPSHOT)

    def test_resource_capabilities_static_mapping(self):
        profile = make_profile()
        mapping = caps.resource_capabilities(profile)
        # lin 挂 libvirt：状态验证与电源/快照动作全可用
        self.assertEqual(set(mapping["lin"]), set(caps.builtin_action_names()))
        # win 只有 ssh：可做状态/端口验证，但无电源/快照动作
        self.assertEqual(mapping["win"], [caps.VERIFY])
        # node 类型即便挂 libvirt 也不出现 vm.* 动作（kinds=vm 限制）
        node_profile = Profile({
            "version": 1,
            "console": {"bind": "127.0.0.1", "port": 18080},
            "providers": {"kvm": {"type": "kvm"}},
            "groups": {},
            "resources": {
                "n1": {"kind": "node", "provider": "kvm",
                       "address": "192.0.2.9:22", "ip": "192.0.2.9"}},
            "actions": {}, "workflows": {}})
        self.assertEqual(caps.resource_capabilities(node_profile)["n1"], [])


class RealEngineCapabilityTests(unittest.TestCase):
    def setUp(self):
        self.profile = make_profile()
        self.kvm = FakeCapProvider(
            "kvm", [CAP_LIST, CAP_STATE, CAP_POWER, CAP_SNAPSHOT,
                    CAP_ACTION, CAP_LOGS],
            snapshots={"lin": ["base-20260101-000000",
                               "base-20260102-000000"]})
        self.ssh = FakeCapProvider(
            "shell", [CAP_LIST, CAP_STATE, CAP_ACTION, CAP_LOGS])
        self.providers = {"kvm": self.kvm, "shell": self.ssh}
        self.manager = TaskManager(lambda t, m: 0, history=0, store=None)

    def _engine(self):
        return RealEngine(self.profile, self.manager, self.providers)

    def _task(self, cmd, argv=None):
        return {"id": "t1", "cmd": cmd, "argv": argv or [cmd],
                "title": cmd, "events": []}

    def test_power_on_routes_to_libvirt_channel(self):
        task = self._task("vm.power-on", ["vm.power-on", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 0)
        self.assertIn(("power_on", "lin"), self.kvm.calls)
        # ssh 通道无电源能力，不被触达
        self.assertEqual(self.ssh.calls, [])
        self.assertEqual(task["events"][-1]["state"], "ok")

    def test_verify_running_resource_checks_address(self):
        self.kvm.state = PowerState.RUNNING
        task = self._task("vm.verify", ["vm.verify", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 0)
        self.assertIn(("get_state", "lin"), self.kvm.calls)
        self.assertIn(("check_reachable", "lin"), self.kvm.calls)
        self.assertEqual(task["events"][-1]["state"], "ok")

    def test_verify_accepts_stopped_resource_without_port_check(self):
        task = self._task("vm.verify", ["vm.verify", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 0)
        self.assertNotIn(("check_reachable", "lin"), self.kvm.calls)
        verify_events = [e for e in task["events"]
                         if e["step"] == caps.VERIFY]
        self.assertTrue(any("已关机，状态验证通过" in e["msg"]
                            for e in verify_events))

    def test_verify_rejects_paused_resource(self):
        self.kvm.state = PowerState.PAUSED
        task = self._task("vm.verify", ["vm.verify", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 1)
        self.assertNotIn(("check_reachable", "lin"), self.kvm.calls)
        self.assertIn("不是运行中或已关机", task["events"][-1]["msg"])

    def test_verify_rejects_unknown_or_missing_resource(self):
        self.kvm.state = PowerState.UNKNOWN
        task = self._task("vm.verify", ["vm.verify", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 1)
        self.assertNotIn(("check_reachable", "lin"), self.kvm.calls)
        self.assertIn("不存在或无法确认电源状态", task["events"][-1]["msg"])

    def test_verify_without_valid_address_only_checks_state(self):
        self.kvm.state = PowerState.RUNNING
        self.profile.resources["lin"].address = ""
        task = self._task("vm.verify", ["vm.verify", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 0)
        self.assertNotIn(("check_reachable", "lin"), self.kvm.calls)

    def test_verify_unreachable_address_times_out_and_fails(self):
        self.kvm.state = PowerState.RUNNING
        self.kvm.reachable = False
        self.kvm.config["verify_timeout"] = 0
        task = self._task("vm.verify", ["vm.verify", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 1)
        self.assertIn("端口探测", task["events"][-1]["msg"])

    def test_verify_is_readonly_on_protected_resource(self):
        self.kvm.state = PowerState.RUNNING
        task = self._task("vm.verify", ["vm.verify", "guard"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 0)
        self.assertIn(("get_state", "guard"), self.kvm.calls)

    def test_snapshot_flow_order_and_prune(self):
        # 已有 3 份按时间命名的基线，keep=2；新建后共 4 份，最旧 2 份被清理。
        kvm = FakeCapProvider(
            "kvm", [CAP_LIST, CAP_STATE, CAP_POWER, CAP_SNAPSHOT],
            snapshots={"lin": ["base-20260101-000000",
                               "base-20260102-000000",
                               "base-20260103-000000"]},
            snapshot_keep=2, state=PowerState.RUNNING)
        engine = RealEngine(self.profile, self.manager,
                            {"kvm": kvm, "shell": self.ssh})
        task = self._task("vm.snapshot", ["vm.snapshot", "lin"])
        rc = engine.runner(task, self.manager)
        self.assertEqual(rc, 0)
        methods = [c[0] for c in kvm.calls]
        # 查状态 → 关机 → 建快照 → 开机 → 清理
        self.assertEqual(methods[0:4],
                         ["get_state", "power_off", "snapshot", "power_on"])
        deletes = [c[2] for c in kvm.calls if c[0] == "delete_snapshot"]
        self.assertEqual(set(deletes),
                         {"base-20260101-000000", "base-20260102-000000"})
        # 最新两份（含新建）保留
        remaining = kvm.list_snapshots("lin")
        self.assertEqual(len(remaining), 2)
        self.assertNotIn("base-20260101-000000", remaining)
        # 阶段事件：关机 ok、快照 ok、开机 ok、最终 ok
        steps = [e["step"] for e in task["events"] if e["state"] == "ok"]
        self.assertIn(caps.POWER_OFF, steps)
        self.assertIn(caps.SNAPSHOT, steps)
        self.assertIn(caps.POWER_ON, steps)

    def test_snapshot_stopped_vm_keeps_shutoff(self):
        task = self._task("vm.snapshot", ["vm.snapshot", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 0)
        methods = [c[0] for c in self.kvm.calls]
        self.assertEqual(methods[0], "get_state")
        self.assertIn("snapshot", methods)
        self.assertNotIn("power_off", methods)
        self.assertNotIn("power_on", methods)
        self.assertEqual(self.kvm.state, PowerState.STOPPED)

    def test_snapshot_failure_still_restores_running_power_state(self):
        self.kvm.state = PowerState.RUNNING
        self.kvm.fail_method = "snapshot"
        task = self._task("vm.snapshot", ["vm.snapshot", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 1)
        methods = [c[0] for c in self.kvm.calls]
        self.assertIn("power_off", methods)
        self.assertIn("power_on", methods)
        self.assertEqual(methods[-2:], ["snapshot", "power_on"])
        self.assertEqual(self.kvm.state, PowerState.RUNNING)

    def test_snapshot_poweroff_failure_still_restores_running_power_state(self):
        self.kvm.state = PowerState.RUNNING
        self.kvm.fail_method = "power_off"
        task = self._task("vm.snapshot", ["vm.snapshot", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 1)
        methods = [c[0] for c in self.kvm.calls]
        self.assertEqual(methods[:3], ["get_state", "power_off", "power_on"])
        self.assertEqual(self.kvm.state, PowerState.RUNNING)
        self.assertIn("simulated power_off failure", task["events"][-1]["msg"])

    def test_revert_picks_latest_baseline_then_powers_on(self):
        self.kvm.state = PowerState.RUNNING
        task = self._task("vm.revert", ["vm.revert", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 0)
        revert_calls = [c for c in self.kvm.calls if c[0] == "revert"]
        self.assertEqual(revert_calls,
                         [("revert", "lin", "base-20260102-000000")])
        methods = [c[0] for c in self.kvm.calls]
        self.assertEqual(methods[0], "get_state")
        self.assertIn("power_off", methods)
        self.assertIn("power_on", methods)
        # revert 自带电源状态验证，运行中还会探测业务端口，无需再追加 vm.verify。
        self.assertEqual(methods[-1], "check_reachable")
        self.assertIn(caps.VERIFY, [event["step"] for event in task["events"]])

    def test_revert_stopped_vm_keeps_shutoff_and_verifies_stopped_state(self):
        task = self._task("vm.revert", ["vm.revert", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 0)
        methods = [c[0] for c in self.kvm.calls]
        self.assertIn("revert", methods)
        self.assertNotIn("power_off", methods)
        self.assertNotIn("power_on", methods)
        self.assertNotIn("check_reachable", methods)
        self.assertEqual(self.kvm.state, PowerState.STOPPED)
        verify_events = [e for e in task["events"]
                         if e["step"] == caps.VERIFY]
        self.assertIn("已关机，状态验证通过", verify_events[-1]["msg"])

    def test_revert_failure_still_restores_running_power_state(self):
        self.kvm.state = PowerState.RUNNING
        self.kvm.fail_method = "revert"
        task = self._task("vm.revert", ["vm.revert", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 1)
        methods = [c[0] for c in self.kvm.calls]
        self.assertEqual(methods[-2:], ["revert", "power_on"])
        self.assertNotIn("check_reachable", methods)
        self.assertEqual(self.kvm.state, PowerState.RUNNING)

    def test_failed_revert_restores_stopped_vm_autostart(self):
        def fail_revert(rid, name):
            self.kvm.calls.append(("revert", rid, name))
            # 模拟带内存快照的 revert：域已自动开机，但回滚随后报错。
            self.kvm.state = PowerState.RUNNING
            raise RuntimeError("simulated revert failure")

        self.kvm.revert = fail_revert
        task = self._task("vm.revert", ["vm.revert", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 1)
        methods = [c[0] for c in self.kvm.calls]
        self.assertIn("power_off", methods)
        self.assertNotIn("power_on", methods)
        self.assertNotIn("check_reachable", methods)
        self.assertEqual(self.kvm.state, PowerState.STOPPED)

    def test_revert_fails_when_builtin_verify_fails(self):
        self.kvm.state = PowerState.RUNNING
        self.kvm.reachable = False
        self.kvm.config["verify_timeout"] = 0
        task = self._task("vm.revert", ["vm.revert", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 1)
        self.assertIn(("check_reachable", "lin"), self.kvm.calls)
        self.assertIn("端口探测", task["events"][-1]["msg"])

    def test_revert_without_baseline_fails_closed(self):
        self.kvm.snapshots = {"lin": ["manual-checkpoint"]}
        task = self._task("vm.revert", ["vm.revert", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 1)
        self.assertEqual(task["events"][-1]["state"], "fail")
        self.assertIn("基线快照", task["events"][-1]["msg"])
        # 没有基线时不得先关机，避免留下不必要的停机副作用。
        self.assertNotIn(("power_off", "lin"), self.kvm.calls)

    def test_rollback_on_shutoff_vm_picks_latest_without_power_change(self):
        # 旧版 do_revert 语义：关机态下纯回滚，只调 get_state/revert，不触碰电源。
        task = self._task("vm.rollback", ["vm.rollback", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 0)
        self.assertEqual(
            [c for c in self.kvm.calls if c[0] == "revert"],
            [("revert", "lin", "base-20260102-000000")])
        methods = [c[0] for c in self.kvm.calls]
        self.assertNotIn("power_off", methods)
        self.assertNotIn("power_on", methods)
        self.assertEqual(task["events"][-1]["state"], "ok")

    def test_rollback_rejects_running_vm_fail_closed(self):
        kvm = FakeCapProvider(
            "kvm", [CAP_LIST, CAP_STATE, CAP_POWER, CAP_SNAPSHOT],
            snapshots={"lin": ["base-20260102-000000"]},
            state=PowerState.RUNNING)
        engine = RealEngine(self.profile, self.manager,
                            {"kvm": kvm, "shell": self.ssh})
        task = self._task("vm.rollback", ["vm.rollback", "lin"])
        rc = engine.runner(task, self.manager)
        self.assertEqual(rc, 1)
        self.assertEqual(task["events"][-1]["state"], "fail")
        self.assertIn("须先关机", task["events"][-1]["msg"])
        self.assertNotIn("revert", [c[0] for c in kvm.calls])

    def test_rollback_without_baseline_fails_closed(self):
        self.kvm.snapshots = {"lin": ["manual-checkpoint"]}
        task = self._task("vm.rollback", ["vm.rollback", "lin"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 1)
        self.assertEqual(task["events"][-1]["state"], "fail")
        self.assertIn("基线快照", task["events"][-1]["msg"])

    def test_no_capability_channel_fails_closed(self):
        # win 只挂 ssh，ssh 无电源能力 → 拒绝，不触达任何 provider
        task = self._task("vm.power-off", ["vm.power-off", "win"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 1)
        self.assertEqual(self.kvm.calls, [])
        self.assertEqual(self.ssh.calls, [])
        self.assertEqual(task["events"][-1]["state"], "fail")

    def test_protected_resource_rejects_dangerous_action(self):
        task = self._task("vm.revert", ["vm.revert", "guard"])
        rc = self._engine().runner(task, self.manager)
        self.assertEqual(rc, 1)
        self.assertEqual(self.kvm.calls, [])
        self.assertIn("受保护", task["events"][-1]["msg"])

    def test_provider_error_emits_fail_without_stack_leak(self):
        kvm = FakeCapProvider(
            "kvm", [CAP_LIST, CAP_STATE, CAP_POWER, CAP_SNAPSHOT],
            fail_method="power_off")
        engine = RealEngine(self.profile, self.manager,
                            {"kvm": kvm, "shell": self.ssh})
        task = self._task("vm.power-off", ["vm.power-off", "lin"])
        rc = engine.runner(task, self.manager)
        self.assertEqual(rc, 1)
        self.assertEqual(task["events"][-1]["state"], "fail")
        self.assertIn("simulated power_off failure",
                      task["events"][-1]["msg"])


class CapabilityWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.profile = make_profile()
        self.kvm = FakeCapProvider(
            "kvm", [CAP_LIST, CAP_STATE, CAP_POWER, CAP_SNAPSHOT],
            snapshots={"lin": ["base-20260101-000000"]})
        self.ssh = FakeCapProvider(
            "shell", [CAP_LIST, CAP_STATE, CAP_ACTION, CAP_LOGS])
        self.providers = {"kvm": self.kvm, "shell": self.ssh}
        self.manager = TaskManager(lambda t, m: 0, history=0, store=None)

    def test_workflow_skips_nodes_without_capability_and_protected(self):
        engine = RealEngine(self.profile, self.manager, self.providers)
        task = {"id": "t1", "cmd": "revert-all", "argv": ["revert-all"],
                "title": "批量回滚", "events": []}
        rc = engine.runner(task, self.manager)
        # lin 执行成功；win 无快照通道、guard 受保护，均 skip，工作流整体 ok
        self.assertEqual(rc, 0)
        revert_calls = [c for c in self.kvm.calls if c[0] == "revert"]
        self.assertEqual(revert_calls,
                         [("revert", "lin", "base-20260101-000000")])
        skipped = {e["vm"] for e in task["events"]
                   if e["step"] == "workflow-skip"}
        self.assertEqual(skipped, {"win", "guard"})


if __name__ == "__main__":
    unittest.main()
