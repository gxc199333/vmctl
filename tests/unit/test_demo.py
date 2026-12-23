"""演示引擎测试：从 profile 结构派生，注入零等待与确定性时钟，不连真实环境。"""
import os
import unittest

from vmctl.demo import DEMO_RESET_CMD, DEMO_STATUS_CMD, DemoEngine
from vmctl.profile import Profile
from vmctl.tasks import TaskManager

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
COMP = os.path.join(ROOT, "tests", "profiles", "competition-example", "profile.json")
DOCKER = os.path.join(ROOT, "tests", "profiles", "minimal-docker", "profile.json")


class _Clock:
    def __init__(self):
        self.t = 0

    def now(self):
        self.t += 1
        return "2026-12-08T10:00:%02d" % (self.t % 60)


class DemoEngineTests(unittest.TestCase):
    def _engine(self, path):
        profile = Profile.load(path)
        manager = TaskManager(lambda task, mgr: 0)
        engine = DemoEngine(profile, manager,
                            sleep=lambda _dt: None, clock=_Clock().now)
        return profile, manager, engine

    def test_demo_groups_derive_from_profile_and_skip_empty(self):
        profile, _mgr, engine = self._engine(COMP)
        groups = engine.demo_groups()
        # 全部来自 profile 声明，且每个组至少含一个已声明资源
        self.assertTrue(groups)
        for group in groups:
            self.assertIn(group, profile.groups)
            self.assertTrue(
                any(rid in profile.resources
                    for rid in profile.groups[group]))

    def test_status_emits_unified_events_with_vm_key(self):
        profile, manager, engine = self._engine(COMP)
        task = {"id": "t1", "cmd": DEMO_STATUS_CMD, "argv": [],
                "title": "巡检", "readonly": True, "events": []}
        rc = engine.runner(task, manager)
        self.assertEqual(rc, 0)
        self.assertTrue(task["events"])
        # 统一事件契约：序列化后仍带 vm 键，且覆盖到 profile 资源
        seen_vm = {e["vm"] for e in task["events"]}
        sample = next(rid for rid in profile.resources)
        self.assertIn(sample, seen_vm)
        for event in task["events"]:
            self.assertTrue(
                set(event) >= {"ts", "cmd", "step", "vm", "state", "msg"})

    def test_reset_rotates_groups_and_cycles_three_phases(self):
        profile, manager, engine = self._engine(COMP)
        groups = engine.demo_groups()
        first_group, second_group = groups[0], groups[1 % len(groups)]
        task1 = {"id": "r1", "cmd": DEMO_RESET_CMD, "argv": [],
                 "title": "重置1", "readonly": False, "events": []}
        self.assertEqual(engine.runner(task1, manager), 0)
        steps = [e["step"] for e in task1["events"]]
        # 三段生命周期齐备，且目标是轮转命中的第一个组
        self.assertIn("poweroff", steps)
        self.assertIn("revert", steps)
        self.assertIn("start", steps)
        target_ids = set(profile.groups[first_group])
        touched = {e["vm"] for e in task1["events"]
                   if e["step"] in ("poweroff", "revert", "start")}
        self.assertTrue(touched <= target_ids and touched)
        # 第二轮轮到下一组
        task2 = {"id": "r2", "cmd": DEMO_RESET_CMD, "argv": [],
                 "title": "重置2", "readonly": False, "events": []}
        engine.runner(task2, manager)
        touched2 = {e["vm"] for e in task2["events"]
                    if e["step"] in ("poweroff", "revert", "start")}
        self.assertTrue(touched2 <= set(profile.groups[second_group]))

    def test_docker_profile_also_driven_generically(self):
        profile, manager, engine = self._engine(DOCKER)
        self.assertTrue(engine.demo_groups())
        task = {"id": "d1", "cmd": DEMO_STATUS_CMD, "argv": [],
                "title": "容器巡检", "readonly": True, "events": []}
        self.assertEqual(engine.runner(task, manager), 0)
        self.assertIn("web", {e["vm"] for e in task["events"]})

    def test_engine_contains_no_competition_vocabulary(self):
        # 引擎源码不得出现比赛场景字面量，保证通用性
        for rel in ("demo.py", "workflow.py"):
            with open(os.path.join(ROOT, "vmctl", rel), encoding="utf-8") as fh:
                source = fh.read()
            for banned in ("spectre", "Spectre", "sqli", "l1-1", "l2-win",
                           "NEST", "裁决"):
                self.assertNotIn(banned, source, rel)

    def test_workflow_task_runs_end_to_end_in_demo(self):
        # 工作流任务经 runner 分派到通用引擎，逐资源产出统一事件并成功收尾
        profile, manager, engine = self._engine(COMP)
        task = {"id": "w1", "cmd": "round-reset",
                "argv": ["round-reset", "--io-install", "true"],
                "title": "轮次复位", "readonly": False, "events": []}
        rc = engine.runner(task, manager)
        self.assertEqual(rc, 0)
        steps = {e["step"] for e in task["events"]}
        self.assertIn("workflow-plan", steps)
        self.assertIn("workflow-done", steps)
        self.assertIn("io-install", steps)  # 勾选可选步骤后被执行
        self.assertNotIn("workflow-fail", steps)
        # 动作级事件由引擎统一发出，且覆盖到真实资源 id（步骤规划事件的 vm 是组名，需排除）
        action_names = {a for wf in profile.workflows.values()
                        for s in wf.steps for a in [s.action]}
        touched = {e["vm"] for e in task["events"]
                   if e["step"] in action_names}
        self.assertTrue(touched and touched <= set(profile.resources))

    def test_workflow_unknown_name_reports_fail(self):
        profile, manager, engine = self._engine(COMP)
        task = {"id": "w2", "cmd": "no-such-flow", "argv": ["no-such-flow"],
                "title": "x", "readonly": False, "events": []}
        self.assertEqual(engine.runner(task, manager), 1)
        self.assertTrue(any(e["state"] == "fail" for e in task["events"]))

    def test_single_builtin_action_replays_phase_events_in_demo(self):
        # 单资源内置动作在演示模式产出与真实引擎同形的分阶段事件，不触达 provider
        profile, manager, engine = self._engine(COMP)
        target = next(rid for rid, r in profile.resources.items()
                      if r.kind.value == "vm"
                      and any(profile.providers[p]["type"] == "kvm"
                              for p in r.providers))
        task = {"id": "b1", "cmd": "vm.snapshot",
                "argv": ["vm.snapshot", target],
                "title": "新建快照", "readonly": False, "events": []}
        self.assertEqual(engine.runner(task, manager), 0)
        steps = [e["step"] for e in task["events"]]
        # 关机 → 建快照 → 开机三阶段齐备，且都落在目标资源上
        self.assertIn("vm.power-off", steps)
        self.assertIn("vm.snapshot", steps)
        self.assertIn("vm.power-on", steps)
        self.assertTrue(all(e["vm"] == target
                            for e in task["events"] if e["step"].startswith("vm.")))

    def test_builtin_action_on_incapable_resource_fails_in_demo(self):
        # 仅 ssh 通道的 node 无电源/快照能力，演示模式同样 fail-close
        profile, manager, engine = self._engine(COMP)
        node = next(rid for rid, r in profile.resources.items()
                    if r.kind.value == "node")
        task = {"id": "b2", "cmd": "vm.revert",
                "argv": ["vm.revert", node],
                "title": "回滚", "readonly": False, "events": []}
        self.assertEqual(engine.runner(task, manager), 1)
        self.assertEqual(task["events"][-1]["state"], "fail")

    def test_docker_workflow_runs_in_demo(self):
        profile, manager, engine = self._engine(DOCKER)
        task = {"id": "w3", "cmd": "recreate-app",
                "argv": ["recreate-app"], "title": "重建",
                "readonly": False, "events": []}
        rc = engine.runner(task, manager)
        self.assertEqual(rc, 0)
        action_names = {s.action for wf in profile.workflows.values()
                        for s in wf.steps}
        touched = {e["vm"] for e in task["events"]
                   if e["step"] in action_names}
        self.assertEqual(touched, {"web", "cache"})


if __name__ == "__main__":
    unittest.main()
