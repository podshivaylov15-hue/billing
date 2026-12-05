#!/usr/bin/env python3
"""Debtor landing page (MikroTik dst-nat sends debtors' port-80 traffic here). Title/text are read from
radius_settings, i.e. edited in the web UI. Env: DATABASE_URL, NOTICE_LISTEN, NOTICE_PORT."""
import html
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg2

DSN = os.environ["DATABASE_URL"].replace("postgresql+psycopg2://", "postgresql://")
DEFAULT = ("Доступ в интернет временно ограничен", "На вашем лицевом счёте недостаточно средств. Пополните счёт.")
LISTEN = os.getenv("NOTICE_LISTEN", "146.158.15.254")
PORT = int(os.getenv("NOTICE_PORT", "8081"))
_cache = {"at": 0.0, "page": b""}

TEMPLATE = """<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{t}</title><style>body{{font-family:system-ui,Arial,sans-serif;background:#f4f6f8;color:#1b2733;margin:0;display:flex;min-height:100vh;align-items:center;justify-content:center}}
.c{{background:#fff;border-radius:12px;box-shadow:0 4px 24px rgba(0,0,0,.08);padding:32px 36px;max-width:480px;margin:16px}}h1{{font-size:22px;margin:0 0 12px}}p{{line-height:1.5;white-space:pre-wrap}}</style></head>
<body><div class="c"><h1>{t}</h1><p>{x}</p></div></body></html>"""


def page():
    if time.time() - _cache["at"] > 30:
        title, body = DEFAULT
        try:
            conn = psycopg2.connect(DSN, connect_timeout=3)
            try:
                cur = conn.cursor()
                cur.execute("SELECT notice_title, notice_text FROM radius_settings WHERE id = 1")
                row = cur.fetchone()
                if row:
                    title, body = row
            finally:
                conn.close()
        except Exception:
            pass
        _cache.update(at=time.time(), page=TEMPLATE.format(t=html.escape(title), x=html.escape(body)).encode("utf-8"))
    return _cache["page"]


class Handler(BaseHTTPRequestHandler):
    server_version, sys_version = "notice", ""

    def _own_host(self):
        host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        return host in ("", LISTEN, "localhost", "127.0.0.1")

    def _send(self, body_too):
        if not self._own_host():
            # проверки подключения телефонов/компьютеров и обычные http-сайты: 302 на нашу страницу — так captive portal определяется надёжно
            self.send_response(302)
            self.send_header("Location", "http://{}:{}/".format(LISTEN, PORT))
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        body = page()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if body_too:
            self.wfile.write(body)

    def do_GET(self):
        self._send(True)

    def do_HEAD(self):
        self._send(False)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer((LISTEN, PORT), Handler).serve_forever()
