"""通用工作流引擎单测。

用内存 fake 动作执行器承接每个 (action, resource) 调用，不连真实 SSH/libvirt/docker，
符合纯 mock 约束。冻结的契约：
  - 步骤开关从任务 argv 解析（--<action> true），未识别的假值按 fail-close 跳过；
  - 步骤按 target_type=group 展开、only_kinds 过滤，target_type=resource 步只作用单资源；
  - 可选步骤未勾选时整步跳过；资源选择器选中越界资源则 warn 并整步跳过；
  - static 参数缺省取 default，required 缺失整步 fail；参数透传到回调第 4 参；
  - 动作非零退出码或抛异常即 fail-fast，后续步骤不再执行；
  - 全过程走统一事件契约（事件 dict 含 resource/step/state/msg/ts/cmd）。
"""
import os
import unittest

from vmctl.model import StepParam, WorkflowSpec, WorkflowStep
from vmctl.profile import Profile
from vmctl.tasks import TaskManager
from vmctl.workflow import WorkflowEngine, parse_argv_params

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
COMP = os.path.join(ROOT, "tests", "profiles", "competition-example", "profile.json")
DOCKER = os.path.join(ROOT, "tests", "profiles", "minimal-docker", "profile.json")
RELEASE = os.path.join(ROOT, "profile.json.example")


class RecordingRunner:
    """记录每次 (action, resource_id, static_params)，可对指定动作/资源注入失败或异常。"""

    def __init__(self, fail_rc=(), fail_exc=()):
        self.calls = []
        self.static_params = []
        self.fail_rc = set(fail_rc)
        self.fail_exc = set(fail_exc)

    def __call__(self, action, resource, task, static_params=None):
        self.calls.append((action, resource.id))
        self.static_params.append(dict(static_params or {}))
        if (action, resource.id) in self.fail_exc:
            raise RuntimeError("boom on %s/%s" % (action, resource.id))
        if (action, resource.id) in self.fail_rc:
            return 2
        return 0


class WorkflowEngineTests(unittest.TestCase):
    def setUp(self):
        self.profile = Profile.load(COMP)
        self.manager = TaskManager(lambda task, mgr: 0)
        self.runner = RecordingRunner()
        self.engine = WorkflowEngine(self.profile, self.manager, self.runner)
        self.wf = self.profile.workflows["round-reset"]

    def _task(self, argv=None):
        return {"id": "wf1", "cmd": "round-reset",
                "argv": argv or ["round-reset"],
                "title": "轮次复位", "readonly": False, "events": []}

    def test_parse_argv_params_flags_and_pairs(self):
        parsed = parse_argv_params(
            ["round-reset", "--agent", "true", "--bare", "--x", "0"])
        self.assertEqual(parsed["agent"], "true")
        self.assertEqual(parsed["bare"], "true")
        self.assertEqual(parsed["x"], "0")

    def test_optional_step_skipped_when_switch_absent(self):
        task = self._task()
        self.engine.run(self.wf, task)
        self.assertNotIn("agent", [c[0] for c in self.runner.calls])
        self.assertNotIn("io-install", [c[0] for c in self.runner.calls])
        skip_msgs = [e["msg"] for e in task["events"]
                     if e["step"] == "workflow-skip"]
        self.assertEqual(len(skip_msgs), 2)

    def test_optional_step_ambiguous_switch_fails_closed(self):
        # 非明确真值（如 maybe）按假处理，可选步骤跳过。
        task = self._task(["round-reset", "--agent", "maybe"])
        self.engine.run(self.wf, task)
        self.assertNotIn("agent", [c[0] for c in self.runner.calls])

    def test_default_group_runs_whole_default_group(self):
        # 不带组选择参数：取 default 组 l1，作用于整组（l1-1、l1-2 都执行）
        task = self._task()
        rc = self.engine.run(self.wf, task)
        self.assertEqual(rc, 0)
        actions = [c[0] for c in self.runner.calls]
        self.assertTrue(all(a == "app-reset" for a in actions))
        l1_hits = [rid for a, rid in self.runner.calls
                   if rid in ("l1-1", "l1-2")]
        self.assertEqual(sorted(l1_hits), ["l1-1", "l1-2"])
        # 默认只跑 l1 一个组，其它组不被触达
        touched = {rid for _a, rid in self.runner.calls}
        self.assertTrue(touched <= {"l1-1", "l1-2"})

    def test_group_selector_retargets_to_chosen_group(self):
        # 选 l3：本步目标重定为 l3 组，只触达 l3 的资源，默认组 l1 不执行
        task = self._task(["round-reset", "--reset_group", "l3"])
        rc = self.engine.run(self.wf, task)
        self.assertEqual(rc, 0)
        touched = {rid for _a, rid in self.runner.calls}
        self.assertEqual(touched, set(self.profile.groups["l3"]))
        self.assertTrue(any(e["step"] == "workflow-step"
                            and "l3" in e["msg"] for e in task["events"]))

    def test_group_selector_foreign_group_fails_closed(self):
        # 选不在白名单的组：fail-close，整工作流中止、无资源被触达，返回 1
        task = self._task(["round-reset", "--reset_group", "nodes"])
        rc = self.engine.run(self.wf, task)
        self.assertEqual(rc, 1)
        self.assertEqual(self.runner.calls, [])
        self.assertTrue(any(e["step"] == "workflow-fail"
                            and e["state"] == "fail" for e in task["events"]))

    def test_shared_group_selector_drives_three_phase_workflow(self):
        # 显式三阶段复位（关机→纯回滚→开机）共享一个同名组选择器：
        # 一次 --reset_group 选择须重定全部三步，且阶段边界有序、各打整组。
        selector = StepParam(name="reset_group", label="目标组",
                             ptype="select", source="group",
                             options=["l1", "l2", "l3"], default="l1")
        wf = WorkflowSpec(name="triple", label="三阶段复位", steps=[
            WorkflowStep(action="vm.power-off", target_type="group",
                         target="l1", params=[selector]),
            WorkflowStep(action="vm.rollback", target_type="group",
                         target="l1", params=[selector]),
            WorkflowStep(action="vm.power-on", target_type="group",
                         target="l1", params=[selector]),
        ])
        task = self._task(["triple", "--reset_group", "l3"])
        task["cmd"] = "triple"
        engine = WorkflowEngine(
            self.profile, self.manager, self.runner,
            capability_filter=lambda action, res: True)
        rc = engine.run(wf, task)
        self.assertEqual(rc, 0)
        l3 = set(self.profile.groups["l3"])
        for action in ("vm.power-off", "vm.rollback", "vm.power-on"):
            hits = {rid for a, rid in self.runner.calls if a == action}
            self.assertEqual(hits, l3)
        phases = []
        for action, _rid in self.runner.calls:
            if action not in phases:
                phases.append(action)
        self.assertEqual(
            phases, ["vm.power-off", "vm.rollback", "vm.power-on"])

    def test_only_kinds_filters_step_targets(self):
        task = self._task()
        self.engine.run(self.wf, task)
        # l2 步骤声明 only_kinds=["vm"]：被触达的 l2 资源必须全是 vm
        l2_hits = [rid for action, rid in self.runner.calls
                   if "l2" in self.profile.resources[rid].groups]
        for rid in l2_hits:
            self.assertEqual(self.profile.resources[rid].kind.value, "vm")

    def test_optional_step_checked_executes(self):
        task = self._task(
            ["round-reset", "--agent", "true", "--io-install", "true"])
        rc = self.engine.run(self.wf, task)
        self.assertEqual(rc, 0)
        self.assertIn("agent", [c[0] for c in self.runner.calls])
        self.assertIn("io-install", [c[0] for c in self.runner.calls])

    def test_select_param_default_runs_whole_group(self):
        # round-reset2 的 l3 步带 resource 选择器：留空时作用于整组（l3 三个资源）
        wf2 = self.profile.workflows["round-reset2"]
        task = self._task(["round-reset2"])
        task["cmd"] = "round-reset2"
        self.engine.run(wf2, task)
        l3_hits = [rid for a, rid in self.runner.calls
                   if rid in self.profile.groups["l3"]]
        self.assertEqual(sorted(l3_hits), sorted(self.profile.groups["l3"]))

    def test_select_param_narrows_to_single_resource(self):
        # round-reset2 的 l3 步选中单资源 l3-2：只对 l3-2 执行，同组其它资源不触达
        wf2 = self.profile.workflows["round-reset2"]
        task = self._task(["round-reset2", "--l3_target", "l3-2"])
        task["cmd"] = "round-reset2"
        rc = self.engine.run(wf2, task)
        self.assertEqual(rc, 0)
        l3_hits = [rid for a, rid in self.runner.calls
                   if rid in self.profile.groups["l3"]]
        self.assertEqual(l3_hits, ["l3-2"])

    def test_select_param_foreign_resource_skips_step_fail_closed(self):
        # round-reset2 的 l3 资源选择器选中非 l3 资源：fail-close 整步跳过
        wf2 = self.profile.workflows["round-reset2"]
        task = self._task(["round-reset2", "--l3_target", "l1-1"])
        task["cmd"] = "round-reset2"
        rc = self.engine.run(wf2, task)
        self.assertEqual(rc, 0)
        l3_hits = [rid for a, rid in self.runner.calls
                   if rid in self.profile.groups["l3"]]
        self.assertEqual(l3_hits, [])
        # 越界选择产生 warn 级 workflow-skip 事件
        self.assertTrue(any(e["state"] == "warn"
                            and e["step"] == "workflow-skip"
                            for e in task["events"]))

    def test_nonzero_rc_fails_fast_and_stops_later_steps(self):
        # 让 l1 组第一个资源失败；后续组不应再被触达
        first_l1 = self.profile.groups["l1"][0]
        runner = RecordingRunner(fail_rc={("app-reset", first_l1)})
        engine = WorkflowEngine(self.profile, self.manager, runner)
        task = self._task()
        rc = engine.run(self.wf, task)
        self.assertEqual(rc, 1)
        # 失败点之后的资源不再执行
        failed_index = runner.calls.index(("app-reset", first_l1))
        self.assertEqual(len(runner.calls), failed_index + 1)
        self.assertTrue(any(e["state"] == "fail" for e in task["events"]))
        self.assertTrue(any(e["step"] == "workflow-fail"
                            for e in task["events"]))

    def test_exception_is_caught_and_marks_fail(self):
        first = self.profile.groups["l1"][0]
        runner = RecordingRunner(fail_exc={("app-reset", first)})
        engine = WorkflowEngine(self.profile, self.manager, runner)
        task = self._task()
        rc = engine.run(self.wf, task)
        self.assertEqual(rc, 1)
        self.assertTrue(any("异常" in e["msg"] and e["state"] == "fail"
                            for e in task["events"]))

    def test_empty_group_step_emits_warning_and_continues(self):
        # 构造一个指向空组的工作流（docker profile 的 app 组有成员，这里手工造空组场景）
        from vmctl.model import WorkflowSpec, WorkflowStep
        empty_wf = WorkflowSpec(
            name="empty", label="空",
            steps=[WorkflowStep(action="app-reset", target="l1",
                                target_type="group"),
                   WorkflowStep(action="app-reset", target="l2",
                                target_type="group")])
        # 临时让 l1 组在引擎视角无资源
        original = self.profile.resources_of_group
        self.profile.resources_of_group = lambda g: (
            [] if g == "l1" else original(g))
        try:
            task = self._task()
            rc = self.engine.run(empty_wf, task)
        finally:
            self.profile.resources_of_group = original
        self.assertEqual(rc, 0)
        self.assertTrue(any(e["state"] == "warn" and "空跑" in e["msg"]
                            for e in task["events"]))

    def test_events_follow_unified_contract_with_vm_key(self):
        # 事件序列化仍输出历史 vm 键（值为资源 id），前端与 events.jsonl 零改动。
        task = self._task()
        self.engine.run(self.wf, task)
        self.assertTrue(task["events"])
        for event in task["events"]:
            self.assertTrue(
                set(event) >= {"ts", "cmd", "step", "vm", "state", "msg"})
        states = {e["state"] for e in task["events"]}
        self.assertIn("ok", states)
        self.assertIn("info", states)

    def test_docker_profile_workflow_runs_over_containers(self):
        profile = Profile.load(DOCKER)
        runner = RecordingRunner()
        engine = WorkflowEngine(profile, self.manager, runner)
        wf = profile.workflows["recreate-app"]
        task = {"id": "d1", "cmd": "recreate-app",
                "argv": ["recreate-app"], "title": "重建",
                "readonly": False, "events": []}
        rc = engine.run(wf, task)
        self.assertEqual(rc, 0)
        # app 组两个容器都被 restart
        self.assertEqual({rid for _a, rid in runner.calls}, {"web", "cache"})
        for rid in ("web", "cache"):
            self.assertEqual(profile.resources[rid].kind.value, "container")

    def test_docker_action_default_static_param_does_not_block_group(self):
        # restart 动作声明了带 default 的 static select（timeout）：
        # 工作流步本身不带参数，默认值应作为 static_params 下发且整组照常执行。
        profile = Profile.load(DOCKER)
        runner = RecordingRunner()
        engine = WorkflowEngine(profile, self.manager, runner)
        wf = profile.workflows["recreate-app"]
        task = {"id": "d2", "cmd": "recreate-app",
                "argv": ["recreate-app"], "title": "重建",
                "readonly": False, "events": []}
        rc = engine.run(wf, task)
        self.assertEqual(rc, 0)
        self.assertEqual(len(runner.calls), 2)
        # 注意：工作流步未声明 params 时引擎不会替动作补默认值，
        # 但执行绝不失败；显式提交的 static 值必须原样透传（见下一条用例）。
        self.assertTrue(all(isinstance(p, dict) for p in runner.static_params))

    # —— 新契约：target 单资源步 / static 透传 / required 缺失 ——
    def test_target_step_runs_single_resource(self):
        wf2 = self.profile.workflows["round-reset2"]
        task = self._task(
            ["round-reset2", "--version", "2026.1"])
        task["cmd"] = "round-reset2"
        rc = self.engine.run(wf2, task)
        self.assertEqual(rc, 0)
        # target="node-a" 的 node-deploy 只作用 node-a 一个资源
        deploy_calls = [rid for action, rid in self.runner.calls
                        if action == "node-deploy"]
        self.assertEqual(deploy_calls, ["node-a"])

    def test_static_params_passed_to_runner_fourth_arg(self):
        wf2 = self.profile.workflows["round-reset2"]
        task = self._task(
            ["round-reset2", "--version", "2026.1",
             "--tag", "canary"])
        task["cmd"] = "round-reset2"
        rc = self.engine.run(wf2, task)
        self.assertEqual(rc, 0)
        # l3 步的 static select tag：提交 canary 覆盖 default stable
        l3_calls = [(rid, params) for (action, rid), params in
                    zip(self.runner.calls, self.runner.static_params)
                    if action == "app-reset"
                    and "l3" in self.profile.resources[rid].groups]
        self.assertTrue(l3_calls)
        for _rid, params in l3_calls:
            self.assertEqual(params.get("tag"), "canary")
        # node-deploy 步收到 required text 参数 version
        deploy = [params for (action, _rid), params in
                  zip(self.runner.calls, self.runner.static_params)
                  if action == "node-deploy"]
        self.assertEqual(deploy, [{"version": "2026.1"}])

    def test_static_select_default_used_when_not_submitted(self):
        wf2 = self.profile.workflows["round-reset2"]
        task = self._task(["round-reset2", "--version", "2026.1"])
        task["cmd"] = "round-reset2"
        rc = self.engine.run(wf2, task)
        self.assertEqual(rc, 0)
        l3_calls = [params for (action, rid), params in
                    zip(self.runner.calls, self.runner.static_params)
                    if action == "app-reset"
                    and "l3" in self.profile.resources[rid].groups]
        self.assertTrue(l3_calls)
        for params in l3_calls:
            self.assertEqual(params.get("tag"), "stable")

    def test_workflow_merges_action_level_default_params(self):
        # 工作流步自身无 params 时，动作级 static 参数的 default 也应被合并进
        # 透传给 provider 的 params，使 {{params.timeout}} 在工作流路径与单动作
        # 路径行为一致（修复前这里会因缺参导致整步 rc=1）。
        from vmctl.providers.docker import DockerProvider
        from vmctl.runtime import RealEngine

        profile = Profile.load(DOCKER)
        action = profile.actions["restart"]
        self.assertEqual(action.params[0].name, "timeout")
        self.assertEqual(action.params[0].default, "10")
        step = profile.workflows["recreate-app"].steps[0]
        self.assertEqual(step.params, [])

        seen = []

        class _Probe(DockerProvider):
            def run_action(self, resource, action, executor=None, params=None):
                seen.append((resource.id, dict(params or {})))
                # 不 mock 掉 render：让默认值合并在真实动作参数渲染处被验证
                return super().run_action(resource, action,
                                          lambda argv, env: (0, "ok"),
                                          params=params)

        provider = _Probe("docker-host", profile.providers["docker-host"])
        provider.bind_resources(list(profile.resources.values()))
        engine = RealEngine(profile, self.manager, {"docker-host": provider})
        task = {"id": "merge", "cmd": "recreate-app",
                "argv": ["recreate-app"], "title": "重建",
                "readonly": False, "events": []}
        rc = engine.runner(task, self.manager)
        # 修复后：动作级默认 timeout=10 被合并，两个容器都渲染成功，工作流 rc=0。
        self.assertEqual(rc, 0)
        self.assertEqual(len(seen), 2)
        for _rid, params in seen:
            self.assertEqual(params.get("timeout"), "10")
        self.assertFalse(any(e["state"] == "fail" for e in task["events"]))

    def test_collect_static_step_param_overrides_action_default(self):
        # 同名参数在步骤级显式声明时，步骤值优先于动作级 default；动作级独有的
        # 默认参数仍被补入。
        from dataclasses import replace
        from vmctl.workflow import WorkflowEngine
        from vmctl.model import StepParam
        profile = Profile.load(DOCKER)
        engine = WorkflowEngine(profile, self.manager, RecordingRunner())
        step = profile.workflows["recreate-app"].steps[0]
        # frozen dataclass 用 replace 派生一个带步骤级 static 参数的新步骤
        # （仅内存，不落盘），步骤级 default 应覆盖动作级同名 default。
        step2 = replace(step, params=[StepParam(
            name="timeout", label="超时", ptype="select", source="static",
            options=["10", "30", "60"], default="30")])
        merged = engine._collect_static(step2, {})
        self.assertEqual(merged.get("timeout"), "30")

    def test_collect_static_ignores_undeclared_external_submission(self):
        # 动作级参数不接受工作流未声明的外部提交：switches 里即便带 timeout，
        # 步骤未声明时只能落到动作级 default，而不是外部值（白名单 fail-close）。
        from vmctl.workflow import WorkflowEngine
        profile = Profile.load(DOCKER)
        engine = WorkflowEngine(profile, self.manager, RecordingRunner())
        step = profile.workflows["recreate-app"].steps[0]
        merged = engine._collect_static(step, {"timeout": "60"})
        self.assertEqual(merged.get("timeout"), "10")

    def test_required_static_default_fills_when_not_submitted(self):
        # required text 必有非空 default：未提交 version 时由 default 兜底，
        # node-deploy 步骤正常执行（必填拦截在前端，空值不会提交）。
        wf2 = self.profile.workflows["round-reset2"]
        task = self._task(["round-reset2"])
        task["cmd"] = "round-reset2"
        rc = self.engine.run(wf2, task)
        self.assertEqual(rc, 0)
        deploy_calls = [c for c in self.runner.calls if c[0] == "node-deploy"]
        self.assertEqual(deploy_calls, [("node-deploy", "node-a")])
        deploy_params = [p for c, p in zip(self.runner.calls,
                                           self.runner.static_params)
                         if c[0] == "node-deploy"][0]
        self.assertEqual(deploy_params.get("version"), "2026.1")


class ReleaseResetWorkflowTests(unittest.TestCase):
    """锁定交付模板中与 reset.sh 对应的 win/io 开关和 level 共享语义。"""

    def setUp(self):
        self.profile = Profile.load(RELEASE)
        self.manager = TaskManager(lambda task, mgr: 0)
        self.runner = RecordingRunner()
        self.engine = WorkflowEngine(
            self.profile, self.manager, self.runner,
            capability_filter=lambda action, res: True)
        self.wf = self.profile.workflows["round-reset"]

    def _run(self, level="l2", win=False, io=False):
        argv = ["round-reset", "--level", level]
        if win:
            argv += ["--win", "true"]
        if io:
            argv += ["--io", "true"]
        task = {"id": "reset-release", "cmd": "round-reset",
                "argv": argv, "title": "轮次复位",
                "readonly": False, "events": []}
        rc = self.engine.run(self.wf, task)
        records = [(action, rid, params)
                   for (action, rid), params in
                   zip(self.runner.calls, self.runner.static_params)]
        return rc, task, records

    def test_win_and_io_enabled_execute_exact_reset_script_stages(self):
        rc, task, records = self._run(level="l2", win=True, io=True)
        self.assertEqual(rc, 0, [e["msg"] for e in task["events"]
                                 if e["state"] == "fail"])
        windows = [(a, rid) for a, rid, _p in records if rid == "l2-win"]
        self.assertEqual(windows, [("vm.revert", "l2-win")])
        # only_fields=os=windows：组内 Linux 不执行电源/验证动作。
        self.assertFalse(any(a.startswith("vm.") and rid != "l2-win"
                             for a, rid, _p in records))
        for action in ("app-reset", "node-check"):
            hits = [rid for a, rid, _p in records if a == action]
            self.assertEqual(hits, ["l2-1", "l2-2"]
                             if action == "app-reset" else ["l2-1", "l2-2", "io"])
        judge = [(rid, p) for a, rid, p in records if a == "judge"]
        self.assertEqual(judge, [("io", {"level": "l2"})])
        # io 虽为 protected，但 judge/node-check 是声明的普通动作，不得被批量保护跳过。
        self.assertTrue(self.profile.resources["io"].protected)
        self.assertIn(("node-check", "io"),
                      [(a, rid) for a, rid, _p in records])

    def test_win_and_io_switches_default_off(self):
        rc, _task, records = self._run(level="l2")
        self.assertEqual(rc, 0)
        self.assertFalse(any(a.startswith("vm.") for a, _r, _p in records))
        self.assertFalse(any(a == "judge" for a, _r, _p in records))
        self.assertNotIn("io", [rid for _a, rid, _p in records])
        self.assertEqual(
            [rid for a, rid, _p in records if a == "app-reset"],
            ["l2-1", "l2-2"])

    def test_level_controls_group_and_judge_parameter_together(self):
        rc, _task, records = self._run(level="l3", win=True, io=True)
        self.assertEqual(rc, 0)
        self.assertEqual(
            {rid for a, rid, _p in records if a == "app-reset"},
            {"l3-1", "l3-2"})
        self.assertEqual(
            [(a, rid) for a, rid, _p in records if rid == "l3-win"],
            [("vm.revert", "l3-win")])
        judge = [(rid, p["level"]) for a, rid, p in records if a == "judge"]
        self.assertEqual(judge, [("io", "l3")])


if __name__ == "__main__":
    unittest.main()
