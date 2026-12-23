# vmctl

中文 | [English](README_EN.md)

> Profile 驱动的统一控制平面，覆盖 KVM 虚机、Docker 容器与本机/远端 Shell 节点。
>
> 尽管名字保留了历史上的 "vm"，vmctl 并不只管理虚机——VM、容器、本机/SSH Shell 节点统一抽象为资源，
> 通过一份声明式 profile 完成集中式管理、批量动作、一键复位与日志监控。

## 特性

- **零运行期第三方依赖**：核心仅用 Python 标准库，`requires-python >= 3.8`；libvirt 驱动不 import 任何第三方绑定，只在运行期经宿主机标准 `virsh` 工作，核心可在无 libvirt/virsh 机器上导入与测试。
- **profile 即环境**：资源、分组、动作、日志源、工作流全部声明在一个 JSON 里；接入新场景多数情况下只写配置、不写代码。
- **安全默认**：动作走白名单 + 占位符渲染（`{{field}}` 取资源自身字段、`{{params.xxx}}` 取已声明的表单参数，未知字段或缺失参数一律 fail-close）；日志路径后端固定，前端不可传任意路径；明文凭据禁止内联进 profile。
- **可插拔**：新增资源驱动（provider）通过注册表扩展；日志源使用声明式 `processors` 有序处理，引擎与前端无需为单个场景改写。
- **可审计**：所有写操作经单写者队列串行，事件落 JSONL。

## 仓库布局

```
vmctl/             核心 Python 包（model / profile / transports / log_processors / providers /
                   logs / tasks / workflow / runtime / demo / server）
vmctl/web/         随 Python 包发布的零构建原生 JS 控制台（index.html + assets/），界面全部由 /api/config 自描述渲染
profile.json       本机真实 profile（已被 .gitignore 忽略，不入库）；同目录 profile.json.example 为脱敏模板
demo.py            一键离线演示入口（回环 + 演示引擎，无真实副作用）
tests/             unit（纯标准库 mock/fake，不连真实 SSH/libvirt/docker）；tests/profiles 为脱敏示例 profile
```

## 前置要求

- 核心、测试与离线演示：仅需 Python 3.8+，无任何第三方包。
- 真实 libvirt 管理：运行控制台的主机须能直接调用 `virsh`（通常由 `libvirt-clients` 提供），
  且当前用户对 profile 中 `uri`（默认 `qemu:///system`）具备连接与域管理权限。驱动以
  `virsh -c <uri> <verb> <domain>` 的 argv 形式调用，不经 shell，动词经白名单约束。
- 本机 Shell/Docker 管理：vmctl 所在主机须有 `bash` 与相应 CLI；远端 Shell/Docker 管理还须有
  `ssh` 客户端，远端脚本同步另需 `rsync`。

## 快速验证

```bash
python -m unittest discover -s tests/unit -v
```

## 一键离线演示

不配置任何真实 hypervisor / SSH / docker，也能立刻体验完整控制台：

```bash
python demo.py                      # 默认 tests/profiles/competition-example，自动开浏览器
python demo.py --profile tests/profiles/minimal-docker/profile.json --no-browser
```

演示进程只绑定回环、自选空闲端口，任务全部由内置演示引擎回放，**不产生任何真实副作用**；
在窗口按 `Ctrl+C` 停止。

## 启动控制台

先复制脱敏模板并按本机实际填写（资源全部在该文件内静态声明，无外部清单）：

```bash
cp profile.json.example profile.json
```

`--profile` 默认读取仓库根目录的 `profile.json`，因此可零参数启动：

```bash
# 默认回环免 token；设置环境变量后开启令牌鉴权（X-Vmctl-Token，SSE 走 ?token=）
export VMCTL_CONSOLE_TOKEN="$(openssl rand -hex 32)"  # 也可自行设置足够长的随机令牌
# 零参数：默认加载根目录 profile.json，装配真实 provider（kvm 经 virsh，shell/docker 按 host 选择本机或 SSH）
python -m vmctl.server
# 显式指定其它 profile（如测试用脱敏示例）
python -m vmctl.server --profile tests/profiles/competition-example/profile.json
# 演示模式：不连任何真实驱动，由 DemoEngine 回放模拟事件，无真实副作用，便于离线体验
python -m vmctl.server --demo
```

打开 `http://127.0.0.1:18080/`：分组、动作、工作流、日志源均从 profile 读取，
换一份 profile 即换一套界面，前端源码不含任何业务场景字面量。

profile 仅在进程启动时加载一次，**不支持进程内热更新**：修改后需重启进程才生效
（前台运行 Ctrl+C 后重跑；systemd 安装用 `install.sh reload`，其本质是重启服务）。
其中 `console.bind`/`console.port` 与环境变量 `VMCTL_CONSOLE_TOKEN` 同样只在启动时读取；
落盘急停开关 `VMCTL_LOG_PERSIST` 每轮采集时读取（见下文「日志监控」）。

## 安装为 systemd 服务

根目录 `install.sh` 用纯系统工具把控制台装配为开机自启服务（非侵入式：原地运行，不复制代码、
不 pip 安装，仅生成一个 systemd 单元与 root 可读的环境文件）：

```bash
sudo ./install.sh install                       # 原地安装并启动，服务名 vmctl
sudo ./install.sh install --token "$(openssl rand -hex 32)"  # 写入随机令牌；不传 --token 则默认仅回环可访问
sudo ./install.sh install --demo                # 以演示模式常驻
sudo ./install.sh reload                        # 改完 profile/单元后 daemon-reload 并重启服务
sudo ./install.sh status                        # 查看服务状态 + HTTP 探活（普通用户即可）
sudo ./install.sh uninstall                     # 停用并删除单元，保留 profile 与任务历史
sudo ./install.sh uninstall --purge             # 连同 profile.json、data/ 任务历史与归档日志、状态目录一并清理
```

常用选项：`--name`（服务名）、`--user`（运行用户，默认 root）、`--dir`（应用根目录，默认脚本所在
目录）、`--python`（解释器路径，默认自动探测 python3）。脚本会校验 root/systemd/python3 与应用目录，
缺失即 fail-close；token 只写入 `/var/lib/<name>/<name>.env`，不进 profile 与仓库。安装后也可直接用
`systemctl status vmctl`、`journalctl -u vmctl -f` 管理。

## 资源类型

资源的 `kind` 有三种，统一抽象、同一内核管理，差异只在所选择的 provider：

| kind | 含义 | 典型 provider（`type`） |
| --- | --- | --- |
| `vm` | KVM 虚机（libvirt 域） | `kvm` provider，经 `virsh` 管理 |
| `container` | Docker 容器 | `docker` provider，本机或经 SSH 执行 `docker`/`docker compose` |
| `node` | 通用主机（物理机、虚拟机或本机，无 hypervisor 抽象） | `shell` provider，本机或经 SSH 执行脚本 |

内置 provider `type` 只有 `kvm`、`docker`、`shell` 三类；本地/远端是连接位置，不是新的类型：

- `shell`：省略 `host` 时在 vmctl 本机执行；`host` 为固定地址或 `{{ip}}` 等资源模板时经 SSH
  执行。本机模式支持 `run.args`、`script`、`local_root`、`shell`（默认 `bash`）及
  `file`/`outfiles`/`docker` 日志，但不支持 `sync_dirs`，也不声明 `state`；远端模式支持
  rsync 同步、TCP 状态探测和远端日志。
- `docker`：省略 `host` 时直接调用本机 Docker CLI；填写 `host` 时经 SSH 在远端宿主机执行。
- `kvm`：通过 `uri` 区分连接位置，例如本机 `qemu:///system`，远端可使用
  `qemu+ssh://user@host/system`，电源与快照始终由 libvirt/virsh 负责。开/关机命令发出后会
  轮询 `domstate` 等待真实状态；`start_timeout` 默认 60 秒，`destroy_timeout` 默认 10 秒，
  `shutdown_timeout` 未配置时 Linux 默认 10 秒、Windows 默认 45 秒，状态轮询间隔由
  `state_poll_interval` 控制（默认 1 秒）。超时后优雅关机会自动改用 `destroy`。

旧 `"type": "ssh"` 已移除，加载时会明确报错。迁移为 `"type": "shell"` 时必须同时补上
`host`（多节点通常写 `"host": "{{ip}}"`）；省略 `host` 的新语义是本机执行。

动作支持顶层 `kinds`、`groups`、`resources`、`exclude_resources` 白名单，并在 `run` 中支持
`providers` 白名单。
同一列表内部为 OR，不同列表之间为 AND；省略或空数组表示该维度不限制，排除名单优先。
例如 `"kinds": ["vm"], "groups": ["l1", "l2"], "exclude_resources": ["l2-win"]` 只允许
`l1/l2` 中的 VM，但排除 `l2-win`；`resources` 可精确限定资源 ID。引用不存在的分组或资源
会在启动校验时报错。选择分组目标时，组内至少一个资源匹配即显示动作；实际执行仍逐资源
过滤。工作流步骤再用 `target` 配合 `target_type` 选定具体目标。

资源归属只在顶层 `groups` 中声明，加载时会反向生成每个资源的 `groups` 供 API 和界面展示；
`resources` 条目里的旧 `groups` 字段不再参与成员关系，也无需继续填写。

### 一个资源挂多个 provider（执行实例白名单）

资源的 `provider` 既可以是单个字符串，也可以是字符串列表：一台虚机可同时挂 `kvm`
（管电源/快照）与远端 `shell`（跑运维脚本）两个 provider 实例，模型统一归一化为
`providers` 列表，`provider` 保留为首元素别名。动作在 `run` 里用可选的
`"providers": ["..."]` 声明它需要哪个实例：

- 动作**不写** `providers`：回退到资源的首个 provider；
- 动作**写了** `providers`：仅当资源挂载的 provider 实例与之有交集时该动作才适用。前端动作下拉
  按 `kinds`、`groups`、`resources`、`exclude_resources` 与 `providers` 过滤，
  不匹配的动作根本不显示，从根源杜绝误派；
  后端单资源动作再 fail-close 兜底一次。
- 工作流逐资源执行时，没有对应 provider 实例的资源（例如只挂 kvm、未挂远端 shell 的
  Windows 节点遇到 shell 动作）会发一条 `workflow-skip` 事件后跳过，不中断整批流程。

### 内置能力动作（电源与快照）

状态验证、关机、开机、重启、建快照、回滚这类操作是 provider 的**类型化能力**（`CAP_STATE` /
`CAP_POWER` / `CAP_SNAPSHOT`），没有 argv 模板，且快照带有自动命名、自动选最新基线、按保留份数清理等
逻辑，无法用静态动作模板表达，因此不放进 profile 的 `actions`，而由内核集中登记为一组
`vm.*` 内置动作：

| 内置动作 | 含义 | 所需能力 |
| --- | --- | --- |
| `vm.power-on` / `vm.power-off` / `vm.restart` | 经 hypervisor 开机 / 关机 / 重启 | `power` |
| `vm.snapshot` | 按需关机 → 建 `base-<时间戳>` 快照 → 恢复操作前的开关机状态，并按 provider 的 `snapshot_keep`（默认 3）清理最旧基线；已是 `shut off` 时跳过关机并保持关机，状态无法确认时中止。创建失败或取消时也会尝试恢复原运行态 | `snapshot` |
| `vm.revert` | 按需关机 → 回滚到最新 `base-*` 基线快照 → 恢复原开关机状态，并自动执行 `vm.verify`。无基线或状态无法确认时 fail-close | `snapshot` |
| `vm.rollback` | 纯回滚：要求资源已关机，直接回滚到最新 `base-*` 基线快照，不改变电源状态；不在操作菜单显示，仅供既有工作流引用 | `snapshot` |
| `vm.verify` | 只读验证：`shut off` 视为验证通过并跳过端口探测；`running` 且配置了合法 `address` 的 `host:port` 时循环探测直到可达（默认最长 90 秒、间隔 3 秒，可由 provider 的 `verify_timeout` / `verify_interval` 覆盖），未配置合法地址时仅确认运行状态。域不存在、状态未知或 paused/crashed 等异常状态失败 | `state` |

- **自描述渲染**：`/api/config` 下发 `builtin_actions` 目录，`/api/resources` 的每个资源
  带 `builtin_actions` 可用列表（按资源挂载的 provider 类型与连接配置静态推导：`kvm` 提供
  状态/电源/快照能力，远端 shell 提供 TCP 状态能力，docker 提供状态/电源能力但不提供 VM 快照；
  本机 shell 不提供状态能力）。前端在单资源操作页的对应分组里只渲染该资源真正具备的动作；
  选择分组时，只要组内至少一个成员支持就显示该动作，提交后逐台执行并跳过不适用的成员。
- **危险操作保护**：`dangerous` 的关机/重启/快照/回滚前端二次确认；资源 `protected: true` 时
  这些危险动作的单资源调用与工作流批量调用都直接拒绝或跳过。只读的 `vm.verify` 不受此限制；
  profile 中声明的 `judge`、`node-check` 等普通动作也不按内置危险动作处理。
- **可作为工作流步骤**：内置动作名可直接写进 workflow step。交付模板的 `round-reset` 按真实
  `reset.sh` 编排：Linux 执行体 `app-reset` → `node-check` 始终执行；`--win` 时才对
  `os=windows` 的 VM 执行自带验证的 `vm.revert`，无需再单独添加 `vm.verify` 步骤；`--io` 时才对 io 资源执行 `judge` →
  `node-check`。无能力通道或受保护的危险动作按 `workflow-skip` 跳过；快照名全自动，步骤上不需要参数。
- 演示模式（`--demo`）由 DemoEngine 回放同形的分阶段事件，不触碰真实 hypervisor。

## 工作流（声明式批量编排）

多步批量流程（如轮次一键复位）不再硬编码在内核里，而是 profile 中的声明式 `workflows`。
每个 step 用 **`target` + `target_type` 显式配合** 指定目标（两者均为必填，加载期强校验）：

- `"target_type": "group"`：`target` 为组名，作用整组，可再用 `only_kinds` 按资源类型过滤，
  或用 `only_fields` 按资源字段精确过滤（例如 `{"os": "windows"}`；内置字段与 `extra` 字段均可，
  字段缺失/不可渲染视为不匹配）；
- `"target_type": "resource"`：`target` 为单个资源 id（可以是某个 vm、container 或 node），
  不支持 `only_kinds` / `only_fields`。

组名与资源 id 允许同名（例如 `io` 同时是组与资源），由 `target_type` 区分，解析互不歧义。

通用引擎 `vmctl/workflow.py` 负责把每步展开为资源序列、可选步骤跳过、组选择器重定目标、
资源选择器收窄、脚本参数收集，任一资源失败即 fail-fast 中止，并通过统一事件契约实时回报进度；
写操作仍由单写者队列串行。前端“工作流”视图直接渲染 `/api/config` 返回的工作流定义，引擎与界面
均不含场景词汇。开关与参数内聚在各自的 step 上；需要在多个步骤间共用的参数可提升到工作流级
`common_params`，其定义与 step 参数相同（通常为 `type: "select"` 的 static 显示定义），
前端只在步骤列表上方渲染一次。步骤仍需声明同名 `params` 项来指定自己的 `source`；缺少的
`label/type/options/default/required` 字段自动继承公共定义。交付模板的多个步骤共享 `level`：
顶部一次选择即把各 group 步骤重定到所选组，同时作为 io `judge` 的 static 参数，
保证目标层级与 judge 级别一致。未被任何步骤引用的公共参数会在加载期报错。
步骤还可用 `label` 覆盖显示名。

**可选步骤（optional / optional_key）**：标记 `optional: true` 的步骤默认跳过，仅在该行复选框
勾选后才执行；默认以动作名为开关 key（`--<action> true`）。多个步骤需要共用一个开关时，
给它们设置相同的 `optional_key`（如 Windows 复位与验证共用 `"win"`，io judge 与自检共用
`"io"`），前端会同步这些复选框。`optional_key` 只能用于 optional 步骤。未标记 optional 的
必选步骤始终执行：界面同样渲染复选框，但固定勾选并置灰禁用，不可取消。

**统一参数列表（params）**：step 的参数是一个列表，每项用 `source` 区分三类用途，
可同时声明多项（组选择器与资源选择器互斥，不能同存于一步）：

- `source: "group"`——组选择器（仅 `target_type: "group"` 步可用，且必须
  `type: "select"`）：运行期在候选组之间切换本步目标，一个步骤即可复用于多个组，
  不必为每个组各写一步。候选组在 `options` 里以显式白名单列出（只放相关的组），
  `default` 必须在 `options` 内；未指定或为空时自动取 `options` 首项，因此下拉框没有空白项、
  始终选中一个组。步骤的默认 `target` 也必须落在候选 `options` 内。
  `name` 可省略，省略时按 `<target>_group` 自动派生（如 target 为 `l1` 即派生
  `l1_group`）。引擎服务端二次校验所选组在候选白名单内，越权选择 fail-close 中止整个工作流。
- `source: "resource"`——资源选择器（仅 `target_type: "group"` 步可用，且必须
  `type: "select"`）：把动作从“作用整组”收窄为“只执行选中的单个资源”。可选项不写死在
  profile 中，运行期由本步候选资源（经 `only_kinds` 过滤）派生；下拉首项始终是
  “整组（默认）”，对应留空，即不选时作用整组。
  `name` 可省略，省略时按 `<target>_target` 自动派生（如 target 为 `l1` 即派生
  `l1_target`）。
  引擎服务端二次校验选中资源确实属于本步目标集合，越权选择 fail-close 整步跳过并告警，绝不作用
  于组外资源；非空 `default` 必须是候选集合内真实存在的资源 id。
- `source: "static"`——透传给后台脚本的值参数：`type` 为 `select`（须给静态 `options`，
  `default` 必须在 options 内；未指定或为空时自动取 `options` 首项，因此下拉框没有空白项、
  始终有选中值）或 `text`（自由输入，用 `default` 预填，需要提示时把提示语写进 `label` 文案，
  例如 `"配置版本（如 2026.1）"`）；必须显式给合法
  标识符 `name`，`required: true` 时留空即 fail-fast 中止。运行期以 `{{params.<name>}}`
  模板变量渲染进动作 `args`，缺失或空值直接报错，绝不拼空串下发。

同一工作流内，未显式设置 `optional_key` 的可选步骤动作名、显式 `optional_key` 以及
`static`/`resource` 参数名之间不得冲突；只有使用相同显式 `optional_key` 的多个步骤允许共用开关。
`group` 组选择器是工作流级共享输入，允许跨步骤同名，也允许与同名 `static` 参数共用一个 argv 值
（如上述 `level`）；同名 `static`/`resource` 参数本身仍会造成脚本值歧义，继续由加载期拒绝。

```json
{
  "workflows": [
    {
      "name": "round-reset",
      "label": "轮次复位",
      "steps": [
        {
          "action": "app-reset",
          "target_type": "group",
          "target": "l1",
          "params": [
            { "type": "select", "source": "group", "name": "reset_group",
              "label": "目标组", "options": ["l1", "l2", "l3", "l4"], "default": "l1" },
            { "type": "select", "source": "static", "name": "tag",
              "label": "镜像标签", "options": ["stable", "canary"], "default": "stable" }
          ]
        },
        {
          "action": "node-deploy",
          "target_type": "resource",
          "target": "node-a",
          "params": [
            { "type": "text", "source": "static", "name": "version",
              "label": "配置版本（如 2026.1）", "default": "2026.1", "required": true }
          ]
        },
        {
          "action": "agent-restart",
          "target_type": "group",
          "target": "all-linux",
          "only_kinds": ["vm"],
          "optional": true
        }
      ]
    }
  ]
}
```

上例第一步用组选择器 `reset_group` 在 l1-l4 之间切换目标组（默认 l1），一个 app-reset 步骤即可
覆盖多个组，无需为每组各写一步；同一步的 `tag` 是透传脚本的静态参数。第二步用
`target_type: "resource"` 直接作用于单个 node 资源，并要求填写必填的 `version`。
第三步为可选步骤，不勾选即整步跳过。

## 动作参数（单资源操作页）

参数并非工作流专属：`actions` 里的每个动作也可声明 `params`（只允许 `source: "static"`），
控制台“资源操作”页据此动态渲染输入框/下拉框，提交时随任务下发并以 `{{params.<name>}}`
渲染进 `run.args`。未在动作里声明的参数 key 一律被后端拒绝（白名单 fail-close），
`required` 参数缺失也会拒绝执行。

```json
{
  "actions": {
    "app-reset": {
      "label": "重建执行体", "kinds": ["vm"],
      "params": [
        { "type": "select", "source": "static", "name": "mode",
          "label": "重建模式", "options": ["full", "reuse"], "default": "full" }
      ],
      "run": { "script": "deploy.sh",
               "args": ["app", "reset", "--mode", "{{params.mode}}"] }
    }
  }
}
```

## 部署同步（rsync sync_dirs）

远端 shell 动作在执行前可自动经 `rsync` 推送部署物，全程调用系统 `rsync`/`ssh`
（与直接调用系统 CLI 同级，不引入第三方库）。当动作的 `run` 声明了 `script` 或
`sync_dirs` 时，provider 按固定顺序执行：

1. `mkdir -p` 远端部署根（`sudo` 为真时加 `sudo`）；
2. `rsync -az` 推送部署脚本；
3. 对 `sync_dirs` 逐个 `rsync -az --delete` 镜像同步；
4. `ssh` 执行远端脚本；
5. 执行后默认 `rm -rf` 清理推送物（provider `clean: false` 保留）。

任一步失败即 fail-close 中止，不再执行后续脚本；本地源目录/脚本缺失同样直接报错，
绝不静默跳过（避免空同步误清远端）。rsync 的 `-e` 与普通 ssh 命令复用同一套
`user/port/key_path` 认证，保证"能 ssh 上去"与"能 rsync 进去"凭据一致。

远端 shell provider 的相关配置：

| 字段 | 说明 |
| --- | --- |
| `host` | 省略表示本机执行；填写固定主机名/IP，或 `{{ip}}` 等资源字段模板时走 SSH。模板按当前动作资源渲染，缺失字段 fail-close。 |
| `local_root` | 本地源根。`sync_dirs` 与相对 `script` 拼到它下面；绝对路径原样使用，`~` 会展开。从文件加载 profile 时，`local_root` 的相对路径以 `profile.json` 所在目录为基准。使用相对 `script` 或声明了 `sync_dirs` 却未配 `local_root`，会在 profile 加载期报错。 |
| `remote_root` | 远端部署根，推送物与脚本的落地目录，并作为脚本执行时的 `cd` 目录。 |
| `script` | provider 级默认部署脚本；动作级 `run.script` 优先，都缺省则该动作只跑裸命令。 |
| `sudo` | 为真时远端 `mkdir`/脚本/`rm` 加 `sudo` 前缀，适配非 root 用户。 |
| `clean` | 仅远端模式生效：缺省 `true`＝执行后清理远端推送物；设为 `false` 时保留（复刻旧 vmctl 的 `--keep`）。本机模式强制禁用，不会清理本地脚本或目录。 |

```json
{
  "providers": {
    "shell": {
      "type": "shell", "host": "{{ip}}",
      "user": "ops", "port": 2222,
      "key_path": "~/.ssh/id_ed25519",
      "local_root": "/opt/repo", "remote_root": "/opt/app",
      "script": "deploy.sh", "sudo": false
    }
  },
  "actions": {
    "app-deploy": {
      "label": "部署执行体", "kinds": ["vm"],
      "run": { "providers": ["shell"],
               "script": "deploy.sh", "sync_dirs": ["conf", "bin"],
               "args": ["app", "reset"] }
    }
  }
}
```

未声明 `script` 且无 `sync_dirs` 的纯命令动作不触发任何 rsync，维持单条 SSH 远程命令；
同一个 `shell` provider 若省略 `host`，则所有动作都在 vmctl 本机直接执行。

## 日志监控

日志源在 profile 的 `log_sources` 中声明。`defaults` 仍是轮询默认值；`sources` 是全局
`source key -> {type,target,label,tail_lines?,processors?}`，`views` 是
`视图名 -> {label,targets:[{groups:[],resources:[],exclude_resources:[],sources:[]}]}`。
后端据此固定生成只读采集命令（`tail` / `docker logs` / `ls`），前端只能选择视图、节点和
该节点实际命中的日志源，不能传任何路径。`type` 支持 `file`、`docker`、`outfiles`；
`target` 分别为文件路径、容器名或输出目录，`label` 为显示名，`tail_lines` 可逐源声明采集行数。

```json
{
  "log_sources": {
    "defaults": {"tail_lines": 200, "keep_lines": 300, "interval": 4},
    "sources": {
      "ioproxy": {
        "type": "file",
        "target": "/usr/local/nginx/logs/error.log",
        "label": "IO 入口日志"
      },
      "web": {
        "type": "docker",
        "target": "sqli-lab-web",
        "label": "web 容器日志",
        "tail_lines": 300,
        "processors": [
          {"type": "drop_lines_containing", "text": "[AUDIT]"}
        ]
      }
    },
    "views": {
      "l2": {
        "label": "L2（IO + Linux 执行体）",
        "targets": [
          {"resources": ["io"], "sources": ["ioproxy"]},
          {"groups": ["l2"], "exclude_resources": ["l2-win"],
           "sources": ["web"]}
        ]
      }
    }
  }
}
```

同一 selector 内 `groups` 与 `resources` 取并集，`exclude_resources` 排除该 selector 中的节点，
`sources` 声明这些节点采集的全局源。多个 selector 命中同一节点时，来源合并并按 source key
去重；节点只采集命中它的 selector 所声明的 sources，不会采集同视图其他节点的源。视图不必与
资源组同名：可把 io 资源和某个级别的 Linux 节点放在同一页，Windows 节点可用
`exclude_resources` 排除。

`processors` 是有序对象数组，按声明顺序处理；省略或为空表示原样。支持：

| 规则 | 参数与行为 |
| --- | --- |
| `drop_lines_containing` | `text`：删除包含该子串的行。 |
| `remove_text` | `text`：删除子串；`first_only=true` 时只删每行第一处，默认删除全部。 |
| `remove_pattern` | `pattern`：删除所有匹配该正则的片段。 |
| `prefix_lines` | `prefix`：为每行加前缀；`skip_if_matches` 给出正则，匹配的行不加前缀。 |
| `decode_hex_escapes` | 将 `\xHH` 转成对应字符。 |
| `decode_tagged_payload` | `tags` 为标签数组，仅处理含任一标签的行；解码首个 `] ` 之后负载中的 `\xHH` 并尝试 UTF-8 重组。`decode_json` 可选且默认 `false`，为 `true` 时尝试解析/整理 JSON 字符串或对象。 |

未知规则类型、未知参数、非法正则或类型错误在 profile 加载期即 fail-close。

- **轮询模型**：每个启动的视图一个 `LogPoller` 守护线程，视图内多资源**串行**采集（一次 SSH
  采该节点命中的全部日志源以控制连接数），按内容哈希判断变化，仅变化的节点经 SSE
  （`log_update` / `log_status` 事件）推送。`defaults` 提供 `interval`、`tail_lines`、
  `keep_lines` 默认值，运行期可用 `POST /api/logs/config` 调整；允许范围 interval 1–60 秒、
  tail 20–2000 行、keep 50–5000 行，越界自动钳制。
- **HTTP 接口**：`/api/config` 下发 `log_views`；`GET /api/logs/meta` 返回 `views`
  及默认值/范围/落盘自描述。`scope` 均为视图名：
  `POST /api/logs/start` `{scope}`、`POST /api/logs/stop` `{scope?}`（省略 scope 停止全部）、
  `POST /api/logs/config` `{scope, interval?, tail_lines?, keep_lines?}`、
  `GET /api/logs/state?scope=`、
  `GET /api/logs/full?scope&node&source&kw&start&end`。
- **full 历史检索**：`scope`/`node`/`source` 三必填；`scope` 必须是视图，节点须被该视图选中，
  source 须是该节点实际采集的来源（缺失或越权回 400，杜绝任意文件读取）；`kw` 不区分大小写
  子串匹配；`start`/`end` 为 epoch 毫秒，存在时间条件时无时间戳行隐藏、时间戳按行继承；命中
  超过 cap（10000 行）保留最新并标记 `truncated`。无落盘文件时自动回落内存尾部快照
  （响应 `fallback=true` 并附 `reason`）。
- **落盘**：默认开启，目录由 `console.log_dir` 配置（默认 `data/logs/`），布局
  `YYYYMMDD/{scope}_{node}_{source}.log`，其中 `scope` 为视图名；按天目录保留 7 天清理；
  `console.log_persist=false` 可在 profile 中关闭，运行期设置环境变量
  `VMCTL_LOG_PERSIST=0` 可急停落盘；`--demo` 模式强制不落盘，假日据不污染复盘目录。

## 资源状态轮询（真实模式）

profile 静态资源的 `state` 恒为 `unknown`，真实驱动模式由 `vmctl/state_poller.py` 的
`StatePoller` 后台守护线程周期观测真实电源状态，解决环境总览「状态未知」。机制与 `LogPoller`
同构（守护线程 + Event 可中断，首轮立即执行），演示模式不启用，状态由 DemoEngine 的任务事件表达。

- **观测选路**：每个资源在其挂载的 provider 中优先选同时具备 `power`+`state` 能力的通道
  （libvirt 走 `virsh domstate`、docker 走批量 `docker ps` 观测），纯 `state` 通道（远端
  shell 的 TCP 冒烟探活）仅作兜底，避免对 hypervisor 直管的 VM 再发一轮远程探活；一个资源只轮一次。
- **变化外推**：缓存 `{资源 id: 状态}`，仅整表变化时经统一广播通道推 `resource_state` SSE 事件，
  前端合并后局部刷新总览；`GET /api/resources` 同步合并轮询缓存，未观测到的资源回落静态值。
- **故障降级**：单 provider/单资源观测异常降级为 `unknown`，不打死线程、不影响其余资源；
  轮询间隔由 `console.state_interval` 配置（秒，默认 10，允许范围 3–300，越界自动钳制）。

## 安全模型

- **动作白名单 + 占位符 fail-close**：可执行动作与参数 key 全部来自 profile 声明，内核不接受
  前端自由文本，未声明的参数一律拒绝；`{{field}}` 只能取资源自身字段、`{{params.xxx}}` 只能取
  已声明参数，未知字段或缺失/空参数直接抛错而非拼空，渲染结果再经 argv 化与 `shlex.quote`，
  不经 shell 拼接。docker provider 额外限定首词为 `docker` / `docker-compose`。
- **只读日志面**：日志命令由后端按 backend 固定生成（`docker logs` / `tail` / `ls`），
  前端无法传任意路径；full 检索的 scope/node/source 三参数强制命中视图及该节点的 source
  白名单；日志处理只接受已声明的 processors 规则对象，未知类型或参数在 profile 加载期
  fail-close。
- **鉴权与网络面**：无 token 时仅回环放行，非回环请求一律 401；设置 `VMCTL_CONSOLE_TOKEN` 后
  全量请求需 `X-Vmctl-Token`（或 `Authorization: Bearer`），SSE 经 `?token=` 携带。
  生产部署建议只绑定管理网卡、前置防火墙，不要直接暴露到不可信网络。
- **凭据卫生**：profile 禁止内联明文凭据，真实密钥不入库（仓库只保留脱敏示例）；
  仓库不内置任何默认 token。
- **写操作串行可审计**：所有写动作经单写者队列串行执行，事件 append-only 落 JSONL 并可回读恢复。

## 状态

- **核心能力全部落地**：安全骨架与 profile/Provider 抽象、数据驱动 Web 前端、kvm/docker/shell
  三类驱动、通用工作流引擎、真实运行期装配（`runtime.build_providers` + `RealEngine`）与一键离线演示。
- 单元测试基于内存 mock / fake 执行器，不连真实 SSH/libvirt/docker；核心仅依赖 Python 标准库
  （`requires-python >= 3.8`），可在无 libvirt/docker 的环境导入与测试。
- libvirt 驱动纯经宿主机标准 `virsh`（subprocess argv、动词白名单、不经 shell），资源只来自
  profile 静态声明，无任何外部清单或项目自带 CLI 依赖；状态/电源/快照方法复用统一 Provider 接口，
  交付工作流按 `reset.sh` 编排为 Windows 可选 `vm.revert`（内含验证）、Linux 必选
  `app-reset → node-check`、io 可选 `judge → node-check`，
  生产装配统一注入子进程执行器，远端 shell/docker 动作开箱即可执行。
- docker 驱动与 kvm/shell 平级实现同一 Provider 接口，同一内核可同时管理 VM 与容器：
  支持清单/状态批量观测、start/stop/restart、compose 强制重建与只读
  `docker logs`；容器无 VM 式快照/reset，这些能力显式拒绝，复位语义由 restart/rebuild/工作流表达。
- **日志监控全链路落地**：视图级串行轮询 + SSE 变化推送 + 落盘归档（7 天保留、env 急停）+
  full 历史检索（关键字/时间窗/cap 10000/内存回落），演示模式内置 fake collector 可离线体验。

## License

MIT，详见 [LICENSE](LICENSE)。
