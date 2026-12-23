"""Docker 容器驱动。

无 ``host`` 时在 vmctl 本机调用 docker CLI；配置 ``host`` 时经 SSH 在远端
Docker 宿主机执行。管理侧不安装 docker SDK，目标主机不部署 agent：所有操作
都是固定动词 + 参数化目标，资源名来自绑定的 profile 资源，前端无法注入自由
文本命令。容器支持 list/state/power/action/logs，不提供 VM 式快照。

仅依赖标准库；子进程执行器可注入，测试用内存 fake，不连真实 docker。
"""
import os
import shlex
from typing import Dict, List, Optional, Tuple

from ..log_processors import resolve_processors
from ..model import ActionSpec, Event, LogSourceSpec, PowerState, Resource
from ..transports import Executor, default_executor, render_args
from .base import (CAP_ACTION, CAP_LIST, CAP_LOGS, CAP_POWER,
                   CAP_STATE, BaseProvider, CapabilityNotSupported,
                   ProviderError)

# docker ps 自定义状态 -> 统一电源模型；未列出的一律 UNKNOWN（异常可见，不静默）。
_STATE_MAP = {
    "running": PowerState.RUNNING,
    "exited": PowerState.STOPPED,
    "created": PowerState.STOPPED,
    "dead": PowerState.CRASHED,
    "paused": PowerState.PAUSED,
    "restarting": PowerState.RUNNING,
    "removing": PowerState.UNKNOWN,
}

# docker provider 仅允许这些命令前缀。
_ALLOWED_DOCKER_PREFIXES = ("docker", "docker-compose")


class DockerProvider(BaseProvider):
    """管理本机或一台远端 Docker 主机上的若干容器。"""

    def __init__(self, name: str, config: dict,
                 executor: Optional[Executor] = None):
        super().__init__(name, config)
        # 容器驱动补齐电源能力（基类默认集不含电源）；不提供 VM 式快照。
        self._capabilities = {
            CAP_LIST, CAP_STATE, CAP_POWER,
            CAP_ACTION, CAP_LOGS}
        self.user = config.get("user", "root")
        self.port = int(config.get("port", 22))
        self.host = str(config.get("host") or "").strip()
        self.remote = bool(self.host)
        self.shell = str(config.get("shell") or "bash")
        # 可选 DOCKER_HOST；远端模式下由 SSH 进程环境传递。
        self.docker_host = config.get("docker_host", "")
        self._executor = executor
        self._resources: Dict[str, Resource] = {}

    # —— 连接 / 执行 ——
    def bind_resources(self, resources: List[Resource]) -> None:
        self._resources = {r.id: r for r in resources}

    def _require(self, resource_id: str) -> Resource:
        res = self._resources.get(resource_id)
        if res is None:
            raise ProviderError(
                "docker provider %s 未绑定资源 %r" % (self.name, resource_id))
        return res

    @staticmethod
    def _container_name(resource: Resource) -> str:
        return str(resource.extra.get("container") or resource.id)

    def _ssh_prefix(self) -> List[str]:
        # 与 SshTransport 保持一致的连接选项，避免首连交互式 host key 确认。
        return ["ssh", "-p", str(self.port), "-o", "ConnectTimeout=8",
                "-o", "StrictHostKeyChecking=accept-new",
                "%s@%s" % (self.user, self.host)]

    def _docker_env(self) -> Dict[str, str]:
        env = dict(os.environ) if not self.remote else {}
        if self.docker_host:
            env["DOCKER_HOST"] = self.docker_host
        return env

    def _run_local(self, argv: List[str],
                   executor: Optional[Executor]) -> Tuple[int, str]:
        fn = executor or self._executor or default_executor
        return fn(argv, self._docker_env())

    def _run_remote(self, remote_cmd: str,
                    executor: Optional[Executor]
                    ) -> Tuple[int, str]:
        fn = executor or self._executor
        if fn is None:
            raise ProviderError(
                "docker provider %s 未注入 SSH 执行器" % self.name)
        argv = self._ssh_prefix() + [remote_cmd]
        return fn(argv, self._docker_env())

    def _run_shell(self, command: str,
                   executor: Optional[Executor]) -> Tuple[int, str]:
        if self.remote:
            return self._run_remote(command, executor)
        return self._run_local([self.shell, "-c", command], executor)

    def _docker(self, resource: Resource, docker_args: List[str],
                executor: Optional[Executor] = None,
                capture: bool = True) -> Tuple[int, str]:
        """本机直接执行 docker argv，远端拼成 shell 命令经 SSH 执行。"""
        if self.remote:
            remote = "docker " + " ".join(shlex.quote(a) for a in docker_args)
            rc, out = self._run_remote(remote, executor)
        else:
            rc, out = self._run_local(["docker"] + list(docker_args), executor)
        if rc != 0 and capture:
            raise ProviderError(
                "docker 命令失败(rc=%d): %s" % (rc, (out or "").strip()[:300]))
        return rc, out

    # —— 清单 / 状态 ——
    def list_resources(self) -> List[Resource]:
        """返回绑定资源，并用一次 docker ps 观测到的状态回填 state。"""
        observed = self._observe_states()
        result: List[Resource] = []
        for res in self._resources.values():
            state = observed.get(self._container_name(res),
                                 PowerState.UNKNOWN)
            result.append(Resource(
                id=res.id, kind=res.kind, provider=res.provider,
                groups=list(res.groups), address=res.address,
                protected=res.protected, state=state, extra=dict(res.extra)))
        return result

    def get_state(self, resource_id: str) -> PowerState:
        res = self._require(resource_id)
        _, out = self._docker(
            res, ["inspect", "-f", "{{.State.Status}}",
                  self._container_name(res)])
        return _STATE_MAP.get(out.strip(), PowerState.UNKNOWN)

    def _observe_states(self) -> Dict[str, PowerState]:
        """一次 `docker ps -a` 拿全部容器状态，避免逐个 inspect。"""
        if not self._resources:
            return {}
        probe = next(iter(self._resources.values()))
        rc, out = self._docker(
            probe, ["ps", "-a", "--format",
                    "{{.Names}}\t{{.State}}"], capture=False)
        if rc != 0:
            return {}
        states: Dict[str, PowerState] = {}
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            names, state = parts[0].strip(), parts[1].strip()
            for nm in names.split(","):
                nm = nm.strip()
                if nm:
                    states[nm] = _STATE_MAP.get(state, PowerState.UNKNOWN)
        return states

    # —— 电源（白名单动词，无自由文本） ——
    def power_on(self, resource_id: str) -> List[Event]:
        res = self._require(resource_id)
        _, out = self._docker(res, ["start", self._container_name(res)])
        return [Event(step="docker-start", resource=resource_id,
                      state="ok", msg=out.strip() or "容器已启动")]

    def power_off(self, resource_id: str) -> List[Event]:
        res = self._require(resource_id)
        _, out = self._docker(res, ["stop", self._container_name(res)])
        return [Event(step="docker-stop", resource=resource_id,
                      state="ok", msg=out.strip() or "容器已停止")]

    def restart(self, resource_id: str) -> List[Event]:
        res = self._require(resource_id)
        _, out = self._docker(res, ["restart", self._container_name(res)])
        return [Event(step="docker-restart", resource=resource_id,
                      state="ok", msg=out.strip() or "容器已重启")]

    def rebuild(self, resource_id: str,
                executor: Optional[Executor] = None) -> List[Event]:
        """compose 项目：在声明的 compose_dir 做 up -d --force-recreate。

        无 compose_dir 的普通容器不做隐式重建（避免猜镜像/参数），直接拒绝。
        """
        res = self._require(resource_id)
        compose_dir = res.extra.get("compose_dir")
        if not compose_dir:
            raise CapabilityNotSupported(
                "资源 %s 未声明 compose_dir，无法重建；普通容器请用 "
                "restart 或在工作流中编排" % resource_id)
        project = res.extra.get("compose_project", "")
        cmd = "cd %s && docker compose %s up -d --force-recreate" % (
            shlex.quote(str(compose_dir)),
            ("-p " + shlex.quote(str(project))) if project else "")
        rc, out = self._run_shell(cmd, executor)
        if rc != 0:
            raise ProviderError(
                "compose 重建失败(rc=%d): %s" % (rc, out.strip()[:300]))
        return [Event(step="docker-compose-recreate", resource=resource_id,
                      state="ok", msg=out.strip() or "compose 已强制重建")]

    # libvirt 式 reset 状态机不适用于容器，明确拒绝，引导走工作流/重建。
    def reset(self, resource_id: str) -> List[Event]:
        raise CapabilityNotSupported(
            "容器无 VM 式 reset；请用 restart / rebuild 或在工作流中编排")

    # —— 动作：由资源选中的 docker provider 执行 ——
    def run_action(self, resource: Resource, action: ActionSpec,
                   executor: Optional[Executor] = None,
                   params: Optional[dict] = None) -> Tuple[int, str]:
        if not action.accepts(resource.kind):
            raise CapabilityNotSupported(
                "动作 %s 不适用资源类型 %s" % (action.name, resource.kind))
        rendered = render_args(action.args, resource, params)
        # 动作 args 自带完整命令（含 docker/docker-compose 前缀），这里只做前缀
        # 白名单校验，不再额外补 docker 前缀；本机保留 argv，远端经 shell 下发。
        if not rendered or rendered[0] not in _ALLOWED_DOCKER_PREFIXES:
            raise ProviderError(
                "docker 动作 %s 仅允许 docker/docker-compose 前缀"
                % action.name)
        if self.remote:
            return self._run_remote(
                " ".join(shlex.quote(a) for a in rendered), executor)
        return self._run_local(rendered, executor)

    # —— 日志：file/docker/outfiles 三类只读命令，按本机/远端模式包装 ——
    def log_env(self) -> Dict[str, str]:
        return self._docker_env()

    def wrap_log_script(self, resource: Resource,
                        remote_script: str) -> List[str]:
        if not self.remote:
            return [self.shell, "-c", remote_script]
        # 多源分段脚本与单源命令一样，经规范化 ssh 前缀送到 docker 宿主机执行。
        return self._ssh_prefix() + [remote_script]

    def build_log_command(self, resource: Resource,
                          source: LogSourceSpec) -> List[str]:
        target = render_args([source.target], resource)[0]
        tail = int(source.tail_lines or 200)
        if source.backend == "docker":
            remote = "docker logs --tail %d %s 2>&1" % (
                tail, shlex.quote(target))
        elif source.backend == "file":
            remote = "tail -n %d %s" % (tail, shlex.quote(target))
        elif source.backend == "outfiles":
            remote = "ls -lh %s" % shlex.quote(target)
        else:
            raise CapabilityNotSupported(
                "未知日志 backend: %r" % source.backend)
        return self.wrap_log_script(resource, remote)

    def read_log_source(self, resource: Resource, source: LogSourceSpec,
                        raw_lines: List[str]) -> List[str]:
        # 默认原样返回；只有源上显式声明 processors 时才依次处理。
        return resolve_processors(source.processors)(raw_lines)
