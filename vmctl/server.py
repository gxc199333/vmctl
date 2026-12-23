"""通用控制台 HTTP/SSE 服务（纯标准库 http.server，零第三方依赖）。

由旧 console_server.py 演进，核心变化是路由不再写死任何场景内容：
  - 动作、分组、工作流、日志源全部从加载的 Profile 派生，前端通过 GET /api/config 自描述；
  - 任务执行交给注入的 TaskManager（其 runner 再分派到真实驱动或 DemoEngine），本模块
    不 import libvirt / ssh，只做 HTTP 编解码、鉴权、SSE 转发；
  - 鉴权 token 从环境变量读取（VMCTL_CONSOLE_TOKEN），不写进 profile / 仓库；未设置时
    只允许本机回环访问，避免在不知情下裸奔。

为便于契约测试，业务逻辑收敛到无端口的 ConsoleApp.handle_request；main() 只负责装配。
"""
import json
import os
import queue
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse, parse_qs, unquote

from . import capabilities as caps
from .logging_service import LoggingError
from .model import ResourceKind
from .profile import Profile
from .tasks import TaskManager, TaskStore

TOKEN_ENV = "VMCTL_CONSOLE_TOKEN"
STATIC_METHODS = {"GET", "HEAD"}
# 视为「仅本机」的监听地址；其余（0.0.0.0 或具体网卡 IP）都算对网络暴露。
LOOPBACK_BINDS = {"127.0.0.1", "::1", "localhost"}


def default_route_ipv4() -> str:
    """返回系统默认路由使用的本机 IPv4；UDP connect 只查询路由，不发送数据。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 9))
            return sock.getsockname()[0]
    except OSError:
        return ""


class HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class ConsoleApp:
    """无端口的请求处理核心：输入 method/path/headers/body，输出 (status, headers, body)。"""

    def __init__(self,
                 profile: Profile,
                 manager: TaskManager,
                 token: Optional[str] = None,
                 web_root: Optional[str] = None,
                 clock: Callable[[], str] = None,
                 log_service=None,
                 demo: bool = False,
                 state_poller=None):
        self.profile = profile
        self.manager = manager
        self.token = token
        self.web_root = web_root
        # 是否离线演示模式：下发给前端，用于只在 demo 模式显示演示工具卡。
        self.demo = demo
        # 日志监控服务在 main() 装配后注入；未注入时 /api/logs/* 统一返回 503，
        # 保证只做任务契约测试的旧调用方无需感知该依赖。
        self.log_service = log_service
        # 真实模式的状态轮询器；未注入（demo/单测）时总览回落 profile 静态 state。
        self.state_poller = state_poller
        self._clock = clock or (
            lambda: time.strftime("%Y-%m-%dT%H:%M:%S"))
        self._lock = threading.Lock()

    # —— 对外入口 ——
    def handle_request(self, method: str, path: str,
                       headers: Dict[str, str], body: bytes,
                       remote_ip: str = "127.0.0.1"
                       ) -> Tuple[int, Dict[str, str], bytes]:
        try:
            parsed = urlparse(path)
            route, query = parsed.path, parse_qs(parsed.query)
            # EventSource 无法自定义请求头，允许 /api/stream 用 ?token= 携带令牌
            if route == "/api/stream" and query.get("token"):
                headers = dict(headers)
                headers.setdefault("X-Vmctl-Token", query["token"][0])
            self._authorize(method, path, headers, remote_ip)
            if route == "/api/config" and method == "GET":
                return self._json(200, self._config_payload())
            if route == "/api/resources" and method == "GET":
                return self._json(200, self._resources_payload())
            if route == "/api/tasks" and method == "GET":
                return self._json(200, {"tasks": self.manager.list()})
            if route.startswith("/api/tasks/") and method == "GET":
                return self._task_detail(route)
            if route == "/api/tasks" and method == "POST":
                return self._submit_task(self._read_json(body))
            if route.startswith("/api/tasks/") and method == "POST":
                return self._cancel_task(route)
            if route == "/api/activity" and method == "GET":
                return self._json(200, self.manager.snapshot())
            if route == "/api/logs/meta" and method == "GET":
                return self._json(200, self._log_service().meta())
            if route == "/api/logs/state" and method == "GET":
                return self._handle_log_state(query)
            if route == "/api/logs/full" and method == "GET":
                return self._handle_log_full(query)
            if route == "/api/logs/start" and method == "POST":
                return self._handle_log_start(self._read_json(body))
            if route == "/api/logs/stop" and method == "POST":
                return self._handle_log_stop(self._read_json(body))
            if route == "/api/logs/config" and method == "POST":
                return self._handle_log_config(self._read_json(body))
            if route == "/api/stream" and method == "GET":
                raise HttpError(426, "SSE 须由流式 Handler 接管，不走缓冲响应")
            if route in ("/", "/index.html") and method in STATIC_METHODS:
                return self._static("index.html", "text/html; charset=utf-8",
                                    body is None and method == "HEAD")
            if route.startswith("/assets/") and method in STATIC_METHODS:
                return self._static(route.lstrip("/"),
                                    _mime(route), method == "HEAD")
            raise HttpError(404, "未知接口: %s" % route)
        except HttpError as exc:
            return self._json(exc.status, {"error": exc.message})
        except Exception as exc:  # 兜底：内部错误不外泄堆栈
            return self._json(500, {"error": "内部错误: %s" % exc})

    # —— SSE 流：复用 TaskManager 订阅，带心跳，断开即摘监听器 ——
    def stream_events(self, headers: Dict[str, str], remote_ip: str,
                      query: Optional[Dict[str, List[str]]] = None):
        """生成 SSE 文本帧；先过鉴权，再订阅任务广播，心跳保活。"""
        if query and query.get("token"):
            headers = dict(headers)
            headers.setdefault("X-Vmctl-Token", query["token"][0])
        self._authorize("GET", "/api/stream", headers, remote_ip)
        listener = self.manager.subscribe()
        yield "retry: 3000\n\n"
        try:
            while True:
                try:
                    evt = listener.get(timeout=15)
                    yield "event: %s\ndata: %s\n\n" % (
                        evt["kind"],
                        json.dumps(evt["payload"], ensure_ascii=False))
                    if evt["kind"] == "resync":
                        # 队列溢出后已不再接收增量；结束旧流，让 EventSource 重连，
                        # 前端在 onopen 时重新拉取 REST 快照。
                        return
                except queue.Empty:
                    yield ": heartbeat\n\n"
        finally:
            self.manager.unsubscribe(listener)

    # —— 鉴权 ——
    def _authorize(self, method, path, headers, remote_ip) -> None:
        if not path.startswith("/api/"):
            return  # 静态资源不含敏感数据，放行
        if not self.token:
            if remote_ip in ("127.0.0.1", "::1", "localhost"):
                return
            raise HttpError(401, "未配置访问令牌，仅允许本机回环访问")
        presented = headers.get("X-Vmctl-Token") or _bearer(
            headers.get("Authorization"))
        if presented != self.token:
            raise HttpError(401, "访问令牌无效")

    # —— 自描述配置：前端据此渲染，不内置任何场景字面量 ——
    def _config_payload(self) -> Dict[str, Any]:
        p = self.profile
        return {
            "title": p.console.get("title", "vmctl 控制台"),
            "version": p.raw.get("version"),
            "groups": [{"name": g, "members": m} for g, m in p.groups.items()],
            "actions": [self._action_view(a) for a in p.actions.values()],
            "builtin_actions": caps.describe_for_config(),
            "workflows": [self._workflow_view(w) for w in p.workflows.values()],
            "log_views": {
                name: {"label": view.label,
                       "targets": [target.__dict__ for target in view.targets]}
                for name, view in p.log_views.items()},
            "resource_kinds": [k.value for k in ResourceKind],
            "demo": self.demo,
            "host_ip": default_route_ipv4(),
            "server_time": self._clock(),
        }

    def _action_view(self, action) -> Dict[str, Any]:
        return {"name": action.name, "label": action.label,
                "kinds": [k.value for k in action.kinds],
                "groups": list(action.groups),
                "resources": list(action.resources),
                "exclude_resources": list(action.exclude_resources),
                "providers": list(action.providers),
                "readonly": action.readonly,
                "has_script": bool(action.script),
                "params": [self._static_param_view(p) for p in action.params]}

    @staticmethod
    def _static_param_view(p) -> Dict[str, Any]:
        return {"name": p.name, "label": p.label, "type": p.ptype,
                "source": "static", "options": list(p.options),
                "default": p.default, "required": p.required}

    def _workflow_view(self, wf) -> Dict[str, Any]:
        def step_view(s):
            # 资源选择器的可选项由本步候选资源派生，不写死在 profile 里。
            eligible = {r.id for r in self.profile.resolve_step_targets(s)}

            def param_view(p):
                view = {"name": p.name, "label": p.label, "type": p.ptype,
                        "source": p.source, "default": p.default,
                        "required": p.required, "options": []}
                if p.source == "resource":
                    # 资源选择器：可选项由本步候选资源派生，不写死在 profile 里。
                    view["options"] = [{"id": rid, "label": rid}
                                       for rid in sorted(eligible)]
                else:
                    # static / group：选项就是 profile 声明的字符串白名单。
                    view["options"] = list(p.options)
                return view

            return {"action": s.action, "label": s.label,
                    "target_type": s.target_type,
                    "target": s.target,
                    "only_kinds": [k.value for k in s.only_kinds],
                    "only_fields": dict(s.only_fields),
                    "optional": s.optional,
                    "optional_key": s.optional_key,
                    "params": [param_view(p) for p in s.params]}
        return {"name": wf.name, "label": wf.label,
                "common_params": [self._static_param_view(p)
                                  for p in wf.common_params],
                "steps": [step_view(s) for s in wf.steps]}

    def _resources_payload(self) -> Dict[str, Any]:
        resource_caps = caps.resource_capabilities(self.profile)
        # 真实模式下轮询缓存是状态唯一动态来源；无轮询器（demo/测试）回落静态 state。
        polled = self.state_poller.snapshot() if self.state_poller else {}
        out = []
        for rid, res in self.profile.resources.items():
            out.append({
                "id": rid, "kind": res.kind.value, "provider": res.provider,
                "providers": list(res.providers),
                "groups": res.groups, "address": res.address,
                "protected": res.protected,
                "state": polled.get(rid) or res.state.value,
                "builtin_actions": resource_caps.get(rid, []),
                "extra": res.extra,
            })
        return {"resources": out}

    def _task_detail(self, route: str) -> Tuple[int, Dict[str, str], bytes]:
        tid = route.rsplit("/", 1)[-1]
        task = self.manager.get(tid)
        if not task:
            raise HttpError(404, "任务不存在: %s" % tid)
        return self._json(200, task)

    def _submit_task(self, payload: Dict[str, Any]) -> Tuple[
            int, Dict[str, str], bytes]:
        action_name = payload.get("action")
        target = payload.get("target", "")
        if not action_name:
            raise HttpError(400, "缺少 action")
        # 动作必须在白名单内：profile 声明的动作/工作流，或内置能力动作（vm.*）；
        # 前端无法提交这三类之外的命令。
        if action_name not in self.profile.actions and \
                action_name not in self.profile.workflows and \
                not caps.is_builtin_action(action_name) and \
                not action_name.startswith("demo:"):
            raise HttpError(403, "动作未在白名单声明: %s" % action_name)
        if caps.is_builtin_action(action_name):
            # 支持单资源或分组；分组内不适用的成员由执行内核跳过。
            resource_caps = caps.resource_capabilities(self.profile)
            if not target:
                raise HttpError(400, "内置动作 %s 必须指定目标资源或分组"
                                % action_name)
            if target in self.profile.resources:
                targets = [target]
            elif target in self.profile.groups:
                targets = self.profile.groups[target]
            else:
                raise HttpError(404, "目标资源或分组不存在: %s" % target)
            if not any(action_name in resource_caps.get(rid, [])
                       for rid in targets):
                raise HttpError(403,
                                "目标 %s 不支持内置动作 %s"
                                % (target, action_name))
        readonly = bool(payload.get("readonly"))
        if action_name in self.profile.actions:
            readonly = self.profile.actions[action_name].readonly
        elif caps.is_builtin_action(action_name):
            readonly = caps.get_builtin_action(action_name).readonly
        argv = [action_name]
        if target:
            argv.append(target)
        for key, value in (payload.get("params") or {}).items():
            argv += ["--%s" % key, str(value)]
        title = payload.get("title") or "%s %s" % (action_name, target)
        tid = self.manager.submit(action_name, argv, title,
                                  readonly=readonly)
        return self._json(202, {"task_id": tid})

    def _cancel_task(self, route: str) -> Tuple[int, Dict[str, str], bytes]:
        # 兼容 POST /api/tasks/<id>/cancel 与 POST /api/tasks/<id> 两种写法：
        # 剥掉前缀与可选的 /cancel 后缀，剩下的才是任务 id（旧实现取末段会把
        # "cancel" 当成 id，导致取消永远命中"任务不存在"）。id 经 URL 解码，
        # 对齐前端 encodeURIComponent。
        body = route[len("/api/tasks/"):]
        if body.endswith("/cancel"):
            body = body[: -len("/cancel")]
        tid = unquote(body)
        ok, _task, reason = self.manager.cancel(tid)
        if not ok:
            raise HttpError(409, reason or "任务不可取消")
        return self._json(200, {
            "cancelled": tid, "activity": self.manager.snapshot()})

    # —— 静态资源 ——
    def _static(self, rel: str, content_type: str, head: bool
                ) -> Tuple[int, Dict[str, str], bytes]:
        if not self.web_root:
            raise HttpError(404, "未配置前端目录")
        # 防目录穿越：规范化后必须仍落在 web_root 内。
        base = os.path.abspath(self.web_root)
        full = os.path.abspath(os.path.join(base, rel))
        if not full.startswith(base + os.sep) and full != base:
            raise HttpError(403, "非法路径")
        if not os.path.isfile(full):
            raise HttpError(404, "资源不存在: %s" % rel)
        with open(full, "rb") as fh:
            data = fh.read()
        headers = {"Content-Type": content_type,
                   "Content-Length": str(len(data)),
                   "Cache-Control": "no-cache"}
        return 200, headers, (b"" if head else data)

    # —— 日志监控：/api/logs/* 全部转发给 LoggingService，HTTP 层只做编解码 ——
    def _log_service(self):
        if self.log_service is None:
            raise HttpError(503, "日志监控未装配")
        return self.log_service

    def _handle_log_state(self, query: Dict[str, List[str]]
                          ) -> Tuple[int, Dict[str, str], bytes]:
        scope = (query.get("scope") or [None])[0]
        try:
            return self._json(200, self._log_service().state(scope or None))
        except LoggingError as exc:
            raise HttpError(exc.status, exc.message)

    def _handle_log_full(self, query: Dict[str, List[str]]
                         ) -> Tuple[int, Dict[str, str], bytes]:
        scope = (query.get("scope") or [""])[0].strip()
        node = (query.get("node") or [""])[0].strip()
        source = (query.get("source") or [""])[0].strip()
        if not scope or not node or not source:
            # 与旧版对齐：三必填缺失直接 400，杜绝任意文件读取的试探空间
            raise HttpError(400, "full 检索必须提供 scope、node、source 三个参数")
        kw = (query.get("kw") or [""])[0] or None
        start_ms = _query_epoch(query, "start")
        end_ms = _query_epoch(query, "end")
        try:
            return self._json(200, self._log_service().full(
                scope, node, source, kw=kw,
                start_ms=start_ms, end_ms=end_ms))
        except LoggingError as exc:
            raise HttpError(exc.status, exc.message)

    def _handle_log_start(self, payload: Dict[str, Any]
                          ) -> Tuple[int, Dict[str, str], bytes]:
        scope = payload.get("scope")
        if not scope or not isinstance(scope, str):
            raise HttpError(400, "缺少 scope")
        try:
            return self._json(200, self._log_service().start(scope))
        except LoggingError as exc:
            raise HttpError(exc.status, exc.message)

    def _handle_log_stop(self, payload: Dict[str, Any]
                         ) -> Tuple[int, Dict[str, str], bytes]:
        return self._json(200, self._log_service().stop(payload.get("scope")))

    def _handle_log_config(self, payload: Dict[str, Any]
                           ) -> Tuple[int, Dict[str, str], bytes]:
        scope = payload.get("scope")
        if not scope or not isinstance(scope, str):
            raise HttpError(400, "缺少 scope")
        try:
            result = self._log_service().configure(
                scope, interval=_opt_int(payload, "interval"),
                tail_lines=_opt_int(payload, "tail_lines"),
                keep_lines=_opt_int(payload, "keep_lines"))
        except LoggingError as exc:
            raise HttpError(exc.status, exc.message)
        return self._json(200, result)

    # —— 工具 ——
    @staticmethod
    def _read_json(body: bytes) -> Dict[str, Any]:
        if not body:
            raise HttpError(400, "请求体为空")
        try:
            data = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise HttpError(400, "请求体不是合法 JSON")
        if not isinstance(data, dict):
            raise HttpError(400, "请求体必须是 JSON 对象")
        return data

    @staticmethod
    def _json(status: int, payload: Any
              ) -> Tuple[int, Dict[str, str], bytes]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return status, {"Content-Type": "application/json; charset=utf-8",
                        "Content-Length": str(len(data))}, data


def _bearer(header: Optional[str]) -> Optional[str]:
    if header and header.startswith("Bearer "):
        return header[7:].strip()
    return None


def _opt_int(payload: Dict[str, Any], key: str) -> Optional[int]:
    """从 JSON body 取可选整数参数；缺省返回 None，类型错误回 400。"""
    if key not in payload or payload[key] is None:
        return None
    try:
        return int(payload[key])
    except (TypeError, ValueError):
        raise HttpError(400, "参数 %s 必须是整数" % key)


def _query_epoch(query: Dict[str, List[str]], key: str) -> Optional[int]:
    """解析 query 中的 epoch 毫秒参数；缺省 None，非整数回 400。"""
    raw = (query.get(key) or [""])[0].strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        raise HttpError(400, "参数 %s 必须是 epoch 毫秒整数" % key)


def _mime(path: str) -> str:
    lower = path.lower()
    if lower.endswith(".js"):
        return "application/javascript; charset=utf-8"
    if lower.endswith(".css"):
        return "text/css; charset=utf-8"
    if lower.endswith(".svg"):
        return "image/svg+xml"
    if lower.endswith(".json"):
        return "application/json; charset=utf-8"
    return "application/octet-stream"


class _Handler(BaseHTTPRequestHandler):
    app: ConsoleApp = None  # 由 make_server 注入

    def _dispatch(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length) if length else b""
        headers = {k: v for k, v in self.headers.items()}
        remote = self.client_address[0] if self.client_address else "127.0.0.1"
        status, resp_headers, data = self.app.handle_request(
            self.command, self.path, headers, body, remote)
        self.send_response(status)
        for key, value in resp_headers.items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and data:
            self.wfile.write(data)

    def do_GET(self):
        if urlparse(self.path).path == "/api/stream":
            self._serve_sse()
            return
        self._dispatch()

    def _serve_sse(self):
        headers = {k: v for k, v in self.headers.items()}
        remote = self.client_address[0] if self.client_address else "127.0.0.1"
        query = parse_qs(urlparse(self.path).query)
        try:
            stream = self.app.stream_events(headers, remote, query)
            first = next(stream)  # 鉴权失败会在此抛 HttpError
        except HttpError as exc:
            self.send_response(exc.status)
            self.send_header("Content-Type",
                             "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(
                {"error": exc.message}, ensure_ascii=False).encode("utf-8"))
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            self.wfile.write(first.encode("utf-8"))
            self.wfile.flush()
            for frame in stream:
                self.wfile.write(frame.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError,
                ConnectionAbortedError):
            pass  # 浏览器断开 SSE 属正常，不打错误栈
        finally:
            stream.close()

    def do_POST(self):
        self._dispatch()

    def do_HEAD(self):
        self._dispatch()

    def log_message(self, *_args):
        pass  # 静默默认访问日志，避免污染控制台输出


class _QuietHTTPServer(ThreadingHTTPServer):
    """客户端中途断开（含 Windows 的 ConnectionAbortedError）不打错误栈。"""

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError,
                            ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


def build_app(profile_path: str,
              runner: Callable[[Dict, TaskManager], int],
              web_root: Optional[str] = None) -> ConsoleApp:
    """装配：加载 profile、构建带落盘的 TaskManager 与 token 鉴权的 ConsoleApp。"""
    from .profile import Profile as _P
    profile = _P.load(profile_path)
    store_path = profile.console.get("task_store", "data/tasks.jsonl")
    retain = int(profile.console.get("task_retain_days", 7))
    store = None if retain <= 0 else TaskStore(store_path, retain)
    manager = TaskManager(runner, history=int(
        profile.console.get("history", 100)), store=store)
    token = os.environ.get(TOKEN_ENV)
    return ConsoleApp(profile, manager, token=token, web_root=web_root)


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    _source_profile = os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "profile.json")
    _cwd_profile = os.path.abspath("profile.json")
    _default_profile = (_cwd_profile if os.path.isfile(_cwd_profile)
                        else _source_profile)
    parser = argparse.ArgumentParser(description="vmctl 通用控制台")
    parser.add_argument("--profile", default=_default_profile,
                        help="profile.json 路径（优先当前目录，其次源码根目录）")
    parser.add_argument("--web-root", default=None, help="前端静态目录")
    parser.add_argument("--demo", action="store_true",
                        help="演示模式：不连真实驱动，用 DemoEngine 回放模拟事件")
    args = parser.parse_args(argv)
    # 前端随 Python 包发布；源码运行与 wheel 安装使用同一份 vmctl/web。
    if not args.web_root:
        args.web_root = os.path.join(os.path.dirname(
            os.path.abspath(__file__)), "web")
    profile = Profile.load(args.profile)
    # 两种运行模式共用同一套任务队列/事件契约：
    #   默认：build_providers 装配真实驱动，RealEngine 把动作落到 provider；
    #   --demo：回落 DemoEngine，无 hypervisor/SSH 也能独立启动演示，不产生真实副作用。
    # 引擎在首次拿到 manager 时惰性构造（build_app 内部才创建 TaskManager）。
    if args.demo:
        from .demo import DemoEngine

        def _runner(task, manager):
            engine = getattr(_runner, "_engine", None)
            if engine is None:
                engine = DemoEngine(profile, manager)
                _runner._engine = engine
            return engine.runner(task, manager)
    else:
        from .runtime import RealEngine, build_providers

        providers = build_providers(profile)

        def _runner(task, manager):
            engine = getattr(_runner, "_engine", None)
            if engine is None:
                engine = RealEngine(profile, manager, providers)
                _runner._engine = engine
            return engine.runner(task, manager)

    app = build_app(args.profile, _runner, web_root=args.web_root)
    app.demo = bool(args.demo)
    # 日志监控装配：真实模式注入 providers 与落盘器（可被 env 急停）；
    # 演示模式用内置 fake collector，强制不落盘，避免假日志污染复盘目录。
    from .logging_service import LoggingService, build_persister
    if args.demo:
        app.log_service = LoggingService.demo(profile, app.manager)
    else:
        app.log_service = LoggingService(
            profile, providers=providers, manager=app.manager,
            persister=build_persister(profile))
    # 真实模式启动后台状态轮询：变化经统一广播通道推 resource_state 事件，
    # 前端据此刷新总览；demo 模式由 DemoEngine 自产状态事件，不启用本线程。
    state_poller = None
    if not args.demo:
        from .state_poller import StatePoller
        state_poller = StatePoller(
            providers,
            interval=profile.console.get("state_interval", 10),
            on_change=lambda payload: app.manager.broadcast(
                "resource_state", payload))
        app.state_poller = state_poller
        state_poller.start()
    bind = profile.console.get("bind", "127.0.0.1")
    port = int(profile.console.get("port", 18080))
    server = _QuietHTTPServer((bind, port), _Handler)
    _Handler.app = app
    mode = "演示模式" if args.demo else "真实驱动模式"
    print("vmctl 控制台监听 http://%s:%d （%s，token 鉴权: %s）"
          % (bind, port, mode, "开启" if app.token else "关闭"))
    # 无令牌可达性提示：回环绑定本就只对本机安全；非回环绑定（0.0.0.0/网卡 IP）端口
    # 真实对外暴露，虽 /api 对非回环请求一律 401，仍须醒目警告，避免误以为「仅本机可达」。
    if not app.token:
        if bind in LOOPBACK_BINDS:
            print("  提示: 未设置 %s，仅本机回环可访问；需要远程访问请先设置令牌。" % TOKEN_ENV)
        else:
            print("  [警告] bind=%s 对网络暴露且未设置 %s：远程可打开控制台页面，/api 对非回环请求一律 401。"
                  % (bind, TOKEN_ENV))
            print("         生产环境请用 install.sh install --token <令牌> 安装；"
                  "前台调试可 export %s=<令牌> 后重启。" % TOKEN_ENV)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if state_poller is not None:
            state_poller.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
