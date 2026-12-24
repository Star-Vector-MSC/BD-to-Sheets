WITH article_wild AS (
    SELECT nm_id, MIN(LOWER(BTRIM(local_vendor_code))) AS wild,
           COUNT(DISTINCT LOWER(BTRIM(local_vendor_code))) AS matches
    FROM public.article
    WHERE NULLIF(BTRIM(local_vendor_code), '') IS NOT NULL AND nm_id IS NOT NULL
    GROUP BY nm_id
), finance_events AS MATERIALIZED (
    SELECT nm_id, doc_type_name,
           CASE WHEN doc_type_name = 'Продажа' THEN sale_dt::date ELSE rr_dt END AS day,
           quantity
    FROM public.daily_fin_reports_full
    WHERE date_from >= %(candidate_start)s AND date_from < %(candidate_end)s
      AND ((doc_type_name = 'Продажа' AND supplier_oper_name = 'Продажа'
            AND sale_dt >= %(start)s::date AND sale_dt < %(end)s::date)
        OR (doc_type_name = 'Возврат' AND supplier_oper_name = 'Возврат'
            AND rr_dt >= %(start)s AND rr_dt < %(end)s))
), finance AS (
    SELECT nm_id, day,
           COALESCE(SUM(quantity) FILTER (WHERE doc_type_name = 'Продажа'), 0) AS sold,
           COALESCE(SUM(quantity) FILTER (WHERE doc_type_name = 'Возврат'), 0) AS returns
    FROM finance_events
    GROUP BY nm_id, day
), defects AS (
    SELECT nm_id, created_at::date AS day, COUNT(DISTINCT srid) AS defects
    FROM public.goods_returns_dev
    WHERE return_type = 'Возврат брака' AND created_at >= %(start)s::date AND created_at < %(end)s::date
    GROUP BY nm_id, created_at::date
), events AS (
    SELECT nm_id, day, sold, 0::bigint AS defects, returns FROM finance
    UNION ALL
    SELECT nm_id, day, 0, defects, 0 FROM defects
)
SELECT day, CASE WHEN a.matches = 1 THEN a.wild END AS wild,
       CASE WHEN a.matches = 1 THEN 'mapped' WHEN a.matches > 1 THEN 'ambiguous' ELSE 'unmapped' END AS mapping,
       SUM(e.sold)::bigint, SUM(e.defects)::bigint, SUM(e.returns)::bigint
FROM events e LEFT JOIN article_wild a USING (nm_id)
GROUP BY 1, 2, 3
HAVING SUM(e.sold) <> 0 OR SUM(e.defects) <> 0 OR SUM(e.returns) <> 0
ORDER BY 1, 2, 3;
