SELECT CASE WHEN sg.AccountSubGroupCaption = N'المدينون - حسابات الزبائن' THEN N'عميل'
            WHEN sg.AccountSubGroupCaption = N'الدائنون - حسابات الموردين' THEN N'مورد'
            ELSE N'موظف' END AS party_type,
       a.AccountName + CASE WHEN COUNT(*) OVER (PARTITION BY a.AccountName) > 1 THEN N' (' + a.AccountNumber + N')' ELSE N'' END AS party,
       CASE WHEN sg.AccountSubGroupCaption = N'الدائنون - حسابات الموردين' THEN -x.bal ELSE x.bal END AS balance
FROM Financial.Data_Accounts a
JOIN Financial.RefAccountSubGroups sg ON sg.AccountSubGroupID_PK = a.AccountSubGroupID_FK
JOIN (SELECT d.AccountID_FK, SUM(d.DebitAmount - d.CreditAmount) AS bal
      FROM Financial.Data_JournalEntryDetails d
      JOIN Financial.Data_JournalEntries je ON je.JournalEntryID_PK = d.JournalEntryID_FK AND je.IsPosted = 1
      GROUP BY d.AccountID_FK) x ON x.AccountID_FK = a.AccountID_PK
WHERE sg.AccountSubGroupCaption IN (N'المدينون - حسابات الزبائن', N'الدائنون - حسابات الموردين', N'السلف', N'العهد')
  AND ABS(x.bal) > 0.5
