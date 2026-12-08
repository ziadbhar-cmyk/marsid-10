"""Daily summary to Telegram (free). Uses only the standard library."""
import json
import urllib.parse
import urllib.request

from .db import Project, get_setting
from .metrics import project_kpis, today


def fmt(n):
    return f"{n:,.0f}"


def _group_block(db, grp):
    """Summary for one company group, using the same figures as the home page."""
    from . import main as M
    from . import reports as R
    sc = M._scope(db, grp["id"], "", "", "month")
    if not sc:
        return []
    d = R.dashboard(sc)
    L = [f"🏢 {grp.get('name', '')}"]
    L.append(f"  مبيعات اليوم: {fmt(d['today'])} ({d['today_n']} فاتورة)"
             + (f" · {d['vs_week']:+.0%} عن نفس اليوم الأسبوع اللي فات" if d.get("vs_week") is not None else ""))
    L.append(f"  من بداية الشهر: {fmt(d['mtd'])} · ربح {fmt(d['mtd_profit'])}"
             + (f" · {d['vs_pm']:+.0%} عن الشهر اللي فات" if d.get("vs_pm") is not None else ""))
    if d["cash_in"] or d["cash_out"]:
        L.append(f"  الخزينة اليوم: مقبوض {fmt(d['cash_in'])} / مدفوع {fmt(d['cash_out'])} · الرصيد {fmt(d['cash'])}")
    L.append(f"  ديون الزبائن: {fmt(d['rec'])} · المستحق للموردين: {fmt(d['sup'])}")
    L.append(f"  قيمة المخزون بالتكلفة: {fmt(d['stock'])}")
    for inv in d.get("invoices", [])[:3]:
        L.append(f"  📦 فاتورة {inv['doc']} ({inv['party']}): تباع منها {inv['sold']:.0%}"
                 + (f" · {inv['dead']} صنف ما تحركش" if inv.get("dead") else ""))
    al = [a for a in d.get("alerts", []) if a[0] in ("high", "mid")]
    if al:
        L.append("  ⚠️ يحتاج انتباهك:")
        for a in al[:5]:
            L.append(f"   • {a[1]}: {a[2]}")
    L.append("")
    return L


def build_summary(db):
    from . import reports as R
    t = today()
    lines = [f"📊 ملخص يوم {t.strftime('%d/%m/%Y')} — مرصد الأعمال", ""]
    groups = R.load_groups(db)
    if groups:
        for grp in groups:
            try:
                lines += _group_block(db, grp)
            except Exception as e:  # one broken group should not stop the message
                lines += [f"🏢 {grp.get('name', '')}: تعذر حساب الملخص ({e})", ""]
        stale = [p.name for p in db.query(Project).order_by(Project.id).all() if p.last_sync_at is None]
        if stale:
            lines.append("⚠️ ما تمتش مزامنة: " + "، ".join(stale))
        return "\n".join(lines).strip()
    tot = 0
    for p in db.query(Project).order_by(Project.id).all():
        k = project_kpis(db, p.id, t)
        tot += k["sales_today"]
        lines.append(f"🏪 {p.name}")
        lines.append(f"  مبيعات اليوم: {fmt(k['sales_today'])} {p.currency} ({k['invoices_today']} فاتورة)")
        lines.append(f"  منذ بداية الشهر: {fmt(k['sales_mtd'])}")
        if k["receivables"]:
            lines.append(f"  ديون العملاء: {fmt(k['receivables'])}")
        lines.append("")
    lines.append(f"الإجمالي اليوم لكل الأنشطة: {fmt(tot)}")
    return "\n".join(lines)


def send_telegram(db, text):
    token = get_setting(db, "telegram_token")
    chat = get_setting(db, "telegram_chat")
    if not token or not chat:
        return False, "لم يتم ضبط بيانات تيليجرام في الإعدادات"
    data = urllib.parse.urlencode({"chat_id": chat, "text": text[:4000]}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=20) as r:
            res = json.loads(r.read().decode())
        return bool(res.get("ok")), "تم الإرسال" if res.get("ok") else str(res)
    except Exception as e:
        return False, str(e)
