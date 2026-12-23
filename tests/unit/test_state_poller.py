"""真实模式状态轮询测试：内存假 provider，不连任何真实 hypervisor/ssh。"""
import time
import unittest

from vmctl.model import PowerState, Resource, ResourceKind
from vmctl.providers.base import (CAP_ACTION, CAP_POWER, CAP_STATE,
                                  ProviderError)
from vmctl.state_poller import (DEFAULT_INTERVAL, INTERVAL_RANGE,
                                StatePoller, clamp)


def _vm(rid, providers):
    return Resource(id=rid, kind=ResourceKind.VM, provider=providers[0],
                    providers=list(providers))


class FakeProvider:
    """记录 get_state 调用；可模拟批量观测回填与各类异常。"""

    def __init__(self, name, caps, resources=None, states=None,
                 list_error=None, state_error=None):
        self.name = name
        self._caps = set(caps)
        self._resources = resources or []
        self._states = states or {}
        self.list_error = list_error
        self.state_error = state_error
        self.get_state_calls = []

    def supports(self, capability):
        return capability in self._caps

    def list_resources(self):
        if self.list_error:
            raise self.list_error
        return list(self._resources)

    def get_state(self, rid):
        self.get_state_calls.append(rid)
        if self.state_error:
            raise self.state_error
        return self._states.get(rid, PowerState.UNKNOWN)


class ClampTests(unittest.TestCase):
    def test_clamp_interval(self):
        self.assertEqual(clamp(10, INTERVAL_RANGE), 10)
        self.assertEqual(clamp(1, INTERVAL_RANGE), INTERVAL_RANGE[0])
        self.assertEqual(clamp(9999, INTERVAL_RANGE), INTERVAL_RANGE[1])
        self.assertEqual(clamp("x", INTERVAL_RANGE), INTERVAL_RANGE[0])
        self.assertEqual(clamp(None, INTERVAL_RANGE), INTERVAL_RANGE[0])
        self.assertEqual(DEFAULT_INTERVAL, 10)


class CycleTests(unittest.TestCase):
    def test_observes_state_via_get_state_and_caches(self):
        vm = _vm("v1", ["kvm"])
        kvm = FakeProvider("kvm", [CAP_POWER, CAP_STATE], [vm],
                           {"v1": PowerState.RUNNING})
        poller = StatePoller({"kvm": kvm}, interval=5)
        out = poller.cycle()
        self.assertEqual(out, {"v1": "running"})
        self.assertEqual(poller.snapshot(), {"v1": "running"})
        self.assertEqual(kvm.get_state_calls, ["v1"])

    def test_prefers_power_provider_over_state_only(self):
        # 资源同时挂 libvirt（power+state）与 ssh（仅 state）：只能由 libvirt 轮询，
        # ssh 的 TCP 冒烟不应被触发，避免无谓远程探活。
        vm = _vm("v1", ["kvm", "ssh"])
        kvm = FakeProvider("kvm", [CAP_POWER, CAP_STATE], [vm],
                           {"v1": PowerState.RUNNING})
        ssh = FakeProvider("ssh", [CAP_STATE], [vm],
                           {"v1": PowerState.STOPPED})
        poller = StatePoller({"kvm": kvm, "ssh": ssh})
        poller.cycle()
        self.assertEqual(poller.snapshot(), {"v1": "running"})
        self.assertEqual(kvm.get_state_calls, ["v1"])
        self.assertEqual(ssh.get_state_calls, [])

    def test_state_only_provider_used_without_power_channel(self):
        node = _vm("n1", ["ssh"])
        ssh = FakeProvider("ssh", [CAP_STATE], [node],
                           {"n1": PowerState.RUNNING})
        poller = StatePoller({"ssh": ssh})
        poller.cycle()
        self.assertEqual(poller.snapshot(), {"n1": "running"})

    def test_bulk_observed_state_skips_get_state(self):
        # docker list_resources 已回填 running 时直接复用，不再逐个 inspect。
        observed = _vm("c1", ["docker"])
        observed.state = PowerState.RUNNING
        docker = FakeProvider("docker", [CAP_POWER, CAP_STATE], [observed])
        poller = StatePoller({"docker": docker})
        poller.cycle()
        self.assertEqual(poller.snapshot(), {"c1": "running"})
        self.assertEqual(docker.get_state_calls, [])

    def test_on_change_fires_only_when_table_changes(self):
        vm = _vm("v1", ["kvm"])
        kvm = FakeProvider("kvm", [CAP_POWER, CAP_STATE], [vm],
                           {"v1": PowerState.RUNNING})
        events = []
        poller = StatePoller({"kvm": kvm},
                             on_change=lambda payload: events.append(payload))
        poller.cycle()  # 首帧：空表 -> 有状态，触发
        poller.cycle()  # 无变化，不触发
        kvm._states["v1"] = PowerState.STOPPED
        poller.cycle()  # 变化，再触发
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["states"], {"v1": "running"})
        self.assertEqual(events[1]["states"], {"v1": "shut off"})
        self.assertIn("ts", events[0])

    def test_provider_without_state_capability_skipped(self):
        vm = _vm("v1", ["p"])
        p = FakeProvider("p", [CAP_ACTION], [vm])
        poller = StatePoller({"p": p})
        self.assertEqual(poller.cycle(), {})
        self.assertEqual(p.get_state_calls, [])

    def test_list_error_skips_channel_but_keeps_others(self):
        good_vm = _vm("v1", ["kvm"])
        kvm = FakeProvider("kvm", [CAP_POWER, CAP_STATE], [good_vm],
                           {"v1": PowerState.RUNNING})
        broken = FakeProvider("broken", [CAP_STATE],
                              list_error=ProviderError("docker down"))
        poller = StatePoller({"kvm": kvm, "broken": broken})
        self.assertEqual(poller.cycle(), {"v1": "running"})

    def test_list_error_after_success_keeps_resource_as_unknown(self):
        vm = _vm("v1", ["kvm"])
        kvm = FakeProvider("kvm", [CAP_POWER, CAP_STATE], [vm],
                           {"v1": PowerState.RUNNING})
        events = []
        poller = StatePoller({"kvm": kvm},
                             on_change=lambda payload: events.append(payload))
        self.assertEqual(poller.cycle(), {"v1": "running"})
        kvm.list_error = ProviderError("temporary libvirt outage")
        self.assertEqual(poller.cycle(), {"v1": "unknown"})
        self.assertEqual(poller.snapshot(), {"v1": "unknown"})
        self.assertEqual(events[-1]["states"], {"v1": "unknown"})

    def test_get_state_error_degrades_to_unknown(self):
        vm = _vm("v1", ["kvm"])
        kvm = FakeProvider("kvm", [CAP_POWER, CAP_STATE], [vm],
                           state_error=ProviderError("virsh fail"))
        poller = StatePoller({"kvm": kvm})
        self.assertEqual(poller.cycle(), {"v1": "unknown"})

    def test_resource_bound_only_to_unknown_providers_ignored(self):
        # 资源挂的通道在 poller 装配表里不存在（装配异常的防御情形）。
        vm = _vm("v1", ["missing"])
        kvm = FakeProvider("kvm", [CAP_POWER, CAP_STATE], [])
        poller = StatePoller({"kvm": kvm})
        self.assertEqual(poller.cycle(), {})


class ThreadLifecycleTests(unittest.TestCase):
    def test_start_stop_thread_and_immediate_first_cycle(self):
        vm = _vm("v1", ["kvm"])
        kvm = FakeProvider("kvm", [CAP_POWER, CAP_STATE], [vm],
                           {"v1": PowerState.RUNNING})
        poller = StatePoller({"kvm": kvm}, interval=5)
        poller.start()
        self.assertTrue(poller.is_running())
        # 首轮在线程启动后立即执行，稍等即可见缓存。
        deadline = time.time() + 2
        while time.time() < deadline and not poller.snapshot():
            time.sleep(0.02)
        self.assertEqual(poller.snapshot(), {"v1": "running"})
        poller.stop()
        deadline = time.time() + 2
        while time.time() < deadline and poller.is_running():
            time.sleep(0.02)
        self.assertFalse(poller.is_running())

    def test_start_is_idempotent(self):
        poller = StatePoller({}, interval=5)
        poller.start()
        first = poller._thread
        poller.start()
        self.assertIs(poller._thread, first)
        poller.stop()


if __name__ == "__main__":
    unittest.main()
