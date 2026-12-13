SELECT si.S_ITEM_ID AS line, i.S_DATE AS date, 'A' + CAST(i.S_ID AS varchar(20)) AS doc_no,
       ISNULL(st.STORE_NAME, '') AS branch,
       COALESCE(NULLIF(c.CUST_NAME, ''), i.CUST_NAME, '') AS customer,
       ISNULL(it.ITEM_NAME + CASE WHEN ISNULL(it.ITEM_MODEL, '') <> '' AND CHARINDEX(it.ITEM_MODEL, it.ITEM_NAME) = 0 THEN ' [' + it.ITEM_MODEL + ']' ELSE '' END, CAST(si.ITEM_ID AS varchar(20))) AS item, CAST(si.ITEM_ID AS varchar(20)) AS item_code,
       si.QTY AS qty,
       si.QTY * si.PRICE - ISNULL(i.S_DISCOUNT, 0) * si.QTY * si.PRICE / NULLIF(SUM(si.QTY * si.PRICE) OVER (PARTITION BY si.S_ID), 0) AS amount,
       si.QTY * ISNULL(si.AVER_COST, si.LAST_COST) AS cost,
       ISNULL(i.TRAN_BARNCH, '') + CAST(i.TRAN_NO AS varchar(20)) AS [x_رقم الفاتورة في المنظومة],
       ISNULL(it.ITEM_MODEL, '') AS [x_الموديل], ISNULL(un.UNIT_DISC, '') AS [x_الوحدة]
FROM SALE_ITEMS si
JOIN SALE_INVOICE i ON i.S_ID = si.S_ID
LEFT JOIN CUSTOMERS c ON c.CUST_ID = i.CUST_ID
LEFT JOIN ITEMS it ON it.ITEM_ID = si.ITEM_ID
LEFT JOIN UNITS un ON un.UNIT_ID = si.UNIT_ID
LEFT JOIN STORES st ON st.STORE_ID = si.STORE_ID
WHERE i.S_STATUES NOT IN (0, 2)
UNION ALL
SELECT 100000000 + ri.S_R_ITEM_ID, r.S_R_DATE, 'R' + CAST(r.S_R_ID AS varchar(20)),
       ISNULL(st.STORE_NAME, ''),
       COALESCE(NULLIF(c.CUST_NAME, ''), r.CUST_NAME, ''),
       ISNULL(it.ITEM_NAME + CASE WHEN ISNULL(it.ITEM_MODEL, '') <> '' AND CHARINDEX(it.ITEM_MODEL, it.ITEM_NAME) = 0 THEN ' [' + it.ITEM_MODEL + ']' ELSE '' END, CAST(ri.ITEM_ID AS varchar(20))), CAST(ri.ITEM_ID AS varchar(20)),
       -ri.QTY, -ri.QTY * ri.PRICE, -ri.QTY * ISNULL(ri.AVER_COST, ri.LAST_COST),
       ISNULL(r.TRAN_BARNCH, '') + CAST(r.TRAN_NO AS varchar(20)), ISNULL(it.ITEM_MODEL, ''), N''
FROM R_S_ITEMS ri
JOIN R_S_INVOICE r ON r.S_R_ID = ri.S_R_ID
LEFT JOIN CUSTOMERS c ON c.CUST_ID = r.CUST_ID
LEFT JOIN ITEMS it ON it.ITEM_ID = ri.ITEM_ID
LEFT JOIN STORES st ON st.STORE_ID = ri.STORE_ID
WHERE r.S_R_STATUES NOT IN (0, 2)
