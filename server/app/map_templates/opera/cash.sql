SELECT d.JournalEntryDetailID_PK AS line, d.JEntryDate AS date,
       N'ق-' + CAST(je.JournalEntryNumber AS nvarchar(20)) AS doc_no,
       a.AccountName AS account,
       ISNULL(NULLIF(d.JEntryDescription, ''), ISNULL(je.JournalEntryDecription, '')) AS description,
       CASE WHEN cp.sg IN (N'النقدية', N'المصارف', N'البطاقة والخدمات المصرفية') THEN N'تحويلات داخلية'
            WHEN cp.sg = N'إيرادات النشاط' THEN N'مبيعات نقدية'
            WHEN cp.sg = N'مردودات المبيعات ومسموحاتها' THEN N'مردودات مبيعات'
            WHEN cp.sg = N'المدينون - حسابات الزبائن' THEN CASE WHEN d.DebitAmount > 0 THEN N'تحصيل من زبائن' ELSE N'مدفوعات أخرى' END
            WHEN cp.sg IN (N'الدائنون - حسابات الموردين', N'مشتريات بالطريق') THEN N'دفع لموردين'
            WHEN cp.sg IN (N'السلف', N'العهد') THEN N'سلف موظفين'
            WHEN cp.sg = N'جاري الشركاء' THEN N'جاري الشركاء'
            WHEN cp.sg = N'رأس المال' THEN N'رأس المال'
            WHEN cp.sg IN (N'الاصول الثابتة', N'اصول طويلة الاجل') THEN N'شراء أصول'
            WHEN cp.head = N'المصروفات' THEN cp.name
            WHEN cp.sg IS NULL THEN N'رصيد افتتاحي وتسويات'
            ELSE cp.sg END AS category,
       ISNULL(cp.name, '') AS party,
       d.DebitAmount AS amount_in, d.CreditAmount AS amount_out,
       N'' AS currency, 1 AS rate, d.DebitAmount + d.CreditAmount AS amount_fx,
       CASE WHEN pv.PaymentMethodTypeID_FK = 101 THEN N'صك'
            WHEN sga.AccountSubGroupCaption IN (N'المصارف', N'البطاقة والخدمات المصرفية') THEN N'مصرف'
            ELSE N'نقدي' END AS [x_طريقة الدفع],
       ISNULL(jt.JEntryType_Caption, '') AS [x_نوع القيد]
FROM Financial.Data_JournalEntryDetails d
JOIN Financial.Data_JournalEntries je ON je.JournalEntryID_PK = d.JournalEntryID_FK AND je.IsPosted = 1
JOIN Financial.Data_Accounts a ON a.AccountID_PK = d.AccountID_FK
JOIN Financial.RefAccountSubGroups sga ON sga.AccountSubGroupID_PK = a.AccountSubGroupID_FK
LEFT JOIN Financial.RefJournalEntryTypes jt ON jt.JEntryType_ID_PK = je.JournalEntryTypeID_FK
LEFT JOIN Financial.Data_PaymentVouchers pv ON pv.JournalEntryID_FK = je.JournalEntryID_PK
OUTER APPLY (
  SELECT TOP 1 a2.AccountName AS name, sg2.AccountSubGroupCaption AS sg, h2.AccountHeadCaption AS head
  FROM Financial.Data_JournalEntryDetails d2
  JOIN Financial.Data_Accounts a2 ON a2.AccountID_PK = d2.AccountID_FK
  LEFT JOIN Financial.RefAccountSubGroups sg2 ON sg2.AccountSubGroupID_PK = a2.AccountSubGroupID_FK
  LEFT JOIN Financial.RefAccountGroups g2 ON g2.AccountGroupID_PK = sg2.AccountGroupID_FK
  LEFT JOIN Financial.RefAccountHeads h2 ON h2.AccountHeadID_PK = g2.AccountHeadID_FK
  WHERE d2.JournalEntryID_FK = d.JournalEntryID_FK AND d2.JournalEntryDetailID_PK <> d.JournalEntryDetailID_PK
    AND (CASE WHEN d.DebitAmount > 0 THEN d2.CreditAmount ELSE d2.DebitAmount END) > 0
  ORDER BY d2.CreditAmount + d2.DebitAmount DESC
) cp
WHERE sga.AccountSubGroupCaption IN (N'النقدية', N'المصارف', N'البطاقة والخدمات المصرفية')
  AND (d.DebitAmount <> 0 OR d.CreditAmount <> 0)
