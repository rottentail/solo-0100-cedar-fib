from dataclasses import dataclass

from .disk import sync_dir
from .errors import Fault
from .visibility import is_visible
from . import segments

MAX_RUNS = 32


@dataclass(frozen=True)
class Plan:
    action: str
    through: int
    active: dict
    layers: tuple


def checkpoint(root, plan):
    if not plan.active:
        return None
    if len(plan.layers) >= MAX_RUNS:
        raise Fault(409, "layer-count", "段数已到上限，请先压实。")
    return segments.write(root, plan.active, plan.through)


def compact(root, plan):
    if len(plan.layers) < 2:
        return None
    versions = {}
    for layer in plan.layers:
        versions.update(layer.entries)
    # 与点查、对照、交付共用同一条撤告遮蔽规则。
    live = {key: value for key, value in versions.items() if is_visible(value)}
    return segments.write(root, live, plan.layers[-1].ref.through)


def collect(root, keep):
    reachable = {layer.ref.name for layer in keep}
    removed = 0
    for path in root.glob("layer-*.run"):
        if path.name not in reachable:
            path.unlink()
            removed += 1
    if removed:
        sync_dir(root)
    return removed
