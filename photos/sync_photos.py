"""Refresh WB card photos in Google Sheets directly from PostgreSQL."""
import argparse
import json
import logging
import os
import re
import sys
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials


ROOT = Path(__file__).resolve().parent
HEADER = ["nmID", "subjectName", "vendorCode", "photos", "wild", "account"]
API = "https://sheets.googleapis.com/v4/spreadsheets/"
NUMERIC_CODE = re.compile(r"0|[1-9][0-9]{0,14}")
SQL = """
    SELECT a.nm_id, d.subject_name, a.vendor_code, d.photo_link,
           a.local_vendor_code, a.account
      FROM public.article AS a
      LEFT JOIN public.card_data AS d ON d.article_id = a.nm_id
     ORDER BY EXISTS (
         SELECT 1 FROM public.card_status AS s
          WHERE s.nm_id = a.nm_id AND s.account = a.account
            AND s.status IN ('deleted', 'trashed')
     ), a.account, a.nm_id
"""


def read_cards():
    with psycopg.connect(connect_timeout=15, autocommit=True,
                         options="-c default_transaction_read_only=on -c statement_timeout=60000") as db:
        return db.execute(SQL).fetchall()


def sheet_code(code):
    if code and NUMERIC_CODE.fullmatch(code):
        return int(code)
    return code or ""


def export_rows(cards, previous, accounts):
    # The legacy account list is a completeness check, never a filter.
    positions = {(row[5], row[0]): index for index, row in enumerate(previous) if row[0]}
    required = set(accounts) | {row[5] for row in previous if row[5]}
    seen = set()
    rows = []
    for nm_id, subject, vendor, photo, wild, account in cards:
        account = account or ""
        key = (account, nm_id)
        if key in seen:
            raise ValueError("Duplicate nmID within one account")
        seen.add(key)
        url = photo.strip() if photo else ""
        rows.append([nm_id, subject or "", sheet_code(vendor),
                     url if url.startswith("https://") else "None", sheet_code(wild), account])
    if not rows or required - {row[5] for row in rows}:
        raise ValueError("The source returned no cards for a required account")

    # Preserve the order of existing cards and append new ones in SQL order.
    rows.sort(key=lambda row: positions.get((row[5], row[0]), len(previous)))
    # IMAGE(XLOOKUP(...)) sees only the first match. Swap whole cards for
    # the same WILD only when the first one has no link.
    first = {}
    for index, row in enumerate(rows):
        if row[4] == "":
            continue
        wild = str(row[4]).casefold()
        start = first.setdefault(wild, index)
        if rows[start][3] == "None" and row[3] != "None":
            rows[start], rows[index] = row, rows[start]
    return rows


def check_sheet(session, book, sheet_id, title):
    response = session.get(book, params={
        "fields": "sheets(properties(sheetId,title,gridProperties(rowCount,columnCount)))",
    }, timeout=45)
    response.raise_for_status()
    for sheet in response.json()["sheets"]:
        properties = sheet["properties"]
        if properties["sheetId"] == sheet_id and properties["title"] == title:
            grid = properties["gridProperties"]
            if grid["columnCount"] != 7:
                raise ValueError("Unexpected sheet width")
            return grid["rowCount"]
    raise ValueError("Sheet identity mismatch")


def read_sheet(session, book, sheet_range):
    response = session.get(book + "/values/" + sheet_range, params={
        "valueRenderOption": "UNFORMATTED_VALUE",
    }, timeout=90)
    response.raise_for_status()
    values = response.json().get("values", [])
    if not values or values[0] != HEADER or any(len(row) > len(HEADER) for row in values):
        raise ValueError("Unexpected photo headers or nonempty column G")
    return [row + [""] * (len(HEADER) - len(row)) for row in values[1:]]


def refresh(settings_path, preview):
    config = json.loads(settings_path.read_text(encoding="utf-8-sig"))
    env_file = settings_path.parent / config.get("credentials_env", "../../wb-declarations/.env")
    load_dotenv(env_file, override=False, interpolate=False)
    key_file = env_file.parent / Path(os.environ["GOOGLE_APPLICATION_CREDENTIALS"]).expanduser()
    credentials = Credentials.from_service_account_file(
        str(key_file), scopes=["https://www.googleapis.com/auth/spreadsheets"])
    accounts = config.get("accounts", [])
    target = config["target"]
    book = API + target["book"]
    title = "'" + target["title"].replace("'", "''") + "'!"

    with AuthorizedSession(credentials) as session:
        capacity = check_sheet(session, book, target["gid"], target["title"])
        full_range = f"{title}A1:G{capacity}"
        previous = read_sheet(session, book, full_range)
        rows = export_rows(read_cards(), previous, accounts)
        last_row = max(len(rows), len(previous)) + 1
        logging.info("source=PostgreSQL accounts=%d previous=%d rows=%d photos=%d extra_rows=%d",
                     len({row[5] for row in rows}), len(previous), len(rows),
                     sum(row[3] != "None" for row in rows), max(0, last_row - capacity))
        if preview:
            return
        if last_row > capacity:
            response = session.post(book + ":batchUpdate", json={"requests": [
                {"appendDimension": {"sheetId": target["gid"], "dimension": "ROWS",
                                     "length": last_row - capacity}}
            ]}, timeout=90)
            response.raise_for_status()
            full_range = f"{title}A1:G{last_row}"
        if rows != previous:
            # Use one RAW value update. Empty strings clear any old trailing cells.
            blanks = [[""] * len(HEADER)] * (len(previous) - len(rows))
            response = session.put(f"{book}/values/{title}A2:F{last_row}",
                                   params={"valueInputOption": "RAW"},
                                   json={"values": rows + blanks}, timeout=120)
            response.raise_for_status()
        if read_sheet(session, book, full_range) != rows:
            raise ValueError("Photo verification failed")
        logging.info("verified=%d changed=%s", len(rows), rows != previous)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=ROOT / "photos.local.json")
    parser.add_argument("--preview", action="store_true")
    args = parser.parse_args()
    (ROOT / "runs").mkdir(exist_ok=True)
    logging.basicConfig(filename=ROOT / "runs" / "sync.log", encoding="utf-8",
                        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        refresh(args.settings.resolve(), args.preview)
    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        logging.error("Failed: %s HTTP=%s", type(exc).__name__, status)
        sys.exit(1)
