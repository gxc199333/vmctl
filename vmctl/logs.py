"""通用只读日志采集引擎（纯标准库）。

由旧 log_collector.py 演进，但剥离所有比赛场景词汇：采集什么源、用什么远程命令、
行级怎么改写，全部由 profile 的 LogSourceSpec 与 provider 决定，本模块只保留与业务
无关的通用机制：

  - 分段解析：一次 SSH 采集一个节点的多个日志源，用 SECTION/END 标记切分；
  - 有界缓冲：每源只保留尾部 keep_lines 行，内存不随日志总量膨胀；
  - 哈希去重：按内容 md5 判断是否变化，未变化的源不进增量回调；
  - 钩子接入：解析出原始行后交给 provider.read_log_source 跑 profile 声明的钩子链，
    未声明钩子时恒为 identity，原始日志零改写；
  - 按天落盘：新增行增量追加到本地按天目录，过期天自动清理（落盘失败静默）；
  - 轮询线程：周期触发，采集异常不打死线程，变化经 on_update 回调外推（SSE/HTTP 由上层接）。

远程连接方式以 Collector 回调注入：上层用 provider.build_log_command 生成只读命令、
经 transport 执行器跑通后，把分段文本回灌给本引擎；测试可替换为内存假采集器，
不连真实 SSH。引擎本身不 import 任何 transport，保持与连接方式解耦。
"""
import hashlib
import os
import re
import shutil
import threading
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple

from .model import LogSourceSpec, Resource
from .providers.base import BaseProvider
from .transports import render_args

# 页面/配置可调范围，防止把连接流量与内存撑爆（沿用旧采集器口径）。
DEFAULT_INTERVAL = 4
INTERVAL_RANGE = (1, 60)
TAIL_RANGE = (20, 2000)
KEEP_RANGE = (50, 5000)
DEFAULT_TAIL = 200
DEFAULT_KEEP = 300

# 远程分段标记（日志行几乎不可能以此开头）。
MARK = "@@@VMCTL_LOG@@@"

# full 历史检索单次最多返回/扫描行数，防止大文件把内存与响应撑爆（对齐旧采集器口径）。
FULL_LOG_CAP = 10000

# 文件名兜底净化（资源/源 key 本就是白名单标识，这里再防一次目录穿越）。
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def clamp(value: int, rng: Tuple[int, int]) -> int:
    """把整数钳制到范围内；非法输入回落为下界。"""
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = rng[0]
    return max(rng[0], min(rng[1], value))


def build_segment_script(resource: Resource,
                         sources: List[LogSourceSpec],
                         tail_lines: int = DEFAULT_TAIL) -> str:
    """把一组日志源拼成一段只读 shell 脚本，输出带 SECTION/END 分段标记。

    远程命令本体由各源 backend 固定（tail/docker logs/ls），target 经 render_args 按
    目标资源自身字段做占位符渲染（未知字段 fail-close），前端无法传入任何路径。
    """
    parts = ["M=%s" % MARK,
             'sec() { echo "$M SECTION $1"; }',
             'endsec() { echo "$M END"; }']
    for source in sources:
        target = render_args([source.target], resource)[0]
        parts.append("sec %s" % source.key)
        tail = int(source.tail_lines or tail_lines)
        if source.backend == "file":
            parts.append(
                "tail -n %d %s 2>/dev/null || echo '[不可读或不存在: %s]'"
                % (tail, target, target))
        elif source.backend == "docker":
            parts.append(
                "if command -v docker >/dev/null 2>&1; then "
                "docker logs --tail %d %s 2>&1 || echo '[容器未运行: %s]'; "
                "else echo '[节点无 docker]'; fi"
                % (tail, target, target))
        elif source.backend == "outfiles":
            parts.append("ls -lh %s 2>/dev/null || echo '[目录不可读: %s]'"
                         % (target, target))
        else:
            # 未知 backend 在 profile 加载期已被拒，这里 fail-close 兜底。
            raise ValueError("未知日志 backend: %r" % source.backend)
        parts.append("endsec")
    parts.append('echo "$M DONE"')
    return "\n".join(parts)


def parse_segments(raw: str, sources: List[LogSourceSpec],
                   keep_lines: int = DEFAULT_KEEP) -> Dict[str, Dict]:
    """把带分段标记的输出解析成 {source_key: source_state}。

    远端缺失的源补一个 ok=False 占位，保证上层结构稳定；未闭合的 SECTION 兜底收口。
    """
    labels = {s.key: s.label for s in sources}
    backends = {s.key: s.backend for s in sources}
    result: Dict[str, Dict] = {}
    cur: Optional[str] = None
    buf: List[str] = []
    for line in raw.splitlines():
        if line.startswith(MARK + " SECTION"):
            cur = line.split()[2]
            buf = []
            continue
        if line.startswith(MARK + " END"):
            if cur is not None:
                result[cur] = _make_source(
                    labels.get(cur, cur), backends.get(cur, "file"),
                    buf, keep_lines)
            cur = None
            continue
        if cur is not None:
            buf.append(line)
    if cur is not None:  # 远端异常未给 END，兜底收口
        result[cur] = _make_source(
            labels.get(cur, cur), backends.get(cur, "file"), buf, keep_lines)
    for source in sources:
        result.setdefault(source.key, {
            "label": source.label, "type": source.backend,
            "lines": [], "content": "", "ok": False,
            "error": "本轮未采集到"})
    return result


def _make_source(label: str, backend: str, buf: List[str],
                 keep_lines: int) -> Dict:
    lines = buf[-keep_lines:]
    return {"label": label, "type": backend, "lines": lines,
            "content": "\n".join(lines), "ok": True, "error": None}


def _digest(content: str) -> str:
    return hashlib.md5(content.encode("utf-8", "replace")).hexdigest()


# ----------------------------------------------------------------- 历史行筛选
# 月份名 -> JS 风格 0-based 序号（Apache 英文日志），解析后转 datetime 时再 +1。
_APACHE_MONTH = {name: i for i, name in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}
# 捕获组：1年 2月 3日 4时 5分 6秒 7小数秒(可选) 8时区 Z/±HH:MM(可选)
_ISO_TIME_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})"
    r"(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?")
_APACHE_TIME_RE = re.compile(
    r"^\[[A-Z][a-z]{2} ([A-Z][a-z]{2}) (\d{2}) "
    r"(\d{2}):(\d{2}):(\d{2})(?:\.\d+)? (\d{4})\]")


def parse_line_time_ms(line: str, prev_ms: Optional[int]) -> Optional[int]:
    """解析单行时间为 epoch 毫秒；解析不到时就近继承 prev_ms（首行无时间为 None）。

    naive（无偏移）按本机时区，Z 按 UTC，±HH:MM 按显式偏移；Apache 英文月按本机时区
    构造。精度到毫秒，微秒截断。与前端 parseLineTime 语义对齐。
    """
    text = str(line if line is not None else "")
    m = _ISO_TIME_RE.match(text)
    if m:
        try:
            year, mon, day, hh, mm, ss = (int(m.group(i)) for i in range(1, 7))
            frac = m.group(7)
            ms = int((frac + "000")[:3]) if frac else 0
            tz = m.group(8)
            if tz:
                if tz == "Z":
                    tzinfo = timezone.utc
                else:
                    sign = 1 if tz[0] == "+" else -1
                    digits = tz[1:].replace(":", "")
                    oh, om = int(digits[:2]), int(digits[2:4])
                    tzinfo = timezone(sign * timedelta(hours=oh, minutes=om))
                dt = datetime(year, mon, day, hh, mm, ss, ms * 1000, tzinfo)
            else:
                dt = datetime(year, mon, day, hh, mm, ss, ms * 1000)
            return int(dt.timestamp() * 1000)
        except (ValueError, OverflowError):
            pass
    m = _APACHE_TIME_RE.match(text)
    if m and m.group(1) in _APACHE_MONTH:
        try:
            dt = datetime(int(m.group(6)), _APACHE_MONTH[m.group(1)] + 1,
                          int(m.group(2)), int(m.group(3)),
                          int(m.group(4)), int(m.group(5)))
            return int(dt.timestamp() * 1000)
        except (ValueError, OverflowError):
            pass
    return prev_ms


def _line_matches(line: str, t_ms: Optional[int], kw: Optional[str],
                  start_ms: Optional[int], end_ms: Optional[int]) -> bool:
    """单行是否命中筛选。kw 已由调用方 lower()；存在时间条件时无时间戳行不显示。"""
    if start_ms is not None or end_ms is not None:
        if t_ms is None:
            return False
        if start_ms is not None and t_ms < start_ms:
            return False
        if end_ms is not None and t_ms > end_ms:
            return False
    if kw and kw not in line.lower():
        return False
    return True


def select_log_lines(lines, kw=None, start_ms=None, end_ms=None,
                     cap=FULL_LOG_CAP):
    """对任意行序列跑统一的时间继承 + 筛选 + 尾部 cap 截断（落盘流式与内存 fallback 共用）。

    返回 (matched_list, total_matched, truncated)。
    """
    need_time = start_ms is not None or end_ms is not None
    prev_ms = None
    matched = deque(maxlen=cap)
    total = 0
    for line in lines:
        # 时间继承必须对每行推进（即使该行被过滤），否则后续无时间戳行会丢失继承链
        if need_time:
            prev_ms = parse_line_time_ms(line, prev_ms)
        if _line_matches(line, prev_ms, kw, start_ms, end_ms):
            total += 1
            matched.append(line)
    return list(matched), total, total > cap


class LogPersister:
    """把每个日志源的新增行增量追加到本地，按天分目录并清理过期天。

    落盘失败一律静默（OSError 吞掉），绝不影响采集主流程。线程安全：轮询 worker
    可能并发调用，内部用锁保护，文件按 (scope,node,source) 唯一。
    """

    def __init__(self, base_dir: str, retain_days: int = 7):
        self.base_dir = base_dir
        self.retain_days = retain_days
        self._anchors: Dict[Tuple[str, str, str], List[str]] = {}
        self._lock = threading.Lock()
        self._last_clean_day: Optional[str] = None

    @staticmethod
    def _safe(name: str) -> str:
        return _SAFE_NAME_RE.sub("_", str(name)) or "unknown"

    @staticmethod
    def _overlap_size(previous: List[str], current: List[str]) -> int:
        """返回 previous 后缀与 current 前缀的最长重叠长度（KMP）。"""
        width = len(current)
        failure = [0] * width
        for i in range(1, width):
            j = failure[i - 1]
            while j and current[i] != current[j]:
                j = failure[j - 1]
            if current[i] == current[j]:
                j += 1
            failure[i] = j

        matched = 0
        last = len(previous) - 1
        for i, line in enumerate(previous):
            while matched and (matched == width or line != current[matched]):
                matched = failure[matched - 1]
            if matched < width and line == current[matched]:
                matched += 1
            if matched == width and i != last:
                # 完整匹配发生在 previous 中途，回退后继续寻找真正的后缀。
                matched = failure[matched - 1]
        return matched

    def append_incremental(self, scope: str, node: str, source: str,
                           new_lines: List[str]) -> None:
        try:
            with self._lock:
                key = (scope, node, source)
                if not new_lines:
                    # 空帧也是新的窗口状态；保留“首帧尚未采集”的 None 语义。
                    if key in self._anchors:
                        self._anchors[key] = []
                    return
                day = time.strftime("%Y%m%d")
                if day != self._last_clean_day:
                    self._cleanup_old(day)
                    self._last_clean_day = day
                day_dir = os.path.join(self.base_dir, day)
                os.makedirs(day_dir, exist_ok=True)
                fname = "%s_%s_%s.log" % (
                    self._safe(scope), self._safe(node), self._safe(source))
                path = os.path.join(day_dir, fname)
                file_exists = os.path.exists(path)
                previous = self._anchors.get(key) if file_exists else None
                header = None
                if previous is None:
                    inc = list(new_lines)
                    if not file_exists:
                        header = "# vmctl 采集 scope=%s node=%s source=%s 起始 %s" % (
                            scope, node, source,
                            time.strftime("%Y-%m-%d %H:%M:%S"))
                else:
                    # tail 窗口是滑动序列，不能只定位上一帧最后一行：同一文本
                    # 在一帧中重复出现时，单行锚点会把新增行误判为空增量。
                    overlap = self._overlap_size(previous, new_lines)
                    if overlap:
                        inc = list(new_lines[overlap:])
                    else:
                        # 远程轮转/窗口整体滚动：标注后全量写，宁可重复也不漏日志。
                        inc = list(new_lines)
                        header = "# 检测到日志窗口跳变，写入当前快照 %d 行 %s" % (
                            len(inc), time.strftime("%Y-%m-%d %H:%M:%S"))
                if not inc:
                    self._anchors[key] = list(new_lines)
                    return
                with open(path, "a", encoding="utf-8", errors="replace") as fh:
                    if header:
                        fh.write(header + "\n")
                    for line in inc:
                        fh.write(line + "\n")
                self._anchors[key] = list(new_lines)
        except OSError:
            pass

    def _cleanup_old(self, today_str: str) -> None:
        """删除早于保留期的按天目录；YYYYMMDD 字典序即时间序。"""
        try:
            threshold = (date.today()
                         - timedelta(days=self.retain_days)).strftime("%Y%m%d")
            if not os.path.isdir(self.base_dir):
                return
            for name in os.listdir(self.base_dir):
                full = os.path.join(self.base_dir, name)
                if (os.path.isdir(full)
                        and re.match(r"^\d{8}$", name)
                        and name < threshold):
                    shutil.rmtree(full, ignore_errors=True)
        except OSError:
            pass


# 采集器签名：给资源与其日志源，返回 (ok, 原始分段输出/错误文本)。
Collector = Callable[[Resource, List[LogSourceSpec]], Tuple[bool, str]]


class LogBuffer:
    """单节点日志内存态：按内容哈希去重，维护有界缓冲并可选落盘。"""

    def __init__(self, scope: str, resource: Resource,
                 persister: Optional[LogPersister] = None):
        self.scope = scope
        self.resource = resource
        self._persister = persister
        self._hashes: Dict[str, str] = {}
        self.sources: Dict[str, Dict] = {}
        self.ok: Optional[bool] = None
        self.error: Optional[str] = None
        self.latency_ms: int = 0
        self.updated_at: str = ""

    def merge(self, source_states: Dict[str, Dict], ok: bool,
              error: Optional[str], latency_ms: int) -> Optional[Dict]:
        """合并一轮采集结果；返回节点快照，无变化且连通性未变时返回 None。"""
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        changed = False
        prev_ok = self.ok
        for key, state in source_states.items():
            digest = _digest(state.get("content", ""))
            if self._hashes.get(key) != digest:
                self._hashes[key] = digest
                state["updated_at"] = now
                changed = True
                if self._persister:
                    self._persister.append_incremental(
                        self.scope, self.resource.id, key,
                        state.get("lines", []))
            else:
                state["updated_at"] = self.sources.get(key, {}).get(
                    "updated_at", now)
        self.sources = source_states
        self.ok = ok
        self.error = error
        self.latency_ms = latency_ms
        self.updated_at = now
        if not changed and prev_ok == ok:
            return None
        return self.snapshot()

    def snapshot(self) -> Dict:
        return {
            "node": self.resource.id, "ok": self.ok, "error": self.error,
            "latency_ms": self.latency_ms, "updated_at": self.updated_at,
            "sources": self.sources,
        }


class LogPoller:
    """按 scope（通常是组/级别）周期性轮询一组资源的日志源。

    线程模型与旧 LogMonitor 一致：后台守护线程 + Event 可中断等待；采集异常经
    on_status 外推而不打死线程。资源->日志源清单由 profile 决定，轮询对象显式传入，
    不内置任何 l1/l2 等场景词汇。
    """

    def __init__(self,
                 targets: List[Tuple[Resource, List[LogSourceSpec]]],
                 collector: Collector,
                 provider: Optional[BaseProvider] = None,
                 interval: int = DEFAULT_INTERVAL,
                 tail_lines: int = DEFAULT_TAIL,
                 keep_lines: int = DEFAULT_KEEP,
                 persister: Optional[LogPersister] = None,
                 on_update: Optional[Callable[[str, Dict], None]] = None,
                 on_status: Optional[Callable[[str, Dict], None]] = None):
        self._targets = [(resource, sources)
                         for resource, sources in targets if sources]
        self._collector = collector
        self._provider = provider
        self.persister = persister
        self.interval = clamp(interval, INTERVAL_RANGE)
        self.tail_lines = clamp(tail_lines, TAIL_RANGE)
        self.keep_lines = clamp(keep_lines, KEEP_RANGE)
        self._on_update = on_update or (lambda scope, payload: None)
        self._on_status = on_status or (lambda scope, payload: None)
        self._buffers: Dict[str, LogBuffer] = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._scope: Optional[str] = None

    def configure(self, interval: Optional[int] = None,
                  tail_lines: Optional[int] = None,
                  keep_lines: Optional[int] = None) -> Dict:
        """运行期调整参数，越界自动钳制；返回实际生效值。"""
        with self._lock:
            changed = False
            if interval is not None:
                new_iv = clamp(interval, INTERVAL_RANGE)
                if new_iv != self.interval:
                    self.interval, changed = new_iv, True
            if tail_lines is not None:
                new_tail = clamp(tail_lines, TAIL_RANGE)
                if new_tail != self.tail_lines:
                    self.tail_lines, changed = new_tail, True
            if keep_lines is not None:
                new_keep = clamp(keep_lines, KEEP_RANGE)
                if new_keep != self.keep_lines:
                    self.keep_lines, changed = new_keep, True
            return {"interval": self.interval, "tail_lines": self.tail_lines,
                    "keep_lines": self.keep_lines, "changed": changed}

    def current_config(self) -> Dict:
        with self._lock:
            return {"interval": self.interval, "tail_lines": self.tail_lines,
                    "keep_lines": self.keep_lines,
                    "interval_range": list(INTERVAL_RANGE),
                    "tail_range": list(TAIL_RANGE),
                    "keep_range": list(KEEP_RANGE)}

    # —— 生命周期 ——
    def start(self, scope: str) -> Dict:
        with self._lock:
            self._scope = scope
            self._stop.clear()
            if self._thread and self._thread.is_alive():
                return self.snapshot()
            self._thread = threading.Thread(
                target=self._loop, name="vmctl-log-poller", daemon=True)
            self._thread.start()
        return self.snapshot()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            self._scope = None

    def is_running(self) -> bool:
        return bool(self._scope and self._thread
                    and self._thread.is_alive())

    def snapshot(self) -> Dict:
        with self._lock:
            return {
                "scope": self._scope, "running": self.is_running(),
                "interval": self.interval,
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "nodes": {rid: buf.snapshot()
                          for rid, buf in self._buffers.items()},
            }

    # —— 轮询 ——
    def _loop(self) -> None:
        while not self._stop.is_set():
            scope = self._scope
            if not scope:
                break
            try:
                self.cycle(scope)
            except Exception as exc:  # 采集异常不能打死线程
                self._on_status(scope, {"error": "采集周期异常: %s" % exc})
            self._stop.wait(self.interval)

    def cycle(self, scope: str) -> Dict:
        """跑一轮采集并合并；同步入口，测试可不启动线程直接驱动。"""
        changed_nodes: Dict[str, Dict] = {}
        for resource, sources in self._targets:
            node_state = self._collect_one(scope, resource, sources)
            if node_state is not None:
                changed_nodes[resource.id] = node_state
        if changed_nodes:
            self._on_update(scope, {"nodes": changed_nodes})
        return changed_nodes

    def _collect_one(self, scope: str, resource: Resource,
                     sources: List[LogSourceSpec]) -> Optional[Dict]:
        started = time.time()
        try:
            ok, raw = self._collector(resource, sources)
        except Exception as exc:  # 单节点失败降级为错误态，不影响其余节点
            ok, raw = False, str(exc)
        states = parse_segments(raw, sources, self.keep_lines)
        # 钩子在解析后接入：默认 identity，场景化改写由 profile 声明的钩子链完成。
        if self._provider is not None:
            for key, state in states.items():
                state["lines"] = self._provider.read_log_source(
                    resource, _find_spec(sources, key), state["lines"])
                state["content"] = "\n".join(state["lines"])
        latency = int((time.time() - started) * 1000)
        with self._lock:
            buffer = self._buffers.get(resource.id)
            if buffer is None:
                buffer = LogBuffer(scope, resource, self.persister)
                self._buffers[resource.id] = buffer
            return buffer.merge(states, ok,
                                None if ok else (raw[-200:] or "采集失败"),
                                latency)


def _find_spec(sources: List[LogSourceSpec], key: str) -> LogSourceSpec:
    for source in sources:
        if source.key == key:
            return source
    return LogSourceSpec(key=key, label=key, backend="file")
