"""Copy monthly WB operation amounts into the existing financial model."""
import json
import logging
import math
import re
import sys
from datetime import date, timedelta
from pathlib import Path

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials

ROOT = Path(__file__).resolve().parent
OPERATIONS = (
    ("Выручка", 3, 6),
    ("Итого к оплате", 17, 7),
    ("Перечисления по кредиту", 19, 8),
    ("Комиссия минус эквайринг", 8, 19),
    ("Эквайринг", 6, 20),
    ("Логистика за возврат брака", 11, 21),
    ("Удержания (Реклама, Сервисы, Кредиты)", 13, 22),
    ("Штрафы", 15, 23),
)
API = "https://sheets.googleapis.com/v4/spreadsheets/"


def read(session, spec, region):
    title = spec["title"]
    response = session.get(API + spec["book"], params={
        "ranges": f"'{title}'!{region}",
        "fields": "sheets(properties(sheetId,title),data(rowData(values(userEnteredValue,effectiveValue))))",
    }, timeout=60)
    response.raise_for_status()
    sheet, = response.json()["sheets"]
    if sheet["properties"] != {"sheetId": spec["gid"], "title": title}:
        raise ValueError("Sheet identity mismatch")
    return [row.get("values", []) for row in sheet["data"][0]["rowData"]]


def cell(rows, row, col):
    return rows[row - 1][col] if row <= len(rows) and col < len(rows[row - 1]) else {}


def month_key(value):
    if "numberValue" in value:
        dt = date(1899, 12, 30) + timedelta(days=value["numberValue"])
        return dt.year, dt.month
    s = value.get("stringValue", "").strip()
    if re.fullmatch(r"(0?[1-9]|1[0-2])-\d{4}", s):
        m, y = s.split("-")
        return int(y), int(m)
    if re.fullmatch(r"\d{4}-(0?[1-9]|1[0-2])", s):
        y, m = s.split("-")
        return int(y), int(m)


def months(rows, row, columns):
    result = {}
    for col in columns:
        key = month_key(cell(rows, row, col).get("effectiveValue", {}))
        if key is None:
            continue
        if key in result:
            raise ValueError("Ambiguous month header")
        result[key] = col
    return result


def plan(source, target):
    source_months = months(source, 2, range(2, len(source[1])))
    target_months = months(target, 4, range(2, len(target[3])))
    common = source_months.keys() & target_months.keys()
    if not common:
        raise ValueError("No matching months")
    expected, changes = {}, []
    skipped = 0
    for label, src, dst in OPERATIONS:
        for rows, row in ((source, src), (target, dst)):
            if cell(rows, row, 0).get("effectiveValue", {}).get("stringValue", "").strip() != label:
                raise ValueError(f"Operation label mismatch in row {row}")
        for key in sorted(common):
            col = target_months[key]
            amount = cell(source, src, source_months[key]).get("effectiveValue", {}).get("numberValue")
            entered = cell(target, dst, col).get("userEnteredValue", {})
            if amount is None or not math.isfinite(amount) or (entered and "numberValue" not in entered):
                logging.warning("Skipped month %s row %d", key, dst)
                skipped += 1
                continue
            expected[dst, col] = amount
            if entered.get("numberValue") != amount:
                changes.append((dst, col, amount))
    if not expected:
        raise ValueError("No numeric cells to verify")
    return expected, changes, skipped


def run():
    settings = json.loads((ROOT / "model.local.json").read_text(encoding="utf-8-sig"))
    creds = Credentials.from_authorized_user_file(str(Path(settings["oauth_file"]).expanduser()))
    with AuthorizedSession(creds) as session:
        src, dst = settings["source"], settings["target"]
        source = read(session, src, "1:19")
        target = read(session, dst, "A1:N23")
        expected, changes, skipped = plan(source, target)
        if changes:
            requests = [{"updateCells": {
                "start": {"sheetId": dst["gid"], "rowIndex": row-1, "columnIndex": col},
                "rows": [{"values": [{"userEnteredValue": {"numberValue": amount}}]}],
                "fields": "userEnteredValue",
            }} for row, col, amount in changes]
            response = session.post(API + dst["book"] + ":batchUpdate", json={"requests": requests}, timeout=60)
            response.raise_for_status()
        back = read(session, dst, "A1:N23")
        for (row, col), amount in expected.items():
            if cell(back, row, col).get("userEnteredValue", {}).get("numberValue") != amount:
                raise ValueError(f"Verification failed at row {row}, column {col+1}")
        logging.info("Verified=%d updated=%d skipped=%d", len(expected), len(changes), skipped)


if __name__ == "__main__":
    (ROOT / "runs").mkdir(exist_ok=True)
    logging.basicConfig(filename=ROOT / "runs" / "sync.log", encoding="utf-8",
                        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        logging.info("Starting")
        run()
    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        logging.error("Failed: %s HTTP=%s", type(exc).__name__, status)
        sys.exit(1)
