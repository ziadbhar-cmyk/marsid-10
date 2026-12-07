SELECT g.G_ID AS line, g.G_DATE AS date, 'G' + CAST(g.G_ID AS varchar(20)) AS doc_no,
       ISNULL(b.BANK_NAME, '') AS branch, e.EXPENSE_DISC AS category,
       ISNULL(g.G_DISC, '') AS description, g.G_VALUE AS amount
FROM GIVE g
JOIN EXPENCES e ON e.EXPENCES_ID = g.EXPENCES_ID
LEFT JOIN BANKS b ON b.BANK_ID = g.BANK_ID
WHERE g.G_STATUES IN (1, 2) AND g.EXPENCES_ID > 0 AND g.EXPENCES_ID <> 14
