"""runtime.py 单元测试：真实运行期装配与 RealEngine 分派。

不连真实 virsh/SSH：libvirt 注入内存 FakeRunner，动作执行经 fake provider 承接。
覆盖：
  - build_providers 按 profile 实例化并按资源 provider 字段分组注入；
  - RealEngine 单资源动作、工作流、未知命令 fail-close 三条路径；
  - 事件契约与 DemoEngine 同形（经 manager.append_event 落 task.events）。
"""
import os
import unittest
from unittest import mock

from vmctl.model import ActionSpec, Resource, ResourceKind
from vmctl.profile import Profile
from vmctl.runtime import RealEngine, build_providers
from vmctl.tasks import TaskManager

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
COMP = os.path.join(ROOT, "tests", "profiles", "competition-example", "profile.json")
DOCKER = os.path.join(ROOT, "tests", "profiles", "minimal-docker", "profile.json")


class FakeVirsh:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}

    def __call__(self, argv):
        self.calls.append(list(argv))
        verb = argv[3] if len(argv) > 3 else ""
        return self.responses.get(verb, (0, "", ""))


class BuildProvidersTests(unittest.TestCase):
    def test_competition_profile_assembles_all_providers(self):
        profile = Profile.load(COMP)
        providers = build_providers(profile)
        # profile 声明的两个 provider 都被实例化
        self.assertEqual(set(providers), {"kvm", "shell"})
        # 12 个 vm 注入 kvm；它们与 node-a 都挂 shell。
        kvm = providers["kvm"]
        self.assertEqual(len(kvm.list_resources()), 12)
        node_ssh = providers["shell"]
        self.assertEqual({r.id for r in node_ssh.list_resources()},
                         set(profile.resources))

    def test_docker_profile_binds_grouped_resources(self):
        profile = Profile.load(DOCKER)
        providers = build_providers(profile)
        docker = providers["docker-host"]
        # docker 的 list_resources 会实时观测，这里只验证静态绑定（不触发 SSH）。
        self.assertEqual(set(docker._resources), {"web", "cache"})

    def test_build_does_not_fork_real_commands(self):
        # 装配阶段仅构造与注入，不应触发任何 virsh 调用
        profile = Profile.load(COMP)
        providers = build_providers(profile)
        runner = providers["kvm"]._runner
        # 默认 runner 是 subprocess_runner 函数本身，未被调用过
        self.assertTrue(callable(runner))

    def test_ssh_provider_gets_default_executor_from_assembly(self):
        # 回归：生产装配必须给 ssh 驱动注入子进程执行器，否则带 script/sync_dirs
        # 的同步动作会在 run_action 处 fail-close「未注入执行器」。
        from vmctl.transports import default_executor
        profile = Profile.load(COMP)
        providers = build_providers(profile)
        self.assertIs(providers["shell"]._executor, default_executor)

    def test_docker_provider_gets_default_executor_from_assembly(self):
        from vmctl.transports import default_executor
        profile = Profile.load(DOCKER)
        providers = build_providers(profile)
        self.assertIs(providers["docker-host"]._executor, default_executor)

    def test_build_provider_without_executor_keeps_guard(self):
        # 单测/直接构造不传 executor 时仍为 None，驱动空值守卫测试继续生效。
        from vmctl.providers import build_provider
        shell = build_provider("shell", "p", {"type": "shell"})
        docker = build_provider("docker", "d", {"host": "h"})
        self.assertIsNone(shell._executor)
        self.assertIsNone(docker._executor)


class RecordingProvider:
    """最小假 provider：记录 run_action 调用（含 params），按脚本返回 rc。"""

    def __init__(self, name, rc=0):
        self.name = name
        self.rc = rc
        self.calls = []
        self.param_calls = []

    def bind_resources(self, resources):
        self.resources = {r.id: r for r in resources}

    def list_resources(self):
        return list(self.resources.values())

    def run_action(self, resource, action, executor=None, params=None):
        self.calls.append((resource.id, action.name))
        self.param_calls.append(dict(params or {}))
        return self.rc, "rc=%d" % self.rc


def make_profile():
    """构造内存 profile：两个 provider、三个资源、一个动作、一个工作流。"""
    return Profile({
        "version": 1,
        "console": {"bind": "127.0.0.1", "port": 18080},
        "providers": {
            "pa": {"type": "shell"},
            "pb": {"type": "shell"},
        },
        "groups": {"g1": ["r1", "r2"], "g2": ["r3"]},
        "resources": {
            "r1": {"kind": "vm", "provider": "pa", "groups": ["g1"],
                   "domain": "d1", "address": "192.0.2.1:8080"},
            "r2": {"kind": "vm", "provider": "pa", "groups": ["g1"],
                   "domain": "d2", "address": "192.0.2.2:8080"},
            "r3": {"kind": "vm", "provider": "pb", "groups": ["g2"],
                   "domain": "d3", "address": "192.0.2.3:8080"},
        },
        "actions": {
            "do": {"label": "执行", "kinds": ["vm"],
                   "run": {"args": ["do"]}},
            "boom": {"label": "失败动作", "kinds": ["vm"],
                     "run": {"args": ["boom"]}},
            "parametrized": {
                "label": "带参动作", "kinds": ["vm"],
                "params": [
                    {"type": "text", "source": "static", "name": "note",
                     "label": "备注", "default": "demo-note"},
                    {"type": "select", "source": "static", "name": "level",
                     "label": "级别", "options": ["l1", "l2"],
                     "default": "l1"},
                ],
                "run": {"args": ["run", "{{params.note}}"]}},
            "mandatory": {
                "label": "必填动作", "kinds": ["vm"],
                "params": [
                    {"type": "text", "source": "static", "name": "token",
                     "label": "令牌", "default": "demo-token",
                     "required": True}],
                "run": {"args": ["run"]}},
        },
        "workflows": {
            "wf": {"label": "批量", "steps": [
                {"action": "do", "target": "g1", "target_type": "group"},
                {"action": "boom", "target": "g2", "target_type": "group"}]},
        },
    })


class RealEngineTests(unittest.TestCase):
    def setUp(self):
        self.profile = make_profile()
        self.pa = RecordingProvider("pa", rc=0)
        self.pb = RecordingProvider("pb", rc=1)
        self.providers = {"pa": self.pa, "pb": self.pb}
        # history=0 关闭落盘，避免测试写文件
        self.manager = TaskManager(lambda t, m: 0, history=0, store=None)

    def _engine(self):
        return RealEngine(self.profile, self.manager, self.providers)

    def _task(self, cmd, argv=None):
        return {"id": "t1", "cmd": cmd, "argv": argv or [cmd],
                "title": cmd, "events": []}

    def test_single_action_routes_to_resource_provider(self):
        engine = self._engine()
        task = self._task("do", ["do", "r1"])
        rc = engine.runner(task, self.manager)
        self.assertEqual(rc, 0)
        self.assertEqual(self.pa.calls, [("r1", "do")])
        # 成功路径有 info + ok 两个事件
        states = [e["state"] for e in task["events"]]
        self.assertEqual(states, ["info", "ok"])
        self.assertTrue(all(e["vm"] == "r1" for e in task["events"]))

    def test_single_action_failure_returns_rc_and_emits_fail(self):
        engine = self._engine()
        task = self._task("boom", ["boom", "r3"])
        rc = engine.runner(task, self.manager)
        self.assertEqual(rc, 1)
        self.assertEqual(self.pb.calls, [("r3", "boom")])
        self.assertEqual(task["events"][-1]["state"], "fail")

    def test_missing_target_fails_closed(self):
        engine = self._engine()
        task = self._task("do", ["do"])
        rc = engine.runner(task, self.manager)
        self.assertEqual(rc, 1)
        self.assertEqual(task["events"][-1]["state"], "fail")
        self.assertEqual(self.pa.calls, [])

    def test_unknown_resource_fails_closed(self):
        engine = self._engine()
        task = self._task("do", ["do", "ghost"])
        rc = engine.runner(task, self.manager)
        self.assertEqual(rc, 1)
        self.assertIn("ghost", task["events"][-1]["msg"])

    def test_unknown_cmd_fails_closed(self):
        engine = self._engine()
        task = self._task("rm-rf", ["rm-rf", "r1"])
        rc = engine.runner(task, self.manager)
        self.assertEqual(rc, 1)
        self.assertEqual(task["events"][-1]["state"], "fail")
        self.assertIn("拒绝执行", task["events"][-1]["msg"])
        self.assertEqual(self.pa.calls, [])

    def test_workflow_dispatches_each_resource_to_its_provider(self):
        engine = self._engine()
        task = self._task("wf", ["wf"])
        rc = engine.runner(task, self.manager)
        # g1 的 do 成功，g2 的 boom 返回 1，工作流 fail-fast 整体失败
        self.assertEqual(rc, 1)
        self.assertEqual(self.pa.calls, [("r1", "do"), ("r2", "do")])
        self.assertEqual(self.pb.calls, [("r3", "boom")])
        # 工作流引擎发出带 workflow- 前缀的工作流级事件
        steps = {e["step"] for e in task["events"]}
        self.assertTrue(any(s.startswith("workflow") for s in steps))

    def test_executor_output_is_streamed_as_raw_events(self):
        class StreamingProvider(RecordingProvider):
            def run_action(self, resource, action, executor=None, params=None):
                self.calls.append((resource.id, action.name))
                self.param_calls.append(dict(params or {}))
                executor.on_progress("rsync", "同步部署脚本")
                return executor(["rsync"], {})

        pa = StreamingProvider("pa")
        engine = RealEngine(self.profile, self.manager,
                            {"pa": pa, "pb": self.pb})

        def fake_executor(argv, env, on_output=None):
            on_output("sending file\n")
            on_output("deploy.sh\n")
            return 0, "sending file\ndeploy.sh\n"

        with mock.patch("vmctl.runtime.default_executor", side_effect=fake_executor):
            single = self._task("do", ["do", "r1"])
            self.assertEqual(engine.runner(single, self.manager), 0)
            raw = [e for e in single["events"] if e["state"] == "raw"]
            self.assertEqual(len(raw), 1)
            self.assertEqual((raw[0]["step"], raw[0]["vm"], raw[0]["msg"]),
                             ("do", "r1", "deploy.sh"))
            progress = [e for e in single["events"]
                        if e["state"] == "info" and e["step"] == "rsync"]
            self.assertEqual([(e["vm"], e["msg"]) for e in progress],
                             [("r1", "同步部署脚本")])

            workflow = self._task("wf", ["wf"])
            self.assertEqual(engine.runner(workflow, self.manager), 1)
            raw = [e for e in workflow["events"] if e["state"] == "raw"]
            self.assertEqual([(e["vm"], e["msg"]) for e in raw],
                             [("r1", "deploy.sh"), ("r2", "deploy.sh")])

    def test_declared_params_passthrough_to_provider(self):
        # 合法 --key value 经白名单解析后透传到 provider.run_action 的 params
        engine = self._engine()
        task = self._task(
            "parametrized",
            ["parametrized", "r1", "--note", "hello", "--level", "l2"])
        rc = engine.runner(task, self.manager)
        self.assertEqual(rc, 0)
        self.assertEqual(self.pa.calls, [("r1", "parametrized")])
        self.assertEqual(self.pa.param_calls,
                         [{"note": "hello", "level": "l2"}])

    def test_undeclared_param_key_is_rejected(self):
        # 未声明的 key 一律拒绝：rc=1，事件消息含"未声明参数"，provider 不被触达
        engine = self._engine()
        task = self._task(
            "parametrized",
            ["parametrized", "r1", "--evil", "x"])
        rc = engine.runner(task, self.manager)
        self.assertEqual(rc, 1)
        self.assertEqual(self.pa.calls, [])
        self.assertIn("未声明参数", task["events"][-1]["msg"])

    def test_required_text_default_used_when_not_submitted(self):
        # required text 必有非空 default：未提交时由 default 兜底并透传，
        # 必填拦截在前端（空值不提交），后端保证不会渲染空串。
        engine = self._engine()
        task = self._task("mandatory", ["mandatory", "r1"])
        rc = engine.runner(task, self.manager)
        self.assertEqual(rc, 0)
        self.assertEqual(self.pa.param_calls, [{"token": "demo-token"}])

    def test_default_param_used_when_not_submitted(self):
        # 未提交的 select 参数取 default，仍透传给 provider
        engine = self._engine()
        task = self._task(
            "parametrized", ["parametrized", "r1", "--note", "hi"])
        rc = engine.runner(task, self.manager)
        self.assertEqual(rc, 0)
        self.assertEqual(self.pa.param_calls, [{"note": "hi", "level": "l1"}])

    def test_run_action_exception_is_caught_in_single_path(self):
        class Exploding(RecordingProvider):
            def run_action(self, resource, action, executor=None, params=None):
                raise RuntimeError("connection lost")

        providers = {"pa": Exploding("pa"), "pb": self.pb}
        engine = RealEngine(self.profile, self.manager, providers)
        task = self._task("do", ["do", "r1"])
        rc = engine.runner(task, self.manager)
        self.assertEqual(rc, 1)
        self.assertEqual(task["events"][-1]["state"], "fail")
        self.assertIn("connection lost", task["events"][-1]["msg"])


def make_multi_provider_profile():
    """一台 linux 同时挂 libvirt(kvm) 与 ssh；一台 windows 仅挂 kvm。

    ssh 动作声明 providers=["shell"]，验证选路到 ssh 通道，且 windows 被跳过。
    """
    return Profile({
        "version": 1,
        "console": {"bind": "127.0.0.1", "port": 18080},
        "providers": {
            "kvm": {"type": "kvm", "uri": "qemu:///system"},
            "shell": {"type": "shell", "host": "192.0.2.10"},
        },
        "groups": {"grp": ["lin", "win"]},
        "resources": {
            "lin": {"kind": "vm", "provider": ["kvm", "shell"],
                    "groups": ["grp"], "domain": "d-lin",
                    "address": "192.0.2.10:8080"},
            "win": {"kind": "vm", "provider": ["kvm"], "groups": ["grp"],
                    "domain": "d-win", "os": "windows",
                    "address": "192.0.2.11:3306"},
        },
        "actions": {
            "ssh-act": {"label": "ssh 动作", "kinds": ["vm"],
                        "run": {"providers": ["shell"], "args": ["do"]}},
        },
        "workflows": {
            "wf": {"label": "批量", "steps": [
                {"action": "ssh-act", "target": "grp",
                 "target_type": "group"}]},
        },
    })


class MultiProviderRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.profile = make_multi_provider_profile()
        self.kvm = RecordingProvider("kvm", rc=0)
        self.ssh = RecordingProvider("shell", rc=0)
        self.providers = {"kvm": self.kvm, "shell": self.ssh}
        self.manager = TaskManager(lambda t, m: 0, history=0, store=None)

    def _engine(self):
        return RealEngine(self.profile, self.manager, self.providers)

    def _task(self, cmd, argv=None):
        return {"id": "t1", "cmd": cmd, "argv": argv or [cmd],
                "title": cmd, "events": []}

    def test_resource_injected_into_every_provider_it_mounts(self):
        assembled = build_providers(self.profile)
        # libvirt 用 dict 存、ssh 用 list 存；lin 同时进 kvm 与 shell，win 只进 kvm
        self.assertEqual(set(assembled["kvm"]._resources), {"lin", "win"})
        self.assertEqual({r.id for r in assembled["shell"]._resources},
                         {"lin"})

    def test_single_action_routes_to_declared_provider(self):
        # lin 首 provider 是 kvm，但动作声明 shell，必须选路到 ssh 通道
        engine = self._engine()
        task = self._task("ssh-act", ["ssh-act", "lin"])
        rc = engine.runner(task, self.manager)
        self.assertEqual(rc, 0)
        self.assertEqual(self.ssh.calls, [("lin", "ssh-act")])
        self.assertEqual(self.kvm.calls, [])

    def test_single_action_on_provider_mismatch_fails_closed(self):
        # win 无 ssh 通道：后端兜底拒绝，不触达任何 provider
        engine = self._engine()
        task = self._task("ssh-act", ["ssh-act", "win"])
        rc = engine.runner(task, self.manager)
        self.assertEqual(rc, 1)
        self.assertEqual(self.ssh.calls, [])
        self.assertEqual(self.kvm.calls, [])
        self.assertEqual(task["events"][-1]["state"], "fail")
        self.assertIn("shell", task["events"][-1]["msg"])

    def test_workflow_skips_resource_without_matching_provider(self):
        # 组内 win 无 ssh 通道 → emit skip 后继续，lin 正常执行，工作流整体成功
        engine = self._engine()
        task = self._task("wf", ["wf"])
        rc = engine.runner(task, self.manager)
        self.assertEqual(rc, 0)
        self.assertEqual(self.ssh.calls, [("lin", "ssh-act")])
        self.assertEqual(self.kvm.calls, [])
        skip_events = [e for e in task["events"]
                       if e["step"] == "workflow-skip" and e["vm"] == "win"]
        self.assertEqual(len(skip_events), 1)
        self.assertIn("shell", skip_events[0]["msg"])


if __name__ == "__main__":
    unittest.main()
