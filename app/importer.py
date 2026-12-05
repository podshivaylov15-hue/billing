"""Чистая логика импорта абонентов из CSV (без БД и сети): разбор, сопоставление колонок, проверка строк."""
import csv
import io
import re
from decimal import Decimal, InvalidOperation

from app import radius_logic as L

MAX_ROWS = 5000

FIELDS = [
    ("login", "PPPoE логин", True),
    ("password", "Пароль PPPoE", False),
    ("full_name", "ФИО / название", True),
    ("tariff", "Тариф (название)", True),
    ("phone", "Телефон", False),
    ("address", "Адрес", False),
    ("balance", "Баланс", False),
    ("ip", "Статический IP", False),
    ("mac", "MAC", False),
    ("contract", "Договор", False),
    ("account", "Лицевой счёт", False),
    ("next_charge", "Следующее списание (дата)", False),
    ("email", "Email", False),
]

SYNONYMS = {
    "login": ["login", "логин", "pppoe", "pppoe_username", "username", "user", "имя пользователя", "логин pppoe"],
    "password": ["password", "пароль", "pass", "pppoe_password", "пароль pppoe"],
    "full_name": ["full_name", "fio", "фио", "name", "имя", "абонент", "клиент", "фио абонента", "наименование"],
    "tariff": ["tariff", "тариф", "tarif", "tariff_name", "название тарифа", "тарифный план"],
    "phone": ["phone", "телефон", "тел", "mobile", "мобильный", "контактный телефон"],
    "address": ["address", "адрес", "адрес подключения"],
    "balance": ["balance", "баланс", "saldo", "остаток", "сальдо", "депозит"],
    "ip": ["ip", "ip-адрес", "ip адрес", "ip_address", "framed_ip", "ipv4", "статический ip"],
    "mac": ["mac", "mac-адрес", "mac адрес", "mac_address"],
    "contract": ["contract", "договор", "contract_no", "номер договора"],
    "account": ["account", "account_no", "лицевой", "лицевой счёт", "лицевой счет", "л/с", "лс", "ls", "id", "номер счёта"],
    "next_charge": ["next_charge", "next_charge_on", "следующее списание", "оплачено до", "paid_until", "дата списания"],
    "email": ["email", "e-mail", "почта", "эл. почта"],
}

ACCOUNT_RE = re.compile(r"^[A-Za-z0-9_.\-/]{1,32}$")


def decode_bytes(raw):
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def detect_delimiter(sample):
    first = sample.splitlines()[0] if sample else ""
    counts = {d: first.count(d) for d in (";", ",", "\t", "|")}
    best = max(counts, key=lambda d: counts[d])
    return best if counts[best] else ","


def parse_csv(text_value):
    """-> (headers, rows[list of list]). Бросает ValueError на пустой/слишком большой файл."""
    text_value = (text_value or "").lstrip("﻿")
    if not text_value.strip():
        raise ValueError("Файл пуст")
    delim = detect_delimiter(text_value)
    reader = csv.reader(io.StringIO(text_value), delimiter=delim)
    rows = [r for r in reader if any(c.strip() for c in r)]
    if len(rows) < 2:
        raise ValueError("В файле нет строк данных (нужна строка заголовков и хотя бы одна строка)")
    if len(rows) - 1 > MAX_ROWS:
        raise ValueError("Слишком много строк: {} (максимум {} за один пакет)".format(len(rows) - 1, MAX_ROWS))
    return [h.strip() for h in rows[0]], rows[1:]


def auto_mapping(headers):
    """field -> индекс колонки (или None)."""
    norm = [h.strip().lower() for h in headers]
    result = {}
    used = set()
    for field, _label, _req in FIELDS:
        idx = None
        for syn in SYNONYMS[field]:
            if syn in norm and norm.index(syn) not in used:
                idx = norm.index(syn)
                break
        result[field] = idx
        if idx is not None:
            used.add(idx)
    return result


def parse_balance(value):
    """'1 234,50' -> Decimal('1234.50'); пусто -> 0; мусор -> ValueError."""
    v = str(value or "").strip().replace("\xa0", "").replace(" ", "")
    if not v:
        return Decimal("0")
    if "," in v and "." in v:
        v = v.replace(",", "")
    else:
        v = v.replace(",", ".")
    try:
        d = Decimal(v)
    except InvalidOperation:
        raise ValueError("неверный баланс «{}»".format(value))
    if abs(d) > Decimal("1000000000"):
        raise ValueError("баланс вне диапазона")
    return d.quantize(Decimal("0.01"))


def parse_date(value):
    from datetime import datetime
    v = str(value or "").strip()
    if not v:
        return None
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S", "%d.%m.%Y %H:%M:%S"):
        try:
            return datetime.strptime(v, fmt).date()
        except ValueError:
            pass
    raise ValueError("неверная дата «{}»".format(value))


def extract_row(row, mapping):
    out = {}
    for field, idx in mapping.items():
        if idx is None or idx == "" or int(idx) >= len(row):
            out[field] = ""
        else:
            out[field] = row[int(idx)].strip()
    return out


def validate_row(data, options):
    """Возвращает (clean_dict | None, ошибка | None). options: default_password, require_password."""
    login = data.get("login", "")
    if not L.valid_username(login):
        return None, "логин пуст или содержит недопустимые символы"
    if not data.get("full_name"):
        return None, "не указано ФИО"
    password = data.get("password") or options.get("default_password") or ""
    if not password:
        return None, "нет пароля (нет колонки и не задан пароль по умолчанию)"
    if len(password) > 120 or len(password) < 1:
        return None, "пароль должен быть от 1 до 120 символов"
    ip = data.get("ip", "")
    if ip and not L.valid_ipv4(ip):
        return None, "неверный IP «{}»".format(ip)
    account = data.get("account", "")
    if account and not ACCOUNT_RE.match(account):
        account = ""  # неподходящий формат — присвоим свой лицевой счёт
    try:
        balance = parse_balance(data.get("balance"))
        next_charge = parse_date(data.get("next_charge"))
    except ValueError as exc:
        return None, str(exc)
    return {"login": login, "password": password, "full_name": data["full_name"][:180], "tariff": data.get("tariff", ""),
            "phone": data.get("phone", "")[:40], "address": data.get("address", ""), "balance": balance, "ip": ip,
            "mac": data.get("mac", "")[:32], "contract": data.get("contract", "")[:40], "account": account,
            "external_ref": data.get("account", "")[:80], "next_charge": next_charge, "email": data.get("email", "")[:160]}, None
