"""读侧可见性的唯一解释入口。

点查（cedarfib.forward）、两代对照（cedarfib.comparison，经 forward.match）
和整卷交付（cedarfib.exchange）都只通过本模块解释一个 ReadView。有序段压实
（cedarfib.maintenance.compact）复用同一条“撤告不可见”判定。

今后修改可见性规则只改本文件：
- resolve_version：同前缀在多个有序段与活动层之间的覆盖先后，以及撤告墓碑；
- is_visible：一条版本记录是否对读者可见（撤告 outlet is None 被遮蔽）；
- rules：整卷可见条目的族序、前缀序与发布代次；
- ReadView.match：目的地址的最长前缀命中与祖先回退。
"""

from dataclasses import dataclass

from .prefix import Prefix, ancestors
from .rules import Version


@dataclass(frozen=True)
class VisibleRule:
    """一条对读者真实可见的转发规则。"""

    prefix: Prefix
    version: Version

    @property
    def outlet(self):
        return self.version.outlet

    @property
    def revision(self):
        return self.version.revision


def is_visible(version):
    """撤告（outlet 为 None）是遮蔽前缀的墓碑，不产生可见规则。"""
    return version is not None and version.outlet is not None


def resolve_version(view, prefix):
    """按读取代次解释同一前缀的覆盖与撤告。

    活动层捕获读票之后的最新写入，有序段按安装顺序由旧到新排列；后写层覆盖
    先写层，显式撤告返回一条 outlet 为 None 的墓碑版本。
    """
    if prefix in view.active:
        return view.active[prefix]
    for layer in reversed(view.layers):
        version = layer.entries.get(prefix)
        if version is not None:
            return version
    return None


def _merged_versions(view):
    rows = {}
    for layer in view.layers:
        rows.update(layer.entries)
    rows.update(view.active)
    return rows


@dataclass(frozen=True)
class ReadView:
    revision: int
    active: dict
    layers: tuple

    def version(self, prefix):
        return resolve_version(self, prefix)

    def rules(self):
        """按地址族、前缀长度和网络序输出全部真实可见规则。"""
        for prefix, version in sorted(_merged_versions(self).items()):
            if is_visible(version):
                yield VisibleRule(prefix, version)

    # 供压实等内部场景复核同键覆盖后的完整记录（含撤告墓碑）。
    def merged(self):
        return _merged_versions(self)

    def match(self, ip):
        """最长前缀命中；被撤告的前缀继续回退到同族较短的祖先。"""
        for prefix in ancestors(ip):
            version = resolve_version(self, prefix)
            if is_visible(version):
                return VisibleRule(prefix, version)
        return None
