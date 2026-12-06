import pyodbc, sys, base64, json, datetime, decimal, subprocess
db = sys.argv[1]
sql = base64.b64decode(sys.argv[2]).decode("utf-8")
cn = pyodbc.connect("DRIVER={ODBC Driver 11 for SQL Server};SERVER=.\\ABOGHRISSQL;Trusted_Connection=yes;DATABASE=master")
c = cn.cursor(); c.execute("USE [" + db + "]")
out = []
for i, q in enumerate([s for s in sql.split(";;") if s.strip()]):
    try:
        c.execute(q)
        cols = [d[0] for d in c.description]
        rows = [[(v.isoformat() if isinstance(v, (datetime.date, datetime.datetime)) else float(v) if isinstance(v, decimal.Decimal) else v) for v in r] for r in c.fetchmany(400)]
        out.append({"q": i, "cols": cols, "rows": rows})
    except Exception as e:
        out.append({"q": i, "err": str(e)})
open(r"C:\MarsadAgent_Shop\out.json", "w", encoding="utf-8").write(json.dumps(out, ensure_ascii=False, default=str))
print("done", [len(o.get("rows", [])) if "rows" in o else o["err"][:80] for o in out])
