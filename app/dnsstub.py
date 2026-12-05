"""Минимальный DNS для должников (чистые функции, только stdlib). Имена из белого списка пересылаются на настоящий DNS,
всё остальное отвечает адресом страницы-заглушки; AAAA и прочие типы — пустой ответ (NODATA)."""
import ipaddress
import re
import socket
import struct

HOST_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9\-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
PRIVATE = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")]


def parse_whitelist(text_value):
    """Многострочный/через запятую список -> (domains, bad)."""
    good, bad = [], []
    for raw in re.split(r"[\s,;]+", str(text_value or "").lower()):
        raw = raw.strip().strip(".")
        if raw.startswith("*."):
            raw = raw[2:]
        if not raw:
            continue
        (good if HOST_RE.match(raw) else bad).append(raw)
    seen = []
    for g in good:
        if g not in seen:
            seen.append(g)
    return seen, bad


def domain_matches(name, domains):
    name = str(name or "").lower().rstrip(".")
    return any(name == d or name.endswith("." + d) for d in domains)


def parse_question(data):
    """-> dict(id, flags, name, qtype, qclass, qend) или None, если пакет не обычный запрос с одним вопросом."""
    if len(data) < 17:
        return None
    qid, flags, qd, an, ns, ar = struct.unpack("!HHHHHH", data[:12])
    if flags & 0x8000 or (flags >> 11) & 0xF != 0 or qd != 1:
        return None
    pos, labels = 12, []
    while True:
        if pos >= len(data):
            return None
        ln = data[pos]
        if ln == 0:
            pos += 1
            break
        if ln & 0xC0 or pos + 1 + ln > len(data):
            return None
        labels.append(data[pos + 1:pos + 1 + ln].decode("ascii", "replace").lower())
        pos += 1 + ln
    if pos + 4 > len(data):
        return None
    qtype, qclass = struct.unpack("!HH", data[pos:pos + 4])
    return {"id": qid, "flags": flags, "name": ".".join(labels), "qtype": qtype, "qclass": qclass, "qend": pos + 4}


def _header(q, rcode, ancount):
    flags = 0x8000 | (q["flags"] & 0x0100) | 0x0080 | rcode
    return struct.pack("!HHHHHH", q["id"], flags, 1, ancount, 0, 0)


def build_a(data, q, ip, ttl=30):
    ans = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, ttl, 4) + socket.inet_aton(ip)
    return _header(q, 0, 1) + data[12:q["qend"]] + ans


def build_nodata(data, q):
    return _header(q, 0, 0) + data[12:q["qend"]]


def build_refused(data, q):
    return _header(q, 5, 0) + data[12:q["qend"]]


def build_query(name, qtype=1, qid=0x1234):
    body = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\x00"
    return struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0) + body + struct.pack("!HH", qtype, 1)


def client_allowed(ip, networks):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(a in n for n in PRIVATE) or any(a in n for n in networks)


def answer(data, client_ip, networks, whitelist, stub_ip, forward):
    """Возвращает пакет-ответ или None (молчим). forward(data) -> bytes|None пересылает на настоящий DNS."""
    q = parse_question(data)
    if q is None:
        return None
    if not client_allowed(client_ip, networks):
        return build_refused(data, q)
    if domain_matches(q["name"], whitelist):
        return forward(data) or build_nodata(data, q)
    if q["qtype"] == 1 and q["qclass"] == 1:
        return build_a(data, q, stub_ip)
    return build_nodata(data, q)
