"""日志监控装配层：把通用采集引擎 logs.py 接进 profile/provider/HTTP/SSE。

logs.py 只提供与连接方式、业务场景无关的机制（分段解析、有界缓冲、去重、落盘、轮询
线程）。本模块负责：

  - 按 profile 的日志视图 -> 节点选择器 -> 节点实际日志源解析采集目标，选择支持 CAP_LOGS 的通道；
  - 用 provider.wrap_log_script 把多源分段脚本包进规范化远程 argv，经注入执行器跑通，
    再把分段原文回灌给 LogPoller（处理规则由 poller 经 provider.read_log_source 应用）；
  - 管理 scope(=view) -> LogPoller 生命周期，start 幂等、同一视图单 poller；
  - 把轮询变化/异常桥接成 TaskManager 的 log_update/log_status 广播（SSE 透传，无需改流）；
  - full 历史检索：只读按天落盘文件，关键字/时段筛选 + cap 截断；无落盘时回落内存快照。

轮询跑在独立只读守护线程，不经过 TaskManager 的单写者任务队列，因此不与动作任务争用。
纯标准库；测试可注入内存 collector/fake executor，不连真实 SSH。
"""
import os
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from .logs import (DEFAULT_INTERVAL, DEFAULT_KEEP, DEFAULT_TAIL,
                   FULL_LOG_CAP, INTERVAL_RANGE, KEEP_RANGE, MARK,
                   TAIL_RANGE, LogPersister, LogPoller, build_segment_script,
                   select_log_lines)
from .model import LogSourceSpec, Resource
from .providers.base import CAP_LOGS
from .transports import default_executor

# 落盘急停开关：置 "0" 即强制本次进程不创建 persister（优先级高于 profile.log_persist）。
PERSIST_ENV = "VMCTL_LOG_PERSIST"


class LoggingError(Exception):
    """装配层可预期错误，带 HTTP 状态码，server 捕获后转 JSON，不当 500 处理。"""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def build_persister(profile) -> Optional[LogPersister]:
    """按 profile 与环境变量决定落盘器；关闭/急停/演示模式返回 None（纯内存）。"""
    if not profile.log_persist:
        return None
    if os.environ.get(PERSIST_ENV) == "0":
        return None
    return LogPersister(profile.log_dir)


def build_demo_collector() -> Callable:
    """演示用内存采集器：不连 SSH，按源产出带时间戳的分段文本，每轮自增触发更新。"""
    counter = {"n": 0}

    def collect(resource: Resource,
                sources: List[LogSourceSpec]) -> Tuple[bool, str]:
        counter["n"] += 1
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        parts: List[str] = []
        for spec in sources:
            parts.append("%s SECTION %s" % (MARK, spec.key))
            parts.append("%s [%s] demo 采集第 %d 轮（%s）"
                         % (stamp, spec.label, counter["n"], resource.id))
            parts.append("%s [%s] 演示数据，不连接真实主机" % (stamp, spec.label))
            parts.append("%s END" % MARK)
        parts.append("%s DONE" % MARK)
        return True, "\n".join(parts)

    return collect


class LoggingService:
    def __init__(self, profile, providers: Optional[Dict] = None,
                 manager=None, executor=None, persister=None,
                 collector_factory: Optional[Callable] = None):
        self.profile = profile
        self.providers = providers or {}
        self.manager = manager
        self.executor = executor or default_executor
        self.persister = persister
        # collector_factory 为 None 时走真实 provider 通道；demo 注入内存工厂。
        self._collector_factory = collector_factory
        self._pollers: Dict[str, LogPoller] = {}
        self._lock = threading.RLock()
        defaults = profile.log_defaults
        # 两层参数：profile defaults 为基线，运行期 config 覆盖并在本实例内存中保持。
        self.interval = defaults.get("interval", DEFAULT_INTERVAL)
        self.tail_lines = defaults.get("tail_lines", DEFAULT_TAIL)
        self.keep_lines = defaults.get("keep_lines", DEFAULT_KEEP)

    # —— 演示装配便捷构造（强制不落盘）——
    @classmethod
    def demo(cls, profile, manager=None) -> "LoggingService":
        return cls(profile, providers={}, manager=manager,
                   collector_factory=build_demo_collector, persister=None)

    # —— SSE 桥接 ——
    def _on_update(self, scope: str, payload: Dict) -> None:
        if self.manager is not None:
            self.manager.broadcast("log_update", {"scope": scope, **payload})

    def _on_status(self, scope: str, payload: Dict) -> None:
        if self.manager is not None:
            self.manager.broadcast("log_status", {"scope": scope, **payload})

    # —— 目标/通道解析 ——
    def views(self) -> List[str]:
        return list(self.profile.log_views)

    def _targets(self, scope: str) -> List[Tuple[Resource, List[LogSourceSpec]]]:
        view = self.profile.log_views.get(scope)
        if view is None:
            return []
        return self.profile.resolve_log_targets(view)

    def _log_provider(self, resource: Resource):
        for name in resource.providers:
            provider = self.providers.get(name)
            if provider is not None and provider.supports(CAP_LOGS):
                return provider
        return None

    def _processor_provider(self, targets):
        # read_log_source 只跑该源声明的处理规则，与具体通道无关，任一日志通道实例即可。
        for resource, _srcs in targets:
            provider = self._log_provider(resource)
            if provider is not None:
                return provider
        return None

    def _real_collector(self) -> Callable:
        executor = self.executor
        tail_lines = self.tail_lines

        def collect(resource: Resource,
                    sources: List[LogSourceSpec]) -> Tuple[bool, str]:
            provider = self._log_provider(resource)
            if provider is None:
                return False, "资源 %s 无支持日志采集(CAP_LOGS)的通道" % resource.id
            script = build_segment_script(resource, sources, tail_lines)
            argv = provider.wrap_log_script(resource, script)
            env = dict(os.environ)
            env.update(provider.log_env())
            rc, out = executor(argv, env)
            return rc == 0, out

        return collect

    # —— 生命周期 ——
    def start(self, scope: str) -> Dict:
        if scope not in self.profile.log_views:
            raise LoggingError(404, "未知日志视图: %r" % scope)
        with self._lock:
            existing = self._pollers.get(scope)
            if existing is not None and existing.is_running():
                return existing.snapshot()  # 幂等：同一视图单 poller
            targets = self._targets(scope)
            if not targets:
                raise LoggingError(404, "日志视图 %s 没有可采集的资源" % scope)
            if self._collector_factory is not None:
                collector = self._collector_factory()
            else:
                collector = self._real_collector()
            poller = LogPoller(
                targets, collector,
                provider=self._processor_provider(targets),
                interval=self.interval, tail_lines=self.tail_lines,
                keep_lines=self.keep_lines, persister=self.persister,
                on_update=self._on_update, on_status=self._on_status)
            self._pollers[scope] = poller
            return poller.start(scope)

    def stop(self, scope: Optional[str] = None) -> Dict:
        with self._lock:
            scopes = [scope] if scope else list(self._pollers.keys())
            stopped: List[str] = []
            for name in scopes:
                poller = self._pollers.get(name)
                if poller is not None and poller.is_running():
                    poller.stop()
                    stopped.append(name)
            return {"stopped": stopped}

    def configure(self, scope: str, interval=None, tail_lines=None,
                  keep_lines=None) -> Dict:
        poller = self._require_running(scope)
        result = poller.configure(interval=interval, tail_lines=tail_lines,
                                  keep_lines=keep_lines)
        # 运行期覆盖值回写服务实例，重建 poller 时沿用最近一次配置。
        self.interval = result["interval"]
        self.tail_lines = result["tail_lines"]
        self.keep_lines = result["keep_lines"]
        return result

    def state(self, scope: Optional[str] = None) -> Dict:
        with self._lock:
            if scope is not None:
                if scope not in self.profile.log_views:
                    raise LoggingError(404, "未知日志视图: %r" % scope)
                return self._snapshot_or_idle(scope)
            return {"scopes": {name: self._snapshot_or_idle(name)
                               for name in self.profile.log_views}}

    def _snapshot_or_idle(self, scope: str) -> Dict:
        poller = self._pollers.get(scope)
        if poller is not None:
            return poller.snapshot()
        return {"scope": scope, "running": False,
                "interval": self.interval,
                "updated_at": "", "nodes": {}}

    def _require_running(self, scope: str) -> LogPoller:
        if scope not in self.profile.log_views:
            raise LoggingError(404, "未知日志视图: %r" % scope)
        poller = self._pollers.get(scope)
        if poller is None or not poller.is_running():
            raise LoggingError(409, "日志视图 %s 尚未启动，请先 start" % scope)
        return poller

    # —— 自描述 ——
    def meta(self) -> Dict:
        views: Dict[str, Dict] = {}
        for name, view in self.profile.log_views.items():
            source_keys = list(dict.fromkeys(
                key for target in view.targets for key in target.sources))
            source_payloads = []
            for key in source_keys:
                source = self.profile.log_sources[key]
                source_payloads.append({
                    "key": source.key,
                    "label": source.label,
                    "type": source.backend,
                    "target": source.target,
                    "tail_lines": source.tail_lines,
                    "processors": [dict(rule) for rule in source.processors],
                })
            views[name] = {
                "label": view.label,
                "sources": source_payloads,
                "targets": [
                    {"groups": list(target.groups),
                     "resources": list(target.resources),
                     "exclude_resources": list(target.exclude_resources),
                     "sources": list(target.sources)}
                    for target in view.targets],
            }
        return {
            "views": views,
            "defaults": {"interval": self.interval,
                         "tail_lines": self.tail_lines,
                         "keep_lines": self.keep_lines},
            "ranges": {"interval": list(INTERVAL_RANGE),
                       "tail": list(TAIL_RANGE),
                       "keep": list(KEEP_RANGE)},
            "persist": self.persister is not None,
            "log_dir": self.profile.log_dir,
            "active": [name for name, p in self._pollers.items()
                       if p.is_running()],
        }

    # —— full 历史检索 ——
    def full(self, scope: str, node: str, source: str,
             kw: Optional[str] = None, start_ms: Optional[int] = None,
             end_ms: Optional[int] = None) -> Dict:
        view = self.profile.log_views.get(scope)
        if view is None:
            raise LoggingError(400, "未知日志视图: %r" % scope)
        node_sources = None
        for resource, specs in self.profile.resolve_log_targets(view):
            if resource.id == node:
                node_sources = specs
                break
        if node_sources is None:
            raise LoggingError(
                400, "节点 %s 不在日志视图 %s 的采集范围内（可能已被排除）"
                % (node, scope))
        if source not in {s.key for s in node_sources}:
            raise LoggingError(
                400, "节点 %s 不采集日志源 %s" % (node, source))
        if kw:
            kw = str(kw).lower()  # 与旧版对齐：子串匹配前统一小写
        filtered = bool(kw or start_ms is not None or end_ms is not None)
        base = {"ok": False, "lines": [], "total_matched": 0,
                "truncated": False, "cap": FULL_LOG_CAP,
                "filtered": filtered, "fallback": False, "files": 0,
                "reason": ""}

        if self.persister is None:
            base.update(self._full_from_memory(
                scope, node, source, kw, start_ms, end_ms))
            base["reason"] = "当前为演示模式或已关闭落盘，无历史文件，显示内存中的最近日志"
            return base

        prefix = "%s_%s_%s.log" % (
            LogPersister._safe(scope), LogPersister._safe(node),
            LogPersister._safe(source))
        root = self.persister.base_dir
        files: List[str] = []
        try:
            if os.path.isdir(root):
                for day in sorted(os.listdir(root)):  # YYYYMMDD 字典序即时间序
                    path = os.path.join(root, day, prefix)
                    if os.path.isfile(path):
                        files.append(path)
        except OSError as exc:
            base.update(self._full_from_memory(
                scope, node, source, kw, start_ms, end_ms))
            base["reason"] = "读取落盘目录失败: %s" % exc
            return base
        if not files:
            base.update(self._full_from_memory(
                scope, node, source, kw, start_ms, end_ms))
            base["reason"] = "尚未落盘该日志源的历史文件（可能刚启动），显示内存中的最近日志"
            return base

        def iter_lines():
            for path in files:
                try:
                    with open(path, "r", encoding="utf-8",
                              errors="replace") as fh:
                        for raw in fh:
                            line = raw.rstrip("\n")
                            if line.startswith("#"):  # 跳过落盘器写的说明头
                                continue
                            yield line
                except OSError:
                    continue

        matched, total, truncated = select_log_lines(
            iter_lines(), kw=kw, start_ms=start_ms, end_ms=end_ms,
            cap=FULL_LOG_CAP)
        base.update({"ok": True, "lines": matched, "total_matched": total,
                     "truncated": truncated, "fallback": False,
                     "files": len(files)})
        return base

    def _full_from_memory(self, scope, node, source, kw, start_ms, end_ms):
        lines: List[str] = []
        poller = self._pollers.get(scope)
        if poller is not None:
            nodes = poller.snapshot().get("nodes", {})
            lines = (nodes.get(node, {})
                     .get("sources", {})
                     .get(source, {}).get("lines", []))
        matched, total, truncated = select_log_lines(
            lines, kw=kw, start_ms=start_ms, end_ms=end_ms,
            cap=FULL_LOG_CAP)
        return {"lines": matched, "total_matched": total,
                "truncated": truncated, "fallback": True, "files": 0}
