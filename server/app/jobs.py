import threading
import traceback
from datetime import datetime
from zoneinfo import ZoneInfo

from .config import TIMEZONE
from .connectors import odoo
from .db import Project, SessionLocal, get_setting, log, set_setting
from .notify import build_summary, send_telegram

_locks = {}
_global = threading.Lock()


def _lock(pid):
    with _global:
        return _locks.setdefault(pid, threading.Lock())


def sync_one(pid, full=False, everything=False):
    lk = _lock(pid)
    if not lk.acquire(blocking=False):
        return "running"
    db = SessionLocal()
    try:
        p = db.get(Project, pid)
        if not p or p.connector != "odoo":
            return "skip"
        total, errors = odoo.sync_project(db, p, full=full, everything=everything)
        return f"ok {total}" + (f" errors {len(errors)}" if errors else "")
    except Exception as e:
        try:
            p = db.get(Project, pid)
            p.status, p.last_error = "error", str(e)[:2000]
            db.commit()
            log(db, pid, "", 0, False, str(e))
        except Exception:
            traceback.print_exc()
        return f"error {e}"
    finally:
        db.close()
        lk.release()


def sync_one_wait(pid, timeout=90):
    """Sync now and wait for it; if a sync is already running, wait for that one to finish instead."""
    r = sync_one(pid, everything=True)
    if r != "running":
        return r
    lk = _lock(pid)
    if lk.acquire(timeout=timeout):
        lk.release()
        return "ok (waited)"
    return "running"


def sync_one_bg(pid, full=False):
    threading.Thread(target=sync_one, args=(pid, full), daemon=True).start()


def sync_all_pull():
    db = SessionLocal()
    try:
        ids = [p.id for p in db.query(Project).filter(Project.connector == "odoo").all()]
    finally:
        db.close()
    return {pid: sync_one(pid) for pid in ids}


def daily_report_if_due():
    """Called every few minutes; sends the Telegram summary once a day at the set hour."""
    db = SessionLocal()
    try:
        hour = int(get_setting(db, "report_hour", "23") or 23)
        now = datetime.now(ZoneInfo(TIMEZONE))
        key = now.date().isoformat()
        if now.hour >= hour and get_setting(db, "last_report_day") != key:
            try:
                extra = _recon_daily(db)
            except Exception as e:
                extra = [f"🔎 المطابقة ما كملتش: {e}"]
            msg = build_summary(db) + ("\n\n" + "\n".join(extra) if extra else "\n\n🔎 المطابقة مع أبو غريس: كل الحسابات مطابقة.")
            try:
                od = _odoo_daily(db)
            except Exception as e:
                od = [f"🔎 مطابقة أودو ما كملتش: {e}"]
            if od:
                msg += "\n\n" + "\n".join(od)
            ok, _ = send_telegram(db, msg)
            if ok:
                set_setting(db, "last_report_day", key)
    finally:
        db.close()


def _recon_daily(db):
    """Once a day: snapshot every company's balances vs movements and compare with yesterday.
    Returns message lines for accounts where the source system moved by a different amount than Marsad received."""
    import json
    from . import main as M
    from . import reports as R
    lines = []
    for grp in R.load_groups(db) or []:
        sc = M._scope(db, grp["id"], "", "", "month", f={})
        if not sc:
            continue
        cur = R.recon_data(sc)
        key = f"recon:{grp['id']}"
        try:
            prev = json.loads(get_setting(db, key, "") or "{}")
        except Exception:
            prev = {}
        gaps = R.recon_compare(prev.get("data", {}), cur) if prev.get("data") else []
        set_setting(db, key, json.dumps({"date": datetime.now(ZoneInfo(TIMEZONE)).date().isoformat(), "data": cur, "gaps": gaps},
                                        ensure_ascii=False))
        if gaps:
            lines.append(f"🔎 مطابقة {grp.get('name', '')}: {len(gaps)} حساب فيه فرق مع أبو غريس")
            for g in gaps[:5]:
                lines.append(f"   • {g['party']}: تغير في أبو غريس {g['d_bal']:,.0f} والمرصد {g['d_mov']:,.0f} (فرق {g['gap']:,.0f})")
    return lines


def _odoo_daily(db):
    """Once a day, for every Odoo unit: pull fresh, check every Marsad figure of the month against Odoo's own
    totals, and list mistakes in how things were recorded. Returns Telegram lines."""
    from . import main as M
    from .connectors import odoo as OD, odoo_quality as OQ
    from .metrics import today
    lines = []
    t = today()
    for p in db.query(Project).filter(Project.connector == "odoo").all():
        sync_one(p.id, full=True)      # once a day: everything, from scratch
        db.expire_all()
        rows, bad, err, errors = M.odoo_recon_rows(db, p, t.replace(day=1), t)
        if err:
            lines.append(f"🔎 {p.name}: {err}")
        elif bad:
            lines.append(f"🔎 {p.name}: {bad} رقم في المرصد مش مطابق لأودو هذا الشهر")
            for r in [r for r in rows if not r["ok"]][:5]:
                lines.append(f"   • {r['sec']} / {r['key']}: أودو {r['odoo'] or 0:,.3f} · المرصد {r['marsad'] or 0:,.3f}")
        else:
            lines.append(f"🔎 {p.name}: كل أرقام الشهر مطابقة لأودو ({len(rows)} رقم) ✅")
        try:
            oc = OD.client_for(p)
            oc.login()
            lines += OQ.summary_lines(p.name, OQ.checks(oc, t, days=1))
        except Exception as e:
            lines.append(f"🧾 {p.name}: ما قدرتش نفحص التسجيل ({OD._fault(e)})")
    return lines


def sync_health():
    """Every 10 minutes: warn once when a unit stops syncing, and once again when it comes back.
    Silent at night (laptops are expected to sleep); the daily summary still lists anything stopped."""
    from datetime import timedelta
    db = SessionLocal()
    try:
        now_l = datetime.now(ZoneInfo(TIMEZONE))
        quiet = not (8 <= now_l.hour < 23)
        hours = float(get_setting(db, "stale_hours", "2") or 2)
        for p in db.query(Project).filter(Project.connector.in_(["agent", "odoo"])).all():
            seen = p.agent_last_seen if p.connector == "agent" else p.last_sync_at
            down = (seen is None) or (datetime.utcnow() - seen > timedelta(hours=hours))
            key = f"alert:{p.id}"
            was = get_setting(db, key, "")
            if down and was != "down" and not quiet:
                last = "ما تمتش أي مزامنة" if seen is None else \
                    "آخر اتصال من " + str(int((datetime.utcnow() - seen).total_seconds() // 3600)) + " ساعة"
                ok, _ = send_telegram(db, f"⚠️ الربط متوقف: {p.name}\n{last}. تأكد إن الجهاز شغال ومتصل بالانترنت وما دخلش في وضع السكون.")
                if ok:
                    set_setting(db, key, "down")
            elif not down and was == "down":
                send_telegram(db, f"✅ رجع الربط: {p.name} — المزامنة شغالة.")
                set_setting(db, key, "")
    finally:
        db.close()


def tick():
    res = sync_all_pull()
    daily_report_if_due()
    return res
