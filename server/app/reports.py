"""Reports engine — operational and accounting reports over the unified facts.

A *report group* joins one or more projects (e.g. "شركة بان" = shop + warehouse).
Internal accounts (the shop as a customer of the warehouse, the warehouse as a
supplier of the shop) are removed so the group reads as one business: transfers
are at cost and all profit shows where the goods are finally sold.

Every report returns the same shape so one template, one PDF builder and one
Excel builder render all of them:
    {"key", "title", "subtitle", "columns": [{"label", "kind"}], "rows": [[...]],
     "total": [...] | None, "chart": {...} | None, "notes": [...], "styles": [...]}
kind: text | money | int | pct | date
"""
import json
import re
from collections import OrderedDict, defaultdict
from datetime import date, timedelta

from sqlalchemy import or_, case, func, select

from .datasets import CUSTOMER_WORDS, SUPPLIER_WORDS
from .db import Fact, Project, get_setting, set_setting
from .metrics import today

EMPLOYEE_WORDS = {"موظف", "موظفين", "employee", "e", "سلفة", "سلف"}
GRANS = OrderedDict([("day", "يومي"), ("week", "أسبوعي"), ("month", "شهري"),
                     ("quarter", "ربع سنوي"), ("year", "سنوي")])

# ------------------------------------------------------------------ groups (stored in settings)


def load_groups(db):
    try:
        return json.loads(get_setting(db, "report_groups", "[]") or "[]")
    except Exception:
        return []


def save_groups(db, groups):
    set_setting(db, "report_groups", json.dumps(groups, ensure_ascii=False))
    from .ingest import bump
    bump()


def get_group(db, gid):
    for g in load_groups(db):
        if str(g.get("id")) == str(gid):
            return g
    return None


def parse_manual(text):
    """Lines: أصل|اسم|مبلغ  or  التزام|اسم|مبلغ  or  حقوق ملكية|اسم|مبلغ"""
    out = []
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 3 or not parts[1]:
            continue
        side = parts[0]
        side = "A" if side.startswith("أصل") or side.upper() == "A" else (
            "E" if "ملكية" in side or "شريك" in side or side.upper() == "E" else "L")
        try:
            amt = float(parts[2].replace(",", ""))
        except ValueError:
            continue
        out.append({"side": side, "name": parts[1], "amount": amt})
    return out


def manual_text(items):
    lab = {"A": "أصل", "L": "التزام", "E": "حقوق ملكية"}
    return "\n".join(f"{lab.get(i['side'], 'التزام')}|{i['name']}|{i['amount']:g}" for i in items or [])


# ------------------------------------------------------------------ scope


class Scope:
    def __init__(self, db, group, start=None, end=None, gran="month"):
        self.db = db
        self.group = group
        self.pids = [int(x) for x in group.get("projects", [])] or [-1]
        self.internal = {s.strip() for s in group.get("internal", []) if s.strip()}
        self.manual = group.get("manual", [])
        # an exchange company used as a cash box (e.g. البيلسان): its boxes and accounts are one current account
        # in the financial statements, a debt to us or on us, never cash
        self.exchange = {s.strip() for s in group.get("exchange", []) if s.strip()}
        self.name = group.get("name", "")
        first = db.execute(select(func.min(Fact.date)).where(
            Fact.project_id.in_(self.pids), Fact.dataset == "sales")).scalar()
        self.end = end or today()
        self.start = start or first or self.end.replace(day=1)
        self.gran = gran if gran in GRANS else "month"
        names = {p.id: p.name for p in db.query(Project).filter(Project.id.in_(self.pids))}
        self.unit = names  # project id -> name (المحل / المخزن)
        self.max_cols = 60  # period columns in statements (PDF sets 14 to fit the page)
        self.f = {}         # filters chosen on the options page: account, item, party, qty

    @property
    def period_text(self):
        return f"من {self.start.strftime('%d/%m/%Y')} إلى {self.end.strftime('%d/%m/%Y')}"

    def base(self, cols, ds, dated=True, start=None, end=None):
        q = select(*cols).where(Fact.project_id.in_(self.pids), Fact.dataset == ds)
        if dated:
            q = q.where(Fact.date >= (start or self.start), Fact.date <= (end or self.end))
        if self.internal and ds in ("sales", "purchases", "balances", "adjustments"):
            q = q.where(Fact.party.notin_(self.internal))
        f = self.f
        if f.get("account") and ds == "cash":
            q = q.where(Fact.branch == f["account"])
        if f.get("branch") and ds in ("sales", "purchases"):
            q = q.where(Fact.branch == f["branch"])
        if f.get("warehouse") and ds in ("stock", "stock_moves"):
            q = q.where(Fact.branch == f["warehouse"])
        if f.get("item") and ds in ("sales", "purchases", "stock", "stock_moves"):
            q = q.where(or_(Fact.item.ilike(f"%{f['item']}%"), Fact.code.ilike(f"%{f['item']}%")))
        if f.get("party") and ds in ("sales", "purchases", "cash", "balances", "adjustments"):
            q = q.where(Fact.party.ilike(f"%{f['party']}%"))
        return q

    def rows(self, q):
        return self.db.execute(q).all()


# ------------------------------------------------------------------ periods


def period_key(d, gran):
    if gran == "day":
        return d
    if gran == "week":                      # week starts Saturday
        return d - timedelta(days=(d.weekday() - 5) % 7)
    if gran == "month":
        return d.replace(day=1)
    if gran == "quarter":
        return date(d.year, 3 * ((d.month - 1) // 3) + 1, 1)
    return date(d.year, 1, 1)


def period_label(k, gran):
    if gran == "day":
        return k.strftime("%d/%m/%Y")
    if gran == "week":
        return "أسبوع " + k.strftime("%d/%m/%y")
    if gran == "month":
        return k.strftime("%m/%Y")
    if gran == "quarter":
        return f"ر{(k.month - 1) // 3 + 1} {k.year}"
    return str(k.year)


def period_keys(start, end, gran):
    keys, k = [], period_key(start, gran)
    while k <= end:
        keys.append(k)
        if gran == "day":
            k = k + timedelta(days=1)
        elif gran == "week":
            k = k + timedelta(days=7)
        elif gran == "month":
            k = (k + timedelta(days=32)).replace(day=1)
        elif gran == "quarter":
            m = k.month + 3
            k = date(k.year + (m > 12), (m - 1) % 12 + 1, 1)
        else:
            k = date(k.year + 1, 1, 1)
    return keys


def by_period(rows, gran, ncols):
    """rows: (date, v1, v2, ...) -> {period_key: [sum v1, sum v2...]}"""
    out = defaultdict(lambda: [0.0] * ncols)
    for r in rows:
        if not r[0]:
            continue
        acc = out[period_key(r[0], gran)]
        for i in range(ncols):
            acc[i] += float(r[i + 1] or 0)
    return out


# ------------------------------------------------------------------ helpers


def col(label, kind="money"):
    return {"label": label, "kind": kind}


def rep(key, title, columns, rows, sc, total=None, chart=None, notes=None, styles=None, subtitle=None):
    return {"key": key, "title": title, "subtitle": subtitle or sc.period_text, "columns": columns,
            "rows": rows, "total": total, "chart": chart, "notes": notes or [], "styles": styles or []}


def pct(a, b):
    return (a / b) if b else None


def kind_words(t):
    t = (t or "").strip().lower()
    if t in CUSTOMER_WORDS:
        return "c"
    if t in SUPPLIER_WORDS:
        return "s"
    if t in EMPLOYEE_WORDS:
        return "e"
    return "o"


def _past(sc):
    return sc.end < today()


def _flows_after(sc):
    """Per-party movements after the report date, used to roll current balances back to that date."""
    if getattr(sc, "_fa", None) is not None:
        return sc._fa
    after, far = sc.end + timedelta(days=1), date(2999, 12, 31)
    fa = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0, 0.0, 0.0])   # sales, purchases, cash_in, cash_out, salary payments, adjustments (debit - credit)
    for ds, idx in (("sales", 0), ("purchases", 1)):
        for party, a in sc.rows(sc.base([Fact.party, func.sum(Fact.amount)], ds, start=after, end=far).group_by(Fact.party)):
            fa[party][idx] += float(a or 0)
    q = sc.base([Fact.party, Fact.channel, func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0))], "cash",
                start=after, end=far).where(Fact.party != "").group_by(Fact.party, Fact.channel)
    for party, ch, i, o in sc.rows(q):
        if party in sc.internal:
            continue
        fa[party][2] += float(i or 0)
        fa[party][3] += float(o or 0)
        if ch and "رواتب" in ch:
            fa[party][4] += float(o or 0)
    q = sc.base([Fact.party, func.sum(Fact.amount - func.coalesce(Fact.amount2, 0))], "adjustments", start=after, end=far).group_by(Fact.party)
    for party, a in sc.rows(q):
        if party not in sc.internal:
            fa[party][5] += float(a or 0)
    sc._fa = fa
    return fa


def bal_list(sc, kind):
    """Balances by party. Current snapshot, rolled back with later movements when the report date is in the past."""
    q = sc.base([Fact.party, Fact.channel, Fact.amount, Fact.project_id], "balances", dated=False)
    agg = defaultdict(float)
    kinds = {}
    for party, ch, amt, pid in sc.rows(q):
        k = kind_words(ch)
        kinds.setdefault(party, k)
        if k == kind:
            agg[party] += float(amt or 0)
    if _past(sc):
        fa = _flows_after(sc)
        for party in [p for p, k in kinds.items() if k == kind]:
            if party not in fa:
                continue
            sa, pu, ci, co, sal, adj = fa[party]
            if kind == "c":
                agg[party] -= sa - ci + co - pu + adj
            elif kind == "s":
                agg[party] -= pu - co + ci - sa - adj
            elif kind == "e":
                agg[party] -= (co - sal) - ci + adj
    return sorted(((k, v) for k, v in agg.items() if abs(v) > 0.005), key=lambda kv: -kv[1])


def as_of_text(sc):
    return f"كما في {sc.end.strftime('%d/%m/%Y')}" + ("" if _past(sc) else " (آخر مزامنة)")


LOCAL = "دينار"


def fmt_n(v):
    from .report_export import money_text
    return money_text(float(v or 0))


def cur_name(c):
    return (c or "").strip() or LOCAL


def fx_balances(sc, kind):
    """{party: {currency: (foreign amount, local amount)}} from the balances snapshot (current date only)."""
    q = sc.base([Fact.party, Fact.channel, Fact.currency, func.sum(func.coalesce(Fact.fx, Fact.amount)), func.sum(Fact.amount)],
                "balances", dated=False).group_by(Fact.party, Fact.channel, Fact.currency)
    out = defaultdict(dict)
    for party, ch, cur, fx, loc in sc.rows(q):
        if kind_words(ch) == kind:
            c = cur_name(cur)
            a, b = out[party].get(c, (0.0, 0.0))
            out[party][c] = (a + float(fx or 0), b + float(loc or 0))
    return out


def fx_currencies(per_party):
    seen = {c for d in per_party.values() for c in d}
    return [LOCAL] * (LOCAL in seen) + sorted(c for c in seen if c != LOCAL)


def has_foreign(sc, ds):
    q = sc.base([func.count(Fact.id)], ds, dated=False).where(func.coalesce(Fact.currency, "") != "")
    return bool(sc.rows(q)[0][0])


# ================================================================== SALES


def sales_period(sc, gran=None):
    gran = gran or sc.gran
    q = sc.base([Fact.date, func.sum(Fact.amount),
                 func.sum(func.coalesce(Fact.amount2, 0)), func.count(func.distinct(Fact.doc))],
                "sales").group_by(Fact.date)
    q_ret = sc.base([Fact.date, func.sum(Fact.amount)], "sales").where(Fact.amount < 0).group_by(Fact.date)
    agg = by_period(sc.rows(q), gran, 3)
    ret = by_period(sc.rows(q_ret), gran, 1)
    rows, labels, s_net, s_gp = [], [], [], []
    tot = [0.0] * 6
    for k in period_keys(sc.start, sc.end, gran):
        net, cost, inv = agg.get(k, [0, 0, 0])
        r = ret.get(k, [0])[0]
        gross = net - r
        gp = net - cost
        rows.append([period_label(k, gran), int(inv), gross, r, net, cost, gp, pct(gp, net)])
        labels.append(period_label(k, gran)); s_net.append(net); s_gp.append(gp)
        for i, v in enumerate([inv, gross, r, net, cost, gp]):
            tot[i] += v
    total = ["المجموع", int(tot[0]), tot[1], tot[2], tot[3], tot[4], tot[5], pct(tot[5], tot[3])]
    title = {"day": "المبيعات اليومية", "week": "المبيعات الأسبوعية", "month": "المبيعات الشهرية",
             "quarter": "المبيعات ربع السنوية", "year": "المبيعات السنوية"}[gran]
    return rep(f"sales_{gran}", title,
               [col("الفترة", "text"), col("الفواتير", "int"), col("المبيعات"), col("المردودات"),
                col("صافي المبيعات"), col("التكلفة"), col("مجمل الربح"), col("الهامش", "pct")],
               rows, sc, total,
               chart={"type": "bar", "labels": labels,
                      "series": [{"name": "صافي المبيعات", "values": s_net}, {"name": "مجمل الربح", "values": s_gp}]})



# ------------------------------------------------------------------ payment methods

PAY_METHODS = ["نقدي", "مصرف (تحويل / بطاقة)", "صك"]


def pay_method(box, extra):
    """How money moved: a cheque, through a bank account, or cash in a cash box."""
    kind = ""
    if extra:
        try:
            kind = (json.loads(extra) or {}).get("طريقة الدفع", "")
        except ValueError:
            kind = ""
    if kind == "صك" or "صك" in (box or ""):
        return "صك"
    if kind in ("مصرف", "بطاقة") or "مصرف" in (box or "") or "بنك" in (box or ""):
        return "مصرف (تحويل / بطاقة)"
    return "نقدي"


def invoice_method(name):
    """A payment method name written on an invoice -> one of PAY_METHODS, or None for credit (آجل)."""
    n = (name or "").strip()
    if not n or "اجل" in n or "أجل" in n or "آجل" in n:
        return None
    if "صك" in n or "شيك" in n:
        return "صك"
    if "نقد" in n or "كاش" in n:
        return "نقدي"
    return "مصرف (تحويل / بطاقة)"


def _sale_doc(extra):
    try:
        return (json.loads(extra) or {}).get("فاتورة البيع", "") if extra else ""
    except ValueError:
        return ""


SELLER_KEYS = ("البائع", "الكاشير", "المندوب", "الموظف")


def sales_sellers(sc):
    """Each salesperson or user who made the sale: invoices, sales, returns, net, cost, profit, average and share.
    The name comes from the source system (Odoo: the invoice's salesperson; POS: the cashier)."""
    q = sc.base([Fact.project_id, Fact.doc, Fact.extra, Fact.amount, func.coalesce(Fact.amount2, 0)], "sales")
    by_user = sc.f.get("who") == "u"
    keys = (("أدخلها",) + SELLER_KEYS) if by_user else SELLER_KEYS
    per_doc = {}
    for pid, doc, extra, a, c in sc.rows(q):
        k = (pid, doc)
        d = per_doc.setdefault(k, [None, 0.0, 0.0])
        if d[0] is None and extra:
            try:
                ex = json.loads(extra) or {}
            except ValueError:
                ex = {}
            d[0] = next((str(ex[x]).strip() for x in keys if str(ex.get(x) or "").strip()), None)
        d[1] += float(a or 0); d[2] += float(c or 0)
    agg = defaultdict(lambda: [0, 0.0, 0.0, 0.0, 0])   # invoices, sales, returns, cost, returns count
    for (pid, doc), (who, a, c) in per_doc.items():
        k = (sc.unit.get(pid, ""), who or "غير محدد")
        if a < 0:
            agg[k][2] += a; agg[k][4] += 1
        else:
            agg[k][0] += 1; agg[k][1] += a
        agg[k][3] += c
    total_net = sum(v[1] + v[2] for v in agg.values())
    rows = []
    for (unit, who), (n, s_, r_, c, nr) in sorted(agg.items(), key=lambda kv: -(kv[1][1] + kv[1][2])):
        net = s_ + r_
        rows.append([unit, who, n, s_, nr or None, r_ or None, net, c, net - c, pct(net - c, net),
                     (s_ / n) if n else None, pct(net, total_net)])
    T = lambda j: sum(r[j] or 0 for r in rows)
    tn, ts, tr, tc = T(2), T(3), T(5), T(7)
    tnet = ts + tr
    total = ["المجموع", "", tn, ts, T(4) or None, tr or None, tnet, tc, tnet - tc, pct(tnet - tc, tnet),
             (ts / tn) if tn else None, 1.0 if tnet else None]
    notes = (["حسب المستخدم اللي أدخل أمر البيع (أو الفاتورة لو ما عندهاش أمر) في المنظومة."] if by_user else
             ["البائع من المنظومة نفسها: في أودو مندوب المبيعات المسجّل على أمر البيع (ولو ما فيش أمر، على الفاتورة)، "
              "وفي نقطة البيع الموظف اللي سجّلها.",
              "لو بائع ما ظهرش، يكون أمر البيع مسجّل باسم موظف ثاني في حقل «مندوب المبيعات»: "
              "جرّب خيار «حسب اللي أدخل العملية»."])
    notes += [
             "المرتجع ينحسب على نفس البائع اللي سجّل إشعار المرتجع."]
    if any(r[1] == "غير محدد" for r in rows):
        notes.append("\"غير محدد\": فواتير ما عليهاش بائع في المنظومة.")
    return rep("sales_sellers", "المبيعات حسب " + ("المستخدم اللي أدخلها" if by_user else "البائع / المستخدم"),
               [col("المنظومة", "text"), col("البائع / المستخدم", "text"), col("الفواتير", "int"), col("المبيعات"),
                col("عدد المرتجعات", "int"), col("المرتجعات"), col("صافي المبيعات"), col("التكلفة"), col("مجمل الربح"),
                col("الهامش", "pct"), col("متوسط الفاتورة"), col("النصيب من المبيعات", "pct")],
               rows, sc, total, notes=notes,
               chart={"type": "hbar", "labels": [r[1] for r in rows][:12],
                      "series": [{"name": "صافي المبيعات", "values": [r[6] for r in rows][:12]}]})


USER_KEYS = ("المستخدم", "أدخلها", "الكاشير")


def _user_of(extra):
    try:
        ex = json.loads(extra) if extra else {}
    except ValueError:
        ex = {}
    return next((str(ex[x]).strip() for x in USER_KEYS if str((ex or {}).get(x) or "").strip()), "") or "غير محدد"


def _user_rows(sc, data, gran, extra_cols):
    """data: (period key, unit, user) -> [docs set, values...]; returns rows sorted by period then amount."""
    want = (sc.f.get("user") or "").strip()
    multi = len(sc.pids) > 1
    rows, per_user = [], defaultdict(float)
    for (k, unit, who), (docs, vals) in sorted(data.items(), key=lambda kv: (kv[0][0], -kv[1][1][-1])):
        if want and want not in who:
            continue
        per_user[who] += vals[-1]
        rows.append([period_label(k, gran)] + ([unit] if multi else []) + [who, len(docs)] + vals)
    return rows, per_user, multi


def cash_in_users(sc, gran=None):
    """Receipts entered by each user, per day (or period), by method. Transfers between our own boxes and
    opening balances are left out."""
    gran = gran or sc.gran
    q = sc.base([Fact.project_id, Fact.date, Fact.doc, Fact.branch, Fact.channel, Fact.extra, Fact.amount], "cash").where(Fact.amount > 0)
    data = defaultdict(lambda: [set(), [0.0] * (len(PAY_METHODS) + 1)])
    for pid, d, doc, box, ch, extra, a in sc.rows(q):
        if not d or ch == "تحويلات داخلية" or (ch or "").startswith("رصيد افتتاحي"):
            continue
        k = (period_key(d, gran), sc.unit.get(pid, ""), _user_of(extra))
        e = data[k]
        e[0].add((pid, doc))
        e[1][PAY_METHODS.index(pay_method(box, extra))] += float(a or 0)
        e[1][-1] += float(a or 0)
    rows, per_user, multi = _user_rows(sc, data, gran, PAY_METHODS)
    n0 = 2 + multi
    grand = sum(r[-1] for r in rows)
    for r in rows:
        r.append(pct(r[-1], grand))
    total = ["المجموع"] + ([""] if multi else []) + [f"{len(per_user)} مستخدم", sum(r[n0] for r in rows)] + \
            [sum(r[n0 + 1 + j] for r in rows) for j in range(len(PAY_METHODS) + 1)] + [1.0 if grand else None]
    top = sorted(per_user.items(), key=lambda kv: -kv[1])[:12]
    return rep("cash_in_users", "المقبوضات حسب المستخدم",
               [col("الفترة", "text")] + ([col("المنظومة", "text")] if multi else []) + [col("المستخدم", "text"), col("عدد الإذونات", "int")]
               + [col("مقبوض " + m) for m in PAY_METHODS] + [col("مجموع المقبوضات"), col("النصيب", "pct")],
               rows, sc, total,
               notes=["المستخدم هو اللي أدخل إذن القبض في المنظومة.",
                      "بدون التحويلات بين خزائنكم والأرصدة الافتتاحية، فمجموعه يساوي إذونات القبض في نفس الفترة ناقص الأرصدة الافتتاحية.",
                      "اختار «يومي» في التجميع باش يطلع كل يوم بروحه، أو «سنوي» باش يطلع مجموع كل مستخدم."],
               chart={"type": "hbar", "labels": [k for k, _ in top], "series": [{"name": "المقبوضات", "values": [v for _, v in top]}]})


def expenses_users(sc, gran=None):
    """Expenses entered by each user, per day (or period), with the biggest heading."""
    gran = gran or sc.gran
    q = sc.base([Fact.project_id, Fact.date, Fact.doc, Fact.party, Fact.extra, Fact.amount], "expenses")
    data = defaultdict(lambda: [set(), [0.0]])
    cats = defaultdict(lambda: defaultdict(float))
    for pid, d, doc, cat, extra, a in sc.rows(q):
        if not d or not a:
            continue
        k = (period_key(d, gran), sc.unit.get(pid, ""), _user_of(extra))
        data[k][0].add((pid, doc))
        data[k][1][0] += float(a or 0)
        cats[k][cat or "بدون بند"] += float(a or 0)
    rows, per_user, multi = _user_rows(sc, data, gran, [])
    grand = sum(r[-1] for r in rows)
    keys = [k for k in sorted(data, key=lambda k: (k[0], -data[k][1][-1]))
            if not (sc.f.get("user") or "").strip() or sc.f["user"].strip() in k[2]]
    for r, k in zip(rows, keys):
        big = max(cats[k].items(), key=lambda kv: kv[1]) if cats[k] else ("", 0)
        r += [pct(r[-1], grand), big[0], big[1] or None]
    n0 = 2 + multi
    total = ["المجموع"] + ([""] if multi else []) + [f"{len(per_user)} مستخدم", sum(r[n0] for r in rows), grand,
                                                    1.0 if grand else None, "", None]
    top = sorted(per_user.items(), key=lambda kv: -kv[1])[:12]
    return rep("expenses_users", "المصروفات حسب المستخدم",
               [col("الفترة", "text")] + ([col("المنظومة", "text")] if multi else []) + [col("المستخدم", "text"), col("عدد القيود", "int"),
                col("المصروفات"), col("النصيب", "pct"), col("أكبر بند", "text"), col("قيمة أكبر بند")],
               rows, sc, total,
               notes=["المستخدم هو اللي أدخل المصروف في المنظومة (في أودو: اللي سجّله في تطبيق النفقات).",
                      "المجموع يساوي تقرير المصاريف حسب البند في نفس الفترة.",
                      "اختار «يومي» في التجميع باش يطلع كل يوم بروحه، أو «سنوي» باش يطلع مجموع كل مستخدم."],
               chart={"type": "hbar", "labels": [k for k, _ in top], "series": [{"name": "المصروفات", "values": [v for _, v in top]}]})


def sales_branches(sc):
    """Each branch (or warehouse the system sells from): invoices, sales, returns, net, cost, profit and its share."""
    q = sc.base([Fact.project_id, Fact.branch, Fact.doc, func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0))],
                "sales").group_by(Fact.project_id, Fact.branch, Fact.doc)
    agg = defaultdict(lambda: [0, 0.0, 0.0, 0.0])   # invoices, sales, returns, cost
    for pid, br, doc, a, c in sc.rows(q):
        k = (sc.unit.get(pid, ""), br or "بدون فرع")
        a, c = float(a or 0), float(c or 0)
        if a < 0:
            agg[k][2] += a
        else:
            agg[k][0] += 1; agg[k][1] += a
        agg[k][3] += c
    total_net = sum(v[1] + v[2] for v in agg.values())
    rows = []
    for (unit, br), (n, s, r, c) in sorted(agg.items(), key=lambda kv: -(kv[1][1] + kv[1][2])):
        net = s + r
        rows.append([unit, br, n, s, r or None, net, c, net - c, pct(net - c, net), pct(net, total_net)])
    tot = [sum(v[i] for v in agg.values()) for i in range(4)]
    tnet = tot[1] + tot[2]
    total = ["المجموع", "", tot[0], tot[1], tot[2], tnet, tot[3], tnet - tot[3], pct(tnet - tot[3], tnet), 1.0 if tnet else None]
    return rep("sales_branches", "المبيعات حسب الفرع",
               [col("المنظومة", "text"), col("الفرع", "text"), col("الفواتير", "int"), col("المبيعات"), col("المردودات"),
                col("صافي المبيعات"), col("التكلفة"), col("مجمل الربح"), col("الهامش", "pct"), col("النصيب من المبيعات", "pct")],
               rows, sc, total,
               chart={"type": "hbar", "labels": [r[1] for r in rows][:12], "series": [{"name": "صافي المبيعات", "values": [r[5] for r in rows][:12]}]})


def sales_payment(sc, gran=None):
    """Sales of each day (or period) by how they were paid: cash, bank, cheque, or on credit."""
    gran = gran or sc.gran
    inv = sc.rows(sc.base([Fact.doc, func.min(Fact.date), func.sum(Fact.amount)], "sales").group_by(Fact.doc))
    docs = {d for d, _, _ in inv}
    paid = defaultdict(lambda: defaultdict(float))
    # systems that record the payment on the invoice (Opera POS: x_دفع = "نقداً:450;البطاقة المصرفيه:250")
    q = sc.base([Fact.doc, Fact.extra], "sales").where(Fact.extra.like('%"دفع"%')).distinct()
    for doc, extra in sc.rows(q):
        if doc in paid:
            continue
        try:
            txt = (json.loads(extra) or {}).get("دفع", "")
        except ValueError:
            txt = ""
        for part in str(txt).split(";"):
            name, _, amt = part.rpartition(":")
            try:
                amt = float(amt)
            except ValueError:
                continue
            m = invoice_method(name)
            if m:
                paid[doc][m] += amt
    q = sc.base([Fact.branch, Fact.extra, Fact.amount], "cash", dated=False).where(Fact.channel == "مبيعات نقدية")
    for box, extra, a in sc.rows(q):
        d = _sale_doc(extra)
        if d in docs:
            paid[d][pay_method(box, extra)] += float(a or 0)
    cols_m = PAY_METHODS + ["آجل"]
    per = defaultdict(lambda: defaultdict(float))
    cnt = defaultdict(int)
    ret = defaultdict(float)
    linked = 0
    for doc, d, net in inv:
        if not d:
            continue
        k = period_key(d, gran)
        net = float(net or 0)
        if doc in paid:
            linked += 1
        if net < 0:
            # a return comes off the way its money went back; what the system does not say comes off the credit
            ret[k] += net
            left = net
            for m in PAY_METHODS:
                v = max(paid[doc].get(m, 0.0), left) if paid[doc].get(m, 0.0) < 0 else 0.0
                per[k][m] += v
                left -= v
            per[k]["آجل"] += min(left, 0.0)
            continue
        cnt[k] += 1
        left = net
        for m in PAY_METHODS:
            v = min(paid[doc].get(m, 0.0), left)
            per[k][m] += v
            left -= v
        per[k]["آجل"] += max(left, 0.0)
    rows, labels, series = [], [], {m: [] for m in cols_m}
    tot = [0] + [0.0] * (len(cols_m) + 2)
    for k in period_keys(sc.start, sc.end, gran):
        vals = [per[k].get(m, 0.0) for m in cols_m]   # already net of returns
        net = sum(vals)
        rows.append([period_label(k, gran), cnt[k]] + vals + [net, ret[k] or None])
        labels.append(period_label(k, gran))
        for m, v in zip(cols_m, vals):
            series[m].append(v)
        tot[0] += cnt[k]
        for i, v in enumerate(vals + [net, ret[k]]):
            tot[i + 1] += v
    if gran == "day":  # days with no sales add nothing
        rows = [r for r in rows if r[1] or r[-2] or r[-1]]
    total = ["المجموع"] + tot
    notes = ["كل المبالغ صافية بعد المردودات: المرتجع ينطرح من نفس الطريقة اللي رجعت بيها الفلوس، "
             "واللي المنظومة ما تقولش كيف رجع ينطرح من الآجل (يخفض حساب الزبون).",
             "طريقة الدفع من الفاتورة أو من إيصال القبض المربوط بيها: نقدي، أو مصرف (تحويل أو بطاقة)، أو صك. "
             "اللي ما تقبضش مع الفاتورة يطلع آجل.",
             f"نسبة كل طريقة من صافي المبيعات: " + "، ".join(f"{m} {pct(t, sum(tot[1:1 + len(cols_m)])) * 100:.1f}%"
                                                     for m, t in zip(cols_m, tot[1:1 + len(cols_m)]) if t) if sum(tot[1:1 + len(cols_m)]) else ""]
    if inv and not linked:
        notes.append("ما فيش إيصالات قبض مربوطة بالفواتير بعد: يحتاج إعادة مزامنة كاملة بعد تحديث الربط، وإلا كل المبيعات تطلع آجل.")
    title = {"day": "المبيعات اليومية حسب طريقة الدفع", "week": "المبيعات الأسبوعية حسب طريقة الدفع",
             "month": "المبيعات الشهرية حسب طريقة الدفع", "quarter": "المبيعات ربع السنوية حسب طريقة الدفع",
             "year": "المبيعات السنوية حسب طريقة الدفع"}[gran]
    return rep("sales_payment", title,
               [col("الفترة", "text"), col("الفواتير", "int")] + [col(m + " (صافي)") for m in cols_m]
               + [col("صافي المبيعات"), col("منها مردودات")],
               rows, sc, total, notes=[n for n in notes if n],
               chart={"type": "bar", "labels": labels, "series": [{"name": m, "values": series[m]} for m in cols_m]})


def cash_payment(sc, gran=None):
    """Receipts and payments of each day (or period) by method, without transfers between our own boxes."""
    gran = gran or sc.gran
    # units whose invoices carry their own payments (Opera POS): sales receipts come from the invoices, which are
    # live, instead of the ledger, which only has what the system has posted
    pos = {pid for (pid,) in sc.rows(sc.base([Fact.project_id], "sales").where(Fact.extra.like('%"دفع"%')).distinct())}
    per = defaultdict(lambda: defaultdict(float))
    if pos:
        seen = set()
        q = sc.base([Fact.project_id, Fact.doc, Fact.date, Fact.extra], "sales").where(
            Fact.project_id.in_(pos), Fact.extra.like('%"دفع"%'))
        for pid, doc, d, extra in sc.rows(q):
            if (pid, doc) in seen or not d:
                continue
            seen.add((pid, doc))
            try:
                txt = (json.loads(extra) or {}).get("دفع", "")
            except ValueError:
                continue
            k = period_key(d, gran)
            for part in str(txt).split(";"):
                name, _, amt = part.rpartition(":")
                m = invoice_method(name)
                try:
                    amt = float(amt)
                except ValueError:
                    continue
                if not m or not amt:
                    continue
                if amt > 0:
                    per[k][("in", m)] += amt
                else:
                    per[k][("out", m)] -= amt
    q = sc.base([Fact.project_id, Fact.date, Fact.branch, Fact.channel, Fact.party, Fact.extra, Fact.amount,
                 func.coalesce(Fact.amount2, 0)], "cash")
    if sc.exchange:
        q = q.where(Fact.branch.notin_(sc.exchange))
    for pid, d, box, ch, party, extra, i, o in sc.rows(q):
        if not d or ch == "تحويلات داخلية" or (ch or "").startswith("رصيد افتتاحي"):
            continue
        if pid in pos and ch in ("مبيعات نقدية", "مردودات مبيعات"):
            continue
        k = period_key(d, gran)
        m = pay_method(box, extra)
        per[k][("in", m)] += float(i or 0)
        per[k][("out", m)] += float(o or 0)
    keys = [("in", m) for m in PAY_METHODS] + [("out", m) for m in PAY_METHODS]
    rows, labels, s_in, s_out = [], [], [], []
    tot = [0.0] * (len(keys) + 3)
    for k in period_keys(sc.start, sc.end, gran):
        vals = [per[k].get(x, 0.0) for x in keys]
        ti, to = sum(vals[:3]), sum(vals[3:])
        if gran == "day" and not (ti or to):
            continue
        rows.append([period_label(k, gran)] + vals[:3] + [ti] + vals[3:] + [to, ti - to])
        labels.append(period_label(k, gran)); s_in.append(ti); s_out.append(to)
        for j, v in enumerate(vals[:3] + [ti] + vals[3:] + [to, ti - to]):
            tot[j] += v
    cols = ([col("الفترة", "text")] + [col("مقبوض " + m) for m in PAY_METHODS] + [col("مجموع المقبوضات")]
            + [col("مدفوع " + m) for m in PAY_METHODS] + [col("مجموع المدفوعات"), col("الصافي")])
    return rep("cash_payment", "المقبوضات والمدفوعات حسب طريقة الدفع", cols, rows, sc, ["المجموع"] + tot,
               notes=["بدون التحويلات بين خزائنكم والأرصدة الافتتاحية" + ("، وبدون خزائن شركة الصرافة" if sc.exchange else "") + "."]
                     + (["مقبوضات المبيعات ومدفوعات المرتجعات من فواتير نقطة البيع نفسها (لحظية)، والباقي من القيود المرحّلة في المنظومة."] if pos else [])
                     + [
                      "الصك من نوع الإيصال في المنظومة، والمصرف من اسم الحساب اللي دخلت أو طلعت منه الفلوس، والباقي نقدي."],
               chart={"type": "bar", "labels": labels, "series": [{"name": "المقبوضات", "values": s_in}, {"name": "المدفوعات", "values": s_out}]})


def sales_items(sc, limit=150):
    q = (sc.base([Fact.item, func.sum(Fact.qty), func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0))],
                 "sales").where(Fact.item != "").group_by(Fact.item).order_by(func.sum(Fact.amount).desc()))
    data = sc.rows(q)
    total_amt = sum(float(r[2] or 0) for r in data) or 0
    rows = []
    for i, (item, qty, amt, cost) in enumerate(data[:limit], 1):
        amt, cost = float(amt or 0), float(cost or 0)
        rows.append([i, item, float(qty or 0), amt, amt - cost, pct(amt - cost, amt), pct(amt, total_amt)])
    notes = []
    if not data:
        notes.append("لا توجد مبيعات بالصنف. هذا التقرير يحتاج سطور الفواتير (الصنف والكمية) في ربط المبيعات.")
    top = rows[:12]
    return rep("sales_items", "مبيعات الأصناف",
               [col("#", "int"), col("الصنف", "text"), col("الكمية", "int"), col("قيمة المبيعات"),
                col("مجمل الربح"), col("الهامش", "pct"), col("الحصة", "pct")],
               rows, sc, ["", f"{len(data)} صنف", sum(float(r[1] or 0) for r in data), total_amt,
                          sum(r[4] for r in rows), None, 1.0 if total_amt else None],
               chart={"type": "hbar", "labels": [r[1] for r in top], "series": [{"name": "المبيعات", "values": [r[3] for r in top]}]},
               notes=notes)


def sales_customers(sc, limit=100):
    q = (sc.base([Fact.party, func.count(func.distinct(Fact.doc)), func.sum(Fact.amount), func.max(Fact.date)],
                 "sales").group_by(Fact.party).order_by(func.sum(Fact.amount).desc()))
    data = sc.rows(q)
    total = sum(float(r[2] or 0) for r in data) or 0
    bal = dict(bal_list(sc, "c"))
    rows, cum = [], 0.0
    for i, (party, inv, amt, last) in enumerate(data[:limit], 1):
        amt = float(amt or 0)
        cum += amt
        rows.append([i, party or "نقدي / غير محدد", int(inv or 0), amt, pct(amt, inv) if inv else None,
                     pct(amt, total), pct(cum, total), bal.get(party, 0.0), last])
    top = rows[:10]
    return rep("sales_customers", "مبيعات الزبائن",
               [col("#", "int"), col("الزبون", "text"), col("الفواتير", "int"), col("صافي المشتريات"),
                col("متوسط الفاتورة"), col("الحصة", "pct"), col("الحصة التراكمية", "pct"), col("الرصيد عليه"),
                col("آخر فاتورة", "date")],
               rows, sc, ["", f"{len(data)} زبون", sum(r[2] for r in rows), total, None, 1.0 if total else None, None,
                          sum(r[7] for r in rows), None],
               chart={"type": "hbar", "labels": [r[1] for r in top], "series": [{"name": "صافي المشتريات", "values": [r[3] for r in top]}]})


def sales_returns(sc):
    q = (sc.base([Fact.party, func.count(func.distinct(Fact.doc)), func.sum(Fact.amount)], "sales")
         .where(Fact.amount < 0).group_by(Fact.party).order_by(func.sum(Fact.amount)))
    rows = [[i, p or "غير محدد", int(n or 0), -float(a or 0)] for i, (p, n, a) in enumerate(sc.rows(q), 1)]
    return rep("sales_returns", "مردودات المبيعات",
               [col("#", "int"), col("الزبون", "text"), col("عدد المردودات", "int"), col("القيمة")],
               rows, sc, ["", "المجموع", sum(r[2] for r in rows), sum(r[3] for r in rows)])


# ================================================================== STOCK


def stock_rows(sc, at=None):
    """[(pid, warehouse, item, qty, value)] at date `at` (default report end).
    Current snapshot minus the stock movements after that date, valued at current unit cost."""
    at = at or sc.end
    key = ("_stk", at)
    cache = getattr(sc, "_cache", None)
    if cache is None:
        cache = sc._cache = {}
    if key in cache:
        return cache[key]
    cur = {}
    for pid, wh, it, q_, v in sc.rows(sc.base([Fact.project_id, Fact.branch, Fact.item, Fact.qty, Fact.amount], "stock", dated=False)):
        k = (pid, wh or "", it)
        a = cur.setdefault(k, [0.0, 0.0])
        a[0] += float(q_ or 0); a[1] += float(v or 0)
    if at < today():
        q = sc.base([Fact.project_id, Fact.branch, Fact.item, func.sum(Fact.qty), func.sum(Fact.amount)], "stock_moves",
                    start=at + timedelta(days=1), end=date(2999, 12, 31)).group_by(Fact.project_id, Fact.branch, Fact.item)
        for pid, wh, it, mq, mv in sc.rows(q):
            k = (pid, wh or "", it)
            a = cur.setdefault(k, [0.0, 0.0])
            unit = (a[1] / a[0]) if a[0] else ((float(mv or 0) / float(mq)) if mq else 0.0)
            a[0] -= float(mq or 0)
            a[1] = a[0] * unit
    out = [(k[0], k[1], k[2], v[0], v[1]) for k, v in cur.items() if abs(v[0]) > 1e-9]
    cache[key] = out
    return out


def has_moves(sc):
    return bool(sc.rows(sc.base([func.count(Fact.id)], "stock_moves", dated=False))[0][0])


def _stock_note(sc):
    if _past(sc) and not has_moves(sc):
        return ["الرصيد في تاريخ سابق يحتاج ربط حركة المخزون. المعروض هو الرصيد الحالي."]
    return []


def stock_units(sc):
    agg = defaultdict(lambda: [0, 0.0, 0.0])
    for pid, wh, it, q_, v in stock_rows(sc):
        a = agg[(pid, wh)]
        a[0] += 1; a[1] += q_; a[2] += v
    rows = [[sc.unit.get(pid, ""), wh or "—", n, q_, v] for (pid, wh), (n, q_, v) in agg.items()]
    rows.sort(key=lambda r: -r[4])
    tv = sum(r[4] for r in rows)
    for r in rows:
        r.append(pct(r[4], tv))
    return rep("stock_units", "أرصدة المخزون حسب الوحدة",
               [col("المنظومة", "text"), col("المخزن", "text"), col("عدد الأصناف", "int"), col("الكمية", "int"),
                col("القيمة بالتكلفة"), col("الحصة", "pct")],
               rows, sc, ["المجموع", "", sum(r[2] for r in rows), sum(r[3] for r in rows), tv, 1.0 if tv else None],
               chart={"type": "hbar", "labels": [f"{r[0]} — {r[1]}" for r in rows], "series": [{"name": "القيمة", "values": [r[4] for r in rows]}]},
               subtitle=as_of_text(sc), notes=_stock_note(sc))


def _item_codes(sc, items=None):
    """Best known item code per item name (prefers stock, then sales, then purchases)."""
    out = {}
    items_set = list({x for x in (items or []) if x}) if items is not None else None
    for ds in ("stock", "sales", "purchases"):
        if items_set is not None and len(items_set) == 0:
            break
        q = select(Fact.item, func.max(Fact.code)).where(
            Fact.project_id.in_(sc.pids), Fact.dataset == ds,
            Fact.item.isnot(None), Fact.item != "",
            Fact.code.isnot(None), Fact.code != ""
        )
        if items_set is not None and len(items_set) <= 800:
            q = q.where(Fact.item.in_(items_set))
        q = q.group_by(Fact.item)
        for it, cd in sc.rows(q):
            if it and cd and it not in out:
                out[it] = cd
    return out


def _stk_threshold(sc):
    try:
        v = int(float(sc.f.get("low_thr") or 3))
        return max(0, v)
    except Exception:
        return 3


def _match_stk_state(qty, state, thr):
    q = float(qty or 0)
    if state == "in":
        return q > 1e-9
    if state == "low":
        return 1e-9 < q <= thr
    if state == "zero":
        return abs(q) <= 1e-9
    if state == "neg":
        return q < -1e-9
    return True


def items_catalog(sc, limit=3000):
    """Item catalog showing code, name, unit, warehouse, quantity, and cost value.
    Supports filtering by warehouse, stock state (in/low/zero/neg), and searching by item name or code."""
    raw = list(stock_rows(sc))
    seen_items = {r[2] for r in raw}
    codes = _item_codes(sc, seen_items if len(seen_items) <= 800 else None)
    term = (sc.f.get("item") or "").strip()
    state = (sc.f.get("stk_state") or "").strip()
    thr = _stk_threshold(sc)
    if term or state == "zero":
        like = f"%{term}%" if term else ""
        found = {}
        for ds in ("stock", "sales", "purchases"):
            q = select(Fact.project_id, Fact.item, func.max(Fact.code)).where(
                Fact.project_id.in_(sc.pids), Fact.dataset == ds,
                Fact.item.isnot(None), Fact.item != ""
            )
            if term:
                q = q.where(or_(Fact.item.ilike(like), Fact.code.ilike(like)))
            q = q.group_by(Fact.project_id, Fact.item).limit(400 if not term else 150)
            for pid, it, cd in sc.rows(q):
                if it.startswith("مصاريف:"):
                    continue
                if cd and it not in codes:
                    codes[it] = cd
                found.setdefault(it, pid)
        missing_wh = "غير متوفر في هذا المخزن" if sc.f.get("warehouse") else "— (رصيد صفر)"
        for it, pid in found.items():
            if it not in seen_items:
                raw.append((pid, missing_wh, it, 0.0, 0.0))
                seen_items.add(it)
    counts = {
        "in": sum(1 for r in raw if r[3] > 1e-9),
        "low": sum(1 for r in raw if 1e-9 < r[3] <= thr),
        "zero": sum(1 for r in raw if abs(r[3]) <= 1e-9),
        "neg": sum(1 for r in raw if r[3] < -1e-9),
    }
    if state:
        raw = [r for r in raw if _match_stk_state(r[3], state, thr)]
    raw.sort(key=lambda r: (str(r[2] or ""), str(sc.unit.get(r[0], "")), str(r[1] or "")))
    shown_items = {r[2] for r in raw}
    rows, styles = [], []
    for i, (pid, wh, it, q_, v) in enumerate(raw[:limit], 1):
        rows.append([i, codes.get(it, ""), it, sc.unit.get(pid, ""), wh or "—", q_, v, (pct(v, q_) if q_ else None)])
        styles.append("warn" if q_ <= 1e-9 else ("low" if q_ <= thr else ""))
    warehouses = {r[1] for r in raw if r[1] and r[1] not in ("—", "— (رصيد صفر)", "غير متوفر في هذا المخزن")}
    notes = _stock_note(sc) + [
        f"عدد الأصناف الفريدة: {len(shown_items)} صنف · المخازن: {len(warehouses)} | متوفر: {counts['in']} · كمية قليلة (≤{thr}): {counts['low']} · نافد: {counts['zero']} · سالب: {counts['neg']}.",
        "الألوان: الأحمر = نافد أو سالب · الأصفر = كمية قليلة. اضغط على اسم أي صنف لعرض بطاقته وتفاصيل مخازنه.",
    ]
    if len(raw) > limit:
        notes.append(f"معروض أول {limit} سطر من {len(raw)}. استخدم البحث بالصنف أو اختيار المخزن لتضييق النتيجة.")
    return rep("items_catalog", "تقرير الأصناف (الاسم والكود والمخزن)",
               [col("#", "int"), col("الكود", "text"), col("الصنف", "text"), col("المنظومة", "text"),
                col("المخزن", "text"), col("الكمية", "int"), col("القيمة بالتكلفة"), col("تكلفة الوحدة")],
               rows, sc,
               ["", "", f"{len(shown_items)} صنف ({len(raw)} سطر)", "", "", sum(r[3] for r in raw), sum(r[4] for r in raw), None],
               styles=styles,
               subtitle=as_of_text(sc) + (" · المخزن: " + sc.f["warehouse"] if sc.f.get("warehouse") else " · كل المخازن"),
               notes=notes)


def items_matrix(sc, limit=2000):
    """One row per item with a column per warehouse, grand total, and automatic transfer suggestion."""
    raw = list(stock_rows(sc))
    multi_unit = len(sc.unit) > 1
    wh_totals = defaultdict(float)
    agg = {}
    for pid, wh, it, q_, v in raw:
        wname = wh or "—"
        if multi_unit:
            wname = f"{sc.unit.get(pid, '')} — {wname}"
        wh_totals[wname] += abs(float(v or 0)) + abs(float(q_ or 0))
        a = agg.setdefault(it, {})
        a[wname] = a.get(wname, 0.0) + float(q_ or 0)
    ordered_whs = [w for w, _ in sorted(wh_totals.items(), key=lambda kv: -kv[1])]
    capped = len(ordered_whs) > 10
    wh_cols = ordered_whs[:9] + ["مخازن أخرى"] if capped else ordered_whs
    codes = _item_codes(sc, list(agg) if len(agg) <= 800 else None)
    state = (sc.f.get("stk_state") or "").strip()
    thr = _stk_threshold(sc)
    entries = []
    for it, wmap in agg.items():
        if capped:
            other = sum(v for k, v in wmap.items() if k not in wh_cols[:9])
            row_map = {k: wmap.get(k, 0.0) for k in wh_cols[:9]}
            row_map["مخازن أخرى"] = other
        else:
            row_map = {k: wmap.get(k, 0.0) for k in wh_cols}
        tot_q = sum(wmap.values())
        if state and not _match_stk_state(tot_q, state, thr):
            continue
        suggestion = ""
        if len(ordered_whs) >= 2:
            full_map = {w: wmap.get(w, 0.0) for w in ordered_whs}
            src, src_q = max(full_map.items(), key=lambda kv: kv[1])
            dst, dst_q = min(full_map.items(), key=lambda kv: kv[1])
            if src != dst and src_q >= max(thr + 2, 4) and dst_q <= 1:
                move = max(1, min(int(src_q - max(thr, 2)), int((src_q - max(dst_q, 0)) / 2)))
                if move >= 1:
                    suggestion = f"حوّل {move} من {src} ← {dst}"
        entries.append((it, row_map, tot_q, suggestion))
    entries.sort(key=lambda e: (- (1 if e[3] else 0), -e[2], str(e[0])))
    rows, styles = [], []
    for i, (it, row_map, tot_q, suggestion) in enumerate(entries[:limit], 1):
        rows.append([i, codes.get(it, ""), it] + [row_map.get(w, 0.0) for w in wh_cols] + [tot_q, suggestion])
        styles.append("warn" if tot_q <= 1e-9 else ("low" if tot_q <= thr else ""))
    cols = ([col("#", "int"), col("الكود", "text"), col("الصنف", "text")]
            + [col(w, "int") for w in wh_cols]
            + [col("الإجمالي", "int"), col("اقتراح تحويل", "text")])
    tot_row = (["", "", f"{len(entries)} صنف"]
               + [sum(e[1].get(w, 0.0) for e in entries) for w in wh_cols]
               + [sum(e[2] for e in entries), f"{sum(1 for e in entries if e[3])} اقتراح"])
    notes = _stock_note(sc) + [
        "يعرض كل صنف في سطر واحد مع كميته في كل مخزن وإجماليه، ويقترح تحويل تلقائي عندما يوجد فائض في مخزن ونقص/نفاد في مخزن آخر.",
        f"الألوان: الأحمر = الإجمالي صفر أو سالب · الأصفر = إجمالي قليل ({thr} أو أقل).",
    ]
    return rep("items_matrix", "مصفوفة المخازن (توزيع الأصناف واقتراح التحويل)",
               cols, rows, sc, tot_row, styles=styles,
               subtitle=as_of_text(sc) + f" · {len(ordered_whs)} مخزن", notes=notes)


def stock_items(sc, limit=1000):
    data = sorted(stock_rows(sc), key=lambda r: -r[4])
    rows = [[i, it, sc.unit.get(pid, ""), wh or "—", q_, v, pct(v, q_)] for i, (pid, wh, it, q_, v) in enumerate(data[:limit], 1)]
    return rep("stock_items", "أرصدة الأصناف",
               [col("#", "int"), col("الصنف", "text"), col("المنظومة", "text"), col("المخزن", "text"),
                col("الكمية", "int"), col("القيمة بالتكلفة"), col("تكلفة الوحدة")],
               rows, sc, ["", f"{len(data)} صنف", "", "", sum(r[3] for r in data), sum(r[4] for r in data), None],
               subtitle=as_of_text(sc) + " · مرتبة حسب القيمة", notes=_stock_note(sc))


def stock_low(sc, threshold=3, limit=300):
    data = sorted([r for r in stock_rows(sc) if r[3] <= threshold], key=lambda r: r[3])
    rows = [[i, it, sc.unit.get(pid, ""), wh or "—", q_] for i, (pid, wh, it, q_, v) in enumerate(data[:limit], 1)]
    return rep("stock_low", "أصناف تحت الحد الأدنى",
               [col("#", "int"), col("الصنف", "text"), col("المنظومة", "text"), col("المخزن", "text"), col("الرصيد", "int")],
               rows, sc, subtitle=f"{as_of_text(sc)} · الرصيد {threshold} أو أقل (السالب يعني خطأ في الحركة)")


def _item_sales(sc, since=None):
    """Customer sales per item across the scope (internal transfers excluded): {item: [qty, amount, cost, last_date]}."""
    q = sc.base([Fact.item, func.sum(Fact.qty), func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0)), func.max(Fact.date)],
                "sales", dated=False).group_by(Fact.item)
    if since:
        q = q.where(Fact.date >= since)
    return {it: [float(a or 0), float(b or 0), float(c or 0), d] for it, a, b, c, d in sc.rows(q)}


def _item_stock(sc):
    """Current stock per item across all units: {item: [qty, value]}."""
    out = defaultdict(lambda: [0.0, 0.0])
    for pid, wh, it, q_, v in stock_rows(sc, today()):
        out[it][0] += q_
        out[it][1] += v
    return out


def stock_dead(sc, min_days=60, limit=1000):
    """Slow and dead stock: items with stock on hand, how long since they last sold, and the money tied up."""
    stock = _item_stock(sc)
    last_sale = {it: v[3] for it, v in _item_sales(sc).items()}
    sold90 = _item_sales(sc, today() - timedelta(days=90))
    last_in = {}
    for it, d in sc.rows(sc.base([Fact.item, func.max(Fact.date)], "purchases", dated=False).group_by(Fact.item)):
        last_in[it] = d
    rows = []
    for it, (q_, v) in stock.items():
        if q_ <= 0:
            continue
        ls = last_sale.get(it)
        ref = ls or last_in.get(it)
        days = (today() - ref).days if ref else None
        if days is not None and days < min_days:
            continue
        rows.append([it, q_, v, ls, last_in.get(it), days, sold90.get(it, [0])[0]])
    rows.sort(key=lambda r: -r[2])
    tot_v = sum(r[2] for r in rows)
    all_v = sum(v for q_, v in stock.values() if q_ > 0)
    buckets = defaultdict(float)
    for r in rows:
        d = r[5]
        b = "ما تباع أبداً" if r[3] is None else ("أكثر من سنة" if d > 365 else "6 – 12 شهر" if d > 180 else "3 – 6 شهور" if d > 90 else "2 – 3 شهور")
        buckets[b] += r[2]
    order = ["ما تباع أبداً", "أكثر من سنة", "6 – 12 شهر", "3 – 6 شهور", "2 – 3 شهور"]
    out = [[i, r[0], r[1], r[2], r[3], r[4], r[5], r[6]] for i, r in enumerate(rows[:limit], 1)]
    return rep("stock_dead", "الأصناف الراكدة",
               [col("#", "int"), col("الصنف", "text"), col("الرصيد", "int"), col("القيمة المحبوسة"), col("آخر بيع", "date"),
                col("آخر شراء", "date"), col("أيام بدون بيع", "int"), col("مباع آخر 90 يوم", "int")],
               out, sc, ["", f"{len(rows)} صنف", sum(r[1] for r in rows), tot_v, None, None, None, None],
               chart={"type": "hbar", "labels": [b for b in order if buckets.get(b)], "series": [{"name": "القيمة", "values": [buckets[b] for b in order if buckets.get(b)]}]},
               subtitle=f"كما في {today().strftime('%d/%m/%Y')} · أصناف عندها رصيد وما تباعتش من {min_days} يوم أو أكثر",
               notes=[f"قيمة الراكد {tot_v:,.0f} من مخزون قيمته {all_v:,.0f} ({(pct(tot_v, all_v) or 0):.1%}).",
                      "أيام بدون بيع تنحسب من آخر بيع لزبون؛ الصنف اللي ما تباعش أبداً تنحسب من آخر شراء. التحويل للمحل مش بيع."])


def stock_reorder(sc, window=90, lead_days=90, cover_days=60, limit=600):
    """What to order next: sales speed over the last `window` days against stock on hand."""
    stock = _item_stock(sc)
    sold = _item_sales(sc, today() - timedelta(days=window))
    rows = []
    for it, (sq, sa, scost, last) in sold.items():
        if sq <= 0:
            continue
        per_day = sq / window
        q_, v = stock.get(it, [0.0, 0.0])
        cover = q_ / per_day if per_day else None
        need = max(0.0, per_day * (lead_days + cover_days) - max(q_, 0))
        unit_cost = (v / q_) if q_ > 0 else (scost / sq if sq else 0)
        if cover is not None and cover >= lead_days + cover_days:
            continue
        rows.append([it, sq, per_day * 30, q_, cover, need, need * unit_cost, last])
    rows.sort(key=lambda r: (r[4] if r[4] is not None else 0))
    out = [[i] + r for i, r in enumerate(rows[:limit], 1)]
    urgent = sum(1 for r in rows if r[4] is not None and r[4] < lead_days)
    return rep("stock_reorder", "اقتراح الطلبية الجاية",
               [col("#", "int"), col("الصنف", "text"), col(f"مباع آخر {window} يوم", "int"), col("البيع في الشهر", "int"),
                col("الرصيد الحالي", "int"), col("يكفي (يوم)", "int"), col("الكمية المقترحة", "int"), col("تكلفتها التقريبية"), col("آخر بيع", "date")],
               out, sc, ["", f"{len(rows)} صنف", None, None, None, None, sum(r[5] for r in rows), sum(r[6] for r in rows), None],
               subtitle=f"سرعة البيع من آخر {window} يوم · مدة وصول الطلبية {lead_days} يوم + مخزون أمان {cover_days} يوم",
               notes=[f"{urgent} صنف رصيده ما يكفيش لين توصل طلبية جديدة ({lead_days} يوم). مرتبة من الأقرب للنفاد.",
                      "الكمية المقترحة = سرعة البيع × (مدة الوصول + مخزون الأمان) − الرصيد الحالي في المحل والمخزن مع بعض."])


def stock_movement(sc, limit=1500):
    """Opening, in, out and closing per item for the period."""
    if not has_moves(sc):
        return rep("stock_movement", "حركة المخزون خلال الفترة", [col("الصنف", "text")], [], sc,
                   notes=["يحتاج ربط حركة المخزون (stock_moves) من المنظومة."])
    closing = {(p, w, i): (q_, v) for p, w, i, q_, v in stock_rows(sc)}
    q = sc.base([Fact.project_id, Fact.branch, Fact.item, Fact.channel,
                 func.sum(case((Fact.qty > 0, Fact.qty), else_=0)), func.sum(case((Fact.qty < 0, -Fact.qty), else_=0)),
                 func.sum(case((Fact.qty > 0, Fact.amount), else_=0)), func.sum(case((Fact.qty < 0, -Fact.amount), else_=0))],
                "stock_moves").group_by(Fact.project_id, Fact.branch, Fact.item, Fact.channel)
    mv = defaultdict(lambda: {"in": 0.0, "out": 0.0, "vin": 0.0, "vout": 0.0, "sold": 0.0, "bought": 0.0})
    for pid, wh, it, kind, qi, qo, vi, vo in sc.rows(q):
        m = mv[(pid, wh or "", it)]
        m["in"] += float(qi or 0); m["out"] += float(qo or 0); m["vin"] += float(vi or 0); m["vout"] += float(vo or 0)
        if kind and "بيع" in kind and "مرتجع" not in kind:
            m["sold"] += float(qo or 0)
        if kind and "شراء" in kind and "مرتجع" not in kind:
            m["bought"] += float(qi or 0)
    rows = []
    for k in set(closing) | set(mv):
        cq, cv = closing.get(k, (0.0, 0.0))
        m = mv.get(k, {"in": 0.0, "out": 0.0, "vin": 0.0, "vout": 0.0, "sold": 0.0, "bought": 0.0})
        oq = cq - m["in"] + m["out"]
        unit = cv / cq if cq else ((m["vin"] / m["in"]) if m["in"] else 0.0)
        rows.append([k[2], sc.unit.get(k[0], ""), k[1] or "—", oq, m["in"], m["out"], cq, cv if cq else 0.0, oq * unit])
    rows.sort(key=lambda r: -(r[5] + r[4]))
    rows = rows[:limit]
    for i, r in enumerate(rows, 1):
        r.insert(0, i)
    tot = ["", f"{len(rows)} صنف", "", "", sum(r[4] for r in rows), sum(r[5] for r in rows), sum(r[6] for r in rows),
           sum(r[7] for r in rows), sum(r[8] for r in rows)]
    for r in rows:
        r.pop()   # opening value used only for checks
    return rep("stock_movement", "حركة المخزون خلال الفترة (أول المدة، وارد، صادر، آخر المدة)",
               [col("#", "int"), col("الصنف", "text"), col("المنظومة", "text"), col("المخزن", "text"), col("رصيد أول المدة", "int"),
                col("الوارد", "int"), col("الصادر", "int"), col("رصيد آخر المدة", "int"), col("قيمة آخر المدة")],
               rows, sc, tot[:9], notes=["الوارد: مشتريات ومرتجعات بيع وتسويات جرد. الصادر: مبيعات ومرتجعات شراء وتالف."])


def _item_stock_by_wh(sc, item, at=None):
    """[(pid, warehouse, qty, value)] for one item across ALL warehouses in sc.pids."""
    at = at or sc.end
    cur = {}
    q = select(Fact.project_id, Fact.branch, Fact.qty, Fact.amount).where(
        Fact.project_id.in_(sc.pids), Fact.dataset == "stock", Fact.item == item
    )
    for pid, wh, q_, v in sc.rows(q):
        k = (pid, wh or "")
        a = cur.setdefault(k, [0.0, 0.0])
        a[0] += float(q_ or 0)
        a[1] += float(v or 0)
    if at < today():
        qm = select(Fact.project_id, Fact.branch, func.sum(Fact.qty), func.sum(Fact.amount)).where(
            Fact.project_id.in_(sc.pids), Fact.dataset == "stock_moves", Fact.item == item,
            Fact.date >= at + timedelta(days=1), Fact.date <= date(2999, 12, 31)
        ).group_by(Fact.project_id, Fact.branch)
        for pid, wh, mq, mv in sc.rows(qm):
            k = (pid, wh or "")
            a = cur.setdefault(k, [0.0, 0.0])
            unit = (a[1] / a[0]) if a[0] else ((float(mv or 0) / float(mq)) if mq else 0.0)
            a[0] -= float(mq or 0)
            a[1] = a[0] * unit
    return [(k[0], k[1], v[0], v[1]) for k, v in cur.items() if abs(v[0]) > 1e-9]


def item_warehouses(sc, item):
    """Breakdown of one item's balance across all warehouses."""
    data = sorted(_item_stock_by_wh(sc, item), key=lambda r: -r[2])
    info = item_info(sc, item)
    rows = [[sc.unit.get(pid, ""), wh or "—", q_, v, (pct(v, q_) if q_ else None)] for pid, wh, q_, v in data]
    r = rep("item_warehouses", f"أرصدة الصنف في المخازن: {item}",
            [col("المنظومة", "text"), col("المخزن", "text"), col("الكمية", "int"),
             col("القيمة بالتكلفة"), col("تكلفة الوحدة")],
            rows, sc,
            ["الإجمالي", f"{len(rows)} مخزن", sum(x[2] for x in data), sum(x[3] for x in data), None],
            subtitle=as_of_text(sc),
            notes=_stock_note(sc) + ([] if rows else ["لا يوجد رصيد متوفر حالياً لهذا الصنف في المخازن المسجلة."]))
    r["info"] = info
    return r


def item_card(sc, item):
    """Movement card for one item with running balance."""
    q = (sc.base([Fact.date, Fact.doc, Fact.channel, Fact.branch, Fact.qty, Fact.amount], "stock_moves")
         .where(Fact.item == item).order_by(Fact.date, Fact.id))
    data = sc.rows(q)
    opening = sum(r[3] for r in stock_rows(sc, sc.start - timedelta(days=1)) if r[2] == item)
    bal = opening
    rows = [["", "", "رصيد أول المدة", "", None, None, bal]]
    for d, doc, kind, wh, q_, v in data:
        q_ = float(q_ or 0)
        bal += q_
        rows.append([d, doc, kind or "", wh or "", q_ if q_ > 0 else None, -q_ if q_ < 0 else None, bal])
    r = rep("item_card", f"كارت الصنف: {item}",
            [col("التاريخ", "date"), col("المستند", "text"), col("الحركة", "text"), col("المخزن", "text"),
             col("وارد", "int"), col("صادر", "int"), col("الرصيد", "int")], rows, sc)
    r["info"] = item_info(sc, item)
    return r


def item_info(sc, item):
    """Code and attributes of an item, from its latest purchase (or sale / stock) line."""
    info = {}
    for ds in ("stock", "sales", "purchases"):
        q = (select(Fact.code, Fact.extra).where(Fact.project_id.in_(sc.pids), Fact.dataset == ds, Fact.item == item)
             .order_by(Fact.date.desc().nullslast(), Fact.id.desc()).limit(20))
        for code, extra in sc.rows(q):
            if code:
                info.setdefault("الكود", code)
            try:
                for k, v in json.loads(extra or "{}").items():
                    if k not in HEADER_KEYS and v not in (None, ""):
                        info.setdefault(k, v)
            except ValueError:
                pass
    stock = _item_stock_by_wh(sc, item)
    tot_sq = sum(x[2] for x in stock)
    tot_sv = sum(x[3] for x in stock)
    unit_cost = (tot_sv / tot_sq) if tot_sq > 0 else None
    if stock:
        info["الرصيد الحالي"] = f"{tot_sq:,.0f}"
        info["عدد المخازن"] = str(len(stock))
        info["قيمة الرصيد بالتكلفة"] = f"{tot_sv:,.0f}"
        if unit_cost is not None:
            info["تكلفة الوحدة (المخزون)"] = f"{unit_cost:,.2f}"
    # Commercial info: last purchase & supplier
    lp = sc.rows(select(Fact.date, Fact.party, Fact.qty, Fact.amount).where(
        Fact.project_id.in_(sc.pids), Fact.dataset == "purchases", Fact.item == item,
        func.coalesce(Fact.channel, "") != PEXP, Fact.qty > 0
    ).order_by(Fact.date.desc().nullslast(), Fact.id.desc()).limit(1))
    if lp:
        l_dt, l_sup, l_qty, l_amt = lp[0]
        if l_sup:
            info["آخر مورد"] = l_sup
        if l_qty and float(l_qty) > 0:
            info["آخر سعر شراء"] = f"{float(l_amt or 0) / float(l_qty):,.2f}" + (f" ({l_dt.strftime('%d/%m/%Y')})" if l_dt else "")
    # Commercial info: 90-day sales speed, average selling price & estimated margin
    d90 = today() - timedelta(days=90)
    s90 = sc.rows(select(func.sum(Fact.qty), func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0))).where(
        Fact.project_id.in_(sc.pids), Fact.dataset == "sales", Fact.item == item,
        Fact.date >= d90, Fact.qty > 0
    ))
    sq90, sa90, sc90 = (float(s90[0][0] or 0), float(s90[0][1] or 0), float(s90[0][2] or 0)) if s90 else (0.0, 0.0, 0.0)
    if sq90 > 0:
        avg_sale = sa90 / sq90
        info["متوسط سعر البيع (90 يوم)"] = f"{avg_sale:,.2f}"
        info["المباع آخر 90 يوم"] = f"{sq90:,.0f} (حوالي {sq90 / 3:,.1f}/شهر)"
        ref_cost = unit_cost if unit_cost is not None else ((sc90 / sq90) if sc90 > 0 else None)
        if ref_cost is not None and avg_sale > 0:
            info["هامش الربح التقديري"] = f"{((avg_sale - ref_cost) / avg_sale) * 100:,.1f}%"
    for k in ("متوسط التكلفة الحالي", "آخر تكلفة"):
        if isinstance(info.get(k), (int, float)):
            info[k] = f"{info[k]:,.3f}"
    return info


# ================================================================== DOCUMENTS AND STATEMENTS


HEADER_KEYS = ("رقم الفاتورة في المنظومة", "مرجع المورد", "ملاحظات")
EXTRA_ORDER = ["الموديل", "الوحدة", "الباركود", "التصنيف", "الموقع", "متوسط التكلفة الحالي", "آخر تكلفة"]
DOC_DATASETS = ("purchases", "sales", "adjustments", "cash", "expenses", "stock_moves")


def doc_detail(sc, doc, ds=""):
    """Everything recorded under one document number: header, lines, purchase expenses, totals."""
    order = [ds] if ds in DOC_DATASETS else list(DOC_DATASETS)
    for d in order:
        q = (select(Fact.date, Fact.branch, Fact.channel, Fact.party, Fact.item, Fact.qty, Fact.amount, Fact.amount2,
                    Fact.currency, Fact.fx, Fact.rate, Fact.project_id, Fact.code, Fact.extra)
             .where(Fact.project_id.in_(sc.pids), Fact.dataset == d, Fact.doc == doc).order_by(Fact.id))
        rows = sc.rows(q)
        if rows:
            break
    else:
        return None
    def ex(v):
        try:
            return json.loads(v or "{}")
        except ValueError:
            return {}

    head = ex(rows[0][13])
    out = {"doc": doc, "head": {k: head.get(k) for k in HEADER_KEYS if head.get(k) not in (None, "")}, "ds": d, "date": rows[0][0], "unit": sc.unit.get(rows[0][11], ""), "lines": [], "expenses": [],
           "party": "", "branch": "", "currency": "", "rate": None}
    if d == "purchases":
        goods = [r for r in rows if (r[2] or "") != PEXP]
        exps = [r for r in rows if (r[2] or "") == PEXP]
        gtot = sum(float(r[6] or 0) for r in goods)
        etot = sum(float(r[6] or 0) for r in exps)
        if goods:
            out.update(party=goods[0][3] or "", branch=goods[0][1] or "", currency=(goods[0][8] or "").strip(),
                       rate=float(goods[0][10]) if goods[0][10] else None)
        for dt, br, ch, party, item, qty, amt, a2, cur, fx, rate, pid, code, extra in goods:
            qty, amt = float(qty or 0), float(amt or 0)
            fxv = float(fx) if fx is not None else amt
            share = amt / gtot if gtot else 0
            landed = amt + etot * share
            out["lines"].append({"item": item, "qty": qty, "price": amt / qty if qty else None, "amount": amt,
                                 "fx": fxv, "fx_price": fxv / qty if qty else None, "exp": etot * share,
                                 "landed": landed, "landed_unit": landed / qty if qty else None, "branch": br,
                                 "code": code or "", "extra": {k: v for k, v in ex(extra).items() if k not in HEADER_KEYS}})
        for dt, br, ch, party, item, qty, amt, a2, cur, fx, rate, pid, code, extra in exps:
            txt = (item or "").replace("مصاريف: ", "", 1)
            cat, _, desc = txt.partition(" — ")
            out["expenses"].append({"cat": cat, "desc": desc, "party": party or "مدفوعة مباشرة", "amount": float(amt or 0)})
        out["totals"] = {"goods": gtot, "goods_fx": sum(l["fx"] for l in out["lines"]), "exp": etot, "landed": gtot + etot,
                         "qty": sum(l["qty"] for l in out["lines"]), "exp_pct": pct(etot, gtot)}
    elif d == "sales":
        out.update(party=rows[0][3] or "", branch=rows[0][1] or "", channel=rows[0][2] or "")
        for dt, br, ch, party, item, qty, amt, cost, cur, fx, rate, pid, code, extra in rows:
            qty, amt = float(qty or 0), float(amt or 0)
            c = float(cost) if cost is not None else None
            out["lines"].append({"code": code or "", "extra": {k: v for k, v in ex(extra).items() if k not in HEADER_KEYS}, "item": item, "qty": qty, "price": amt / qty if qty else None, "amount": amt, "cost": c,
                                 "profit": amt - c if c is not None else None, "margin": pct(amt - c, amt) if c is not None else None})
        amt = sum(l["amount"] for l in out["lines"])
        cost = sum(l["cost"] or 0 for l in out["lines"])
        out["totals"] = {"amount": amt, "cost": cost, "profit": amt - cost, "margin": pct(amt - cost, amt),
                         "qty": sum(l["qty"] for l in out["lines"])}
        out["internal"] = out["party"] in sc.internal
    elif d == "adjustments":
        r = rows[0]
        out.update(party=r[3] or "", kind=r[2] or "", desc=r[4] or "", debit=float(r[6] or 0), credit=float(r[7] or 0),
                   currency=(r[8] or "").strip(), fx=float(r[9]) if r[9] is not None else None, rate=float(r[10]) if r[10] else None)
    else:
        for dt, br, ch, party, item, qty, amt, a2, cur, fx, rate, pid, code, extra in rows:
            out["lines"].append({"branch": br, "kind": ch, "party": party, "item": item, "qty": float(qty or 0),
                                 "amount": float(amt or 0), "amount2": float(a2 or 0)})
        out["party"] = rows[0][3] or ""
    # attribute columns that have a value on at least one line, in a stable order
    keys = []
    for l in out["lines"]:
        for k, v in (l.get("extra") or {}).items():
            if v not in (None, "", 0) and k not in keys:
                keys.append(k)
    out["extra_keys"] = [k for k in EXTRA_ORDER if k in keys] + [k for k in keys if k not in EXTRA_ORDER]
    return out


def statement(sc, party):
    """Account statement of one party: opening balance, every movement with a running balance, closing balance.
    Debit (+) = the party owes us; credit (-) = we owe the party."""
    def rows(ds, cols, start=None, end=None):
        q = select(*cols).where(Fact.project_id.in_(sc.pids), Fact.dataset == ds, Fact.party == party)
        if start:
            q = q.where(Fact.date >= start)
        if end:
            q = q.where(Fact.date <= end)
        return sc.rows(q.order_by(Fact.date, Fact.id))

    kinds = [kind_words(ch) for ch, in rows("balances", [Fact.channel])]
    kind = kinds[0] if kinds else "c"
    now_bal = 0.0
    for a, ch in rows("balances", [Fact.amount, Fact.channel]):
        now_bal += (-1 if kind_words(ch) == "s" else 1) * float(a or 0)
    moves = []
    for d, doc, item, a, cur, fx in rows("sales", [Fact.date, Fact.doc, Fact.item, Fact.amount, Fact.currency, Fact.fx]):
        moves.append([d, doc, "فاتورة بيع" if float(a or 0) >= 0 else "مردود بيع", "", float(a or 0)])
    pdocs = defaultdict(lambda: [None, 0.0, 0.0, "", None])
    for d, doc, ch, a, cur, fx in rows("purchases", [Fact.date, Fact.doc, Fact.channel, Fact.amount, Fact.currency, Fact.fx]):
        x = pdocs[(doc, ch == PEXP)]
        x[0] = x[0] or d
        x[1] += float(a or 0)
        x[2] += float(fx) if fx is not None else float(a or 0)
        x[3] = (cur or "").strip() or x[3]
    for (doc, is_exp), (d, a, fx, cur, _) in pdocs.items():
        desc = (f"{fx:,.0f} {cur}" if cur else "")
        moves.append([d, doc, "مصاريف على فاتورة شراء" if is_exp else "فاتورة شراء", desc, -a])
    for d, doc, ch, item, i, o, cur, fx in rows("cash", [Fact.date, Fact.doc, Fact.channel, Fact.item, Fact.amount,
                                                       func.coalesce(Fact.amount2, 0), Fact.currency, Fact.fx]):
        i, o = float(i or 0), float(o or 0)
        if kind == "e" and ch and "رواتب" in ch:
            continue
        cur = (cur or "").strip()
        desc = (item or "") + (f" ({float(fx):,.0f} {cur})" if cur and fx is not None else "")
        if i:
            moves.append([d, doc, "إيصال قبض", desc, -i])
        if o:
            moves.append([d, doc, "إذن صرف", desc, o])
    for d, doc, item, dr, cr, cur, fx in rows("adjustments", [Fact.date, Fact.doc, Fact.item, Fact.amount,
                                                             func.coalesce(Fact.amount2, 0), Fact.currency, Fact.fx]):
        cur = (cur or "").strip()
        desc = (item or "") + (f" ({float(fx):,.0f} {cur})" if cur and fx is not None else "")
        moves.append([d, doc, "إيصال تعديل", desc, float(dr or 0) - float(cr or 0)])
    moves.sort(key=lambda m: (m[0] or date(1900, 1, 1), m[1] or ""))
    after = sum(m[4] for m in moves if m[0] and m[0] >= sc.start)
    opening = now_bal - after
    out_rows = [[None, "", "رصيد أول المدة", "", None, None, opening]]
    bal, dr_t, cr_t = opening, 0.0, 0.0
    for d, doc, kind_lbl, desc, v in moves:
        if not d or d < sc.start or d > sc.end:
            continue
        bal += v
        dr_t += v if v > 0 else 0
        cr_t += -v if v < 0 else 0
        out_rows.append([d, doc, kind_lbl, desc, v if v > 0 else None, -v if v < 0 else None, bal])
    styles = ["sub"] + [""] * (len(out_rows) - 1)
    who = {"s": "مورد", "e": "موظف"}.get(kind, "عميل")
    sign = "مدين (عليه لنا)" if bal > 0.005 else "دائن (له علينا)" if bal < -0.005 else "مسدد"
    r = rep("statement", f"كشف حساب: {party}",
            [col("التاريخ", "date"), col("المستند", "text"), col("البيان", "text"), col("التفاصيل", "text"),
             col("مدين"), col("دائن"), col("الرصيد")], out_rows, sc,
            ["", "", "رصيد آخر المدة", sign, dr_t, cr_t, bal], styles=styles,
            subtitle=f"{who} · {sc.period_text} · الرصيد الموجب مدين والسالب دائن",
            notes=["رصيد أول المدة محسوب من الرصيد الحالي في المنظومة مع خصم الحركات من بداية الفترة."
                   + (" رواتب الموظف لا تظهر هنا (تُسجل في المنظومة كاستحقاق)." if kind == "e" else "")])
    r["party"] = party
    return r


def invoice_tracking(sc, doc=None):
    """What happened to the goods of one purchase invoice: issued to sister units, sold to customers, left in stock.
    Every movement of the same item from the invoice date onwards is counted (items matched by name across units)."""
    doc = doc or getattr(sc, "doc", "")
    title = f"تتبع مبيعات فاتورة الشراء {doc}"
    lines = sc.rows(select(Fact.project_id, Fact.date, Fact.item, Fact.code, Fact.qty, Fact.amount, Fact.party)
                    .where(Fact.project_id.in_(sc.pids), Fact.dataset == "purchases", Fact.doc == doc,
                           func.coalesce(Fact.channel, "") != PEXP))
    if not lines:
        return rep("invoice_track", title, [col("البند", "text")], [], sc,
                   notes=["اختار فاتورة شراء: افتح الفاتورة واضغط تتبع مبيعات الفاتورة."])
    inv_pid, d0, supplier = lines[0][0], min(l[1] for l in lines if l[1]), lines[0][6] or ""
    bought = {}
    for pid, d, item, code, q_, a, _ in lines:
        b = bought.setdefault(item, {"code": code or "", "qty": 0.0, "cost": 0.0})
        b["qty"] += float(q_ or 0)
        b["cost"] += float(a or 0)
    items = list(bought)
    # sister units: every project that shares a report group with the invoice's unit
    units = set(sc.pids)
    for grp in load_groups(sc.db):
        pids = [int(x) for x in grp.get("projects", [])]
        if inv_pid in pids:
            units |= set(pids)
    internal = set(sc.internal)
    for grp in load_groups(sc.db):
        if inv_pid in [int(x) for x in grp.get("projects", [])]:
            internal |= {n.strip() for n in grp.get("internal", []) if n.strip()}
    issued, sold = defaultdict(float), defaultdict(lambda: [0.0, 0.0, 0.0, None])
    q = (select(Fact.project_id, Fact.item, Fact.party, Fact.qty, Fact.amount, func.coalesce(Fact.amount2, 0), Fact.date)
         .where(Fact.project_id.in_(units), Fact.dataset == "sales", Fact.item.in_(items), Fact.date >= d0))
    for pid, item, party, q_, a, c, d in sc.rows(q):
        if party in internal:
            if pid == inv_pid:
                issued[item] += float(q_ or 0)
            continue
        x = sold[item]
        x[0] += float(q_ or 0); x[1] += float(a or 0); x[2] += float(c or 0)
        x[3] = max(x[3], d) if x[3] else d
    stock_inv, stock_other = defaultdict(float), defaultdict(float)
    q = select(Fact.project_id, Fact.item, Fact.qty).where(Fact.project_id.in_(units), Fact.dataset == "stock", Fact.item.in_(items))
    for pid, item, q_ in sc.rows(q):
        (stock_inv if pid == inv_pid else stock_other)[item] += float(q_ or 0)
    names = {pid: n for pid, n in sc.rows(select(Project.id, Project.name).where(Project.id.in_(units)))}
    rows = []
    for item in sorted(items, key=lambda i: -bought[i]["qty"]):
        b = bought[item]
        sq, sa, scost, last = sold[item]
        unit_cost = b["cost"] / b["qty"] if b["qty"] else 0
        rows.append([b["code"], item, b["qty"], unit_cost, issued[item], sq, sa, sa - scost, stock_inv[item], stock_other[item],
                     pct(sq, b["qty"]), last])
    T = lambda j: sum(r[j] or 0 for r in rows)
    tq, ts = T(2), T(5)
    rem_cost = sum((r[8] + r[9]) * r[3] for r in rows)
    dead = [r[1] for r in rows if not r[5] and not r[4]]
    done = [r[1] for r in rows if r[5] >= r[2] > 0]
    other_units = " و".join(names.get(p, "") for p in sorted(units) if p != inv_pid) or "الوحدات الأخرى"
    notes = [f"المورد: {supplier} · تاريخ الفاتورة: {d0.strftime('%d/%m/%Y')} · "
             f"البيع محسوب من تاريخ الفاتورة لليوم في {names.get(inv_pid, '')} و{other_units}، والأصناف مربوطة بالاسم.",
             f"الملخص: اشترينا {tq:,.0f} قطعة، صرفنا للمحل {T(4):,.0f}، وتباع للزبائن {ts:,.0f} ({pct(ts, tq) or 0:.1%}) "
             f"بقيمة {T(6):,.0f} وربح {T(7):,.0f}. الباقي {T(8) + T(9):,.0f} قطعة بتكلفة تقريبية {rem_cost:,.0f}.",
             "المباع والمصروف يشمل كل بيع للصنف بعد تاريخ الفاتورة، حتى لو من بضاعة أقدم أو أحدث منها؛ لذلك النسبة ممكن تتجاوز 100%."]
    if dead:
        notes.append(f"أصناف ما تحركتش بعد ({len(dead)}): " + "، ".join(dead[:25]) + (" …" if len(dead) > 25 else ""))
    if done:
        notes.append(f"أصناف تباعت كميتها كاملة ({len(done)}): " + "، ".join(done[:25]) + (" …" if len(done) > 25 else ""))
    return rep("invoice_track", title,
               [col("الكود", "text"), col("الصنف", "text"), col("الكمية المشتراة", "int"), col("تكلفة الوحدة", "rate"),
                col("مصروف للمحل", "int"), col("مباع للزبائن", "int"), col("قيمة المبيعات"), col("الربح"),
                col("باقي في المخزن", "int"), col("باقي في المحل", "int"), col("نسبة البيع", "pct"), col("آخر بيع", "date")],
               rows, sc, ["", "المجموع", tq, None, T(4), ts, T(6), T(7), T(8), T(9), pct(ts, tq), None],
               chart={"type": "hbar", "labels": [r[1][:40] for r in rows[:12]],
                      "series": [{"name": "مشتراة", "values": [r[2] for r in rows[:12]]}, {"name": "مباعة", "values": [r[5] for r in rows[:12]]}]},
               subtitle=f"{names.get(inv_pid, '')} · {supplier} · {d0.strftime('%d/%m/%Y')} حتى اليوم", notes=notes)


def sales_invoices(sc, limit=3000):
    q = (sc.base([Fact.doc, func.min(Fact.date), func.max(Fact.party), func.count(Fact.id), func.sum(Fact.qty), func.sum(Fact.amount),
                  func.sum(func.coalesce(Fact.amount2, 0))], "sales").group_by(Fact.doc).order_by(func.min(Fact.date), Fact.doc))
    data = sc.rows(q)
    rows = [[doc, d, party or "", int(n or 0), float(qt or 0), float(a or 0), float(c or 0), float(a or 0) - float(c or 0),
             pct(float(a or 0) - float(c or 0), float(a or 0))] for doc, d, party, n, qt, a, c in data[:limit]]
    return rep("sales_invoices", "فواتير المبيعات",
               [col("رقم الفاتورة", "text"), col("التاريخ", "date"), col("الزبون", "text"), col("الأصناف", "int"), col("الكمية", "int"),
                col("القيمة"), col("التكلفة"), col("الربح"), col("الهامش", "pct")], rows, sc,
               ["المجموع", f"{len(data)} فاتورة", "", sum(r[3] for r in rows), sum(r[4] for r in rows), sum(r[5] for r in rows),
                sum(r[6] for r in rows), sum(r[7] for r in rows), pct(sum(r[7] for r in rows), sum(r[5] for r in rows))],
               notes=[] if len(data) <= limit else [f"يظهر أول {limit} فاتورة. ضيّق الفترة لعرض الباقي."])


ORDER_STATUSES = ["عرض سعر", "مؤكد — بانتظار الفوترة", "فاتورة مسودة (غير مرحّلة)", "مفوتر جزئياً",
                  "مفوتر — غير مدفوع", "مفوتر — مدفوع جزئياً", "مفوتر — مدفوع بالكامل", "مرتجع بالكامل",
                  "ملغي وعليه فاتورة قائمة", "ملغي"]


def sales_status(sc):
    """Odoo units: every sale order (and invoice without an order) grouped by where it stands."""
    q = (sc.base([Fact.doc, Fact.date, Fact.party, Fact.branch, Fact.channel, Fact.item, Fact.amount,
                  func.coalesce(Fact.amount2, 0), func.coalesce(Fact.fx, 0), Fact.extra], "orders")
         .order_by(Fact.date, Fact.doc))
    nz = lambda v: v if v is not None and abs(v) > 0.005 else None     # zero shows as an empty cell, everywhere
    closed = ("ملغي", "ملغي وعليه فاتورة قائمة", "مرتجع بالكامل", "عرض سعر")
    groups = OrderedDict((st, []) for st in ORDER_STATUSES)
    for doc, d, party, who, st, invs, amt, inv, paid, extra in sc.rows(q):
        try:
            ret = float((json.loads(extra) or {}).get("مرتجع", 0) or 0) if extra else 0.0
        except (ValueError, TypeError):
            ret = 0.0
        st = st or "غير محدد"
        amt, inv, paid = float(amt or 0), float(inv or 0), float(paid or 0)
        rest = inv - paid
        # what is still to be invoiced: the order less what was invoiced before any return
        un = max(amt - (inv + ret), 0.0) if st not in closed else 0.0
        groups.setdefault(st, []).append([doc, d, party or "", who or "", invs or "", amt, inv, ret, paid, rest, un])
    rows, styles, labels, vals = [], [], [], []
    tot = [0] + [0.0] * 6
    for st, lst in groups.items():
        if not lst:
            continue
        sums = [sum(r[j] for r in lst) for j in range(5, 11)]
        sums[4] = sum(max(r[9], 0) for r in lst)          # open balance: only what customers still owe
        rows.append([f"{st} ({len(lst)})", None, "", "", ""] + [nz(v) for v in sums])
        styles.append("sub")
        labels.append(st); vals.append(sums[0])
        for r in lst:
            rows.append(r[:5] + [nz(v) for v in r[5:]])
            styles.append("warn" if st == "ملغي وعليه فاتورة قائمة" else "")
        tot[0] += len(lst)
        for j in range(6):
            tot[j + 1] += sums[j]
    notes = ["الحالة من أودو مباشرة: عرض السعر ما تأكدش، والمؤكد بانتظار الفوترة ما عليه حتى فاتورة مرحّلة، "
             "والمفوتر جزئياً فاتورته أقل من قيمة الأمر.",
             "المفوتر صافي بعد المرتجعات، والمرتجع مبين في عموده. المتبقي على الزبون = المفوتر − المدفوع. "
             "غير مفوتر بعد = قيمة الأمر − (المفوتر + المرتجع).",
             "الخانة الفاضية معناها صفر.",
             "\"ملغي وعليه فاتورة قائمة\": الأمر تلغى لكن فاتورته لسه مرحّلة في أودو — تحتاج إشعار دائن أو مراجعة."]
    if not tot[0]:
        notes.insert(0, "التقرير هذا للوحدات المربوطة بأودو بس (مثل محل دكاني). اختار الوحدة من فوق.")
    return rep("sales_status", "المبيعات حسب حالة الفاتورة",
               [col("الحالة / المستند", "text"), col("التاريخ", "date"), col("الزبون", "text"), col("البائع", "text"),
                col("الفواتير", "text"), col("قيمة الأمر"), col("المفوتر (صافي)"), col("المرتجع"), col("المدفوع"),
                col("المتبقي على الزبون"), col("غير مفوتر بعد")],
               rows, sc, [f"المجموع ({tot[0]})", None, "", "", ""] + [nz(v) for v in tot[1:]],
               styles=styles, notes=notes,
               chart={"type": "hbar", "labels": labels, "series": [{"name": "قيمة الأوامر", "values": vals}]})


# ================================================================== PURCHASES


PEXP = "مصاريف شراء"


def _is_exp():
    return func.coalesce(Fact.channel, "") == PEXP


def purchases_period(sc, gran=None):
    gran = gran or sc.gran
    q = sc.base([Fact.date, func.sum(case((_is_exp(), 0), else_=Fact.amount)), func.sum(case((_is_exp(), Fact.amount), else_=0)),
                 func.count(func.distinct(Fact.doc))], "purchases").group_by(Fact.date)
    agg = by_period(sc.rows(q), gran, 3)
    rows, labels, vg, ve = [], [], [], []
    for k in period_keys(sc.start, sc.end, gran):
        g, e, n = agg.get(k, [0, 0, 0])
        rows.append([period_label(k, gran), int(n), g, e, g + e])
        labels.append(period_label(k, gran)); vg.append(g); ve.append(e)
    return rep(f"purchases_{gran}", "المشتريات حسب الفترة",
               [col("الفترة", "text"), col("الفواتير", "int"), col("البضاعة"), col("مصاريف الشراء"), col("الإجمالي")], rows, sc,
               ["المجموع", sum(r[1] for r in rows), sum(vg), sum(ve), sum(vg) + sum(ve)],
               chart={"type": "bar", "labels": labels, "series": [{"name": "البضاعة", "values": vg}, {"name": "مصاريف الشراء", "values": ve}]},
               notes=["مصاريف الشراء: شحن وجمرك وعمولات ونقل مسجلة على فواتير الشراء، تدخل في تكلفة البضاعة."] if any(ve) else [])


def purchases_suppliers(sc):
    q = (sc.base([Fact.party, func.count(func.distinct(Fact.doc)), func.sum(case((_is_exp(), 0), else_=Fact.amount)),
                  func.sum(case((_is_exp(), Fact.amount), else_=0)), func.max(Fact.date)], "purchases")
         .group_by(Fact.party).order_by(func.sum(Fact.amount).desc()))
    data = sc.rows(q)
    tot = sum(float(g or 0) + float(e or 0) for _, _, g, e, _ in data)
    rows = [[i, p or "مصاريف بدون طرف (مدفوعة مباشرة)", int(n or 0), float(g or 0), float(e or 0), float(g or 0) + float(e or 0),
             pct(float(g or 0) + float(e or 0), tot), last] for i, (p, n, g, e, last) in enumerate(data, 1)]
    return rep("purchases_suppliers", "المشتريات حسب المورد",
               [col("#", "int"), col("المورد / الطرف", "text"), col("الفواتير", "int"), col("البضاعة"), col("مصاريف الشراء"), col("الإجمالي"),
                col("الحصة", "pct"), col("آخر فاتورة", "date")], rows, sc,
               ["", "المجموع", sum(r[2] for r in rows), sum(r[3] for r in rows), sum(r[4] for r in rows), tot, 1.0 if tot else None, None],
               chart={"type": "hbar", "labels": [r[1] for r in rows[:10]], "series": [{"name": "الإجمالي", "values": [r[5] for r in rows[:10]]}]})


def purchases_currency(sc):
    q = (sc.base([Fact.currency, func.count(func.distinct(Fact.doc)), func.sum(func.coalesce(Fact.fx, Fact.amount)), func.sum(Fact.amount)],
                 "purchases").where(~_is_exp()).group_by(Fact.currency))
    rows = []
    for cur, n, fx, loc in sc.rows(q):
        fx, loc = float(fx or 0), float(loc or 0)
        rows.append([cur_name(cur), int(n or 0), fx, loc / fx if fx else None, loc])
    rows.sort(key=lambda r: -r[4])
    (e,), = sc.rows(sc.base([func.sum(Fact.amount)], "purchases").where(_is_exp()))
    e = float(e or 0)
    if e:
        rows.append(["مصاريف الشراء (بالدينار)", None, e, 1.0, e])
    tot = sum(r[4] for r in rows)
    for r in rows:
        r.append(pct(r[4], tot))
    return rep("purchases_currency", "المشتريات حسب العملة",
               [col("العملة", "text"), col("الفواتير", "int"), col("القيمة بالعملة"), col("متوسط سعر الصرف", "rate"),
                col("القيمة بالدينار"), col("الحصة", "pct")], rows, sc,
               ["المجموع", None, None, None, tot, 1.0 if tot else None],
               chart={"type": "hbar", "labels": [r[0] for r in rows], "series": [{"name": "بالدينار", "values": [r[4] for r in rows]}]})


def purchases_invoices(sc, limit=2000):
    q = (sc.base([Fact.doc, func.min(Fact.date), func.max(case((_is_exp(), None), else_=Fact.party)), func.max(case((_is_exp(), None), else_=Fact.currency)),
                  func.sum(case((_is_exp(), 0), else_=func.coalesce(Fact.fx, Fact.amount))), func.sum(case((_is_exp(), 0), else_=Fact.amount)),
                  func.sum(case((_is_exp(), Fact.amount), else_=0))], "purchases")
         .group_by(Fact.doc).order_by(func.min(Fact.date), Fact.doc))
    data = sc.rows(q)
    rows = []
    for doc, d, party, cur, fx, loc, ex in data[:limit]:
        fx, loc, ex = float(fx or 0), float(loc or 0), float(ex or 0)
        rows.append([doc, d, party or "", cur_name(cur), fx, loc / fx if fx else None, loc, ex, loc + ex, pct(ex, loc)])
    return rep("purchases_invoices", "فواتير الشراء بالعملتين مع مصاريفها",
               [col("رقم الفاتورة", "text"), col("التاريخ", "date"), col("المورد", "text"), col("العملة", "text"),
                col("البضاعة بالعملة"), col("سعر الصرف", "rate"), col("البضاعة بالدينار"), col("مصاريف الشراء"), col("التكلفة الكلية"),
                col("نسبة المصاريف", "pct")], rows, sc,
               ["المجموع", f"{len(data)} فاتورة", "", "", None, None, sum(r[6] for r in rows), sum(r[7] for r in rows), sum(r[8] for r in rows),
                pct(sum(r[7] for r in rows), sum(r[6] for r in rows))],
               notes=[] if len(data) <= limit else [f"يظهر أول {limit} فاتورة. ضيّق الفترة لعرض الباقي."])


def purchases_expenses(sc, limit=3000):
    q = (sc.base([Fact.doc, Fact.date, Fact.party, Fact.item, Fact.amount], "purchases").where(_is_exp())
         .order_by(Fact.date, Fact.doc))
    data = sc.rows(q)
    by = defaultdict(float)
    rows = []
    for doc, d, party, item, a in data:
        txt = (item or "").replace("مصاريف: ", "", 1)
        cat, _, desc = txt.partition(" — ")
        by[cat or "أخرى"] += float(a or 0)
        if len(rows) < limit:
            rows.append([doc, d, cat, party or "مدفوعة مباشرة", desc, float(a or 0)])
    top = sorted(by.items(), key=lambda kv: -kv[1])
    return rep("purchases_expenses", "مصاريف فواتير الشراء",
               [col("الفاتورة", "text"), col("التاريخ", "date"), col("البند", "text"), col("على حساب", "text"), col("البيان", "text"), col("القيمة")],
               rows, sc, ["المجموع", f"{len(data)} بند", "", "", "", sum(float(r[4] or 0) for r in data)],
               chart={"type": "hbar", "labels": [k for k, _ in top[:10]], "series": [{"name": "القيمة", "values": [v for _, v in top[:10]]}]},
               notes=(["حسب البند: " + " · ".join(f"{k} {fmt_n(v)}" for k, v in top)] if top else ["لا توجد مصاريف مسجلة على فواتير الشراء."]))


def purchases_items(sc, limit=150):
    q = (sc.base([Fact.item, func.sum(Fact.qty), func.sum(Fact.amount)], "purchases").where(Fact.item != "", ~_is_exp())
         .group_by(Fact.item).order_by(func.sum(Fact.amount).desc()).limit(limit))
    rows = [[i, it, float(q_ or 0), float(a or 0), pct(float(a or 0), float(q_ or 0))] for i, (it, q_, a) in enumerate(sc.rows(q), 1)]
    return rep("purchases_items", "المشتريات حسب الصنف",
               [col("#", "int"), col("الصنف", "text"), col("الكمية", "int"), col("القيمة"), col("متوسط التكلفة")], rows, sc,
               notes=[] if rows else ["يحتاج سطور فواتير الشراء بالصنف في ربط المشتريات."])


# ================================================================== BETWEEN UNITS (warehouse <-> shop)


def _internal_rows(sc, ds, cols, start=None, end=None):
    if not sc.internal:
        return []
    q = select(*cols).where(Fact.project_id.in_(sc.pids), Fact.dataset == ds, Fact.party.in_(sc.internal))
    if start:
        q = q.where(Fact.date >= start)
    if end:
        q = q.where(Fact.date <= end)
    return sc.rows(q)


def internal_account(sc):
    """Current account between sister units: goods issued at cost, money received to pay suppliers, adjustments."""
    if not sc.internal:
        return rep("internal_account", "الحساب الجاري بين الوحدات", [col("البند", "text")], [], sc,
                   notes=["حدّد أسماء الحسابات الداخلية (زي حساب المحل في منظومة المخزن) في إعداد مجموعة التقارير."])
    acc = defaultdict(lambda: [0.0] * 6)   # (unit, party) -> issued, received goods, cash in, cash out, adjustments net, balance now
    for pid, party, a in _internal_rows(sc, "sales", [Fact.project_id, Fact.party, Fact.amount], sc.start, sc.end):
        acc[(pid, party)][0] += float(a or 0)
    for pid, party, a in _internal_rows(sc, "purchases", [Fact.project_id, Fact.party, Fact.amount], sc.start, sc.end):
        acc[(pid, party)][1] += float(a or 0)
    for pid, party, i, o in _internal_rows(sc, "cash", [Fact.project_id, Fact.party, Fact.amount, func.coalesce(Fact.amount2, 0)], sc.start, sc.end):
        acc[(pid, party)][2] += float(i or 0)
        acc[(pid, party)][3] += float(o or 0)
    for pid, party, d, c in _internal_rows(sc, "adjustments", [Fact.project_id, Fact.party, Fact.amount, func.coalesce(Fact.amount2, 0)], sc.start, sc.end):
        acc[(pid, party)][4] += float(d or 0) - float(c or 0)
    for pid, party, ch, a in _internal_rows(sc, "balances", [Fact.project_id, Fact.party, Fact.channel, Fact.amount]):
        sign = -1 if kind_words(ch) == "s" else 1
        acc[(pid, party)][5] += sign * float(a or 0)
    rows = []
    for (pid, party), v in sorted(acc.items(), key=lambda kv: (sc.unit.get(kv[0][0], ""), kv[0][1])):
        rows.append([sc.unit.get(pid, ""), party] + v)
    tot = [sum(r[j] for r in rows) for j in range(2, 8)]
    notes = ["بضاعة مصروفة = فواتير البيع للحساب الداخلي (تُعامل كإذن صرف بالتكلفة وليست مبيعات). "
             "بضاعة مستلمة = فواتير الشراء من الحساب الداخلي.",
             "الرصيد الحالي من المنظومة: موجب = الحساب الداخلي مدين للوحدة (عليه لها)، سالب = دائن.",
             "هذي الحركات مستبعدة من المبيعات والمشتريات وأرصدة الزبائن والموردين في تقارير المجموعة."]
    return rep("internal_account", "الحساب الجاري بين الوحدات",
               [col("الوحدة", "text"), col("الحساب الداخلي", "text"), col("بضاعة مصروفة بالتكلفة"), col("بضاعة مستلمة"),
                col("مبالغ مستلمة منه"), col("مبالغ مدفوعة له"), col("تسويات (صافي)"), col("الرصيد الحالي في المنظومة")],
               rows, sc, ["المجموع", ""] + tot, notes=notes, subtitle=sc.period_text + " · الرصيد كما في آخر مزامنة")


def internal_monthly(sc, gran=None):
    gran = gran or sc.gran
    agg = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])
    for d, a in _internal_rows(sc, "sales", [Fact.date, Fact.amount], sc.start, sc.end):
        if d:
            agg[period_key(d, gran)][0] += float(a or 0)
    for d, a in _internal_rows(sc, "purchases", [Fact.date, Fact.amount], sc.start, sc.end):
        if d:
            agg[period_key(d, gran)][1] += float(a or 0)
    for d, i, o in _internal_rows(sc, "cash", [Fact.date, Fact.amount, func.coalesce(Fact.amount2, 0)], sc.start, sc.end):
        if d:
            agg[period_key(d, gran)][2] += float(i or 0)
            agg[period_key(d, gran)][3] += float(o or 0)
    rows, labels, s1, s2 = [], [], [], []
    for k in period_keys(sc.start, sc.end, gran):
        a, b, c, e = agg.get(k, [0, 0, 0, 0])
        rows.append([period_label(k, gran), a, b, c, e])
        labels.append(period_label(k, gran)); s1.append(a); s2.append(c)
    return rep(f"internal_{gran}", "حركة الحساب الجاري حسب الفترة",
               [col("الفترة", "text"), col("بضاعة مصروفة بالتكلفة"), col("بضاعة مستلمة"), col("مبالغ مستلمة"), col("مبالغ مدفوعة")],
               rows, sc, ["المجموع"] + [sum(r[j] for r in rows) for j in range(1, 5)],
               chart={"type": "bar", "labels": labels, "series": [{"name": "بضاعة مصروفة", "values": s1}, {"name": "مبالغ مستلمة", "values": s2}]})


# ================================================================== INTERNAL CONTROL


def control_checks(sc, big_adjustment=50000):
    """Things an auditor would want flagged. Returns [(level, title, detail, link_report, count, amount)]."""
    out = []
    # 1) sales below cost (to customers)
    q = (sc.base([Fact.doc, Fact.date, Fact.party, Fact.item, Fact.qty, Fact.amount, Fact.amount2], "sales")
         .where(Fact.amount2.isnot(None), Fact.amount < Fact.amount2 - 0.5, Fact.qty > 0))
    below = sc.rows(q)
    if below:
        loss = sum(float(c or 0) - float(a or 0) for *_, a, c in below)
        out.append(("high", "بيع تحت التكلفة", f"{len(below)} سطر بيع بخسارة {loss:,.0f} في الفترة", "control_below_cost", len(below), loss))
    # 2) sales lines with no cost
    q = sc.base([func.count(Fact.id), func.sum(Fact.amount)], "sales").where(or_(Fact.amount2.is_(None), Fact.amount2 == 0), Fact.qty > 0)
    n0, a0 = sc.rows(q)[0]
    if n0:
        out.append(("mid", "أصناف تباعت بدون تكلفة", f"{n0} سطر بقيمة {float(a0 or 0):,.0f} — الربح فيها مبالغ فيه", "control_no_cost", n0, float(a0 or 0)))
    # 3) negative stock
    neg = [r for r in stock_rows(sc, today()) if r[3] < 0]
    if neg:
        out.append(("high", "مخزون بالسالب", f"{len(neg)} صنف رصيده بالسالب — حركة ناقصة أو غلط في الإدخال", "control_negative", len(neg), 0))
    # 4) big adjustment receipts
    q = sc.base([func.count(Fact.id), func.sum(Fact.amount + func.coalesce(Fact.amount2, 0))], "adjustments").where(
        (Fact.amount + func.coalesce(Fact.amount2, 0)) >= big_adjustment)
    na, aa = sc.rows(q)[0]
    if na:
        out.append(("mid", "إيصالات تعديل كبيرة", f"{na} إيصال فوق {big_adjustment:,.0f} بإجمالي {float(aa or 0):,.0f}", "control_big_adj", na, float(aa or 0)))
    # 5) current account between units does not agree
    if sc.internal and len(sc.pids) > 1:
        r = internal_account(sc)
        bal = [x[7] for x in r["rows"]]
        if len(bal) >= 2 and abs(sum(bal)) > 1:
            out.append(("high", "فرق في الحساب الجاري بين الوحدات", f"الحسابين ما يتطابقوش: الفرق {abs(sum(bal)):,.0f}", "internal_account", 1, abs(sum(bal))))
    # 6) closed accounts with something left
    closed = [(p, v) for kind in ("c", "s") for p, v in bal_list(sc, kind) if "مقفل" in (p or "") and abs(v) > 0.5]
    if closed:
        out.append(("low", "حسابات مقفلة فيها بواقي", "، ".join(f"{p} ({v:,.0f})" for p, v in closed[:5]), "payables", len(closed), sum(abs(v) for _, v in closed)))
    return out


def controls(sc):
    rows = [[{"high": "عالي", "mid": "متوسط", "low": "منخفض"}[lv], t, d, n, a] for lv, t, d, _k, n, a in control_checks(sc)]
    return rep("controls", "ملخص الرقابة الداخلية",
               [col("الأهمية", "text"), col("البند", "text"), col("التفاصيل", "text"), col("العدد", "int"), col("المبلغ")], rows, sc,
               subtitle=sc.period_text, notes=["كل بند له تقرير تفصيلي في نفس القسم."] if rows else ["ما فيش ملاحظات في الفترة هذي."])


def control_below_cost(sc, limit=1500):
    q = (sc.base([Fact.doc, Fact.date, Fact.party, Fact.item, Fact.qty, Fact.amount, Fact.amount2], "sales")
         .where(Fact.amount2.isnot(None), Fact.amount < Fact.amount2 - 0.5, Fact.qty > 0).order_by(Fact.date.desc()))
    data = sc.rows(q)
    rows = [[doc, d, p or "", it, float(q_ or 0), float(a or 0), float(c or 0), float(a or 0) - float(c or 0)] for doc, d, p, it, q_, a, c in data[:limit]]
    return rep("control_below_cost", "مبيعات تحت التكلفة",
               [col("الفاتورة", "text"), col("التاريخ", "date"), col("الزبون", "text"), col("الصنف", "text"), col("الكمية", "int"),
                col("قيمة البيع"), col("التكلفة"), col("الخسارة")], rows, sc,
               ["المجموع", f"{len(data)} سطر", "", "", None, sum(r[5] for r in rows), sum(r[6] for r in rows), sum(r[7] for r in rows)])


def control_no_cost(sc, limit=1500):
    q = (sc.base([Fact.doc, Fact.date, Fact.party, Fact.item, Fact.qty, Fact.amount], "sales")
         .where(or_(Fact.amount2.is_(None), Fact.amount2 == 0), Fact.qty > 0).order_by(Fact.date.desc()))
    data = sc.rows(q)
    rows = [[doc, d, p or "", it, float(q_ or 0), float(a or 0)] for doc, d, p, it, q_, a in data[:limit]]
    return rep("control_no_cost", "مبيعات بدون تكلفة",
               [col("الفاتورة", "text"), col("التاريخ", "date"), col("الزبون", "text"), col("الصنف", "text"), col("الكمية", "int"), col("قيمة البيع")],
               rows, sc, ["المجموع", f"{len(data)} سطر", "", "", None, sum(r[5] for r in rows)],
               notes=["غالباً الصنف ما عندهش متوسط تكلفة في المنظومة وقت البيع."])


def control_negative(sc):
    data = sorted([r for r in stock_rows(sc, today()) if r[3] < 0], key=lambda r: r[3])
    rows = [[i, it, sc.unit.get(pid, ""), wh or "—", q_] for i, (pid, wh, it, q_, v) in enumerate(data, 1)]
    return rep("control_negative", "أصناف رصيدها بالسالب",
               [col("#", "int"), col("الصنف", "text"), col("المنظومة", "text"), col("المخزن", "text"), col("الرصيد", "int")], rows, sc,
               subtitle=as_of_text(sc))


def control_big_adj(sc, big=50000):
    q = (sc.base([Fact.doc, Fact.date, Fact.party, Fact.item, Fact.amount, func.coalesce(Fact.amount2, 0)], "adjustments")
         .where((Fact.amount + func.coalesce(Fact.amount2, 0)) >= big).order_by(Fact.date.desc()))
    rows = [[doc, d, p or "", it or "", float(dr or 0), float(cr or 0)] for doc, d, p, it, dr, cr in sc.rows(q)]
    return rep("control_big_adj", f"إيصالات تعديل فوق {big:,.0f}",
               [col("رقم الإيصال", "text"), col("التاريخ", "date"), col("الطرف", "text"), col("البيان", "text"), col("مدين"), col("دائن")], rows, sc,
               ["المجموع", f"{len(rows)} إيصال", "", "", sum(r[4] for r in rows), sum(r[5] for r in rows)])


# ================================================================== ADJUSTMENTS


def adjustments(sc, limit=3000):
    q = (sc.base([Fact.doc, Fact.date, Fact.party, Fact.channel, Fact.item, Fact.currency, Fact.fx, Fact.rate, Fact.amount,
                  func.coalesce(Fact.amount2, 0)], "adjustments").order_by(Fact.date, Fact.doc))
    data = sc.rows(q)
    rows = [[doc, d, party or "", ch or "", desc or "", cur_name(cur), float(fx) if fx is not None else None,
             float(rate) if rate else 1.0, float(dr or 0), float(cr or 0)]
            for doc, d, party, ch, desc, cur, fx, rate, dr, cr in data[:limit]]
    return rep("adjustments", "إيصالات التعديل",
               [col("رقم الإيصال", "text"), col("التاريخ", "date"), col("الطرف", "text"), col("النوع", "text"), col("البيان", "text"),
                col("العملة", "text"), col("القيمة بالعملة"), col("سعر الصرف", "rate"), col("مدين (عليه لنا)"), col("دائن (له علينا)")],
               rows, sc, ["المجموع", f"{len(data)} إيصال", "", "", "", "", None, None,
                          sum(float(r[8] or 0) for r in data), sum(float(r[9] or 0) for r in data)],
               notes=["إيصالات التعديل تغيّر أرصدة الأطراف بدون حركة نقدية (تسويات، فروقات صرف، أرصدة افتتاحية، شحن وعمولات على الحساب)."]
               + ([] if len(data) <= limit else [f"يظهر أول {limit} إيصال. ضيّق الفترة لعرض الباقي."]))


def adjustments_parties(sc):
    q = (sc.base([Fact.party, Fact.channel, func.count(Fact.id), func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0)), func.max(Fact.date)],
                 "adjustments").group_by(Fact.party, Fact.channel).order_by(func.sum(func.coalesce(Fact.amount2, 0) + Fact.amount).desc()))
    rows = [[i, p or "", ch or "", int(n or 0), float(dr or 0), float(cr or 0), float(dr or 0) - float(cr or 0), last]
            for i, (p, ch, n, dr, cr, last) in enumerate(sc.rows(q), 1)]
    return rep("adjustments_parties", "إيصالات التعديل حسب الطرف",
               [col("#", "int"), col("الطرف", "text"), col("النوع", "text"), col("عدد الإيصالات", "int"), col("مدين"), col("دائن"),
                col("الصافي (+ عليه / − له)"), col("آخر إيصال", "date")], rows, sc,
               ["", "المجموع", "", sum(r[3] for r in rows), sum(r[4] for r in rows), sum(r[5] for r in rows), sum(r[6] for r in rows), None])


# ================================================================== CASH


def cash_accounts(sc):
    def agg(start, end):
        q = sc.base([Fact.project_id, Fact.branch, func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0))], "cash",
                    start=start, end=end).group_by(Fact.project_id, Fact.branch)
        return {(pid, b): (float(i or 0), float(o or 0)) for pid, b, i, o in sc.rows(q)}
    before = agg(date(1900, 1, 1), sc.start - timedelta(days=1))
    during = agg(sc.start, sc.end)
    rows = []
    for key in sorted(set(before) | set(during), key=lambda k: (sc.unit.get(k[0], ""), k[1] or "")):
        bi, bo = before.get(key, (0, 0))
        i, o = during.get(key, (0, 0))
        op = bi - bo
        rows.append([sc.unit.get(key[0], ""), key[1] or "—", op, i, o, op + i - o])
    t = [sum(r[j] for r in rows) for j in range(2, 6)]
    return rep("cash_accounts", "أرصدة وحركة الخزائن والمصارف",
               [col("المنظومة", "text"), col("الخزينة / المصرف", "text"), col("رصيد أول الفترة"), col("المقبوضات"),
                col("المدفوعات"), col("رصيد آخر الفترة")], rows, sc, ["المجموع", ""] + t)


def cash_period(sc, gran=None):
    gran = gran or sc.gran
    q = sc.base([Fact.date, func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0))], "cash").group_by(Fact.date)
    agg = by_period(sc.rows(q), gran, 2)
    rows, labels, si, so = [], [], [], []
    for k in period_keys(sc.start, sc.end, gran):
        i, o = agg.get(k, [0, 0])
        rows.append([period_label(k, gran), i, o, i - o])
        labels.append(period_label(k, gran)); si.append(i); so.append(o)
    return rep(f"cash_{gran}", "المقبوضات والمدفوعات حسب الفترة",
               [col("الفترة", "text"), col("المقبوضات"), col("المدفوعات"), col("الصافي")], rows, sc,
               ["المجموع", sum(si), sum(so), sum(si) - sum(so)],
               chart={"type": "bar", "labels": labels, "series": [{"name": "المقبوضات", "values": si}, {"name": "المدفوعات", "values": so}]})


GENERIC_METHODS = {"", "الدفع اليدوي", "manual payment", "manual", "يدوي", "دفع يدوي"}


def _receipt_col(box, extra):
    """The account the money actually went into, with the bank's own channel when the system names one
    (e.g. مصرف الصحاري — LYPAY)."""
    m = ""
    if extra:
        try:
            m = str((json.loads(extra) or {}).get("وسيلة الدفع في أودو", "")).strip()
            m = re.sub(r"\s*\([^()]*\)\s*$", "", m).strip()
        except ValueError:
            m = ""
    box = box or "بدون حساب"
    return f"{box} — {m}" if m.lower() not in GENERIC_METHODS else box


def cash_receipts_accounts(sc, gran=None):
    """Receipts of each day (or period) by the actual box or bank account the money went into,
    without transfers between our own accounts and opening balances; then what was refunded to
    customers in the same period and the net."""
    gran = gran or sc.gran
    q = sc.base([Fact.date, Fact.branch, Fact.channel, Fact.extra, Fact.amount], "cash").where(Fact.amount > 0)
    if sc.exchange:
        q = q.where(Fact.branch.notin_(sc.exchange))
    per = defaultdict(lambda: defaultdict(float))
    cnt = defaultdict(int)
    acc_tot = defaultdict(float)
    for d, box, ch, extra, a in sc.rows(q):
        if not d or ch == "تحويلات داخلية" or (ch or "").startswith("رصيد افتتاحي"):
            continue
        c = _receipt_col(box, extra)
        k = period_key(d, gran)
        per[k][c] += float(a or 0)
        cnt[k] += 1
        acc_tot[c] += float(a or 0)
    # money given back to customers (refunds of invoices or deposits), by period
    qr = sc.base([Fact.date, Fact.branch, Fact.channel, func.coalesce(Fact.amount2, 0)], "cash").where(
        func.coalesce(Fact.amount2, 0) > 0, Fact.channel == "مردودات مبيعات")
    if sc.exchange:
        qr = qr.where(Fact.branch.notin_(sc.exchange))
    refund = defaultdict(float)
    for d, box, ch, a in sc.rows(qr):
        if d:
            refund[period_key(d, gran)] += float(a or 0)
    accs = [c for c, _ in sorted(acc_tot.items(), key=lambda kv: -kv[1])]
    rows, labels = [], []
    series = {c: [] for c in accs}
    for k in period_keys(sc.start, sc.end, gran):
        vals = [per[k].get(c, 0.0) for c in accs]
        t = sum(vals)
        back = refund.get(k, 0.0)
        if gran == "day" and not t and not back:
            continue
        rows.append([period_label(k, gran), cnt[k]] + [v or None for v in vals] + [t, -back if back else None, t - back])
        labels.append(period_label(k, gran))
        for c, v in zip(accs, vals):
            series[c].append(v)
    grand = sum(acc_tot.values())
    back_all = sum(refund.values())
    total = ["المجموع", sum(cnt.values())] + [acc_tot[c] for c in accs] + [grand, -back_all if back_all else None, grand - back_all]
    share = ["النسبة", None] + [pct(acc_tot[c], grand) for c in accs] + [1.0 if grand else None, None, None]
    title = {"day": "المقبوضات اليومية حسب الخزينة والمصرف", "week": "المقبوضات الأسبوعية حسب الخزينة والمصرف",
             "month": "المقبوضات الشهرية حسب الخزينة والمصرف", "quarter": "المقبوضات ربع السنوية حسب الخزينة والمصرف",
             "year": "المقبوضات السنوية حسب الخزينة والمصرف"}[gran]
    r = rep("cash_receipts_accounts", title,
            [col("الفترة", "text"), col("الحركات", "int")] + [col(c) for c in accs]
            + [col("مجموع المقبوضات"), col("ترجيع للزبائن"), col("صافي المقبوضات")],
            rows + ([share] if rows else []), sc, total,
            styles=[""] * len(rows) + ["pct"],
            notes=["كل عمود حساب فعلي دخلت فيه الفلوس: الخزينة أو المصرف، ومع المصرف وسيلة القبض لو المنظومة تسميها (مثل LYPAY / ONEPAY).",
                   "«ترجيع للزبائن»: فلوس رجعت لزبائن في نفس الفترة (مرتجعات أو عرابين ترجّعت)، و«صافي المقبوضات» بعد خصمها.",
                   "بدون التحويلات بين خزائنكم ومصارفكم والأرصدة الافتتاحية" + ("، وبدون خزائن شركة الصرافة" if sc.exchange else "") + "."],
            chart={"type": "bar", "labels": labels, "series": [{"name": c, "values": series[c]} for c in accs[:8]]})
    return r


def employees(sc):
    rows = [[i, n, v] for i, (n, v) in enumerate(bal_list(sc, "e"), 1)]
    return rep("employees", "سلف الموظفين", [col("#", "int"), col("الموظف", "text"), col("الرصيد")], rows, sc,
               ["", "المجموع", sum(r[2] for r in rows)], subtitle=as_of_text(sc) + " · تُخصم من المرتبات")


def _vouchers(sc, direction):
    col_amt = Fact.amount if direction == "in" else func.coalesce(Fact.amount2, 0)
    q = (sc.base([Fact.doc, Fact.date, Fact.branch, Fact.party, Fact.channel, Fact.item, col_amt, Fact.currency, Fact.fx, Fact.rate], "cash")
         .where(col_amt > 0).order_by(Fact.date, Fact.doc))
    return [r for r in sc.rows(q) if (r[4] or "") != "تحويلات داخلية"]


def vouchers(sc, direction="in", limit=3000):
    data = _vouchers(sc, direction)
    foreign = any((r[7] or "") for r in data)
    rows = []
    for doc, d, acc, party, ch, desc, a, cur, fx, rate in data[:limit]:
        r = [doc, d, acc or "", party or "", ch or "", desc or ""]
        if foreign:
            r += [cur_name(cur), float(fx) if fx is not None else float(a or 0), float(rate) if rate else 1.0]
        rows.append(r + [float(a or 0)])
    by = defaultdict(float)
    for r in rows:
        by[r[4] or "أخرى"] += r[-1]
    top = sorted(by.items(), key=lambda kv: -kv[1])[:10]
    title = "إذونات القبض" if direction == "in" else "إذونات الصرف"
    cols = [col("رقم الإذن", "text"), col("التاريخ", "date"), col("الخزينة / المصرف", "text"), col("الطرف", "text"),
            col("النوع", "text"), col("البيان", "text")]
    total = ["المجموع", f"{len(data)} إذن", "", "", "", ""]
    if foreign:
        cols += [col("العملة", "text"), col("القيمة بالعملة"), col("سعر الصرف", "rate")]
        total += ["", None, None]
    cols.append(col("القيمة بالدينار" if foreign else "القيمة"))
    total.append(sum(float(r[6] or 0) for r in data))
    notes = [] if len(data) <= limit else [f"يظهر أول {limit} إذن. ضيّق الفترة لعرض الباقي."]
    if foreign:
        notes.append("الحركات بالعملة الأجنبية تظهر بقيمتها الأصلية وسعر الصرف المسجل، وما يعادلها بالدينار.")
    return rep(f"vouchers_{direction}", title, cols, rows, sc, total,
               chart={"type": "hbar", "labels": [k for k, _ in top], "series": [{"name": "القيمة", "values": [v for _, v in top]}]},
               notes=notes)


def transfers(sc):
    q = (sc.base([Fact.doc, Fact.date, Fact.branch, Fact.party, Fact.item, func.coalesce(Fact.amount2, 0)], "cash")
         .where(Fact.channel == "تحويلات داخلية", func.coalesce(Fact.amount2, 0) > 0).order_by(Fact.date))
    rows = [[doc, d, frm or "", to or "", desc or "", float(a or 0)] for doc, d, frm, to, desc, a in sc.rows(q)]
    return rep("transfers", "التحويلات بين الخزائن والمصارف",
               [col("رقم الإذن", "text"), col("التاريخ", "date"), col("من", "text"), col("إلى", "text"), col("البيان", "text"), col("القيمة")],
               rows, sc, ["المجموع", f"{len(rows)} تحويل", "", "", "", sum(r[5] for r in rows)])


def voucher_detail(sc, doc):
    q = sc.base([Fact.doc, Fact.date, Fact.branch, Fact.party, Fact.channel, Fact.item, Fact.amount,
                 func.coalesce(Fact.amount2, 0), Fact.project_id, Fact.currency, Fact.fx, Fact.rate], "cash", dated=False).where(Fact.doc == doc)
    r = sc.rows(q)
    if not r:
        return None
    d, dt, acc, party, ch, desc, i, o, pid, cur, fx, rate = r[0]
    i, o = float(i or 0), float(o or 0)
    return {"doc": d, "date": dt, "account": acc or "", "party": party or "", "kind": ch or "", "desc": desc or "",
            "direction": "in" if i >= o else "out", "amount": i if i >= o else o, "unit": sc.unit.get(pid, ""),
            "currency": (cur or "").strip(), "fx": float(fx) if fx is not None else None, "rate": float(rate) if rate else None}


# ================================================================== RECEIVABLES / PAYABLES

AGE_BUCKETS = [(30, "0 - 30 يوم"), (60, "31 - 60 يوم"), (90, "61 - 90 يوم"), (180, "91 - 180 يوم"), (10 ** 6, "أكثر من 180 يوم")]


def _aging(sc):
    """FIFO: a customer's balance is made of his most recent invoices."""
    bals = [(p, v) for p, v in bal_list(sc, "c") if v > 0]
    if not bals:
        return [], [0.0] * len(AGE_BUCKETS)
    q = (sc.base([Fact.party, Fact.date, func.sum(Fact.amount)], "sales", start=date(1900, 1, 1))
         .where(Fact.party.in_([p for p, _ in bals]), Fact.amount > 0).group_by(Fact.party, Fact.date))
    hist = defaultdict(list)
    for p, d, a in sc.rows(q):
        if d:
            hist[p].append((d, float(a or 0)))
    ref = sc.end
    per = []
    for party, bal in bals:
        b = [0.0] * len(AGE_BUCKETS)
        left = bal
        for d, a in sorted(hist.get(party, []), reverse=True):
            if left <= 0:
                break
            take = min(a, left)
            age = (ref - d).days
            idx = next(i for i, (lim, _) in enumerate(AGE_BUCKETS) if age <= lim)
            b[idx] += take
            left -= take
        if left > 0:
            b[-1] += left          # older than the system's history
        per.append((party, bal, b))
    return per, [sum(x[2][i] for x in per) for i in range(len(AGE_BUCKETS))]


def receivables(sc):
    per, tot = _aging(sc)
    q = sc.base([Fact.party, func.max(Fact.date)], "sales", dated=False).group_by(Fact.party)
    last = dict(sc.rows(q))
    rows = [[i, p, b] + buckets + [last.get(p)] for i, (p, b, buckets) in enumerate(per, 1)]
    total_bal = sum(r[2] for r in rows)
    return rep("receivables", "ديون الزبائن وأعمارها",
               [col("#", "int"), col("الزبون", "text"), col("الرصيد")] + [col(lbl) for _, lbl in AGE_BUCKETS] + [col("آخر فاتورة", "date")],
               rows, sc, ["", f"{len(rows)} زبون", total_bal] + tot + [None],
               chart={"type": "hbar", "labels": [lbl for _, lbl in AGE_BUCKETS], "series": [{"name": "الديون", "values": tot}]},
               subtitle=f"كما في {sc.end.strftime('%d/%m/%Y')} · العمر محسوب من تواريخ الفواتير الأحدث فالأقدم")


def aging_summary(sc):
    per, tot = _aging(sc)
    t = sum(tot)
    cnt = [sum(1 for x in per if x[2][i] > 0) for i in range(len(AGE_BUCKETS))]
    rows = [[lbl, cnt[i], tot[i], pct(tot[i], t)] for i, (_, lbl) in enumerate(AGE_BUCKETS)]
    return rep("aging", "ملخص أعمار الديون", [col("العمر", "text"), col("عدد الزبائن", "int"), col("القيمة"), col("النسبة", "pct")],
               rows, sc, ["المجموع", len(per), t, 1.0 if t else None],
               chart={"type": "hbar", "labels": [r[0] for r in rows], "series": [{"name": "الديون", "values": tot}]})


def collections(sc):
    q = (sc.base([Fact.party, func.count(Fact.id), func.sum(Fact.amount), func.max(Fact.date)], "cash")
         .where(Fact.party != "", Fact.amount > 0).group_by(Fact.party).order_by(func.sum(Fact.amount).desc()))
    rows = [[i, p, int(n or 0), float(a or 0), last] for i, (p, n, a, last) in enumerate(sc.rows(q), 1)]
    return rep("collections", "التحصيلات من الزبائن",
               [col("#", "int"), col("الطرف", "text"), col("عدد الإيصالات", "int"), col("القيمة"), col("آخر تحصيل", "date")],
               rows, sc, ["", "المجموع", sum(r[2] for r in rows), sum(r[3] for r in rows), None],
               notes=[] if rows else ["يحتاج عمود الطرف (party) في ربط حركة الخزينة."])


def payables(sc):
    rows = [[i, n, v] for i, (n, v) in enumerate(bal_list(sc, "s"), 1)]
    for m in sc.manual:
        if m.get("side") == "L":
            rows.append([len(rows) + 1, m["name"] + " (يدوي)", float(m["amount"])])
    rows.sort(key=lambda r: -r[2])
    for i, r in enumerate(rows, 1):
        r[0] = i
    cols = [col("#", "int"), col("الدائن", "text")]
    total = ["", "المجموع"]
    notes = []
    fx = fx_balances(sc, "s") if not _past(sc) else {}
    curs = fx_currencies(fx)
    if len(curs) > 1 or (curs and curs[0] != LOCAL):
        for r in rows:
            d = fx.get(r[1], {})
            r[2:2] = [d[c][0] if c in d else None for c in curs]
        cols += [col(f"بال{c}" if c != LOCAL else "بالدينار (حركات محلية)") for c in curs]
        total += [None] * len(curs)
        notes.append("أعمدة العملات: رصيد كل طرف بعملة الحركة الأصلية كما في المنظومة. "
                     "عمود الرصيد بالدينار = مجموع الحركات بالدينار حسب سعر الصرف المسجل في كل حركة.")
    elif _past(sc) and has_foreign(sc, "balances"):
        notes.append("أرصدة العملات الأجنبية تظهر في تقرير اليوم فقط؛ الأرصدة في تاريخ سابق بالدينار.")
    cols.append(col("الرصيد بالدينار"))
    total.append(sum(r[-1] for r in rows))
    sub = as_of_text(sc) + (" · البنود اليدوية من إعداد مجموعة التقارير" if sc.manual else "")
    return rep("payables", "أرصدة الموردين والديون على النشاط", cols, rows, sc, total,
               chart={"type": "hbar", "labels": [r[1] for r in rows[:10]], "series": [{"name": "الرصيد", "values": [r[-1] for r in rows[:10]]}]},
               subtitle=sub, notes=notes)


# ================================================================== ACCOUNTING


def _expense_cats(sc, gran):
    q = sc.base([Fact.date, Fact.party, func.sum(Fact.amount)], "expenses").group_by(Fact.date, Fact.party)
    per = defaultdict(lambda: defaultdict(float))
    tot = defaultdict(float)
    for d, cat, a in sc.rows(q):
        if d:
            per[cat or "مصاريف أخرى"][period_key(d, gran)] += float(a or 0)
            tot[cat or "مصاريف أخرى"] += float(a or 0)
    span = getattr(sc, "_cat_span", None)
    if span:  # a comparison: both periods list the same items, in the same order
        tot = defaultdict(float)
        q = sc.base([Fact.party, func.sum(Fact.amount)], "expenses", start=span[0], end=span[1]).group_by(Fact.party)
        for cat, a in sc.rows(q):
            tot[cat or "مصاريف أخرى"] += float(a or 0)
    return per, sorted(tot, key=lambda c: -tot[c])


def _one_col(keys, r):
    """A single period needs no separate total column."""
    if len(keys) == 1:
        r["columns"] = r["columns"][:-1]
        r["rows"] = [row[:-1] for row in r["rows"]]
    return r


def prev_period(start, end):
    """The period of the same length right before [start, end]: whole months shift by months, the rest by days."""
    nxt = end + timedelta(days=1)
    if start.day == 1 and nxt.day == 1:
        months = (nxt.year - start.year) * 12 + nxt.month - start.month
        def back(d, m):
            y, mo = divmod(d.year * 12 + d.month - 1 - m, 12)
            return date(y, mo + 1, 1)
        return back(start, months), back(nxt, months) - timedelta(days=1)
    n = (end - start).days + 1
    return start - timedelta(days=n), start - timedelta(days=1)


def _compared(sc, fn, key, title):
    """One column for the chosen period, one for the period before it, and the change."""
    import copy
    def totals(a, b):
        s2 = copy.copy(sc)
        s2.start, s2.end, s2._fa, s2._cache, s2.max_cols = a, b, None, {}, 100000
        s2._cat_span = (ps, sc.end)
        s2.f = {k: v for k, v in sc.f.items() if k != "cmp"}
        r = fn(s2)
        return [(row[0], row[-1]) for row in r["rows"]], r.get("styles") or [""] * len(r["rows"])
    ps, pe = prev_period(sc.start, sc.end)
    cur, styles = totals(sc.start, sc.end)
    old = dict(totals(ps, pe)[0])
    rows = []
    for (lab, v), st in zip(cur, styles):
        o = old.get(lab)
        if st not in ("head", "pct"):
            v, o = v or 0, o or 0
        ch = None if st in ("head", "pct") or v is None or o is None else v - o
        rows.append([lab, v, o, ch])
    fmt = lambda a, b: f"{a.strftime('%d/%m/%Y')} – {b.strftime('%d/%m/%Y')}"
    return rep(key, title, [col("البند", "text"), col("الفترة المختارة"), col("الفترة السابقة"), col("التغير")], rows, sc,
               styles=styles, subtitle=f"{fmt(sc.start, sc.end)} مقارنة بـ {fmt(ps, pe)}",
               notes=["الفترة السابقة بنفس الطول وقبل الفترة المختارة مباشرة."])


# main expense headings for the income statement, and the words that put a sub-item (as named in the system) under each
EXPENSE_GROUPS = [
    ("الرواتب والأجور", ["رواتب", "اجور", "أجور", "عمالة", "مكافآت", "مكافات", "حوافز"]),
    ("مصاريف الاستيراد والشحن", ["شحن", "تخليص", "جمارك", "جمرك", "تذاكر", "سفر", "حاويات", "حاوية"]),
    ("مصاريف البيع والتوزيع", ["نقل", "تركيب", "دعاية", "اعلان", "إعلان", "تسويق", "توصيل"]),
    ("مصاريف المحل والمخزن (الإشغال)", ["إيجار", "ايجار", "كهرباء", "مياه", "هاتف", "انترنت", "إنترنت", "نظافة", "تنظيف",
                                        "امن", "أمن", "حراسة", "حماية", "مستلزمات", "صيانة"]),
    ("مصاريف الصرافة والعمولات", ["عمولة", "عمولات", "الحوالة", "حوالة", "صرف", "مصرفية"]),
    ("المصاريف الإدارية والعمومية", ["قرطاسية", "مشروبات", "وجبات", "ضيافة", "ترخيص", "رخص", "ضرائب", "ضريبة", "رسوم", "تأمين"]),
    ("مصاريف أخرى غير تشغيلية", ["صدقات", "زكاة", "تبرع", "عجز", "بناء", "تأسيس", "غرامات"]),
]
NON_OPERATING = {"مصاريف أخرى غير تشغيلية"}
NON_OP_WORDS = ("مصروفات أخرى", "مصاريف أخرى")
OTHER_GROUP = "المصاريف الإدارية والعمومية"


def expense_group(cat):
    c = cat or ""
    for g, words in EXPENSE_GROUPS:
        if any(w in c for w in words):
            return g
    return OTHER_GROUP


def _expense_heads(sc):
    """{expense item: its main heading} when the source system sends one (Opera: x_البند الرئيسي)."""
    out = {}
    q = sc.base([Fact.party, Fact.extra], "expenses", dated=False).where(Fact.extra.like('%البند الرئيسي%')).distinct()
    for cat, extra in sc.rows(q):
        try:
            h = (json.loads(extra) or {}).get("البند الرئيسي", "")
        except ValueError:
            h = ""
        if h and (cat or "مصاريف أخرى") not in out:
            out[cat or "مصاريف أخرى"] = h
    return out


def expense_groups(cats, heads=None):
    """[(main heading, [sub-items, biggest first])] in the statement's order, empty headings left out.
    The source system's own headings win when it sends them; the rest are classified by name."""
    heads = heads or {}
    by = defaultdict(list)
    order = []
    for c in cats:
        g = heads.get(c)
        if g:
            if NON_OP_WORDS and any(w in g for w in NON_OP_WORDS):
                g = "مصاريف أخرى غير تشغيلية"
        else:
            g = expense_group(c)
        if g not in by:
            order.append(g)
        by[g].append(c)
    known = [g for g, _w in EXPENSE_GROUPS]
    order.sort(key=lambda g: (g in NON_OPERATING, known.index(g) if g in known else -1))
    return [(g, by[g]) for g in order]


def income_statement(sc, gran=None):
    if sc.f.get("cmp"):
        return _compared(sc, lambda s2: income_statement(s2, "day"), "income", "قائمة الدخل مع المقارنة")
    gran = gran or sc.gran
    keys = period_keys(sc.start, sc.end, gran)
    if len(keys) > sc.max_cols:
        keys = keys[-sc.max_cols:]
    q = sc.base([Fact.date, func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0))], "sales", start=keys[0]).group_by(Fact.date)
    q_ret = sc.base([Fact.date, func.sum(Fact.amount)], "sales", start=keys[0]).where(Fact.amount < 0).group_by(Fact.date)
    s = by_period(sc.rows(q), gran, 2)
    r = by_period(sc.rows(q_ret), gran, 1)
    per, cats = _expense_cats(sc, gran)
    groups = expense_groups(cats, _expense_heads(sc))

    def line(label, fn, style=""):
        vals = [fn(k) for k in keys]
        return [label] + vals + [None if style == "head" else sum(v for v in vals if v is not None)], style

    out = []
    out.append(line("المبيعات", lambda k: s.get(k, [0, 0])[0] - r.get(k, [0])[0]))
    out.append(line("المردودات", lambda k: r.get(k, [0])[0]))
    out.append(line("صافي المبيعات", lambda k: s.get(k, [0, 0])[0], "sub"))
    out.append(line("تكلفة المبيعات", lambda k: -s.get(k, [0, 0])[1]))
    out.append(line("مجمل الربح", lambda k: s.get(k, [0, 0])[0] - s.get(k, [0, 0])[1], "sub"))
    gsum = lambda items, k: sum(per[c].get(k, 0) for c in items)
    ops = [(g, items) for g, items in groups if g not in NON_OPERATING]
    non = [(g, items) for g, items in groups if g in NON_OPERATING]

    def block(gs):
        for g, items in gs:
            out.append(line(g, lambda k, items=items: -gsum(items, k), "sub"))
            for c in items:
                out.append(line("\u2003" + c, lambda k, c=c: -per[c].get(k, 0)))

    out.append(line("المصاريف التشغيلية", lambda k: None, "head"))
    block(ops)
    opx = lambda k: sum(gsum(items, k) for _, items in ops)
    out.append(line("مجموع المصاريف التشغيلية", lambda k: -opx(k), "sub"))
    gp = lambda k: s.get(k, [0, 0])[0] - s.get(k, [0, 0])[1]
    out.append(line("الربح التشغيلي", lambda k: gp(k) - opx(k), "total"))
    exp = lambda k: sum(per[c].get(k, 0) for c in cats)
    if non:
        out.append(line("البنود غير التشغيلية", lambda k: None, "head"))
        block(non)
    np_ = lambda k: gp(k) - exp(k)
    out.append(line("صافي الربح", np_, "total"))
    rows = [o[0] for o in out]
    styles = [o[1] for o in out]
    net_row, np_row = rows[2], rows[-1]
    rows.append(["هامش صافي الربح"] + [pct(np_row[i], net_row[i]) for i in range(1, len(net_row))])
    styles.append("pct")
    labels = [period_label(k, gran) for k in keys]
    notes = []
    if not any(s.get(k, [0, 0])[1] for k in keys):
        notes.append("تكلفة المبيعات صفر: أضف عمود التكلفة (cost) في ربط المبيعات ليظهر مجمل الربح الصحيح.")
    return _one_col(keys, rep(f"income_{gran}", {"week": "قائمة الدخل الأسبوعية", "month": "قائمة الدخل الشهرية", "quarter": "قائمة الدخل ربع السنوية",
                                  "year": "قائمة الدخل السنوية", "day": "قائمة الدخل اليومية"}[gran],
               [col("البند", "text")] + [col(l) for l in labels] + [col("المجموع")], rows, sc, styles=styles,
               chart={"type": "bar", "labels": labels, "series": [{"name": "صافي المبيعات", "values": net_row[1:-1]},
                                                                  {"name": "صافي الربح", "values": np_row[1:-1]}]},
               notes=notes, subtitle=f"{sc.period_text} · المبالغ بين قوسين تُطرح"))


FIN_WORDS = ("مسحوبات", "شريك", "شركاء", "مستثمر", "قرض", "رأس مال", "راس مال", "تمويل")
INV_WORDS = ("تأسيس", "تاسيس", "بناء", "أصول", "اصول", "سيارة", "معدات", "أثاث المحل", "ديكور")


def cash_section(cat):
    c = cat or ""
    if c == "تحويلات داخلية":
        return "x"
    if c.startswith("رصيد افتتاحي"):
        return "o"
    if any(w in c for w in FIN_WORDS):
        return "f"
    if any(w in c for w in INV_WORDS):
        return "i"
    return "op"


def cash_flow(sc, gran=None):
    if sc.f.get("cmp"):
        return _compared(sc, lambda s2: cash_flow(s2, "day"), "cashflow", "قائمة التدفقات النقدية مع المقارنة")
    gran = gran or sc.gran
    keys = period_keys(sc.start, sc.end, gran)
    if len(keys) > sc.max_cols:
        keys = keys[-sc.max_cols:]
    q = sc.base([Fact.date, Fact.channel, Fact.party, func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0))],
                "cash", start=keys[0])
    if sc.exchange:
        q = q.where(Fact.branch.notin_(sc.exchange))
    q = q.group_by(Fact.date, Fact.channel, Fact.party)
    flows = defaultdict(lambda: defaultdict(float))    # signed: + in, - out
    for d, ch, party, i, o in sc.rows(q):
        if not d:
            continue
        k = period_key(d, gran)
        cat = ("الحساب الجاري مع شركة الصرافة" if party in sc.exchange
               else "تحويلات داخلية" if party in sc.internal else (ch or ""))
        if float(i or 0):
            flows[(cat or "مقبوضات أخرى", "in")][k] += float(i or 0)
        if float(o or 0):
            flows[(cat or "مدفوعات أخرى", "out")][k] -= float(o or 0)
    if sc.exchange:
        # money that lands in an exchange box from our side (an internal account or one of our boxes) left our cash
        # for the exchange company: balance the internal-transfer line and show it as the exchange current account
        qx = (sc.base([Fact.date, Fact.channel, Fact.party, func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0))],
                      "cash", start=keys[0]).where(Fact.branch.in_(sc.exchange))
              .group_by(Fact.date, Fact.channel, Fact.party))
        XL = "الحساب الجاري مع شركة الصرافة"
        for d, ch, party, i, o in sc.rows(qx):
            if not d or party in sc.exchange or not (party in sc.internal or ch == "تحويلات داخلية"):
                continue
            k = period_key(d, gran)
            i, o = float(i or 0), float(o or 0)
            if i:
                flows[("تحويلات داخلية", "in")][k] += i
                flows[(XL, "out")][k] -= i
            if o:
                flows[("تحويلات داخلية", "out")][k] -= o
                flows[(XL, "in")][k] += o
    q0 = sc.base([func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0))], "cash",
                 start=date(1900, 1, 1), end=keys[0] - timedelta(days=1))
    if sc.exchange:
        q0 = q0.where(Fact.branch.notin_(sc.exchange))
    i0, o0 = sc.rows(q0)[0]
    opening = float(i0 or 0) - float(o0 or 0)
    rows, styles = [], []

    def add(label, vals, style=""):
        rows.append([label] + vals + [None if style == "head" else sum(v or 0 for v in vals)]); styles.append(style)

    sections = [("op", "التدفقات من الأنشطة التشغيلية", "صافي التدفق من الأنشطة التشغيلية"),
                ("i", "التدفقات من الأنشطة الاستثمارية", "صافي التدفق من الأنشطة الاستثمارية"),
                ("f", "التدفقات من الأنشطة التمويلية", "صافي التدفق من الأنشطة التمويلية"),
                ("o", "أرصدة افتتاحية وتسويات", "صافي الأرصدة الافتتاحية والتسويات"),
                ("x", "التحويلات بين الخزائن", "صافي التحويلات الداخلية")]
    net = [0.0] * len(keys)
    tin = [0.0] * len(keys)
    tout = [0.0] * len(keys)
    for code, head, foot in sections:
        items = [(c, dr) for (c, dr) in flows if cash_section(c) == code]
        if not items:
            continue
        add(head, [None] * len(keys), "head")
        items.sort(key=lambda cd: (cd[1] != "in", -abs(sum(flows[cd].values()))))
        sub = [0.0] * len(keys)
        for c, dr in items:
            vals = [flows[(c, dr)].get(k, 0) for k in keys]
            add(("مقبوضات: " if dr == "in" else "مدفوعات: ") + c, vals)
            for j, v in enumerate(vals):
                sub[j] += v
                if code != "x":
                    (tin if v > 0 else tout)[j] += abs(v)
        add(foot, sub, "sub")
        net = [a + b for a, b in zip(net, sub)]
    add("صافي التغير في النقدية", net, "total")
    bal, op_list, cl_list = opening, [], []
    for n in net:
        op_list.append(bal); bal += n; cl_list.append(bal)
    rows.append(["رصيد النقدية أول الفترة"] + op_list + [opening]); styles.append("")
    rows.append(["رصيد النقدية آخر الفترة"] + cl_list + [bal]); styles.append("sub")
    labels = [period_label(k, gran) for k in keys]
    notes = ["التصنيف حسب نوع الحركة في المنظومة: المسحوبات والشركاء والقروض تمويلية، والتأسيس والأصول استثمارية، والباقي تشغيلي."]
    if sc.exchange:
        notes.append("خزائن شركة الصرافة مش نقدية: ما تدخلش في رصيد النقدية، واللي ينحول ليها أو منها يطلع في بند الحساب الجاري معاها.")
    return _one_col(keys, rep(f"cashflow_{gran}", {"week": "قائمة التدفقات النقدية الأسبوعية", "month": "قائمة التدفقات النقدية الشهرية",
                                    "quarter": "قائمة التدفقات النقدية ربع السنوية", "year": "قائمة التدفقات النقدية السنوية",
                                    "day": "التدفقات النقدية اليومية"}[gran],
               [col("البند", "text")] + [col(l) for l in labels] + [col("المجموع")], rows, sc, styles=styles,
               chart={"type": "bar", "labels": labels, "series": [{"name": "المقبوضات", "values": tin}, {"name": "المدفوعات", "values": tout}]},
               notes=notes))


def _bs_values(sc, at):
    """Ordered [(label, value, style)] for the balance sheet at date `at`."""
    import copy
    s2 = copy.copy(sc)
    s2.end = at
    s2._fa = None
    s2._cache = {}
    q = s2.base([Fact.branch, func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0))], "cash",
                start=date(1900, 1, 1), end=at).group_by(Fact.branch)
    cash = exch = 0.0
    for box, i, o in s2.rows(q):
        v = float(i or 0) - float(o or 0)
        if box in sc.exchange:
            exch += v
        else:
            cash += v
    stock = defaultdict(float)
    for pid, wh, it, q_, v in stock_rows(s2, at):
        stock[pid] += v
    cbal = bal_list(s2, "c")
    sbal = bal_list(s2, "s")
    exch += sum(v for p, v in cbal if p in sc.exchange) - sum(v for p, v in sbal if p in sc.exchange)
    cbal = [(p, v) for p, v in cbal if p not in sc.exchange]
    rec = sum(v for _, v in cbal if v > 0)
    adv = sum(v for _, v in cbal if v < 0)
    emp = sum(v for _, v in bal_list(s2, "e"))
    sup = sum(v for p, v in sbal if p not in sc.exchange)
    out = [("الأصول", None, "head")]
    A = 0.0
    for pid in sc.pids:
        if pid in stock:
            out.append((f"مخزون {sc.unit.get(pid, '')}", stock[pid], "")); A += stock[pid]
    out += [("ذمم الزبائن", rec, ""), ("سلف الموظفين", emp, ""), ("النقدية بالخزائن والمصارف", cash, "")]
    A += rec + emp + cash
    if sc.exchange:
        out.append(("مستحق لنا عند شركة الصرافة", max(exch, 0.0), "")); A += max(exch, 0.0)
    for m in sc.manual:
        if m["side"] == "A":
            out.append((m["name"], m["amount"], "")); A += m["amount"]
    out.append(("مجموع الأصول", A, "sub"))
    out.append(("الالتزامات", None, "head"))
    L = sup
    out.append(("أرصدة الموردين", sup, ""))
    out.append(("دفعات مقدمة من زبائن", -adv, "")); L += -adv
    if sc.exchange:
        out.append(("مستحق علينا لشركة الصرافة", max(-exch, 0.0), "")); L += max(-exch, 0.0)
    for m in sc.manual:
        if m["side"] == "L":
            out.append((m["name"], m["amount"], "")); L += m["amount"]
    out.append(("مجموع الالتزامات", L, "sub"))
    out.append(("حقوق الملكية", None, "head"))
    E = 0.0
    for m in sc.manual:
        if m["side"] == "E":
            out.append((m["name"], m["amount"], "")); E += m["amount"]
    out.append(("رأس المال الحالي", A - L - E, ""))
    out.append(("مجموع حقوق الملكية", A - L, "total"))
    return out, A, L


def balance_sheet(sc):
    prev = sc.start - timedelta(days=1)
    cur, A, L = _bs_values(sc, sc.end)
    if not sc.f.get("cmp"):
        notes = ["رأس المال الحالي = الأصول − الالتزامات − حصص الشركاء المسجلة يدوياً."]
        if sc.exchange:
            notes.append("شركة الصرافة: كل خزائنها وحساباتها (" + "، ".join(sorted(sc.exchange)) + ") مجمعة في رصيد واحد.")
        return rep("balance", "قائمة المركز المالي (الميزانية)", [col("البند", "text"), col("في " + sc.end.strftime("%d/%m/%Y"))],
                   [[lab, v] for lab, v, st in cur], sc, styles=[st for _, _, st in cur],
                   chart={"type": "hbar", "labels": ["الأصول", "الالتزامات", "حقوق الملكية"], "series": [{"name": "", "values": [A, L, A - L]}]},
                   subtitle="كما في " + sc.end.strftime("%d/%m/%Y"), notes=notes)
    old, A0, L0 = _bs_values(sc, prev)
    old_map = {lab: v for lab, v, st in old}
    rows, styles = [], []
    for lab, v, st in cur:
        o = old_map.get(lab)
        ch = (v - o) if (v is not None and o is not None) else None
        rows.append([lab, v, o, ch]); styles.append(st)
    notes = ["الأرصدة في التاريخين محسوبة من الرصيد الحالي في المنظومة مع خصم الحركات اللي بعد كل تاريخ (للأطراف اللي عندها رصيد اليوم).",
             "رأس المال الحالي = الأصول − الالتزامات − حصص الشركاء المسجلة يدوياً."]
    if sc.exchange:
        notes.append("شركة الصرافة: كل خزائنها وحساباتها (" + "، ".join(sorted(sc.exchange)) + ") مجمعة في رصيد واحد، "
                     "يطلع في الأصول لو هي مدينة لينا، وفي الالتزامات لو احنا مدينين ليها.")
    if not has_moves(sc):
        notes.append("المخزون في التاريخ السابق يحتاج ربط حركة المخزون؛ يظهر بالرصيد الحالي.")
    return rep("balance", "قائمة المركز المالي (الميزانية)",
               [col("البند", "text"), col("في " + sc.end.strftime("%d/%m/%Y")), col("في " + prev.strftime("%d/%m/%Y")), col("التغير")],
               rows, sc, styles=styles,
               chart={"type": "hbar", "labels": ["الأصول", "الالتزامات", "حقوق الملكية"], "series": [{"name": "", "values": [A, L, A - L]}]},
               subtitle=f"مقارنة بين {prev.strftime('%d/%m/%Y')} و {sc.end.strftime('%d/%m/%Y')}", notes=notes)


def expenses_report(sc, gran=None):
    gran = gran or sc.gran
    keys = period_keys(sc.start, sc.end, gran)[-sc.max_cols:]
    per, cats = _expense_cats(sc, gran)
    rows = [[c] + [per[c].get(k, 0) for k in keys] + [sum(per[c].values())] for c in cats]
    tot = ["المجموع"] + [sum(per[c].get(k, 0) for c in cats) for k in keys] + [sum(sum(per[c].values()) for c in cats)]
    labels = [period_label(k, gran) for k in keys]
    return rep(f"expenses_{gran}", "المصاريف حسب البند والفترة", [col("البند", "text")] + [col(l) for l in labels] + [col("المجموع")],
               rows, sc, tot, chart={"type": "hbar", "labels": cats[:10], "series": [{"name": "المصاريف", "values": [sum(per[c].values()) for c in cats[:10]]}]})


def summary(sc):
    sp = sales_period(sc, "month")
    t = sp["total"]
    net, gp = t[4], t[6]
    exp = sum(float(v or 0) for (v,) in sc.rows(sc.base([func.sum(Fact.amount)], "expenses")))
    rec = sum(v for _, v in bal_list(sc, "c") if v > 0)
    stock = sum(r[4] for r in stock_rows(sc))
    sup = sum(v for _, v in bal_list(sc, "s")) + sum(m["amount"] for m in sc.manual if m["side"] == "L")
    per, tot = _aging(sc)
    old = tot[-1] if tot else 0
    return {"net": net, "gp": gp, "margin": pct(gp, net), "np": gp - exp, "np_margin": pct(gp - exp, net),
            "invoices": t[1], "rec": rec, "old": old, "old_pct": pct(old, rec), "stock": stock, "liab": sup,
            "chart": sp["chart"]}


def _recent_checks(sc, t, days=90):
    import copy
    s2 = copy.copy(sc)
    s2.start, s2.end, s2._fa, s2._cache = t - timedelta(days=days), t, None, {}
    return control_checks(s2)


def dashboard(sc):
    """Everything the home page shows for one scope (group or unit)."""
    t = today()
    def sales_between(a, b):
        q = sc.base([func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0)), func.count(func.distinct(Fact.doc))],
                    "sales", start=a, end=b)
        x, c, n = sc.rows(q)[0]
        return float(x or 0), float(c or 0), int(n or 0)
    today_s, today_c, today_n = sales_between(t, t)
    lastw, _, _ = sales_between(t - timedelta(days=7), t - timedelta(days=7))
    m0 = t.replace(day=1)
    mtd, mtd_c, mtd_n = sales_between(m0, t)
    pm_end = m0 - timedelta(days=1)
    pm0 = pm_end.replace(day=1)
    pm_same, _, _ = sales_between(pm0, min(pm_end, pm0.replace(day=min(t.day, pm_end.day))))
    q = sc.base([func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0))], "cash", start=date(1900, 1, 1), end=t)
    i, o = sc.rows(q)[0]
    q = sc.base([func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0))], "cash", start=t, end=t)
    ti, to = sc.rows(q)[0]
    cbal = bal_list(sc, "c")
    sup = bal_list(sc, "s")
    stock = defaultdict(float)
    for pid, wh, it, q_, v in stock_rows(sc, t):
        stock[pid] += v
    per, tot = _aging(sc)
    # last 6 months
    months = []
    y, m = t.year, t.month
    for _ in range(6):
        months.append((y, m))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    months.reverse()
    MN = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]
    chart = []
    for y, m in months:
        a = date(y, m, 1)
        b = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
        x, c, n = sales_between(a, min(b, t))
        chart.append({"m": MN[m - 1], "sales": x, "profit": x - c})
    top_sup = max(sup, key=lambda kv: kv[1]) if sup else None
    # latest purchase invoices with sell-through
    q = (sc.base([Fact.doc, func.min(Fact.date), func.max(Fact.party)], "purchases", dated=False)
         .where(func.coalesce(Fact.channel, "") != PEXP).group_by(Fact.doc).order_by(func.min(Fact.date).desc()).limit(5))
    invs = []
    for doc, d, party in sc.rows(q):
        r = invoice_tracking(sc, doc)
        tq, ts = (r["total"][2], r["total"][5]) if r.get("total") else (0, 0)
        lines = sc.rows(sc.base([func.sum(func.coalesce(Fact.fx, Fact.amount)), func.max(Fact.currency), func.sum(Fact.amount)], "purchases", dated=False)
                        .where(Fact.doc == doc, func.coalesce(Fact.channel, "") != PEXP))[0]
        ex = sc.rows(sc.base([func.sum(Fact.amount)], "purchases", dated=False).where(Fact.doc == doc, func.coalesce(Fact.channel, "") == PEXP))[0][0]
        invs.append({"doc": doc, "date": d, "party": party or "", "fx": float(lines[0] or 0), "cur": (lines[1] or "").strip(),
                     "lyd": float(lines[2] or 0) + float(ex or 0), "sold": pct(ts, tq) or 0, "dead": sum(1 for x in r["rows"] if not x[5] and not x[4])})
    return {
        "today": today_s, "today_n": today_n, "vs_week": pct(today_s - lastw, lastw) if lastw else None,
        "mtd": mtd, "mtd_profit": mtd - mtd_c, "mtd_n": mtd_n, "vs_pm": pct(mtd - pm_same, pm_same) if pm_same else None,
        "cash": float(i or 0) - float(o or 0), "cash_in": float(ti or 0), "cash_out": float(to or 0),
        "rec": sum(v for _, v in cbal if v > 0), "rec_old": tot[-1] if tot else 0,
        "sup": sum(v for _, v in sup), "top_sup": top_sup,
        "stock": sum(stock.values()), "stock_units": [(sc.unit.get(p, ""), v) for p, v in stock.items()],
        "chart": chart, "alerts": _recent_checks(sc, t), "invoices": invs,
    }


# ================================================================== catalogue

MODULES = OrderedDict([
    ("sales", {"title": "المبيعات", "group": "op", "reports": [
        ("sales_invoices", "فواتير المبيعات", lambda sc: sales_invoices(sc)),
        ("sales_items", "مبيعات الأصناف", lambda sc: sales_items(sc)),
        ("sales_qty", "كميات المبيعات (بدون مبالغ)", lambda sc: sales_qty(sc)),
        ("sales_customers", "مبيعات الزبائن", lambda sc: sales_customers(sc)),
        ("sales_month", "المبيعات الشهرية", lambda sc: sales_period(sc, "month")),
        ("sales_week", "المبيعات الأسبوعية", lambda sc: sales_period(sc, "week")),
        ("sales_day", "المبيعات اليومية", lambda sc: sales_period(sc, "day")),
        ("sales_payment", "المبيعات حسب طريقة الدفع", lambda sc: sales_payment(sc)),
        ("sales_branches", "المبيعات حسب الفرع", lambda sc: sales_branches(sc)),
        ("sales_sellers", "المبيعات حسب البائع / المستخدم", lambda sc: sales_sellers(sc)),
        ("sales_returns", "المردودات", lambda sc: sales_returns(sc)),
        ("sales_status", "المبيعات حسب حالة الفاتورة (أودو)", lambda sc: sales_status(sc)),
    ]}),
    ("stock", {"title": "المخزون", "group": "op", "reports": [
        ("items_catalog", "تقرير الأصناف (الاسم والكود والمخزن)", lambda sc: items_catalog(sc)),
        ("items_matrix", "مصفوفة المخازن (توزيع الأصناف واقتراح التحويل)", lambda sc: items_matrix(sc)),
        ("stock_units", "الأرصدة حسب الوحدة", lambda sc: stock_units(sc)),
        ("stock_items", "أرصدة الأصناف", lambda sc: stock_items(sc)),
        ("stock_qty", "أرصدة الأصناف بالكميات", lambda sc: stock_qty(sc)),
        ("stock_low", "أصناف تحت الحد", lambda sc: stock_low(sc)),
        ("stock_dead", "الأصناف الراكدة", lambda sc: stock_dead(sc)),
        ("stock_reorder", "اقتراح الطلبية الجاية", lambda sc: stock_reorder(sc)),
        ("stock_movement", "حركة المخزون (أول وآخر المدة)", lambda sc: stock_movement(sc)),
    ]}),
    ("purchases", {"title": "المشتريات", "group": "op", "reports": [
        ("purchases_period", "المشتريات حسب الفترة", lambda sc: purchases_period(sc)),
        ("purchases_suppliers", "حسب المورد", lambda sc: purchases_suppliers(sc)),
        ("purchases_items", "حسب الصنف", lambda sc: purchases_items(sc)),
        ("purchases_qty", "كميات المشتريات (بدون مبالغ)", lambda sc: purchases_qty(sc)),
        ("purchases_currency", "حسب العملة", lambda sc: purchases_currency(sc)),
        ("purchases_invoices", "فواتير الشراء بالعملتين مع مصاريفها", lambda sc: purchases_invoices(sc)),
        ("purchases_expenses", "مصاريف فواتير الشراء", lambda sc: purchases_expenses(sc)),
        ("invoice_track", "تتبع مبيعات فاتورة", lambda sc: invoice_tracking(sc)),
    ]}),
    ("cash", {"title": "الخزائن والمصارف", "group": "op", "reports": [
        ("cash_ledger", "حركة خزينة معينة ورصيدها", lambda sc: cash_ledger(sc)),
        ("vouchers_in", "إذونات القبض", lambda sc: vouchers(sc, "in")),
        ("vouchers_out", "إذونات الصرف", lambda sc: vouchers(sc, "out")),
        ("transfers", "التحويلات بين الخزائن", lambda sc: transfers(sc)),
        ("cash_accounts", "أرصدة وحركة الخزائن", lambda sc: cash_accounts(sc)),
        ("cash_period", "المقبوضات والمدفوعات", lambda sc: cash_period(sc)),
        ("cash_receipts_accounts", "المقبوضات حسب الخزينة والمصرف", lambda sc: cash_receipts_accounts(sc)),
        ("cash_payment", "المقبوضات والمدفوعات حسب طريقة الدفع", lambda sc: cash_payment(sc)),
        ("cash_in_users", "المقبوضات حسب المستخدم", lambda sc: cash_in_users(sc)),
        ("expenses_users", "المصروفات حسب المستخدم", lambda sc: expenses_users(sc)),
        ("employees", "سلف الموظفين", lambda sc: employees(sc)),
    ]}),
    ("receivables", {"title": "ديون الزبائن", "group": "op", "reports": [
        ("aging", "ملخص الأعمار", lambda sc: aging_summary(sc)),
        ("receivables", "الأرصدة والأعمار", lambda sc: receivables(sc)),
        ("collections", "التحصيلات", lambda sc: collections(sc)),
    ]}),
    ("internal", {"title": "الحساب الجاري بين الوحدات", "group": "op", "reports": [
        ("internal_account", "الحساب الجاري (مخزن ↔ محل)", lambda sc: internal_account(sc)),
        ("internal_period", "الحركة حسب الفترة", lambda sc: internal_monthly(sc)),
    ]}),
    ("controls", {"title": "الرقابة الداخلية", "group": "op", "reports": [
        ("recon_balances", "مطابقة الأرصدة مع أبو غريس", lambda sc: recon_report(sc)),
        ("controls", "ملخص الرقابة", lambda sc: controls(sc)),
        ("control_below_cost", "بيع تحت التكلفة", lambda sc: control_below_cost(sc)),
        ("control_no_cost", "بيع بدون تكلفة", lambda sc: control_no_cost(sc)),
        ("control_negative", "مخزون بالسالب", lambda sc: control_negative(sc)),
        ("control_big_adj", "إيصالات تعديل كبيرة", lambda sc: control_big_adj(sc)),
    ]}),
    ("adjustments", {"title": "إيصالات التعديل", "group": "op", "reports": [
        ("adjustments", "إيصالات التعديل", lambda sc: adjustments(sc)),
        ("adjustments_parties", "حسب الطرف", lambda sc: adjustments_parties(sc)),
    ]}),
    ("payables", {"title": "الموردون والديون", "group": "op", "reports": [
        ("payables", "أرصدة الموردين والديون", lambda sc: payables(sc)),
    ]}),
    ("income", {"title": "قائمة الدخل", "group": "acc", "reports": [
        ("income", "قائمة الدخل (حسب الفترة المختارة)", lambda sc: income_statement(sc)),
    ]}),
    ("cashflow", {"title": "التدفقات النقدية", "group": "acc", "reports": [
        ("cashflow", "التدفقات النقدية (حسب الفترة المختارة)", lambda sc: cash_flow(sc)),
    ]}),
    ("balance", {"title": "المركز المالي", "group": "acc", "reports": [
        ("balance", "قائمة المركز المالي", lambda sc: balance_sheet(sc)),
    ]}),
    ("expenses", {"title": "المصاريف", "group": "acc", "reports": [
        ("expenses", "المصاريف حسب البند والفترة", lambda sc: expenses_report(sc)),
    ]}),
])

REPORTS = {k: (mod, title, fn) for mod, m in MODULES.items() for k, title, fn in m["reports"]}
FULL_ORDER = ["income", "cashflow", "balance", "sales", "stock", "purchases", "cash", "receivables", "payables", "internal", "adjustments", "expenses"]


FULL_SKIP = {"control_below_cost", "control_no_cost", "control_big_adj", "stock_reorder", "invoice_track", "sales_invoices", "purchases_invoices", "purchases_expenses", "adjustments", "sales_month", "sales_week", "sales_day", "sales_returns", "items_catalog", "items_matrix", "stock_items", "stock_low", "stock_movement",
             "vouchers_in", "vouchers_out", "transfers"}


def build(sc, module=None, report=None, modules=None):
    """Return list of (module_title, [report dicts]).
    The full report keeps it readable: one period table for sales (by the chosen grouping)
    and no long item lists; the module exports carry everything."""
    out = _build(sc, module, report, modules)
    if sc.f.get("qty"):
        out = [(t, [qty_only(r) for r in reps]) for t, reps in out]
    if report and any(sc.f.get(k) for k in ("cols", "top", "nz", "sort")):
        out = [(t, [customize(r, sc.f) for r in reps]) for t, reps in out]
    return out


def _build(sc, module=None, report=None, modules=None):
    if report:
        mod, _t, fn = REPORTS[report]
        return [(MODULES[mod]["title"], [fn(sc)])]
    full = not module
    mods = [module] if module else (modules or FULL_ORDER)
    out = []
    for m in mods:
        if m not in MODULES:
            continue
        reps = [fn(sc) for k, _t, fn in MODULES[m]["reports"] if not (full and k in FULL_SKIP)]
        if full and m == "sales":
            reps.insert(0, sales_period(sc, sc.gran if sc.gran != "day" else "month"))
        out.append((MODULES[m]["title"], reps))
    return out


# ================================================================== quantity reports and single-account ledger

def _unit_cols(sc):
    return [(pid, sc.unit.get(pid, "")) for pid in sc.pids if pid in sc.unit]


def sales_qty(sc, limit=2000):
    """Quantities sold per item, split by unit — no money."""
    q = (sc.base([Fact.item, func.max(Fact.code), Fact.project_id, func.sum(Fact.qty), func.count(func.distinct(Fact.doc)), func.max(Fact.date)],
                 "sales").where(Fact.item != "").group_by(Fact.item, Fact.project_id))
    units = _unit_cols(sc)
    agg = {}
    for it, code, pid, qty, n, last in sc.rows(q):
        a = agg.setdefault(it, {"code": code or "", "u": {}, "n": 0, "last": None})
        a["u"][pid] = a["u"].get(pid, 0) + float(qty or 0)
        a["n"] += int(n or 0)
        a["last"] = max([x for x in (a["last"], last) if x]) if (a["last"] or last) else None
    items = sorted(agg.items(), key=lambda kv: -sum(kv[1]["u"].values()))
    multi = len(units) > 1
    rows = []
    for i, (it, a) in enumerate(items[:limit], 1):
        r = [i, a["code"], it] + ([a["u"].get(pid, 0) for pid, _ in units] if multi else []) + [sum(a["u"].values()), a["n"], a["last"]]
        rows.append(r)
    cols = [col("#", "int"), col("الكود", "text"), col("الصنف", "text")] + \
           ([col("مباع في " + n, "int") for _, n in units] if multi else []) + \
           [col("الكمية المباعة", "int"), col("عدد الفواتير", "int"), col("آخر بيع", "date")]
    k = 3 + (len(units) if multi else 0)
    total = ["", "", f"{len(items)} صنف"] + ([sum(r[3 + j] for r in rows) for j in range(len(units))] if multi else []) + \
            [sum(r[k] for r in rows), None, None]
    top = rows[:12]
    return rep("sales_qty", "كميات المبيعات", cols, rows, sc, total,
               chart={"type": "hbar", "labels": [r[2] for r in top], "series": [{"name": "الكمية", "values": [r[k] for r in top]}]},
               notes=["كميات فقط بدون مبالغ. البيع للوحدات الداخلية (من المخزن للمحل) مش محسوب كمبيعات."])


def purchases_qty(sc, limit=2000):
    """Quantities bought per item — no money."""
    q = (sc.base([Fact.item, func.max(Fact.code), func.sum(Fact.qty), func.count(func.distinct(Fact.doc)), func.min(Fact.date), func.max(Fact.date)],
                 "purchases").where(Fact.item != "", func.coalesce(Fact.channel, "") != "مصاريف شراء")
         .group_by(Fact.item).order_by(func.sum(Fact.qty).desc()))
    data = sc.rows(q)
    rows = [[i, code or "", it, float(qt or 0), int(n or 0), first, last] for i, (it, code, qt, n, first, last) in enumerate(data[:limit], 1)]
    return rep("purchases_qty", "كميات المشتريات",
               [col("#", "int"), col("الكود", "text"), col("الصنف", "text"), col("الكمية المشتراة", "int"),
                col("عدد الفواتير", "int"), col("أول شراء", "date"), col("آخر شراء", "date")],
               rows, sc, ["", "", f"{len(data)} صنف", sum(r[3] for r in rows), None, None, None],
               notes=["كميات فقط بدون مبالغ."])


def stock_qty(sc, limit=3000):
    """Stock balance in pieces per item, split by unit — no money."""
    units = _unit_cols(sc)
    multi = len(units) > 1
    agg = {}
    for pid, wh, it, q_, v in stock_rows(sc):
        a = agg.setdefault(it, {})
        a[pid] = a.get(pid, 0) + q_
    items = sorted(agg.items(), key=lambda kv: -sum(kv[1].values()))
    rows = []
    for i, (it, a) in enumerate(items[:limit], 1):
        rows.append([i, it] + ([a.get(pid, 0) for pid, _ in units] if multi else []) + [sum(a.values())])
    cols = [col("#", "int"), col("الصنف", "text")] + ([col("رصيد " + n, "int") for _, n in units] if multi else []) + [col("الرصيد الكلي", "int")]
    total = ["", f"{len(items)} صنف"] + [sum(r[j] for r in rows) for j in range(2, len(cols))]
    return rep("stock_qty", "أرصدة الأصناف بالكميات", cols, rows, sc, total,
               subtitle=as_of_text(sc), notes=["كميات فقط بدون قيم."] + _stock_note(sc))


def cash_ledger(sc, limit=3000):
    """Movement of one cash box / bank account with opening and running balance.
    Without a chosen account: one line per account (opening, in, out, closing).
    A foreign-currency box also shows every amount in its own currency."""
    acc = sc.f.get("account")
    if not acc:
        r = cash_accounts(sc)
        r["key"], r["title"] = "cash_ledger", "اضغط على اسم أي خزينة باش يطلعلك كشف حركتها: التاريخ، مدين، دائن والرصيد"
        return r
    sgn = case((Fact.amount2 > 0, -1), else_=1)
    fxv = func.coalesce(Fact.fx, 0)
    opn = sc.rows(sc.base([func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0)), func.sum(fxv * sgn)], "cash",
                          start=date(1900, 1, 1), end=sc.start - timedelta(days=1)))[0]
    bal = float(opn[0] or 0) - float(opn[1] or 0)
    q = (sc.base([Fact.date, Fact.doc, Fact.party, Fact.channel, Fact.item, Fact.amount, func.coalesce(Fact.amount2, 0),
                  Fact.currency, Fact.fx, Fact.rate], "cash").order_by(Fact.date, Fact.doc))
    data = sc.rows(q)[:limit]
    foreign = [cur_name(r[7]) for r in data if cur_name(r[7]) != LOCAL]
    curs = set(foreign)
    # a box kept in one foreign currency: most of its movements are in that currency
    fx = len(curs) == 1 and len(foreign) * 2 > len(data)
    cur = next(iter(curs)) if fx else ""
    mixed = bool(foreign) and not fx  # a local box with some foreign-currency movements
    fbal = float(opn[2] or 0)
    ti = to = fi = fo = 0.0
    if fx:
        cols = [col("التاريخ", "date"), col("رقم الإذن", "text"), col("الجهة", "text"), col("البيان", "text"),
                col(f"مدين (مقبوض) {cur}"), col(f"دائن (مدفوع) {cur}"), col(f"الرصيد {cur}"), col("سعر الصرف", "rate"),
                col("مدين دينار"), col("دائن دينار"), col("الرصيد دينار")]
        rows, styles = [[None, "", "رصيد أول المدة", "", None, None, fbal, None, None, None, bal]], ["sub"]
    else:
        cols = [col("التاريخ", "date"), col("رقم الإذن", "text"), col("الجهة", "text"), col("النوع", "text"), col("البيان", "text"),
                col("مدين (مقبوض)"), col("دائن (مدفوع)"), col("الرصيد")] + ([col("بالعملة الأجنبية", "text")] if mixed else [])
        rows, styles = [[None, "", "رصيد أول المدة", "", "", None, None, bal] + ([""] if mixed else [])], ["sub"]
    for d, doc, party, ch, desc, i, o, c_, f_, rt in data:
        i, o, f_ = float(i or 0), float(o or 0), float(f_ or 0)
        bal += i - o; ti += i; to += o
        if fx:
            fin, fout = (f_, 0.0) if i else (0.0, f_)
            fbal += fin - fout; fi += fin; fo += fout
            rows.append([d, doc or "", party or "", " — ".join(x for x in (ch, desc) if x), fin or None, fout or None, fbal,
                         float(rt) if rt else None, i or None, o or None, bal])
        else:
            row = [d, doc or "", party or "", ch or "", desc or "", i or None, o or None, bal]
            if mixed:
                cn = cur_name(c_)
                row.append(f"{f_:,.2f} {cn} × {float(rt):g}" if cn != LOCAL and f_ and rt else "")
            rows.append(row)
        styles.append("")
    total = (["", "", "المجموع ورصيد آخر المدة", "", fi, fo, fbal, None, ti, to, bal] if fx
             else ["", "", "المجموع ورصيد آخر المدة", "", "", ti, to, bal] + ([""] if mixed else []))
    notes = [f"خزينة بعملة {cur}: كل حركة معروضة بالعملتين."] if fx else []
    if mixed:
        notes.append("الخزينة بالدينار، والحركات اللي تمت بعملة أجنبية معروضة كمان بعملتها وسعر صرفها.")
    return rep("cash_ledger", f"كشف حركة خزينة: {acc}", cols, rows, sc, total, styles=styles, notes=notes)


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def customize(r, f):
    """Apply the columns and rows chosen on the options page:
    cols = '0,2,5' (indices to keep, in that order) · sort = column index · dir = asc|desc
    top = keep the first N rows · nz = hide rows whose numbers are all zero."""
    r = dict(r)
    rows = list(r["rows"])
    styles = list(r.get("styles") or [])
    ncols = len(r["columns"])
    structured = any(st in ("sub", "head", "pct") for st in styles)   # statements, ledgers: keep row order
    n_all = len(rows)
    notes = list(r.get("notes") or [])
    if not structured:
        pairs = list(zip(rows, styles + [""] * (len(rows) - len(styles))))
        if f.get("nz"):
            numc = [j for j, c in enumerate(r["columns"]) if c["kind"] not in ("text", "date") and c["label"] != "#"]
            pairs = [(row, st) for row, st in pairs if any((_num(row[j]) or 0) != 0 for j in numc if j < len(row))] if numc else pairs
        si = _num(f.get("sort"))
        if si is not None and 0 <= int(si) < ncols:
            j = int(si)
            desc = f.get("dir", "desc") != "asc"
            kind = r["columns"][j]["kind"]
            if kind == "text":
                key = lambda p: str(p[0][j] or "")
            elif kind == "date":
                key = lambda p: str(p[0][j] or "")
            else:
                key = lambda p: (_num(p[0][j]) if _num(p[0][j]) is not None else float("-inf"))
            pairs.sort(key=key, reverse=desc)
        top = int(_num(f.get("top")) or 0)
        if top > 0:
            pairs = pairs[:top]
        rows = [p[0] for p in pairs]
        styles = [p[1] for p in pairs]
        # numbering follows the new order
        if r["columns"] and r["columns"][0]["label"] == "#":
            rows = [[i] + list(row[1:]) for i, row in enumerate(rows, 1)]
        if len(rows) != n_all:
            notes.insert(0, f"معروض {len(rows)} صف من {n_all} حسب اختيارك، والمجموع للصفوف المعروضة.")
            tot = r.get("total")
            if tot:
                new = list(tot)
                for j, c in enumerate(r["columns"]):
                    if j < len(new) and c["kind"] in ("", "money", "int") and c["label"] != "#" and _num(tot[j]) is not None:
                        new[j] = sum(_num(row[j]) or 0 for row in rows if j < len(row))
                r["total"] = new
    elif any(f.get(k) for k in ("top", "nz", "sort")):
        notes.insert(0, "الترتيب والتصفية ما ينطبقوش على الكشوفات (لازم تبقى بترتيب التاريخ).")
    cols = f.get("cols")
    if cols:
        keep = [int(x) for x in str(cols).split(",") if x.strip().isdigit() and int(x) < ncols]
        if keep:
            r["columns"] = [r["columns"][i] for i in keep]
            rows = [[row[i] if i < len(row) else None for i in keep] for row in rows]
            if r.get("total"):
                r["total"] = [r["total"][i] if i < len(r["total"]) else None for i in keep]
            r["chart"] = None
    r["rows"], r["styles"], r["notes"] = rows, styles, notes
    r["custom"] = True
    return r


QTY_DROP = {"", "money", "pct", "rate"}


def qty_only(r):
    """Keep text, dates and counts/quantities; drop every money column."""
    keep = [i for i, c in enumerate(r["columns"]) if c["kind"] not in QTY_DROP]
    if len(keep) == len(r["columns"]):
        return r
    r = dict(r)
    r["columns"] = [r["columns"][i] for i in keep]
    r["rows"] = [[row[i] if i < len(row) else None for i in keep] for row in r["rows"]]
    if r.get("total"):
        r["total"] = [r["total"][i] if i < len(r["total"]) else None for i in keep]
    r["chart"] = None
    r["info"] = None
    return r


# ================================================================== reconciliation with the source system

def recon_data(sc):
    """Per party: balance in the source system (Abu Ghris snapshot) and the net of every movement Marsad holds.
    Same signs as the account statement: + the party owes us, - we owe the party."""
    pids = sc.pids
    def grp(ds, cols):
        q = select(Fact.party, *cols).where(Fact.project_id.in_(pids), Fact.dataset == ds, Fact.party.isnot(None), Fact.party != "")
        return sc.rows(q.group_by(Fact.party))
    snap, kind = {}, {}
    for party, ch, amt in sc.rows(select(Fact.party, Fact.channel, func.sum(Fact.amount))
                                  .where(Fact.project_id.in_(pids), Fact.dataset == "balances").group_by(Fact.party, Fact.channel)):
        k = kind_words(ch)
        kind.setdefault(party, k)
        snap[party] = snap.get(party, 0.0) + (-1 if k == "s" else 1) * float(amt or 0)
    mov = defaultdict(float)
    for party, a in grp("sales", [func.sum(Fact.amount)]):
        mov[party] += float(a or 0)
    for party, a in grp("purchases", [func.sum(Fact.amount)]):
        mov[party] -= float(a or 0)
    for party, i, o in grp("cash", [func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0))]):
        mov[party] += float(o or 0) - float(i or 0)
    for party, dr, cr in grp("adjustments", [func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0))]):
        mov[party] += float(dr or 0) - float(cr or 0)
    out = {}
    for party in set(snap) | {p for p in mov if p in snap}:
        out[party] = {"kind": kind.get(party, "o"), "bal": round(snap.get(party, 0.0), 2), "mov": round(mov.get(party, 0.0), 2)}
    return out


def recon_compare(prev, cur, tol=1.0):
    """Day-over-day check: the change in the source balance must equal the change in Marsad's movements.
    A gap means a movement in the source system that Marsad did not receive (or a back-dated edit)."""
    gaps = []
    for party, c in cur.items():
        p = prev.get(party)
        if not p:
            continue
        d_bal, d_mov = c["bal"] - p["bal"], c["mov"] - p["mov"]
        if abs(d_bal - d_mov) > tol:
            gaps.append({"party": party, "kind": c["kind"], "d_bal": round(d_bal, 2), "d_mov": round(d_mov, 2), "gap": round(d_bal - d_mov, 2)})
    return sorted(gaps, key=lambda g: -abs(g["gap"]))


def recon_report(sc):
    import json as _json
    from .db import get_setting
    data = recon_data(sc)
    st = {}
    try:
        st = _json.loads(get_setting(sc.db, f"recon:{sc.group['id']}", "") or "{}")
    except Exception:
        st = {}
    gaps = {g["party"]: g for g in st.get("gaps", [])}
    who = {"c": "عميل", "s": "مورد", "e": "موظف"}
    rows, styles = [], []
    for party, d in sorted(data.items(), key=lambda kv: (-(kv[0] in gaps), -abs(kv[1]["bal"]))):
        diff = d["bal"] - d["mov"]
        g = gaps.get(party)
        if abs(d["bal"]) < 0.5 and abs(d["mov"]) < 0.5 and not g:
            continue
        rows.append([party, who.get(d["kind"], "أخرى"), d["bal"], d["mov"], diff,
                     g["gap"] if g else None, "⚠️ حركة ناقصة" if g else ("مطابق" if abs(diff) < 1 else "رصيد افتتاحي / قديم")])
        styles.append("warn" if g else "")
    notes = [f"آخر فحص يومي: {st.get('date', 'لسه ما صارش')} — " + (f"{len(gaps)} حساب فيه حركة ناقصة." if gaps else "كل الحسابات مطابقة."),
             "«فرق تاريخي» = الرصيد في أبو غريس ناقص مجموع الحركات اللي عند المرصد؛ غالباً رصيد افتتاحي أو حركات قبل بداية الربط، وثابت ما يتغيرش.",
             "«فرق اليوم» يطلع لما رصيد الحساب في أبو غريس يتغير بمبلغ مختلف عن الحركات الجديدة اللي وصلت للمرصد — يعني فيه حركة ما وصلتش أو تعديل بتاريخ قديم."]
    return rep("recon_balances", "مطابقة الأرصدة مع أبو غريس",
               [col("الحساب", "text"), col("النوع", "text"), col("الرصيد في أبو غريس"), col("مجموع حركات المرصد"),
                col("فرق تاريخي"), col("فرق اليوم"), col("الحالة", "text")],
               rows, sc, ["المجموع", f"{len(rows)} حساب", sum(r[2] for r in rows), sum(r[3] for r in rows), sum(r[4] for r in rows),
                          sum(r[5] or 0 for r in rows) or None, ""],
               styles=styles, notes=notes, subtitle="الرصيد الموجب: عليه لنا · السالب: له علينا")


# ================================================================== amount in words (تفقيط)

_ONES = ["", "واحد", "اثنان", "ثلاثة", "أربعة", "خمسة", "ستة", "سبعة", "ثمانية", "تسعة", "عشرة",
         "أحد عشر", "اثنا عشر", "ثلاثة عشر", "أربعة عشر", "خمسة عشر", "ستة عشر", "سبعة عشر", "ثمانية عشر", "تسعة عشر"]
_TENS = ["", "", "عشرون", "ثلاثون", "أربعون", "خمسون", "ستون", "سبعون", "ثمانون", "تسعون"]
_HUND = ["", "مائة", "مائتان", "ثلاثمائة", "أربعمائة", "خمسمائة", "ستمائة", "سبعمائة", "ثمانمائة", "تسعمائة"]


def _below_1000(n):
    h, r = divmod(n, 100)
    parts = [_HUND[h]] if h else []
    if r:
        if r < 20:
            parts.append(_ONES[r])
        else:
            t, o = divmod(r, 10)
            parts.append((_ONES[o] + " و" if o else "") + _TENS[t])
    return " و".join(parts)


def _scale(n, one, two, few, many):
    if n == 1:
        return one
    if n == 2:
        return two
    w = _below_1000(n)
    return f"{w} {few if 3 <= n <= 10 else many}"


def amount_words(x):
    """Libyan dinar amount in Arabic words, e.g. 1250.5 -> ألف ومائتان وخمسون ديناراً و500 درهم."""
    x = round(float(x or 0), 3)
    n = int(x)
    dirham = int(round((x - n) * 1000))
    if n == 0 and not dirham:
        return "صفر دينار"
    parts = []
    for div, names in ((10 ** 9, ("مليار", "ملياران", "مليارات", "مليار")),
                       (10 ** 6, ("مليون", "مليونان", "ملايين", "مليون")),
                       (1000, ("ألف", "ألفان", "آلاف", "ألف"))):
        q_, n = divmod(n, div)
        if q_:
            parts.append(_scale(q_, *names))
    if n:
        parts.append(_below_1000(n))
    txt = " و".join(p for p in parts if p)
    out = (txt + " دينار ليبي") if txt else ""
    if dirham:
        out += (" و" if out else "") + f"{dirham} درهم"
    return out + " فقط لا غير"


# ------------------------------------------------------------------ report picker (choose report, period, unit, then show)

SECTIONS = OrderedDict([
    ("sales", {"title": "المبيعات", "icon": "bi-graph-up", "modules": ["sales"]}),
    ("purchases", {"title": "المشتريات والفواتير", "icon": "bi-receipt", "modules": ["purchases"]}),
    ("stock", {"title": "المخزون والأصناف", "icon": "bi-box-seam", "modules": ["stock"]}),
    ("accounts", {"title": "الحسابات والكشوفات", "icon": "bi-people", "modules": ["receivables", "payables", "internal", "adjustments"]}),
    ("cash", {"title": "الخزينة والمصاريف", "icon": "bi-safe", "modules": ["cash", "expenses"]}),
    ("fin", {"title": "القوائم المالية", "icon": "bi-journal-text", "modules": ["income", "cashflow", "balance"]}),
    ("controls", {"title": "الرقابة الداخلية", "icon": "bi-shield-check", "modules": ["controls"]}),
])
MODULE_SECTION = {m: k for k, v in SECTIONS.items() for m in v["modules"]}

# the menu of each section in the top bar: (label, report) — each opens the options page with that report chosen
SECTION_MENU = {
    "sales": [("الفواتير", "sales_invoices"), ("الأصناف", "sales_items"), ("الكميات", "sales_qty"), ("الزبائن", "sales_customers"), ("حسب الفترة", "sales_month"), ("الفروع", "sales_branches"), ("البائعين", "sales_sellers"), ("طريقة الدفع", "sales_payment"), ("حالة الفاتورة", "sales_status")],
    "purchases": [("فواتير الشراء", "purchases_invoices"), ("الموردين", "purchases_suppliers"), ("الأصناف", "purchases_items"), ("المصاريف", "purchases_expenses"), ("العملات", "purchases_currency")],
    "stock": [("الأصناف", "items_catalog"), ("مصفوفة المخازن", "items_matrix"), ("الأرصدة", "stock_items"), ("الكميات", "stock_qty"), ("الراكدة", "stock_dead"), ("الطلبية", "stock_reorder"), ("الحركة", "stock_movement")],
    "accounts": [("أرصدة الزبائن", "receivables"), ("أعمار الديون", "aging"), ("الموردين", "payables"), ("الحساب الجاري", "internal_account"), ("إيصالات التعديل", "adjustments")],
    "cash": [("حركة خزينة", "cash_ledger"), ("أرصدة الخزائن", "cash_accounts"), ("القبض", "vouchers_in"), ("الصرف", "vouchers_out"), ("حسب طريقة الدفع", "cash_payment"), ("القبض حسب الحساب", "cash_receipts_accounts"), ("المقبوضات حسب المستخدم", "cash_in_users"), ("المصروفات حسب المستخدم", "expenses_users"), ("المصاريف", "expenses")],
    "fin": [("الدخل", "income"), ("التدفق النقدي", "cashflow"), ("المركز المالي", "balance")],
    "controls": [("المطابقة", "recon_balances"), ("الملخص", "controls"), ("تحت التكلفة", "control_below_cost"), ("مخزون سالب", "control_negative")],
}
SECTION_COLOR = {"sales": "#E4572E", "purchases": "#2E86AB", "stock": "#B07A1E", "accounts": "#7B5EA7", "cash": "#17927B",
                 "fin": "#4F5D75", "controls": "#C0392B"}


def section_menu(sec):
    return [(t, k) for t, k in SECTION_MENU.get(sec, []) if k in REPORTS]


def section_of(path, qp):
    """Which section the page belongs to (for the top bar)."""
    if qp.get("section") in SECTIONS:
        return qp.get("section")
    r = qp.get("report") or qp.get("sel")
    if r in REPORTS:
        if r == "invoice_track":
            return "purchases"
        return MODULE_SECTION.get(REPORTS[r][0], "")
    if qp.get("module") in MODULE_SECTION:
        return MODULE_SECTION[qp.get("module")]
    if path == "/reports/doc":
        return "sales" if qp.get("ds") == "sales" else "purchases"
    if path == "/reports/item":
        return "stock"
    if path == "/reports/statement":
        return "accounts"
    return ""

# reports that show a position "as of" a date; the start date does not matter for them
ASOF = {"items_catalog", "items_matrix", "stock_qty", "stock_units", "stock_items", "stock_low", "stock_dead", "stock_reorder", "aging", "receivables", "payables",
        "cash_accounts", "balance", "internal_account", "control_negative", "control_no_cost"}
# reports that need a time breakdown (day / week / month)
NEEDS_GRAN = {"sales_payment", "cash_payment", "cash_in_users", "expenses_users", "cash_receipts_accounts", "sales_month", "sales_week", "sales_day", "purchases_period", "cash_period", "internal_period", "income", "cashflow"}
PICK_SKIP = {"invoice_track"}  # opened from a purchase invoice

REPORT_DESC = {
    "sales_branches": "كل فرع: الفواتير، الصافي، الربح، النصيب",
    "sales_sellers": "كل بائع أو مستخدم: الفواتير، الصافي، الربح، متوسط الفاتورة، النصيب",
    "cash_receipts_accounts": "كل يوم: كم دخل في كل خزينة وكل مصرف (ووسيلة القبض: LYPAY، ONEPAY…)",
    "sales_status": "أودو: عروض الأسعار، المؤكد بانتظار الفوترة، المفوتر المدفوع وغير المدفوع، المرتجع والملغي — مع البائع",
    "sales_payment": "كل يوم: نقدي، مصرف، صك، آجل", "cash_payment": "القبض والصرف: نقدي، مصرف، صك",
    "sales_qty": "كم قطعة تباعت من كل صنف، ومن أي وحدة — كميات بس",
    "purchases_qty": "كم قطعة اشترينا من كل صنف — كميات بس",
    "stock_qty": "رصيد كل صنف بالقطع في المخزن والمحل — كميات بس",
    "cash_ledger": "تختار خزينة وتشوف رصيدها أول المدة وكل حركة والرصيد بعدها",
    "sales_invoices": "كل فاتورة بيع: رقمها، تاريخها، الزبون والقيمة والربح",
    "sales_items": "كم تباع من كل صنف، قيمته وربحه",
    "sales_customers": "مبيعات كل زبون وربحه",
    "sales_month": "المبيعات مجمعة حسب الفترة (يوم / أسبوع / شهر)",
    "sales_week": "المبيعات أسبوع بأسبوع",
    "sales_day": "المبيعات يوم بيوم",
    "sales_returns": "مرتجعات المبيعات",
    "items_catalog": "كل صنف مع الكود والكمية والمخزن والتكلفة — ابحث بالاسم أو الكود وصفِّ حسب المخزن وصدّر التقرير",
    "items_matrix": "سطر لكل صنف وعمود لكل مخزن مع الإجمالي واقتراح تحويل تلقائي بين المخازن",
    "stock_units": "قيمة المخزون في كل وحدة",
    "stock_items": "رصيد كل صنف وقيمته بالتكلفة",
    "stock_low": "الأصناف اللي قربت تخلص",
    "stock_dead": "أصناف عندها رصيد وما تباعتش من 60 يوم أو أكثر",
    "stock_reorder": "كم تطلب من كل صنف حسب سرعة البيع",
    "stock_movement": "الوارد والصادر لكل صنف في الفترة",
    "purchases_period": "المشتريات حسب الفترة",
    "purchases_suppliers": "مشتريات كل مورد: بضاعة ومصاريف",
    "purchases_items": "الأصناف المشتراة وكمياتها",
    "purchases_currency": "المشتريات حسب العملة بالعملتين",
    "purchases_invoices": "فواتير الشراء بالعملة والسعر والمصاريف",
    "purchases_expenses": "مصاريف فواتير الشراء (شحن، جمارك…)",
    "vouchers_in": "إذونات القبض", "vouchers_out": "إذونات الصرف", "transfers": "التحويلات بين الخزائن",
    "cash_accounts": "رصيد كل خزينة ومصرف", "cash_period": "حركة الخزينة حسب الفترة", "employees": "حركة الموظفين",
    "aging": "أعمار ديون الزبائن", "receivables": "أرصدة الزبائن", "collections": "التحصيلات من الزبائن",
    "payables": "أرصدة الموردين بالعملتين", "internal_account": "الحساب الجاري بين المخزن والمحل",
    "internal_period": "الحساب الجاري حسب الفترة", "adjustments": "إيصالات التعديل بالتفصيل",
    "adjustments_parties": "إيصالات التعديل حسب الحساب", "income": "الإيرادات والتكاليف وصافي الربح",
    "cashflow": "الداخل والخارج من الفلوس", "balance": "الأصول والخصوم وحقوق الملكية",
    "cash_in_users": "كل مستخدم كم قبض في اليوم أو الفترة، نقدي ومصرف وصك",
    "expenses_users": "كل مستخدم كم سجّل مصروفات في اليوم أو الفترة، وأكبر بند عنده",
    "expenses": "المصاريف حسب البند", "controls": "ملخص كل التنبيهات",
    "control_below_cost": "فواتير تباعت تحت التكلفة", "control_no_cost": "أصناف تباعت بدون تكلفة",
    "control_negative": "أصناف رصيدها بالسالب", "control_big_adj": "إيصالات تعديل كبيرة",
}


# which filters make sense for each module
MODULE_FILTERS = {
    "sales": ["branch", "item", "party", "qty"], "purchases": ["branch", "item", "party", "qty"], "stock": ["warehouse", "item", "qty"],
    "cash": ["account", "party"], "receivables": ["party"], "payables": ["party"], "adjustments": ["party"],
    "internal": [], "controls": ["item"], "income": ["cmp"], "cashflow": ["cmp"], "balance": ["cmp"], "expenses": [],
}
QTY_NATIVE = {"sales_qty", "purchases_qty", "stock_qty", "items_matrix"}


def picker(section):
    sec = SECTIONS[section]
    groups = []
    for m in sec["modules"]:
        meta = MODULES.get(m)
        if not meta:
            continue
        flt = MODULE_FILTERS.get(m, [])
        reps = [{"key": k, "title": t, "desc": REPORT_DESC.get(k, ""), "asof": k in ASOF, "gran": k in NEEDS_GRAN,
                 "filters": [x for x in flt if not (x == "qty" and k in QTY_NATIVE)] + (["account"] if k == "cash_ledger" and "account" not in flt else [])
                            + (["who"] if k == "sales_sellers" else [])
                            + (["user"] if k in ("cash_in_users", "expenses_users") else [])}
                for k, t, _f in meta["reports"] if k not in PICK_SKIP]
        if reps:
            groups.append({"module": m, "title": meta["title"], "reports": reps})
    return {"key": section, "title": sec["title"], "icon": sec["icon"], "groups": groups}
