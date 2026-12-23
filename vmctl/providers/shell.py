"""Shell 驱动：在 vmctl 本机或经 SSH 在远端主机执行声明式动作与日志命令。

``host`` 省略时直接启动本机进程；``host`` 可以是固定主机名，也可以是
``{{ip}}`` 等资源字段模板，由后台按资源选择连接目标。远端模式保留 rsync
部署同步、端口/密钥/sudo 与 TCP 状态探测；本机模式不做目录推送和状态观测。

资源清单由 profile 静态声明，list_resources 回显绑定资源。Windows 节点不允许
exec 与日志采集；VM 的电源/快照仍由 kvm provider 负责。
"""
import os
import shlex
import socket
from typing import List, Optional, Tuple

from ..model import (ActionSpec, LogSourceSpec, PowerState, ProfileError,
                     Resource, ResourceKind)
from ..transports import (Executor, SshTransport, default_executor,
                          render_args)
from .base import (CAP_ACTION, CAP_LIST, CAP_LOGS, CAP_STATE, BaseProvider,
                   CapabilityNotSupported, ProviderError)


class ShellProvider(BaseProvider):
    kind = ResourceKind.NODE

    def __init__(self, name: str, config: dict,
                 resources: Optional[List[Resource]] = None,
                 executor: Optional[Executor] = None):
        config = dict(config)
        self.host = str(config.get("host") or "").strip()
        self.remote = bool(self.host)
        capabilities = [CAP_LIST, CAP_ACTION, CAP_LOGS]
        if self.remote:
            capabilities.insert(1, CAP_STATE)
        config["capabilities"] = capabilities
        super().__init__(name, config)
        self.user = config.get("user", "root")
        self.port = int(config.get("port", 22))
        self.key_path = config.get("key_path") or config.get("key")
        self.sudo = bool(config.get("sudo", False))
        self.shell = str(config.get("shell") or "bash")
        # 远端部署根：deploy 脚本与同步目录都落到这里；缺省回退到动作自带 remote_dir。
        self.remote_root = config.get("remote_root", "")
        # 本地源根：action.sync_dirs 的相对路径拼到它下面；仅在有同步需求时才必须配置。
        self.local_root = config.get("local_root", "")
        # provider 级默认 deploy 脚本（动作级 script 优先）；都缺省则该动作只跑裸命令。
        self.default_script = config.get("script", "")
        # clean 只清理远端推送物；本机直接使用 local_root 中的源文件，必须强制禁用，
        # 即使配置了 clean=true 也不得删除本地脚本或目录。
        self.clean = self.remote and bool(config.get("clean", True))
        # 按本 provider 凭据构造的专属通道，rsync 与 ssh 共用，修复过去落到全局裸
        # SshTransport（root@22 无 key）的接线缺口。
        self.transport = SshTransport(
            user=self.user, port=self.port, key=self.key_path,
            sudo=self.sudo, host=self.host, shell=self.shell)
        self._resources = list(resources or [])
        self._executor = executor

    def bind_resources(self, resources: List[Resource]) -> None:
        """由 profile 加载层注入归属本 provider 的静态资源清单。"""
        self._resources = list(resources)

    def list_resources(self) -> List[Resource]:
        return list(self._resources)

    def get_state(self, rid: str) -> PowerState:
        resource = self._find(rid)
        if not self.remote:
            return PowerState.RUNNING
        if self.check_reachable(resource):
            return PowerState.RUNNING
        return PowerState.UNKNOWN

    def check_reachable(self, resource: Resource, timeout: float = 3.0) -> bool:
        if not self.remote:
            return True
        # 固定 host 直接探测；模板 host（如 {{ip}}）按当前资源渲染。未声明 host
        # 模板时回退资源管理 IP，最后才从 address 取主机部分。
        try:
            if self.host:
                host = render_args([self.host], resource)[0]
            else:
                host = str(
                    resource.extra.get("ip")
                    or resource.extra.get("host") or "").strip()
        except ProfileError:
            return False
        if not host and resource.address:
            host = resource.address.rpartition(":")[0] if ":" in resource.address \
                else resource.address
        if not host:
            return False
        try:
            with socket.create_connection((host, self.port), timeout=timeout):
                return True
        except OSError:
            return False

    def _find(self, rid: str) -> Resource:
        for resource in self._resources:
            if resource.id == rid:
                return resource
        raise CapabilityNotSupported("shell 资源不存在: %s" % rid)

    @staticmethod
    def _is_windows(resource: Resource) -> bool:
        return str(resource.extra.get("os", "")).lower() == "windows"

    def _remote_root(self, action: ActionSpec) -> str:
        """远端部署根：provider.remote_root 优先，回退动作 remote_dir，最后当前目录。"""
        return self.remote_root or action.remote_dir or "."

    def _deploy_script(self, action: ActionSpec) -> Optional[str]:
        """动作级 script 优先，缺省回退 provider 默认脚本；都没有返回 None（裸命令动作）。"""
        return action.script or self.default_script or None

    def _local_source(self, rel_path: str) -> str:
        """相对路径拼到 local_root；绝对路径原样返回。local_root 未配即 fail-close。"""
        rel_path = os.path.expanduser(rel_path)
        if os.path.isabs(rel_path):
            return rel_path
        if not self.local_root:
            raise ProviderError(
                "provider %s 使用相对 script/sync_dirs，但未声明 local_root 本地源根"
                % self.name)
        return os.path.join(self.local_root, rel_path)

    def run_action(self, resource: Resource, action: ActionSpec,
                   executor: Optional[Executor] = None,
                   params: Optional[dict] = None) -> Tuple[int, str]:
        if not action.accepts(resource.kind):
            raise CapabilityNotSupported(
                "动作 %s 不适用资源类型 %s" % (action.name, resource.kind))
        if self._is_windows(resource):
            raise CapabilityNotSupported(
                "Windows 节点 %s 不支持 shell exec（仅允许电源/快照）"
                % resource.id)
        if not self.remote:
            return self._run_local_action(resource, action, executor, params)
        return self._run_remote_action(resource, action, executor, params)

    def _run_local_action(self, resource: Resource, action: ActionSpec,
                          executor: Optional[Executor],
                          params: Optional[dict]) -> Tuple[int, str]:
        if action.sync_dirs:
            raise CapabilityNotSupported(
                "本机 shell provider %s 不支持 sync_dirs；目录同步请使用远端 shell"
                % self.name)
        rendered = render_args(action.args, resource, params)
        script = self._deploy_script(action)
        fn = executor or self._executor or default_executor
        env = dict(os.environ)
        env.update(action.env)

        if script:
            local_script = self._local_source(script)
            if not os.path.isfile(local_script):
                raise ProviderError(
                    "动作 %s 的本机脚本不存在: %s"
                    % (action.name, local_script))
            command = ""
            if action.remote_dir:
                workdir = render_args(
                    [action.remote_dir], resource, params)[0]
                command += "cd %s && " % shlex.quote(workdir)
            command += "%s %s" % (
                shlex.quote(self.shell), shlex.quote(local_script))
            if rendered:
                command += " " + " ".join(
                    shlex.quote(arg) for arg in rendered)
            argv = [self.shell, "-c", command]
        else:
            if not rendered:
                raise ProviderError("动作 %s 的 args 不能为空" % action.name)
            argv = rendered

        callback = getattr(fn, "on_progress", None)
        if callable(callback):
            callback(action.name, "执行本机命令")
        return fn(argv, env)

    def _run_remote_action(self, resource: Resource, action: ActionSpec,
                           executor: Optional[Executor],
                           params: Optional[dict]) -> Tuple[int, str]:
        fn = executor or self._executor
        script = self._deploy_script(action)
        sync_dirs = list(action.sync_dirs or [])

        def _progress(step: str, message: str) -> None:
            # RealEngine 给任务执行器挂接 on_progress；测试/CLI 的普通 executor 无此属性。
            callback = getattr(fn, "on_progress", None)
            if callable(callback):
                callback(step, message)

        # 无脚本、无同步目录：维持纯远程命令路径（与既有行为一致），不引入 rsync。
        if not script and not sync_dirs:
            if fn is None:
                return self.transport.run(action, resource, fn, params=params)
            request = self.transport.build(action, resource, params)
            _progress(action.name, "执行远程命令：%s" % request.argv[-1])
            return fn(request.argv, request.env)
        if fn is None:
            raise ProviderError(
                "shell provider %s 未注入执行器，无法执行同步动作 %s"
                % (self.name, action.name))

        # 让 transport 以最终生效的脚本与远端根构造执行命令。
        effective = self._effective_action(action, script)
        remote_root = self._remote_root(action)
        outputs: List[str] = []

        def _call(request) -> Tuple[int, str]:
            rc, out = fn(request.argv, request.env)
            outputs.append(out)
            return rc, out

        # 1) 远端建部署根目录。
        _progress("ssh", "创建远端目录：%s" % remote_root)
        rc, out = _call(self.transport.build_mkdir(resource, remote_root))
        if rc != 0:
            raise ProviderError(
                "动作 %s 创建远端目录 %s 失败（rc=%d）: %s"
                % (action.name, remote_root, rc, (out or "").strip()))

        # 2) 推送 deploy 脚本（-az，不带 --delete）。
        local_script = self._local_source(script)
        if not os.path.isfile(local_script):
            raise ProviderError(
                "动作 %s 的本地部署脚本不存在: %s" % (action.name, local_script))
        _progress("rsync", "同步部署脚本：%s -> %s/"
                  % (os.path.basename(local_script), remote_root.rstrip("/")))
        rc, out = _call(self.transport.build_rsync(
            resource, local_script, remote_root, delete=False))
        if rc != 0:
            raise ProviderError(
                "动作 %s 同步部署脚本失败（rc=%d）: %s"
                % (action.name, rc, (out or "").strip()))

        # 3) 逐个推送声明的同步目录（-az --delete）；源缺失 fail-close，绝不静默跳过。
        remote_clean_paths: List[str] = []
        for rel in sync_dirs:
            local_dir = self._local_source(rel)
            if not os.path.isdir(local_dir):
                raise ProviderError(
                    "动作 %s 的本地同步目录不存在: %s" % (action.name, local_dir))
            _progress("rsync", "同步目录：%s -> %s/"
                      % (rel, remote_root.rstrip("/")))
            rc, out = _call(self.transport.build_rsync(
                resource, local_dir, remote_root, delete=True))
            if rc != 0:
                raise ProviderError(
                    "动作 %s 同步目录 %s 失败（rc=%d）: %s"
                    % (action.name, rel, rc, (out or "").strip()))
            remote_clean_paths.append(
                "%s/%s" % (remote_root.rstrip("/"), rel))

        # 4) 执行远端脚本；无论成败都进入清理判定（复刻旧 vmctl 的收尾）。
        run_request = self.transport.build(effective, resource, params)
        _progress("ssh", "执行远程命令：%s" % run_request.argv[-1])
        rc, out = _call(run_request)

        # 5) 默认清理远端推送物；clean=false 保留。清理失败不覆盖脚本真实退出码。
        if self.clean:
            _progress("ssh", "清理远端推送物")
            clean_paths = remote_clean_paths + [
                "%s/%s" % (remote_root.rstrip("/"), os.path.basename(script))]
            _rc, clean_out = _call(
                self.transport.build_remote_cleanup(resource, clean_paths))
            if _rc != 0:
                outputs.append("远端清理失败（不影响动作结果）: %s"
                               % (clean_out or "").strip())

        return rc, "".join(outputs)

    def _effective_action(self, action: ActionSpec,
                          script: Optional[str]) -> ActionSpec:
        """返回以最终脚本/远端根构造的动作副本，供 transport 渲染执行命令。"""
        if script == action.script and (
                action.remote_dir or not self.remote_root):
            return action
        return ActionSpec(
            name=action.name, label=action.label, kinds=list(action.kinds),
            args=list(action.args),
            script=script, remote_dir=self._remote_root(action),
            sync_dirs=list(action.sync_dirs), env=dict(action.env),
            readonly=action.readonly, params=list(action.params),
            providers=list(action.providers), groups=list(action.groups),
            resources=list(action.resources),
            exclude_resources=list(action.exclude_resources))

    def wrap_log_script(self, resource: Resource,
                        remote_script: str) -> List[str]:
        if self._is_windows(resource):
            raise CapabilityNotSupported(
                "Windows 节点 %s 不支持日志采集" % resource.id)
        if not self.remote:
            return [self.shell, "-c", remote_script]
        # 远端日志复用动作执行的规范化 SSH 参数（host/port/key/超时）。
        return self.transport.wrap_remote(resource, remote_script)

    def build_log_command(self, resource: Resource,
                          source: LogSourceSpec) -> List[str]:
        # Windows 拒绝必须先于脚本拼装：source 可能为 None（契约测试即如此调用），
        # 先解引用会抛 AttributeError 而非 CapabilityNotSupported。
        if self._is_windows(resource):
            raise CapabilityNotSupported(
                "Windows 节点 %s 不支持日志采集" % resource.id)
        return self.wrap_log_script(
            resource, self._log_remote_script(resource, source))
