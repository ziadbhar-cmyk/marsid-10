"""The system reader: understands an unknown accounting database from its schema and samples.

Given the tables the agent discovered (names, columns, row counts and a few sample rows), it
1. recognises a system it has seen before by its fingerprint (the set of table names),
2. classifies every table (sales invoices, their lines, items, customers, cash, currencies…)
   from the shape of its columns and data, not only from names,
3. finds the links between tables (header ↔ lines, lines ↔ items, invoices ↔ parties),
4. drafts the SELECT for each Marsad dataset, and
5. writes the checks that prove a draft right before it is used (row counts, totals vs header totals).

Everything is rules and statistics: no paid service is needed.
"""
import re
from collections import defaultdict
from datetime import datetime

# ------------------------------------------------------------------ words

def tokens(name):
    """'SALE_INVOICE' → ['sale','invoice']; 'InvoiceLines' → ['invoice','lines']; Arabic kept whole."""
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(name))
    s = re.sub(r"[^0-9A-Za-z؀-ۿ]+", " ", s).lower()
    out = []
    for t in s.split():
        t = re.sub(r"\d+$", "", t)
        if t:
            out.append(t)
    return out


def has(tok, *words):
    return any(w == t or (len(w) > 3 and t.startswith(w)) for t in tok for w in words)


# table name words → role hints
SALE = ("sale", "sales", "sell", "sold", "pos", "مبيعات", "بيع", "s")
BUY = ("buy", "purchase", "purch", "pur", "supply", "مشتريات", "شراء")
RET = ("return", "ret", "r", "refund", "مرتجع", "مردود")
INV = ("invoice", "inv", "bill", "order", "فاتورة", "فواتير")
LINE = ("item", "items", "line", "lines", "detail", "details", "det", "dtl", "row", "rows", "تفاصيل")
ITEMW = ("item", "items", "product", "products", "goods", "material", "materials", "article", "sku", "صنف", "أصناف", "اصناف")
CUST = ("customer", "customers", "cust", "client", "clients", "زبون", "زبائن", "عميل", "عملاء")
SUPP = ("supplier", "suppliers", "supp", "vendor", "vendors", "مورد", "موردين")
PARTY = ("account", "accounts", "party", "parties", "partner", "partners", "contact", "contacts", "حساب", "حسابات")
CASH = ("cash", "box", "safe", "treasury", "receipt", "receipts", "payment", "payments", "voucher", "vouchers", "give", "take",
        "خزينة", "قبض", "صرف", "سند")
STORE = ("store", "stores", "warehouse", "warehouses", "branch", "branches", "مخزن", "مخازن", "فرع")
CURR = ("currency", "currencies", "curr", "عملة", "عملات")
UNIT = ("unit", "units", "uom", "وحدة", "وحدات")
CAT = ("category", "categories", "cat", "group", "groups", "family", "تصنيف", "مجموعة")
STOCKW = ("stock", "balance", "inventory", "onhand", "qtyonhand", "رصيد", "مخزون")
EXPW = ("expense", "expenses", "expences", "cost", "costs", "charges", "مصاريف", "مصروف")
ADJW = ("edit", "adjust", "adjustment", "adjustments", "journal", "تعديل", "قيد")

# column name words → meaning
C_DATE = ("date", "dt", "day", "time", "تاريخ")
C_QTY = ("qty", "quantity", "quant", "count", "كمية")
C_PRICE = ("price", "rate_price", "unitprice", "سعر")
C_AMT = ("amount", "total", "value", "sum", "net", "gross", "val", "مبلغ", "قيمة", "اجمالي", "إجمالي")
C_COST = ("cost", "aver", "avg", "average", "last", "تكلفة")
C_DISC = ("discount", "disc", "خصم")
C_NAME = ("name", "desc", "description", "title", "اسم", "بيان")
C_CUR = ("currency", "curr", "cur", "عملة")
C_RATE = ("rate", "exchange", "fx", "سعر_الصرف")
C_STATUS = ("status", "statues", "state", "posted", "approved", "deleted", "cancel", "حالة")
C_DEBIT = ("debit", "dr", "مدين")
C_CREDIT = ("credit", "cr", "دائن")
C_IN = ("in", "income", "receipt", "received", "قبض")
C_OUT = ("out", "outcome", "paid", "payment", "صرف")
C_MODEL = ("model", "موديل")
C_BARCODE = ("barcode", "bar", "باركود")


def is_key(col):
    t = tokens(col)
    return bool(t) and (t[-1] in ("id", "no", "num", "number", "code", "key", "رقم", "كود") or col.lower().endswith("id"))


def looks_date(v):
    if v is None:
        return False
    s = str(v)
    return bool(re.match(r"^\d{4}-\d{2}-\d{2}", s) or re.match(r"^\d{1,2}/\d{1,2}/\d{4}", s))


def looks_num(v):
    try:
        float(str(v).replace(",", ""))
        return True
    except (TypeError, ValueError):
        return False


def looks_text(v):
    return v is not None and not looks_num(v) and not looks_date(v) and len(str(v).strip()) > 1


# ------------------------------------------------------------------ columns

def col_profile(t):
    """Meaning of each column of one table, from its name, type and samples."""
    sample = t.get("sample") or []
    out = {}
    for c in t.get("columns", []):
        n = c["name"]
        tok = tokens(n)
        ty = (c.get("type") or "").lower()
        vals = [r.get(n) for r in sample if r.get(n) not in (None, "", "None")]
        p = {"name": n, "tok": tok, "key": is_key(n),
             "date": bool(has(tok, *C_DATE) or "date" in ty or "time" in ty or (vals and all(looks_date(v) for v in vals))),
             "num": bool(any(x in ty for x in ("int", "dec", "num", "money", "float", "double", "real")) or (vals and all(looks_num(v) for v in vals))),
             "text": bool(any(x in ty for x in ("char", "text", "string")) or (vals and any(looks_text(v) for v in vals)))}
        p["qty"] = has(tok, *C_QTY) and not p["date"]
        p["price"] = has(tok, *C_PRICE) and not has(tok, *C_COST) and not p["date"]
        p["amt"] = has(tok, *C_AMT) and not p["date"] and not p["key"]
        p["cost"] = has(tok, *C_COST) and not p["date"] and not p["key"]
        p["disc"] = has(tok, *C_DISC) and not p["date"]
        p["label"] = has(tok, *C_NAME) and not p["key"]
        p["cur"] = has(tok, *C_CUR) and not has(tok, *C_RATE)
        p["rate"] = has(tok, *C_RATE) and not p["key"]
        p["status"] = has(tok, *C_STATUS)
        p["debit"], p["credit"] = has(tok, *C_DEBIT), has(tok, *C_CREDIT)
        p["model"], p["barcode"] = has(tok, *C_MODEL), has(tok, *C_BARCODE)
        out[n] = p
    return out


def first(cols, *flags, avoid=()):
    for n, p in cols.items():
        if all(p.get(f) for f in flags) and not any(p.get(a) for a in avoid):
            return n
    return None


# ------------------------------------------------------------------ fingerprint

def fingerprint(tables):
    return {t["name"].upper() for t in tables}


def match_known(tables, known):
    """Best known system for this schema: [(key, label, score)] with score = share of the template's tables present."""
    have = fingerprint(tables)
    out = []
    for key, (label, need) in known.items():
        need = {n.upper() for n in need}
        if need:
            score = len(need & have) / len(need)
            out.append((key, label, round(score, 3), sorted(need - have)))
    return sorted(out, key=lambda x: -x[2])


def tables_in_sql(sql):
    return {m.upper() for m in re.findall(r"\b(?:FROM|JOIN)\s+\[?([A-Za-z_][A-Za-z0-9_]*)\]?", sql, re.I)}


# ------------------------------------------------------------------ tables

ROLE_AR = {
    "sales_head": "فواتير المبيعات (رأس الفاتورة)", "sales_lines": "سطور فواتير المبيعات (الأصناف)",
    "sales_ret_head": "مرتجعات المبيعات", "sales_ret_lines": "سطور مرتجعات المبيعات",
    "buy_head": "فواتير المشتريات (رأس الفاتورة)", "buy_lines": "سطور فواتير المشتريات",
    "buy_ret_head": "مرتجعات المشتريات", "buy_ret_lines": "سطور مرتجعات المشتريات",
    "buy_exp": "مصاريف فواتير الشراء", "items": "الأصناف", "customers": "الزبائن", "suppliers": "الموردين",
    "parties": "الحسابات (زبائن وموردين)", "cash": "حركة الخزينة (قبض وصرف)", "stores": "المخازن والفروع",
    "currency": "العملات", "units": "وحدات القياس", "categories": "التصنيفات", "stock": "أرصدة المخزون",
    "adjust": "إيصالات التعديل / القيود", "other": "جدول آخر",
}


def classify(t, cols):
    """Score each role for one table; returns [(role, score, why)] best first."""
    tok = tokens(t["name"])
    rows = t.get("rows") or 0
    n_date = sum(p["date"] for p in cols.values())
    n_key = sum(p["key"] for p in cols.values())
    has_qty = any(p["qty"] for p in cols.values())
    has_price = any(p["price"] for p in cols.values())
    has_amt = any(p["amt"] for p in cols.values())
    has_label = any(p["label"] for p in cols.values())
    item_fk = any(has(p["tok"], *ITEMW) and p["key"] for p in cols.values())
    cust_fk = any(has(p["tok"], *CUST) and p["key"] for p in cols.values())
    supp_fk = any(has(p["tok"], *SUPP) and p["key"] for p in cols.values())
    is_line = has(tok, *LINE) and not (len(tok) == 1 and has(tok, *ITEMW))
    is_ret = has(tok, *RET) and (has(tok, *SALE) or has(tok, *BUY) or has(tok, *INV) or tok[:1] == ["r"])
    sc = defaultdict(float)
    why = defaultdict(list)

    def add(role, v, reason):
        sc[role] += v
        why[role].append(reason)

    # documents: lines (item + quantity + price) and headers (date + number + party)
    sale_w, buy_w = has(tok, *SALE) or "s" in tok, has(tok, *BUY)
    cashy = has(tok, *CASH) and not has(tok, *INV)
    kind = "sales" if (sale_w or cust_fk) and not (buy_w or supp_fk) else "buy" if (buy_w or supp_fk) else "doc"
    base = (f"{kind}_ret" if is_ret else kind)
    if not cashy and has_qty and (has_price or has_amt) and (item_fk or is_line) and not n_date:
        add(base + "_lines", 4 + has_price + item_fk + is_line, "فيه صنف وكمية وسعر")
    elif not cashy and n_date and (has(tok, *INV) or sale_w or buy_w) and not (has_qty and item_fk):
        add(base + "_head", 3 + (cust_fk or supp_fk) + has(tok, *INV) + has_amt, "فيه تاريخ ورقم وطرف")
    if has(tok, *EXPW) and (buy_w or has(tok, *INV)) and has_amt:
        add("buy_exp", 6, "مصاريف مرتبطة بفاتورة شراء")
    # master data
    if has(tok, *ITEMW) and not is_line and has_label and not n_date >= 2:
        add("items", 5 + has_price, "فيه اسم الصنف وكوده")
    if has(tok, *CUST) and has_label and not has_qty:
        add("customers", 5, "أسماء زبائن")
    if has(tok, *SUPP) and has_label and not has_qty:
        add("suppliers", 5, "أسماء موردين")
    if has(tok, *PARTY) and has_label and not has_qty and not has(tok, *CASH):
        add("parties", 3, "أسماء حسابات")
    if has(tok, *CASH) and (has_amt or any(p["debit"] or p["credit"] for p in cols.values())) and n_date:
        add("cash", 5, "تاريخ ومبالغ قبض/صرف")
    if has(tok, *STORE) and has_label and rows <= 500:
        add("stores", 4, "أسماء مخازن")
    if has(tok, *CURR) and rows <= 100:
        add("currency", 5, "قائمة عملات قصيرة")
    if has(tok, *UNIT) and rows <= 1000 and not n_date and any(p["text"] for p in cols.values()):
        add("units", 4, "وحدات قياس")
    if has(tok, *CAT) and has_label and rows <= 5000 and not n_date:
        add("categories", 3, "تصنيفات")
    if has(tok, *STOCKW) and has_qty and item_fk and not n_date:
        add("stock", 5, "رصيد كمية لكل صنف")
    if has(tok, *ADJW) and any(p["debit"] or p["credit"] for p in cols.values()):
        add("adjust", 5, "مدين ودائن بتاريخ")
    if not sc:
        add("other", 0.5, "ما بانش دوره")
    # many rows support transactional roles
    for r in list(sc):
        if r.endswith("_lines") and rows > 100:
            sc[r] += 1
        if r in ("items", "customers", "suppliers") and 0 < rows < 200000:
            sc[r] += 0.5
    return sorted(((r, round(v, 2), "، ".join(why[r])) for r, v in sc.items()), key=lambda x: -x[1])


# ------------------------------------------------------------------ links

def links(tables, profiles):
    """Columns that point from one table to another's key: {(child, col): (parent, parent_col)}."""
    keys = {}
    for t in tables:
        cols = profiles[t["name"]]
        k = [n for n, p in cols.items() if p["key"]]
        if k:
            keys[t["name"]] = k
    out = {}
    for t in tables:
        for n, p in profiles[t["name"]].items():
            if not p["key"]:
                continue
            for parent, pk in keys.items():
                if parent == t["name"]:
                    continue
                # same column name, and it is the parent's first key (its id)
                if n.upper() == pk[0].upper() and n.lower() not in ("id", "code", "no", "key"):
                    out[(t["name"], n)] = (parent, pk[0])
                    continue
                # vendor_id -> vendors.id, product_id -> products.id, client_id -> clients.id
                stem = "".join(p["tok"][:-1])
                ptok = "".join(tokens(parent))
                if stem and pk[0].lower() in ("id", "code") and (ptok in (stem, stem + "s", stem + "es") or ptok.rstrip("s") == stem):
                    out.setdefault((t["name"], n), (parent, pk[0]))
    return out


# ------------------------------------------------------------------ the whole read

def read_system(tables, known=None, driver="sqlserver"):
    """The full understanding of a schema: recognised system, role of each table, links, drafts and checks."""
    DIALECT["d"] = (driver or "sqlserver").lower()
    tables = [t for t in tables if t.get("columns")]
    profiles = {t["name"]: col_profile(t) for t in tables}
    roles = {}
    for t in tables:
        c = classify(t, profiles[t["name"]])
        roles[t["name"]] = c
    lk = links(tables, profiles)
    # a header we could not tell sales from purchases: decide by the party it points to
    for name, cl in roles.items():
        r = cl[0][0]
        if r.startswith("doc"):
            to = {parent for (child, c), (parent, pc) in lk.items() if child == name}
            pr = {roles[x][0][0] for x in to if x in roles}
            k = "sales" if "customers" in pr else "buy" if "suppliers" in pr else None
            if k:
                roles[name] = [(r.replace("doc", k), cl[0][1], cl[0][2])] + cl[1:]
    # lines with no kind of their own take the kind of the header they point to
    for name, cl in roles.items():
        r = cl[0][0]
        if r.endswith("_lines") and r.startswith("doc"):
            to = {parent for (child, c), (parent, pc) in lk.items() if child == name}
            hk = [roles[x][0][0] for x in to if x in roles and roles[x][0][0].endswith("_head")]
            if hk:
                roles[name] = [(hk[0].replace("_head", "_lines"), cl[0][1], cl[0][2])] + cl[1:]
    # best table per role
    best = {}
    for name, cl in roles.items():
        r, s, why = cl[0]
        if r == "other":
            continue
        rows = next((t.get("rows") or 0 for t in tables if t["name"] == name), 0)
        cur = best.get(r)
        if not cur or (s, rows) > (cur[1], cur[2]):
            best[r] = (name, s, rows, why)
    # pair each header with its lines through a shared key
    for kind in ("sales", "buy", "sales_ret", "buy_ret"):
        h, l = best.get(kind + "_head"), best.get(kind + "_lines")
        if h and l:
            pair = [(c, pc) for (child, c), (parent, pc) in lk.items() if child == l[0] and parent == h[0]]
            if not pair:  # lines table named like the header with a line word: link by any common key column
                common = [n for n in profiles[l[0]] if profiles[l[0]][n]["key"] and n.upper() in {x.upper() for x in profiles[h[0]]}]
                pair = [(common[0], next(x for x in profiles[h[0]] if x.upper() == common[0].upper()))] if common else []
            best[kind + "_link"] = pair[0] if pair else None
    known_hits = match_known(tables, known or {})
    guide = []
    for t in sorted(tables, key=lambda t: -(t.get("rows") or 0)):
        r, s, why = roles[t["name"]][0]
        conf = min(1.0, s / 8)
        guide.append({"table": t["name"], "rows": t.get("rows"), "role": r, "role_ar": ROLE_AR.get(r, r), "confidence": round(conf, 2),
                      "why": why, "columns": describe_columns(profiles[t["name"]]),
                      "used": any(v and v[0] == t["name"] for k, v in best.items() if isinstance(v, tuple) and len(v) == 4)})
    _ROLE.clear()
    _ROLE.update({n: cl[0][0] for n, cl in roles.items()})
    drafts = draft_sql(tables, profiles, best, lk)
    return {"known": known_hits, "best": {k: v for k, v in best.items()}, "guide": guide, "drafts": drafts,
            "links": [{"from": a, "col": c, "to": p, "to_col": pc} for (a, c), (p, pc) in lk.items()],
            "coverage": coverage(best), "read_at": datetime.utcnow().isoformat(timespec="seconds")}


def describe_columns(cols):
    out = []
    for n, p in cols.items():
        m = ("تاريخ" if p["date"] else "كمية" if p["qty"] else "سعر" if p["price"] else "تكلفة" if p["cost"] else "خصم" if p["disc"]
             else "مبلغ" if p["amt"] else "عملة" if p["cur"] else "سعر صرف" if p["rate"] else "حالة" if p["status"] else "مدين" if p["debit"]
             else "دائن" if p["credit"] else "رقم/مفتاح" if p["key"] else "اسم/بيان" if p["label"] else "موديل" if p["model"] else "")
        if m:
            out.append({"name": n, "meaning": m})
    return out


def coverage(best):
    need = [("sales_head", "فواتير المبيعات"), ("sales_lines", "أصناف المبيعات"), ("buy_head", "فواتير المشتريات"),
            ("buy_lines", "أصناف المشتريات"), ("items", "الأصناف"), ("customers", "الزبائن"), ("suppliers", "الموردين"),
            ("cash", "الخزينة"), ("currency", "العملات"), ("stores", "المخازن")]
    found = [(k, ar, bool(best.get(k))) for k, ar in need]
    return {"items": [{"key": k, "label": ar, "found": f} for k, ar, f in found], "score": round(sum(f for *_, f in found) / len(found), 2)}


# ------------------------------------------------------------------ drafts

DIALECT = {"d": "sqlite"}


def _q(name):
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
        return name
    d = DIALECT["d"]
    return f"[{name}]" if d in ("sqlserver", "access") else f"`{name}`" if d == "mysql" else f'"{name}"'


def _cat(tag, expr):
    d = DIALECT["d"]
    if d in ("sqlserver", "access"):
        return f"'{tag}' + CAST({expr} AS varchar(20))"
    if d == "mysql":
        return f"CONCAT('{tag}', {expr})"
    return f"'{tag}' || CAST({expr} AS VARCHAR(20))"


def _join_master(alias, tbl, profiles, lk, role_table, label_alias):
    """LEFT JOIN to a master table (items/customers…) when the line/header points to it; returns (join_sql, label_expr)."""
    if not role_table:
        return "", None
    for (child, c), (parent, pc) in lk.items():
        if child == tbl and parent == role_table:
            lab = first(profiles[parent], "label") or first(profiles[parent], "text", avoid=("key",))
            if lab:
                return f"\nLEFT JOIN {_q(parent)} {label_alias} ON {label_alias}.{_q(pc)} = {alias}.{_q(c)}", f"{label_alias}.{_q(lab)}"
    return "", None


def draft_doc(kind, ds, tables, profiles, best, lk):
    h, l = best.get(kind + "_head"), best.get(kind + "_lines")
    link = best.get(kind + "_link")
    if not h or not l or not link:
        return None
    H, L = h[0], l[0]
    hc, lc = profiles[H], profiles[L]
    date = first(hc, "date", avoid=("key",)) or first(hc, "date")
    hid = link[1]
    qty = first(lc, "qty")
    price = first(lc, "price")
    amt = first(lc, "amt", avoid=("price",))
    cost = first(lc, "cost")
    items_t = (best.get("items") or [None])[0]
    fks = {c: parent for (child, c), (parent, pc) in lk.items() if child == L}
    item_fk = next((c for c, parent in fks.items() if parent == items_t), None) or \
        next((n for n, p in lc.items() if p["key"] and has(p["tok"], *ITEMW) and n not in fks), None)
    # the line's own id: a key column that points nowhere (not to the header, the item, a store or a unit)
    line_id = next((n for n, p in lc.items() if p["key"] and n not in fks and n.upper() != link[0].upper() and n != item_fk), None)
    status = first(hc, "status")
    if not (date and qty and (price or amt)):
        return None
    where = ""
    joins, sel = "", []
    notes = [f"العمود {status} يبين حالة الفاتورة: لو فيه فواتير ملغاة أو غير معتمدة زيد شرط عليه."] if status else []
    cur_fk = next((n for n, p in hc.items() if p["cur"]), None)
    rate = first(hc, "rate")
    if cur_fk or rate:
        jc, cur_lab = _join_master("h", H, profiles, lk, (best.get("currency") or [None])[0], "cu")
        joins += jc
        if cur_lab or cur_fk:
            sel_cur = f"{cur_lab or ('h.' + _q(cur_fk))} AS currency"
        else:
            sel_cur = None
    else:
        sel_cur = None
    j, item_lab = _join_master("l", L, profiles, lk, (best.get("items") or [None])[0], "it")
    joins += j
    party_role = "customers" if kind.startswith("sales") else "suppliers"
    other = "suppliers" if party_role == "customers" else "customers"
    pt = (best.get(party_role) or best.get("parties") or best.get(other) or [None])[0]   # many systems keep both in one table
    j2, party_lab = _join_master("h", H, profiles, lk, pt, "pt")
    joins += j2
    sign = "-" if "_ret" in kind else ""
    amount = f"{sign}l.{_q(amt)}" if amt else f"{sign}l.{_q(qty)} * l.{_q(price)}"
    sel.append(f"l.{_q(line_id)} AS line" if line_id else f"h.{_q(hid)} AS line")
    sel.append(f"h.{_q(date)} AS date")
    sel.append(f"h.{_q(hid)} AS doc_no")
    sel.append(f"{party_lab or ('h.' + _q(first(hc, 'label') or hid))} AS {'customer' if kind.startswith('sales') else 'supplier'}")
    sel.append(f"{item_lab or ('l.' + _q(item_fk or qty))} AS item")
    if item_fk:
        sel.append(f"l.{_q(item_fk)} AS item_code")
    sel.append(f"{sign}l.{_q(qty)} AS qty")
    sel.append(f"{amount} AS amount")
    if cost and kind.startswith("sales"):
        sel.append(f"{sign}l.{_q(qty)} * l.{_q(cost)} AS cost")
    if sel_cur:
        sel.append(sel_cur)
    if rate:
        sel.append(f"h.{_q(rate)} AS rate")
        notes.append("فيه عملة وسعر صرف: تأكد السعر في السطور بالعملة المحلية ولا الأجنبية قبل الاعتماد.")
    sql = ("SELECT " + ",\n       ".join(sel) + f"\nFROM {_q(L)} l\nJOIN {_q(H)} h ON h.{_q(link[1])} = l.{_q(link[0])}" + joins + where)
    check_total = first(hc, "amt", avoid=("disc",))
    checks = [{"label": "عدد السطور ومجموعها", "sql": f"SELECT COUNT(*) AS n, SUM(q.amount) AS total FROM ({sql}) q"}]
    if check_total:
        checks.append({"label": "مجموع الفواتير من رأس الفاتورة", "sql": f"SELECT COUNT(*) AS n, SUM({_q(check_total)}) AS total FROM {_q(H)}"})
    return {"dataset": ds, "kind": kind, "sql": sql, "checks": checks, "notes": notes,
            "uses": [H, L] + [x for x in ((best.get('items') or [None])[0], pt) if x]}


def roles_of(name, best, profiles):
    return _ROLE.get(name, "")


_ROLE = {}


def draft_sql(tables, profiles, best, lk):
    out = []
    for kind, ds in (("sales", "sales"), ("buy", "purchases")):
        d = draft_doc(kind, ds, tables, profiles, best, lk)
        if d:
            out.append(d)
    cash_tabs = [t["name"] for t in tables if roles_of(t["name"], best, profiles) == "cash"]
    parts = []
    for name in cash_tabs:
        cc = profiles[name]
        tok = tokens(name)
        date = first(cc, "date")
        amt = first(cc, "amt")
        dr, cr = first(cc, "debit"), first(cc, "credit")
        box = next((n for n, p in cc.items() if has(p["tok"], "box", "safe", "cash", "bank", "treasury", "خزينة") and not p["date"]), None)
        lid = next((n for n, p in cc.items() if p["key"]), None)
        party_fk = next((n for n, p in cc.items() if p["key"] and has(p["tok"], *CUST, *SUPP, *PARTY)), None)
        if not date or not (amt or (dr and cr)):
            continue
        if dr and cr:
            ins, outs = f"c.{_q(dr)}", f"c.{_q(cr)}"
        elif has(tok, "give", "payment", "payments", "pay", "out", "صرف"):
            ins, outs = "0", f"c.{_q(amt)}"
        elif has(tok, "take", "receipt", "receipts", "in", "قبض"):
            ins, outs = f"c.{_q(amt)}", "0"
        else:
            ins, outs = f"CASE WHEN c.{_q(amt)} > 0 THEN c.{_q(amt)} ELSE 0 END", f"CASE WHEN c.{_q(amt)} < 0 THEN -c.{_q(amt)} ELSE 0 END"
        j, plab = _join_master("c", name, profiles, lk, (best.get("customers") or best.get("parties") or best.get("suppliers") or [None])[0], "pt")
        tag = name[:1].upper()
        parts.append(f"SELECT {_cat(tag, 'c.' + _q(lid or date))} AS line, c.{_q(date)} AS date, c.{_q(lid or date)} AS doc_no,\n"
                     f"       {('c.' + _q(box)) if box else repr(name)} AS account, {plab or 'NULL'} AS party,\n"
                     f"       {ins} AS amount_in, {outs} AS amount_out\nFROM {_q(name)} c{j}")
    if parts:
        sql = "\nUNION ALL\n".join(parts)
        out.append({"dataset": "cash", "kind": "cash", "sql": sql, "uses": cash_tabs,
                    "notes": ["رقم الحركة يبدأ بحرف الجدول باش ما يتكررش بين القبض والصرف."] if len(parts) > 1 else [],
                    "checks": [{"label": "عدد الحركات والصافي", "sql": f"SELECT COUNT(*) AS n, SUM(q.amount_in - q.amount_out) AS total FROM ({sql}) q"}]})
    s = best.get("stock")
    if s:
        sc_ = profiles[s[0]]
        qty = first(sc_, "qty")
        item_fk = next((c for (child, c), (parent, pc) in lk.items() if child == s[0] and parent == (best.get("items") or [None])[0]), None) or \
            next((n for n, p in sc_.items() if p["key"] and has(p["tok"], *ITEMW)), None)
        j, lab = _join_master("s", s[0], profiles, lk, (best.get("items") or [None])[0], "it")
        if qty and item_fk:
            sql = f"SELECT {lab or ('s.' + _q(item_fk))} AS item, s.{_q(item_fk)} AS item_code, s.{_q(qty)} AS qty\nFROM {_q(s[0])} s{j}\nWHERE s.{_q(qty)} <> 0"
            out.append({"dataset": "stock", "kind": "stock", "sql": sql, "uses": [s[0]],
                        "checks": [{"label": "عدد الأصناف ومجموع الكميات", "sql": f"SELECT COUNT(*) AS n, SUM(q.qty) AS total FROM ({sql}) q"}]})
    return out


def judge(draft, results):
    """Confidence of a draft from its check results: rows found, totals match the header totals."""
    vals = [r for r in results if r and r.get("rows")]
    if not vals:
        return {"score": 0.0, "say": "التجربة ما رجعتش بيانات"}
    n0 = vals[0]["rows"][0][0] or 0
    if not n0:
        return {"score": 0.2, "say": "الاستعلام شغال لكن ما رجعش سطور"}
    if len(vals) > 1 and vals[0]["rows"][0][1] is not None and vals[1]["rows"][0][1]:
        a, b = float(vals[0]["rows"][0][1] or 0), float(vals[1]["rows"][0][1] or 0)
        diff = abs(a - b) / max(abs(b), 1)
        if diff < 0.005:
            return {"score": 1.0, "say": f"مطابق: مجموع السطور = مجموع الفواتير ({a:,.0f})"}
        if diff < 0.05:
            return {"score": 0.8, "say": f"قريب: فرق {diff:.1%} (غالباً خصومات أو فواتير ملغاة)"}
        return {"score": 0.5, "say": f"فرق {diff:.0%} بين السطور ورأس الفاتورة: يحتاج مراجعة الخصم أو شرط الحالة"}
    return {"score": 0.7, "say": f"رجع {int(n0):,} سطر"}
