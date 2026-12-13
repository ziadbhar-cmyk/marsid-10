SELECT it.SalesInvoiceItemID_PK AS line, i.SalesInvoiceDate AS date,
       CASE WHEN i.DocumentTypeID_FK IN (2, 16) THEN 'R' ELSE 'A' END + CAST(i.SalesInvoiceID_PK AS varchar(20)) AS doc_no,
       ISNULL(b.BranchName, '') AS branch,
       COALESCE(NULLIF(c.CustomerName, ''), NULLIF(i.CashCustomerName, ''), N'زبون نقدي') AS customer,
       ISNULL(p.ProductCode, '') AS item_code,
       ISNULL(p.ProductName, CAST(it.ProductID_FK AS varchar(20))) AS item,
       it.QYT * ISNULL(NULLIF(it.UnitBaseQYT, 0), 1) AS qty,
       it.SubTotal - ISNULL(it.DiscountAmount, 0) AS amount,
       it.QYT * ISNULL(it.UnitCost, 0) AS cost,
       ISNULL(py.pay, N'') AS [x_دفع],
       CAST(i.InvoiceNumber AS nvarchar(40)) AS [x_رقم الفاتورة في المنظومة],
       ISNULL(l.LocationName, '') AS [x_المخزن],
       ISNULL(i.CreatedByUserName, '') AS [x_الكاشير]
FROM SALES.Data_SalesInvoiceItems it
JOIN SALES.Data_SalesInvoices i ON i.SalesInvoiceID_PK = it.SalesInvoiceID_FK
LEFT JOIN Inventory.Data_Products p ON p.ProductID_PK = it.ProductID_FK
LEFT JOIN SALES.Data_Customers c ON c.CustomerID_PK = i.CustomerID_FK
LEFT JOIN MyCompany.Config_Branchs b ON b.BranchID_PK = i.BranchID_FK
LEFT JOIN MyCompany.Config_BranchLocations l ON l.LocationID_PK = i.LocationID_FK
LEFT JOIN (
  SELECT x.SalesInvoiceID_FK AS sid,
         STUFF((SELECT ';' + m.PaymentMethodCaption + ':' + CONVERT(varchar(30), SUM(pp.LocCurrencyPaymentAmount))
                FROM SALES.Data_SalesInvoicePayments pp
                JOIN MyCompany.RefPaymentMethods m ON m.PaymentMethodID_PK = pp.PaymentMethodID_FK
                WHERE pp.SalesInvoiceID_FK = x.SalesInvoiceID_FK
                GROUP BY m.PaymentMethodCaption
                FOR XML PATH(''), TYPE).value('.', 'nvarchar(max)'), 1, 1, '') AS pay
  FROM SALES.Data_SalesInvoicePayments x
  GROUP BY x.SalesInvoiceID_FK
) py ON py.sid = i.SalesInvoiceID_PK
WHERE i.SalesInvoiceStateID_FK IN (200, 300) AND i.DocumentTypeID_FK IN (1, 2, 15, 16, 17)
