SELECT ISNULL(p.ProductCode, '') AS item_code, p.ProductName AS item, ISNULL(l.LocationName, '') AS warehouse,
       SUM(pi.StockOnHand) AS qty, SUM(pi.StockOnHand * ISNULL(u.UomCost, 0)) AS value
FROM Inventory.Data_ProductInventories pi
JOIN Inventory.Data_Products p ON p.ProductID_PK = pi.ProductID_FK
LEFT JOIN MyCompany.Config_BranchLocations l ON l.LocationID_PK = pi.LocationID_FK
LEFT JOIN (SELECT ProductID_FK, MAX(UomCost) AS UomCost FROM Inventory.Data_ProductUOMs
           WHERE BaseUnitQYT = 1 GROUP BY ProductID_FK) u ON u.ProductID_FK = pi.ProductID_FK
WHERE pi.StockOnHand <> 0
GROUP BY p.ProductCode, p.ProductName, l.LocationName
