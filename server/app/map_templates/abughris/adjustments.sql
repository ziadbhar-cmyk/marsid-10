SELECT b.BL_ID AS line, b.BL_DATE AS date,
       N'ع-' + ISNULL(b.TRAN_BARNCH, '') + CAST(b.TRAN_NO AS varchar(20)) AS doc_no,
       CASE WHEN c.CUST_EMP = 1 THEN N'موظف' WHEN c.CUST_VENDOR = 1 AND ISNULL(c.CUST_CUSTOM, 0) = 0 THEN N'مورد' ELSE N'عميل' END AS party_type,
       ISNULL(c.CUST_NAME, '') AS party, ISNULL(b.BL_DISC, '') AS description,
       ISNULL(b.BL_DEBIT, 0) AS debit, ISNULL(b.BL_CREDIT, 0) AS credit,
       k.cur AS currency, k.rate AS rate, (ISNULL(b.BL_DEBIT, 0) + ISNULL(b.BL_CREDIT, 0)) / k.rate AS amount_fx
FROM BALANCE_EDIT b
LEFT JOIN CUSTOMERS c ON c.CUST_ID = b.CUST_ID
LEFT JOIN CURRENCY cu ON cu.CURRENCY_ID = b.CURRENCY_ID
CROSS APPLY (SELECT CASE WHEN ISNULL(b.CURRENCY_ID, 0) IN (0, 3) THEN N'' WHEN cu.CURRENCY_DISC LIKE N'%ايوان%' THEN N'يوان' ELSE cu.CURRENCY_DISC END AS cur,
                    CASE WHEN ISNULL(b.CURRENCY_ID, 0) IN (0, 3) THEN 1 ELSE ISNULL(NULLIF(b.RATE, 0), 1) END AS rate) k
WHERE b.BL_STATUES NOT IN (0, 2)
