"""vmctl —— profile 驱动的通用资源控制平面。

尽管名字保留了历史上的 "vm"，内核并不只管理虚机：libvirt 域、Docker 容器、
本机/SSH Shell 节点统一抽象为 Resource，能力差异由 Provider.supports() 声明。

设计约束：
  - 仅依赖 Python 标准库；libvirt 绑定由部署环境按需提供，核心可在无 libvirt 下导入。
  - 内核只依赖 providers.base 抽象，不 import 具体驱动。
  - 所有写操作经单写者队列串行；动作走声明式白名单，不接受前端自由文本。
"""
__version__ = "0.1.0"
