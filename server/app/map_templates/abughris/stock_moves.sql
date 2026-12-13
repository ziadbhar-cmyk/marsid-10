SELECT x.line, x.date, x.doc_no, x.kind, ISNULL(st.STORE_NAME, '') AS warehouse,
       it.ITEM_NAME + CASE WHEN ISNULL(it.ITEM_MODEL, '') <> '' AND CHARINDEX(it.ITEM_MODEL, it.ITEM_NAME) = 0 THEN ' [' + it.ITEM_MODEL + ']' ELSE '' END AS item,
       CAST(x.ITEM_ID AS varchar(20)) AS item_code, x.qty, x.cost
FROM (
  SELECT 100000000 + bi.B_ITEM_ID AS line, b.B_DATE AS date, 'B' + CAST(b.B_ID AS varchar(20)) AS doc_no, N'شراء' AS kind, bi.ITEM_ID, bi.STORE_ID,
         bi.QTY * ISNULL(NULLIF(bi.UNIT_QTY, 0), 1) AS qty,
         (bi.QTY * bi.PRICE - ISNULL(b.B_DISCOUNT, 0) * bi.QTY * bi.PRICE / NULLIF((SELECT SUM(z.QTY * z.PRICE) FROM BUY_ITEMS z WHERE z.B_ID = b.B_ID), 0)) AS cost
  FROM BUY_ITEMS bi JOIN BUY_INVOICE b ON b.B_ID = bi.B_ID WHERE b.B_STATUES NOT IN (0, 2)
  UNION ALL
  SELECT 200000000 + ri.B_R_ITEM_ID, r.B_R_DATE, 'BR' + CAST(r.B_R_ID AS varchar(20)), N'مرتجع شراء', ri.ITEM_ID, ri.STORE_ID,
         -ri.QTY * ISNULL(NULLIF(ri.UNIT_QTY, 0), 1), -ri.QTY * ri.PRICE
  FROM B_R_ITEMS ri JOIN B_R_INVOICE r ON r.B_R_ID = ri.B_R_ID WHERE r.B_R_STATUES NOT IN (0, 2)
  UNION ALL
  SELECT 300000000 + si.S_ITEM_ID, i.S_DATE, 'A' + CAST(i.S_ID AS varchar(20)), N'بيع', si.ITEM_ID, si.STORE_ID,
         -si.QTY * ISNULL(NULLIF(si.UNIT_QTY, 0), 1), -si.QTY * ISNULL(si.AVER_COST, si.LAST_COST)
  FROM SALE_ITEMS si JOIN SALE_INVOICE i ON i.S_ID = si.S_ID WHERE i.S_STATUES NOT IN (0, 2)
  UNION ALL
  SELECT 400000000 + ri.S_R_ITEM_ID, r.S_R_DATE, 'R' + CAST(r.S_R_ID AS varchar(20)), N'مرتجع بيع', ri.ITEM_ID, ri.STORE_ID,
         ri.QTY * ISNULL(NULLIF(ri.UNIT_QTY, 0), 1), ri.QTY * ISNULL(ri.AVER_COST, ri.LAST_COST)
  FROM R_S_ITEMS ri JOIN R_S_INVOICE r ON r.S_R_ID = ri.S_R_ID WHERE r.S_R_STATUES NOT IN (0, 2)
  UNION ALL
  SELECT 500000000 + sp.SP_ITEM_ID, s.SP_DATE, 'SP' + CAST(s.SP_ID AS varchar(20)), N'تالف', sp.ITEM_ID, sp.STORE_ID,
         -sp.QTY * ISNULL(NULLIF(sp.UNIT_QTY, 0), 1), -sp.QTY * ISNULL(sp.AVER_COST, sp.LAST_COST)
  FROM SPOIL_ITEMS sp JOIN SPOIL_INVOICE s ON s.SP_ID = sp.SP_ID WHERE s.SP_STATUES NOT IN (0, 2)
  UNION ALL
  SELECT 600000000 + j.ITEMS_JARED_ID, ji.J_DATE, 'J' + CAST(ji.J_ID AS varchar(20)), N'جرد', j.ITEM_ID, j.STORE_ID,
         j.QTY * ISNULL(NULLIF(j.UNIT_QTY, 0), 1), j.QTY * ISNULL(j.PRICE, 0)
  FROM JARED_ITEMS j JOIN JARED_INVOICE ji ON ji.J_ID = j.J_ID WHERE ji.J_STATUES NOT IN (0, 2)
) x
JOIN ITEMS it ON it.ITEM_ID = x.ITEM_ID
LEFT JOIN STORES st ON st.STORE_ID = x.STORE_ID
