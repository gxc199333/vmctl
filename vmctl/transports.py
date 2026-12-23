"""动作命令的安全模板渲染、子进程执行器与 SSH argv 构造。

本模块只保留与 provider 无关的参数渲染、子进程执行器，以及远端 shell provider 复用的
argv 构造。执行方式由 profile 选择的 provider 决定，不再维护用户可选的 transport
注册表。执行器以函数注入，默认走 subprocess，测试可替换为 mock，不连真实 SSH。
"""
import os
import re
import shlex
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from .model import ActionSpec, ProfileError, Resource

# 允许 {{name}}（资源字段）与 {{params.name}}（运行期参数）；不做任何表达式求值。
_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\}\}")
_PARAM_PREFIX = "params."


@dataclass
class CommandRequest:
    """渲染后的可执行命令。argv 形式不经 shell 拼接，天然防注入。"""

    argv: List[str]
    env: Dict[str, str] = field(default_factory=dict)
    remote_shell: Optional[str] = None


# 执行器签名：argv + env -> (returncode, 合并输出)
Executor = Callable[[List[str], Dict[str, str]], Tuple[int, str]]


def render_args(templates: List[str], resource: Resource,
                params: Optional[Dict[str, str]] = None) -> List[str]:
    """渲染参数模板。

    {{params.xxx}} 取运行期参数字典；其余 {{field}} 取资源自身字段。
    任一占位符取不到值都直接报错（fail-close），绝不静默渲染成空串下发。
    """
    params = params or {}

    def _sub(match: "re.Match") -> str:
        key = match.group(1)
        if key.startswith(_PARAM_PREFIX):
            name = key[len(_PARAM_PREFIX):]
            value = params.get(name)
            if value is None or value == "":
                raise ProfileError(
                    "资源 %s 缺少运行期参数 %r" % (resource.id, name))
            return str(value)
        return resource.render_value(key)

    return [_PLACEHOLDER.sub(_sub, item) for item in templates]


def default_executor(argv: List[str], env: Dict[str, str],
                     on_output: Optional[Callable[[str], None]] = None,
                     on_start: Optional[Callable[..., None]] = None
                     ) -> Tuple[int, str]:
    """默认本地子进程执行，合并 stdout/stderr；on_output 用于逐行实时回显。

    on_start 在 Popen 成功后立即收到进程对象，供任务管理器登记终止回调。
    """
    import subprocess

    proc = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1, env=env)
    if on_start is not None:
        on_start(proc)
    chunks: List[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        chunks.append(line)
        if on_output is not None:
            on_output(line)
    proc.stdout.close()
    return proc.wait(), "".join(chunks)


class SshTransport:
    """经 SSH 在 Linux 节点执行脚本/命令，复刻旧 vmctl 的 ssh_parts + deploy 形态。

    除普通远程命令外，还负责生成配套的 rsync 同步 / 远端建目录 / 清理命令：这些命令
    与 ssh 复用同一套 user/port/key 认证（rsync 经 `-e` 透传相同 ssh 选项），保证
    "能 ssh 上去"与"能 rsync 进去"始终同凭据。本类只构造 argv，不直接执行，执行交给
    注入的 Executor，测试用 fake 即可断言完整命令而不连真实主机。
    """

    name = "ssh"

    def __init__(self, user: str = "root", port: int = 22,
                 key: Optional[str] = None, host_field: str = "ip",
                 sudo: bool = False, host: Optional[str] = None,
                 shell: str = "bash"):
        self.user = user
        self.port = port
        # 支持 ~ 展开，与旧 vmctl 对 key 路径的 os.path.expanduser 处理对齐。
        self.key = os.path.expanduser(key) if key else None
        self.host_field = host_field
        self.sudo = sudo
        # provider.host 可固定，也可写成 {{ip}} 等资源字段模板；未配置时回退 host_field。
        self.host = host or ""
        self.shell = shell

    def _host(self, resource: Resource) -> str:
        if self.host:
            return render_args([self.host], resource)[0]
        return resource.render_value(self.host_field)

    def _ssh_options(self) -> List[str]:
        """不含可执行名与目标主机的 ssh 连接选项（认证 + 超时 + host key 策略）。"""
        opts = ["-p", str(self.port), "-o", "ConnectTimeout=8",
                "-o", "StrictHostKeyChecking=accept-new"]
        if self.key:
            opts[0:0] = ["-i", self.key, "-o", "BatchMode=yes"]
        return opts

    def _ssh_base(self, host: str) -> List[str]:
        return ["ssh"] + self._ssh_options() + ["%s@%s" % (self.user, host)]

    def _target(self, host: str) -> str:
        return "%s@%s" % (self.user, host)

    def _sudo_prefix(self) -> str:
        return "sudo " if self.sudo else ""

    def build_mkdir(self, resource: Resource, remote_dir: str) -> CommandRequest:
        """远端建部署根目录；非 root（sudo=True）时经 sudo mkdir。"""
        host = self._host(resource)
        remote = "%smkdir -p %s" % (self._sudo_prefix(),
                                    shlex.quote(remote_dir))
        return CommandRequest(argv=self._ssh_base(host) + [remote])

    def build_rsync(self, resource: Resource, local_path: str,
                    remote_dir: str, delete: bool = False) -> CommandRequest:
        """构造单条 rsync 推送命令。

        `-a` 归档、`-z` 压缩、`-v` 输出传输文件；delete=True 时追加 `--delete`
        镜像同步（仅用于声明的 sync_dirs，复刻旧 vmctl）。`-e` 透传与 ssh 完全一致
        的连接选项，确保同凭据。
        local_path 原样作为源（调用方负责其存在性校验），目标固定为 remote_dir 下。
        """
        host = self._host(resource)
        ssh_e = "ssh " + " ".join(shlex.quote(o) for o in self._ssh_options())
        argv = ["rsync", "-az", "-v"]
        if delete:
            argv.append("--delete")
        argv += ["-e", ssh_e, local_path,
                 "%s:%s/" % (self._target(host), remote_dir)]
        return CommandRequest(argv=argv)

    def build_remote_cleanup(self, resource: Resource,
                             remote_paths: List[str]) -> CommandRequest:
        """远端 rm -rf 清理推送物；remote_paths 已在调用方收敛为固定白名单路径。"""
        host = self._host(resource)
        quoted = " ".join(shlex.quote(p) for p in remote_paths)
        remote = "%srm -rf %s" % (self._sudo_prefix(), quoted)
        return CommandRequest(argv=self._ssh_base(host) + [remote])

    def build(self, action: ActionSpec, resource: Resource,
              params: Optional[Dict[str, str]] = None) -> CommandRequest:
        host = self._host(resource)
        rendered = render_args(action.args, resource, params)
        if action.script:
            remote = "cd %s && " % shlex.quote(action.remote_dir or ".")
            if action.env:
                remote += " ".join(
                    "%s=%s" % (k, shlex.quote(v)) for k, v in action.env.items()) + " "
            remote += self._sudo_prefix()
            remote += "%s %s" % (
                shlex.quote(self.shell), shlex.quote(action.script))
            if rendered:
                remote += " " + " ".join(shlex.quote(a) for a in rendered)
            argv = self._ssh_base(host) + [remote]
        else:
            argv = self._ssh_base(host) + rendered
        return CommandRequest(argv=argv, env=dict(action.env),
                              remote_shell=action.script)

    def run(self, action: ActionSpec, resource: Resource,
            executor: Optional[Executor] = None,
            params: Optional[Dict[str, str]] = None) -> Tuple[int, str]:
        request = self.build(action, resource, params)
        fn = executor or default_executor
        return fn(request.argv, request.env)

    def wrap_remote(self, resource: Resource,
                    remote_command: str) -> List[str]:
        """把任意远程 shell 片段包进带规范化认证（user/port/key）的 ssh argv。

        供日志采集等非 ActionSpec 场景复用，避免调用方各自拼出丢失端口/密钥的裸
        `ssh user@host` 命令。
        """
        host = self._host(resource)
        return self._ssh_base(host) + [remote_command]
