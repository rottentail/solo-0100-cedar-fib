from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network

from .errors import Fault


@dataclass(frozen=True, order=True)
class Prefix:
    family: int
    network: int
    bits: int

    @property
    def text(self):
        cls = IPv4Address if self.family == 4 else IPv6Address
        return f"{cls(self.network)}/{self.bits}"


def parse_prefix(value):
    if not isinstance(value, str) or "/" not in value or not value.rsplit("/", 1)[1].isascii() or not value.rsplit("/", 1)[1].isdigit() or "%" in value:
        raise Fault(422, "prefix", "前缀须带数字长度，且不能带区域标记。")
    try:
        net = ip_network(value, strict=True)
    except ValueError as exc:
        raise Fault(422, "prefix", "请填写合法的网络地址及前缀长度，主机位须为零。") from exc
    return Prefix(net.version, int(net.network_address), net.prefixlen)


def address(value):
    if not isinstance(value, str) or "%" in value:
        raise Fault(422, "address", "请填写不带区域标记的 IPv4 或 IPv6 地址。")
    try:
        return ip_address(value)
    except ValueError as exc:
        raise Fault(422, "address", "地址格式不合法。") from exc


def ancestors(ip):
    width = ip.max_prefixlen
    value = int(ip)
    for bits in range(width, -1, -1):
        host = width - bits
        yield Prefix(ip.version, value >> host << host, bits)


def contains(outer, inner):
    """True when inner equals outer or sits strictly inside it."""
    if outer.family != inner.family or outer.bits > inner.bits:
        return False
    shift = (32 if outer.family == 4 else 128) - outer.bits
    return outer.network >> shift == inner.network >> shift
