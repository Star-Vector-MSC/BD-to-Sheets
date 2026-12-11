"""Refresh the legal-entity breakdown of the published management report."""

import argparse
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
import math
import os
from pathlib import Path
import sys
import traceback

from google.auth.transport.requests import AuthorizedSession
import psycopg


ROOT = Path(__file__).resolve().parent
GROUPS = ("vector", "start", "other")
ORIGINAL = "Фин отчет управл"
STOCKS = "Стоимость остатков"
ORDERS = "Заказы белые ТЕСТ"
TARGET = "Фин Упр версия2"
# Zero-based columns ordered as quantity, cost, selling price.
BLOCK_COLUMNS = {"vector": (2, 4, 5), "start": (11, 12, 13), "other": (15, 16, 17)}
STAMP_COLUMN = 1
CATEGORY_TITLE_ROW = 100  # Zero-based row 101.
CATEGORY_HEADER_ROW = CATEGORY_TITLE_ROW + 1
CATEGORY_FIRST_ROW = CATEGORY_HEADER_ROW + 1
CATEGORY_NAME_COLUMN = 1
CATEGORY_COLUMNS = (2, 4, 5, 11, 12, 13)
CATEGORY_HEADINGS = {
    CATEGORY_NAME_COLUMN: "категория", 2: "вектор, шт", 4: "вектор, руб.",
    5: "старт, шт", 11: "старт, руб", 12: "др юл", 13: "др юл",
}
CATEGORY_TOTAL = "Итого"
BLOCK_HEADINGS = ((2, "ВЕКТОР"), (11, "СТАРТ"), (15, "ДР ЮЛ"))
VALUE_HEADINGS = ("количество", "по себестоимости", "по цене продаж")
LABELS = (
    "Остатки на складе ВВТ Вектор",
    "Остатки на ВБ (все склады)",
    "Остатки на ВБ (в пути до клиента)",
    "Остатки на ВБ (в пути от клиента)",
    "Товар в пути до склада ВВТ Вектор по цене поставщика",
)
# Zero-based columns in the original stock valuation sheet, in output order.
STOCK_COLUMNS = ((4, 8, 9), (10, 11, 17), (12, 13, 18), (14, 15, 19), (20, 21, 22, 23))
OUTPUT_COLUMNS = ((2, 4, 5),) * 4 + ((2, 3, 4, 5),)
ORDERS_HEADERS = {
    1: "wild", 15: "компания", 18: "поставщик", 20: "статус",
    21: "кол-во к заказу", 30: "сумма заказа, rmb", 32: "курс юаня",
}
STOCK_HEADERS = {
    0: "товар", 1: "наименование", 4: "остатки на складе ввт вектор",
    8: "стоимость физ остатков фбс по закупочной стоимости",
    9: "стоимость физ остатков фбс по цене для клиента",
    10: "остатки на вб (все склады)", 11: "стоимость остатков на складах фбо",
    12: "остатки на вб (в пути до клиента)", 13: "стоимость в пути к клиенту",
    14: "остатки на вб (в пути от клиента)", 15: "стоимость в пути от клиента",
    17: "стоимость остатков фбо по цене для клиента",
    18: "стоимость в пути к клиенту по цене для клиента",
    19: "стоимость в пути от клиента по цене для клиента",
    20: "товар в пути до склада ввт, кол-во",
    21: "товар в пути до склада ввт вектор по цене поставщика",
    22: "товар в пути до склада ввт вектор по себестоимости",
    23: "товар в пути до склада ввт вектор по цене для клиента", 24: "updated_at",
}
RECEIPTS_SQL = """
    SELECT lower(btrim(local_vendor_code)), our_organizations_name,
           SUM(quantity) AS quantity
    FROM public.supply_to_sellers_warehouse
    WHERE is_valid IS TRUE AND quantity > 0
      AND translate(lower(btrim(event_status)), 'ё', 'е') = 'проведен'
      AND document_created_at >= %s AND document_created_at < %s
      AND local_vendor_code IS NOT NULL
    GROUP BY lower(btrim(local_vendor_code)), our_organizations_name, document_created_at, guid
    ORDER BY document_created_at DESC, MAX(id) DESC
"""
WB_SQL = """
    WITH owners AS (
        SELECT lower(btrim(account_name)) AS name, MIN(NULLIF(btrim(inn::text), '')) AS inn
        FROM public.seller_account GROUP BY 1
        HAVING COUNT(DISTINCT NULLIF(btrim(inn::text), '')) = 1
    )
    SELECT lower(btrim(a.local_vendor_code)),
           CASE WHEN owner.inn = (SELECT inn FROM owners WHERE name = 'вектор') THEN 'vector'
                WHEN owner.inn = (SELECT inn FROM owners WHERE name = 'старт') THEN 'start'
                ELSE 'other' END AS group_name,
           COALESCE(SUM(ws.quantity), 0), COALESCE(SUM(ws.in_way_to_client), 0),
           COALESCE(SUM(ws.in_way_from_client), 0)
    FROM public.wb_stock_2 AS ws
    LEFT JOIN public.article AS a ON a.nm_id = ws.nm_id
    LEFT JOIN public.cost_price AS cp
      ON cp.local_vendor_code = a.local_vendor_code AND cp."date" = ws.snapshot_date
    LEFT JOIN owners AS owner ON owner.name = lower(btrim(ws.account))
    WHERE ws.snapshot_date = %s AND a.local_vendor_code IS NOT NULL
    GROUP BY 1, 2
"""


def norm(value):
    return " ".join(str(value or "").casefold().replace("ё", "е").split())


def company(value):
    # The source sheets use both legal names and short versions.
    name = norm(value).replace('"', "").replace("«", "").replace("»", "")
    name = " ".join(word for word in name.split() if word != "ооо")
    if name in {"ввт вектор", "вектор"}:
        return "vector"
    if name == "старт":
        return "start"
    return "other"


def at(row, index):
    return row[index] if index < len(row) else None


def number(value):
    if value is None or value == "":
        return Decimal(0)
    if isinstance(value, bool):
        raise ValueError("Boolean in numeric column")
    parsed = Decimal(str(value).replace(" ", "").replace("\u00a0", "").replace(",", "."))
    if not parsed.is_finite():
        raise ValueError("Invalid numeric value")
    return parsed


def quantity(value, source):
    parsed = number(value)
    if parsed < 0 or parsed != parsed.to_integral_value():
        raise ValueError(f"{source}: expected a nonnegative whole quantity, found {parsed}")
    return int(parsed)


def headers(row, expected):
    if any(norm(at(row, index)) != title for index, title in expected.items()):
        raise ValueError("Source sheet headers changed")


def split_units(total, source):
    """Partition published whole units in source proportions."""
    weight = sum(source)
    if not weight:
        raise ValueError("Published item has no groups in the allocation source")
    units, remainders = zip(*(divmod(total * value, weight) for value in source))
    order = sorted(range(len(source)), key=lambda index: -remainders[index])
    result = [int(value) for value in units]
    for index in order[: total - sum(result)]:
        result[index] += 1
    return result


def weighted(amount, weights):
    total = sum(weights)
    if not total:
        if amount:
            raise ValueError("Published nonzero amount has no allocation base")
        return [Decimal(0)] * len(weights)
    parts = [amount * weight / total for weight in weights]
    parts[max(range(len(weights)), key=weights.__getitem__)] += amount - sum(parts)
    return parts


def calculate(stock_rows, wb_rows, receipts, orders):
    lots = defaultdict(list)
    for wild, owner, units in receipts:
        lots[norm(wild)].append((GROUPS.index(company(owner)), number(units)))
    if not lots:
        raise ValueError("Empty receipts snapshot")
    wb = defaultdict(lambda: [[0, 0, 0] for _ in range(3)])
    for wild, group_name, *row in wb_rows:
        for offset, units in enumerate(row):
            wb[norm(wild)][offset][GROUPS.index(group_name)] += quantity(units, "WB")
    if not wb:
        raise ValueError("Empty WB snapshot")
    headers(orders[0], ORDERS_HEADERS)
    transit_qty = defaultdict(lambda: [0, 0, 0])
    transit_cost = defaultdict(lambda: [Decimal(0)] * 3)
    for row in orders[1:]:
        if norm(at(row, 20)) != "в пути":
            continue
        units = quantity(at(row, 21), "Order")
        if not units:
            continue
        wild = norm(at(row, 1))
        if not wild:
            raise ValueError("In-transit order without item code")
        group = GROUPS.index(company(at(row, 15)))
        exchange = 1 if norm(at(row, 18)) == "zilol" else number(at(row, 32))
        transit_qty[wild][group] += units
        transit_cost[wild][group] += number(at(row, 30)) * exchange

    totals = [{group: [Decimal(0)] * len(cols) for group in GROUPS} for cols in STOCK_COLUMNS]
    categories = defaultdict(lambda: [Decimal(0)] * len(CATEGORY_COLUMNS))
    unmatched = [0] * len(STOCK_COLUMNS)
    unequal = [0] * len(STOCK_COLUMNS)
    unallocated = 0
    seen = set()
    for row in stock_rows[1:]:
        wild = norm(at(row, 0))
        if not wild:
            if any(number(at(row, idx)) for cols in STOCK_COLUMNS for idx in cols):
                raise ValueError("Published stock without item code")
            continue
        if wild in seen:
            raise ValueError("Duplicate item code in published stock")
        seen.add(wild)
        for offset, columns in enumerate(STOCK_COLUMNS):
            published_qty = quantity(at(row, columns[0]), f"Published row {offset + 4}")
            amounts = [number(at(row, idx)) for idx in columns[1:]]
            if not published_qty and not any(amounts):
                continue
            if offset == 0:
                distribution = [0, 0, 0]
                remaining = published_qty
                for group, available in lots.get(wild, ()):
                    used = min(remaining, available)
                    distribution[group] += used
                    remaining -= used
                    if not remaining:
                        break
                distribution[2] += remaining
                unallocated += remaining
                if published_qty:
                    distribution = split_units(published_qty, distribution)
            else:
                ownership = transit_qty[wild] if offset == 4 else wb[wild][offset - 1]
                if sum(ownership) != published_qty:
                    unequal[offset] += 1
                if sum(ownership):
                    distribution = split_units(published_qty, ownership)
                else:
                    distribution = [0, 0, published_qty]
                    unmatched[offset] += published_qty
            shares = []
            for idx, amount in enumerate(amounts):
                weights = distribution
                if offset == 4 and idx == 0 and sum(transit_cost[wild]) > 0:
                    weights = transit_cost[wild]
                shares.append(weighted(amount, weights))
            for idx, group in enumerate(GROUPS):
                values = totals[offset][group]
                values[0] += distribution[idx]
                for col, amounts_by_group in enumerate(shares, start=1):
                    values[col] += amounts_by_group[idx]
            if offset == 0:
                category = " ".join(str(at(row, 1) or "").split()) or "Без категории"
                for idx, (units, cost) in enumerate(zip(distribution, shares[0])):
                    categories[category][2 * idx] += units
                    categories[category][2 * idx + 1] += cost
    if not seen:
        raise ValueError("Empty published stock")
    logging.info("items=%s row4_unallocated=%s source_mismatch_items=%s unmapped_units=%s",
                 len(seen), unallocated, unequal, unmatched)
    expected = [amount for group in GROUPS for amount in totals[0][group][:2]]
    for col, amount in enumerate(expected):
        classified = sum(row[col] for row in categories.values())
        if not (close(classified, amount) if col % 2 else classified == amount):
            raise ValueError("Categories do not reconcile with row 4")
    return totals, categories


def close(actual, expected):
    return math.isclose(float(number(actual)), float(number(expected)), abs_tol=0.00005, rel_tol=1e-13)


def values(transport, book, ranges, render="UNFORMATTED_VALUE"):
    from urllib.parse import quote

    response = transport.get(
        f"https://sheets.googleapis.com/v4/spreadsheets/{quote(book, safe='')}/values:batchGet",
        params={"ranges": ranges, "valueRenderOption": render}, timeout=120,
    )
    response.raise_for_status()
    return [entry.get("values", []) for entry in response.json()["valueRanges"]]


def validate_reports(reports):
    for report in reports:
        if tuple(at(row, 1) for row in report) != LABELS:
            raise ValueError("Management report rows 4–8 changed")


def update_cells(session, book, requests):
    response = session.post(
        f"https://sheets.googleapis.com/v4/spreadsheets/{book}:batchUpdate",
        json={"requests": requests}, timeout=90,
    )
    response.raise_for_status()


def stock_updates(totals):
    updates = {}
    for group in GROUPS:
        columns = BLOCK_COLUMNS[group]
        for offset, row in enumerate(totals):
            stock = row[group]
            if offset == 4:
                stock = (stock[0], *stock[2:])
            updates.update(((offset + 3, col), value) for col, value in zip(columns, stock))
    return updates


def target_cell_request(sheet_id, row_index, column_index, value):
    return {"updateCells": {
        "start": {"sheetId": sheet_id, "rowIndex": row_index, "columnIndex": column_index},
        "rows": [{"values": [{"userEnteredValue": value}]}],
        "fields": "userEnteredValue",
    }}


def is_formula(value):
    return isinstance(value, str) and value.startswith("=")


def validate_target(target, updates):
    validate_reports([target[3:8]])
    if any(at(target[0], col) != label for col, label in BLOCK_HEADINGS):
        raise ValueError("Legal entity blocks changed")
    for cols in BLOCK_COLUMNS.values():
        if tuple(norm(at(target[2], col)) for col in cols) != VALUE_HEADINGS:
            raise ValueError("Stock column headings changed")
    for row, col in updates:
        if is_formula(at(target[row], col)):
            raise ValueError("A formula occupies one of the export cells")


def validate_target_grid(transport, book, target_range, sheet_id, columns):
    response = transport.get(
        f"https://sheets.googleapis.com/v4/spreadsheets/{book}",
        params={
            "ranges": target_range,
            "fields": "sheets(properties(sheetId,title),data(columnMetadata(hiddenByUser,hiddenByFilter)))",
        }, timeout=45,
    )
    response.raise_for_status()
    sheet, = response.json()["sheets"]
    if sheet["properties"] != {"sheetId": sheet_id, "title": TARGET}:
        raise ValueError("Target sheet ID changed")
    metadata = sheet["data"][0].get("columnMetadata", [])
    if any(at(metadata, col) and any(at(metadata, col).values()) for col in columns):
        raise ValueError("One of the destination columns is hidden")


def read_category_grid(transport, book):
    response = transport.get(
        f"https://sheets.googleapis.com/v4/spreadsheets/{book}",
        params={
            "ranges": f"'{TARGET}'!A{CATEGORY_TITLE_ROW + 1}:S",
            "fields": (
                "sheets(properties(gridProperties(rowCount)),data("
                "rowData(values(userEnteredValue,userEnteredFormat,effectiveValue)),"
                "rowMetadata(pixelSize)))"
            ),
        }, timeout=90,
    )
    response.raise_for_status()
    sheet, = response.json()["sheets"]
    grid, = sheet["data"]
    return sheet["properties"]["gridProperties"]["rowCount"], grid


def category_cell(grid, row, col):
    row_data = at(grid.get("rowData", []), row - CATEGORY_TITLE_ROW) or {}
    return at(row_data.get("values", []), col) or {}


def category_height(grid, row):
    return (at(grid.get("rowMetadata", []), row - CATEGORY_TITLE_ROW) or {}).get("pixelSize")


def total_formula(row, col):
    letter = chr(ord("A") + col)
    if row == CATEGORY_FIRST_ROW:
        return "=0"
    return f"=SUM({letter}{CATEGORY_FIRST_ROW + 1}:{letter}{row})"


def category_write_plan(sheet_id, row_count, grid, categories):
    for col, expected in CATEGORY_HEADINGS.items():
        value = category_cell(grid, CATEGORY_HEADER_ROW, col).get("userEnteredValue", {})
        if norm(value.get("stringValue")) != expected:
            raise ValueError("Category column headings changed")
    existing = {}
    for row in range(CATEGORY_FIRST_ROW, row_count):
        name = category_cell(grid, row, CATEGORY_NAME_COLUMN).get("userEnteredValue", {}).get("stringValue")
        if name == CATEGORY_TOTAL:
            break
        if not name or name in existing:
            raise ValueError("Blank or duplicate category before the total")
        existing[name] = row
        for col in CATEGORY_COLUMNS:
            value = category_cell(grid, row, col).get("userEnteredValue", {})
            if value and "numberValue" not in value:
                raise ValueError("A category output cell contains a formula or text")
    else:
        raise ValueError("Missing category total")
    old_total = row
    for col in CATEGORY_COLUMNS:
        value = category_cell(grid, old_total, col).get("userEnteredValue", {})
        if value.get("formulaValue") != total_formula(old_total, col):
            raise ValueError("Category total formula changed")

    if CATEGORY_TOTAL in categories:
        raise ValueError("Source category conflicts with the total label")
    new_names = sorted(categories.keys() - existing.keys(), key=lambda name: (name.casefold(), name))
    new_total = old_total + len(new_names)
    requests = []
    if new_names:
        if not existing:
            raise ValueError("Missing a formatted category row to use for expansion")
        if new_total > row_count:
            requests.append({"appendDimension": {
                "sheetId": sheet_id, "dimension": "ROWS", "length": new_total - row_count,
            }})
        requests.append({"insertDimension": {
            "range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": old_total, "endIndex": new_total},
            "inheritFromBefore": True,
        }})
        # Inherit the previous row's height and apply its cell formats explicitly.
        template = [
            {"userEnteredFormat": cell["userEnteredFormat"]} if "userEnteredFormat" in cell else {}
            for cell in (category_cell(grid, old_total - 1, col) for col in range(19))
        ]
        requests.append({"updateCells": {
            "start": {"sheetId": sheet_id, "rowIndex": old_total, "columnIndex": 0},
            "rows": [{"values": template} for _ in new_names],
            "fields": "userEnteredFormat",
        }})
        for row, name in enumerate(new_names, start=old_total):
            requests.append(target_cell_request(sheet_id, row, CATEGORY_NAME_COLUMN, {"stringValue": name}))
            existing[name] = row
        for col in CATEGORY_COLUMNS:
            requests.append(target_cell_request(
                sheet_id, new_total, col, {"formulaValue": total_formula(new_total, col)},
            ))

    amounts = {row: categories.get(name, (0,) * len(CATEGORY_COLUMNS)) for name, row in existing.items()}
    for index, col in enumerate(CATEGORY_COLUMNS):
        if amounts:
            requests.append({"updateCells": {
                "start": {"sheetId": sheet_id, "rowIndex": CATEGORY_FIRST_ROW, "columnIndex": col},
                "rows": [{"values": [{"userEnteredValue": {"numberValue": float(row[index])}}]}
                         for row in amounts.values()],
                "fields": "userEnteredValue",
            }})
    return requests, amounts, existing, old_total, new_total


def verify_categories(before, after, plan, evaluated):
    _, amounts, names, old_total, new_total = plan
    for index, col in enumerate(CATEGORY_COLUMNS):
        for row, expected in amounts.items():
            saved = category_cell(after, row, col).get("effectiveValue", {}).get("numberValue")
            if saved is None or not (close(saved, expected[index]) if index % 2 else saved == expected[index]):
                raise ValueError("Saved category values failed readback")
        group = GROUPS[index // 2]
        top = at(evaluated[3], BLOCK_COLUMNS[group][index % 2])
        total = category_cell(after, new_total, col)
        amount = total.get("effectiveValue", {}).get("numberValue")
        if total.get("userEnteredValue", {}).get("formulaValue") != total_formula(new_total, col):
            raise ValueError("Saved category total formula failed readback")
        if amount is None or top in (None, "") or not (close(amount, top) if index % 2 else amount == top):
            raise ValueError("Saved category total does not reconcile with row 4")

    for name, row in names.items():
        if category_cell(after, row, CATEGORY_NAME_COLUMN).get("userEnteredValue") != {"stringValue": name}:
            raise ValueError("Saved category name failed readback")
    for row in range(CATEGORY_TITLE_ROW, new_total + 1):
        inserted = old_total <= row < new_total
        source_row = old_total - 1 if inserted else old_total if row == new_total else row
        if category_height(after, row) != category_height(before, source_row):
            raise ValueError("Category row height changed during export")
        for col in range(19):
            old = category_cell(before, source_row, col)
            new = category_cell(after, row, col)
            if new.get("userEnteredFormat") != old.get("userEnteredFormat"):
                raise ValueError(f"Category cell format changed at row {row + 1}, column {col + 1}")
            if row >= CATEGORY_FIRST_ROW and col in CATEGORY_COLUMNS:
                continue
            actual = new.get("userEnteredValue", {})
            if inserted:
                if col != CATEGORY_NAME_COLUMN and actual:
                    raise ValueError("An inserted category has unexpected neighbouring values")
                continue
            previous = old.get("userEnteredValue", {})
            # Sheets can adjust formula addresses when the total row moves.
            if old_total != new_total and "formulaValue" in previous and "formulaValue" in actual:
                continue
            if previous != actual:
                raise ValueError("A neighbouring category cell changed during export")


def run(config, preview):
    loader = (ROOT / config["db_loader"]).resolve()
    sys.path.insert(0, str(loader))
    import wb_declarations as connection_config

    transport = connection_config.Sheets(connection_config.KEY)
    book = config["management_book"]
    original_range = f"'{ORIGINAL}'!A4:G8"
    target_range = f"'{TARGET}'!A1:S12"
    report_ranges = [original_range, target_range]
    stock_range = f"'{STOCKS}'!A:Y"
    stock_rows, original = values(transport, book, [stock_range, report_ranges[0]])
    validate_reports([original])
    headers(stock_rows[0], STOCK_HEADERS)
    timestamps = {number(row[24]) for row in stock_rows[1:] if at(row, 24) not in (None, "")}
    if len(timestamps) != 1 or min(timestamps) <= 0:
        raise ValueError("Invalid or mixed stock publication timestamps")
    timestamp = datetime(1899, 12, 30) + timedelta(days=float(timestamps.pop()))
    snapshot = timestamp.date()
    orders, = values(transport, config["orders_book"], [f"'{ORDERS}'!A4:AG"])

    with psycopg.connect(
        host=os.environ["PGHOST"], port=os.environ.get("PGPORT", "5432"),
        user=os.environ["PGUSER"], password=os.environ["PGPASSWORD"],
        dbname=os.environ["PGDATABASE"], sslmode=os.environ.get("PGSSLMODE", "prefer"),
        connect_timeout=15, options="-c default_transaction_read_only=on -c statement_timeout=60000",
    ) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('transaction_read_only')")
        if cursor.fetchone() != ("on",):
            raise ValueError("Expected a read-only DB connection")
        cursor.execute("""
            SELECT lower(btrim(account_name)), MIN(NULLIF(btrim(inn::text), ''))
            FROM public.seller_account WHERE lower(btrim(account_name)) IN ('вектор', 'старт')
            GROUP BY 1 HAVING COUNT(DISTINCT NULLIF(btrim(inn::text), '')) = 1
        """)
        if len({inn for _, inn in cursor.fetchall()}) != 2:
            raise ValueError("WB legal entity mapping cannot be established")
        cursor.execute(RECEIPTS_SQL, (date.fromisoformat(config["receipt_from"]), timestamp))
        receipts = cursor.fetchall()
        cursor.execute(WB_SQL, (snapshot,))
        wb_rows = cursor.fetchall()

    totals, categories = calculate(stock_rows, wb_rows, receipts, orders)
    for offset, (source_row, cols) in enumerate(zip(original, OUTPUT_COLUMNS)):
        for idx, col in enumerate(cols):
            aggregate = sum(totals[offset][group][idx] for group in GROUPS)
            if at(source_row, col) in (None, "") or not close(aggregate, at(source_row, col)):
                raise ValueError(f"Original reconciliation failed in row {offset + 4}")

    updates = stock_updates(totals)
    sheet_id = config["sheet_ids"][TARGET]
    validate_target_grid(transport, book, target_range, sheet_id,
                         {col for _, col in updates} | {STAMP_COLUMN, CATEGORY_NAME_COLUMN, *CATEGORY_COLUMNS})
    before_original, before_target = values(transport, book, report_ranges, "FORMULA")
    validate_target(before_target, updates)
    row_count, before_categories = read_category_grid(transport, book)
    category_plan = category_write_plan(sheet_id, row_count, before_categories, categories)
    latest, = values(transport, book, [original_range])
    if latest != original:
        raise ValueError("Original report changed during calculation")
    category_requests, category_amounts, _, old_total, new_total = category_plan
    logging.info("reconciled snapshot=%s target_cells=%s categories=%s added=%s qty_by_group=%s",
                 timestamp, len(updates), len(category_amounts), new_total - old_total,
                 [[int(row[group][0]) for group in GROUPS] for row in totals])
    if preview:
        return

    requests = [target_cell_request(sheet_id, row, col, {"numberValue": float(expected)})
                for (row, col), expected in updates.items()]
    credentials = transport.session.credentials.with_scopes(["https://www.googleapis.com/auth/spreadsheets"])
    with AuthorizedSession(credentials) as session:
        update_cells(session, book, requests + category_requests)

        fresh_original, evaluated = values(transport, book, report_ranges)
        after_original, after_target = values(transport, book, report_ranges, "FORMULA")
        _, after_categories = read_category_grid(transport, book)
        if fresh_original != original or after_original != before_original:
            raise ValueError("Original report changed during verification")
        for (row, col), expected in updates.items():
            actual = at(evaluated[row], col)
            if actual in (None, "") or not close(actual, expected):
                raise ValueError("Saved export cells failed readback")
        for row in range(12):
            for col in range(19):
                if (row, col) not in updates and at(before_target[row], col) != at(after_target[row], col):
                    raise ValueError("A neighbouring cell changed during export")
        verify_categories(before_categories, after_categories, category_plan, evaluated)

        # Store Moscow wall time as text because the spreadsheet uses a different time zone.
        completed = datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M:%S МСК")
        stamp_request = target_cell_request(sheet_id, 1, STAMP_COLUMN, {"stringValue": completed})
        update_cells(session, book, [stamp_request])
    stamp_range = f"'{TARGET}'!{chr(65 + STAMP_COLUMN)}2"
    if values(transport, book, [stamp_range]) != [[[completed]]]:
        raise ValueError("Success timestamp failed readback")
    logging.info("verified=true cells=%s categories=%s category_total_row=%s timestamp=%s",
                 len(updates), len(category_amounts), new_total + 1, completed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", action="store_true")
    arguments = parser.parse_args()
    log_dir = ROOT / "runs"
    log_dir.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(log_dir / "sync.log", encoding="utf-8"), logging.StreamHandler()],
    )
    try:
        config = json.loads((ROOT / "stocks.local.json").read_text(encoding="utf-8-sig"))
        run(config, arguments.preview)
    except Exception as error:
        # Error text from third-party clients can include local credentials paths or private URLs.
        logging.error("%s at line %s%s", type(error).__name__,
                      traceback.extract_tb(error.__traceback__)[-1].lineno,
                      f": {error}" if type(error) is ValueError else "")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
