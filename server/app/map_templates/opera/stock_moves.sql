SELECT t.TransactionID_PK AS line, t.TransactionDate AS date,
       ISNULL(NULLIF(t.TransactionCode, ''), CAST(t.TransSourceReference AS varchar(20))) AS doc_no,
       CASE t.TransSourceID_FK WHEN 1 THEN N'شراء' WHEN 2 THEN N'بيع' WHEN 3 THEN N'جرد' WHEN 4 THEN N'مرتجع بيع'
            WHEN 5 THEN N'مرتجع شراء' WHEN 6 THEN N'تالف' WHEN 10 THEN N'تحويل' WHEN 11 THEN N'إلغاء تسليم مبيعات'
            WHEN 12 THEN N'إلغاء استلام مشتريات' WHEN 13 THEN N'إنتاج' ELSE ISNULL(ts.TransSourceCaption, N'أخرى') END AS kind,
       ISNULL(l.LocationName, '') AS warehouse,
       ISNULL(p.ProductCode, '') AS item_code, ISNULL(p.ProductName, CAST(t.ProductID_FK AS varchar(20))) AS item,
       t.TransactionQYT * ISNULL(u.BaseUnitQYT, 1) AS qty,
       t.TransactionQYT * ISNULL(t.UnitCost, 0) AS cost
FROM Inventory.Data_InventoryTransactions t
LEFT JOIN Inventory.Data_Products p ON p.ProductID_PK = t.ProductID_FK
LEFT JOIN Inventory.RefTransactionSources ts ON ts.TransSourceID_PK = t.TransSourceID_FK
LEFT JOIN MyCompany.Config_BranchLocations l ON l.LocationID_PK = t.LocationID_FK
LEFT JOIN Inventory.Data_ProductUOMs u ON u.ProductID_FK = t.ProductID_FK AND u.UomID_FK = t.UnitID_FK
WHERE t.TransactionQYT <> 0
