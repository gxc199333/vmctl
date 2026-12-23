"""任务内核测试：用可控 runner 冻结串行/取消/落盘/SSE 契约，不连真实子进程。"""
import json
import os
import shutil
import tempfile
import threading
import time
import unittest

from vmctl.tasks import TaskManager, TaskStore


class LatchRunner:
    """runner 门禁：每个任务进入后阻塞在 gate，测试可控放行，记录进入顺序。"""

    def __init__(self):
        self.gate = threading.Event()
        self.active = 0
        self.max_active = 0
        self.order = []
        self._lock = threading.Lock()

    def __call__(self, task, manager):
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.order.append(task["id"])
        manager.append_event(task, {"state": "info", "vm": "-",
                                    "step": "run", "msg": task["title"]})
        self.gate.wait(timeout=5)
        with self._lock:
            self.active -= 1
        return 0


class TaskManagerTests(unittest.TestCase):
    def _wait_queued(self, manager, tid, timeout=3):
        deadline = time.time() + timeout
        while time.time() < deadline:
            task = manager.get(tid)
            if task and task["status"] in ("running", "ok", "fail"):
                return task
            time.sleep(0.01)
        self.fail("task %s never started" % tid)

    def test_write_tasks_run_serially_one_slot(self):
        runner = LatchRunner()
        manager = TaskManager(runner, history=10)
        t1 = manager.submit("reset", ["reset", "g1"], "复位 g1")
        self._wait_queued(manager, t1)
        t2 = manager.submit("reset", ["reset", "g2"], "复位 g2")
        t3 = manager.submit("reset", ["reset", "g3"], "复位 g3")
        time.sleep(0.1)
        # 后续写任务都仍排队，activity 快照必须完整返回，不能只留一条。
        self.assertEqual(manager.get(t2)["status"], "queued")
        self.assertEqual(manager.get(t3)["status"], "queued")
        snap = manager.snapshot()
        self.assertEqual(snap["current"]["id"], t1)
        self.assertEqual([t["id"] for t in snap["queue"]], [t2, t3])
        self.assertEqual(len(manager.list()), 3)
        runner.gate.set()
        deadline = time.time() + 3
        while time.time() < deadline and manager.get(t3)["status"] != "ok":
            time.sleep(0.01)
        self.assertEqual(manager.get(t1)["status"], "ok")
        self.assertEqual(manager.get(t2)["status"], "ok")
        self.assertEqual(manager.get(t3)["status"], "ok")
        self.assertEqual(runner.max_active, 1)
        self.assertEqual(runner.order, [t1, t2, t3])

    def test_readonly_tasks_share_serial_worker(self):
        runner = LatchRunner()
        manager = TaskManager(runner)
        first = manager.submit("reset", ["reset", "g"], "写任务")
        self._wait_queued(manager, first)
        ro_id = manager.submit("status", ["status"], "状态", readonly=True)
        time.sleep(0.1)
        # 单 worker 同时只执行一个任务；只读任务也排队，避免轮询与操作交叉。
        self.assertEqual(manager.get(ro_id)["status"], "queued")
        self.assertEqual(runner.order, [first])
        self.assertEqual(runner.max_active, 1)
        runner.gate.set()
        deadline = time.time() + 3
        while time.time() < deadline and manager.get(ro_id)["status"] != "ok":
            time.sleep(0.01)
        self.assertEqual(manager.get(first)["status"], "ok")
        self.assertEqual(manager.get(ro_id)["status"], "ok")
        self.assertEqual(runner.order, [first, ro_id])
        self.assertEqual(runner.max_active, 1)

    def test_history_trim_never_drops_active_tasks(self):
        runner = LatchRunner()
        manager = TaskManager(runner, history=2)
        first = manager.submit("reset", ["reset", "first"], "first")
        self._wait_queued(manager, first)
        queued = [manager.submit("reset", ["reset", str(i)], str(i))
                  for i in range(4)]
        # 即使总数超过历史上限，运行中和排队任务也必须保留并可见。
        self.assertEqual(manager.get(first)["status"], "running")
        for tid in queued:
            self.assertEqual(manager.get(tid)["status"], "queued")
        self.assertEqual([t["id"] for t in manager.snapshot()["queue"]], queued)
        runner.gate.set()
        last = None
        deadline = time.time() + 3
        while time.time() < deadline:
            last = manager.get(queued[-1])
            if last and last["status"] == "ok":
                break
            time.sleep(0.01)
        self.assertIsNotNone(last)
        self.assertEqual(last["status"], "ok")
        self.assertEqual(runner.order, [first] + queued)
        self.assertEqual(runner.max_active, 1)

    def test_cancel_running_requests_stop_and_queued_can_be_cancelled(self):
        runner = LatchRunner()
        manager = TaskManager(runner)
        running = manager.submit("reset", ["reset", "a"], "a")
        self._wait_queued(manager, running)
        queued = manager.submit("reset", ["reset", "b"], "b")
        # running 可请求协作式停止；任务真正结束前仍保持 running 状态。
        ok, task, reason = manager.cancel(running)
        self.assertTrue(ok, msg=reason)
        self.assertEqual(task["status"], "running")
        self.assertTrue(task["stop_requested"])
        self.assertTrue(manager.is_cancel_requested(running))
        # queued 可直接取消，worker 取出时跳过不执行
        ok, task, reason = manager.cancel(queued)
        self.assertTrue(ok, msg=reason)
        self.assertEqual(task["status"], "cancelled")
        runner.gate.set()
        deadline = time.time() + 3
        while time.time() < deadline and manager.get(running)["status"] not in (
                "ok", "cancelled"):
            time.sleep(0.01)
        self.assertEqual(manager.get(running)["status"], "cancelled")
        self.assertNotIn(queued, runner.order)
        # 不存在的 id
        ok, _t, _r = manager.cancel("nope")
        self.assertFalse(ok)

    def test_failed_runner_rc_marks_task_fail(self):
        def fail_runner(task, manager):
            return 1
        manager = TaskManager(fail_runner)
        tid = manager.submit("reset", ["reset", "x"], "x", readonly=True)
        deadline = time.time() + 3
        while time.time() < deadline and manager.get(tid)["status"] not in (
                "ok", "fail"):
            time.sleep(0.01)
        self.assertEqual(manager.get(tid)["status"], "fail")
        self.assertEqual(manager.get(tid)["rc"], 1)

    def test_history_bounds_in_memory_tasks(self):
        manager = TaskManager(lambda t, m: 0, history=3)
        ids = [manager.submit("status", ["status"], str(i), readonly=True)
               for i in range(5)]
        deadline = time.time() + 3
        while time.time() < deadline and len(manager.list()) < 0:
            time.sleep(0.01)
        time.sleep(0.1)
        kept = {t["id"] for t in manager.list()}
        self.assertEqual(len(kept), 3)
        # 最新三条保留
        self.assertTrue(set(ids[-3:]) <= kept)

    def test_sse_broadcast_and_full_listener_eviction(self):
        import queue as qmod
        manager = TaskManager(lambda t, m: 0)
        listener = manager.subscribe()
        manager.broadcast("ping", {"a": 1})
        evt = listener.get(timeout=2)
        self.assertEqual(evt["kind"], "ping")
        # 塞满监听器队列（maxsize=2048）后再广播，满监听器应被静默摘除
        tiny = manager.subscribe()
        while True:
            try:
                tiny.put_nowait({"x": 1})
            except qmod.Full:
                break
        manager.broadcast("ping", {"a": 1})  # 不抛异常即摘除成功
        self.assertNotIn(tiny, manager._listeners)
        frames = []
        while True:
            try:
                frames.append(tiny.get_nowait())
            except qmod.Empty:
                break
        self.assertEqual(frames[-1]["kind"], "resync")
        manager.unsubscribe(listener)


class TaskStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vmctl-tasks-")
        self.path = os.path.join(self.tmp, "tasks.jsonl")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _task(self, tid, status, created="2026-12-08T10:00:00"):
        return {"id": tid, "cmd": "reset", "argv": [], "title": tid,
                "readonly": False, "status": status, "rc": None,
                "events": [], "started_at": None, "ended_at": None,
                "created_at": created}

    def test_append_and_load_folds_by_id(self):
        store = TaskStore(self.path)
        store.append(self._task("a", "queued"))
        store.append(self._task("a", "ok", "2026-12-08T10:05:00"))
        store.append(self._task("b", "ok"))
        loaded = {t["id"]: t for t in store.load()}
        self.assertEqual(loaded["a"]["status"], "ok")
        self.assertEqual(set(loaded), {"a", "b"})

    def test_disabled_store_writes_nothing(self):
        store = TaskStore(self.path, retain_days=0)
        self.assertFalse(store.enabled)
        store.append(self._task("a", "ok"))
        self.assertFalse(os.path.exists(self.path))

    def test_manager_restore_marks_unfinished_interrupted(self):
        store = TaskStore(self.path)
        store.append(self._task("done", "ok"))
        store.append(self._task("hung", "running"))
        # 新 manager 启动回读：runner 不应被触发（没有新任务）
        manager = TaskManager(lambda t, m: 0, store=store)
        self.assertEqual(manager.get("done")["status"], "ok")
        hung = manager.get("hung")
        self.assertEqual(hung["status"], "interrupted")
        self.assertTrue(any(e["step"] == "restore" for e in hung["events"]))

    def test_bad_lines_are_skipped_on_load(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("not json\n")
            fh.write(json.dumps(self._task("ok1", "ok")) + "\n")
        store = TaskStore(self.path)
        self.assertEqual([t["id"] for t in store.load()], ["ok1"])


if __name__ == "__main__":
    unittest.main()
