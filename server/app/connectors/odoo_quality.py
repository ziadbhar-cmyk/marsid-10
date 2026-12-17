"""Data-quality checks run directly against an Odoo company: mistakes in how the staff record things,
that leave the books technically valid but wrong (card receipts on a bank, invoices left in draft,
sales to an employee's name, goods delivered while the customer still owes...).

Each check returns {"level", "title", "hint", "items": [(doc, party, amount, note)]}; only checks that
found something are returned. Nothing here writes to Odoo."""
from collections import defaultdict
from datetime import date, timedelta

from .odoo import m2o, m2o_id, _fault

GENERIC = {"", "الدفع اليدوي", "manual payment", "manual", "يدوي", "دفع يدوي"}
CARD_WORDS = ("بطاق", "معاملات", "card")


def _d(x):
    return str(x or "")[:10]


def checks(o, today, days=7):
    since = str(today - timedelta(days=days))
    out = []

    def add(level, title, hint, items):
        if items:
            out.append({"level": level, "title": title, "hint": hint, "items": items,
                        "count": len(items), "amount": sum(abs(i[2] or 0) for i in items)})

    def run(name, fn):
        try:
            fn()
        except Exception as ex:   # one check failing must not hide the others
            out.append({"level": "low", "title": f"ما قدرتش نفحص: {name}", "hint": _fault(ex), "items": [],
                        "count": 0, "amount": 0})

    journals = {j["id"]: j for j in o.kw("account.journal", "search_read", domain=[("type", "in", ["bank", "cash"])],
                                         fields=["name", "type"])}
    card_j = [j for j in journals.values() if any(w in j["name"].lower() for w in CARD_WORDS)]

    # 1) receipts on a bank with a generic method while a card journal exists: usually card sales
    def card_on_bank():
        if not card_j:
            return
        banks = [jid for jid, j in journals.items() if j["type"] == "bank" and j not in card_j]
        if not banks:
            return
        rows = o.kw("account.payment", "search_read",
                    domain=[("payment_type", "=", "inbound"), ("partner_type", "=", "customer"),
                            ("journal_id", "in", banks), ("date", ">=", since), ("state", "not in", ["draft", "canceled", "cancel"])],
                    fields=o.pick("account.payment", ["name", "partner_id", "amount", "date", "journal_id",
                                                      "payment_method_line_id", "create_uid"]))
        items = []
        for p in rows:
            meth = m2o(p.get("payment_method_line_id")).split(" (")[0].strip().lower()
            if meth in GENERIC:
                items.append((p.get("name"), m2o(p.get("partner_id")), p.get("amount") or 0,
                              f"{_d(p.get('date'))} · {m2o(p.get('journal_id'))} · {m2o(p.get('create_uid'))}"))
        add("high", f"قبض على مصرف بطريقة دفع عامة — غالباً بطاقة متسجّلة بدل يومية «{card_j[0]['name']}»",
            "لو هي بطاقة، لازم تتسجّل على يومية البطاقة؛ المصرف يستلم من شركة البطاقات بعدين بتحويل.", items)

    # 2) customer invoices / credit notes left in draft for more than a day
    def drafts():
        rows = o.kw("account.move", "search_read",
                    domain=[("move_type", "in", ["out_invoice", "out_refund"]), ("state", "=", "draft"),
                            ("create_date", "<", str(today) + " 00:00:00")],
                    fields=["partner_id", "amount_total", "move_type", "create_date", "create_uid", "invoice_origin"])
        add("mid", "فواتير وإشعارات دائنة مسودة من أيام فاتت",
            "يا تترحّل يا تتحذف؛ المسودة ما تدخلش الحسابات وتلخبط حالة الطلب.",
            [(("إشعار دائن" if r["move_type"] == "out_refund" else "فاتورة") + f" مسودة ({r.get('invoice_origin') or '—'})",
              m2o(r.get("partner_id")), r.get("amount_total") or 0,
              f"من {_d(r.get('create_date'))} · {m2o(r.get('create_uid'))}") for r in rows])

    # 3) sales recorded on an employee's / user's own name
    def staff_names():
        staff = {m2o_id(u.get("partner_id")) for u in o.kw("res.users", "search_read", domain=[("share", "=", False)],
                                                           fields=["partner_id"])}
        if o.has_model("hr.employee"):
            f = o.pick("hr.employee", ["work_contact_id", "address_home_id"])
            for e in o.kw("hr.employee", "search_read", domain=[], fields=f):
                for k in f:
                    staff.add(m2o_id(e.get(k)))
        staff.discard(None)
        if not staff:
            return
        rows = o.kw("account.move", "search_read",
                    domain=[("move_type", "in", ["out_invoice", "out_refund"]), ("state", "=", "posted"),
                            ("partner_id", "in", list(staff)), ("invoice_date", ">=", since), ("amount_total", ">", 0)],
                    fields=["name", "partner_id", "amount_total", "invoice_date", "invoice_user_id"])
        add("mid", "مبيعات على اسم موظف أو مستخدم المنظومة",
            "زبون الصالة اللي ما عطاش اسمه يتسجّل «زبون عام»، مش باسم البائع.",
            [(r["name"], m2o(r.get("partner_id")), r.get("amount_total") or 0,
              f"{_d(r.get('invoice_date'))} · {m2o(r.get('invoice_user_id'))}") for r in rows])

    # 4) goods delivered while the customer still owes on the order
    def delivered_unpaid():
        if not (o.has_model("stock.picking") and o.has_model("sale.order")):
            return
        pk = o.kw("stock.picking", "search_read",
                  domain=[("state", "=", "done"), ("picking_type_code", "=", "outgoing"), ("date_done", ">=", since + " 00:00:00"),
                          ("sale_id", "!=", False)],
                  fields=["name", "sale_id", "partner_id", "date_done", "write_uid"])
        so_ids = list({m2o_id(p["sale_id"]) for p in pk})
        if not so_ids:
            return
        orders = o.read_ids("sale.order", so_ids, ["name", "amount_total", "invoice_ids", "partner_id"])
        inv_ids = [i for s in orders.values() for i in s.get("invoice_ids") or []]
        invs = o.read_ids("account.move", inv_ids, ["state", "amount_total_signed", "amount_residual_signed"])
        items, seen = [], set()
        for p in pk:
            sid = m2o_id(p["sale_id"])
            s = orders.get(sid)
            if not s or sid in seen:
                continue
            paid = sum((i.get("amount_total_signed") or 0) - (i.get("amount_residual_signed") or 0)
                       for i in (invs.get(x) for x in s.get("invoice_ids") or []) if i and i.get("state") == "posted")
            owed = (s.get("amount_total") or 0) - paid
            if owed > 0.5:
                seen.add(sid)
                items.append((f"{s['name']} · {p['name']}", m2o(s.get("partner_id")), owed,
                              f"سُلّم {_d(p.get('date_done'))} بواسطة {m2o(p.get('write_uid'))} · المدفوع {paid:,.3f} من {s.get('amount_total') or 0:,.3f}"))
        add("high", "بضاعة طلعت والزبون عليه باقي",
            "المبلغ المعروض هو الباقي على الزبون. التسليم قبل السداد يحتاج موافقة.", items)

    # 5) confirmed orders delivered but the final invoice not made
    def to_invoice():
        if not o.has_model("sale.order"):
            return
        rows = o.kw("sale.order", "search_read",
                    domain=[("state", "=", "sale"), ("invoice_status", "=", "to invoice"),
                            ("date_order", "<", str(today - timedelta(days=1)) + " 00:00:00")],
                    fields=["name", "partner_id", "amount_total", "date_order", "user_id"])
        add("mid", "طلبات تسلّمت (كلها أو جزء) وفاتورتها النهائية ما انعملتش",
            "الفاتورة النهائية بعد التسليم تقفل الطلب وتخصم العربون.",
            [(r["name"], m2o(r.get("partner_id")), r.get("amount_total") or 0,
              f"طلب {_d(r.get('date_order'))} · {m2o(r.get('user_id'))}") for r in rows])

    # 6) confirmed orders older than a week with no invoice and nothing delivered
    def stale_orders():
        if not o.has_model("sale.order"):
            return
        f = o.pick("sale.order", ["name", "partner_id", "amount_total", "date_order", "user_id", "invoice_ids", "delivery_status"])
        rows = o.kw("sale.order", "search_read",
                    domain=[("state", "=", "sale"), ("date_order", "<", str(today - timedelta(days=7)) + " 00:00:00")],
                    fields=f)
        add("low", "طلبات مؤكدة من أكثر من أسبوع بلا فاتورة ولا تسليم",
            "تأكد هل الطلب لسه قائم، وإلا يتلغى.",
            [(r["name"], m2o(r.get("partner_id")), r.get("amount_total") or 0,
              f"من {_d(r.get('date_order'))} · {m2o(r.get('user_id'))}")
             for r in rows if not r.get("invoice_ids") and r.get("delivery_status", "pending") in ("pending", False, None)])

    # 7) payments of zero
    def zero_pay():
        rows = o.kw("account.payment", "search_read",
                    domain=[("amount", "=", 0), ("state", "not in", ["canceled", "cancel"]), ("date", ">=", since)],
                    fields=["name", "partner_id", "date", "journal_id", "create_uid"])
        add("low", "دفعات قيمتها صفر", "غالباً انعملت بالغلط؛ تتلغى.",
            [(r["name"], m2o(r.get("partner_id")), 0, f"{_d(r.get('date'))} · {m2o(r.get('journal_id'))} · {m2o(r.get('create_uid'))}")
             for r in rows])

    # 8) posted entries still waiting for the accountant's review
    def to_review():
        if "checked" not in o.fields("account.move"):
            return
        n = o.kw("account.move", "search_count",
                 domain=[("checked", "=", False), ("state", "=", "posted"), ("date", "<", str(today - timedelta(days=2)))])
        if n:
            out.append({"level": "low", "title": f"{n} قيد مرحّل من أكثر من يومين لسه «بانتظار المراجعة»",
                        "hint": "راجعهم من فلتر «بانتظار المراجعة» في أودو وعلّمهم «تمت مراجعته».", "items": [],
                        "count": n, "amount": 0})

    for name, fn in [("البطاقة على المصرف", card_on_bank), ("المسودات", drafts), ("أسماء الموظفين", staff_names),
                     ("التسليم والباقي", delivered_unpaid), ("الفواتير النهائية", to_invoice), ("الطلبات القديمة", stale_orders),
                     ("الدفعات الصفرية", zero_pay), ("بانتظار المراجعة", to_review)]:
        run(name, fn)
    order = {"high": 0, "mid": 1, "low": 2}
    out.sort(key=lambda x: order.get(x["level"], 3))
    return out


def summary_lines(name, found, limit=4):
    """Short Telegram lines for one company."""
    real = [x for x in found if x["items"] or x["count"]]
    if not real:
        return [f"✅ {name}: ما فيش ملاحظات على تسجيل البيانات."]
    L = [f"🧾 {name}: {len(real)} ملاحظة على تسجيل البيانات"]
    for x in real[:limit]:
        icon = {"high": "🔴", "mid": "🟠"}.get(x["level"], "⚪")
        amt = f" · {x['amount']:,.0f}" if x["amount"] else ""
        L.append(f"   {icon} {x['title']} ({x['count']}{amt})")
    return L
