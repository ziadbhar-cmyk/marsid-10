SELECT bi.B_ITEM_ID AS line, b.B_DATE AS date, 'B' + CAST(b.B_ID AS varchar(20)) AS doc_no,
       ISNULL(st.STORE_NAME, '') AS branch, ISNULL(c.CUST_NAME, '') AS supplier, N'بضاعة' AS kind,
       ISNULL(it.ITEM_NAME, CAST(bi.ITEM_ID AS varchar(20))) AS item, bi.QTY AS qty,
       CASE WHEN ISNULL(bi.CURRENCY_ID, 0) IN (0, 3) THEN N'' WHEN cu.CURRENCY_DISC LIKE N'%ايوان%' THEN N'يوان' ELSE cu.CURRENCY_DISC END AS currency,
       CASE WHEN ISNULL(bi.CURRENCY_ID, 0) IN (0, 3) THEN 1 ELSE ISNULL(NULLIF(bi.RATE, 0), 1) END AS rate,
       x.fx / CASE WHEN ISNULL(bi.CURRENCY_ID, 0) IN (0, 3) THEN 1 ELSE ISNULL(NULLIF(bi.RATE, 0), 1) END AS amount_fx,
       x.fx AS amount
FROM BUY_ITEMS bi
JOIN BUY_INVOICE b ON b.B_ID = bi.B_ID
-- the price is in local currency (the rate only gives the foreign equivalent)
CROSS APPLY (SELECT bi.QTY * bi.PRICE - ISNULL(b.B_DISCOUNT, 0) * bi.QTY * bi.PRICE
                    / NULLIF((SELECT SUM(z.QTY * z.PRICE) FROM BUY_ITEMS z WHERE z.B_ID = b.B_ID), 0) AS fx) x
LEFT JOIN CURRENCY cu ON cu.CURRENCY_ID = bi.CURRENCY_ID
LEFT JOIN CUSTOMERS c ON c.CUST_ID = b.CUST_ID
LEFT JOIN ITEMS it ON it.ITEM_ID = bi.ITEM_ID
LEFT JOIN STORES st ON st.STORE_ID = bi.STORE_ID
WHERE b.B_STATUES IN (1, 2)
UNION ALL
SELECT 100000000 + ri.B_R_ITEM_ID, r.B_R_DATE, 'BR' + CAST(r.B_R_ID AS varchar(20)),
       ISNULL(st.STORE_NAME, ''), ISNULL(c.CUST_NAME, ''), N'بضاعة',
       ISNULL(it.ITEM_NAME, CAST(ri.ITEM_ID AS varchar(20))), -ri.QTY,
       N'', 1, -ri.QTY * ri.PRICE, -ri.QTY * ri.PRICE
FROM B_R_ITEMS ri
JOIN B_R_INVOICE r ON r.B_R_ID = ri.B_R_ID
LEFT JOIN CUSTOMERS c ON c.CUST_ID = r.CUST_ID
LEFT JOIN ITEMS it ON it.ITEM_ID = ri.ITEM_ID
LEFT JOIN STORES st ON st.STORE_ID = ri.STORE_ID
WHERE r.B_R_STATUES IN (1, 2)
UNION ALL
-- purchase invoice expenses (shipping, customs, commissions...), in local currency; party = who is owed, if recorded
SELECT 200000000 + e.B_EXPENCES_ID, b.B_DATE, 'B' + CAST(b.B_ID AS varchar(20)),
       N'', CASE WHEN ISNULL(e.CUST_ID, 0) > 1 THEN ISNULL(c.CUST_NAME, '') ELSE N'' END, N'مصاريف شراء',
       N'مصاريف: ' + ISNULL(x.EXPENSE_DISC, N'أخرى') + CASE WHEN ISNULL(e.B_EXPENCES_DISC, '') <> '' THEN N' — ' + e.B_EXPENCES_DISC ELSE N'' END, 0,
       N'', 1, e.EXPENCES_VALUE, e.EXPENCES_VALUE
FROM BUY_INVOICE_EXPENCES e
JOIN BUY_INVOICE b ON b.B_ID = e.B_ID
LEFT JOIN CUSTOMERS c ON c.CUST_ID = e.CUST_ID
LEFT JOIN EXPENCES x ON x.EXPENCES_ID = e.EXPENCES_ID
WHERE b.B_STATUES IN (1, 2) AND ISNULL(e.EXPENCES_VALUE, 0) <> 0
