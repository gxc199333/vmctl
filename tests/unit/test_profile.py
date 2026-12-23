"""profile 加载与启动期校验测试。"""
import json
import os
import tempfile
import unittest

from vmctl.model import ProfileError, ResourceKind
from vmctl.profile import Profile

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
COMPETITION = os.path.join(
    REPO_ROOT, "tests", "profiles", "competition-example", "profile.json")
MINIMAL_DOCKER = os.path.join(
    REPO_ROOT, "tests", "profiles", "minimal-docker", "profile.json")
RELEASE_EXAMPLE = os.path.join(REPO_ROOT, "profile.json.example")

VALID_BASE = {
    "version": 1,
    "providers": {"p": {"type": "shell"}},
    "groups": {"g1": ["r1"], "g2": ["r1"]},
    "resources": {"r1": {"kind": "node", "provider": "p",
                         "groups": ["g1", "g2"], "ip": "192.0.2.1"}},
    "actions": {
        "ps": {"label": "查看", "readonly": True, "kinds": ["node"],
               "run": {"args": ["echo", "hi"]}}},
}


def load_dict(data):
    return Profile(data)


def group_step(action="ps", group_name="g1", **extra):
    step = {"action": action, "target": group_name, "target_type": "group"}
    step.update(extra)
    return step


def resource_step(action="ps", rid="r1", **extra):
    step = {"action": action, "target": rid, "target_type": "resource"}
    step.update(extra)
    return step


def workflow_with_steps(steps):
    data = json.loads(json.dumps(VALID_BASE))
    data["workflows"] = {"wf": {"label": "w", "steps": steps}}
    return data


class ExampleProfileTests(unittest.TestCase):
    def test_competition_example_loads(self):
        prof = Profile.load(COMPETITION)
        # io + l1×2 + l2×3 + l3×3 + l4×3 = 12 个 vm，外加 node-a 节点，共 13 个资源
        self.assertEqual(len(prof.resources), 13)
        self.assertIn("io", prof.resources)
        self.assertTrue(prof.resources["io"].protected)
        # 六个分组：五个层级分组 + nodes 节点组
        self.assertEqual(set(prof.groups),
                         {"io", "l1", "l2", "l3", "l4", "nodes"})
        node_a = prof.resources["node-a"]
        self.assertEqual(node_a.kind, ResourceKind.NODE)
        self.assertEqual(node_a.provider, "shell")
        # 10 个声明式动作，全部显式选择 shell provider
        self.assertEqual(len(prof.actions), 10)
        self.assertTrue(all(a.providers == ["shell"]
                            for a in prof.actions.values()))
        # 轮次复位工作流：4 步（vm.revert 内置动作内含按需关机、回滚、恢复电源与验证，
        # 选组 app-reset，再加 agent / io-install 两个可选步骤）
        wf = prof.workflows["round-reset"]
        self.assertEqual(len(wf.steps), 4)
        optional = {s.action for s in wf.steps if s.optional}
        self.assertEqual(optional, {"agent", "io-install"})
        # 首步即内置回滚动作（连贯操作，不在工作流里拆开关机）
        self.assertEqual(wf.steps[0].action, "vm.revert")
        # 唯一必选步是 app-reset，带一个 group 组选择器，候选 l1-l4、默认 l1
        reset_steps = [s for s in wf.steps if s.action == "app-reset"]
        self.assertEqual(len(reset_steps), 1)
        reset_step = reset_steps[0]
        self.assertTrue(not reset_step.optional)
        self.assertEqual(reset_step.target_type, "group")
        group_params = [p for p in reset_step.params if p.source == "group"]
        self.assertEqual(len(group_params), 1)
        group_param = group_params[0]
        self.assertEqual(group_param.name, "reset_group")
        self.assertEqual(group_param.options, ["l1", "l2", "l3", "l4"])
        self.assertEqual(group_param.default, "l1")
        self.assertEqual(reset_step.target, group_param.default)
        # round-reset2：7 步，含 target_type=resource 的 node-deploy 单资源步与混合参数 l3 步
        wf2 = prof.workflows["round-reset2"]
        self.assertEqual(len(wf2.steps), 7)
        target_step = next(s for s in wf2.steps if s.target == "node-a")
        self.assertEqual(target_step.action, "node-deploy")
        self.assertEqual(target_step.target_type, "resource")
        self.assertEqual(
            prof.resolve_step_targets(target_step), [prof.resources["node-a"]])
        l3_step = next(s for s in wf2.steps
                       if s.target == "l3" and s.target_type == "group")
        self.assertEqual({p.source for p in l3_step.params},
                         {"resource", "static"})
        tag_param = next(p for p in l3_step.params if p.source == "static")
        self.assertEqual(tag_param.name, "tag")
        self.assertEqual(tag_param.options, ["stable", "canary"])
        # 动作级 static 参数：judge 的 required select、node-deploy 的 required text
        judge = prof.actions["judge"]
        level = judge.params[0]
        self.assertEqual(level.source, "static")
        self.assertEqual(level.name, "level")
        self.assertTrue(level.required)
        self.assertEqual(level.default, "l3")
        deploy = prof.actions["node-deploy"]
        self.assertEqual(deploy.kinds, [ResourceKind.NODE])
        version = deploy.params[0]
        self.assertEqual((version.ptype, version.name, version.required),
                         ("text", "version", True))
        # 处理规则只挂在声明的全局源上，其余源默认原样返回
        self.assertEqual(
            prof.log_sources["web"].processors,
            [{"type": "drop_lines_containing", "text": "[AUDIT]"}])
        self.assertEqual(prof.log_sources["opsagent"].processors, [])
        l2_targets = prof.resolve_log_targets(prof.log_views["l2"])
        l2_by_node = {r.id: [s.key for s in sources]
                      for r, sources in l2_targets}
        self.assertEqual(l2_by_node["io"], ["ioproxy", "judge", "notify"])
        self.assertNotIn("l2-win", l2_by_node)

    def test_release_example_reset_matches_real_reset_script(self):
        # profile.json.example 是交付模板：round-reset 必须保持 reset.sh 的
        # “Windows 可选复位 + Linux 重装/自检 + io 可选 judge/自检”语义。
        prof = Profile.load(RELEASE_EXAMPLE)
        wf = prof.workflows["round-reset"]
        self.assertEqual(
            [s.action for s in wf.steps],
            ["vm.revert", "app-reset", "node-check", "judge", "node-check"])
        win_revert, app_reset, linux_check, judge, io_check = wf.steps
        self.assertTrue(win_revert.optional)
        self.assertEqual(win_revert.switch_key, "win")
        self.assertEqual(win_revert.only_fields, {"os": "windows"})
        self.assertEqual(win_revert.target_type, "group")
        self.assertFalse(app_reset.optional)
        self.assertFalse(linux_check.optional)
        self.assertEqual(app_reset.target_type, "group")
        self.assertEqual(linux_check.target_type, "group")
        for step in (judge, io_check):
            self.assertTrue(step.optional)
            self.assertEqual(step.switch_key, "io")
            self.assertEqual(step.target_type, "resource")
            self.assertEqual(step.target, "io")
        self.assertEqual([p.name for p in judge.params], ["level"])
        self.assertEqual(judge.params[0].source, "static")
        # io 同时需要 libvirt（状态）与 ssh（judge/check）通道。
        self.assertIn("shell", prof.resources["io"].providers)

    def test_minimal_docker_loads(self):
        prof = Profile.load(MINIMAL_DOCKER)
        self.assertEqual(len(prof.resources), 2)
        restart = prof.actions["restart"]
        self.assertEqual(restart.providers, [])
        # restart 带 static select 参数 timeout，默认 10
        timeout = restart.params[0]
        self.assertEqual(timeout.source, "static")
        self.assertEqual(timeout.name, "timeout")
        self.assertEqual(timeout.options, ["10", "30", "60"])
        self.assertEqual(timeout.default, "10")

    def test_optional_defaults_false(self):
        data = workflow_with_steps([group_step(optional=True)])
        data["workflows"]["wf"]["steps"][0].pop("optional")
        prof = load_dict(data)
        self.assertFalse(prof.workflows["wf"].steps[0].optional)

    def test_optional_can_be_enabled(self):
        prof = load_dict(workflow_with_steps([group_step(optional=True)]))
        self.assertTrue(prof.workflows["wf"].steps[0].optional)

    def test_duplicate_optional_action_rejected(self):
        data = workflow_with_steps([
            group_step(group_name="g1", optional=True),
            group_step(group_name="g2", optional=True),
        ])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_shared_group_selector_across_steps_allowed(self):
        # 显式多阶段工作流（关机→回滚→开机）共享一个目标组选择器：
        # 同名 group 参数是工作流级共享输入，加载期放行，引擎各步读同一 argv switch。
        shared = [{"type": "select", "source": "group", "name": "reset_group",
                   "label": "目标组", "options": ["g1", "g2"]}]
        data = workflow_with_steps([
            group_step(action="ps", group_name="g1", params=shared),
            group_step(action="ps", group_name="g1", params=shared),
        ])
        prof = load_dict(data)
        names = [p.name for s in prof.workflows["wf"].steps for p in s.params]
        self.assertEqual(names, ["reset_group", "reset_group"])

    def test_duplicate_static_param_still_rejected(self):
        # 放宽仅限 group 选择器：static 参数同名仍会造成 argv 歧义，继续拒绝。
        static_p = [{"type": "select", "source": "static", "name": "mode",
                     "label": "模式", "options": ["a", "b"], "default": "a"}]
        data = workflow_with_steps([
            group_step(action="ps", group_name="g1", params=static_p),
            group_step(action="ps", group_name="g1", params=static_p),
        ])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_step_requires_target_and_target_type(self):
        # 缺 target：报错
        data = workflow_with_steps([
            {"action": "ps", "target_type": "group"}])
        with self.assertRaises(ProfileError):
            load_dict(data)
        # 缺 target_type：报错
        data = workflow_with_steps([{"action": "ps", "target": "g1"}])
        with self.assertRaises(ProfileError):
            load_dict(data)
        # 两者都不给：同样报错
        data = workflow_with_steps([{"action": "ps"}])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_target_type_illegal_value_rejected(self):
        data = workflow_with_steps([
            {"action": "ps", "target": "g1", "target_type": "cluster"}])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_resource_target_must_exist(self):
        data = workflow_with_steps([
            resource_step(rid="ghost")])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_group_target_must_exist(self):
        data = workflow_with_steps([
            {"action": "ps", "target": "ghost", "target_type": "group"}])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_same_named_group_and_resource_both_valid(self):
        # io 同时是组名与资源 id：靠 target_type 区分，两种目标均合法
        data = json.loads(json.dumps(VALID_BASE))
        data["groups"]["io"] = ["r1"]
        data["resources"]["io"] = {"kind": "node", "provider": "p",
                                   "groups": [], "ip": "192.0.2.2"}
        data["workflows"] = {"wf": {"steps": [
            {"action": "ps", "target": "io", "target_type": "group"},
            {"action": "ps", "target": "io", "target_type": "resource"},
        ]}}
        prof = load_dict(data)
        steps = prof.workflows["wf"].steps
        self.assertEqual(
            prof.resolve_step_targets(steps[0]), [prof.resources["r1"]])
        self.assertEqual(
            prof.resolve_step_targets(steps[1]), [prof.resources["io"]])

    def test_resource_step_rejects_only_kinds(self):
        data = workflow_with_steps([
            resource_step(only_kinds=["node"])])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_resource_step_resolves_to_single_resource(self):
        prof = load_dict(workflow_with_steps([resource_step()]))
        step = prof.workflows["wf"].steps[0]
        self.assertEqual(step.target_type, "resource")
        self.assertEqual(prof.resolve_step_targets(step),
                         [prof.resources["r1"]])

    def test_resource_selector_only_allowed_in_group_step(self):
        # resource 步里出现 resource 选择器：报错（选择器只能用于 group 步）
        data = workflow_with_steps([
            resource_step(params=[
                {"type": "select", "source": "resource",
                 "label": "选资源"}])])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_resource_selector_must_be_select(self):
        data = workflow_with_steps([group_step(params=[
            {"type": "text", "source": "resource", "name": "x"}])])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_action_rejects_source_resource_param(self):
        bad = json.loads(json.dumps(VALID_BASE))
        bad["actions"]["ps"]["params"] = [
            {"type": "select", "source": "resource", "name": "pick"}]
        with self.assertRaises(ProfileError):
            load_dict(bad)

    def test_group_selector_happy_path_and_default_normalization(self):
        # 合法组选择器：options 为已知组；缺 default 时规范化为 options[0]
        data = workflow_with_steps([group_step(params=[
            {"type": "select", "source": "group", "name": "pick",
             "label": "目标组", "options": ["g1", "g2"]}])])
        prof = load_dict(data)
        spec = prof.workflows["wf"].steps[0].params[0]
        self.assertEqual(spec.source, "group")
        self.assertEqual(spec.default, "g1")
        # 派生名：未给 name 时按 <target>_group
        data2 = workflow_with_steps([group_step(params=[
            {"type": "select", "source": "group", "options": ["g1", "g2"]}])])
        spec2 = load_dict(data2).workflows["wf"].steps[0].params[0]
        self.assertEqual(spec2.name, "g1_group")

    def test_group_selector_requires_options(self):
        data = workflow_with_steps([group_step(params=[
            {"type": "select", "source": "group", "name": "pick"}])])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_group_selector_rejects_unknown_group(self):
        # options 含不存在的组：加载期拒绝
        data = workflow_with_steps([group_step(params=[
            {"type": "select", "source": "group", "name": "pick",
             "options": ["g1", "nope"]}])])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_group_selector_default_target_must_be_candidate(self):
        # 步骤默认 target(g1) 不在组选择器候选内：拒绝，保证下拉默认与目标一致
        data = workflow_with_steps([group_step(params=[
            {"type": "select", "source": "group", "name": "pick",
             "options": ["g2"], "default": "g2"}])])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_group_selector_only_allowed_in_group_step(self):
        data = workflow_with_steps([
            resource_step(params=[
                {"type": "select", "source": "group", "name": "pick",
                 "options": ["g1"]}])])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_group_and_resource_selector_cannot_coexist(self):
        data = workflow_with_steps([group_step(params=[
            {"type": "select", "source": "group", "name": "grp",
             "options": ["g1", "g2"]},
            {"type": "select", "source": "resource", "label": "资源"}])])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_action_rejects_source_group_param(self):
        bad = json.loads(json.dumps(VALID_BASE))
        bad["actions"]["ps"]["params"] = [
            {"type": "select", "source": "group", "name": "pick",
             "options": ["g1"]}]
        with self.assertRaises(ProfileError):
            load_dict(bad)

    def test_static_param_requires_valid_identifier_name(self):
        # 缺 name
        bad = json.loads(json.dumps(VALID_BASE))
        bad["actions"]["ps"]["params"] = [
            {"type": "text", "source": "static", "label": "x"}]
        with self.assertRaises(ProfileError):
            load_dict(bad)
        # 非法标识符 name
        bad = json.loads(json.dumps(VALID_BASE))
        bad["actions"]["ps"]["params"] = [
            {"type": "text", "source": "static", "name": "bad-name"}]
        with self.assertRaises(ProfileError):
            load_dict(bad)

    def test_static_select_requires_options_and_valid_default(self):
        # select 缺非空 options
        bad = json.loads(json.dumps(VALID_BASE))
        bad["actions"]["ps"]["params"] = [
            {"type": "select", "source": "static", "name": "level"}]
        with self.assertRaises(ProfileError):
            load_dict(bad)
        # default 不在 options 内
        bad = json.loads(json.dumps(VALID_BASE))
        bad["actions"]["ps"]["params"] = [
            {"type": "select", "source": "static", "name": "level",
             "options": ["a", "b"], "default": "c"}]
        with self.assertRaises(ProfileError):
            load_dict(bad)

    def test_static_select_missing_default_normalized_to_first_option(self):
        # 未给 default：规范化为 options[0]
        ok = json.loads(json.dumps(VALID_BASE))
        ok["actions"]["ps"]["params"] = [
            {"type": "select", "source": "static", "name": "level",
             "options": ["a", "b"]}]
        param = load_dict(ok).actions["ps"].params[0]
        self.assertEqual(param.default, "a")
        # 显式空字符串 default 同样规范化为首项
        ok["actions"]["ps"]["params"][0]["default"] = ""
        param = load_dict(ok).actions["ps"].params[0]
        self.assertEqual(param.default, "a")

    def test_static_text_requires_non_empty_default(self):
        # text 参数缺 default：加载期拒绝（输入框必须有预填值）
        bad = json.loads(json.dumps(VALID_BASE))
        bad["actions"]["ps"]["params"] = [
            {"type": "text", "source": "static", "name": "note",
             "label": "备注"}]
        with self.assertRaises(ProfileError):
            load_dict(bad)
        # 显式空字符串 default 同样拒绝
        bad["actions"]["ps"]["params"][0]["default"] = ""
        with self.assertRaises(ProfileError):
            load_dict(bad)
        # 给了非空 default：正常加载并保留
        ok = json.loads(json.dumps(VALID_BASE))
        ok["actions"]["ps"]["params"] = [
            {"type": "text", "source": "static", "name": "note",
             "label": "备注", "default": "demo"}]
        param = load_dict(ok).actions["ps"].params[0]
        self.assertEqual(param.default, "demo")

    def test_resource_param_default_must_belong_to_group(self):
        data = workflow_with_steps([group_step(params=[
            {"type": "select", "source": "resource", "name": "pick",
             "default": "no-such-rid"}])])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_step_param_name_collision_rejected(self):
        # 下拉参数名与可选步骤的动作名（同为提交 key）冲突
        data = workflow_with_steps([
            group_step(group_name="g1", optional=True),
            group_step(group_name="g2", params=[
                {"type": "select", "source": "resource", "name": "ps"}]),
        ])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_step_param_name_derived_from_target_when_omitted(self):
        # profile 不写 name：按目标组（存于 target）派生为 <target>_target
        data = workflow_with_steps([group_step(params=[
            {"type": "select", "source": "resource",
             "label": "单资源选择"}])])
        step = load_dict(data).workflows["wf"].steps[0]
        param = step.params[0]
        self.assertEqual(param.name, "g1_target")
        self.assertEqual(param.label, "单资源选择")

    def test_node_kind_valid_host_invalid(self):
        # 重构后 node 是合法 kind，host 已删除
        ok = json.loads(json.dumps(VALID_BASE))
        load_dict(ok)  # 不抛异常
        bad = json.loads(json.dumps(VALID_BASE))
        bad["resources"]["r1"]["kind"] = "host"
        with self.assertRaises(ProfileError):
            load_dict(bad)

    def test_only_fields_filters_rendered_resource_fields(self):
        data = workflow_with_steps([
            group_step(only_fields={"os": "windows"})])
        data["resources"]["r1"]["os"] = "windows"
        prof = load_dict(data)
        resolved = prof.workflows["wf"].steps[0]
        self.assertEqual(resolved.only_fields, {"os": "windows"})
        self.assertEqual(prof.resolve_step_targets(resolved),
                         [prof.resources["r1"]])

        data["resources"]["r1"]["os"] = "linux"
        prof = load_dict(data)
        resolved = prof.workflows["wf"].steps[0]
        self.assertEqual(prof.resolve_step_targets(resolved), [])

    def test_only_fields_rejects_invalid_shape_and_resource_step(self):
        for bad_fields in ([], {"": "windows"}, {"os": ""}, {"os": 1}):
            with self.subTest(fields=bad_fields):
                data = workflow_with_steps([
                    group_step(only_fields=bad_fields)])
                with self.assertRaises(ProfileError):
                    load_dict(data)
        data = workflow_with_steps([
            resource_step(only_fields={"os": "windows"})])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_optional_key_allows_multiple_steps_to_share_switch(self):
        data = workflow_with_steps([
            group_step(group_name="g1", optional=True, optional_key="win"),
            group_step(group_name="g2", optional=True, optional_key="win"),
        ])
        prof = load_dict(data)
        self.assertEqual([s.switch_key for s in prof.workflows["wf"].steps],
                         ["win", "win"])

    def test_optional_key_validation_and_param_collision(self):
        with self.assertRaises(ProfileError):
            load_dict(workflow_with_steps([
                group_step(optional_key="win")]))
        with self.assertRaises(ProfileError):
            load_dict(workflow_with_steps([
                group_step(optional=True, optional_key="bad-key")]))
        static_p = [{"type": "select", "source": "static", "name": "win",
                     "options": ["a", "b"], "default": "a"}]
        data = workflow_with_steps([
            group_step(optional=True, optional_key="win"),
            group_step(group_name="g2", params=static_p),
        ])
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_example_profiles_contain_no_secret_fields(self):
        for path in (COMPETITION, MINIMAL_DOCKER):
            with open(path, encoding="utf-8") as fh:
                text = fh.read().lower()
            for banned in ("password", "passwd", "secret", "token"):
                self.assertNotIn(banned, text,
                                 "%s 出现敏感键 %s" % (path, banned))


class ValidationTests(unittest.TestCase):
    def test_bad_version(self):
        bad = dict(VALID_BASE, version=99)
        with self.assertRaises(ProfileError):
            load_dict(bad)

    def test_dangling_group_member(self):
        bad = json.loads(json.dumps(VALID_BASE))
        bad["groups"]["g1"].append("ghost")
        with self.assertRaises(ProfileError):
            load_dict(bad)

    def test_unknown_provider_reference(self):
        bad = json.loads(json.dumps(VALID_BASE))
        bad["resources"]["r1"]["provider"] = "missing"
        with self.assertRaises(ProfileError):
            load_dict(bad)

    def test_legacy_run_transport_rejected(self):
        bad = json.loads(json.dumps(VALID_BASE))
        bad["actions"]["ps"]["run"]["transport"] = "ssh"
        with self.assertRaises(ProfileError) as ctx:
            load_dict(bad)
        self.assertIn("run.transport", str(ctx.exception))
        self.assertIn("run.providers", str(ctx.exception))

    def test_unknown_log_processor_rejected(self):
        bad = json.loads(json.dumps(VALID_BASE))
        bad["log_sources"] = {
            "sources": {"s": {
                "type": "file", "path": "/x",
                "processors": [{"type": "nope"}]}},
            "views": {"v": {"targets": [
                {"groups": ["g1"], "sources": ["s"]}]}},
        }
        with self.assertRaises(ProfileError):
            load_dict(bad)

    def test_legacy_by_group_rejected(self):
        bad = json.loads(json.dumps(VALID_BASE))
        bad["log_sources"] = {"by_group": {}}
        with self.assertRaises(ProfileError):
            load_dict(bad)

    def test_workflow_unknown_action(self):
        bad = json.loads(json.dumps(VALID_BASE))
        bad["workflows"] = {"wf": {"steps": [
            {"action": "ghost", "target": "g1",
             "target_type": "group"}]}}
        with self.assertRaises(ProfileError):
            load_dict(bad)

    def test_inline_password_rejected(self):
        bad = json.loads(json.dumps(VALID_BASE))
        bad["providers"]["p"]["password"] = "plaintext"
        with self.assertRaises(ProfileError):
            load_dict(bad)

    def test_nested_token_rejected(self):
        bad = json.loads(json.dumps(VALID_BASE))
        bad["providers"]["p"]["auth"] = {"token": "abc"}
        with self.assertRaises(ProfileError):
            load_dict(bad)

    def test_load_nonexistent_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                Profile.load(os.path.join(tmp, "nope.json"))

    def test_sync_dirs_requires_local_root(self):
        # ssh 动作声明 sync_dirs，但 provider 未配 local_root：启动期 fail-close。
        bad = json.loads(json.dumps(VALID_BASE))
        bad["actions"]["ps"]["run"]["sync_dirs"] = ["conf"]
        with self.assertRaises(ProfileError):
            load_dict(bad)
        # 补上 local_root 即合法。
        ok = json.loads(json.dumps(bad))
        ok["providers"]["p"]["local_root"] = "/opt/repo"
        load_dict(ok)

    def test_relative_script_requires_local_root(self):
        bad = json.loads(json.dumps(VALID_BASE))
        bad["actions"]["ps"]["run"]["script"] = "deploy.sh"
        with self.assertRaises(ProfileError):
            load_dict(bad)
        ok = json.loads(json.dumps(bad))
        ok["providers"]["p"]["local_root"] = "/opt/repo"
        load_dict(ok)
        # 绝对脚本不依赖 local_root。
        absolute = json.loads(json.dumps(bad))
        absolute["actions"]["ps"]["run"]["script"] = os.path.abspath("deploy.sh")
        load_dict(absolute)

    def test_local_root_relative_to_profile_file(self):
        data = json.loads(json.dumps(VALID_BASE))
        data["providers"]["p"]["local_root"] = "repo"
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "profile.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            prof = Profile.load(path)
            self.assertEqual(
                prof.providers["p"]["local_root"], os.path.join(tmp, "repo"))

    def test_sync_dirs_rejects_blank_entry(self):
        bad = json.loads(json.dumps(VALID_BASE))
        bad["providers"]["p"]["local_root"] = "/opt/repo"
        bad["actions"]["ps"]["run"]["sync_dirs"] = ["conf", "  "]
        with self.assertRaises(ProfileError):
            load_dict(bad)

    def test_non_ssh_sync_dirs_not_subject_to_local_root_rule(self):
        # docker 等非 ssh/shell provider 不套用这里的 local_root 校验。
        ok = json.loads(json.dumps(VALID_BASE))
        ok["providers"]["p"]["type"] = "docker"
        ok["resources"]["r1"]["kind"] = "container"
        ok["actions"]["ps"]["kinds"] = ["container"]
        ok["actions"]["ps"]["run"]["sync_dirs"] = ["conf"]
        load_dict(ok)


class MultiProviderTests(unittest.TestCase):
    """资源多通道 provider 与动作 providers 白名单的解析与启动期校验。"""

    def _base(self):
        return {
            "version": 1,
            "providers": {
                "kvm": {"type": "kvm", "uri": "qemu:///system"},
                "ssh": {"type": "shell"},
            },
            "groups": {"g": ["lin", "win"]},
            "resources": {
                "lin": {"kind": "vm", "provider": ["kvm", "ssh"],
                        "groups": ["g"], "domain": "d1"},
                "win": {"kind": "vm", "provider": ["kvm"],
                        "groups": ["g"], "domain": "d2", "os": "windows"},
            },
            "actions": {
                "ssh-act": {"label": "ssh 动作", "kinds": ["vm"],
                            "run": {"providers": ["ssh"], "args": ["x"]}},
                "any-act": {"label": "不限通道", "kinds": ["vm"],
                            "run": {"args": ["y"]}},
            },
        }

    def test_string_provider_still_normalizes_to_list(self):
        # 向后兼容：单字符串 provider 归一化为单元素列表，首元素别名不变。
        data = json.loads(json.dumps(VALID_BASE))
        profile = load_dict(data)
        res = profile.resources["r1"]
        self.assertEqual(res.provider, "p")
        self.assertEqual(res.providers, ["p"])

    def test_resource_provider_list_parsed(self):
        profile = load_dict(self._base())
        lin = profile.resources["lin"]
        self.assertEqual(lin.provider, "kvm")          # 首元素别名
        self.assertEqual(lin.providers, ["kvm", "ssh"])
        self.assertTrue(lin.supports_provider("ssh"))
        self.assertFalse(profile.resources["win"].supports_provider("ssh"))

    def test_action_providers_parsed(self):
        profile = load_dict(self._base())
        self.assertEqual(profile.actions["ssh-act"].providers, ["ssh"])
        self.assertEqual(profile.actions["any-act"].providers, [])

    def test_supports_resource_combines_kind_and_provider(self):
        profile = load_dict(self._base())
        ssh_act = profile.actions["ssh-act"]
        # linux 节点同时满足 vm 类型与 ssh 通道
        self.assertTrue(ssh_act.supports_resource(profile.resources["lin"]))
        # windows 节点类型匹配但无 ssh 通道 → 不适用（下拉应过滤、工作流应跳过）
        self.assertFalse(ssh_act.supports_resource(profile.resources["win"]))
        # 不限制通道的动作对两者都适用
        any_act = profile.actions["any-act"]
        self.assertTrue(any_act.supports_resource(profile.resources["lin"]))
        self.assertTrue(any_act.supports_resource(profile.resources["win"]))

    def test_unknown_action_provider_rejected(self):
        bad = self._base()
        bad["actions"]["ssh-act"]["run"]["providers"] = ["ghost"]
        with self.assertRaises(ProfileError):
            load_dict(bad)

    def test_duplicate_resource_provider_rejected(self):
        bad = self._base()
        bad["resources"]["lin"]["provider"] = ["kvm", "kvm"]
        with self.assertRaises(ProfileError):
            load_dict(bad)

    def test_duplicate_action_provider_rejected(self):
        bad = self._base()
        bad["actions"]["ssh-act"]["run"]["providers"] = ["ssh", "ssh"]
        with self.assertRaises(ProfileError):
            load_dict(bad)

    def test_action_providers_with_no_matching_resource_rejected(self):
        # 动作要求一个无人挂载的通道 → 永远无可达目标，启动期拒绝
        bad = self._base()
        bad["providers"]["lonely"] = {"type": "shell"}
        bad["actions"]["ssh-act"]["run"]["providers"] = ["lonely"]
        with self.assertRaises(ProfileError):
            load_dict(bad)


class LogViewTargetTests(unittest.TestCase):
    def _data(self):
        data = json.loads(json.dumps(VALID_BASE))
        data["groups"]["g1"] = ["r1", "r2"]
        for rid in ("r2", "r3"):
            data["resources"][rid] = {
                "kind": "node", "provider": "p", "ip": "192.0.2.2"}
        data["log_sources"] = {
            "sources": {
                "s1": {"type": "file", "path": "/var/log/s1.log"},
                "s2": {"type": "file", "path": "/var/log/s2.log"},
            },
            "views": {"combined": {"label": "组合视图", "targets": [
                {"groups": ["g1"], "exclude_resources": ["r2"],
                 "sources": ["s1"]},
                {"resources": ["r2", "r3"], "sources": ["s2"]},
                {"resources": ["r1"], "sources": ["s2"]},
            ]}},
        }
        return data

    def test_groups_resources_excludes_and_source_merge(self):
        prof = load_dict(self._data())
        targets = prof.resolve_log_targets(prof.log_views["combined"])
        by_node = {r.id: [s.key for s in sources] for r, sources in targets}
        self.assertEqual(list(by_node), ["r1", "r2", "r3"])
        self.assertEqual(by_node["r1"], ["s1", "s2"])
        # r2 虽被第一个 selector 排除，仍可由第二个 selector 显式加入。
        self.assertEqual(by_node["r2"], ["s2"])
        self.assertEqual(by_node["r3"], ["s2"])
        self.assertEqual(prof.log_views["combined"].label, "组合视图")

    def test_dangling_view_references_rejected(self):
        mutations = (
            ("groups", ["missing-group"]),
            ("resources", ["missing-node"]),
            ("exclude_resources", ["missing-node"]),
            ("sources", ["missing-source"]),
        )
        for field, value in mutations:
            with self.subTest(field=field):
                data = self._data()
                target = data["log_sources"]["views"]["combined"]["targets"][0]
                target[field] = value
                if field == "resources":
                    target["groups"] = []
                with self.assertRaises(ProfileError):
                    load_dict(data)


class LogDefaultsTests(unittest.TestCase):
    """log_sources.defaults 轮询参数与 console 落盘配置的启动期校验。"""

    def _with_logs(self, defaults=None, source=None):
        data = json.loads(json.dumps(VALID_BASE))
        data["log_sources"] = {
            "defaults": defaults or {},
            "sources": {
                "s1": source or {"type": "file",
                                 "path": "/var/log/app.log"}},
            "views": {"v1": {"targets": [
                {"groups": ["g1"], "sources": ["s1"]}]}},
        }
        return data

    def test_valid_defaults_parsed_and_source_tail_falls_back(self):
        data = self._with_logs(
            defaults={"interval": 5, "keep_lines": 400, "tail_lines": 150})
        prof = load_dict(data)
        self.assertEqual(prof.log_defaults,
                         {"interval": 5, "keep_lines": 400, "tail_lines": 150})
        # 源未单独声明 tail_lines 时回落到 defaults.tail_lines
        self.assertEqual(prof.log_sources["s1"].tail_lines, 150)

    def test_source_tail_overrides_default(self):
        data = self._with_logs(defaults={"tail_lines": 150},
                               source={"type": "file", "path": "/x",
                                       "tail_lines": 300})
        prof = load_dict(data)
        self.assertEqual(prof.log_sources["s1"].tail_lines, 300)

    def test_interval_out_of_range_rejected(self):
        with self.assertRaises(ProfileError):
            load_dict(self._with_logs(defaults={"interval": 0}))
        with self.assertRaises(ProfileError):
            load_dict(self._with_logs(defaults={"interval": 61}))

    def test_keep_lines_out_of_range_rejected(self):
        with self.assertRaises(ProfileError):
            load_dict(self._with_logs(defaults={"keep_lines": 10}))
        with self.assertRaises(ProfileError):
            load_dict(self._with_logs(defaults={"keep_lines": 5001}))

    def test_non_integer_default_rejected(self):
        # 字符串数字与浮点都不接受，避免静默 int() 掩盖配置笔误
        with self.assertRaises(ProfileError):
            load_dict(self._with_logs(defaults={"interval": "4"}))
        with self.assertRaises(ProfileError):
            load_dict(self._with_logs(defaults={"keep_lines": 300.0}))

    def test_boolean_rejected_as_integer(self):
        with self.assertRaises(ProfileError):
            load_dict(self._with_logs(defaults={"interval": True}))

    def test_source_tail_out_of_range_rejected(self):
        data = self._with_logs(
            source={"type": "file", "path": "/x", "tail_lines": 5})
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_console_log_settings_default(self):
        prof = load_dict(json.loads(json.dumps(VALID_BASE)))
        self.assertEqual(prof.log_dir, "data/logs")
        self.assertTrue(prof.log_persist)

    def test_console_log_settings_explicit(self):
        data = json.loads(json.dumps(VALID_BASE))
        data["console"] = {"log_dir": "var/logs", "log_persist": False}
        prof = load_dict(data)
        self.assertEqual(prof.log_dir, "var/logs")
        self.assertFalse(prof.log_persist)

    def test_console_bad_log_persist_rejected(self):
        data = json.loads(json.dumps(VALID_BASE))
        data["console"] = {"log_persist": "yes"}
        with self.assertRaises(ProfileError):
            load_dict(data)

    def test_console_empty_log_dir_rejected(self):
        data = json.loads(json.dumps(VALID_BASE))
        data["console"] = {"log_dir": "  "}
        with self.assertRaises(ProfileError):
            load_dict(data)


if __name__ == "__main__":
    unittest.main()
