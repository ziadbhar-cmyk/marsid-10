SELECT it.PurchaseInvoiceItemID_PK AS line, h.InvoiceDate AS date,
       CASE WHEN h.DocumentTypeID_FK = 6 THEN 'BR' ELSE 'B' END + CAST(h.InvoiceID_PK AS varchar(20)) AS doc_no,
       ISNULL(b.BranchName, '') AS branch, ISNULL(s.SupplierName, '') AS supplier, N'بضاعة' AS kind,
       ISNULL(p.ProductCode, '') AS item_code, ISNULL(p.ProductName, CAST(it.ProductID_FK AS varchar(20))) AS item,
       it.QYT * ISNULL(NULLIF(it.UnitBaseQYT, 0), 1) AS qty,
       it.LocCurrencySubTotal - ISNULL(it.LocCurrencyDiscountAmount, 0) AS amount,
       CASE WHEN ISNULL(h.InvoiceCurrencyID_FK, 100) = 100 THEN N'' ELSE ISNULL(cu.CurrencyName, N'') END AS currency,
       it.SubTotal - ISNULL(it.DiscountAmount, 0) AS amount_fx,
       ISNULL(NULLIF(h.CurrencyXchangeRate, 0), 1) AS rate,
       CAST(h.InvoiceNumber AS nvarchar(40)) AS [x_رقم الفاتورة في المنظومة],
       ISNULL(h.Notes, '') AS [x_ملاحظات], ISNULL(l.LocationName, '') AS [x_المخزن]
FROM Purchase.Data_PurchaseInvoiceItems it
JOIN Purchase.Data_PurchaseInvoices h ON h.InvoiceID_PK = it.InvoiceID_FK
LEFT JOIN Inventory.Data_Products p ON p.ProductID_PK = it.ProductID_FK
LEFT JOIN Purchase.Data_Suppliers s ON s.SupplierID_PK = h.SupplierID_FK
LEFT JOIN MyCompany.Config_Branchs b ON b.BranchID_PK = h.BranchID_FK
LEFT JOIN MyCompany.Config_BranchLocations l ON l.LocationID_PK = h.LocationID_FK
LEFT JOIN MyCompany.RefCurrencies cu ON cu.CurrencyID_PK = h.InvoiceCurrencyID_FK
WHERE h.PurchaseInvoiceStateID_PK IN (200, 300) AND h.DocumentTypeID_FK IN (3, 6)
