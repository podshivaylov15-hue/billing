#!/usr/bin/env python3
"""DNS для должников. MikroTik (dst-nat udp/tcp 53 из списка debtors) присылает сюда запросы абонентов без оплаты:
домены из белого списка резолвятся по-настоящему, остальные -> адрес страницы-заглушки (captive portal / http-сайты).
Env: DATABASE_URL, DNS_LISTEN (по умолчанию 0.0.0.0), DNS_PORT (5353), DNS_UPSTREAM (8.8.8.8,1.1.1.1), STUB_IP."""
import ipaddress
import os
import socket
import socketserver
import sys
import threading
import time

import psycopg2

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from app import dnsstub  # noqa: E402

DSN = os.environ["DATABASE_URL"].replace("postgresql+psycopg2://", "postgresql://")
LISTEN = os.getenv("DNS_LISTEN", "0.0.0.0")
PORT = int(os.getenv("DNS_PORT", "5353"))
STUB_IP = os.getenv("STUB_IP") or os.getenv("PUBLIC_IP") or LISTEN
UPSTREAM = [u.strip() for u in os.getenv("DNS_UPSTREAM", "8.8.8.8,1.1.1.1").split(",") if u.strip()]
_cfg = {"at": 0.0, "white": [], "nets": []}
_lock = threading.Lock()


def config():
    with _lock:
        if time.time() - _cfg["at"] > 30:
            white, nets = _cfg["white"], _cfg["nets"]
            try:
                conn = psycopg2.connect(DSN, connect_timeout=3)
                try:
                    cur = conn.cursor()
                    cur.execute("SELECT whitelist_domains FROM radius_settings WHERE id = 1")
                    row = cur.fetchone()
                    white = dnsstub.parse_whitelist(row[0] if row else "")[0]
                    cur.execute("SELECT network_cidr FROM ip_pools")
                    nets = []
                    for (c,) in cur.fetchall():
                        try:
                            nets.append(ipaddress.ip_network(str(c), strict=False))
                        except ValueError:
                            pass
                finally:
                    conn.close()
            except Exception:
                pass
            _cfg.update(at=time.time(), white=white, nets=nets)
        return _cfg["white"], _cfg["nets"]


def forward(data):
    for up in UPSTREAM:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(2.0)
        try:
            s.sendto(data, (up, 53))
            reply, _ = s.recvfrom(4096)
            return reply
        except OSError:
            continue
        finally:
            s.close()
    return None


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        data, sock = self.request
        white, nets = config()
        try:
            out = dnsstub.answer(data, self.client_address[0], nets, white, STUB_IP, forward)
        except Exception:
            out = None
        if out:
            sock.sendto(out, self.client_address)


class Server(socketserver.ThreadingMixIn, socketserver.UDPServer):
    daemon_threads = True
    allow_reuse_address = True
    max_packet_size = 4096


if __name__ == "__main__":
    Server((LISTEN, PORT), Handler).serve_forever()
