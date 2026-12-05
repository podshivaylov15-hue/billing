"""RADIUS integration on MikroTik via RouterOS API (driven from the web UI).

Everything created here carries the comment "ISPBILLING"; only such objects are ever removed.
The only pre-existing settings changed are /radius incoming and /ppp aaa, and only when the
administrator applies that step after seeing the current values."""
COMMENT = "ISPBILLING"
NOTICE_PORT = 8081
DNS_PORT = 5353
ALLOW_LIST = "ISPBILLING-allow"   # домены белого списка (RouterOS сам резолвит имена)
STEPS = ("radius_client", "incoming", "aaa", "debtor_rules", "remove_debtor_rules", "remove_radius_client", "disable_aaa")


def _id(row):
    return row.get("id") or row.get(".id")


def _mine(rows):
    return [r for r in rows if str(r.get("comment", "")).startswith(COMMENT)]


def read_state(api):
    return {
        "radius": api.get_resource("/radius").get(),
        "incoming": (api.get_resource("/radius/incoming").get() or [{}])[0],
        "aaa": (api.get_resource("/ppp/aaa").get() or [{}])[0],
        "filter": api.get_resource("/ip/firewall/filter").get(),
        "nat": api.get_resource("/ip/firewall/nat").get(),
    }


def expected_rules(dns_hijack=True):
    """(filter, nat) — сколько наших правил должно быть."""
    return 6, (3 if dns_hijack else 1)


def build_plan(state, server_ip, secret, dns_hijack=True):
    mine = _mine(state["radius"])
    foreign = len(state["radius"]) - len(mine)
    client_ok = (len(mine) == 1 and mine[0].get("address") == server_ip and mine[0].get("secret") == secret
                 and "ppp" in str(mine[0].get("service", "")))
    inc, aaa = state["incoming"], state["aaa"]
    inc_ok = str(inc.get("accept")) == "yes" and str(inc.get("port")) == "3799"
    aaa_ok = (str(aaa.get("use-radius")) == "yes" and str(aaa.get("accounting")) == "yes"
              and str(aaa.get("interim-update")) == "5m")
    f_mine, n_mine = _mine(state["filter"]), _mine(state["nat"])
    return {"steps": [
        {"id": "radius_client", "done": client_ok,
         "title": "RADIUS-клиент: service=ppp, адрес {}".format(server_ip),
         "current": "наших записей: {}; чужих RADIUS-серверов: {}".format(len(mine), foreign)},
        {"id": "incoming", "done": inc_ok, "title": "Приём Disconnect/CoA: accept=yes, порт 3799",
         "current": "accept={}, port={}".format(inc.get("accept"), inc.get("port"))},
        {"id": "aaa", "done": aaa_ok, "title": "PPP AAA: use-radius=yes, accounting=yes, interim-update=5m",
         "current": "use-radius={}, accounting={}, interim-update={}".format(aaa.get("use-radius"), aaa.get("accounting"), aaa.get("interim-update"))},
        {"id": "debtor_rules", "done": (len(f_mine), len(n_mine)) == expected_rules(dns_hijack),
         "title": "Правила для должников: {} forward + {} dst-nat (страница-заглушка{})".format(*expected_rules(dns_hijack), ", DNS-подмена" if dns_hijack else ""),
         "current": "наших filter: {}, nat: {}".format(len(f_mine), len(n_mine))},
    ], "removals": [
        {"id": "remove_debtor_rules", "title": "Удалить правила должников (только с комментарием ISPBILLING)"},
        {"id": "remove_radius_client", "title": "Удалить RADIUS-клиент ISPBILLING"},
        {"id": "disable_aaa", "title": "Выключить use-radius в /ppp aaa (абоненты вернутся на локальные secret)"},
    ]}


def _remove_all(resource, rows):
    n = 0
    for row in _mine(rows):
        resource.remove(id=_id(row))
        n += 1
    return n


def apply_step(api, step, server_ip, secret, list_name, notice_ip, whitelist=(), dns_hijack=True):
    if step == "radius_client":
        res = api.get_resource("/radius")
        removed = _remove_all(res, res.get())
        res.add(service="ppp", address=server_ip, secret=secret, timeout="3s", comment=COMMENT)
        return "RADIUS-клиент создан (старых наших удалено: {})".format(removed)
    if step == "incoming":
        api.get_resource("/radius/incoming").call("set", {"accept": "yes", "port": "3799"})
        return "Приём CoA/Disconnect включён"
    if step == "aaa":
        api.get_resource("/ppp/aaa").call("set", {"use-radius": "yes", "accounting": "yes", "interim-update": "5m"})
        return "PPP AAA: RADIUS и учёт включены"
    if step == "debtor_rules":
        flt, nat = api.get_resource("/ip/firewall/filter"), api.get_resource("/ip/firewall/nat")
        al = api.get_resource("/ip/firewall/address-list")
        _remove_all(flt, flt.get())
        _remove_all(nat, nat.get())
        _remove_all(al, al.get())
        for dom in whitelist:
            al.add(list=ALLOW_LIST, address=dom, comment=COMMENT + ": whitelist")
        fwd = [r for r in flt.get() if r.get("chain") == "forward"]
        anchor = {"place-before": _id(fwd[0])} if fwd else {}
        base = {"chain": "forward", "src-address-list": list_name}
        rules = [
            dict(base, protocol="udp", action="accept", comment=COMMENT + ": debtors DNS udp", **{"dst-port": "53"}),
            dict(base, protocol="tcp", action="accept", comment=COMMENT + ": debtors DNS tcp", **{"dst-port": "53"}),
            dict(base, action="accept", comment=COMMENT + ": debtors to billing", **{"dst-address": notice_ip}),
            dict(base, action="accept", comment=COMMENT + ": debtors whitelist", **{"dst-address-list": ALLOW_LIST}),
            dict(base, protocol="tcp", action="reject", comment=COMMENT + ": debtors reject tcp", **{"reject-with": "tcp-reset"}),
            dict(base, action="reject", comment=COMMENT + ": debtors reject other", **{"reject-with": "icmp-admin-prohibited"}),
        ]
        for rule in rules:  # all inserted before the same anchor: order is preserved
            flt.add(**dict(rule, **anchor))
        dst = [r for r in nat.get() if r.get("chain") == "dstnat"]
        nat_anchor = {"place-before": _id(dst[0])} if dst else {}
        nat_rules = [{"chain": "dstnat", "src-address-list": list_name, "protocol": "tcp", "dst-port": "80",
                      "action": "dst-nat", "to-addresses": notice_ip, "to-ports": str(NOTICE_PORT),
                      "comment": COMMENT + ": debtors http to notice"}]
        if dns_hijack:
            for proto in ("udp", "tcp"):
                nat_rules.append({"chain": "dstnat", "src-address-list": list_name, "protocol": proto, "dst-port": "53",
                                  "action": "dst-nat", "to-addresses": notice_ip, "to-ports": str(DNS_PORT),
                                  "comment": COMMENT + ": debtors dns " + proto})
        for rule in nat_rules:
            nat.add(**dict(rule, **nat_anchor))
        return "Правила должников созданы ({} filter + {} nat, доменов в белом списке: {}) выше существующих".format(len(rules), len(nat_rules), len(whitelist))
    if step == "remove_debtor_rules":
        flt, nat = api.get_resource("/ip/firewall/filter"), api.get_resource("/ip/firewall/nat")
        al = api.get_resource("/ip/firewall/address-list")
        return "Удалено правил: {}".format(_remove_all(flt, flt.get()) + _remove_all(nat, nat.get()) + _remove_all(al, al.get()))
    if step == "remove_radius_client":
        res = api.get_resource("/radius")
        return "Удалено RADIUS-клиентов: {}".format(_remove_all(res, res.get()))
    if step == "disable_aaa":
        api.get_resource("/ppp/aaa").call("set", {"use-radius": "no"})
        return "use-radius выключен"
    raise ValueError("unknown step")
