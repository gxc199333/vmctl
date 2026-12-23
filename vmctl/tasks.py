"""通用任务内核：单写者串行队列 + SSE 广播 + 操作记录落盘（纯标准库）。

由旧 console_server.py 的 TaskStore/TaskManager 演进，剥离所有比赛场景内容：
  - 不再内置 vmctl/reset.sh/demo 分支，"一个任务具体跑什么"由注入的 runner 回调决定，
    runner 签名 runner(task) -> int 退出码，过程中自行调用 manager.append_event 推事件；
  - 不再读全局 CONF，保留条数、落盘路径、保留天数全部构造注入；
  - 与资源类型无关：任务只认 cmd/argv/title/readonly，不知道 VM/Docker/level 的存在。

通用并发契约：
  - 资源操作与工作流共用单 worker FIFO，同一时刻只执行一个任务，避免同步目录互冲；
  - queued 任务可直接取消；running 任务可请求停止，并终止其登记的子进程；
  - 终态任务和不存在的 id 拒绝取消；
  - 状态变更经 SSE 监听器广播，监听器队列满则摘除，不阻塞任务；
  - append-only JSONL 落盘，启动按 id 折叠回读，未完成任务统一标记 interrupted。
"""
import json
import os
import queue
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional, Set

# runner 回调：给定任务 dict，执行并返回退出码；事件经传入的 manager 外推。
Runner = Callable[[Dict, "TaskManager"], int]


class TaskStore:
    """任务快照 append-only 落盘与启动回读；落盘/解析失败静默，绝不影响任务执行。"""

    def __init__(self, path: str, retain_days: int = 7):
        self.path = path
        self.retain_days = retain_days
        self.enabled = retain_days > 0
        self._lock = threading.Lock()
        self._last_clean_day: Optional[str] = None

    def append(self, task: Dict) -> None:
        if not self.enabled:
            return
        try:
            with self._lock:
                day = time.strftime("%Y%m%d")
                if day != self._last_clean_day:
                    self._prune(day)
                    self._last_clean_day = day
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(task, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def load(self) -> List[Dict]:
        """按 id 折叠取每条任务最后一份快照，按 created_at 升序返回。"""
        if not self.enabled or not os.path.isfile(self.path):
            return []
        latest: Dict[str, Dict] = {}
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        task = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(task, dict) and task.get("id"):
                        latest[task["id"]] = task
        except OSError:
            return []
        return sorted(latest.values(),
                      key=lambda t: t.get("created_at", ""))

    def _prune(self, _today: str) -> None:
        """原地重写压缩：剔除 created_at 早于保留期的记录，坏行直接丢弃。"""
        if not os.path.isfile(self.path):
            return
        threshold = datetime.now() - timedelta(days=self.retain_days)
        kept: List[str] = []
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                for line in fh:
                    text = line.strip()
                    if not text:
                        continue
                    try:
                        task = json.loads(text)
                    except ValueError:
                        continue
                    created = self._parse_ts(task.get("created_at"))
                    if created is None or created >= threshold:
                        kept.append(text)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                for text in kept:
                    fh.write(text + "\n")
            os.replace(tmp, self.path)
        except OSError:
            pass

    @staticmethod
    def _parse_ts(ts: Optional[str]):
        if not ts:
            return None
        try:
            return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S")
        except (TypeError, ValueError):
            return None


class TaskManager:
    """所有操作共用的单 worker FIFO；运行中任务支持协作式停止。"""

    def __init__(self,
                 runner: Runner,
                 history: int = 100,
                 store: Optional[TaskStore] = None):
        self._runner = runner
        self._history = history
        self._persist = store
        self._q: "queue.Queue[str]" = queue.Queue()
        self._lock = threading.Lock()
        self._tasks: Dict[str, Dict] = {}
        self._order: List[str] = []
        self._listeners: List["queue.Queue"] = []
        self._lis_lock = threading.Lock()
        self._current: Optional[str] = None
        self._cancel_requested: Set[str] = set()
        self._cancellers: Dict[str, Callable[[], None]] = {}
        self._restore()
        self._worker = threading.Thread(
            target=self._loop, name="vmctl-worker", daemon=True)
        self._worker.start()

    # ---- 落盘与回读 ----
    def _restore(self) -> None:
        if not self._persist:
            return
        for task in self._persist.load():
            if task.get("status") in ("queued", "running"):
                task["status"] = "interrupted"
                task["ended_at"] = (task.get("ended_at")
                                    or time.strftime("%Y-%m-%dT%H:%M:%S"))
                task.setdefault("events", []).append({
                    "state": "fail", "vm": "-", "step": "restore",
                    "msg": "控制台重启，任务未执行完，已标记为中断",
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S")})
            self._tasks[task["id"]] = task
            self._order.append(task["id"])
        self._trim()

    def _persist_task(self, task: Dict) -> None:
        if self._persist:
            self._persist.append(task)

    def _trim(self) -> None:
        # 历史上限只淘汰终态任务；queued/running 即使超过上限也必须保留，
        # 否则运行详情会消失，排队任务出队时还会被当成不存在而静默跳过。
        over = len(self._order) - max(0, self._history)
        if over <= 0:
            return
        expired = set()
        for tid in self._order:
            if over <= 0:
                break
            task = self._tasks.get(tid)
            if task and task["status"] not in ("queued", "running"):
                expired.add(tid)
                over -= 1
        for tid in expired:
            self._tasks.pop(tid, None)
        self._order = [tid for tid in self._order if tid not in expired]

    # ---- SSE 订阅 ----
    def subscribe(self) -> "queue.Queue":
        q: "queue.Queue" = queue.Queue(maxsize=2048)
        with self._lis_lock:
            self._listeners.append(q)
        return q

    def unsubscribe(self, q: "queue.Queue") -> None:
        with self._lis_lock:
            if q in self._listeners:
                self._listeners.remove(q)

    def broadcast(self, kind: str, payload: Dict) -> None:
        evt = {"kind": kind, "payload": payload,
               "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
        with self._lis_lock:
            dead = []
            for q in self._listeners:
                try:
                    q.put_nowait(evt)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._listeners.remove(q)
                # 溢出后该连接已不可能补回中间事件。腾出一个队列位置放入控制帧，
                # SSE Handler 发送后主动结束响应，让浏览器自动重连并拉取快照。
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait({
                        "kind": "resync",
                        "payload": {"reason": "listener_overflow"},
                        "ts": evt["ts"],
                    })
                except queue.Full:
                    pass

    # ---- 任务存取 ----
    def _store(self, task: Dict) -> None:
        with self._lock:
            self._tasks[task["id"]] = task
            self._order.append(task["id"])
            self._trim()
            self._persist_task(task)

    def get(self, tid: str) -> Optional[Dict]:
        with self._lock:
            task = self._tasks.get(tid)
            return json.loads(json.dumps(task)) if task else None

    def list(self) -> List[Dict]:
        with self._lock:
            return [json.loads(json.dumps(self._tasks[i]))
                    for i in reversed(self._order)]

    def snapshot(self) -> Dict:
        with self._lock:
            cur = self._tasks.get(self._current) if self._current else None
            queued = [self._tasks[i] for i in self._order
                      if self._tasks[i]["status"] == "queued"]
            return {
                "current": json.loads(json.dumps(cur)) if cur else None,
                "queue": [json.loads(json.dumps(t)) for t in queued],
            }

    # ---- 提交 ----
    def submit(self, cmd: str, argv: List[str], title: str,
               readonly: bool = False) -> str:
        tid = uuid.uuid4().hex[:12]
        task = {
            "id": tid, "cmd": cmd, "argv": argv, "title": title,
            "readonly": readonly,
            "status": "queued",
            "rc": None, "events": [], "started_at": None, "ended_at": None,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        self._store(task)
        brief = self._brief(task)
        self.broadcast("task_new", brief)
        self._q.put(tid)
        return tid

    @staticmethod
    def _brief(task: Dict) -> Dict:
        return {"id": task["id"], "cmd": task["cmd"], "title": task["title"],
                "status": task["status"], "readonly": task["readonly"],
                "stop_requested": bool(task.get("stop_requested"))}

    # ---- 所有任务共用的串行 worker ----
    def _loop(self) -> None:
        while True:
            tid = self._q.get()
            with self._lock:
                task = self._tasks.get(tid)
                if not task or task["status"] != "queued":
                    self._q.task_done()
                    continue
                task["status"] = "running"
                task["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                self._current = tid
            self.broadcast("task_start", self._brief(task))
            self.broadcast("activity", self.snapshot())
            rc = self._runner(task, self)
            with self._lock:
                stop_requested = tid in self._cancel_requested
                task["rc"] = rc
                task["status"] = "cancelled" if stop_requested else (
                    "ok" if rc == 0 else "fail")
                task["ended_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                self._current = None
                self._cancel_requested.discard(tid)
                self._cancellers.pop(tid, None)
                self._persist_task(task)
                self._trim()
            self.broadcast("task_done", self._brief(task))
            self.broadcast("activity", self.snapshot())
            self._q.task_done()

    def append_event(self, task: Dict, event: Dict) -> None:
        with self._lock:
            task["events"].append(event)
        self.broadcast("task_event", {"id": task["id"], "event": event})

    # ---- 运行中停止 ----
    def is_cancel_requested(self, tid: str) -> bool:
        with self._lock:
            return tid in self._cancel_requested

    def register_canceller(self, tid: str,
                           canceller: Callable[[], None]) -> None:
        """登记当前子进程的终止回调；若停止请求先到，登记后立即补杀。"""
        with self._lock:
            task = self._tasks.get(tid)
            if not task or task["status"] != "running":
                return
            self._cancellers[tid] = canceller
            stop_requested = tid in self._cancel_requested
        if stop_requested:
            self._invoke_canceller(canceller)

    def unregister_canceller(self, tid: str,
                             canceller: Callable[[], None]) -> None:
        with self._lock:
            if self._cancellers.get(tid) is canceller:
                self._cancellers.pop(tid, None)

    @staticmethod
    def _invoke_canceller(canceller: Callable[[], None]) -> None:
        try:
            canceller()
        except Exception:
            # 进程可能恰好在此时退出；停止标志仍会阻止后续动作。
            pass

    def cancel(self, tid: str):
        """排队任务直接取消；运行中任务置停止标志并终止当前子进程。"""
        event = None
        canceller = None
        was_queued = False
        with self._lock:
            task = self._tasks.get(tid)
            if not task:
                return False, None, "任务不存在"
            if task["status"] == "queued":
                was_queued = True
                task["status"] = "cancelled"
                task["ended_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                brief = self._brief(task)
                self._persist_task(task)
            elif task["status"] == "running":
                first_request = tid not in self._cancel_requested
                self._cancel_requested.add(tid)
                task["stop_requested"] = True
                canceller = self._cancellers.get(tid)
                brief = self._brief(task)
                if first_request:
                    event = {
                        "state": "warn", "vm": "-", "step": "cancel",
                        "msg": "收到停止请求，正在终止当前命令并停止后续步骤",
                        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        "cmd": task["cmd"],
                    }
                    task["events"].append(event)
                self._persist_task(task)
            else:
                return False, task, (
                    "当前状态不可取消：%s" % task["status"])
        if was_queued:
            self.broadcast("task_done", brief)
            self.broadcast("activity", self.snapshot())
            return True, task, ""
        if event is not None:
            self.broadcast("task_event", {"id": tid, "event": event})
        if canceller is not None:
            self._invoke_canceller(canceller)
        self.broadcast("activity", self.snapshot())
        return True, task, "停止请求已发送"
