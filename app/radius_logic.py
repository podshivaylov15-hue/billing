"""Pure RADIUS / MikroTik attribute logic (no DB, no network, no third-party imports)."""
import ipaddress
import re

ACTIVE = "active"
BLOCKED = "blocked"      # debtor
REJECTED = "rejected"    # suspended / closed subscriber or inactive service

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.@:\-]{1,64}$")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,64}$")
LIST_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,40}$")


def valid_username(value):
    return bool(value) and bool(USERNAME_RE.match(str(value)))


def valid_session_id(value):
    return bool(value) and bool(SESSION_ID_RE.match(str(value)))


def valid_ipv4(value):
    try:
        return isinstance(ipaddress.ip_address(str(value).strip()), ipaddress.IPv4Address)
    except ValueError:
        return False


def _minutes(text_value, is_end=False):
    t = str(text_value).strip()
    if t in ("24:00", "24:00:00"):
        return 1440
    parts = t.split(":")
    value = int(parts[0]) * 60 + int(parts[1])
    if is_end and value == 0:
        return 1440
    return value


def pick_period(periods, now_minutes):
    for p in periods or []:
        if _minutes(p["start_time"]) <= now_minutes < _minutes(p["end_time"], is_end=True):
            return p
    return None


def _rate(value, minimum=1):
    n = int(value)
    if n < minimum:
        raise ValueError("rate must be >= {}".format(minimum))
    return "{}M".format(n)


def rate_limit(download_mbps, upload_mbps, burst=None):
    """Mikrotik-Rate-Limit is rx/tx from the router's side: for a PPP client rx = client UPLOAD,
    so the string is '<upload>/<download>'. Verify with a speed test on a lab account."""
    result = "{}/{}".format(_rate(upload_mbps), _rate(download_mbps))
    if burst and burst.get("enabled"):
        bt_d = int(burst["download_burst_time_seconds"])
        bt_u = int(burst["upload_burst_time_seconds"])
        if bt_d < 1 or bt_u < 1:
            raise ValueError("burst time must be >= 1 second")
        result += " {}/{} {}/{} {}/{}".format(
            _rate(burst["upload_burst_limit_mbps"]), _rate(burst["download_burst_limit_mbps"]),
            _rate(burst["upload_burst_threshold_mbps"], 0), _rate(burst["download_burst_threshold_mbps"], 0),
            bt_u, bt_d)
    return result


def decide_state(subscriber_status, service_status, balance, debt_block_enabled, debt_threshold,
                 never_disconnect=False, unlimited_until=None, today=None, threshold_override=None, awaiting_payment=False,
                 pay_due_on=None, disconnect_on=None):
    """Per-subscriber exceptions (0.5.0): never_disconnect, unlimited_until (>= today), own threshold."""
    if subscriber_status in ("suspended", "closed") or service_status != "active":
        return REJECTED
    if disconnect_on is not None and today is not None and disconnect_on <= today:
        return BLOCKED  # назначенная дата отключения: закрываем независимо от баланса
    if never_disconnect:
        return ACTIVE
    if unlimited_until is not None and today is not None and unlimited_until >= today:
        return ACTIVE
    if pay_due_on is not None and today is not None and pay_due_on >= today:
        return ACTIVE  # срок оплаты ещё не наступил: долг не блокируем до этой даты включительно
    if awaiting_payment and debt_block_enabled:
        return BLOCKED  # предоплата: период не оплачен, доступ закрыт до оплаты
    limit = abs(threshold_override) if threshold_override is not None else abs(debt_threshold)
    if debt_block_enabled and balance < -limit:
        return BLOCKED
    return ACTIVE


def build_desired(password, ip, rate, state, block_mode, list_name, allow_list=""):
    reject = state == REJECTED or (state == BLOCKED and block_mode == "reject")
    if reject:
        return {"check": {("Auth-Type", ":=", "Reject")}, "reply": set()}
    check = {("Cleartext-Password", ":=", password)}
    reply = set()
    if ip:
        reply.add(("Framed-IP-Address", "=", ip))
    if rate:
        reply.add(("Mikrotik-Rate-Limit", "=", rate))
    if state == BLOCKED and block_mode == "address_list":
        reply.add(("Mikrotik-Address-List", "=", list_name))
    elif state == ACTIVE and allow_list:
        reply.add(("Mikrotik-Address-List", "=", allow_list))
    return {"check": check, "reply": reply}


def is_reject(check_rows):
    return ("Auth-Type", ":=", "Reject") in set(check_rows)


def classify_change(old_check, old_reply, new_check, new_reply):
    """'none' | 'rate' | 'full'"""
    if is_reject(old_check) != is_reject(new_check):
        return "full"
    old_r, new_r = set(old_reply), set(new_reply)
    if old_r == new_r:
        return "none"
    strip = lambda rows: {r for r in rows if r[0] != "Mikrotik-Rate-Limit"}
    return "rate" if strip(old_r) == strip(new_r) else "full"
