SELECT d.JournalEntryDetailID_PK AS line, d.JEntryDate AS date,
       N'ق-' + CAST(je.JournalEntryNumber AS nvarchar(20)) AS doc_no,
       ISNULL(cc.CostCenterName, '') AS branch,
       a.AccountName AS category,
       ISNULL(NULLIF(d.JEntryDescription, ''), ISNULL(je.JournalEntryDecription, '')) AS description,
       d.DebitAmount - d.CreditAmount AS amount,
       sg.AccountSubGroupCaption AS [x_البند الرئيسي]
FROM Financial.Data_JournalEntryDetails d
JOIN Financial.Data_JournalEntries je ON je.JournalEntryID_PK = d.JournalEntryID_FK AND je.IsPosted = 1
JOIN Financial.Data_Accounts a ON a.AccountID_PK = d.AccountID_FK
JOIN Financial.RefAccountSubGroups sg ON sg.AccountSubGroupID_PK = a.AccountSubGroupID_FK
JOIN Financial.RefAccountGroups g ON g.AccountGroupID_PK = sg.AccountGroupID_FK
JOIN Financial.RefAccountHeads h ON h.AccountHeadID_PK = g.AccountHeadID_FK
LEFT JOIN Financial.RefCostCenters cc ON cc.CostCenterID_PK = d.CostCenterID_FK
WHERE h.AccountHeadCaption = N'المصروفات' AND d.DebitAmount - d.CreditAmount <> 0
