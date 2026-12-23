"""控制台 HTTP 契约测试：直接驱动无端口 ConsoleApp，不起真实 socket。"""
import json
import os
import tempfile
import unittest
from unittest import mock

from vmctl.profile import Profile
from vmctl.server import TOKEN_ENV, ConsoleApp, HttpError
from vmctl.tasks import TaskManager

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
COMP = os.path.join(ROOT, "tests", "profiles", "competition-example", "profile.json")


class ConsoleAppTests(unittest.TestCase):
    def setUp(self):
        self.profile = Profile.load(COMP)
        self.manager = TaskManager(lambda task, mgr: 0)
        self.app = ConsoleApp(self.profile, self.manager)

    def _get(self, path, headers=None, ip="127.0.0.1"):
        return self.app.handle_request("GET", path, headers or {}, b"", ip)

    def _post(self, path, payload, headers=None, ip="127.0.0.1"):
        body = json.dumps(payload).encode("utf-8")
        return self.app.handle_request("POST", path, headers or {}, body, ip)

    def _json_body(self, result):
        _status, _headers, data = result
        return json.loads(data.decode("utf-8"))

    def test_config_is_self_described_from_profile(self):
        status, _h, data = self._get("/api/config")
        self.assertEqual(status, 200)
        payload = json.loads(data)
        # 动作/组/工作流全部来自 profile，不内置场景字面量
        self.assertEqual({g["name"] for g in payload["groups"]},
                         set(self.profile.groups))
        self.assertEqual({a["name"] for a in payload["actions"]},
                         set(self.profile.actions))
        self.assertTrue(all("kinds" in a for a in payload["actions"]))
        self.assertIn("log_views", payload)
        self.assertIn("l2", payload["log_views"])
        # 默认真实模式：前端据此隐藏离线演示工具卡。
        self.assertFalse(payload["demo"])

    def test_config_reports_default_route_host_ip(self):
        with mock.patch("vmctl.server.default_route_ipv4",
                        return_value="172.18.3.148"):
            payload = self._json_body(self._get("/api/config"))
        self.assertEqual(payload["host_ip"], "172.18.3.148")

    def test_config_demo_flag_reflects_construction(self):
        demo_app = ConsoleApp(self.profile, self.manager, demo=True)
        status, _h, data = demo_app.handle_request(
            "GET", "/api/config", {}, b"", "127.0.0.1")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(data)["demo"])

    def test_resources_payload_normalizes_model(self):
        payload = self._json_body(self._get("/api/resources"))
        self.assertEqual(len(payload["resources"]),
                         len(self.profile.resources))
        sample = payload["resources"][0]
        self.assertTrue(
            set(sample) >= {"id", "kind", "provider", "groups", "state"})

    def test_resources_payload_merges_state_poller_snapshot(self):
        # 真实模式下静态 state 恒为 unknown；轮询缓存应覆盖展示状态，
        # 未缓存到的资源回落静态值，不能整条丢失。
        rid = next(iter(self.profile.resources))

        class _StubPoller:
            def snapshot(self_inner):
                return {rid: "running"}

        app = ConsoleApp(self.profile, self.manager,
                         state_poller=_StubPoller())
        status, _h, data = app.handle_request(
            "GET", "/api/resources", {}, b"", "127.0.0.1")
        self.assertEqual(status, 200)
        by_id = {r["id"]: r for r in json.loads(data)["resources"]}
        self.assertEqual(by_id[rid]["state"], "running")
        other = next(r for r_id, r in by_id.items() if r_id != rid)
        self.assertEqual(other["state"], "unknown")

    def test_unknown_route_returns_404_json(self):
        status, _h, _d = self._get("/api/nope")
        self.assertEqual(status, 404)

    def test_bad_json_body_rejected(self):
        status, _h, _d = self.app.handle_request(
            "POST", "/api/tasks", {}, b"not-json", "127.0.0.1")
        self.assertEqual(status, 400)

    # —— 鉴权 ——
    def test_no_token_allows_loopback_but_denies_remote(self):
        self.assertEqual(self._get("/api/config", ip="127.0.0.1")[0], 200)
        self.assertEqual(self._get("/api/config", ip="10.0.0.9")[0], 401)
        # 静态资源不要求鉴权
        self.assertNotEqual(
            self._get("/index.html", ip="10.0.0.9")[0], 401)

    def test_token_required_when_configured(self):
        app = ConsoleApp(self.profile, self.manager, token="secret")
        # 无令牌即便回环也拒绝
        self.assertEqual(
            app.handle_request("GET", "/api/config", {}, b"", "127.0.0.1")[0],
            401)
        # 自定义头通过
        ok = app.handle_request(
            "GET", "/api/config", {"X-Vmctl-Token": "secret"}, b"",
            "10.0.0.9")
        self.assertEqual(ok[0], 200)
        # Bearer 头通过
        ok2 = app.handle_request(
            "GET", "/api/config",
            {"Authorization": "Bearer secret"}, b"", "10.0.0.9")
        self.assertEqual(ok2[0], 200)
        # 错误令牌拒绝
        bad = app.handle_request(
            "GET", "/api/config", {"X-Vmctl-Token": "wrong"}, b"",
            "10.0.0.9")
        self.assertEqual(bad[0], 401)

    # —— 任务提交/白名单 ——
    def test_submit_unknown_action_forbidden(self):
        status, _h, data = self._post("/api/tasks",
                                      {"action": "rm-rf-root", "target": "x"})
        self.assertEqual(status, 403)
        self.assertIn("未在白名单声明", json.loads(data)["error"])

    def test_submit_whitelisted_action_creates_task(self):
        action = next(iter(self.profile.actions))
        status, _h, data = self._post(
            "/api/tasks", {"action": action, "target": "l1-1"})
        self.assertEqual(status, 202)
        tid = json.loads(data)["task_id"]
        # 任务可经详情接口读回，argv 以白名单动作为首
        detail = self._json_body(self._get("/api/tasks/%s" % tid))
        self.assertEqual(detail["argv"][0], action)

    def test_submit_missing_action_is_bad_request(self):
        status, _h, _d = self._post("/api/tasks", {"target": "x"})
        self.assertEqual(status, 400)

    # —— 内置能力动作 vm.* ——
    def test_config_exposes_builtin_catalog_and_resource_capabilities(self):
        payload = self._json_body(self._get("/api/config"))
        names = {a["name"] for a in payload["builtin_actions"]}
        self.assertEqual(
            names,
            {"vm.power-on", "vm.power-off", "vm.restart",
             "vm.snapshot", "vm.revert", "vm.verify"})
        # 资源视图按 provider 能力静态推导可用内置动作
        resources = {r["id"]: r for r in
                     self._json_body(self._get("/api/resources"))["resources"]}
        # 挂 kvm(libvirt) 的 linux vm 有全部电源/快照动作
        self.assertIn("vm.snapshot", resources["l1-1"]["builtin_actions"])
        # 仅挂 ssh 的 node 无任何 vm.* 动作
        self.assertEqual(resources["node-a"]["builtin_actions"], [])

    def test_submit_builtin_action_on_capable_resource_accepted(self):
        status, _h, data = self._post(
            "/api/tasks", {"action": "vm.snapshot", "target": "l1-1"})
        self.assertEqual(status, 202)
        tid = json.loads(data)["task_id"]
        detail = self._json_body(self._get("/api/tasks/%s" % tid))
        self.assertEqual(detail["argv"], ["vm.snapshot", "l1-1"])

    def test_submit_builtin_action_on_capable_group_accepted(self):
        status, _h, data = self._post(
            "/api/tasks", {"action": "vm.power-on", "target": "l1"})
        self.assertEqual(status, 202)
        tid = json.loads(data)["task_id"]
        detail = self._json_body(self._get("/api/tasks/%s" % tid))
        self.assertEqual(detail["argv"], ["vm.power-on", "l1"])

    def test_submit_builtin_action_without_target_rejected(self):
        status, _h, _d = self._post(
            "/api/tasks", {"action": "vm.power-off"})
        self.assertEqual(status, 400)

    def test_submit_builtin_action_on_incapable_resource_forbidden(self):
        # node-a 只有 ssh 通道，无电源/快照能力 → 403，不进队列
        status, _h, data = self._post(
            "/api/tasks", {"action": "vm.revert", "target": "node-a"})
        self.assertEqual(status, 403)
        self.assertIn("不支持内置动作", json.loads(data)["error"])

    def test_cancel_running_task_conflicts(self):
        # 只读任务立即执行，构造一个已结束任务取消应得 409
        action = next(iter(self.profile.actions))
        created = json.loads(self._post(
            "/api/tasks", {"action": action, "target": "x",
                           "readonly": True})[2])
        import time as _t
        _t.sleep(0.1)
        status, _h, _d = self._post(
            "/api/tasks/%s/cancel" % created["task_id"], {})
        self.assertEqual(status, 409)

    def test_cancel_unknown_task_404_or_409(self):
        status, _h, _d = self._post("/api/tasks/nope/cancel", {})
        self.assertIn(status, (404, 409))

    def test_cancel_route_passes_real_task_id_not_literal_cancel(self):
        # 回归保护：/api/tasks/<id>/cancel 必须把 <id> 传给 manager，
        # 而不是把末段字面量 "cancel" 当任务 id。
        seen = []
        original = self.manager.cancel

        def spy(tid):
            seen.append(tid)
            return original(tid)

        self.manager.cancel = spy
        try:
            self._post("/api/tasks/abc-123/cancel", {})
        finally:
            self.manager.cancel = original
        self.assertEqual(seen, ["abc-123"])

    def test_cancel_route_also_accepts_id_without_suffix(self):
        seen = []
        original = self.manager.cancel

        def spy(tid):
            seen.append(tid)
            return original(tid)

        self.manager.cancel = spy
        try:
            self._post("/api/tasks/xyz-9", {})
        finally:
            self.manager.cancel = original
        self.assertEqual(seen, ["xyz-9"])

    # —— 工作流（M4）——
    def _demo_app(self):
        from vmctl.demo import DemoEngine
        manager = TaskManager(lambda task, mgr: 0)
        engine = DemoEngine(self.profile, manager, sleep=lambda _d: None)
        manager._runner = engine.runner
        return ConsoleApp(self.profile, manager), manager

    def test_workflow_visible_in_config(self):
        payload = self._json_body(self._get("/api/config"))
        wf = {w["name"]: w for w in payload["workflows"]}
        self.assertIn("round-reset", wf)
        spec = wf["round-reset"]
        self.assertTrue(spec["steps"])
        # 视图不再含顶层 params；参数随每个 step 的 params 列表输出
        self.assertNotIn("params", spec)
        optional = {s["action"] for s in spec["steps"] if s["optional"]}
        self.assertEqual(optional, {"agent", "io-install"})
        # 内置能力动作（vm.*）作为工作流步骤，target_type=group 带组选择器
        first = spec["steps"][0]
        self.assertEqual(first["action"], "vm.revert")
        self.assertEqual(first["target"], "l1")
        # 新增编排元数据始终自描述，旧 profile 缺省为空串/空映射。
        self.assertEqual(first["only_fields"], {})
        self.assertIn("optional_key", first)
        self.assertIn("label", first)
        self.assertEqual(first["target_type"], "group")
        self.assertNotIn("group", first)
        selector = first["params"][0]
        self.assertEqual(selector["name"], "revert_group")
        self.assertEqual(selector["source"], "group")
        self.assertEqual(selector["type"], "select")
        self.assertEqual(selector["options"], ["l1", "l2", "l3", "l4"])
        self.assertEqual(selector["default"], "l1")
        # 回滚（内含开关机）后接 profile 动作 app-reset
        step_actions = [s["action"] for s in spec["steps"]]
        self.assertEqual(step_actions[0], "vm.revert")
        self.assertIn("app-reset", step_actions)
        # 无参数的可选步骤，params 为空列表
        agent_step = next(s for s in spec["steps"] if s["action"] == "agent")
        self.assertEqual(agent_step["params"], [])
        # round-reset2：target_type=resource 单资源步 + 混合参数步（static options 为字符串列表）
        spec2 = wf["round-reset2"]
        deploy_step = next(s for s in spec2["steps"]
                           if s["action"] == "node-deploy")
        self.assertEqual(deploy_step["target"], "node-a")
        self.assertEqual(deploy_step["target_type"], "resource")
        self.assertNotIn("group", deploy_step)
        version = deploy_step["params"][0]
        self.assertEqual(version["name"], "version")
        self.assertTrue(version["required"])
        l3_step = next(s for s in spec2["steps"]
                       if s["target"] == "l3" and s["target_type"] == "group")
        sources = {p["source"] for p in l3_step["params"]}
        self.assertEqual(sources, {"resource", "static"})
        tag = next(p for p in l3_step["params"] if p["source"] == "static")
        self.assertEqual(tag["options"], ["stable", "canary"])
        self.assertEqual(tag["default"], "stable")

    def test_action_view_exposes_static_params(self):
        payload = self._json_body(self._get("/api/config"))
        actions = {a["name"]: a for a in payload["actions"]}
        # 每个动作视图都带 params 列表，键名是 type 而非 ptype
        self.assertTrue(all("params" in a for a in payload["actions"]))
        judge = actions["judge"]
        level = judge["params"][0]
        self.assertEqual(
            set(level),
            {"name", "label", "type", "source", "options", "default",
             "required"})
        self.assertNotIn("place" + "holder", level)
        self.assertEqual(level["type"], "select")
        self.assertEqual(level["source"], "static")
        self.assertEqual(level["name"], "level")
        self.assertEqual(level["options"], ["l1", "l2", "l3"])
        self.assertEqual(level["default"], "l3")
        self.assertTrue(level["required"])
        # node-deploy 的 required text 参数
        deploy = actions["node-deploy"]
        version = deploy["params"][0]
        self.assertEqual(version["type"], "text")
        self.assertEqual(version["name"], "version")
        self.assertTrue(version["required"])
        # 无参动作输出空 params 列表
        self.assertEqual(actions["agent"]["params"], [])
        # resource_kinds 自描述只含 vm/container/node
        self.assertEqual(set(payload["resource_kinds"]),
                         {"vm", "container", "node"})

    def test_submit_workflow_runs_all_steps_to_ok(self):
        app, manager = self._demo_app()
        status, _h, data = app.handle_request(
            "POST", "/api/tasks", {},
            json.dumps({"action": "round-reset",
                        "params": {"io-install": True},
                        "title": "轮次复位"}).encode(), "127.0.0.1")
        self.assertEqual(status, 202)
        tid = json.loads(data)["task_id"]
        import time as _t
        final = None
        for _ in range(100):
            task = manager.get(tid)
            if task["status"] in ("ok", "fail"):
                final = task
                break
            _t.sleep(0.02)
        self.assertIsNotNone(final)
        self.assertEqual(final["status"], "ok")
        steps = {e["step"] for e in final["events"]}
        self.assertIn("workflow-plan", steps)
        self.assertIn("workflow-done", steps)
        self.assertIn("io-install", steps)       # 勾选的可选步骤被执行
        self.assertNotIn("workflow-fail", steps)

    def test_submit_workflow_without_params_skips_conditional_steps(self):
        app, manager = self._demo_app()
        _s, _h, data = app.handle_request(
            "POST", "/api/tasks", {},
            json.dumps({"action": "round-reset", "params": {}}).encode(),
            "127.0.0.1")
        tid = json.loads(data)["task_id"]
        import time as _t
        for _ in range(100):
            task = manager.get(tid)
            if task["status"] in ("ok", "fail"):
                break
            _t.sleep(0.02)
        skips = [e for e in task["events"]
                 if e["step"] == "workflow-skip"]
        self.assertEqual(task["status"], "ok")
        self.assertEqual(len(skips), 2)  # agent / io 两个条件步均跳过

    # —— 静态资源与防穿越 ——
    def test_static_path_traversal_blocked(self):
        tmp = tempfile.mkdtemp(prefix="vmctl-web-")
        app = ConsoleApp(self.profile, self.manager, web_root=tmp)
        status, _h, _d = app.handle_request(
            "GET", "/assets/../../etc/passwd", {}, b"", "127.0.0.1")
        self.assertIn(status, (403, 404))

    def test_sse_stream_emits_retry_and_broadcast_frames(self):
        gen = self.app.stream_events({}, "127.0.0.1")
        first = next(gen)
        self.assertIn("retry:", first)
        # 触发一次任务广播，流里应能取到对应 SSE 帧
        self.manager.broadcast("ping", {"hello": "world"})
        frame = next(gen)
        self.assertIn("event: ping", frame)
        self.assertIn('"hello": "world"', frame)
        gen.close()  # 模拟客户端断开 -> finally 摘除监听器

    def test_sse_stream_denied_for_remote_without_token(self):
        gen = self.app.stream_events({}, "10.0.0.9")
        with self.assertRaises(HttpError):
            next(gen)

    def test_sse_stream_accepts_query_token_for_event_source(self):
        # 浏览器 EventSource 无法自定义请求头，token 走 ?token=
        app = ConsoleApp(self.profile, self.manager, token="secret")
        gen = app.stream_events(
            {}, "10.0.0.9", query={"token": ["secret"]})
        self.assertIn("retry:", next(gen))
        gen.close()
        # 错误 query token 仍拒绝
        bad = app.stream_events(
            {}, "10.0.0.9", query={"token": ["wrong"]})
        with self.assertRaises(HttpError):
            next(bad)

    def test_sse_route_buffered_response_passes_query_token_to_auth(self):
        # /api/stream 在缓冲入口固定 426，但鉴权先于 426：带正确 token 不返回 401
        app = ConsoleApp(self.profile, self.manager, token="secret")
        denied = app.handle_request(
            "GET", "/api/stream", {}, b"", "10.0.0.9")
        self.assertEqual(denied[0], 401)
        allowed = app.handle_request(
            "GET", "/api/stream?token=secret", {}, b"", "10.0.0.9")
        self.assertEqual(allowed[0], 426)

    def test_static_served_inside_web_root(self):
        tmp = tempfile.mkdtemp(prefix="vmctl-web-")
        assets = os.path.join(tmp, "assets")
        os.makedirs(assets)
        with open(os.path.join(assets, "app.js"), "w", encoding="utf-8") as fh:
            fh.write("console.log(1)")
        app = ConsoleApp(self.profile, self.manager, web_root=tmp)
        status, headers, data = app.handle_request(
            "GET", "/assets/app.js", {}, b"", "127.0.0.1")
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers["Content-Type"])
        self.assertEqual(data, b"console.log(1)")


class LogApiTests(unittest.TestCase):
    """/api/logs/* HTTP 契约：服务层用 demo 装配，不连真实 SSH。"""

    def setUp(self):
        from vmctl.logging_service import LoggingService
        self.profile = Profile.load(COMP)
        self.manager = TaskManager(lambda task, mgr: 0)
        self.service = LoggingService.demo(self.profile, self.manager)
        self.app = ConsoleApp(self.profile, self.manager,
                              log_service=self.service)
        self.scope = next(iter(self.profile.log_views))
        targets = self.profile.resolve_log_targets(
            self.profile.log_views[self.scope])
        self.node = targets[0][0].id
        self.source = targets[0][1][0].key

    def tearDown(self):
        self.service.stop()

    def _get(self, path):
        return self.app.handle_request("GET", path, {}, b"", "127.0.0.1")

    def _post(self, path, payload):
        return self.app.handle_request(
            "POST", path, {}, json.dumps(payload).encode("utf-8"),
            "127.0.0.1")

    def test_503_when_log_service_not_assembled(self):
        bare = ConsoleApp(self.profile, self.manager)
        for method, path, body in (
                ("GET", "/api/logs/meta", b""),
                ("GET", "/api/logs/state", b""),
                ("POST", "/api/logs/start", json.dumps(
                    {"scope": self.scope}).encode())):
            status, _h, _d = bare.handle_request(
                method, path, {}, body, "127.0.0.1")
            self.assertEqual(status, 503)

    def test_meta_route_self_describes(self):
        status, _h, data = self._get("/api/logs/meta")
        self.assertEqual(status, 200)
        payload = json.loads(data)
        self.assertIn(self.scope, payload["views"])
        self.assertIn("targets", payload["views"][self.scope])
        self.assertIn("sources", payload["views"][self.scope])
        self.assertIn("ranges", payload)
        self.assertFalse(payload["persist"])  # demo 强制不落盘

    def test_full_requires_three_params(self):
        base = "/api/logs/full?scope=%s" % self.scope
        self.assertEqual(self._get(base)[0], 400)
        self.assertEqual(self._get("%s&node=%s" % (base, self.node))[0], 400)
        ok = self._get("%s&node=%s&source=%s"
                       % (base, self.node, self.source))
        self.assertEqual(ok[0], 200)

    def test_full_rejects_non_integer_epoch(self):
        url = ("/api/logs/full?scope=%s&node=%s&source=%s&start=abc"
               % (self.scope, self.node, self.source))
        self.assertEqual(self._get(url)[0], 400)

    def test_start_state_config_stop_flow(self):
        status, _h, data = self._post("/api/logs/start", {"scope": self.scope})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(data)["running"])

        state = json.loads(self._get(
            "/api/logs/state?scope=%s" % self.scope)[2])
        self.assertTrue(state["running"])

        # 同步驱动一轮，节点卡片应有数据
        self.service._pollers[self.scope].cycle(self.scope)
        full = json.loads(self._get(
            "/api/logs/full?scope=%s&node=%s&source=%s"
            % (self.scope, self.node, self.source))[2])
        self.assertTrue(full["fallback"])
        self.assertGreater(len(full["lines"]), 0)

        cfg = json.loads(self._post("/api/logs/config", {
            "scope": self.scope, "interval": 8, "tail_lines": 120})[2])
        self.assertEqual(cfg["interval"], 8)
        self.assertEqual(cfg["tail_lines"], 120)

        # 非整数配置参数 400
        bad = self._post("/api/logs/config",
                         {"scope": self.scope, "interval": "x"})
        self.assertEqual(bad[0], 400)

        stopped = json.loads(self._post(
            "/api/logs/stop", {"scope": self.scope})[2])
        self.assertEqual(stopped["stopped"], [self.scope])
        # 停止后配置应 409
        self.assertEqual(self._post("/api/logs/config", {
            "scope": self.scope, "interval": 5})[0], 409)

    def test_start_unknown_scope_404_and_missing_scope_400(self):
        self.assertEqual(self._post("/api/logs/start",
                                    {"scope": "nope"})[0], 404)
        self.assertEqual(self._post("/api/logs/start", {})[0], 400)

    def test_state_all_scopes_and_stop_all(self):
        self._post("/api/logs/start", {"scope": self.scope})
        all_state = json.loads(self._get("/api/logs/state")[2])
        self.assertIn("scopes", all_state)
        self.assertIn(self.scope, all_state["scopes"])
        stopped = json.loads(self._post("/api/logs/stop", {})[2])
        self.assertEqual(stopped["stopped"], [self.scope])


class MainModeWiringTests(unittest.TestCase):
    """main() 的双模式装配：默认真实驱动 / --demo 演示，均不真正绑定端口。"""

    def _run_main(self, extra_argv):
        import vmctl.server as server_mod

        class FakeServer:
            last = None

            def __init__(self, addr, handler):
                self.addr = addr
                FakeServer.last = self

            def serve_forever(self):
                raise KeyboardInterrupt  # 走 finally 关闭分支后正常返回

            def server_close(self):
                self.closed = True

        original = server_mod._QuietHTTPServer
        server_mod._QuietHTTPServer = FakeServer
        try:
            argv = ["--profile", COMP] + extra_argv
            rc = server_mod.main(argv)
        finally:
            server_mod._QuietHTTPServer = original
        self.assertEqual(rc, 0)
        # _Handler.app 已装配，runner 是 main 内构造的闭包
        return server_mod._Handler.app

    def test_default_mode_wires_real_engine(self):
        from vmctl.runtime import RealEngine
        app = self._run_main([])
        # 触发一次只读任务，惰性构造出 RealEngine 并缓存到闭包
        tid = app.manager.submit("demo:status", ["demo:status"], "状态",
                                 readonly=True)
        # 等待只读线程完成
        import time as _t
        for _ in range(50):
            if app.manager.get(tid)["status"] in ("ok", "fail"):
                break
            _t.sleep(0.02)
        # 真实模式下 demo: 命令不在 profile 白名单，RealEngine fail-close
        task = app.manager.get(tid)
        self.assertEqual(task["status"], "fail")
        # 真实模式装配了日志服务与落盘器（env 未急停、profile 默认开启）
        self.assertIsNotNone(app.log_service)
        self.assertIsNotNone(app.log_service.persister)

    def test_demo_flag_wires_demo_engine(self):
        from vmctl.demo import DemoEngine
        app = self._run_main(["--demo"])
        tid = app.manager.submit("demo:status", ["demo:status"], "状态",
                                 readonly=True)
        import time as _t
        for _ in range(50):
            if app.manager.get(tid)["status"] in ("ok", "fail"):
                break
            _t.sleep(0.02)
        task = app.manager.get(tid)
        # DemoEngine 认识 demo:status，任务成功
        self.assertEqual(task["status"], "ok")
        self.assertIsNotNone(app.manager._runner._engine)
        self.assertIsInstance(app.manager._runner._engine, DemoEngine)
        # 演示模式日志服务强制不落盘
        self.assertIsNotNone(app.log_service)
        self.assertIsNone(app.log_service.persister)

    def _profile_with_bind(self, bind):
        with open(COMP, "r", encoding="utf-8") as fh:
            conf = json.load(fh)
        conf.setdefault("console", {})["bind"] = bind
        path = os.path.join(tempfile.mkdtemp(), "profile.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(conf, fh, ensure_ascii=False)
        return path

    def _run_main_capture(self, profile_path, token=None):
        import contextlib
        import io
        from unittest import mock
        import vmctl.server as server_mod

        class FakeServer:
            def __init__(self, addr, handler):
                self.addr = addr

            def serve_forever(self):
                raise KeyboardInterrupt

            def server_close(self):
                self.closed = True

        original = server_mod._QuietHTTPServer
        server_mod._QuietHTTPServer = FakeServer
        buf = io.StringIO()
        env = {} if token is None else {TOKEN_ENV: token}
        try:
            with mock.patch.dict(os.environ, env, clear=False):
                if token is None:
                    os.environ.pop(TOKEN_ENV, None)
                with contextlib.redirect_stdout(buf):
                    rc = server_mod.main(["--profile", profile_path])
        finally:
            server_mod._QuietHTTPServer = original
        self.assertEqual(rc, 0)
        return buf.getvalue()

    def test_public_bind_without_token_prints_warning(self):
        out = self._run_main_capture(self._profile_with_bind("0.0.0.0"))
        self.assertIn("token 鉴权: 关闭", out)
        self.assertIn("[警告]", out)
        self.assertIn("0.0.0.0", out)
        self.assertIn("401", out)
        # server 只面向 Linux/systemd 部署，提示不得出现 Windows 指令，须引导到 install.sh。
        self.assertNotIn("PowerShell", out)
        self.assertIn("install.sh install --token", out)

    def test_public_bind_with_token_enabled_no_warning(self):
        out = self._run_main_capture(
            self._profile_with_bind("0.0.0.0"), token="secret-token")
        self.assertIn("token 鉴权: 开启", out)
        self.assertNotIn("[警告]", out)

    def test_loopback_bind_without_token_no_warning(self):
        out = self._run_main_capture(self._profile_with_bind("127.0.0.1"))
        self.assertIn("token 鉴权: 关闭", out)
        self.assertIn("提示", out)
        self.assertNotIn("[警告]", out)


if __name__ == "__main__":
    unittest.main()
