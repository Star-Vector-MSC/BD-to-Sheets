"""Refresh one WB quality tab without writing its date inputs."""

import argparse
import json
import os
from datetime import date, datetime, timezone
from math import isclose
from pathlib import Path

from dotenv import load_dotenv
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials

from source import UNCATEGORIZED, build_series, snapshot


ROOT = Path(__file__).resolve().parent
EPOCH = date(1899, 12, 30)
HEADER = ["Категория / wild", "Продано, шт.", "Брак, шт.", "Возвраты, шт.", "% брака", "% возврата"]
FIRST = 7
SCOPE = "https://www.googleapis.com/auth/spreadsheets"
SAFE_ERRORS = {
    "coverage-unavailable", "ambiguous-category", "source-control-mismatch",
    "unsupported-day-or-wild-mapping", "target-mismatch", "sheet-layout-invalid",
    "group-layout-invalid", "coverage-regression", "managed-notes-or-protection",
    "data-verification-failed", "layout-verification-failed", "write-outcome-unknown",
    "report-too-large", "input-validation-missing", "backup-plan-invalid",
}


def serial(value):
    return (value - EPOCH).days


def slot(row, index, default=""):
    return row[index] if index < len(row) else default


def cell(value):
    if value == "":
        return {}
    if isinstance(value, str):
        return {"userEnteredValue": {"stringValue": value}}
    return {"userEnteredValue": {"numberValue": value}}


def formula(value):
    return {"userEnteredValue": {"formulaValue": value}}


def rect(sheet_id, row1, row2, col1, col2):
    return {"sheetId": sheet_id, "startRowIndex": row1 - 1, "endRowIndex": row2,
            "startColumnIndex": col1 - 1, "endColumnIndex": col2}


def update(sheet_id, row, column, values):
    return {"updateCells": {"start": {"sheetId": sheet_id, "rowIndex": row - 1, "columnIndex": column - 1},
                            "rows": [{"values": values}], "fields": "userEnteredValue"}}


class Report:
    def __init__(self, session, target):
        self.session = session
        self.sid = target["gid"]
        self.title = target["sheet"]
        self.base = "https://sheets.googleapis.com/v4/spreadsheets/" + target["spreadsheet"]
        self.a1 = "'" + self.title.replace("'", "''") + "'!"

    def get(self, endpoint="", **params):
        response = self.session.get(self.base + endpoint, params=params, timeout=100)
        response.raise_for_status()
        return response.json()

    def meta(self):
        response = self.get(fields="sheets(properties(sheetId,title,gridProperties),rowGroups,protectedRanges(range))")
        for sheet in response["sheets"]:
            props = sheet["properties"]
            if props["sheetId"] == self.sid and props["title"] == self.title:
                grid = props["gridProperties"]
                if grid["columnCount"] != 10 or grid.get("frozenRowCount") != 6:
                    raise ValueError("sheet-layout-invalid")
                return sheet
        raise ValueError("target-mismatch")

    def values(self, ranges, render="UNFORMATTED_VALUE"):
        response = self.get("/values:batchGet", ranges=[self.a1 + item for item in ranges],
                            valueRenderOption=render)
        return [item.get("values", []) for item in response["valueRanges"]]

    def grid(self, ranges, fields):
        response = self.get(ranges=[self.a1 + item for item in ranges],
                            fields=f"sheets(data(startRow,startColumn,rowData(values({fields}))))")
        return response["sheets"][0].get("data", [])

    def date_validations(self):
        grids = self.grid(["B2", "D2"], "dataValidation")
        rules = {}
        for grid in grids:
            values = grid.get("rowData", [{}])[0].get("values", [{}])
            rules[grid["startColumn"]] = values[0].get("dataValidation")
        if set(rules) != {1, 3} or any(not rule for rule in rules.values()):
            raise ValueError("input-validation-missing")
        return rules

    def write(self, requests, verify):
        payload = json.dumps({"requests": requests}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(payload) > 8_000_000:
            raise ValueError("report-too-large")
        try:
            response = self.session.post(self.base + ":batchUpdate", data=payload,
                                         headers={"Content-Type": "application/json"}, timeout=180)
            response.raise_for_status()
        except Exception as error:
            status = getattr(getattr(error, "response", None), "status_code", None)
            if status is not None and 400 <= status < 500 and status not in (408, 429):
                raise
            try:
                verify()
            except Exception:
                raise ValueError("write-outcome-unknown") from None
            return
        verify()


def sheet_state(report):
    meta = report.meta()
    capacity = meta["properties"]["gridProperties"]["rowCount"]
    top, rows = report.values(["A2:J6", f"A{FIRST}:J{capacity}"])
    if len(top) != 5 or top[3][:6] != HEADER or slot(top[4], 0) != "Все товары":
        raise ValueError("sheet-layout-invalid")
    layout, groups, current_category = [], {}, None
    unique = set()
    for r, values in enumerate(rows, FIRST):
        name, mark = slot(values, 0), slot(values, 6)
        if type(name) is not str or not name or mark not in ("", 1):
            raise ValueError("sheet-layout-invalid")
        if mark == 1:
            current_category = name
            key = (name, None)
            groups[name] = (r, r)
        else:
            key = (current_category, name)
            if current_category is None:
                raise ValueError("sheet-layout-invalid")
            groups[current_category] = (groups[current_category][0], r)
        if key in unique:
            raise ValueError("sheet-layout-invalid")
        unique.add(key)
        layout.append(key)
    if not groups or any(low == high for low, high in groups.values()):
        raise ValueError("group-layout-invalid")
    collapsed = {}
    old_groups = meta.get("rowGroups", [])
    for group in old_groups:
        info = group["range"]
        if group["depth"] != 1 or info["dimension"] != "ROWS":
            raise ValueError("group-layout-invalid")
        collapsed[(info["startIndex"], info["endIndex"])] = group.get("collapsed", False)
    if set(groups.values()) != set(collapsed) or len(old_groups) != len(groups):
        raise ValueError("group-layout-invalid")
    return {"meta": meta, "capacity": capacity, "top": top, "rows": rows, "layout": layout,
            "groups": groups, "collapsed": {name: collapsed[bounds] for name, bounds in groups.items()}}


def target_layout(current, members):
    keys = {(category, wild) for category, wilds in members.items() for wild in (*wilds, None)}
    if set(current) == keys:
        return current
    ordered = sorted(members, key=lambda group: (group == UNCATEGORIZED, group.casefold(), group))
    return [(category, wild) for category in ordered for wild in (None, *sorted(members[category]))]


def ratios(row):
    return [formula(f'=IF($G$3;IF(B{row}=0;"—";{column}{row}/B{row});"")') for column in "CD"]


def detail_formula(row, src):
    begin = "($B$2-$G$2)"
    end = "($D$2-$G$2+1)"
    width = f"${src}$3"
    text = f"${src}{row}"
    return formula(f'=IF($G$3;IF({text}="";0;VALUE(MID({text};{end}*{width}+1;{width}))'
                   f'-VALUE(MID({text};{begin}*{width}+1;{width})));"")')


def group_rows(layout):
    starts = [(r, category) for r, (category, wild) in enumerate(layout, FIRST) if wild is None]
    endpoints = [r - 1 for r, _ in starts[1:]] + [FIRST + len(layout) - 1]
    return {name: (first, last) for (first, name), last in zip(starts, endpoints)}


def grand_formulas(last):
    return [formula(f'=IF($G$3;SUMIF($G$7:$G${last};1;{c}7:{c}{last});"")') for c in "BCD"]


def report_formulas(row, wild, bounds):
    if wild is not None:
        counts = [detail_formula(row, c) for c in "HIJ"]
    else:
        first, final = bounds
        refs = [f"{c}{final}" if first + 1 == final else f"{c}{first + 1}:{c}{final}" for c in "BCD"]
        counts = [formula(f'=IF($G$3;SUM({ref});"")') for ref in refs]
    return [*counts, *ratios(row)]


def view_rows(layout, sums, inputs, start, through):
    low, high = inputs
    valid = (type(low) is int and type(high) is int and serial(start) <= low <= high <= serial(through))
    if not valid:
        return [["Все товары", "", "", "", "", ""],
                *[[wild or category, "", "", "", "", ""] for category, wild in layout]]
    left = low - serial(start)
    right = high - serial(start) + 1
    counts = {wild: [metric[right] - metric[left] for metric in data] for wild, data in sums.items()}
    by_group = {category: [0, 0, 0] for category, wild in layout if wild is None}
    for category, wild in layout:
        if wild is not None:
            by_group[category] = [a + b for a, b in zip(by_group[category], counts.get(wild, [0, 0, 0]))]

    def visible(label, amounts):
        a, b, c = amounts
        return [label, a, b, c, b / a if a else "—", c / a if a else "—"]

    total = list(map(sum, zip(*by_group.values())))
    return [visible("Все товары", total), *[visible(category, by_group[category]) if wild is None
            else visible(wild, counts.get(wild, [0, 0, 0])) for category, wild in layout]]


def prefix_requests(sid, current, layout, packed):
    updates = []
    start, rows = None, []
    for index, (_, wild) in enumerate(layout):
        actual = [slot(current[index], col) for col in (7, 8, 9)]
        desired = packed.get(wild, ["", "", ""])
        if actual != desired:
            if start is None:
                start = FIRST + index
            rows.append({"values": list(map(cell, desired))})
        elif rows:
            updates.append({"updateCells": {"start": {"sheetId": sid, "rowIndex": start - 1, "columnIndex": 7},
                                            "rows": rows, "fields": "userEnteredValue"}})
            start, rows = None, []
    if rows:
        updates.append({"updateCells": {"start": {"sheetId": sid, "rowIndex": start - 1, "columnIndex": 7},
                                        "rows": rows, "fields": "userEnteredValue"}})
    return updates


def restructure(report, state, layout, packed):
    sid = report.sid
    old_last = FIRST + len(state["layout"]) - 1
    last = FIRST + len(layout) - 1
    groups = group_rows(layout)
    if state["meta"].get("protectedRanges"):
        raise ValueError("managed-notes-or-protection")
    previous = report.grid([f"A{FIRST}:J{old_last}", "B6:D6"], "userEnteredFormat,userEnteredValue,note")
    old_rows = next(grid["rowData"] for grid in previous if grid.get("startRow", 0) == FIRST - 1)
    if any(c.get("note") for row in old_rows for c in row.get("values", [])):
        raise ValueError("managed-notes-or-protection")
    sample_for_kind = {}
    for idx, (_, wild) in enumerate(state["layout"]):
        if (wild is None) not in sample_for_kind:
            fmt = old_rows[idx]["values"]
            sample_for_kind[wild is None] = [c.get("userEnteredFormat") for c in fmt]
    data = []
    for row, (category, wild) in enumerate(layout, FIRST):
        calculations = report_formulas(row, wild, groups[category])
        if wild is None:
            values = [cell(category), *calculations, cell(1), {}, {}, {}]
        else:
            values = [cell(wild), *calculations, {},
                      *map(cell, packed.get(wild, ["", "", ""]))]
        for v, fmt in zip(values, sample_for_kind[wild is None]):
            if fmt is not None:
                v["userEnteredFormat"] = fmt
        data.append({"values": values})
    for _ in range(last + 1, old_last + 1):
        data.append({"values": [{} for _ in range(10)]})
    changes = []
    if last > state["capacity"]:
        changes.append({"updateSheetProperties": {
            "properties": {"sheetId": sid, "gridProperties": {"rowCount": last}}, "fields": "gridProperties.rowCount"}})
    for old_group in state["meta"].get("rowGroups", []):
        changes.append({"deleteDimensionGroup": {"range": old_group["range"]}})
    changes.append({"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "ROWS",
                                                            "startIndex": FIRST - 1, "endIndex": max(old_last, last)},
                                                 "properties": {"hiddenByUser": False}, "fields": "hiddenByUser"}})
    changes.append({"updateCells": {"start": {"sheetId": sid, "rowIndex": FIRST - 1, "columnIndex": 0},
                                    "rows": data, "fields": "userEnteredValue,userEnteredFormat"}})
    for group, (first, final) in groups.items():
        bounds = {"sheetId": sid, "dimension": "ROWS", "startIndex": first, "endIndex": final}
        changes.append({"addDimensionGroup": {"range": bounds}})
        if state["collapsed"].get(group, True):
            changes.append({"updateDimensionGroup": {"dimensionGroup": {"range": bounds, "depth": 1, "collapsed": True},
                                                      "fields": "collapsed"}})
    changes.append(update(sid, 6, 2, grand_formulas(last)))
    return changes, previous


def compare_values(actual, expected):
    if len(actual) != len(expected):
        return False
    for actual_row, expected_row in zip(actual, expected):
        for col, value in enumerate(expected_row):
            existing = slot(actual_row, col)
            if isinstance(value, float):
                if not isinstance(existing, (float, int)) or not isclose(existing, value, abs_tol=1e-12):
                    return False
            elif existing != value:
                return False
    return True


def validate(report, layout, sums, packed, start, through, widths, date_rules, expected_groups):
    state = sheet_state(report)
    if state["layout"] != layout or slot(state["top"][0], 5) != serial(through):
        raise ValueError("layout-verification-failed")
    if state["top"][1][7:10] != widths:
        raise ValueError("layout-verification-failed")
    if report.date_validations() != date_rules or (expected_groups is not None and
                                                   state["collapsed"] != expected_groups):
        raise ValueError("layout-verification-failed")
    for row, (_, wild) in zip(state["rows"], layout):
        if [slot(row, col) for col in (7, 8, 9)] != packed.get(wild, ["", "", ""]):
            raise ValueError("data-verification-failed")
    values = [state["top"][4], *[row[:6] for row in state["rows"]]]
    inputs = [slot(state["top"][0], i) for i in (1, 3)]
    if not compare_values(values, view_rows(layout, sums, inputs, start, through)):
        raise ValueError("data-verification-failed")
    last = FIRST + len(layout) - 1
    formula_rows = report.values([f"B6:F{last}"], render="FORMULA")[0]
    definitions = [grand_formulas(last) + ratios(6),
                   *[report_formulas(row, wild, state["groups"][category])
                     for row, (category, wild) in enumerate(layout, FIRST)]]
    if formula_rows != [[item["userEnteredValue"]["formulaValue"] for item in row] for row in definitions]:
        raise ValueError("data-verification-failed")


def guarded_write(report, changes, state, previous, verify, save_backup):
    allowed = {"updateCells", "updateSheetProperties", "deleteDimensionGroup", "addDimensionGroup",
               "updateDimensionGroup", "updateDimensionProperties"}
    for request in changes:
        key, body = next(iter(request.items()))
        if key not in allowed:
            raise ValueError("backup-plan-invalid")
        position = {
            "updateCells": body.get("start"),
            "updateSheetProperties": body.get("properties"),
            "updateDimensionGroup": body.get("dimensionGroup", {}).get("range"),
        }
        place = position.get(key, body.get("range"))
        if not place or place.get("sheetId") != report.sid:
            raise ValueError("backup-plan-invalid")
        if key == "updateCells":
            row, col = place["rowIndex"], place["columnIndex"]
            end = col + max(len(r["values"]) for r in body["rows"])
            if not ((row == 1 and col == 5 and end == 6) or
                    (row == 2 and col == 7 and end == 10) or
                    (row == 5 and col == 1 and end == 4) or (row >= FIRST - 1 and 0 <= col < end <= 10)):
                raise ValueError("backup-plan-invalid")
            if row < FIRST - 1 and len(body["rows"]) != 1:
                raise ValueError("backup-plan-invalid")
    if save_backup:
        backup = ROOT / "runs" / "before.json"
        pending = backup.with_suffix(".tmp")
        pending.write_text(json.dumps({"state": state, "previous_grid": previous}, ensure_ascii=False),
                           encoding="utf-8")
        pending.replace(backup)
    report.write(changes, verify)


def refresh(report, year, apply):
    start, through, categories, daily = snapshot(year)
    current = sheet_state(report)
    top = current["top"]
    if slot(top[0], 6) != serial(start) or not isinstance(slot(top[0], 5), int):
        raise ValueError("sheet-layout-invalid")
    if serial(through) < slot(top[0], 5):
        raise ValueError("coverage-regression")
    members, sums, widths, packed = build_series(start, through, categories, daily)
    layout = target_layout(current["layout"], members)
    structural = current["layout"] != layout
    if structural:
        changes, previous = restructure(report, current, layout, packed)
    else:
        changes = prefix_requests(report.sid, current["rows"], layout, packed)
        previous = None
    if serial(through) != slot(top[0], 5):
        changes.append(update(report.sid, 2, 6, [cell(serial(through))]))
    if widths != top[1][7:10]:
        changes.append(update(report.sid, 3, 8, list(map(cell, widths))))

    changed = bool(changes)
    if not changed:
        changes.append(update(report.sid, 2, 6, [cell(serial(through))]))
    if apply:
        date_rules = report.date_validations()
        expected_groups = ({category: current["collapsed"].get(category, True) for category in members}
                           if structural else None)

        def verify():
            validate(report, layout, sums, packed, start, through, widths, date_rules, expected_groups)

        guarded_write(report, changes, current, previous, verify, changed)
    print(json.dumps({"status": "verified" if apply else "preview", "through": str(through),
                      "categories": len(members), "wilds": len(layout) - len(members),
                      "requests": len(changes), "source_changed": changed, "layout_changed": structural}), flush=True)


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "refresh.local.json")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    settings = json.loads(args.config.read_text(encoding="utf-8-sig"))
    profile = (args.config.parent / settings["source_profile"]).resolve()
    options = json.loads(profile.read_text(encoding="utf-8-sig"))
    env_file = (profile.parent / options.get("credentials_env", ".env")).resolve()
    load_dotenv(env_file, interpolate=False, override=False)
    key = (env_file.parent / os.environ["GOOGLE_APPLICATION_CREDENTIALS"]).resolve()
    creds = Credentials.from_service_account_file(str(key), scopes=[SCOPE])
    with AuthorizedSession(creds) as session:
        refresh(Report(session, settings["target"]), int(settings["year"]), args.apply)


if __name__ == "__main__":
    import contextlib
    import sys

    (ROOT / "runs").mkdir(exist_ok=True)
    with (ROOT / "runs" / "refresh.log").open("a", encoding="utf-8") as log:
        stream = sys.stdout if sys.stdout is not None else log
        with contextlib.redirect_stdout(stream):
            try:
                print(datetime.now(timezone.utc).isoformat(), "START", flush=True)
                run()
            except Exception as error:
                code = error.args[0] if isinstance(error, ValueError) and error.args and isinstance(error.args[0], str) else None
                http_status = getattr(getattr(error, "response", None), "status_code", None)
                print(json.dumps({"status": "failed", "error": type(error).__name__,
                                  "reason": code if code in SAFE_ERRORS else None,
                                  "http_status": http_status}), flush=True)
                sys.exit(1)
