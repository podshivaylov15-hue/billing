import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import mikrotik_setup as M


class Res:
    def __init__(self, rows):
        self.rows, self.calls, self.n = rows, [], 100

    def get(self):
        return [dict(r) for r in self.rows]

    def add(self, **kw):
        self.n += 1
        row = dict(kw, id="*%d" % self.n)
        pb = kw.pop("place-before", None)
        row.pop("place-before", None)
        idx = next((i for i, r in enumerate(self.rows) if r["id"] == pb), len(self.rows)) if pb else len(self.rows)
        self.rows.insert(idx, row)
        self.calls.append(("add", kw))

    def remove(self, id):
        self.rows[:] = [r for r in self.rows if r["id"] != id]
        self.calls.append(("remove", id))

    def call(self, name, args):
        self.calls.append((name, args))
        if name == "set":
            self.rows[0].update(args)


class Api:
    def __init__(self):
        self.r = {"/radius": Res([{"id": "*1", "address": "9.9.9.9", "comment": "other"}]),
                  "/radius/incoming": Res([{"accept": "no", "port": "1700"}]),
                  "/ppp/aaa": Res([{"use-radius": "no"}]),
                  "/ip/firewall/filter": Res([{"id": "*A", "chain": "forward", "action": "accept", "comment": "user rule"}]),
                  "/ip/firewall/nat": Res([{"id": "*B", "chain": "dstnat", "comment": "user nat"}]),
                  "/ip/firewall/address-list": Res([{"id": "*C", "list": "mine", "address": "1.1.1.1", "comment": "user list"}])}

    def get_resource(self, p):
        return self.r[p]


class T(unittest.TestCase):
    def test_flow(self):
        api = Api()
        plan = M.build_plan(M.read_state(api), "1.2.3.4", "sec")
        self.assertFalse(any(s["done"] for s in plan["steps"]))
        for s in ("radius_client", "incoming", "aaa", "debtor_rules"):
            M.apply_step(api, s, "1.2.3.4", "sec", "debtors", "1.2.3.4", whitelist=["payme.uz", "paynet.uz"])
        self.assertEqual(len([r for r in api.r["/ip/firewall/address-list"].rows if r.get("list") == "ISPBILLING-allow"]), 2)
        plan = M.build_plan(M.read_state(api), "1.2.3.4", "sec")
        self.assertTrue(all(s["done"] for s in plan["steps"]), plan)
        flt = api.r["/ip/firewall/filter"].rows
        self.assertEqual([r.get("comment") for r in flt][-1], "user rule")          # ours are ABOVE the user rule
        self.assertTrue(flt[5]["comment"].endswith("reject other"))                  # last of ours
        self.assertTrue(flt[0]["comment"].endswith("DNS udp"))
        self.assertEqual(api.r["/radius"].rows[0]["comment"], "other")               # foreign server untouched
        # idempotent re-apply, then removal leaves foreign objects alone
        M.apply_step(api, "debtor_rules", "1.2.3.4", "sec", "debtors", "1.2.3.4", whitelist=["payme.uz", "paynet.uz"])
        self.assertEqual(len(flt), 7)
        self.assertEqual(len(api.r["/ip/firewall/nat"].rows), 4)                     # 1 user + http + dns udp/tcp
        M.apply_step(api, "remove_debtor_rules", "", "", "", "")
        self.assertEqual([r["comment"] for r in api.r["/ip/firewall/address-list"].rows], ["user list"])
        M.apply_step(api, "remove_radius_client", "", "", "", "")
        self.assertEqual([r["comment"] for r in api.r["/ip/firewall/filter"].rows], ["user rule"])
        self.assertEqual([r["comment"] for r in api.r["/ip/firewall/nat"].rows], ["user nat"])
        self.assertEqual(len(api.r["/radius"].rows), 1)


if __name__ == "__main__":
    unittest.main()
