"""Odoo connector — reads only.

Two transports, picked automatically:
  * JSON-2 (Odoo 19+, /json/2/<model>/<method> with an API key) — the API Odoo is moving to;
  * XML-RPC (/xmlrpc/2, Odoo 12 → 19) — deprecated by Odoo, removed on Odoo Online 21.1.

Needs: url, db, username (login email) and an API key (or the password, XML-RPC only).

What is pulled, and from where:
  sales      posted customer invoices and credit notes, line by line (what was really sold and returned),
             plus POS orders that were not invoiced. Down payments (العرابين) are marked on their lines.
  cash       every posted line on a cash/bank account, so payments, transfers, expenses and salaries
             paid from a box or a bank all show, with the payment method and the invoice they settle.
  purchases  confirmed purchase orders.
  stock      current quantities and value per warehouse.
  balances   customer and supplier balances.
  expenses   posted lines on expense accounts (cost of goods sold is left out — it is in sales).
  production finished manufacturing orders.
"""
import json
import re
import time
import urllib.error
import urllib.request
import xmlrpc.client
from collections import defaultdict

from ..db import Mapping, log, now
from ..ingest import upsert

BATCH = 2000
CHUNK = 500   # ids per read() call


class Odoo:
    def __init__(self, url, db, username, password, timeout=60):
        self.url = url.rstrip("/")
        self.db = db
        self.username = username
        self.password = password
        self.timeout = timeout
        self.mode = None          # "json2" | "xmlrpc"
        transport = _TimeoutTransport(timeout) if self.url.startswith("http:") else _TimeoutSafeTransport(timeout)
        self.common = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/common", transport=transport, allow_none=True)
        self.models = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/object", transport=transport, allow_none=True)
        self.uid = None
        self._fields = {}
        self._models = {}
        self.lang = None          # the API user's language, so names come as the users see them

    # ------------------------------------------------------------ transport
    def _json2(self, model, method, body):
        req = urllib.request.Request(
            f"{self.url}/json/2/{model}/{method}", data=json.dumps(body, default=str).encode(), method="POST",
            headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"bearer {self.password}",
                     "X-Odoo-Database": self.db, "User-Agent": "marsad"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode() or "null")
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read().decode()).get("message") or str(e)
            except Exception:
                msg = str(e)
            raise RuntimeError(f"أودو رد بخطأ {e.code}: {msg}") from None

    def login(self):
        """Try JSON-2 first (needs an API key); fall back to XML-RPC."""
        try:
            ctx = self._json2("res.users", "context_get", {})
            if isinstance(ctx, dict):
                self.mode = "json2"
                uid = ctx.get("uid")
                if not uid:
                    found = self._json2("res.users", "search", {"domain": [["login", "=", self.username]], "limit": 1})
                    uid = found[0] if found else 0
                self.uid = uid or -1
                self.lang = ctx.get("lang")
                ver = self._version_json()
                return {"server_version": ver, "transport": "JSON-2"}
        except Exception:
            self.mode = None
        version = self.common.version()
        self.uid = self.common.authenticate(self.db, self.username, self.password, {})
        if not self.uid:
            raise PermissionError("فشل تسجيل الدخول: تأكد من اسم المستخدم ومفتاح API واسم قاعدة البيانات")
        self.mode = "xmlrpc"
        try:
            self.lang = (self.kw("res.users", "context_get") or {}).get("lang")
        except Exception:
            self.lang = None
        version = dict(version)
        version["transport"] = "XML-RPC"
        return version

    def _version_json(self):
        try:
            req = urllib.request.Request(f"{self.url}/web/version", headers={"User-Agent": "marsad"})
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode()).get("version", "?")
        except Exception:
            return "?"

    def kw(self, model, method, ids=None, **kw):
        """Call a model method with named arguments; `ids` is the recordset for record methods (read)."""
        if self.lang and "context" not in kw and method != "context_get":
            kw["context"] = {"lang": self.lang}
        if self.mode == "json2":
            body = dict(kw)
            if ids is not None:
                body["ids"] = list(ids)
            return self._json2(model, method, body)
        args = [list(ids)] if ids is not None else []
        if method in ("search_read", "search_count", "search") and "domain" in kw:
            args = [kw.pop("domain")]
        return self.models.execute_kw(self.db, self.uid, self.password, model, method, args, kw)

    # kept for older callers: call(model, method, domain, **kw)
    def call(self, model, method, *args, **kw):
        if method in ("search_read", "search_count", "search") and args:
            return self.kw(model, method, domain=args[0], **kw)
        if method == "read" and args:
            return self.kw(model, method, ids=args[0], **kw)
        return self.kw(model, method, **kw)

    # ------------------------------------------------------------ helpers
    def has_model(self, model):
        if model not in self._models:
            try:
                self._models[model] = bool(self.kw("ir.model", "search_count", domain=[("model", "=", model)]))
            except Exception:
                self._models[model] = False
        return self._models[model]

    def fields(self, model):
        if model not in self._fields:
            self._fields[model] = set(self.kw(model, "fields_get", attributes=["type"]).keys())
        return self._fields[model]

    def pick(self, model, wanted):
        have = self.fields(model)
        return [f for f in wanted if f in have]

    def read_all(self, model, domain, fields, order="id"):
        offset = 0
        while True:
            rows = self.kw(model, "search_read", domain=domain, fields=fields, offset=offset, limit=BATCH, order=order)
            if not rows:
                break
            yield rows
            if len(rows) < BATCH:
                break
            offset += BATCH

    def read_ids(self, model, ids, fields):
        out = {}
        ids = [i for i in dict.fromkeys(ids) if i]
        for i in range(0, len(ids), CHUNK):
            for r in self.kw(model, "read", ids=ids[i:i + CHUNK], fields=fields):
                out[r["id"]] = r
        return out


class _TimeoutTransport(xmlrpc.client.Transport):
    def __init__(self, timeout):
        super().__init__()
        self._timeout = timeout

    def make_connection(self, host):
        c = super().make_connection(host)
        c.timeout = self._timeout
        return c


class _TimeoutSafeTransport(xmlrpc.client.SafeTransport):
    def __init__(self, timeout):
        super().__init__()
        self._timeout = timeout

    def make_connection(self, host):
        c = super().make_connection(host)
        c.timeout = self._timeout
        return c


def m2o(v):
    return v[1] if isinstance(v, (list, tuple)) and len(v) > 1 else ""


def m2o_id(v):
    return v[0] if isinstance(v, (list, tuple)) and v else (v if isinstance(v, int) else None)


def client_for(project):
    c = project.conn
    return Odoo(c.get("url", ""), c.get("db", ""), c.get("username", ""), c.get("password", ""))


def test_connection(conn):
    o = Odoo(conn["url"], conn["db"], conn["username"], conn["password"], timeout=30)
    version = o.login()
    companies = [c["name"] for c in o.kw("res.company", "search_read", domain=[], fields=["name"], limit=10)]
    mods = [m for m in ("sale", "point_of_sale", "purchase", "stock", "account", "mrp")
            if o.kw("ir.module.module", "search_count", domain=[("name", "=", m), ("state", "=", "installed")])]
    return {"version": f"{version.get('server_version', '?')} ({version.get('transport', '')})",
            "companies": companies, "modules": mods}


# ---------------------------------------------------------------- datasets

def _since(mp):
    return mp.watermark_value or "1970-01-01 00:00:00"


def _wm(rows, current):
    best = current or ""
    for r in rows:
        w = r.get("write_date") or ""
        if w > best:
            best = w
    return best


def _stamp():
    return now().strftime("%Y-%m-%d %H:%M:%S")


def _acc_types(o):
    return "account_type" in o.fields("account.account")


def pull_sales(o, mp):
    """Posted customer invoices and credit notes, line by line. Full snapshot each time, so an invoice
    that is reset to draft, cancelled or reversed later is reflected too."""
    out = []
    if o.has_model("account.move") and _acc_types(o):
        aml = "account.move.line"
        f = o.pick(aml, ["move_id", "move_name", "date", "partner_id", "product_id", "name", "quantity",
                         "balance", "display_type", "account_id"])
        dom = [("move_id.move_type", "in", ["out_invoice", "out_refund"]), ("parent_state", "=", "posted")]
        dom_prod = dom + ([("display_type", "=", "product")] if "display_type" in o.fields(aml) else
                          [("exclude_from_invoice_tab", "=", False)])
        lines = [r for rows in o.read_all(aml, dom_prod, f) for r in rows]
        # cost of goods sold posted with the invoice (perpetual / anglo-saxon valuation)
        cogs = defaultdict(float)
        for rows in o.read_all(aml, dom + [("account_id.account_type", "=", "expense_direct_cost")],
                               ["move_id", "product_id", "balance"]):
            for r in rows:
                cogs[(m2o_id(r.get("move_id")), m2o_id(r.get("product_id")))] += r.get("balance") or 0
        down = set()
        if "sale_line_ids" in o.fields(aml) and o.has_model("sale.order.line"):
            try:
                for rows in o.read_all(aml, dom_prod + [("sale_line_ids.is_downpayment", "=", True)], ["id"]):
                    down.update(r["id"] for r in rows)
            except Exception:
                pass
        mf = o.pick("account.move", ["move_type", "invoice_user_id", "team_id", "invoice_origin", "payment_state",
                                     "ref", "reversed_entry_id", "create_uid"])
        moves = o.read_ids("account.move", [m2o_id(r.get("move_id")) for r in lines], mf)
        # the sale order behind each invoice: its salesperson and the user who entered it
        orders = {}
        if o.has_model("sale.order"):
            names = sorted({n.strip() for mv in moves.values() for n in (mv.get("invoice_origin") or "").split(",")
                            if n.strip()})
            sf = o.pick("sale.order", ["name", "user_id", "create_uid"])
            for i in range(0, len(names), CHUNK):
                try:
                    for so in o.kw("sale.order", "search_read", domain=[("name", "in", names[i:i + CHUNK])], fields=sf):
                        orders[so["name"]] = so
                except Exception:
                    break
        used_cogs = set()
        for r in lines:
            mid = m2o_id(r.get("move_id"))
            mv = moves.get(mid, {})
            refund = mv.get("move_type") == "out_refund"
            amount = -(r.get("balance") or 0)          # company currency; credit notes come out negative
            qty = r.get("quantity") or 0
            if refund:
                qty = -abs(qty)
            if not amount and not qty:
                continue
            pid = m2o_id(r.get("product_id"))
            cost = None
            if (mid, pid) in cogs and (mid, pid) not in used_cogs:
                cost = cogs[(mid, pid)]
                used_cogs.add((mid, pid))
            is_down = r["id"] in down
            item = m2o(r.get("product_id")) or (r.get("name") or "").split("\n")[0]
            if is_down:
                item = "عربون (دفعة مقدمة)" if amount >= 0 else "خصم عربون مستلم سابقاً"
            row = {"uid": f"aml-{r['id']}", "date": r.get("date"), "doc_no": r.get("move_name") or m2o(r.get("move_id")),
                   "customer": m2o(r.get("partner_id")), "branch": m2o(mv.get("team_id")),
                   "channel": "مرتجع" if refund else ("عربون" if is_down else "فاتورة"),
                   "item": item[:300], "item_code": str(pid or ""), "qty": qty, "amount": amount, "cost": cost,
                   "x_أمر البيع": mv.get("invoice_origin") or "",
                   "x_حالة الدفع": mv.get("payment_state") or ""}
            so = next((orders[n.strip()] for n in (mv.get("invoice_origin") or "").split(",") if n.strip() in orders), {})
            row["x_بائع أمر البيع"] = m2o(so.get("user_id")) or ""
            row["x_بائع الفاتورة"] = m2o(mv.get("invoice_user_id")) or ""
            row["x_البائع"] = row["x_بائع أمر البيع"] or row["x_بائع الفاتورة"]
            row["x_أدخلها"] = m2o(so.get("create_uid")) or m2o(mv.get("create_uid")) or ""
            if is_down:
                row["x_عربون"] = "نعم"
            if mv.get("reversed_entry_id"):
                row["x_عكس الفاتورة"] = m2o(mv.get("reversed_entry_id"))
            out.append(row)
    elif o.has_model("sale.order"):   # very old Odoo without account.move: fall back to confirmed orders
        f = o.pick("sale.order", ["name", "date_order", "partner_id", "amount_total", "team_id", "warehouse_id",
                                  "margin", "user_id"])
        for rows in o.read_all("sale.order", [("state", "in", ["sale", "done"])], f):
            for r in rows:
                margin = r.get("margin")
                out.append({"uid": f"so-{r['id']}", "date": (r.get("date_order") or "")[:10], "doc_no": r["name"],
                            "customer": m2o(r.get("partner_id")),
                            "branch": m2o(r.get("warehouse_id")) or m2o(r.get("team_id")), "channel": "مبيعات",
                            "amount": r.get("amount_total") or 0, "x_البائع": m2o(r.get("user_id")),
                            "cost": (r.get("amount_total") or 0) - margin if isinstance(margin, (int, float)) else None})
    if o.has_model("pos.order"):      # POS tickets that were not turned into invoices
        f = o.pick("pos.order", ["name", "date_order", "partner_id", "amount_total", "config_id", "margin", "user_id",
                                 "employee_id", "create_uid"])
        for rows in o.read_all("pos.order", [("state", "in", ["paid", "done"])], f):
            for r in rows:
                margin = r.get("margin")
                out.append({"uid": f"pos-{r['id']}", "date": (r.get("date_order") or "")[:10],
                            "doc_no": r["name"], "customer": m2o(r.get("partner_id")) or "نقدي",
                            "branch": m2o(r.get("config_id")), "channel": "نقطة بيع",
                            "amount": r.get("amount_total") or 0,
                            "x_البائع": m2o(r.get("employee_id")) or m2o(r.get("user_id")),
                            "x_أدخلها": m2o(r.get("create_uid")) or m2o(r.get("user_id")),
                            "cost": (r.get("amount_total") or 0) - margin if isinstance(margin, (int, float)) else None})
    return out, _stamp(), True


def pull_purchases(o, mp):
    out, wm = [], mp.watermark_value
    if not o.has_model("purchase.order"):
        return out, wm, False
    f = o.pick("purchase.order", ["name", "date_order", "date_approve", "partner_id", "amount_total",
                                  "picking_type_id", "write_date"])
    dom = [("state", "in", ["purchase", "done"]), ("write_date", ">", _since(mp))]
    for rows in o.read_all("purchase.order", dom, f, order="write_date"):
        for r in rows:
            out.append({"uid": f"po-{r['id']}", "date": (r.get("date_approve") or r.get("date_order") or "")[:10],
                        "doc_no": r["name"], "supplier": m2o(r.get("partner_id")),
                        "branch": m2o(r.get("picking_type_id")), "amount": r.get("amount_total") or 0})
        wm = _wm(rows, wm)
    return out, wm, False


def pull_stock(o, mp):
    out = []
    if not o.has_model("stock.quant"):
        return out, mp.watermark_value, True
    f = o.pick("stock.quant", ["product_id", "location_id", "warehouse_id", "quantity", "value"])
    dom = [("location_id.usage", "=", "internal")]
    for rows in o.read_all("stock.quant", dom, f):
        for r in rows:
            out.append({"uid": f"q-{r['id']}", "item": m2o(r.get("product_id")),
                        "item_code": str(m2o_id(r.get("product_id")) or ""),
                        "warehouse": m2o(r.get("warehouse_id")) or m2o(r.get("location_id")),
                        "qty": r.get("quantity") or 0, "value": r.get("value") or 0})
    return out, _stamp(), True


def pull_balances(o, mp):
    out = []
    f = o.pick("res.partner", ["name", "credit", "debit"])
    if "credit" not in f:
        return out, mp.watermark_value, True
    try:
        for rows in o.read_all("res.partner", ["|", ("credit", "!=", 0), ("debit", "!=", 0)], f):
            for r in rows:
                if r.get("credit"):
                    out.append({"party_type": "عميل", "party": r["name"], "balance": r["credit"]})
                if r.get("debit"):
                    out.append({"party_type": "مورد", "party": r["name"], "balance": r["debit"]})
    except (xmlrpc.client.Fault, RuntimeError):
        pass
    return out, _stamp(), True


# a counterpart account type -> what kind of cash movement it is
_KIND = {
    "expense": "مصروفات", "expense_depreciation": "مصروفات", "expense_direct_cost": "مصروفات",
    "asset_prepayments": "مصروفات مدفوعة مقدماً", "asset_fixed": "شراء أصول", "asset_non_current": "شراء أصول",
    "income": "إيرادات أخرى", "income_other": "إيرادات أخرى",
    "equity": "رصيد افتتاحي / حساب المالك", "equity_unaffected": "رصيد افتتاحي",
    "liability_payable": "دفع مورد", "asset_receivable": "تحصيل من زبون",
}


def _kind_of(lines, cash_ids):
    """What the other side of a journal entry says about the cash movement."""
    other = [l for l in lines if m2o_id(l.get("account_id")) not in cash_ids]
    if not other:
        return "تحويلات داخلية"
    names = " ".join(m2o(l.get("account_id")) for l in other)
    if any(w in names for w in ("مرتب", "رواتب", "راتب", "Salar", "salar")):
        return "رواتب"
    if any(w in names for w in ("موظف", "سلف", "عهد")):
        return "رواتب وسلف موظفين"
    if any(w in names for w in ("Opening", "افتتاح")):
        return "رصيد افتتاحي"
    for l in other:
        k = _KIND.get(l.get("_type"))
        if k:
            return k
    return "أخرى"


def pull_cash(o, mp):
    """Every posted line on a cash or bank account (full snapshot): receipts, payments, transfers between
    our own boxes, expenses and salaries paid from a box, with the method and the invoice they settle."""
    out = []
    if not _acc_types(o):
        return out, mp.watermark_value, True
    accs = {a["id"]: a for a in o.kw("account.account", "search_read", domain=[("account_type", "=", "asset_cash")],
                                     fields=["code", "name"])}
    if not accs:
        return out, _stamp(), True
    box = {aid: a["name"] for aid, a in accs.items()}
    kind = {aid: "" for aid in accs}   # "" cash, "مصرف" bank, "بطاقة" card clearing
    for j in o.kw("account.journal", "search_read", domain=[("type", "in", ["bank", "cash"])],
                  fields=["name", "type", "default_account_id"]):
        aid = m2o_id(j.get("default_account_id"))
        if aid in accs:
            box[aid] = j["name"]
            if j["type"] == "bank":
                kind[aid] = "بطاقة" if ("بطاق" in j["name"] or "معاملات" in j["name"] or "card" in j["name"].lower()) else "مصرف"
    aml = "account.move.line"
    f = o.pick(aml, ["move_id", "move_name", "date", "partner_id", "name", "ref", "debit", "credit",
                     "account_id", "payment_id", "create_uid"])
    lines = [r for rows in o.read_all(aml, [("account_id", "in", list(accs)), ("parent_state", "=", "posted")], f)
             for r in rows]
    # payments: who paid, how, and which invoices they settle
    pf = o.pick("account.payment", ["partner_type", "payment_type", "payment_method_line_id", "reconciled_invoice_ids"])
    pays = o.read_ids("account.payment", [m2o_id(r.get("payment_id")) for r in lines], pf) if "payment_id" in f else {}
    inv_ids = [i for p in pays.values() for i in (p.get("reconciled_invoice_ids") or [])[:1]]
    inv_names = {k: v.get("name") for k, v in o.read_ids("account.move", inv_ids, ["name"]).items()}
    # entries that are not payments: look at their other lines to name the movement
    plain = {m2o_id(r.get("move_id")) for r in lines if not m2o_id(r.get("payment_id"))}
    by_move = defaultdict(list)
    if plain:
        acc_type = {}
        for rows in o.read_all(aml, [("move_id", "in", list(plain))], ["move_id", "account_id"]):
            for r in rows:
                by_move[m2o_id(r.get("move_id"))].append(r)
                acc_type[m2o_id(r.get("account_id"))] = None
        for a in o.read_ids("account.account", list(acc_type), ["account_type"]).values():
            acc_type[a["id"]] = a.get("account_type")
        for lst in by_move.values():
            for l in lst:
                l["_type"] = acc_type.get(m2o_id(l.get("account_id")))
    for r in lines:
        aid = m2o_id(r.get("account_id"))
        mid = m2o_id(r.get("move_id"))
        pay = pays.get(m2o_id(r.get("payment_id")))
        method = ""
        invoice = ""
        if pay:
            method = re.sub(r"\s*\([^()]*\)\s*$", "", m2o(pay.get("payment_method_line_id"))).strip()
            ri = (pay.get("reconciled_invoice_ids") or [])[:1]
            invoice = inv_names.get(ri[0], "") if ri else ""
            if pay.get("partner_type") == "customer":
                cat = "مبيعات نقدية" if pay.get("payment_type") == "inbound" else "مردودات مبيعات"
            else:
                cat = "دفع مورد" if pay.get("payment_type") == "outbound" else "مرتجع من مورد"
        else:
            cat = _kind_of(by_move.get(mid, []), set(accs))
        row = {"uid": f"aml-{r['id']}", "date": r.get("date"), "doc_no": r.get("move_name") or m2o(r.get("move_id")),
               "account": box.get(aid, m2o(r.get("account_id"))), "category": cat,
               "party": m2o(r.get("partner_id")),
               "description": (r.get("name") or r.get("ref") or "")[:300],
               "amount_in": r.get("debit") or 0, "amount_out": r.get("credit") or 0}
        if kind.get(aid):
            row["x_طريقة الدفع"] = kind[aid]
        if method:
            row["x_وسيلة الدفع في أودو"] = method
        if invoice:
            row["x_فاتورة البيع"] = invoice
        if m2o(r.get("create_uid")):
            row["x_المستخدم"] = m2o(r.get("create_uid"))
        out.append(row)
    return out, _stamp(), True


def pull_expenses(o, mp):
    out, wm = [], mp.watermark_value
    model = "account.move.line"
    fields = o.fields(model)
    if _acc_types(o):
        dom = [("account_id.account_type", "in", ["expense", "expense_depreciation"])]
    elif "user_type_id" in o.fields("account.account"):
        dom = [("account_id.user_type_id.type", "=", "other"), ("account_id.internal_group", "=", "expense")]
    else:
        return out, wm, False
    if "parent_state" in fields:
        dom.append(("parent_state", "=", "posted"))
    f = o.pick(model, ["date", "move_name", "account_id", "name", "debit", "credit", "create_uid", "expense_id"])
    try:
        lines = [r for rows in o.read_all(model, dom, f) for r in rows]
        exp = {}
        if "expense_id" in f and o.has_model("hr.expense"):
            try:   # an expense from the Expenses app: who entered it and for which employee
                exp = o.read_ids("hr.expense", [m2o_id(r.get("expense_id")) for r in lines],
                                 o.pick("hr.expense", ["create_uid", "employee_id"]))
            except Exception:
                exp = {}
        for r in lines:
            e = exp.get(m2o_id(r.get("expense_id"))) or {}
            row = {"uid": f"aml-{r['id']}", "date": r.get("date"), "doc_no": r.get("move_name") or "",
                   "category": m2o(r.get("account_id")), "description": r.get("name") or "",
                   "amount": (r.get("debit") or 0) - (r.get("credit") or 0)}
            who = m2o(e.get("create_uid")) or m2o(r.get("create_uid"))
            if who:
                row["x_المستخدم"] = who
            if m2o(e.get("employee_id")):
                row["x_الموظف"] = m2o(e.get("employee_id"))
            out.append(row)
    except (xmlrpc.client.Fault, RuntimeError):
        return [], wm, False
    return out, _stamp(), True


def pull_production(o, mp):
    out, wm = [], mp.watermark_value
    if not o.has_model("mrp.production"):
        return out, wm, False
    f = o.pick("mrp.production", ["name", "date_finished", "date_planned_start", "date_start", "product_id",
                                  "qty_produced", "product_qty", "write_date"])
    for rows in o.read_all("mrp.production", [("state", "=", "done"), ("write_date", ">", _since(mp))], f,
                           order="write_date"):
        for r in rows:
            d = r.get("date_finished") or r.get("date_start") or r.get("date_planned_start") or ""
            out.append({"uid": f"mo-{r['id']}", "date": d[:10], "order_no": r["name"],
                        "product": m2o(r.get("product_id")),
                        "qty": r.get("qty_produced") or r.get("product_qty") or 0})
        wm = _wm(rows, wm)
    return out, wm, False


# order statuses, in the order the report lists them
ST_QUOTE = "عرض سعر"
ST_WAIT = "مؤكد — بانتظار الفوترة"
ST_DRAFT = "فاتورة مسودة (غير مرحّلة)"
ST_PART = "مفوتر جزئياً"
ST_UNPAID = "مفوتر — غير مدفوع"
ST_PPAID = "مفوتر — مدفوع جزئياً"
ST_PAID = "مفوتر — مدفوع بالكامل"
ST_RET = "مرتجع بالكامل"
ST_CANCEL_OPEN = "ملغي وعليه فاتورة قائمة"
ST_CANCEL = "ملغي"
ORDER_STATUSES = [ST_QUOTE, ST_WAIT, ST_DRAFT, ST_PART, ST_UNPAID, ST_PPAID, ST_PAID, ST_RET, ST_CANCEL_OPEN, ST_CANCEL]


def _inv_totals(invs):
    """Posted invoices and credit notes of one order: net invoiced, net paid, gross invoiced, any draft."""
    net = paid = gross = 0.0
    draft = False
    for v in invs:
        if v.get("move_type") not in ("out_invoice", "out_refund"):
            continue
        if v.get("state") == "draft":
            draft = True
            continue
        if v.get("state") != "posted":
            continue
        tot = v.get("amount_total_signed") or 0
        res = v.get("amount_residual_signed") or 0
        net += tot
        paid += tot - res
        if tot > 0:
            gross += tot
    return net, paid, gross, draft


def _pay_status(net, paid):
    if paid <= 0.005:
        return ST_UNPAID
    if net - paid > 0.5:
        return ST_PPAID
    return ST_PAID


def pull_orders(o, mp):
    """Every sale order with where it stands: quotation, confirmed waiting for an invoice, invoiced and how much
    of it is paid, returned or cancelled. Invoices made without an order are listed on their own."""
    out = []
    if not o.has_model("account.move"):
        return out, mp.watermark_value, True
    vf = o.pick("account.move", ["name", "move_type", "state", "invoice_date", "date", "partner_id", "invoice_user_id",
                                 "amount_total_signed", "amount_residual_signed", "payment_state", "invoice_origin"])
    invs = {}
    for rows in o.read_all("account.move", [("move_type", "in", ["out_invoice", "out_refund"])], vf):
        for r in rows:
            invs[r["id"]] = r
    linked = set()
    if o.has_model("sale.order"):
        f = o.pick("sale.order", ["name", "date_order", "partner_id", "user_id", "amount_total", "state", "invoice_ids"])
        for rows in o.read_all("sale.order", [], f):
            for r in rows:
                ids = r.get("invoice_ids") or []
                linked.update(ids)
                mine = [invs[i] for i in ids if i in invs]
                net, paid, gross, draft = _inv_totals(mine)
                st = r.get("state")
                total = r.get("amount_total") or 0
                if st in ("draft", "sent"):
                    status = ST_QUOTE
                elif st == "cancel":
                    status = ST_CANCEL_OPEN if abs(net) > 0.5 else ST_CANCEL
                elif gross and net <= 0.5:
                    status = ST_RET
                elif not gross:
                    status = ST_DRAFT if draft else ST_WAIT
                elif gross < total - 0.5:      # invoiced less than the order (a return is not "partly invoiced")
                    status = ST_PART
                else:
                    status = _pay_status(net, paid)
                names = [v.get("name") for v in mine if v.get("state") == "posted" and v.get("name")]
                out.append({"uid": f"so-{r['id']}", "date": (r.get("date_order") or "")[:10], "doc_no": r["name"],
                            "salesperson": m2o(r.get("user_id")), "status": status, "customer": m2o(r.get("partner_id")),
                            "invoices": "، ".join(names)[:300], "amount": total, "invoiced": net, "paid": paid,
                            "x_المتبقي على الزبون": round(net - paid, 3), "x_مرتجع": round(max(gross - net, 0), 3)})
    for i, v in invs.items():
        if i in linked or v.get("state") not in ("posted", "draft"):
            continue
        net, paid, gross, draft = _inv_totals([v])
        if v.get("state") == "draft":
            status = ST_DRAFT
        elif v.get("move_type") == "out_refund":
            status = ST_RET
        else:
            status = _pay_status(net, paid)
        out.append({"uid": f"inv-{i}", "date": v.get("invoice_date") or v.get("date"),
                    "doc_no": v.get("name") or f"مسودة {i}", "salesperson": m2o(v.get("invoice_user_id")),
                    "status": status, "customer": m2o(v.get("partner_id")), "invoices": "فاتورة بدون أمر بيع",
                    "amount": v.get("amount_total_signed") or 0, "invoiced": net, "paid": paid,
                    "x_المتبقي على الزبون": round(net - paid, 3), "x_مرتجع": 0})
    return out, _stamp(), True


PULLERS = {
    "sales": pull_sales, "purchases": pull_purchases, "stock": pull_stock, "balances": pull_balances,
    "cash": pull_cash, "expenses": pull_expenses, "production": pull_production, "orders": pull_orders,
}


def ensure_mappings(db, project):
    have = {m.dataset for m in project.mappings}
    for ds in PULLERS:
        if ds not in have:
            db.add(Mapping(project_id=project.id, dataset=ds, mode="builtin", sql=""))
    db.commit()
    db.refresh(project)


# what changes during the day and is read in daily reports is pulled every few minutes; the heavier snapshots
# (stock, balances, purchases...) are pulled at most every SLOW_MINUTES, plus on "refresh now" and every night
FAST = {"sales", "cash", "orders"}
SLOW_MINUTES = 30


def sync_project(db, project, full=False, everything=False):
    ensure_mappings(db, project)
    o = client_for(project)
    o.login()
    total = 0
    errors = []
    t0 = time.monotonic()
    for mp in project.mappings:
        if not mp.enabled or mp.dataset not in PULLERS:
            continue
        if not (full or everything) and mp.dataset not in FAST and mp.last_run and \
                (now() - mp.last_run).total_seconds() < SLOW_MINUTES * 60 and not mp.last_error:
            continue
        if full:
            mp.watermark_value = ""
        try:
            rows, wm, replace = PULLERS[mp.dataset](o, mp)
            n = upsert(db, project.id, mp.dataset, rows, replace=replace) if (rows or replace) else 0
            mp.watermark_value = wm or mp.watermark_value
            mp.last_rows, mp.last_run, mp.last_error = n, now(), ""
            total += n
            if n:
                log(db, project.id, mp.dataset, n, True, f"Odoo ({o.mode})")
        except Exception as e:  # keep going with other datasets
            db.rollback()
            mp.last_error = str(e)[:1000]
            mp.last_run = now()
            errors.append(f"{mp.dataset}: {e}")
        db.commit()
    project.last_sync_at = now()
    secs = time.monotonic() - t0
    if secs > 60:   # a slow pull is worth knowing about before it becomes a problem
        log(db, project.id, "", 0, True, f"Odoo: المزامنة أخذت {secs:.0f} ثانية")
    project.status = "connected" if not errors else "error"
    project.last_error = "\n".join(errors)[:2000]
    db.commit()
    return total, errors


# ------------------------------------------------------------------ reconciliation: Odoo's own totals
def _fault(ex):
    t = str(ex)
    lines = [l.strip() for l in re.split(r"\\n|\n", t) if l.strip()]
    return (lines[-1] if lines else t)[:300]


def recon(o, start, end):
    """Totals worked out in Odoo independently of the pullers above (from the ledger and the documents
    themselves), so Marsad can be checked against them. Returns [(section, key, value)]; a section Odoo
    refuses comes back as ("خطأ", section, message)."""
    s, e = str(start), str(end)
    out = []
    aml = "account.move.line"
    posted = [("parent_state", "=", "posted")]
    acc = _acc_types(o)

    def sales():
        res = []
        if o.has_model("account.move"):
            inv = ref = 0.0
            for rows in o.read_all("account.move", [("move_type", "in", ["out_invoice", "out_refund"]), ("state", "=", "posted"),
                                                    ("invoice_date", ">=", s), ("invoice_date", "<=", e)],
                                   o.pick("account.move", ["move_type", "amount_untaxed_signed"])):
                for r in rows:
                    v = r.get("amount_untaxed_signed") or 0
                    if r.get("move_type") == "out_refund":
                        ref += v
                    else:
                        inv += v
            res += [("المبيعات", "فواتير مبيعات مرحّلة", inv), ("المبيعات", "إشعارات دائنة (مرتجعات)", ref)]
        if acc:
            inc = sum(-(r.get("balance") or 0) for rows in o.read_all(
                aml, posted + [("account_id.account_type", "=", "income"), ("date", ">=", s), ("date", "<=", e)],
                ["balance"]) for r in rows)
            res.append(("المبيعات", "إيرادات المبيعات في دفتر الأستاذ (للمعلومة)", inc))
        return res

    def pos():
        if not o.has_model("pos.order"):
            return [("المبيعات", "نقطة بيع غير مفوترة", 0.0)]
        v = sum(r.get("amount_total") or 0 for rows in o.read_all(
            "pos.order", [("state", "in", ["paid", "done"]), ("date_order", ">=", s + " 00:00:00"),
                          ("date_order", "<=", e + " 23:59:59")], ["amount_total"]) for r in rows)
        return [("المبيعات", "نقطة بيع غير مفوترة", v)]

    def balances():
        bal = defaultdict(float)
        for rows in o.read_all(aml, posted + [("account_id.account_type", "in", ["asset_receivable", "liability_payable"]),
                                              ("date", "<=", e)], ["partner_id", "balance"]):
            for r in rows:
                bal[m2o(r.get("partner_id")) or "بدون شريك"] += r.get("balance") or 0
        return [("الأرصدة", p, v) for p, v in bal.items() if abs(v) > 0.005]

    def cash():
        accs = {a["id"]: a["name"] for a in o.kw("account.account", "search_read", domain=[("account_type", "=", "asset_cash")],
                                                  fields=["name"])}
        for j in o.kw("account.journal", "search_read", domain=[("type", "in", ["bank", "cash"])],
                      fields=["name", "default_account_id"]):
            aid = m2o_id(j.get("default_account_id"))
            if aid in accs:
                accs[aid] = j["name"]
        cb = defaultdict(float)
        if accs:
            for rows in o.read_all(aml, posted + [("account_id", "in", list(accs)), ("date", "<=", e)], ["account_id", "balance"]):
                for r in rows:
                    cb[accs.get(m2o_id(r.get("account_id")), "?")] += r.get("balance") or 0
        res = [("الخزائن والمصارف", k, v) for k, v in cb.items()]
        # what came in and went out of each box during the period, line by line from the ledger
        io_ = defaultdict(lambda: [0.0, 0.0])
        if accs:
            for rows in o.read_all(aml, posted + [("account_id", "in", list(accs)), ("date", ">=", s), ("date", "<=", e)],
                                   ["account_id", "debit", "credit"]):
                for r in rows:
                    k = accs.get(m2o_id(r.get("account_id")), "?")
                    io_[k][0] += r.get("debit") or 0
                    io_[k][1] += r.get("credit") or 0
        for k, (i, x) in io_.items():
            res += [("حركة الخزائن في الفترة", f"{k} — داخل", i), ("حركة الخزائن في الفترة", f"{k} — خارج", x)]
        return res

    def expenses():
        ex = defaultdict(float)
        for rows in o.read_all(aml, posted + [("account_id.account_type", "in", ["expense", "expense_depreciation"]),
                                              ("date", ">=", s), ("date", "<=", e)], ["account_id", "balance"]):
            for r in rows:
                ex[m2o(r.get("account_id"))] += r.get("balance") or 0
        return [("المصاريف", k, v) for k, v in ex.items() if abs(v) > 0.005]

    def stock():
        sq = defaultdict(lambda: [0.0, 0.0])
        for rows in o.read_all("stock.quant", [("location_id.usage", "=", "internal")],
                               o.pick("stock.quant", ["warehouse_id", "location_id", "quantity", "value"])):
            for r in rows:
                k = m2o(r.get("warehouse_id")) or m2o(r.get("location_id"))
                sq[k][0] += r.get("quantity") or 0
                sq[k][1] += r.get("value") or 0
        res = []
        for k, (q, v) in sq.items():
            res += [("المخزون (كمية)", k, q), ("المخزون (قيمة)", k, v)]
        return res

    def orders():
        so = defaultdict(lambda: [0, 0.0])
        for rows in o.read_all("sale.order", [("date_order", ">=", s + " 00:00:00"), ("date_order", "<=", e + " 23:59:59")],
                               ["state", "amount_total"]):
            for r in rows:
                v = r.get("amount_total") or 0
                so["الكل"][0] += 1; so["الكل"][1] += v
                if r.get("state") == "cancel":
                    so["ملغي"][0] += 1; so["ملغي"][1] += v
                if r.get("state") in ("draft", "sent"):
                    so["عرض سعر"][0] += 1; so["عرض سعر"][1] += v
        res = []
        for k, (n, v) in so.items():
            res += [("أوامر البيع", f"{k} — العدد", n), ("أوامر البيع", f"{k} — القيمة", v)]
        return res

    def purchases():
        f = o.pick("purchase.order", ["amount_total", "date_approve", "date_order"])
        v = sum(r.get("amount_total") or 0 for rows in o.read_all("purchase.order", [("state", "in", ["purchase", "done"])], f)
                for r in rows if s <= str(r.get("date_approve") or r.get("date_order") or "")[:10] <= e)
        return [("المشتريات", "أوامر شراء مؤكدة", v)]

    parts = [("المبيعات", sales), ("نقطة البيع", pos)]
    if acc:
        parts += [("الأرصدة", balances), ("الخزائن والمصارف", cash), ("المصاريف", expenses)]
    if o.has_model("stock.quant"):
        parts.append(("المخزون", stock))
    if o.has_model("sale.order"):
        parts.append(("أوامر البيع", orders))
    if o.has_model("purchase.order"):
        parts.append(("المشتريات", purchases))
    for name, fn in parts:
        try:
            out += fn()
        except Exception as ex:
            out.append(("خطأ", name, _fault(ex)))
    return out
