SELECT CASE WHEN x.CUST_EMP = 1 THEN N'موظف'
            WHEN x.CUST_VENDOR = 1 AND (x.CUST_CUSTOM = 0 OR x.tot < 0) THEN N'مورد'
            ELSE N'عميل' END AS party_type,
       x.CUST_NAME AS party, x.cur AS currency,
       CASE WHEN x.CUST_EMP = 0 AND x.CUST_VENDOR = 1 AND (x.CUST_CUSTOM = 0 OR x.tot < 0) THEN -1 ELSE 1 END * x.bal AS balance,
       CASE WHEN x.CUST_EMP = 0 AND x.CUST_VENDOR = 1 AND (x.CUST_CUSTOM = 0 OR x.tot < 0) THEN -1 ELSE 1 END * x.bal_fx AS balance_fx
FROM (
  SELECT c.CUST_ID, c.CUST_NAME, c.CUST_EMP, c.CUST_VENDOR, c.CUST_CUSTOM, m.cur,
         SUM(m.lyd) AS bal, SUM(m.fx) AS bal_fx,
         SUM(SUM(m.lyd)) OVER (PARTITION BY c.CUST_ID) AS tot
  FROM CUSTOMERS c
  JOIN (
    -- local-currency movements (debit + = they owe us)
    SELECT CUST_ID, N'' AS cur, ISNULL(BL_DEBIT, 0) - ISNULL(BL_CREDIT, 0) AS lyd, ISNULL(BL_DEBIT, 0) - ISNULL(BL_CREDIT, 0) AS fx FROM CUSTOMERS
    UNION ALL
    SELECT i.CUST_ID, N'', si.QTY * si.PRICE, si.QTY * si.PRICE FROM SALE_ITEMS si JOIN SALE_INVOICE i ON i.S_ID = si.S_ID WHERE i.S_STATUES NOT IN (0, 2)
    UNION ALL
    SELECT CUST_ID, N'', -ISNULL(S_DISCOUNT, 0), -ISNULL(S_DISCOUNT, 0) FROM SALE_INVOICE WHERE S_STATUES NOT IN (0, 2)
    UNION ALL
    SELECT r.CUST_ID, N'', -ri.QTY * ri.PRICE, -ri.QTY * ri.PRICE FROM R_S_ITEMS ri JOIN R_S_INVOICE r ON r.S_R_ID = ri.S_R_ID WHERE r.S_R_STATUES NOT IN (0, 2)
    UNION ALL
    SELECT CUST_ID, N'', -T_VALUE, -T_VALUE FROM TAKE WHERE T_STATUES NOT IN (0, 2)
    UNION ALL
    SELECT r.CUST_ID, N'', ri.QTY * ri.PRICE, ri.QTY * ri.PRICE FROM B_R_ITEMS ri JOIN B_R_INVOICE r ON r.B_R_ID = ri.B_R_ID WHERE r.B_R_STATUES NOT IN (0, 2)
    UNION ALL
    SELECT CUST_ID, N'', -(BAISC_SALARY + ISNULL(OVER_TIME, 0) + ISNULL(BONCE, 0) - ISNULL(PENALTY, 0)), -(BAISC_SALARY + ISNULL(OVER_TIME, 0) + ISNULL(BONCE, 0) - ISNULL(PENALTY, 0)) FROM SALARIES WHERE S_STATUES <> 0
    UNION ALL
    -- movements that carry a currency: value stored in local currency, foreign = value / rate
    SELECT g.CUST_ID, k.cur, g.G_VALUE, g.G_VALUE / k.rate
    FROM GIVE g LEFT JOIN CURRENCY cu ON cu.CURRENCY_ID = g.CURRENCY_ID
    CROSS APPLY (SELECT CASE WHEN ISNULL(g.CURRENCY_ID, 0) IN (0, 3) THEN N'' WHEN cu.CURRENCY_DISC LIKE N'%ايوان%' THEN N'يوان' ELSE cu.CURRENCY_DISC END AS cur,
                        CASE WHEN ISNULL(g.CURRENCY_ID, 0) IN (0, 3) THEN 1 ELSE ISNULL(NULLIF(g.RATE, 0), 1) END AS rate) k
    WHERE g.G_STATUES NOT IN (0, 2)
    UNION ALL
    SELECT b.CUST_ID, k.cur, b.BL_DEBIT - b.BL_CREDIT, (b.BL_DEBIT - b.BL_CREDIT) / k.rate
    FROM BALANCE_EDIT b LEFT JOIN CURRENCY cu ON cu.CURRENCY_ID = b.CURRENCY_ID
    CROSS APPLY (SELECT CASE WHEN ISNULL(b.CURRENCY_ID, 0) IN (0, 3) THEN N'' WHEN cu.CURRENCY_DISC LIKE N'%ايوان%' THEN N'يوان' ELSE cu.CURRENCY_DISC END AS cur,
                        CASE WHEN ISNULL(b.CURRENCY_ID, 0) IN (0, 3) THEN 1 ELSE ISNULL(NULLIF(b.RATE, 0), 1) END AS rate) k
    WHERE b.BL_STATUES NOT IN (0, 2)
    UNION ALL
    -- purchase invoice expenses owed to a party (shipping, customs, commissions)
    SELECT e.CUST_ID, N'', -e.EXPENCES_VALUE, -e.EXPENCES_VALUE
    FROM BUY_INVOICE_EXPENCES e JOIN BUY_INVOICE b ON b.B_ID = e.B_ID
    WHERE b.B_STATUES NOT IN (0, 2) AND ISNULL(e.CUST_ID, 0) > 1
    UNION ALL
    -- purchases: Abu Ghris stores the price in local currency; foreign equivalent = local / rate
    SELECT b.CUST_ID, k.cur, -x.fx, -x.fx / k.rate
    FROM BUY_ITEMS bi JOIN BUY_INVOICE b ON b.B_ID = bi.B_ID
    LEFT JOIN CURRENCY cu ON cu.CURRENCY_ID = bi.CURRENCY_ID
    CROSS APPLY (SELECT CASE WHEN ISNULL(bi.CURRENCY_ID, 0) IN (0, 3) THEN N'' WHEN cu.CURRENCY_DISC LIKE N'%ايوان%' THEN N'يوان' ELSE cu.CURRENCY_DISC END AS cur,
                        CASE WHEN ISNULL(bi.CURRENCY_ID, 0) IN (0, 3) THEN 1 ELSE ISNULL(NULLIF(bi.RATE, 0), 1) END AS rate) k
    CROSS APPLY (SELECT bi.QTY * bi.PRICE - ISNULL(b.B_DISCOUNT, 0) * bi.QTY * bi.PRICE
                        / NULLIF((SELECT SUM(z.QTY * z.PRICE) FROM BUY_ITEMS z WHERE z.B_ID = b.B_ID), 0) AS fx) x
    WHERE b.B_STATUES NOT IN (0, 2)
  ) m ON m.CUST_ID = c.CUST_ID
  WHERE c.CUST_ID > 1
  GROUP BY c.CUST_ID, c.CUST_NAME, c.CUST_EMP, c.CUST_VENDOR, c.CUST_CUSTOM, m.cur
) x
WHERE ABS(x.bal) > 0.5 OR ABS(x.bal_fx) > 0.5
