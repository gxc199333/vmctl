"""LoggingService 装配层测试：fake collector + 临时落盘目录，不连真实 SSH。"""
import os
import tempfile
import unittest

from vmctl.logging_service import (PERSIST_ENV, LoggingError, LoggingService,
                                   build_persister)
from vmctl.logs import MARK, LogPersister
from vmctl.profile import Profile
from vmctl.tasks import TaskManager

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
COMP = os.path.join(ROOT, "tests", "profiles",
                    "competition-example", "profile.json")


def make_collector():
    """每轮自增的内存采集器：分段标记齐全，含 ISO 时间戳行与可检索关键字。"""
    counter = {"n": 0}

    def collect(resource, sources):
        counter["n"] += 1
        parts = []
        for spec in sources:
            parts.append("%s SECTION %s" % (MARK, spec.key))
            parts.append("2026-12-15T10:00:00 %s round %d alpha"
                         % (spec.key, counter["n"]))
            parts.append("2026-12-15T10:05:30 %s KEYWORD round %d"
                         % (spec.key, counter["n"]))
            parts.append("plain line without timestamp round %d"
                         % counter["n"])
            parts.append("%s END" % MARK)
        parts.append("%s DONE" % MARK)
        return True, "\n".join(parts)

    return collect


class LoggingServiceTests(unittest.TestCase):
    def setUp(self):
        self.profile = Profile.load(COMP)
        self.manager = TaskManager(lambda task, mgr: 0)
        self.scope = next(iter(self.profile.log_views))
        self.targets = self.profile.resolve_log_targets(
            self.profile.log_views[self.scope])
        self.node = self.targets[0][0].id
        self.source = self.targets[0][1][0].key
        self.svc = LoggingService(
            self.profile, providers={}, manager=self.manager,
            collector_factory=make_collector)

    def tearDown(self):
        self.svc.stop()

    # —— 自描述 ——
    def test_meta_shape(self):
        meta = self.svc.meta()
        self.assertIn(self.scope, meta["views"])
        self.assertEqual(set(meta["defaults"]),
                         {"interval", "tail_lines", "keep_lines"})
        self.assertEqual(set(meta["ranges"]), {"interval", "tail", "keep"})
        self.assertFalse(meta["persist"])  # 未注入 persister
        self.assertEqual(meta["active"], [])
        view_meta = meta["views"][self.scope]
        self.assertEqual(view_meta["label"], "IO 与上报")
        self.assertTrue(view_meta["targets"])
        src_view = view_meta["sources"][0]
        self.assertEqual(
            set(src_view), {"key", "label", "type", "target",
                            "tail_lines", "processors"})

    # —— 错误码 ——
    def test_start_unknown_view_404(self):
        with self.assertRaises(LoggingError) as cm:
            self.svc.start("nope")
        self.assertEqual(cm.exception.status, 404)

    def test_state_unknown_view_404(self):
        with self.assertRaises(LoggingError) as cm:
            self.svc.state("nope")
        self.assertEqual(cm.exception.status, 404)

    def test_configure_before_start_409(self):
        with self.assertRaises(LoggingError) as cm:
            self.svc.configure(self.scope, interval=5)
        self.assertEqual(cm.exception.status, 409)

    # —— 生命周期（同步 cycle 驱动，不依赖线程时序）——
    def test_start_idempotent_cycle_state_stop(self):
        snap = self.svc.start(self.scope)
        self.assertTrue(snap["running"])
        self.assertEqual(self.svc.meta()["active"], [self.scope])
        # 重复 start 幂等：仍只有一个 poller
        self.svc.start(self.scope)
        self.assertEqual(len(self.svc._pollers), 1)

        poller = self.svc._pollers[self.scope]
        changed = poller.cycle(self.scope)
        self.assertIn(self.node, changed)
        state = self.svc.state(self.scope)
        self.assertTrue(state["running"])
        node = state["nodes"][self.node]
        self.assertTrue(node["ok"])
        self.assertIn(self.source, node["sources"])
        self.assertGreater(node["latency_ms"], -1)

        # configure 生效并回写服务实例；越界值钳制到范围上限
        cfg = self.svc.configure(self.scope, interval=999)
        self.assertEqual(cfg["interval"], 60)
        self.assertEqual(self.svc.interval, 60)
        self.assertTrue(cfg["changed"])

        out = self.svc.stop(self.scope)
        self.assertEqual(out["stopped"], [self.scope])
        self.assertFalse(poller.is_running())
        # stop 后保留最后一轮快照但 running=False（前端仍可渲染末态）
        idle = self.svc.state(self.scope)
        self.assertFalse(idle["running"])
        self.assertIn(self.node, idle["nodes"])
        # 从未启动过的视图才返回空占位
        other = next(g for g in self.profile.log_views if g != self.scope)
        self.assertEqual(self.svc.state(other)["nodes"], {})
        # 再停一次为空操作
        self.assertEqual(self.svc.stop(), {"stopped": []})

    def test_sse_bridge_broadcasts_log_update(self):
        listener = self.manager.subscribe()
        self.svc.start(self.scope)
        self.svc._pollers[self.scope].cycle(self.scope)
        evt = listener.get(timeout=2)
        self.assertEqual(evt["kind"], "log_update")
        self.assertEqual(evt["payload"]["scope"], self.scope)
        self.assertIn("nodes", evt["payload"])
        self.manager.unsubscribe(listener)

    # —— full 历史：内存 fallback ——
    def test_full_memory_fallback_filter_and_validation(self):
        self.svc.start(self.scope)
        self.svc._pollers[self.scope].cycle(self.scope)

        res = self.svc.full(self.scope, self.node, self.source)
        self.assertTrue(res["fallback"])
        self.assertTrue(res["reason"])
        self.assertEqual(res["files"], 0)
        self.assertGreater(len(res["lines"]), 0)

        hit = self.svc.full(self.scope, self.node, self.source, kw="KeYwOrD")
        self.assertTrue(all("keyword" in ln.lower() for ln in hit["lines"]))
        self.assertGreaterEqual(hit["total_matched"], 1)
        self.assertTrue(hit["filtered"])

        miss = self.svc.full(self.scope, self.node, self.source,
                             kw="zzz-no-such-line")
        self.assertEqual(miss["lines"], [])
        self.assertEqual(miss["total_matched"], 0)

        with self.assertRaises(LoggingError) as cm:
            self.svc.full(self.scope, self.node, "bad-source")
        self.assertEqual(cm.exception.status, 400)
        with self.assertRaises(LoggingError):
            self.svc.full(self.scope, "bad-node", self.source)
        with self.assertRaises(LoggingError):
            self.svc.full("bad-scope", self.node, self.source)

    def test_level_view_combines_io_and_linux_sources_per_node(self):
        view = self.profile.log_views["l2"]
        targets = self.profile.resolve_log_targets(view)
        by_node = {resource.id: [s.key for s in sources]
                   for resource, sources in targets}
        self.assertEqual(list(by_node), ["io", "l2-1", "l2-2"])
        self.assertEqual(by_node["io"], ["ioproxy", "judge", "notify"])
        self.assertEqual(by_node["l2-1"],
                         ["web", "db", "opsagent", "outfiles"])
        self.assertNotIn("l2-win", by_node)

        for node, source in (("io", "web"), ("l2-1", "ioproxy"),
                             ("l2-win", "web")):
            with self.subTest(node=node, source=source):
                with self.assertRaises(LoggingError) as cm:
                    self.svc.full("l2", node, source)
                self.assertEqual(cm.exception.status, 400)

    # —— full 历史：落盘文件 ——
    def test_full_reads_persisted_files_with_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            persister = LogPersister(tmp)
            persister.append_incremental(
                self.scope, self.node, self.source,
                ["2026-12-15T10:00:00 first line",
                 "2026-12-15T10:05:00 second KEYWORD line",
                 "plain no timestamp"])
            svc = LoggingService(self.profile, providers={},
                                 persister=persister)
            res = svc.full(self.scope, self.node, self.source)
            self.assertTrue(res["ok"])
            self.assertFalse(res["fallback"])
            self.assertEqual(res["files"], 1)
            # 落盘器写的 "#" 说明头必须被跳过
            self.assertFalse(any(l.startswith("#") for l in res["lines"]))
            self.assertIn("2026-12-15T10:00:00 first line", res["lines"])

            hit = svc.full(self.scope, self.node, self.source, kw="keyword")
            self.assertEqual(hit["total_matched"], 1)
            self.assertIn("KEYWORD", hit["lines"][0])

            # 落盘目录存在但无该源文件 -> 回落内存（此时无 poller，行为空）
            empty = svc.full(self.scope, self.node,
                             self.targets[0][1][-1].key)
            self.assertTrue(empty["fallback"])

    # —— persister 装配 ——
    def test_build_persister_env_kill_switch(self):
        old = os.environ.get(PERSIST_ENV)
        try:
            os.environ.pop(PERSIST_ENV, None)
            self.assertIsNotNone(build_persister(self.profile))
            os.environ[PERSIST_ENV] = "0"
            self.assertIsNone(build_persister(self.profile))
        finally:
            if old is None:
                os.environ.pop(PERSIST_ENV, None)
            else:
                os.environ[PERSIST_ENV] = old

    def test_demo_assembly_forces_no_persistence(self):
        demo = LoggingService.demo(self.profile, self.manager)
        self.assertIsNone(demo.persister)
        snap = demo.start(self.scope)
        self.assertTrue(snap["running"])
        changed = demo._pollers[self.scope].cycle(self.scope)
        self.assertIn(self.node, changed)
        demo.stop()


if __name__ == "__main__":
    unittest.main()
