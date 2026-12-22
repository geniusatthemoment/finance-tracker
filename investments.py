"""Bond portfolios, Alfa XLSX imports and public MOEX ISS data.

No broker credentials, AI, tax calculations or changes to the expense ledger.
Amounts are Decimal RUB internally; bond prices are percent of remaining face value.
"""

import base64
import gzip
import hashlib
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from enum import Enum
from typing import NamedTuple
from zoneinfo import ZoneInfo


ISS = "https://iss.moex.com/iss"
MAX_FILE = 10_000_000
QUOTE_CACHE_TTL_SECONDS = 900
BOND_DESCRIPTION_CACHE_TTL_SECONDS = 86400
BOND_PAYMENT_SCHEDULE_CACHE_TTL_SECONDS = 3600
BOND_HISTORY_PAGE_SIZE = 100
BOND_HISTORY_OFFSET_LIMIT = 10000
COMMANDS = {"/portfolio", "/portfolio_day", "/daily_income", "/profit", "/pnl", "/forecast", "/maturity", "/bond", "/payments", "/invest", "/invest_import"}
HELP = (
    "Твои облигации\n\n"
    "/pnl — сколько заработал или потерял\n"
    "/portfolio — что у тебя куплено\n"
    "/portfolio_day — утренняя сводка портфеля сейчас\n"
    "/daily_income — купонный доход в день по каждой бумаге\n"
    "/forecast 31.12.2026 — сколько получишь к дате\n"
    "/maturity — сколько заработаешь до погашения\n"
    "/payments — когда ближайшие выплаты\n"
    "/bond Брусника — подробнее об облигации\n\n"
    "Можно просто написать «сколько заработал», «мои облигации» или «до 31.12.2026».\n"
    "Новый отчёт: пришли XLSX с подписью /invest_import. Налоги не считаем."
)
MENU = {"inline_keyboard": [
    [{"text": "Сколько заработал", "callback_data": "investcmd:pnl"}],
    [{"text": "Мои облигации", "callback_data": "investcmd:portfolio"}],
    [{"text": "Изменение за день", "callback_data": "investcmd:portfolio_day"}],
    [{"text": "Купоны в день", "callback_data": "investcmd:daily_income"}],
    [{"text": "До погашения", "callback_data": "investcmd:maturity"},
     {"text": "Ближайшие выплаты", "callback_data": "investcmd:payments"}],
    [{"text": "До какой даты?", "callback_data": "investcmd:forecast"}],
]}


class ISIN(str):
    """Validated bond identifier compatible with stored strings and URL parameters."""

    _pattern = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}\d$")

    def __new__(cls, value):
        if not cls._pattern.fullmatch(value):
            raise ValueError("Некорректный ISIN")
        return super().__new__(cls, value)


class PaymentKind(str, Enum):
    """The two supported kinds of bond cash payments."""

    COUPON = "coupon"
    PRINCIPAL = "principal"

    @classmethod
    def from_comment(cls, comment):
        low = comment.lower()
        if "купон" in low:
            return cls.COUPON
        if any(part in low for part in ("амортизац", "погашение облигац", "погашение номинал")):
            return cls.PRINCIPAL
        return None


def command_text(text):
    """Plain Russian shortcuts, without intercepting valid expense entries."""
    normalized = text.strip().casefold()
    aliases = {"облигации": "/invest", "мои облигации": "/portfolio", "сколько заработал": "/pnl",
               "прибыль по облигациям": "/pnl", "до погашения": "/maturity", "ближайшие выплаты": "/payments",
               "сводка портфеля": "/portfolio_day", "изменение портфеля": "/portfolio_day",
               "доход в день": "/daily_income", "доход по купонам": "/daily_income"}
    if normalized in aliases:
        return aliases[normalized]
    match = re.fullmatch(r"(?:до|прогноз)\s+(\d{1,2}\.\d{1,2}\.\d{4})", normalized)
    if match:
        return "/forecast " + match[1]
    parts = text.split(maxsplit=1)
    if parts and parts[0].lower() in COMMANDS:
        return parts[0].lower() + (" " + parts[1] if len(parts) > 1 else "")
    return None


def init_db(connection):
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS investment_reports (
            chat_id INTEGER NOT NULL, account TEXT NOT NULL, sha256 TEXT NOT NULL,
            start_day TEXT NOT NULL, end_day TEXT NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY(chat_id, sha256)
        );
        CREATE TABLE IF NOT EXISTS investment_market_cache (
            cache_key TEXT PRIMARY KEY, fetched_at REAL NOT NULL, data TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS investment_daily_snapshots (
            chat_id INTEGER NOT NULL, day TEXT NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY(chat_id, day)
        );
        CREATE TABLE IF NOT EXISTS investment_daily_history (
            chat_id INTEGER NOT NULL, day TEXT NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY(chat_id, day)
        );
        CREATE TABLE IF NOT EXISTS investment_income_hourly (
            chat_id INTEGER PRIMARY KEY, hour TEXT NOT NULL, ledger TEXT NOT NULL, data TEXT NOT NULL
        );
    """)


def dec(value):
    try:
        result = Decimal(str(value).replace(" ", "").replace(",", "."))
    except (InvalidOperation, ValueError) as error:
        raise ValueError("Некорректное число в брокерском отчёте.") from error
    if not result.is_finite():
        raise ValueError("Некорректное число в брокерском отчёте.")
    return result


def rub(value):
    if value is None:
        return "нет данных"
    return f"{dec(value).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):,.2f}".replace(",", " ") + " ₽"


def clean(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def day(value):
    if isinstance(value, (date, datetime)):
        return value.date() if isinstance(value, datetime) else value
    text = clean(value).split(" ")[0]
    for fmt in ("%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    raise ValueError("Дата должна быть в формате 31.12.2026.")


def table(data, name):
    block = data.get(name, {})
    return [dict(zip(block.get("columns", []), row)) for row in block.get("data", [])]


def parse_alfa(content):
    """Read only. Keep normalized financial rows, never the client's name."""
    sheets = _read_alfa_sheets(content)
    position_rows = sheets["Динамика позиций"]
    period, account = _parse_alfa_metadata(position_rows)
    bonds = _parse_alfa_positions(position_rows)
    trades = _parse_alfa_completed_trades(sheets["Завершенные сделки"], bonds)
    pending = _parse_alfa_pending_trades(sheets.get("Незавершенные сделки", []), bonds, period[1])
    cash = _parse_alfa_cash(sheets["Движение ДС"])
    warnings = _alfa_operation_warnings(sheets.get("Неторговые операции", []), bonds)
    report = {"account": account, "start": period[0].isoformat(), "end": period[1].isoformat(),
              "bonds": bonds, "trades": trades, "cash": cash, "warnings": warnings}
    if pending:
        report["pending_trades"] = pending
    return report


def _read_alfa_sheets(content):
    if len(content) > MAX_FILE:
        raise ValueError("XLSX слишком большой (максимум 10 МБ).")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if sum(info.file_size for info in archive.infolist()) > 60_000_000:
                raise ValueError("Распакованный XLSX слишком большой.")
        import openpyxl
        workbook = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except (zipfile.BadZipFile, KeyError, OSError) as error:
        raise ValueError("Не удалось прочитать XLSX.") from error
    try:
        sheets = {s.title.strip(): list(s.iter_rows(values_only=True)) for s in workbook}
        for name, sheet_rows in sheets.items():
            width = max((len(r) for r in sheet_rows), default=0)
            sheets[name] = [r + (None,) * (width - len(r)) for r in sheet_rows]
    finally:
        workbook.close()
    required = {"Динамика позиций", "Завершенные сделки", "Движение ДС"}
    if not required.issubset(sheets):
        raise ValueError("Нужен брокерский XLSX Альфа-Инвестиций с динамикой позиций, сделками и движением ДС.")
    return sheets


def _parse_alfa_metadata(rows):
    period = None
    account = None
    for row in rows[:12]:
        for value in row:
            text = clean(value)
            match = re.fullmatch(r"(\d{2}\.\d{2}\.\d{4})\s*-\s*(\d{2}\.\d{2}\.\d{4})", text)
            if match:
                period = (day(match[1]), day(match[2]))
            match = re.search(r"№\s*(\d+)\s+от", text)
            if match:
                account = match[1]
    if not period or not account or period[0] > period[1]:
        raise ValueError("В XLSX не найден корректный период или номер счёта.")
    return period, account


def _parse_alfa_positions(rows):
    header = next((i for i, r in enumerate(rows) if "Инструмент" in [clean(v) for v in r]), None)
    if header is None:
        raise ValueError("Не найдена таблица позиций.")
    labels = [clean(v) for v in rows[header]]
    name_col = labels.index("Актив ¹") if "Актив ¹" in labels else next((i for i, v in enumerate(labels) if v.startswith("Актив")), -1)
    qty_cols = [i for i, v in enumerate(labels) if v.startswith("кол-во")]
    val_cols = [i for i, v in enumerate(labels) if v.startswith("стоимость")]
    if name_col < 0 or len(qty_cols) < 2 or len(val_cols) < 2:
        raise ValueError("Неизвестный формат колонок позиций.")
    bonds = {}
    in_bonds = False
    for i in range(header + 1, len(rows)):
        row = rows[i]
        instrument = clean(row[labels.index("Инструмент")])
        if instrument:
            in_bonds = instrument == "Облигации"
        if not in_bonds or not isinstance(row[qty_cols[0]], (int, float)):
            continue
        try:
            isin = ISIN(clean(rows[i + 1][name_col]) if i + 1 < len(rows) else "")
        except ValueError as error:
            raise ValueError("У облигации не найден ISIN.") from error
        bonds[isin] = {
            "name": clean(row[name_col]), "opening": str(dec(row[qty_cols[0]])),
            "quantity": str(dec(row[qty_cols[1]])), "reported_value": str(dec(row[val_cols[1]])),
        }
        if dec(bonds[isin]["opening"]) < 0 or dec(bonds[isin]["quantity"]) < 0:
            raise ValueError("Короткие позиции по облигациям пока не поддерживаются.")
    return bonds


def _alfa_trade_columns(rows):
    trade_labels = {
        "id": "№ сделки", "date": "Дата заключен", "settled": "Дата расчетов",
        "isin": "ISIN", "qty": "Количество актива", "amount": "Сумма сделки",
        "nkd": "В т.ч. НКД", "fee": "Комиссия банка", "currency": "Валюта расчетов",
        "comment": "Коммент.", "name": "Актив",
    }
    header = next((r for r in rows if any(clean(v) == "№ сделки" for v in r)), ())
    return {key: next((i for i, v in enumerate(header) if clean(v).startswith(label)), None)
            for key, label in trade_labels.items()}


def _parse_alfa_completed_trades(trade_rows, bonds):
    """Parse trades and include bonds absent from the position table."""
    trades = []
    columns = _alfa_trade_columns(trade_rows)
    if any(columns[k] is None for k in ("id", "date", "settled", "isin", "qty", "amount", "nkd", "fee", "currency")):
        raise ValueError("Неизвестный формат колонок сделок.")
    for row in trade_rows:
        isin = clean(row[columns["isin"]])
        comment = clean(row[columns["comment"]]) if columns["comment"] is not None else ""
        if "репо" in comment.lower():
            continue
        try:
            isin = ISIN(isin)
        except ValueError:
            continue
        if isin not in bonds:
            name = clean(row[columns['name']]) if columns['name'] is not None else ''
            if not re.search(r'\bБО\b|облигац|\bОФЗ\b', name, re.IGNORECASE):
                continue
            bonds[isin] = {'name': name, 'opening': '0', 'quantity': '0', 'reported_value': '0', 'trade_only': True}
        if clean(row[columns["currency"]]) not in ("RUB", "SUR"):
            raise ValueError("Пока поддерживаются только рублёвые облигации.")
        trades.append({
            "id": clean(row[columns["id"]]).split()[0], "isin": isin,
            "date": day(row[columns["date"]]).isoformat(),
            "settled": day(row[columns["settled"]]).isoformat(),
            "quantity": str(dec(row[columns["qty"]])),
            "amount": str(abs(dec(row[columns["amount"]]))),
            "nkd": str(dec(row[columns["nkd"]] or 0)),
            "fee": str(dec(row[columns["fee"]] or 0)),
        })
    if not bonds:
        raise ValueError("В отчёте не найдено облигаций.")
    return trades


def _parse_alfa_pending_trades(pending_rows, bonds, period_end):
    pending = []
    columns = _alfa_trade_columns(pending_rows)
    if all(columns[key] is not None for key in ("isin", "qty", "settled")):
        for row in pending_rows:
            isin = clean(row[columns["isin"]])
            comment = clean(row[columns["comment"]]) if columns["comment"] is not None else ""
            if isin not in bonds or "репо" in comment.casefold():
                continue
            settled = day(row[columns["settled"]])
            if settled > period_end:
                pending.append({"isin": ISIN(isin), "settled": settled.isoformat(),
                                "quantity": str(dec(row[columns["qty"]]))})
    return pending


def _parse_alfa_cash(cash_rows):
    cash = []
    h = next((r for r in cash_rows if "Наименование операции" in [clean(v) for v in r]), None)
    if h is None:
        raise ValueError("Не найдена таблица движения денег.")
    labels = [clean(v) for v in h]
    comment_col = labels.index("Комментарий")
    # Alfa has a day in the first Date column and a timestamp in the next populated one.
    operation_col = labels.index("Наименование операции")
    rub_col = next((i for r in cash_rows for i, v in enumerate(r) if clean(v) == "RUB" and i > comment_col), None)
    if rub_col is None:
        raise ValueError("В отчёте нет рублёвого движения денег.")
    occurrences = Counter()
    for row in cash_rows:
        comment = clean(row[comment_col])
        kind = PaymentKind.from_comment(comment)
        if not kind:
            continue
        timestamps = [v for v in row[:operation_col] if isinstance(v, datetime) or re.search(r"\d{2}:\d{2}", clean(v))]
        timestamp = timestamps[-1] if timestamps else next((v for v in row[:operation_col] if v), None)
        cash_day = day(timestamp)
        amount = dec(row[rub_col])
        if amount <= 0:
            raise ValueError("Отрицательная/нулевая выплата: нужна ручная проверка отчёта.")
        reg = re.search(r"\b(?:4B|4-|[1-4]\d)[A-Z0-9-]+", comment, re.IGNORECASE)
        regcode = reg[0].upper() if reg else ""
        key = f"{clean(timestamp)}|{kind.value}|{regcode or comment}|{amount}"
        occurrences[key] += 1
        cash.append({"id": key + f"|{occurrences[key]}", "date": cash_day.isoformat(),
                     "kind": kind, "regnumber": regcode, "comment": comment, "amount": str(amount)})
    return cash


def _alfa_operation_warnings(rows, bonds):
    warnings = []
    # Do not silently invent acquisition costs for non-trading transfers/corporate actions.
    for row in rows[15:]:
        # Redemption cancellation is reconciled against cash and MOEX in results.
        if 'аннулирование выпуска' in ' '.join(clean(v) for v in row).casefold():
            continue
        if any(isin in " ".join(clean(v) for v in row) or bond["name"] in " ".join(clean(v) for v in row)
               for isin, bond in bonds.items()):
            warnings.append("Есть неторговые операции с облигациями: себестоимость требует проверки.")
            break
    return warnings


def import_report(connection, chat_id, content):
    digest = hashlib.sha256(content).hexdigest()
    report = parse_alfa(content)
    return report if save_report(connection, chat_id, digest, report) else None


def save_report(connection, chat_id, digest, report):
    same = connection.execute("SELECT data FROM investment_reports WHERE chat_id=? AND sha256=?", (chat_id, digest)).fetchone()
    if same and json.loads(same[0]) == report:
        return False
    existing = connection.execute("SELECT data FROM investment_reports WHERE chat_id=?", (chat_id,)).fetchall()
    if any(json.loads(r[0])["account"] != report["account"] for r in existing):
        raise ValueError("Уже импортирован другой брокерский счёт. Пока один счёт на пользователя.")
    # Overlaps are safe only when the same transaction has identical financial fields.
    old_trades = {t["id"]: t for r in existing for t in json.loads(r[0])["trades"]}
    for trade in report["trades"]:
        if trade["id"] in old_trades and trade != old_trades[trade["id"]]:
            raise ValueError("Сделка отличается от ранее импортированной. Отчёт не сохранён.")
    if same:
        previous = json.loads(same[0])
        if not {t['id'] for t in previous['trades']}.issubset({t['id'] for t in report['trades']}) or previous['cash'] != report['cash']:
            raise ValueError('Обновлённый импорт теряет операции. Отчёт не сохранён.')
    connection.execute("INSERT INTO investment_reports VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(chat_id,sha256) DO UPDATE SET data=excluded.data",
                       (chat_id, report["account"], digest, report["start"], report["end"], json.dumps(report, ensure_ascii=False)))
    return True


def bootstrap(connection, encoded, allowed_users):
    """Optional private, one-time deployment import; never store reports in Git."""
    if not encoded:
        return False
    payload = json.loads(gzip.decompress(base64.b64decode(encoded)))
    chat_id = int(payload["chat_id"])
    if chat_id not in allowed_users:
        raise ValueError("Bootstrap user is not on the allowlist")
    imported = save_report(connection, chat_id, payload["sha256"], payload["report"])
    for cached in payload.get("market_cache", []):
        connection.execute("""INSERT INTO investment_market_cache VALUES (?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET fetched_at=excluded.fetched_at, data=excluded.data
            WHERE excluded.fetched_at > investment_market_cache.fetched_at""", cached)
    return imported


def _merge_settled_trades(bond, trades, isin, cutoff):
    bond["trades"].update({
        trade["id"]: trade
        for trade in trades
        if trade["isin"] == isin and trade["settled"] <= cutoff
    })


def portfolio(connection, chat_id):
    reports = [json.loads(r[0]) for r in connection.execute(
        "SELECT data FROM investment_reports WHERE chat_id=? ORDER BY start_day, end_day", (chat_id,))]
    if not reports:
        return None
    latest = max(reports, key=lambda r: (r["end"], -date.fromisoformat(r["start"]).toordinal()))
    result = {"asof": date.fromisoformat(latest["end"]), "start": reports[0]["start"], "bonds": {}, "cash": {}, "warnings": []}
    result["pending_trades"] = latest.get("pending_trades", [])
    bonds = result["bonds"]
    frontier = reports[0]["end"]
    for report in reports:
        if date.fromisoformat(report["start"]) > date.fromisoformat(frontier) + timedelta(days=1):
            result["warnings"].append("Между отчётами есть пропуск: полная прибыль недоступна.")
        frontier = max(frontier, report["end"])
        result["warnings"].extend(report["warnings"])
        result["cash"].update({c["id"]: c for c in report["cash"] if c["date"] <= latest["end"]})
        for isin, record in report["bonds"].items():
            if isin not in bonds:
                bonds[isin] = dict(record, trades={})
            _merge_settled_trades(bonds[isin], report["trades"], isin, latest["end"])
    for isin, bond in bonds.items():
        latest_bond = latest["bonds"].get(isin, {})
        bond["quantity"] = latest_bond.get("quantity", "0")
        bond["reported_value"] = latest_bond.get("reported_value", "0")
        expected = dec(bond["opening"]) + sum((dec(t["quantity"]) for t in bond["trades"].values()), Decimal(0))
        bond['expected_quantity'] = expected
        bond['history_complete'] = dec(bond['opening']) == 0 and expected >= 0 and not result['warnings']
        bond['asof'] = result['asof']
        bond["complete"] = dec(bond["opening"]) == 0 and expected == dec(bond["quantity"]) and not result["warnings"]
    result["warnings"] = list(dict.fromkeys(result["warnings"]))
    return result


def fetch_json(path):
    request = urllib.request.Request(ISS + path, headers={"User-Agent": "finance-tracker/1.0"})
    with urllib.request.urlopen(request, timeout=8) as response:
        return json.loads(response.read(5_000_000))


class Market:
    """Public market cache and calculations for one explicitly supplied portfolio."""
    def __init__(self, db_factory, fetch=fetch_json, *, securities=None, portfolio_state=None):
        self.db_factory = db_factory
        self.fetch = fetch
        self._securities = {} if securities is None else dict(securities)
        self._portfolio_state = portfolio_state

    @classmethod
    def for_portfolio(cls, state):
        return cls(None, portfolio_state=state)

    def cached(self, key, path, ttl):
        with self.db_factory() as conn:
            row = conn.execute("SELECT fetched_at,data FROM investment_market_cache WHERE cache_key=?", (key,)).fetchone()
        if row and time.time() - row[0] < ttl:
            return json.loads(row[1]), row[0], False
        try:
            data = self.fetch(path)
            if not isinstance(data, dict) or not data:
                raise ValueError("Пустой ответ MOEX")
            fetched_at = time.time()
            with self.db_factory() as conn:
                conn.execute("INSERT OR REPLACE INTO investment_market_cache VALUES (?, ?, ?)", (key, fetched_at, json.dumps(data)))
            return data, fetched_at, False
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            # If the request fails, return cached data when available.
            if row:
                return json.loads(row[1]), row[0], True
            return {}, None, True

    def security(self, isin):
        isin = ISIN(isin)
        quoted = urllib.parse.quote(isin, safe="")
        data, fetched, stale = self.cached("quote:" + isin,
            f"/engines/stock/markets/bonds/securities/{quoted}.json?iss.meta=off", QUOTE_CACHE_TTL_SECONDS)
        # Primary board from description, not an arbitrary negotiated-trades quote.
        description, _, desc_stale = self.cached("description:" + isin,
            f"/securities/{quoted}.json?iss.meta=off", BOND_DESCRIPTION_CACHE_TTL_SECONDS)
        boards = table(description, "boards")
        primary = next((r.get("boardid") for r in boards if r.get("is_primary") == 1), None)
        securities = table(data, "securities")
        security = next((s for s in securities if s.get("BOARDID") == primary), None)
        if security is None:
            security = next((s for s in securities if str(s.get("BOARDID", "")).startswith("TQ")), None)
        security = security or {}
        md = next((r for r in table(data, "marketdata") if r.get("BOARDID") == security.get("BOARDID")), {})
        last = md.get("LAST")
        price = last if last is not None else security.get("PREVPRICE")
        stamp = md.get("SYSTIME") if last is not None else security.get("PREVDATE")
        schedule, sfetched, sstale = self.cached("schedule:" + isin,
            f"/securities/{quoted}/bondization.json?iss.meta=off&limit=unlimited",
            BOND_PAYMENT_SCHEDULE_CACHE_TTL_SECONDS)
        desc = {r["name"]: r["value"] for r in table(description, "description")}
        return {"security": security, "price": price, "quote_at": stamp, "fetched": fetched,
                "stale": stale or desc_stale, "schedule_stale": sstale, "schedule_at": sfetched,
                "coupons": table(schedule, "coupons"), "amortizations": table(schedule, "amortizations"),
                "offers": table(schedule, "offers"), "description": desc}

    def history(self, isin, start, end):
        try:
            isin = ISIN(isin)
        except ValueError as error:
            raise ValueError('Некорректный запрос истории MOEX') from error
        if start > end:
            raise ValueError('Некорректный запрос истории MOEX')
        rows = []
        for offset in range(0, BOND_HISTORY_OFFSET_LIMIT, BOND_HISTORY_PAGE_SIZE):
            path = f'/history/engines/stock/markets/bonds/securities/{isin}.json?from={start}&till={end}&start={offset}&iss.meta=off'
            data, _, _ = self.cached(f'history:{isin}:{start}:{end}:{offset}', path, 86400)
            if not data:
                raise ValueError('MOEX не вернул архив котировок')
            page = table(data, 'history')
            rows.extend(page)
            cursor = table(data, 'history.cursor')
            if cursor:
                if cursor[0]['INDEX'] + cursor[0]['PAGESIZE'] >= cursor[0]['TOTAL']:
                    return rows
            elif len(page) < BOND_HISTORY_PAGE_SIZE:
                return rows
            if not page:
                raise ValueError('Архив MOEX загружен не полностью')
        raise ValueError('Архив MOEX слишком большой')

    def all(self, isins):
        with ThreadPoolExecutor(max_workers=4) as pool:
            self._securities = dict(zip(isins, pool.map(self.security, isins)))
        return self._securities


    @staticmethod
    def maturity_value(market):
        return market["security"].get("MATDATE") or market["description"].get("MATDATE")

    def forecast(self, isin, qty, asof, target):
        if isin not in self._securities:
            self._securities[isin] = self.security(isin)
        market = self._securities[isin]
        entries, unknown = [], []
        unknown_payments = []
        for kind, rows, datekey in ((PaymentKind.COUPON, market["coupons"], "coupondate"), (PaymentKind.PRINCIPAL, market["amortizations"], "amortdate")):
            for row in rows:
                if not row.get(datekey):
                    continue
                when = day(row[datekey])
                if asof < when <= target:
                    value = payment_value(row)
                    if value is None:
                        unknown_payments.append((when, kind))
                    else:
                        entries.append({"day": when, "kind": kind, "amount": value * qty})
        coupons = sum((e["amount"] for e in entries if e["kind"] == PaymentKind.COUPON), Decimal(0))
        principal = sum((e["amount"] for e in entries if e["kind"] == PaymentKind.PRINCIPAL), Decimal(0))
        maturity_value = self.maturity_value(market)
        maturity = day(maturity_value) if maturity_value and maturity_value != "0000-00-00" else None
        if unknown_payments:
            first = min(p[0] for p in unknown_payments)
            unknown.append(f"Размер {len(unknown_payments)} выплат не определён, первая {first:%d.%m.%Y}")
        if qty and not market["coupons"]:
            unknown.append("Нет календаря купонов")
        if qty and (not maturity or not market["amortizations"]):
            unknown.append("Нет полного графика возврата номинала")
        elif qty and maturity and max(day(r["amortdate"]) for r in market["amortizations"] if r.get("amortdate")) < maturity:
            unknown.append("График возврата номинала не покрывает погашение")
        if qty and maturity and market["coupons"] and max(day(r["coupondate"]) for r in market["coupons"] if r.get("coupondate")) < min(target, maturity):
            unknown.append("Календарь купонов не покрывает весь период")
        if market["schedule_stale"]:
            unknown.append("Календарь не обновлён: используется сохранённая версия")
        if any(str(market["description"].get(k, "0")) == "1" for k in ("HASDEFAULT", "HASTECHNICALDEFAULT")):
            unknown.append("MOEX отмечает дефолт/технический дефолт: выплаты под риском")
        offer_values = [market["security"].get(k) for k in ("OFFERDATE", "BUYBACKDATE", "CALLOPTIONDATE", "PUTOPTIONDATE")]
        offer_values += [r.get("offerdate") for r in market["offers"]]
        if any(v and v != "0000-00-00" and asof < day(v) <= target for v in offer_values):
            unknown.append("В периоде есть оферта/call/put: прогноз после неё условный")
        end_accrual = Decimal(0) if maturity and target >= maturity else accrual(market["coupons"], target)
        start_accrual = accrual(market["coupons"], asof)
        earned = coupons + qty * (end_accrual - start_accrual) if start_accrual is not None and end_accrual is not None and not unknown else None
        return {"entries": entries, "coupons": coupons, "principal": principal, "unknown": unknown,
                "earned": earned, "maturity": maturity}

    def ledger_fingerprint(self):
        state = self._portfolio_state
        if state is None:
            raise ValueError("Не загружено состояние портфеля")
        ledger = {'bonds': state['bonds'], 'cash': state['cash'], 'asof': state['asof']}
        return hashlib.sha256(json.dumps(ledger, sort_keys=True, default=str).encode()).hexdigest()

    def ledger_totals(self, through):
        state = self._portfolio_state
        if state is None:
            raise ValueError("Не загружено состояние портфеля")
        trades = [t for b in state['bonds'].values() for t in b['trades'].values() if day(t['settled']) <= through]
        payouts = [p for p in state['cash'].values() if day(p['date']) <= through]
        def signed_trade(t, field):
            return (Decimal(-1) if dec(t['quantity']) > 0 else Decimal(1)) * dec(t[field])
        return {
            'net_clean_trades': str(sum((signed_trade(t, 'amount') - signed_trade(t, 'nkd') for t in trades), Decimal(0))),
            'net_nkd_trades': str(sum((signed_trade(t, 'nkd') for t in trades), Decimal(0))),
            'fees': str(sum((dec(t['fee']) for t in trades), Decimal(0))),
            'coupons': str(sum((dec(p['amount']) for p in payouts if p['kind'] == PaymentKind.COUPON), Decimal(0))),
            'principal': str(sum((dec(p['amount']) for p in payouts if p['kind'] == PaymentKind.PRINCIPAL), Decimal(0))),
        }

def cash_by_bond(state, markets):
    by_reg = {str(m["security"].get("REGNUMBER") or m["description"].get("REGNUMBER") or "").upper(): isin
              for isin, m in markets.items()}
    payments = defaultdict(list)
    unmatched = []
    for cash in state["cash"].values():
        isin = by_reg.get(cash["regnumber"]) if cash["regnumber"] else None
        if not isin:
            matches = [i for i, b in state["bonds"].items() if b["name"].casefold() in cash["comment"].casefold()]
            isin = matches[0] if len(matches) == 1 else None
        if isin:
            payments[isin].append(cash)
        else:
            unmatched.append(cash)
    return payments, unmatched


def _reconcile_redemption(complete, bond, market, payments):
    """Check final redemption when an otherwise incomplete position is eligible."""
    if complete:
        return complete
    if not bond.get('history_complete') or dec(bond['quantity']) != 0:
        return complete
    maturity = Market.maturity_value(market)
    if not maturity or maturity == '0000-00-00' or day(maturity) > bond['asof']:
        return complete
    maturity_day = day(maturity)
    final = [r for r in market['amortizations'] if r.get('amortdate') and day(r['amortdate']) == maturity_day]
    paid = sum((dec(p['amount']) for p in payments if p['kind'] == PaymentKind.PRINCIPAL and day(p['date']) >= maturity_day), Decimal(0))
    face = sum((payment_value(r) or Decimal(0) for r in final), Decimal(0))
    return bool(face > 0 and paid == bond['expected_quantity'] * face)


def _position_market_value(quantity, market):
    if quantity == 0:
        return Decimal(0)
    security = market['security']
    price = market['price']
    face_value = security.get('FACEVALUE')
    accrued = security.get('ACCRUEDINT')
    if price is None or face_value is None or accrued is None:
        return None
    if security.get('FACEUNIT') not in ('RUB', 'SUR'):
        return None
    return quantity * (dec(price) / 100 * dec(face_value) + dec(accrued))


def results(bond, market, payments):
    """FIFO cost allocation. Missing opening costs disable only profit, not receipts."""
    lots = []
    realized = Decimal(0)
    net_trades = Decimal(0)
    fees = Decimal(0)
    complete = bond["complete"]
    for t in sorted(bond["trades"].values(), key=lambda t: (t["settled"], t["date"], t["id"])):
        qty, amount, fee = dec(t["quantity"]), dec(t["amount"]), dec(t["fee"])
        fees += fee
        if qty > 0:
            lots.append([qty, (amount + fee) / qty])
            net_trades -= amount + fee  # amount already includes NKD
        elif qty < 0:
            net_trades += amount - fee
            remaining, cost = -qty, Decimal(0)
            while lots and remaining > 0:
                taken = min(remaining, lots[0][0])
                cost += taken * lots[0][1]
                remaining -= taken
                lots[0][0] -= taken
                if lots[0][0] == 0:
                    lots.pop(0)
            if remaining:
                complete = False
            realized += amount - fee - cost
    coupons = sum((dec(c["amount"]) for c in payments if c["kind"] == PaymentKind.COUPON), Decimal(0))
    principal = sum((dec(c["amount"]) for c in payments if c["kind"] == PaymentKind.PRINCIPAL), Decimal(0))
    # Fully redeemed positions disappear from Alfa's ending positions. Verify the
    # missing units against the exchange's final redemption, not a guessed sale.
    complete = _reconcile_redemption(complete, bond, market, payments)
    # Corporate-action cost allocation is not guessed. Full profit via cash+valuation
    # remains unavailable until the quantity/history reconciliation succeeds.
    allocation_complete = complete and not principal
    qty = dec(bond["quantity"])
    sec = market["security"]
    value = _position_market_value(qty, market)
    cost = sum((q * unit for q, unit in lots), Decimal(0)) if allocation_complete else None
    total = net_trades + coupons + principal + value if complete and value is not None else None
    clean_trades = sum(((Decimal(-1) if dec(t['quantity']) > 0 else Decimal(1)) * (dec(t['amount']) - dec(t['nkd'])) for t in bond['trades'].values()), Decimal(0))
    accrued_trades = sum(((Decimal(-1) if dec(t['quantity']) > 0 else Decimal(1)) * dec(t['nkd']) for t in bond['trades'].values()), Decimal(0))
    current_accrued = qty * dec(sec.get('ACCRUEDINT') or 0)
    price_result = clean_trades + principal + value - current_accrued if total is not None else None
    accrued_result = accrued_trades + current_accrued if total is not None else None
    return {"value": value, "cost": cost, "coupons": coupons, "principal": principal, "fees": fees,
            "realized": realized if allocation_complete else None,
            "unrealized": value - cost if allocation_complete and value is not None else None,
            "total": total, "complete": complete, "net_trades": net_trades,
            'price_result': price_result, 'accrued_result': accrued_result}


def payment_value(row):
    if row.get("faceunit") not in ("RUB", "SUR"):
        return None
    value = row.get("value_rub")
    if value is None:
        value = row.get("value")
    return dec(value) if value is not None else None


def coupon_period(coupons, at):
    periods = [r for r in coupons if r.get("startdate") and r.get("coupondate")
               and day(r["startdate"]) <= at < day(r["coupondate"])]
    return periods[0] if len(periods) == 1 else None


def accrual(coupons, at):
    row = coupon_period(coupons, at)
    value = payment_value(row) if row else None
    if value is None:
        return None
    start, end = day(row["startdate"]), day(row["coupondate"])
    return value * Decimal((at - start).days) / (end - start).days


def calendar_accrual(market, at):
    """Per-bond RUB accrual on a calendar date, independent of T+ settlement."""
    maturity = Market.maturity_value(market)
    if maturity and maturity != '0000-00-00' and at >= day(maturity):
        return Decimal(0)
    if market.get('schedule_stale'):
        return None
    # A coupon boundary starts at zero even if the next coupon is unknown.
    if any(row.get('startdate') == at.isoformat() for row in market['coupons']):
        return Decimal(0)
    value = accrual(market['coupons'], at)
    return value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP) if value is not None else None



def forecast(bond, market, asof, target):
    # Compatibility for callers supplying a single already-loaded quote without its ISIN.
    snapshot = Market(None, securities={None: market})
    return snapshot.forecast(None, dec(bond["quantity"]), asof, target)

def ledger_fingerprint(state):
    return Market.for_portfolio(state).ledger_fingerprint()


def ledger_totals(state, through):
    return Market.for_portfolio(state).ledger_totals(through)


def reconstruct_month(state, markets, histories, month_start, today):
    """End-of-session estimates, never fabricated intraday observations."""
    last = min(today - timedelta(days=1), state['asof'], (month_start + timedelta(days=32)).replace(day=1) - timedelta(days=1))
    payments, unmatched = cash_by_bond(state, markets)
    market = Market.for_portfolio(state)
    fingerprint = market.ledger_fingerprint()
    rows = []
    on = month_start
    while on <= last:
        errors, positions = [], {}
        if on < day(state['start']):
            errors.append('Дата раньше начала загруженной истории')
        price, nkd = Decimal(0), Decimal(0)
        for isin, bond in state['bonds'].items():
            if not bond.get('history_complete'):
                errors.append(isin + ': неполная история количества')
                continue
            qty = dec(bond['opening']) + sum((dec(t['quantity']) for t in bond['trades'].values() if day(t['settled']) <= on), Decimal(0))
            m = markets[isin]
            if bond['expected_quantity'] != dec(bond['quantity']) and not results(bond, m, payments[isin])['complete']:
                errors.append(isin + ': остаток не сверяется с отчётом')
                continue
            maturity = Market.maturity_value(m)
            if maturity and maturity != '0000-00-00' and day(maturity) <= on and qty:
                if dec(bond['quantity']) == 0 and results(bond, m, payments[isin])['complete']:
                    qty = Decimal(0)
                else:
                    errors.append(isin + ': погашение не сверено')
                    continue
            if qty < 0:
                errors.append(isin + ': отрицательный остаток')
                continue
            if qty == 0:
                continue
            board = m['security'].get('BOARDID')
            candidates = [r for r in histories.get(isin, []) if r.get('TRADEDATE') and day(r['TRADEDATE']) <= on
                          and ((r.get('BOARDID') == board) if board else str(r.get('BOARDID', '')).startswith('TQ'))
                          and r.get('CLOSE') is not None and r.get('FACEVALUE') is not None
                          and r.get('FACEUNIT') in ('RUB', 'SUR')]
            if not candidates:
                errors.append(isin + ': нет архивной цены/номинала')
                continue
            quote = max(candidates, key=lambda r: (r['TRADEDATE'], r.get('TRADINGSESSION') == 3, r.get('NUMTRADES') or 0))
            clean = qty * dec(quote['CLOSE']) / 100 * dec(quote['FACEVALUE'])
            calendar_nkd = calendar_accrual(m, on)
            if calendar_nkd is None:
                errors.append(isin + ': нет купонного графика для календарного НКД')
                continue
            accrued = qty * calendar_nkd
            price += clean; nkd += accrued
            positions[isin] = {'quantity': str(qty), 'price': str(clean), 'nkd': str(accrued),
                               'quote_day': quote['TRADEDATE'], 'board': quote['BOARDID'], 'facevalue': str(quote['FACEVALUE'])}
        if unmatched:
            errors.append('Есть несопоставленные выплаты')
        data = {'source': 'moex_history_close', 'nkd_basis': 'calendar_v1', 'day': on.isoformat(), 'ledger': fingerprint, 'asof': str(state['asof']),
                'observed_at': on.isoformat() + 'T23:59:59+03:00', 'positions': positions,
                'complete': not errors, 'errors': errors, 'value': str(price + nkd) if not errors else None,
                'price': str(price) if not errors else None, 'nkd': str(nkd) if not errors else None,
                'pending': [], 'quote_at': sorted({p['quote_day'] for p in positions.values()}),
                'total': None, **market.ledger_totals(on)}
        data['carried_quotes'] = any(p['quote_day'] != on.isoformat() for p in positions.values())
        rows.append(data)
        on += timedelta(days=1)
    return rows


def daily_accrual(market, on):
    """RUB earned from the start of on to the start of the following day."""
    if market.get("schedule_stale"):
        return None
    row = coupon_period(market["coupons"], on)
    value = payment_value(row) if row else None
    if value is None:
        return None
    start, end = day(row["startdate"]), day(row["coupondate"])
    elapsed = (on - start).days
    length = (end - start).days
    before, after = (
        (value * days / length).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        for days in (elapsed, elapsed + 1)
    )
    return after - before


def daily_price_change(market, api, isin, on, quantity):
    """Compare two completed dates on the same MOEX board and nominal basis."""
    try:
        rows = api.history(isin, on - timedelta(days=14), on)
    except (ValueError, OSError):
        return None, None, None
    board = market["security"].get("BOARDID")
    if not board:
        boards = {r["BOARDID"] for r in rows if str(r.get("BOARDID", "")).startswith("TQ")}
        board = next(iter(boards)) if len(boards) == 1 else None
    candidates = sorted(
        (r for r in rows if board and r.get("BOARDID") == board
         and r.get("TRADEDATE") and day(r["TRADEDATE"]) <= on
         and r.get("CLOSE") and r.get("FACEVALUE") and r.get("FACEUNIT") in ("RUB", "SUR")
         and r.get("NUMTRADES") != 0),
        key=lambda r: (r["TRADEDATE"], r.get("TRADINGSESSION") == 3, r.get("NUMTRADES") or 0),
        reverse=True,
    )
    current = next(iter(candidates), None)
    previous = next((r for r in candidates if day(r["TRADEDATE"]) < on), None)
    if current is None or previous is None:
        return None, None, None
    points = dec(current["CLOSE"]) - dec(previous["CLOSE"])
    impact = points * dec(current["FACEVALUE"]) * quantity / 100
    quote_days = day(previous["TRADEDATE"]), day(current["TRADEDATE"])
    return points, impact, quote_days


def daily_portfolio_text(state, api, observed_at):
    at = datetime.fromisoformat(observed_at)
    if at.tzinfo is not None:
        at = at.astimezone(ZoneInfo("Europe/Moscow"))
    on = at.date() - timedelta(days=1)
    quantities = {isin: dec(bond["quantity"]) for isin, bond in state["bonds"].items()}
    pending = [trade for trade in state.get("pending_trades", []) if day(trade["settled"]) <= on]
    for trade in pending:
        quantities[trade["isin"]] += dec(trade["quantity"])
    held = {isin: qty for isin, qty in quantities.items() if qty > 0}
    markets = api.all(list(held))
    lines = [f"Облигации за {on:%d.%m.%Y}"]
    positions = f"Позиции по отчёту на {state['asof']:%d.%m.%Y}"
    if pending:
        positions += " с учётом плановых расчётов"
    if not held:
        return "\n".join([*lines, "Открытых позиций нет.", positions + "."])

    def value_position(isin):
        m = markets[isin]
        qty = held[isin]
        maturity = Market.maturity_value(m)
        if maturity and maturity != "0000-00-00" and day(maturity) <= on:
            return None
        points, impact, quote_days = daily_price_change(m, api, isin, on, qty)
        accrued = daily_accrual(m, on)
        return qty, points, impact, quote_days, accrued * qty if accrued is not None else None

    with ThreadPoolExecutor(max_workers=4) as pool:
        values = list(pool.map(value_position, held))

    def signed(value):
        if value is None:
            return "нет данных"
        return ("+" if value > 0 else "") + rub(value)

    def total(amounts):
        known = [amount for amount in amounts if amount is not None]
        if len(known) == len(amounts):
            return signed(sum(known, Decimal(0)))
        if known:
            return f"{signed(sum(known, Decimal(0)))} по {len(known)} из {len(amounts)} выпусков"
        return "нет данных"

    details, matured, prices, accruals = [], [], [], []
    for isin, value in zip(held, values):
        name = state["bonds"][isin]["name"]
        if value is None:
            matured.append(name)
            continue
        qty, points, impact, quote_days, accrued = value
        prices.append(impact)
        accruals.append(accrued)
        price_text = "цена: нет данных"
        if points is not None:
            price_text = f"{points:+.2f} п.п. ({signed(impact)})" if points else f"0 п.п. ({signed(impact)})"
            if quote_days != (on - timedelta(days=1), on):
                price_text += (f" · котировка {quote_days[1]:%d.%m}" if quote_days[0] == quote_days[1]
                               else f" · {quote_days[0]:%d.%m} → {quote_days[1]:%d.%m}")
        details.append(f"• {name} × {qty.normalize():f} · {price_text} · НКД {signed(accrued)}")

    lines += [f"Начислено НКД за день: {total(accruals)}",
              f"Изменение чистых цен: {total(prices)}", "", *details]
    if matured:
        lines.append("Погашение по графику: " + ", ".join(matured) + ".")
    lines += ["", positions + ". Цены закрытия MOEX, НКД по купонному графику."]
    return "\n".join(lines)


def coupon_income_per_day(state, markets, observed_at):
    """Known current coupon / actual calendar period; not cash paid each day."""
    on = day(observed_at[:10])
    entries = []
    for isin, bond in state['bonds'].items():
        qty = dec(bond['quantity'])
        if qty <= 0:
            continue
        m = markets[isin]
        entry = {'isin': isin, 'name': bond['name'], 'quantity': str(qty), 'per_bond': None, 'per_day': None}
        buys = [t for t in bond['trades'].values() if dec(t['quantity']) > 0]
        entry['first_purchase'] = min((t['settled'] for t in buys), default=None)
        entry['paid_nkd'] = str(sum((dec(t['nkd']) for t in buys), Decimal(0)))
        maturity = Market.maturity_value(m)
        if maturity and maturity != '0000-00-00' and on >= day(maturity):
            entry.update(per_bond='0', per_day='0', reason='Срок обращения завершён')
        elif m.get('schedule_stale'):
            entry['reason'] = 'Не удалось обновить купонный график'
        else:
            row = coupon_period(m['coupons'], on)
            value = payment_value(row) if row else None
            if row is None or value is None:
                entry['reason'] = 'Неизвестен купон или текущий купонный период'
            else:
                days = (day(row['coupondate']) - day(row['startdate'])).days
                rate = value / Decimal(days)
                entry.update(per_bond=str(rate), per_day=str(rate * qty), coupon=str(value),
                             days=days, period_start=row['startdate'], period_end=row['coupondate'])
        entries.append(entry)
    known = sum((dec(e['per_day']) for e in entries if e['per_day'] is not None), Decimal(0))
    complete = all(e['per_day'] is not None for e in entries)
    return {'observed_at': observed_at, 'asof': str(state['asof']), 'entries': entries,
            'total': str(known) if complete else None, 'known_total': str(known), 'complete': complete}


def hourly_income(connection, chat_id, state, markets, observed_at):
    hour = observed_at[:13]
    fingerprint = Market.for_portfolio(state).ledger_fingerprint()
    cached = connection.execute('SELECT hour,ledger,data FROM investment_income_hourly WHERE chat_id=?', (chat_id,)).fetchone()
    if cached and cached[0] == hour and cached[1] == fingerprint:
        return json.loads(cached[2])
    data = coupon_income_per_day(state, markets, observed_at)
    connection.execute('''INSERT INTO investment_income_hourly VALUES (?,?,?,?) ON CONFLICT(chat_id)
        DO UPDATE SET hour=excluded.hour,ledger=excluded.ledger,data=excluded.data''',
        (chat_id, hour, fingerprint, json.dumps(data, ensure_ascii=False)))
    return data


def daily_income_text(data, argument=''):
    entries = data['entries']
    if argument:
        entries = [e for e in entries if argument.casefold() in e['name'].casefold() or argument.upper() == e['isin']]
        if not entries:
            return 'Не нашёл выпуск. Список: /daily_income'
    total = sum((dec(e['per_day']) for e in entries), Decimal(0)) if all(e['per_day'] is not None for e in entries) else None
    lines = [f"Купонный доход: {rub(total)} / день", '']
    for e in entries:
        if e['per_day'] is None:
            lines.append(f"• {e['name']}: нет данных — {e['reason']}")
        else:
            lines.append(f"• {e['name']}: ≈{rub(e['per_bond'])}/шт. × {dec(e['quantity']):g} = ≈{rub(e['per_day'])}/день")
        if argument and e.get('coupon'):
            lines.append(f"Купон {rub(e['coupon'])} / {e['days']} дней. Первая покупка: {day(e['first_purchase']):%d.%m.%Y}." if e['first_purchase'] else f"Купон {rub(e['coupon'])} / {e['days']} дней.")
            lines.append(f"Уплачено НКД при покупках: {rub(e['paid_nkd'])} — не твой заработок.")
    if total is None:
        lines.append('По известным выпускам: ' + rub(sum((dec(e['per_day']) for e in entries if e['per_day'] is not None), Decimal(0))) + '/день; это не весь портфель.')
    at = datetime.fromisoformat(data['observed_at'])
    lines.extend(['', f"Расчёт полного дня, до комиссий и налогов. Обновлено {at:%d.%m %H:%M}; количество бумаг по отчёту на {day(data['asof']):%d.%m}.",
                  'Деньги поступают в даты купонов, а не каждый день.'])
    return '\n'.join(lines)


class PortfolioReportData(NamedTuple):
    state: dict
    markets: dict
    cash: dict
    unmatched: list


def pnl_text(data):
    """Same cash-flow PNL as /profit, with a compact and explicit coverage scope."""
    calculated, missing = [], []
    for isin, bond in data.state["bonds"].items():
        result = results(bond, data.markets[isin], data.cash[isin])
        if result["total"] is None:
            missing.append(bond["name"])
        else:
            calculated.append(result)
    complete = not missing and not data.unmatched
    total = sum((r["total"] for r in calculated), Decimal(0)) if calculated else None
    lines = [f"Твой результат: {rub(total) if complete else 'пока не могу посчитать всё'}"]
    if not complete:
        lines.append(f"По {len(calculated)} из {len(data.state['bonds'])} облигаций: {rub(total)}")
    if calculated:
        coupons = sum((r["coupons"] for r in calculated), Decimal(0))
        realized = sum((r["realized"] for r in calculated), Decimal(0)) if all(r["realized"] is not None for r in calculated) else None
        unrealized = sum((r["unrealized"] for r in calculated), Decimal(0)) if all(r["unrealized"] is not None for r in calculated) else None
        fees = sum((r["fees"] for r in calculated), Decimal(0))
        if not complete:
            lines.append("Из чего состоит эта сумма:")
        price = sum((r['price_result'] for r in calculated), Decimal(0))
        accrued = sum((r['accrued_result'] for r in calculated), Decimal(0))
        lines.extend([f"Изменение цены бумаг: {rub(price)}", f"Получено купонов: {rub(coupons)}",
                      f"Накопленные проценты (с учётом покупки и продажи): {rub(accrued)}",
                      f"Потеряно на комиссиях: {rub(fees)}"])
        lines.append('Итог = изменение цены + купоны + накопленные проценты − комиссии.')
    if missing:
        lines.append("Не хватает истории или цены: " + ", ".join(missing))
    if data.unmatched:
        lines.append(f"Не сопоставлено выплат: {len(data.unmatched)}. Полный PNL недоступен.")
    quote_dates = sorted({m["quote_at"] for isin, m in data.markets.items() if m["quote_at"] and dec(data.state["bonds"][isin]["quantity"]) > 0})
    if quote_dates:
        lines.append("Котировки: " + (quote_dates[0] if len(quote_dates) == 1 else f"{quote_dates[0]} — {quote_dates[-1]}"))
    if any(m["stale"] for m in data.markets.values()):
        lines.append("MOEX не обновился: часть данных сохранённая.")
    lines.append(f"Сделки и купоны по отчёту на {data.state['asof']:%d.%m.%Y}. Без налогов.")
    lines.append("Накопленные проценты учтены. Цена продажи может отличаться.")
    return "\n".join(lines)


def simple_report(data, command, target, today, market):
    """One main answer, with per-bond detail kept behind a button."""
    if command == "/portfolio":
        values = [results(b, data.markets[i], data.cash[i])["value"] for i, b in data.state["bonds"].items()]
        total = sum(values, Decimal(0)) if all(v is not None for v in values) else None
        lines = [f"Твои облигации сейчас: {rub(total)}", ""]
        lines.extend(f"• {b['name']} — {dec(b['quantity']):g} шт., {rub(v)}" for b, v in zip(data.state["bonds"].values(), values))
        keyboard = {"inline_keyboard": [[{"text": b["name"], "callback_data": "investbond:" + i}] for i, b in data.state["bonds"].items()]}
    else:
        forecasts, gains, entries, issues = [], [], [], []
        for isin, bond in data.state["bonds"].items():
            if dec(bond["quantity"]) == 0:
                continue
            m = data.markets[isin]
            maturity = Market.maturity_value(m)
            end = day(maturity) if command == "/maturity" and maturity and maturity != "0000-00-00" else target
            f = market.forecast(isin, dec(bond["quantity"]), data.state["asof"], end)
            forecasts.append(f)
            r = results(bond, m, data.cash[isin])
            gains.append(r["net_trades"] + r["coupons"] + r["principal"] + f["coupons"] + f["principal"] if r["complete"] and not f["unknown"] and f["maturity"] else None)
            if f["unknown"]:
                issues.append(bond["name"])
            entries.extend((e["day"], bond["name"], e["kind"], e["amount"]) for e in f["entries"] if e["day"] > today)
        coupons = sum((f["coupons"] for f in forecasts), Decimal(0))
        principal = sum((f["principal"] for f in forecasts), Decimal(0))
        if command == "/payments":
            lines = ["Ближайшие выплаты (90 дней)", ""]
            lines.extend(f"• {when:%d.%m}: {rub(value)} — {name}{' (возврат вложенных денег)' if kind == PaymentKind.PRINCIPAL else ''}" for when, name, kind, value in sorted(entries))
            if not entries:
                lines.append("Известных выплат пока нет.")
        elif command == "/forecast":
            earned = sum((f["earned"] for f in forecasts), Decimal(0)) if all(f["earned"] is not None for f in forecasts) else None
            lines = [f"До {target:%d.%m.%Y} получишь по известному графику: {rub(coupons + principal)}", "",
                     f"Купоны: {rub(coupons)}", f"Возврат вложенных денег: {rub(principal)}",
                     f"Купонный доход за этот период: {rub(earned)}",
                     "Будущую цену облигаций не угадываем."]
        else:
            complete = all(v is not None for v in gains) and not data.unmatched
            known = [v for v in gains if v is not None]
            total = sum(known, Decimal(0)) if known else None
            lines = [f"До погашения заработаешь: {rub(total) if complete else 'полная сумма пока неизвестна'}", "",
                     f"Ещё получишь купонов по известному графику: {rub(coupons)}",
                     f"Вернётся вложенных денег: {rub(principal)}"]
            if not complete:
                lines.append(f"Прибыль по {len(known)} из {len(gains)} выпусков с полными данными: {rub(total)}")
        if issues:
            lines.append("\nНе все будущие выплаты известны или есть оферта: " + ", ".join(issues))
        if command in ("/forecast", "/maturity"):
            lines.append(f"Считаем выплаты после отчёта от {data.state['asof']:%d.%m.%Y}; прошедшие даты ещё не подтверждены отчётом.")
        keyboard = {"inline_keyboard": [[{"text": "Подробнее по каждой облигации", "callback_data": f"investdetail:{command[1:]}:{target.isoformat()}"}]]} if command != "/payments" else MENU
    if any(m["stale"] or m["schedule_stale"] for m in data.markets.values()):
        lines.append("MOEX не обновился: показываю сохранённые данные.")
    if data.unmatched:
        lines.append("Не все прошлые выплаты сопоставлены с облигациями. Подробнее: /profit.")
    lines.append(f"Отчёт на {data.state['asof']:%d.%m.%Y}. Без налогов; выплаты по графику не гарантированы.")
    return "\n".join(lines), keyboard


def report_text(connection, chat_id, command, argument, today, market, detailed=False, observed_at=None):
    state = portfolio(connection, chat_id)
    if not state:
        return HELP, None
    if command == "/forecast":
        target = day(argument)
        if target <= state["asof"]:
            raise ValueError("Дата прогноза должна быть позже конца последнего отчёта.")
    else:
        target = today + timedelta(days=90)
    bonds = state["bonds"]
    if command == "/bond":
        matches = [i for i, b in bonds.items() if argument.casefold() in b["name"].casefold() or argument.upper() == i]
        if not argument or not matches:
            return "Напиши /bond название или ISIN. Выпуски: /portfolio", None
        if len(matches) > 1:
            return "Выбери выпуск:", {"inline_keyboard": [[{"text": bonds[i]["name"], "callback_data": "investbond:" + i}] for i in matches]}
        bonds = {matches[0]: bonds[matches[0]]}
    timestamp = observed_at or today.isoformat() + 'T10:00:00'
    if command == '/portfolio_day':
        return daily_portfolio_text(state, market, timestamp), MENU
    markets = market.all(list(state["bonds"]))
    if command == '/daily_income':
        return daily_income_text(hourly_income(connection, chat_id, state, markets, timestamp), argument), MENU
    cash, unmatched = cash_by_bond(state, markets)
    data = PortfolioReportData(state, markets, cash, unmatched)
    forecast_market = market if isinstance(market, Market) else Market(None, securities=markets)
    if command == "/pnl" or (command == "/profit" and not detailed):
        return pnl_text(data), {"inline_keyboard": [[{"text": "Подробнее по каждой облигации", "callback_data": "investdetail:profit:"}]]}
    if not detailed and command in ("/portfolio", "/forecast", "/maturity", "/payments"):
        return simple_report(data, command, target, today, forecast_market)
    lines = [f"Облигации · отчёт по {state['asof']:%d.%m.%Y}"]
    if state["asof"] < today:
        lines.append("Сделки и поступления после этой даты не подтверждены. Обнови XLSX после новых операций.")
    summary, forecasts, maturity_results, calendar_entries = [], [], [], []
    warnings = list(state["warnings"])
    for isin, bond in bonds.items():
        m = markets[isin]
        r = results(bond, m, cash[isin])
        summary.append(r)
        quantity = dec(bond["quantity"])
        if command in ("/portfolio", "/profit", "/bond"):
            lines.append(f"\n{bond['name']} · {quantity:g} шт.\nISIN: {isin}")
            if command in ("/portfolio", "/bond"):
                lines.append(f"Стоимость покупки оставшихся: {rub(r['cost'])}\nТекущая стоимость с НКД: {rub(r['value'])}")
            if command in ("/profit", "/bond"):
                lines.append(f"Изменение цены: {rub(r['price_result'])}\nКупоны: {rub(r['coupons'])}\nНакопленные проценты: {rub(r['accrued_result'])}\nКомиссии: {rub(r['fees'])}")
                lines.append(f"Купоны получены: {rub(r['coupons'])}\nРеализованный результат сделок: {rub(r['realized'])}\nИзменение стоимости с НКД: {rub(r['unrealized'])}\nОбщий результат: {rub(r['total'])}")
            lines.append(f"Котировка: {m['quote_at'] or 'недоступна'}" + (" (сохранённая, обновить не удалось)" if m["stale"] else ""))
            if m["security"].get("SETTLEDATE"):
                lines.append(f"НКД по данным MOEX на расчёты {m['security']['SETTLEDATE']}")
            if not r["complete"]:
                lines.append("Неполная история/корпоративные операции: прибыль и себестоимость не рассчитаны.")
        if command == "/bond":
            lines.append(f"Комиссии сделок: {rub(r['fees'])}")
            for t in sorted(bond["trades"].values(), key=lambda t: t["date"])[-12:]:
                lines.append(f"• {day(t['date']):%d.%m.%Y}: {'покупка' if dec(t['quantity']) > 0 else 'продажа'} {abs(dec(t['quantity'])):g} шт., {rub(t['amount'])} (НКД {rub(t['nkd'])}), комиссия {rub(t['fee'])}")
        if command in ("/forecast", "/maturity", "/payments", "/bond") and quantity:
            maturity_value = Market.maturity_value(m)
            bond_target = day(maturity_value) if command == "/maturity" and maturity_value and maturity_value != "0000-00-00" else target
            f = forecast_market.forecast(isin, quantity, state["asof"], bond_target)
            forecasts.append(f)
            if command in ("/forecast", "/maturity"):
                lines.append(f"\n{bond['name']} · до {bond_target:%d.%m.%Y}")
                label = "Известные выплаты" if f["unknown"] else "Ожидаемые выплаты"
                lines.append(f"{label}: купоны {rub(f['coupons'])}, возврат номинала {rub(f['principal'])}\nВсего на счёт: {rub(f['coupons'] + f['principal'])}\nКупонный доход за период с учётом НКД: {rub(f['earned'])}")
                if command == "/maturity":
                    total = r["net_trades"] + r["coupons"] + r["principal"] + f["coupons"] + f["principal"] if r["complete"] and not f["unknown"] and f["maturity"] else None
                    maturity_results.append(total)
                    lines.append(f"Итоговая прибыль с покупки до погашения: {rub(total)}")
                    if not r["complete"]:
                        warnings.append(f"{bond['name']}: неполная история покупки, итоговая прибыль недоступна")
            if command in ("/payments", "/bond"):
                for e in f["entries"]:
                    if e["day"] > today or command == "/bond":
                        calendar_entries.append((e["day"], f"• {e['day']:%d.%m.%Y} · {bond['name']} · {'купон' if e['kind'] == PaymentKind.COUPON else 'возврат номинала'}: {rub(e['amount'])}"))
            warnings.extend(f"{bond['name']}: {w}" for w in f["unknown"])
    if command in ("/portfolio", "/profit"):
        key = "value" if command == "/portfolio" else "total"
        known_values = [r[key] for r in summary if r[key] is not None]
        known = sum(known_values, Decimal(0)) if known_values else None
        label = "Всего" if all(r[key] is not None for r in summary) and not unmatched else "По выпускам с полными данными (не весь портфель)"
        lines.append(f"\n{label}: {rub(known)}")
        if command == "/profit":
            lines.append(f"Всего получено купонов в отчётах: {rub(sum((dec(c['amount']) for c in state['cash'].values() if c['kind'] == PaymentKind.COUPON), Decimal(0)))}")
    if calendar_entries:
        lines.append("\nКалендарь выплат:")
        lines.extend(text for _, text in sorted(calendar_entries))
    elif command == "/payments":
        lines.append("В ближайшие 90 дней известных выплат не найдено.")
    if command in ("/forecast", "/maturity"):
        future_coupons = sum((f["coupons"] for f in forecasts), Decimal(0))
        future_principal = sum((f["principal"] for f in forecasts), Decimal(0))
        lines.append(f"\nВсего известных выплат: {rub(future_coupons + future_principal)}\nКупоны: {rub(future_coupons)}\nВозврат вложенных денег: {rub(future_principal)}")
        if command == "/forecast":
            earned = sum((f["earned"] for f in forecasts), Decimal(0)) if all(f["earned"] is not None for f in forecasts) else None
            lines.append(f"Всего купонного дохода за период с учётом НКД: {rub(earned)}")
        if command == "/maturity":
            label = "Итоговая прибыль всего" if all(v is not None for v in maturity_results) and not unmatched else "Итоговая прибыль только выпусков с полными данными"
            known_results = [v for v in maturity_results if v is not None]
            lines.append(f"{label}: {rub(sum(known_results, Decimal(0)) if known_results else None)}")
        lines.append(f"\nВыплаты после отчёта {state['asof']:%d.%m.%Y}. Прошедшие даты — ожидаемые, не подтверждённые поступления.")
    if unmatched:
        warnings.append(f"Не сопоставлено выплат: {len(unmatched)} на {rub(sum((dec(c['amount']) for c in unmatched), Decimal(0)))}. Итоговая прибыль может быть неполной.")
    if warnings:
        lines.append("\nПредупреждения:\n" + "\n".join(dict.fromkeys(warnings)))
    lines.append("\nБез налогов. Купоны и погашения — по графику, не гарантия выплаты. Без новых сделок и реинвестирования. Будущая цена продажи не прогнозируется. Источник: MOEX ISS.")
    return "\n".join(lines), None
