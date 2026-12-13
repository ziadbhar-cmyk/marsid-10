SELECT bi.B_ITEM_ID AS line, b.B_DATE AS date, 'B' + CAST(b.B_ID AS varchar(20)) AS doc_no,
       ISNULL(st.STORE_NAME, '') AS branch, ISNULL(c.CUST_NAME, '') AS supplier, N'بضاعة' AS kind,
       ISNULL(it.ITEM_NAME + CASE WHEN ISNULL(it.ITEM_MODEL, '') <> '' AND CHARINDEX(it.ITEM_MODEL, it.ITEM_NAME) = 0 THEN ' [' + it.ITEM_MODEL + ']' ELSE '' END, CAST(bi.ITEM_ID AS varchar(20))) AS item, CAST(bi.ITEM_ID AS varchar(20)) AS item_code, bi.QTY AS qty,
       CASE WHEN ISNULL(bi.CURRENCY_ID, 0) IN (0, 3) THEN N'' WHEN cu.CURRENCY_DISC LIKE N'%ايوان%' THEN N'يوان' ELSE cu.CURRENCY_DISC END AS currency,
       CASE WHEN ISNULL(bi.CURRENCY_ID, 0) IN (0, 3) THEN 1 ELSE ISNULL(NULLIF(bi.RATE, 0), 1) END AS rate,
       x.fx / CASE WHEN ISNULL(bi.CURRENCY_ID, 0) IN (0, 3) THEN 1 ELSE ISNULL(NULLIF(bi.RATE, 0), 1) END AS amount_fx,
       x.fx AS amount,
       ISNULL(b.TRAN_BARNCH, '') + CAST(b.TRAN_NO AS varchar(20)) AS [x_رقم الفاتورة في المنظومة],
       ISNULL(b.S_REF_NO, '') AS [x_مرجع المورد], ISNULL(b.S_NOTE, '') AS [x_ملاحظات],
       ISNULL(it.ITEM_MODEL, '') AS [x_الموديل], ISNULL(un.UNIT_DISC, '') AS [x_الوحدة], ISNULL(bi.BARCODE, '') AS [x_الباركود],
       ISNULL(c1.CAT1_NAME, '') AS [x_التصنيف], ISNULL(it.PLACE, '') AS [x_الموقع],
       it.AVER_COST AS [x_متوسط التكلفة الحالي], it.LAST_COST AS [x_آخر تكلفة]
FROM BUY_ITEMS bi
JOIN BUY_INVOICE b ON b.B_ID = bi.B_ID
-- the price is in local currency (the rate only gives the foreign equivalent)
CROSS APPLY (SELECT bi.QTY * bi.PRICE - ISNULL(b.B_DISCOUNT, 0) * bi.QTY * bi.PRICE
                    / NULLIF((SELECT SUM(z.QTY * z.PRICE) FROM BUY_ITEMS z WHERE z.B_ID = b.B_ID), 0) AS fx) x
LEFT JOIN CURRENCY cu ON cu.CURRENCY_ID = bi.CURRENCY_ID
LEFT JOIN CUSTOMERS c ON c.CUST_ID = b.CUST_ID
LEFT JOIN ITEMS it ON it.ITEM_ID = bi.ITEM_ID
LEFT JOIN UNITS un ON un.UNIT_ID = bi.UNIT_ID
LEFT JOIN CATEGORY1 c1 ON c1.CAT1_ID = it.CAT1_ID
LEFT JOIN STORES st ON st.STORE_ID = bi.STORE_ID
WHERE b.B_STATUES NOT IN (0, 2)
UNION ALL
SELECT 100000000 + ri.B_R_ITEM_ID, r.B_R_DATE, 'BR' + CAST(r.B_R_ID AS varchar(20)),
       ISNULL(st.STORE_NAME, ''), ISNULL(c.CUST_NAME, ''), N'بضاعة',
       ISNULL(it.ITEM_NAME + CASE WHEN ISNULL(it.ITEM_MODEL, '') <> '' AND CHARINDEX(it.ITEM_MODEL, it.ITEM_NAME) = 0 THEN ' [' + it.ITEM_MODEL + ']' ELSE '' END, CAST(ri.ITEM_ID AS varchar(20))), CAST(ri.ITEM_ID AS varchar(20)), -ri.QTY,
       N'', 1, -ri.QTY * ri.PRICE, -ri.QTY * ri.PRICE,
       N'', N'', N'', ISNULL(it.ITEM_MODEL, ''), N'', N'', N'', ISNULL(it.PLACE, ''), it.AVER_COST, it.LAST_COST
FROM B_R_ITEMS ri
JOIN B_R_INVOICE r ON r.B_R_ID = ri.B_R_ID
LEFT JOIN CUSTOMERS c ON c.CUST_ID = r.CUST_ID
LEFT JOIN ITEMS it ON it.ITEM_ID = ri.ITEM_ID
LEFT JOIN STORES st ON st.STORE_ID = ri.STORE_ID
WHERE r.B_R_STATUES NOT IN (0, 2)
UNION ALL
-- purchase invoice expenses (shipping, customs, commissions...), in local currency; party = who is owed, if recorded
SELECT 200000000 + e.B_EXPENCES_ID, b.B_DATE, 'B' + CAST(b.B_ID AS varchar(20)),
       N'', CASE WHEN ISNULL(e.CUST_ID, 0) > 1 THEN ISNULL(c.CUST_NAME, '') ELSE N'' END, N'مصاريف شراء',
       N'مصاريف: ' + ISNULL(x.EXPENSE_DISC, N'أخرى') + CASE WHEN ISNULL(e.B_EXPENCES_DISC, '') <> '' THEN N' — ' + e.B_EXPENCES_DISC ELSE N'' END, NULL, 0,
       N'', 1, e.EXPENCES_VALUE, e.EXPENCES_VALUE,
       ISNULL(b.TRAN_BARNCH, '') + CAST(b.TRAN_NO AS varchar(20)), ISNULL(b.S_REF_NO, ''), ISNULL(b.S_NOTE, ''), N'', N'', N'', N'', N'', NULL, NULL
FROM BUY_INVOICE_EXPENCES e
JOIN BUY_INVOICE b ON b.B_ID = e.B_ID
LEFT JOIN CUSTOMERS c ON c.CUST_ID = e.CUST_ID
LEFT JOIN EXPENCES x ON x.EXPENCES_ID = e.EXPENCES_ID
WHERE b.B_STATUES NOT IN (0, 2) AND ISNULL(e.EXPENCES_VALUE, 0) <> 0
