"""Чистая логика пулов IP: ёмкость, свободные адреса (без БД)."""
import ipaddress


def pool_range(network_cidr, start_ip=None, end_ip=None):
    """(first_int, last_int) пригодных адресов пула."""
    net = ipaddress.ip_network(network_cidr, strict=False)
    if net.version != 4:
        raise ValueError("Поддерживаются только IPv4 пулы")
    first, last = int(net.network_address), int(net.broadcast_address)
    if net.prefixlen < 31:
        first, last = first + 1, last - 1
    if start_ip:
        first = max(first, int(ipaddress.ip_address(start_ip)))
    if end_ip:
        last = min(last, int(ipaddress.ip_address(end_ip)))
    return first, last


def validate_pool(network_cidr, start_ip, end_ip, gateway, dns1, dns2):
    """Возвращает текст ошибки или None."""
    try:
        first, last = pool_range(network_cidr, start_ip, end_ip)
        for v in (gateway, dns1, dns2):
            if v:
                ipaddress.ip_address(v)
    except ValueError as exc:
        return "Неверный формат IP или CIDR: {}".format(exc)
    if first > last:
        return "Диапазон пуст: начальный адрес больше конечного или вне сети"
    return None


def usage(network_cidr, start_ip, end_ip, gateway, used_ips):
    first, last = pool_range(network_cidr, start_ip, end_ip)
    total = last - first + 1
    gw = int(ipaddress.ip_address(gateway)) if gateway else None
    if gw is not None and first <= gw <= last:
        total -= 1
    used = {int(ipaddress.ip_address(u)) for u in used_ips if u and _is_v4(u)}
    in_range = sum(1 for u in used if first <= u <= last and u != gw)
    return {"total": max(total, 0), "used": in_range, "free": max(total - in_range, 0)}


def free_ips(network_cidr, start_ip, end_ip, gateway, used_ips, limit=1):
    first, last = pool_range(network_cidr, start_ip, end_ip)
    gw = int(ipaddress.ip_address(gateway)) if gateway else None
    used = {int(ipaddress.ip_address(u)) for u in used_ips if u and _is_v4(u)}
    out, cur = [], first
    while cur <= last and len(out) < limit:
        if cur not in used and cur != gw:
            out.append(str(ipaddress.ip_address(cur)))
        cur += 1
    return out


def _is_v4(v):
    try:
        return isinstance(ipaddress.ip_address(str(v)), ipaddress.IPv4Address)
    except ValueError:
        return False
