# tests/profiles

仅供单元测试与 `demo.py` 离线演示使用的脱敏示例 profile，不用于真实部署。每个子目录是一份场景配置，加载时以目录为根（`scripts/` 内相对路径即相对该目录）。

| profile | 场景 | 资源类型 |
|---|---|---|
| `competition-example/` | 网络靶场/竞赛：12 节点（含 Windows）、9 个声明式动作、io/exec 日志组、轮次复位工作流 | KVM VM + 远端 shell |
| `minimal-docker/` | 最小纯容器场景，演示无 VM、无 libvirt 依赖也能运行 | Docker 容器（远端 SSH） |

## 真实 profile 放哪

- 真实配置放在**仓库根目录的 `profile.json`**，已被根 `.gitignore` 忽略、不入库；首次使用可复制同目录的 `profile.json.example`（脱敏模板）再填写。
- 资源、provider、动作、工作流全部在 profile 内静态声明，无任何外部清单文件；libvirt 驱动在运行期经宿主机标准 `virsh` 连接 profile 中的 `uri` 操作域。

## 安全约定

- 主 `profile.json` **禁止内联明文凭据**（`password`/`secret`/`token` 等键加载即报错）；密码走独立的 600 权限文件或环境变量注入。
- 本目录示例中的 IP 一律使用 `192.0.2.0/24`（RFC 5737 文档网段），不包含任何真实内网地址。
- 动作参数只能引用资源自身字段（`{{ip}}`、`{{container}}` 等），引用不存在的字段会在启动/执行期直接失败。
