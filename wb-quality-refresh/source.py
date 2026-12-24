"""Read a consistent calendar-year snapshot of WB quality metrics."""

import os
from collections import defaultdict
from datetime import date, timedelta
from itertools import accumulate
from pathlib import Path

import psycopg


UNCATEGORIZED = "Без категории в справочнике"
DAILY_SQL = Path(__file__).with_name("daily.sql")


def snapshot(year):
    with psycopg.connect(
        host=os.environ["PGHOST"], port=os.environ.get("PGPORT", "5432"),
        user=os.environ["PGUSER"], password=os.environ["PGPASSWORD"],
        dbname=os.environ["PGDATABASE"], sslmode=os.environ.get("PGSSLMODE", "prefer"),
        connect_timeout=15, options="-c default_transaction_read_only=on -c statement_timeout=150000",
    ) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.execute("SET LOCAL TIME ZONE 'Europe/Moscow'")
        today = conn.execute("SELECT CURRENT_DATE").fetchone()[0]
        start = date(year, 1, 1)
        end_of_year = date(year + 1, 1, 1)
        event_end = min(end_of_year, today)
        report_floor = start - timedelta(days=35)
        report_ceiling = min(today + timedelta(days=1), end_of_year + timedelta(days=35))
        finance_day = conn.execute("""
            SELECT MAX(rr_dt) FROM public.daily_fin_reports_full
            WHERE date_from >= %(floor)s AND date_from < %(ceiling)s
              AND rr_dt >= %(recent)s AND rr_dt < %(event_end)s
              AND doc_type_name = 'Продажа' AND supplier_oper_name = 'Продажа'
        """, {"floor": event_end - timedelta(days=70), "ceiling": report_ceiling,
              "recent": max(start, event_end - timedelta(days=35)), "event_end": event_end}).fetchone()[0]
        warehouse_day = conn.execute("""
            SELECT MAX(created_at)::date FROM public.goods_returns_dev
            WHERE created_at >= %s::date AND created_at < %s::date
        """, (start, event_end)).fetchone()[0]
        if not finance_day or not warehouse_day:
            raise ValueError("coverage-unavailable")
        through = min(finance_day, warehouse_day)
        params = {"start": start, "end": through + timedelta(days=1),
                  "candidate_start": report_floor, "candidate_end": report_ceiling}
        categories = {}
        for wild, name in conn.execute("""
            SELECT DISTINCT LOWER(BTRIM(wild)), BTRIM(subject_name)
            FROM public.sales_plan_accounting_category_reference
            WHERE NULLIF(BTRIM(wild), '') IS NOT NULL AND NULLIF(BTRIM(subject_name), '') IS NOT NULL
        """):
            if categories.setdefault(wild, name) != name:
                raise ValueError("ambiguous-category")
        daily = conn.execute(DAILY_SQL.read_text(encoding="utf-8"), params).fetchall()
        sold, returned = conn.execute("""
            SELECT COALESCE(SUM(quantity) FILTER (
                       WHERE doc_type_name = 'Продажа' AND supplier_oper_name = 'Продажа'
                         AND sale_dt >= %(start)s::date AND sale_dt < %(end)s::date), 0),
                   COALESCE(SUM(quantity) FILTER (
                       WHERE doc_type_name = 'Возврат' AND supplier_oper_name = 'Возврат'
                         AND rr_dt >= %(start)s AND rr_dt < %(end)s), 0)
            FROM public.daily_fin_reports_full
            WHERE date_from >= %(candidate_start)s AND date_from < %(candidate_end)s
        """, params).fetchone()
        defects, cross_days = conn.execute("""
            SELECT COUNT(*), COUNT(*) FILTER (WHERE first_day <> last_day) FROM (
                SELECT MIN(created_at::date) AS first_day, MAX(created_at::date) AS last_day
                FROM public.goods_returns_dev
                WHERE return_type = 'Возврат брака' AND created_at >= %(start)s::date
                  AND created_at < %(end)s::date AND srid IS NOT NULL
                GROUP BY nm_id, srid
            ) distinct_defects
        """, params).fetchone()
    if not daily or cross_days or tuple(map(sum, zip(*(r[3:] for r in daily)))) != (sold, defects, returned):
        raise ValueError("source-control-mismatch")
    return start, through, categories, daily


def build_series(start, through, categories, daily):
    size = (through - start).days + 1
    category_members = defaultdict(set)
    for wild, category in categories.items():
        category_members[category].add(wild)
    by_wild = defaultdict(lambda: [[0] * size for _ in range(3)])
    for at, wild, mapping, *numbers in daily:
        index = (at - start).days
        if not 0 <= index < size or mapping != "mapped" or not wild:
            raise ValueError("unsupported-day-or-wild-mapping")
        category_members[categories.get(wild, UNCATEGORIZED)].add(wild)
        for series, value in zip(by_wild[wild], numbers):
            series[index] += value
    sums = {wild: [list(accumulate(series, initial=0)) for series in data]
            for wild, data in by_wild.items()}
    offsets, widths = [], []
    for metric in range(3):
        samples = [data[metric] for data in sums.values()]
        minimum = min(map(min, samples))
        maximum = max(map(max, samples))
        offsets.append(-minimum)
        widths.append(len(str(maximum - minimum)))
    packed = {wild: ["".join(str(v + offset).zfill(width) for v in series) if any(series) else ""
                     for series, offset, width in zip(data, offsets, widths)]
              for wild, data in sums.items()}
    return category_members, sums, widths, packed
