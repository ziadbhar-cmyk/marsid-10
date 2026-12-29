import csv
from collections import defaultdict
import io
import contextvars
import json
import os
import re
import secrets
import time
import uuid
import zipfile
from urllib.parse import quote
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import (HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse,
                               Response, StreamingResponse)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import case, func, or_, select
from starlette.middleware.sessions import SessionMiddleware

from . import config as C
from .connectors import odoo
from .datasets import ACTIVITIES, CONNECTORS, DATASETS, DB_ENGINES, SQL_TEMPLATES
from .db import (AgentTask, Fact, Mapping, Project, SessionLocal, SyncLog, get_setting, init_db,
                 log, now, set_setting)
from .excel_import import build_rows, guess_mapping, read_table
from .ingest import upsert
from .jobs import _recon_daily, daily_report_if_due, sync_health, sync_one_bg, sync_one_wait, tick
from .metrics import project_dashboard, overview, today
from .notify import build_summary, send_telegram
from . import reports as R
from . import map_templates as MT
from . import ingest as ING
from . import cache as CACHE
from .report_export import col_widths, density, fmt as rfmt, svg_chart, to_pdf, to_xlsx

app = FastAPI(title=C.APP_NAME, docs_url=None, redoc_url=None)
from starlette.middleware.gzip import GZipMiddleware
app.add_middleware(GZipMiddleware, minimum_size=800, compresslevel=5)
# ------------------------------------------------------------------ users who may only look (reviewers)
import hashlib
ACL = contextvars.ContextVar("acl", default=None)   # None: the owner; a list: the scopes a reviewer may see
VIEWER_PATHS = ("/reports/view", "/reports/print", "/reports/export", "/reports/doc", "/reports/statement",
                "/reports/item", "/reports/voucher", "/reports/options.json", "/reports/columns.json", "/reports/odoo",
                "/scope", "/search", "/logout")
OPEN_PATHS = ("/static", "/manifest.webmanifest", "/sw.js", "/login", "/health", "/api/", "/cron/")


def pw_hash(pw, salt=None):
    salt = salt or secrets.token_hex(8)
    return salt + "$" + hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200_000).hex()


def pw_ok(pw, h):
    try:
        salt = h.split("$", 1)[0]
    except Exception:
        return False
    return secrets.compare_digest(pw_hash(pw, salt), h)


def load_users(db):
    try:
        return json.loads(get_setting(db, "users", "[]") or "[]")
    except ValueError:
        return []


def save_users(db, users):
    set_setting(db, "users", json.dumps(users, ensure_ascii=False))


async def _access(request, call_next):
    path = request.url.path
    if path.startswith(OPEN_PATHS) or request.session.get("role") != "viewer":
        tok = ACL.set(None)
        try:
            return await call_next(request)
        finally:
            ACL.reset(tok)
    # a reviewer: read their permissions afresh, so a change by the owner takes effect at once
    db = SessionLocal()
    try:
        me = next((x for x in load_users(db) if x.get("username") == request.session.get("user")), None)
    finally:
        db.close()
    allow = list((me or {}).get("allow") or [])
    if not me or not me.get("active", True) or not allow:
        request.session.clear()
        return RedirectResponse("/login", status_code=303)
    if not (path in ("/", "/reports") or path.startswith(VIEWER_PATHS)):
        return RedirectResponse("/", status_code=303)
    g = request.query_params.get("g")
    if g and g not in allow:
        from urllib.parse import urlencode
        q = [(k, (allow[0] if k == "g" else v)) for k, v in request.query_params.multi_items()]
        return RedirectResponse(path + "?" + urlencode(q), status_code=303)
    tok = ACL.set(allow)
    try:
        return await call_next(request)
    finally:
        ACL.reset(tok)


from starlette.middleware.base import BaseHTTPMiddleware
app.add_middleware(BaseHTTPMiddleware, dispatch=_access)
app.add_middleware(SessionMiddleware, secret_key=C.SECRET_KEY, max_age=60 * 60 * 24 * 30,
                   https_only=False, same_site="lax")
app.mount("/static", StaticFiles(directory=C.BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=C.BASE_DIR / "templates")


@app.middleware("http")
async def _report_filters(request, call_next):
    qp = request.query_params
    tok = FILTERS.set({k: qp.get(k, "").strip() for k in FKEYS if qp.get(k, "").strip()})
    try:
        resp = await call_next(request)
        if request.url.path.startswith("/static/"):
            # fonts, icons and libraries never change between deploys of the same file name; the stylesheet carries ?v=
            resp.headers["Cache-Control"] = "public, max-age=604800" + (", immutable" if "/vendor/" in request.url.path or request.url.query else "")
        return resp
    finally:
        FILTERS.reset(tok)

AGENT_DIR = Path(os.getenv("AGENT_DIR", C.BASE_DIR.parent.parent / "agent"))
PALETTE = ["#0F6E56", "#534AB7", "#993C1D", "#185FA5", "#993556", "#854F0B", "#3B6D11", "#5F5E5A"]


# ------------------------------------------------------------------ helpers

def money(v, digits=0):
    if v is None:
        return "—"
    try:
        if digits == 0:
            from .report_export import money_text
            return money_text(v)
        return f"{float(v):,.{digits}f}"
    except Exception:
        return str(v)


def local(dt):
    if not dt:
        return "—"
    return dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo(C.TIMEZONE)).strftime("%Y-%m-%d %H:%M")


def ago(dt):
    if not dt:
        return "لم يتم بعد"
    s = (datetime.utcnow() - dt).total_seconds()
    if s < 90:
        return "الآن"
    if s < 3600:
        return f"قبل {int(s // 60)} دقيقة"
    if s < 86400:
        return f"قبل {int(s // 3600)} ساعة"
    return f"قبل {int(s // 86400)} يوم"


templates.env.filters.update(money=money, local=local, ago=ago)
templates.env.globals.update(DS_ORDER={k: list(v["fields"]) for k, v in DATASETS.items()}, APP_NAME=C.APP_NAME, DATASETS=DATASETS, ACTIVITIES=ACTIVITIES,
                             CONNECTORS=CONNECTORS, DB_ENGINES=DB_ENGINES)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class LoginRequired(Exception):
    pass


@app.exception_handler(LoginRequired)
async def _login_redirect(request, exc):
    return RedirectResponse(f"/login?next={request.url.path}", status_code=303)


LAST_UI = {"t": 0.0}


def user(request: Request):
    if not request.session.get("user"):
        raise LoginRequired()
    LAST_UI["t"] = time.time()
    return request.session["user"]


def allowed_pids(db, allow=None):
    """The units a reviewer may see (None: all)."""
    allow = ACL.get() if allow is None else allow
    if allow is None:
        return None
    pids = set()
    for a in allow:
        if a.startswith("p") and a[1:].isdigit():
            pids.add(int(a[1:]))
        else:
            grp = R.get_group(db, a)
            pids.update(int(x) for x in (grp or {}).get("projects", []))
    return pids


def _nav_scope(request, db):
    """The company the person is looking at: chosen in the side menu, remembered in a cookie."""
    groups = R.load_groups(db)
    allow = ACL.get()
    if allow is not None:
        groups = [x for x in groups if x["id"] in allow]
    g = request.query_params.get("g") or request.cookies.get("scope") or ""
    if allow is not None and g not in allow:
        g = allow[0]
    names = {x["id"]: x.get("name", "") for x in groups}
    if g.startswith("p") and g[1:].isdigit():
        p = db.get(Project, int(g[1:]))
        if p:
            return g, p.name, groups
    if g in names:
        return g, names[g], groups
    if groups:
        return groups[0]["id"], groups[0].get("name", ""), groups
    p = db.query(Project).order_by(Project.id).first()
    return (f"p{p.id}", p.name, groups) if p else ("", "", groups)


def render(request, name, **ctx):
    db = ctx.pop("_db", None)
    allow = ACL.get()
    ctx["is_admin"] = allow is None
    if db is not None and "nav_projects" not in ctx:
        ctx["nav_projects"] = db.query(Project).order_by(Project.id).all()
    if db is not None and allow is not None:
        ctx["nav_projects"] = [x for x in ctx["nav_projects"] if f"p{x.id}" in allow]
    if db is not None:
        ctx["cur_g"], ctx["cur_g_name"], ctx["nav_groups"] = _nav_scope(request, db)
        # the page's own scope wins, so the menu always matches what is on screen
        sc = ctx.get("sc")
        gid = None
        if sc is not None and getattr(sc, "group", None) and sc.group.get("id"):
            gid, gname = sc.group["id"], sc.group.get("name", "")
        elif ctx.get("p") is not None and getattr(ctx["p"], "id", None) and request.url.path.startswith("/projects/"):
            gid, gname = f"p{ctx['p'].id}", ctx["p"].name
        if gid:
            ctx["cur_g"], ctx["cur_g_name"] = gid, gname or ctx["cur_g_name"]
    sec = R.section_of(request.url.path, request.query_params)
    ctx.setdefault("cur_sec", sec)
    ctx.setdefault("sec_title", R.SECTIONS[sec]["title"] if sec else "")
    ctx["sec_menu"] = R.section_menu(sec) if sec else []
    ctx["SECTIONS"] = R.SECTIONS
    ctx["SECTION_COLOR"] = R.SECTION_COLOR
    resp = templates.TemplateResponse(request, name, ctx)
    if ctx.get("cur_g") and request.cookies.get("scope") != ctx["cur_g"]:
        resp.set_cookie("scope", ctx["cur_g"], max_age=3600 * 24 * 365, httponly=True, samesite="lax")
    return resp


def project_or_404(db, pid):
    p = db.get(Project, pid)
    if not p:
        raise HTTPException(404, "المشروع غير موجود")
    return p


def server_url(request):
    return (C.PUBLIC_URL or str(request.base_url)).rstrip("/")


def agent_online(p):
    return bool(p.agent_last_seen and (datetime.utcnow() - p.agent_last_seen) < timedelta(minutes=12))


templates.env.globals.update(agent_online=agent_online)


def rkey(key):
    if key in R.REPORTS:
        return key
    for pre, k in (("purchases_", "purchases_period"), ("internal_", "internal_period"), ("cash_", "cash_period"), ("income_", "income"),
                   ("cashflow_", "cashflow"), ("expenses_", "expenses")):
        if key.startswith(pre):
            return k
    return key


templates.env.globals.update(fmt_money=lambda v: rfmt(v, "money"))
templates.env.globals.update(
    DOC_LABELS={"رقم الفاتورة", "الفاتورة", "رقم الإيصال", "المستند"},
    PARTY_LABELS={"المورد", "المورد / الطرف", "الطرف", "الزبون", "الدائن", "الموظف", "على حساب", "العميل"},
    NO_PARTY={"مصاريف بدون طرف (مدفوعة مباشرة)", "مدفوعة مباشرة", "غير محدد", "المجموع"})
def _odoo_unit(sc):
    """Does this report's company come from Odoo (so a document can be opened there)?"""
    try:
        return bool(sc.db.query(Project.id).filter(Project.id.in_(sc.pids), Project.connector == "odoo").first())
    except Exception:
        return False


templates.env.globals.update(odoo_unit=_odoo_unit)
templates.env.globals.update(fmt=rfmt, svg=svg_chart, rkey=rkey, GRANS=R.GRANS, MODULES=R.MODULES, col_widths=col_widths, density=density,
                             FULL_ORDER=R.FULL_ORDER)


@app.on_event("startup")
def _startup():
    init_db()
    if C.ENABLE_SCHEDULER:
        from apscheduler.schedulers.background import BackgroundScheduler
        sch = BackgroundScheduler(timezone=C.TIMEZONE)
        sch.add_job(tick, "interval", minutes=min(C.SYNC_MINUTES, C.ODOO_SYNC_MINUTES), id="tick", max_instances=1, coalesce=True)
        sch.add_job(daily_report_if_due, "interval", minutes=10, id="report", max_instances=1)
        sch.add_job(sync_health, "interval", minutes=10, id="health", max_instances=1)
        sch.add_job(warm_pages, "interval", minutes=1, id="warm", max_instances=1, coalesce=True)
        sch.start()


# ------------------------------------------------------------------ auth

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    return render(request, "login.html", next=next, error="")


def _env_fp():
    return hashlib.sha256(("marsad:" + C.ADMIN_PASSWORD).encode()).hexdigest()


def _safe_eq(a, b):
    """Constant-time equality check that works safely for any Unicode/Arabic string."""
    return secrets.compare_digest(str(a or "").encode("utf-8"), str(b or "").encode("utf-8"))


_LOGIN_FAILS = {}  # ip -> [failure timestamps]
_LOGIN_WINDOW = 600   # 10 minutes
_LOGIN_MAX_FAILS = 5
_LOGIN_LOCK = 120     # 2 minutes lockout


def _client_ip(request: Request):
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()[:64]
    return (request.client.host if request.client else "")[:64]


def _login_wait_seconds(ip):
    ts = time.time()
    recent = [t for t in _LOGIN_FAILS.get(ip, []) if ts - t < _LOGIN_WINDOW]
    _LOGIN_FAILS[ip] = recent
    if len(recent) >= _LOGIN_MAX_FAILS:
        rem = int(_LOGIN_LOCK - (ts - recent[-1]))
        if rem > 0:
            return rem
    return 0


def _audit(db, action, user_name="", detail="", ip=""):
    """Append a lightweight event to the persistent audit log (capped at 250 entries)."""
    try:
        tz = ZoneInfo(C.TIMEZONE)
        at = datetime.now(tz).strftime("%Y-%m-%d %H:%M")
        raw = get_setting(db, "audit_log", "[]") or "[]"
        entries = json.loads(raw)
        if not isinstance(entries, list):
            entries = []
        entries.insert(0, {"at": at, "user": str(user_name or "—")[:80], "action": str(action)[:80],
                           "detail": str(detail or "")[:240], "ip": str(ip or "")[:64]})
        set_setting(db, "audit_log", json.dumps(entries[:250], ensure_ascii=False))
    except Exception:
        pass


def load_audit(db, limit=100):
    try:
        entries = json.loads(get_setting(db, "audit_log", "[]") or "[]")
        return entries[:limit] if isinstance(entries, list) else []
    except Exception:
        return []


def owner_pw_ok(db, password):
    """The owner's password: the one set from the users page (kept hashed), else the server's setting."""
    h = get_setting(db, "owner_pw", "") or ""
    # changing ADMIN_PASSWORD on the server resets it: the saved one only counts while the server's is unchanged
    if h and get_setting(db, "owner_pw_env", "") == _env_fp():
        return pw_ok(password, h)
    return _safe_eq(password, C.ADMIN_PASSWORD)


@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/")):
    ip = _client_ip(request)
    wait = _login_wait_seconds(ip)
    if wait > 0:
        return render(request, "login.html", next=next,
                      error=f"تم إيقاف المحاولات مؤقتاً لكثرة المحاولات الخاطئة. انتظر {wait} ثانية وحاول مجدداً.")
    uname = username.strip()
    db0 = SessionLocal()
    try:
        owner_ok = _safe_eq(uname, C.ADMIN_USER) and owner_pw_ok(db0, password)
        if owner_ok:
            _LOGIN_FAILS.pop(ip, None)
            _audit(db0, "دخول مدير", uname, "تسجيل دخول ناجح", ip)
            request.session.clear()
            request.session["user"] = uname
            request.session["role"] = "owner"
            return RedirectResponse(next if next.startswith("/") else "/", status_code=303)
        me = [x for x in load_users(db0) if x.get("username") == uname and x.get("active", True)]
        me = me[0] if me else None
        if me and pw_ok(password, me.get("pw", "")):
            _LOGIN_FAILS.pop(ip, None)
            _audit(db0, "دخول مستخدم", me["username"], "تسجيل دخول مراجع", ip)
            request.session.clear()
            request.session["user"] = me["username"]
            request.session["role"] = "viewer"
            return RedirectResponse("/", status_code=303)
        _LOGIN_FAILS.setdefault(ip, []).append(time.time())
        if len(_LOGIN_FAILS[ip]) >= _LOGIN_MAX_FAILS:
            _audit(db0, "محاولات دخول خاطئة", uname, f"قفل مؤقت ({_LOGIN_MAX_FAILS} محاولات)", ip)
    finally:
        db0.close()
    return render(request, "login.html", next=next, error="اسم المستخدم أو كلمة المرور غير صحيحة (تأكد من عدم وجود مسافات زائدة)")


@app.get("/settings/users", response_class=HTMLResponse)
def users_page(request: Request, msg: str = "", db=Depends(get_db), u=Depends(user)):
    choices = [(x["id"], x.get("name", "")) for x in R.load_groups(db)] + \
              [(f"p{x.id}", x.name) for x in db.query(Project).order_by(Project.id).all()]
    # the login just created or changed, shown once so the owner can send it (the password is never stored in clear)
    share = request.session.pop("share", None)
    if share:
        site = str(request.base_url).rstrip("/")
        share["url"] = site + "/login"
        share["text"] = (f"السلام عليكم {share['name']}،\nتم فتح حساب لك في مرصد الأعمال للمراجعة"
                         + (f" ({share['what']})" if share.get("what") else "") + ".\n\n"
                         f"الرابط: {share['url']}\nاسم الدخول: {share['username']}\nكلمة السر: {share['password']}\n\n"
                         "يُفضّل تغيير كلمة السر بعد أول دخول عن طريق المدير، ولا ترسلها لأحد.")
    return render(request, "users.html", _db=db, users=load_users(db), choices=choices, names=dict(choices), msg=msg, share=share,
                  admin_user=C.ADMIN_USER)


def _scope_names(db, allow):
    names = {x["id"]: x.get("name", "") for x in R.load_groups(db)}
    names.update({f"p{x.id}": x.name for x in db.query(Project).all()})
    return [names.get(a, a) for a in allow]


@app.post("/settings/users")
async def users_save(request: Request, db=Depends(get_db), u=Depends(user)):
    form = await request.form()
    act = form.get("act", "")
    users = load_users(db)
    name = (form.get("username") or "").strip()
    me = next((x for x in users if x["username"] == name), None)
    msg = ""
    if act == "add":
        pw = form.get("password") or ""
        allow = form.getlist("allow")
        if not name or len(pw) < 6:
            msg = "اكتب اسم مستخدم وكلمة سر لا تقل عن 6 أحرف."
        elif me or name == C.ADMIN_USER:
            msg = "اسم المستخدم هذا مستعمل."
        elif not allow:
            msg = "اختار شركة وحدة على الأقل."
        else:
            users.append({"username": name, "name": (form.get("name") or name).strip(), "pw": pw_hash(pw),
                          "allow": allow, "active": True, "created": str(date.today())})
            msg = f"تمت إضافة {name}."
            request.session["share"] = {"name": (form.get("name") or name).strip(), "username": name, "password": pw,
                                        "what": "، ".join(_scope_names(db, allow))}
    elif me and act == "allow":
        allow = form.getlist("allow")
        if allow:
            me["allow"] = allow; msg = f"تم تحديث صلاحيات {name}."
        else:
            msg = "اختار شركة وحدة على الأقل."
    elif me and act == "password":
        pw = form.get("password") or ""
        if len(pw) < 6:
            msg = "كلمة السر لا تقل عن 6 أحرف."
        else:
            me["pw"] = pw_hash(pw); msg = f"تم تغيير كلمة سر {name}."
            request.session["share"] = {"name": me.get("name", name), "username": name, "password": pw,
                                        "what": "، ".join(_scope_names(db, me.get("allow", [])))}
    elif act == "owner_password":
        old, pw, pw2 = form.get("old") or "", form.get("password") or "", form.get("password2") or ""
        if request.session.get("role") != "owner":
            msg = "تغيير كلمة سر المدير للمدير بس."
        elif not owner_pw_ok(db, old):
            msg = "كلمة السر الحالية غلط."
        elif len(pw) < 8:
            msg = "كلمة السر الجديدة لازم 8 أحرف على الأقل."
        elif pw != pw2:
            msg = "كلمتين السر الجديدة مش متطابقات."
        else:
            set_setting(db, "owner_pw", pw_hash(pw))
            set_setting(db, "owner_pw_env", _env_fp())
            msg = "تم تغيير كلمة سرك. استعملها من الدخول الجاي."
    elif me and act == "toggle":
        me["active"] = not me.get("active", True)
        msg = f"{name}: " + ("مفعّل" if me["active"] else "موقوف")
    elif me and act == "delete":
        users = [x for x in users if x["username"] != name]; msg = f"تم حذف {name}."
    save_users(db, users)
    if msg and act in ("add", "password", "owner_password", "toggle", "delete"):
        _audit(db, "إدارة مستخدمين", request.session.get("user", ""), f"{act}: {name or 'owner'} — {msg}", _client_ip(request))
    from urllib.parse import quote as _q
    return RedirectResponse("/settings/users?msg=" + _q(msg), status_code=303)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


APP_BUILD = "2026-12-13.1"


@app.get("/health")
def health():
    return {"ok": True, "build": APP_BUILD}


# ------------------------------------------------------------------ install as an app (PWA)

@app.get("/manifest.webmanifest", include_in_schema=False)
def pwa_manifest():
    from fastapi.responses import JSONResponse
    return JSONResponse({
        "name": "مرصد الأعمال", "short_name": "المرصد", "lang": "ar", "dir": "rtl",
        "start_url": "/", "scope": "/", "display": "standalone", "orientation": "any",
        "background_color": "#6B4763", "theme_color": "#6B4763",
        "icons": [{"src": "/static/icons/icon-192.png?v=4", "sizes": "192x192", "type": "image/png"},
                  {"src": "/static/icons/icon-512.png?v=4", "sizes": "512x512", "type": "image/png"},
                  {"src": "/static/icons/icon-512-maskable.png?v=4", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}],
    }, media_type="application/manifest+json")


SW_JS = """
const C='marsad-v4';
self.addEventListener('install',e=>{self.skipWaiting();e.waitUntil(caches.open(C).then(c=>c.addAll(['/static/style.css','/static/icons/icon-192.png?v=4'])))});
self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));
self.addEventListener('fetch',e=>{
  const u=new URL(e.request.url);
  if(e.request.method!=='GET'||u.origin!==location.origin) return;
  if(u.pathname.startsWith('/static/')){
    e.respondWith(caches.open(C).then(c=>c.match(e.request).then(r=>r||fetch(e.request).then(n=>{c.put(e.request,n.clone());return n;}))));
    return;
  }
  if(e.request.mode==='navigate'){
    e.respondWith(fetch(e.request).catch(()=>new Response('<html dir=rtl><body style="font-family:sans-serif;text-align:center;padding:60px">ما فيش انترنت — جرب مرة ثانية</body></html>',{headers:{'Content-Type':'text/html; charset=utf-8'}})));
  }
});
"""


@app.get("/sw.js", include_in_schema=False)
def pwa_sw():
    return Response(SW_JS, media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/cron/tick")
def cron_tick(key: str = ""):
    if not C.CRON_KEY or not secrets.compare_digest(key, C.CRON_KEY):
        raise HTTPException(403)
    return {"result": {str(k): v for k, v in tick().items()}}


# ------------------------------------------------------------------ khazina (treasury & manufacturing system)
# Standalone page with its own login (Firebase); served without Marsad login.

KHAZINA_FILE = C.BASE_DIR / "khazina" / "index.html"


@app.get("/khazina", response_class=HTMLResponse, include_in_schema=False)
@app.get("/khazina/", response_class=HTMLResponse, include_in_schema=False)
def khazina():
    return HTMLResponse(KHAZINA_FILE.read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-cache"})


# ------------------------------------------------------------------ home

@app.get("/", response_class=HTMLResponse)
def home(request: Request, db=Depends(get_db), u=Depends(user)):
    projects = db.query(Project).order_by(Project.id).all()
    if not projects:
        return RedirectResponse("/projects/new", status_code=303)
    mine = allowed_pids(db)
    if mine is not None:
        projects = [x for x in projects if x.id in mine]
    g, gname, _groups = _nav_scope(request, db)
    ck = ("home", g, ING.DATA_VERSION["v"], str(today()))
    hit = CACHE.get(ck)
    if hit:
        dash = json.loads(hit[0])
    else:
        sc = _scope(db, g, "", "", "month")
        dash = R.dashboard(sc) if sc else None
        if dash:
            CACHE.put(ck, json.dumps(dash, default=str, ensure_ascii=False), "application/json")
            dash = json.loads(json.dumps(dash, default=str))
    ov = _overview(db, projects)
    return render(request, "home.html", _db=db, ov=ov, dash=dash, g=g, gname=gname,
                  now=datetime.now(ZoneInfo(C.TIMEZONE)) if hasattr(C, "TIMEZONE") else datetime.now())


def _overview(db, projects):
    """All units' KPIs for the home page, computed once per data change (rows keep the unit's id, not the ORM object)."""
    key = ("overview", tuple(p.id for p in projects), ING.DATA_VERSION["v"], str(today()))

    def build():
        ov = overview(db, projects)
        return {**ov, "rows": [{"pid": r["p"].id, "k": r["k"]} for r in ov["rows"]]}
    ov = CACHE.memo(key, build)
    by_id = {p.id: p for p in projects}
    return {**ov, "rows": [{"p": by_id[r["pid"]], "k": r["k"]} for r in ov["rows"] if r["pid"] in by_id]}


def warm_pages():
    """After new data arrives, build the home page of every company and every unit's dashboard in the
    background, so the first visit after a sync opens as fast as the next ones."""
    v = ING.DATA_VERSION["v"]
    if WARM.get("v") == v:
        return
    db = SessionLocal()
    try:
        projects = db.query(Project).order_by(Project.id).all()
        if not projects:
            return
        _overview(db, projects)
        ids = [grp["id"] for grp in (R.load_groups(db) or [])] + [f"p{p.id}" for p in projects]
        for g in ids:
            ck = ("home", g, v, str(today()))
            if not CACHE.get(ck):
                sc = _scope(db, g, "", "", "month")
                dash = R.dashboard(sc) if sc else None
                if dash:
                    CACHE.put(ck, json.dumps(dash, default=str, ensure_ascii=False), "application/json")
        for p in projects:
            if p.connector:
                CACHE.memo(("projdash", p.id, "", "", v, str(today())), lambda p=p: project_dashboard(db, p.id, None, None))
        WARM["v"] = v
    except Exception:
        import traceback
        traceback.print_exc()
    finally:
        db.close()


WARM = {}


@app.get("/scope")
def set_scope(g: str = "", next: str = "/", db=Depends(get_db), u=Depends(user)):
    """Switch company/unit and stay on the same kind of page, now for the new choice."""
    from urllib.parse import urlsplit, parse_qsl, urlencode
    nxt = next if next.startswith("/") and not next.startswith("//") else "/"
    parts = urlsplit(nxt)
    path = parts.path or "/"
    params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in ("g", "doc", "sel")]
    if path in ("/reports", "/reports/view", "/reports/statement", "/reports/item"):
        if path == "/reports/view" and not any(k in ("module", "report", "section") for k, _ in params):
            params.append(("section", "sales"))
        if path == "/reports/view" and any(k == "report" and v == "invoice_track" for k, v in params):
            path, params = "/", []
        dest = path + "?" + urlencode([("g", g)] + params) if path != "/" else "/"
    elif path.startswith("/projects/") and g.startswith("p"):
        seg = path.split("/")
        dest = f"/projects/{g[1:]}" + ("/" + "/".join(seg[3:]) if len(seg) > 3 and seg[3] else "")
    elif path in ("/settings", "/projects/new"):
        dest = path
    else:  # home, search, a single document, a project page of another company
        dest = "/"
    r = RedirectResponse(dest, status_code=303)
    r.set_cookie("scope", g, max_age=3600 * 24 * 365, httponly=True, samesite="lax")
    return r


def _search(db, g, q, limit=30):
    """One search over invoices, vouchers, items and people of the chosen company."""
    q = (q or "").strip()
    sc = _scope(db, g, "", "", "month")
    if not sc or len(q) < 2:
        return []
    like = f"%{q}%"
    out = []
    names = {"purchases": "فاتورة شراء", "sales": "فاتورة بيع", "adjustments": "إيصال تعديل", "cash": "إذن"}
    main_party = func.coalesce(func.max(case((func.coalesce(Fact.channel, "") == "مصاريف شراء", None), else_=Fact.party)), func.max(Fact.party))
    rows = db.execute(select(Fact.dataset, Fact.doc, func.min(Fact.date), main_party)
                      .where(Fact.project_id.in_(sc.pids), Fact.dataset.in_(list(names)),
                             or_(Fact.doc.ilike(like), Fact.extra.ilike(f'%"رقم الفاتورة في المنظومة": "{q}%')))
                      .group_by(Fact.dataset, Fact.doc).order_by(func.min(Fact.date).desc()).limit(8)).all()
    for ds, doc, d, party in rows:
        url = f"/reports/voucher?g={quote(g)}&doc={quote(doc)}" if ds == "cash" else f"/reports/doc?g={quote(g)}&doc={quote(doc)}&ds={ds}"
        out.append({"kind": names[ds], "title": doc, "sub": " · ".join(x for x in [party or "", d.strftime("%d/%m/%Y") if d else ""] if x), "url": url})
    rows = db.execute(select(Fact.item, func.max(Fact.code)).where(Fact.project_id.in_(sc.pids), Fact.dataset.in_(["stock", "sales", "purchases"]),
                                                                   or_(Fact.item.ilike(like), Fact.code.ilike(like)), Fact.item != "")
                      .group_by(Fact.item).order_by(func.count(Fact.id).desc()).limit(10)).all()
    for item, code in rows:
        if item.startswith("مصاريف:"):
            continue
        out.append({"kind": "صنف", "title": item, "sub": f"كود {code}" if code else "", "url": f"/reports/item?g={quote(g)}&item={quote(item)}"})
    rows = db.execute(select(Fact.party, func.max(Fact.channel)).where(Fact.project_id.in_(sc.pids), Fact.dataset == "balances", Fact.party.ilike(like))
                      .group_by(Fact.party).limit(6)).all()
    seen = set()
    for party, ch in rows:
        seen.add(party)
        out.append({"kind": ch or "حساب", "title": party, "sub": "كشف حساب", "url": f"/reports/statement?g={quote(g)}&party={quote(party)}"})
    rows = db.execute(select(Fact.party).where(Fact.project_id.in_(sc.pids), Fact.dataset.in_(["sales", "purchases"]), Fact.party.ilike(like), Fact.party != "")
                      .group_by(Fact.party).order_by(func.count(Fact.id).desc()).limit(6)).all()
    for (party,) in rows:
        if party not in seen:
            out.append({"kind": "زبون / مورد", "title": party, "sub": "كشف حساب", "url": f"/reports/statement?g={quote(g)}&party={quote(party)}"})
    return out[:limit]


@app.get("/search.json")
def search_json(g: str = "", q: str = "", db=Depends(get_db), u=Depends(user)):
    return JSONResponse(_search(db, g, q, 14))


@app.get("/search", response_class=HTMLResponse)
def search_page(request: Request, g: str = "", q: str = "", db=Depends(get_db), u=Depends(user)):
    g = g or _nav_scope(request, db)[0]
    res = _search(db, g, q, 60)
    if len(res) == 1:
        return RedirectResponse(res[0]["url"], status_code=303)
    return render(request, "search.html", _db=db, res=res, q=q)


# ------------------------------------------------------------------ project wizard

@app.get("/projects/new", response_class=HTMLResponse)
def new_project(request: Request, db=Depends(get_db), u=Depends(user)):
    return render(request, "project_form.html", _db=db, p=None, step=1)


def _project_from_form(p, form):
    for f in ("name", "activity", "system_name", "owner", "city", "branches", "currency", "notes", "color"):
        if f in form:
            setattr(p, f, (form.get(f) or "").strip())


@app.post("/projects/new")
async def create_project(request: Request, db=Depends(get_db), u=Depends(user)):
    form = await request.form()
    if not (form.get("name") or "").strip():
        return render(request, "project_form.html", _db=db, p=None, step=1, error="اكتب اسم المشروع")
    p = Project()
    _project_from_form(p, form)
    if not p.color:
        p.color = PALETTE[db.query(Project).count() % len(PALETTE)]
    db.add(p)
    db.commit()
    return RedirectResponse(f"/projects/{p.id}/connect", status_code=303)


@app.get("/projects/{pid}/edit", response_class=HTMLResponse)
def edit_project(pid: int, request: Request, db=Depends(get_db), u=Depends(user)):
    return render(request, "project_form.html", _db=db, p=project_or_404(db, pid), step=1)


@app.post("/projects/{pid}/edit")
async def save_project(pid: int, request: Request, db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    _project_from_form(p, await request.form())
    db.commit()
    return RedirectResponse(f"/projects/{pid}", status_code=303)


@app.post("/projects/{pid}/delete")
def delete_project(pid: int, db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    db.query(Fact).filter(Fact.project_id == pid).delete()
    db.query(AgentTask).filter(AgentTask.project_id == pid).delete()
    db.query(SyncLog).filter(SyncLog.project_id == pid).delete()
    db.delete(p)
    db.commit()
    return RedirectResponse("/", status_code=303)


@app.get("/projects/{pid}/connect", response_class=HTMLResponse)
def connect_page(pid: int, request: Request, db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    return render(request, "connect.html", _db=db, p=p, step=2, c=p.conn)


@app.post("/projects/{pid}/connect/odoo/test")
def odoo_test(pid: int, url: str = Form(...), db_name: str = Form(...), username: str = Form(...),
              password: str = Form(...), u=Depends(user)):
    try:
        info = odoo.test_connection({"url": url.strip(), "db": db_name.strip(),
                                     "username": username.strip(), "password": password})
        return {"ok": True, **info}
    except Exception as e:
        msg = str(e)
        if "Name or service not known" in msg or "getaddrinfo" in msg:
            msg = "لا يمكن الوصول للرابط. تأكد من رابط أودو"
        return {"ok": False, "error": msg[:500]}


@app.post("/projects/{pid}/connect/odoo")
def odoo_save(pid: int, url: str = Form(...), db_name: str = Form(...), username: str = Form(...),
              password: str = Form(...), db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    p.connector = "odoo"
    p.conn_json = json.dumps({"url": url.strip().rstrip("/"), "db": db_name.strip(),
                              "username": username.strip(), "password": password})
    p.status = "connected"
    db.commit()
    odoo.ensure_mappings(db, p)
    sync_one_bg(pid, full=True)
    return RedirectResponse(f"/projects/{pid}?welcome=1", status_code=303)


@app.post("/projects/{pid}/connect/agent")
def agent_save(pid: int, engine: str = Form("sqlserver"), interval: int = Form(30),
               db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    p.connector = "agent"
    c = p.conn
    c.update({"engine": engine, "interval": max(5, int(interval))})
    p.conn_json = json.dumps(c)
    db.commit()
    return RedirectResponse(f"/projects/{pid}/agent", status_code=303)


@app.post("/projects/{pid}/connect/excel")
def excel_save(pid: int, db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    p.connector = "excel"
    p.status = "connected"
    db.commit()
    return RedirectResponse(f"/projects/{pid}/import", status_code=303)


# ------------------------------------------------------------------ agent setup (web side)

@app.get("/projects/{pid}/agent", response_class=HTMLResponse)
def agent_page(pid: int, request: Request, db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    tables = json.loads(p.schema_json) if p.schema_json else []
    return render(request, "agent.html", _db=db, p=p, step=2, server=server_url(request),
                  tables_count=len(tables))


@app.post("/projects/{pid}/agent/rotate")
def agent_rotate(pid: int, db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    p.agent_token = secrets.token_urlsafe(32)
    db.commit()
    return RedirectResponse(f"/projects/{pid}/agent", status_code=303)


DRIVER_CONN = {
    "sqlserver": {"driver": "sqlserver",
                  "connection_string": "DRIVER={SQL Server};SERVER=.\\SQLEXPRESS;DATABASE=اسم_القاعدة;UID=marsad_read;PWD=كلمة_المرور"},
    "access": {"driver": "access",
               "connection_string": "DRIVER={Microsoft Access Driver (*.mdb, *.accdb)};DBQ=C:\\المسار\\data.mdb;"},
    "mysql": {"driver": "mysql", "host": "127.0.0.1", "port": 3306, "database": "", "user": "marsad_read", "password": ""},
    "postgres": {"driver": "postgres", "host": "127.0.0.1", "port": 5432, "database": "", "user": "marsad_read", "password": ""},
    "firebird": {"driver": "firebird", "dsn": "127.0.0.1:C:\\المسار\\DATA.FDB", "user": "SYSDBA", "password": "masterkey"},
    "sqlite": {"driver": "sqlite", "path": "C:\\المسار\\data.db"},
    "odbc": {"driver": "odbc", "connection_string": "DSN=اسم_المصدر;UID=;PWD="},
}


@app.get("/projects/{pid}/agent.zip")
def agent_zip(pid: int, request: Request, db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    engine = p.conn.get("engine", "sqlserver")
    cfg = {"server_url": server_url(request), "token": p.agent_token, "project": p.name,
           "database": DRIVER_CONN.get(engine, DRIVER_CONN["sqlserver"])}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in AGENT_DIR.iterdir():
            if f.is_file() and f.name != "config.json" and not f.name.startswith("."):
                z.write(f, f"MarsadAgent/{f.name}")
        z.writestr("MarsadAgent/config.json", json.dumps(cfg, ensure_ascii=False, indent=2))
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", f"marsad_agent_{pid}")
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{safe}.zip"'})


@app.get("/projects/{pid}/agent/status")
def agent_status(pid: int, db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    tables = json.loads(p.schema_json) if p.schema_json else []
    return {"online": agent_online(p), "last_seen": ago(p.agent_last_seen), "info": p.info,
            "tables": len(tables), "last_sync": ago(p.last_sync_at), "error": p.last_error}


@app.post("/projects/{pid}/agent/task")
async def agent_task_create(pid: int, request: Request, db=Depends(get_db), u=Depends(user)):
    project_or_404(db, pid)
    body = await request.json()
    kind = body.get("kind")
    if kind not in ("discover", "test_query", "sync_now", "full_resync"):
        raise HTTPException(400)
    t = AgentTask(project_id=pid, kind=kind, payload=json.dumps(body.get("payload") or {}, ensure_ascii=False))
    db.add(t)
    db.commit()
    return {"id": t.id}


@app.get("/projects/{pid}/agent/task/{tid}")
def agent_task_get(pid: int, tid: int, db=Depends(get_db), u=Depends(user)):
    t = db.get(AgentTask, tid)
    if not t or t.project_id != pid:
        raise HTTPException(404)
    return {"status": t.status, "result": json.loads(t.result) if t.result else None}


# ------------------------------------------------------------------ the system reader

def _smart_read(db, p):
    from . import smart as SM
    tables = json.loads(p.schema_json) if p.schema_json else []
    known = {}
    for key, t in MT.all_templates(db).items():
        maps = MT.get_maps(db, key) or {}
        need = set()
        for m in maps.values():
            need |= SM.tables_in_sql(m.get("sql", ""))
        if need:
            known[key] = (t.get("label", key), need)
    return SM.read_system(tables, known, (p.info or {}).get("driver", "sqlserver")) if tables else None


def _marsad_recon(db, pid, start, end):
    """The same totals as connectors.odoo.recon, from what Marsad holds."""
    out = []
    F = lambda ds: select(Fact).where(Fact.project_id == pid, Fact.dataset == ds)
    def q(cols, ds, dated=True, to_end=False):
        st = select(*cols).where(Fact.project_id == pid, Fact.dataset == ds)
        if dated:
            st = st.where(Fact.date <= end)
            if not to_end:
                st = st.where(Fact.date >= start)
        return st
    rows = db.execute(q([Fact.channel, func.sum(Fact.amount)], "sales").group_by(Fact.channel)).all()
    by = {c or "": float(a or 0) for c, a in rows}
    pos = by.pop("نقطة بيع", 0.0)
    ret = by.pop("مرتجع", 0.0)
    out += [("المبيعات", "فواتير مبيعات مرحّلة", sum(by.values())), ("المبيعات", "إشعارات دائنة (مرتجعات)", ret),
            ("المبيعات", "نقطة بيع غير مفوترة", pos),
            ("المبيعات", "إيرادات المبيعات في دفتر الأستاذ (للمعلومة)", sum(by.values()) + ret)]
    bal = defaultdict(float)
    for t, p_, a in db.execute(q([Fact.channel, Fact.party, func.sum(Fact.amount)], "balances", dated=False)
                               .group_by(Fact.channel, Fact.party)).all():
        bal[p_ or "بدون شريك"] += float(a or 0) * (-1 if t == "مورد" else 1)
    out += [("الأرصدة", k, v) for k, v in bal.items() if abs(v) > 0.005]
    for b, i, o_ in db.execute(q([Fact.branch, func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0))], "cash",
                                 to_end=True).group_by(Fact.branch)).all():
        out.append(("الخزائن والمصارف", b or "", float(i or 0) - float(o_ or 0)))
    for b, i, o_ in db.execute(q([Fact.branch, func.sum(Fact.amount), func.sum(func.coalesce(Fact.amount2, 0))], "cash")
                               .group_by(Fact.branch)).all():
        out += [("حركة الخزائن في الفترة", f"{b or ''} — داخل", float(i or 0)),
                ("حركة الخزائن في الفترة", f"{b or ''} — خارج", float(o_ or 0))]
    for c, a in db.execute(q([Fact.party, func.sum(Fact.amount)], "expenses").group_by(Fact.party)).all():
        if abs(float(a or 0)) > 0.005:
            out.append(("المصاريف", c or "", float(a or 0)))
    for b, qt, v in db.execute(q([Fact.branch, func.sum(Fact.qty), func.sum(Fact.amount)], "stock", dated=False)
                               .group_by(Fact.branch)).all():
        out.append(("المخزون (كمية)", b or "", float(qt or 0)))
        out.append(("المخزون (قيمة)", b or "", float(v or 0)))
    so = defaultdict(lambda: [0, 0.0])
    lone = [0, 0.0]
    for st, a, what in db.execute(q([Fact.channel, Fact.amount, Fact.item], "orders")).all():
        if what == "فاتورة بدون أمر بيع":            # an invoice made without a sale order: listed on its own
            lone[0] += 1; lone[1] += float(a or 0)
            continue
        so["الكل"][0] += 1; so["الكل"][1] += float(a or 0)
        if (st or "").startswith("ملغي"):
            so["ملغي"][0] += 1; so["ملغي"][1] += float(a or 0)
        if st == "عرض سعر":
            so["عرض سعر"][0] += 1; so["عرض سعر"][1] += float(a or 0)
    for k, (n, v) in so.items():
        out += [("أوامر البيع", f"{k} — العدد", n), ("أوامر البيع", f"{k} — القيمة", v)]
    if lone[0]:
        out += [("أوامر البيع", "فواتير بدون أمر بيع — العدد (للمعلومة)", lone[0]),
                ("أوامر البيع", "فواتير بدون أمر بيع — القيمة (للمعلومة)", lone[1])]
    pv = db.execute(q([func.sum(Fact.amount)], "purchases")).scalar()
    out.append(("المشتريات", "أوامر شراء مؤكدة", float(pv or 0)))
    return out


def odoo_recon_rows(db, p, s, e):
    """Marsad against Odoo's own totals for one Odoo unit: (rows, number of mismatches, error, per-section errors)."""
    err = ""
    try:
        oc = odoo.client_for(p)
        oc.login()
        theirs = odoo.recon(oc, s, e)
    except Exception as ex:   # the unit's Odoo may be unreachable
        theirs, err = [], f"ما قدرتش نوصل لأودو: {odoo._fault(ex)}"
    ours = _marsad_recon(db, p.id, s, e)
    keys = []
    T, M = {}, {}
    errors = [f"{k}: {v}" for sec, k, v in theirs if sec == "خطأ"]
    theirs = [x for x in theirs if x[0] != "خطأ"]
    for sec, k, v in theirs:
        T[(sec, k)] = T.get((sec, k), 0) + v
        keys.append((sec, k)) if (sec, k) not in keys else None
    failed = {x.split(":")[0] for x in errors}
    for sec, k, v in ours:
        if sec in failed or (sec.startswith("المخزون") and "المخزون" in failed) or \
           (k == "نقطة بيع غير مفوترة" and "نقطة البيع" in failed) or \
           (sec == "حركة الخزائن في الفترة" and "الخزائن والمصارف" in failed):
            continue
        M[(sec, k)] = M.get((sec, k), 0) + v
        keys.append((sec, k)) if (sec, k) not in keys else None
    order = ["المبيعات", "أوامر البيع", "المشتريات", "المصاريف", "حركة الخزائن في الفترة", "الخزائن والمصارف", "الأرصدة",
             "المخزون (كمية)", "المخزون (قيمة)"]
    keys.sort(key=lambda x: (order.index(x[0]) if x[0] in order else 99, x[1]))
    rows, bad = [], 0
    for sec, k in keys:
        a, b = T.get((sec, k)), M.get((sec, k))
        diff = (b or 0) - (a or 0)
        ok = abs(diff) <= max(0.005, abs(a or 0) * 0.000001)
        info = "للمعلومة" in k
        if not ok and not info:
            bad += 1
        rows.append({"sec": sec, "key": k, "odoo": a, "marsad": b, "diff": diff, "ok": ok or info})
    return rows, (bad if not err else 0), err, errors


@app.get("/projects/{pid}/odoo/recon", response_class=HTMLResponse)
def odoo_recon(pid: int, request: Request, start: str = "", end: str = "", db=Depends(get_db), u=Depends(user)):
    """Every figure Marsad shows for an Odoo unit, against Odoo's own totals worked out another way."""
    p = db.get(Project, pid)
    if not p or p.connector != "odoo":
        raise HTTPException(404)
    today_ = today()
    e = date.fromisoformat(end) if end else today_
    s = date.fromisoformat(start) if start else e.replace(day=1)
    rows, bad, err, errors = odoo_recon_rows(db, p, s, e)
    return render(request, "odoo_recon.html", _db=db, p=p, rows=rows, bad=bad, start=s, end=e, err=err, errors=errors,
                  checked=len([r for r in rows if "للمعلومة" not in r["key"]]))


@app.get("/projects/{pid}/odoo/quality", response_class=HTMLResponse)
def odoo_quality_page(pid: int, request: Request, days: int = 7, db=Depends(get_db), u=Depends(user)):
    """Mistakes in how things are recorded in Odoo (live from Odoo)."""
    from .connectors import odoo_quality as OQ
    p = db.get(Project, pid)
    if not p or p.connector != "odoo":
        raise HTTPException(404)
    err, found = "", []
    try:
        oc = odoo.client_for(p)
        oc.login()
        found = OQ.checks(oc, today(), days=max(1, min(int(days), 90)))
    except Exception as ex:
        err = f"ما قدرتش نوصل لأودو: {odoo._fault(ex)}"
    return render(request, "odoo_quality.html", _db=db, p=p, found=found, err=err, days=days)


@app.get("/projects/{pid}/smart", response_class=HTMLResponse)
def smart_page(pid: int, request: Request, db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    r = _smart_read(db, p)
    have = {m.dataset for m in db.query(Mapping).filter(Mapping.project_id == pid) if m.sql}
    return render(request, "smart.html", _db=db, p=p, r=r, have=have, DS=DATASETS)


@app.post("/projects/{pid}/smart/discover")
def smart_discover(pid: int, db=Depends(get_db), u=Depends(user)):
    project_or_404(db, pid)
    db.add(AgentTask(project_id=pid, kind="discover", payload="{}"))
    db.commit()
    return RedirectResponse(f"/projects/{pid}/smart?waiting=1", status_code=303)


@app.post("/projects/{pid}/smart/check")
async def smart_check(pid: int, request: Request, db=Depends(get_db), u=Depends(user)):
    """Send a draft's checks to the agent; the page polls the tasks and asks /judge for the verdict."""
    p = project_or_404(db, pid)
    body = await request.json()
    r = _smart_read(db, p)
    d = next((x for x in (r or {}).get("drafts", []) if x["dataset"] == body.get("dataset")), None)
    if not d:
        raise HTTPException(404)
    ids = []
    for ch in d["checks"] + [{"label": "عينة", "sql": d["sql"], "limit": 8}]:
        t = AgentTask(project_id=pid, kind="test_query", payload=json.dumps({"sql": ch["sql"], "limit": ch.get("limit", 5)}, ensure_ascii=False))
        db.add(t)
        db.commit()
        ids.append(t.id)
    return {"tasks": ids}


@app.post("/projects/{pid}/smart/judge")
async def smart_judge(pid: int, request: Request, db=Depends(get_db), u=Depends(user)):
    from . import smart as SM
    project_or_404(db, pid)
    body = await request.json()
    res = body.get("results") or []
    verdict = SM.judge({}, [x for x in res[:-1]])
    return {"verdict": verdict}


@app.get("/projects/{pid}/explorer", response_class=HTMLResponse)
def explorer(pid: int, request: Request, q: str = "", db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    tables = json.loads(p.schema_json) if p.schema_json else []
    if q:
        ql = q.lower()
        tables = [t for t in tables if ql in t["name"].lower() or any(ql in c["name"].lower() for c in t.get("columns", []))]
    tables.sort(key=lambda t: -(t.get("rows") or 0))
    return render(request, "explorer.html", _db=db, p=p, tables=tables, q=q)


@app.get("/projects/{pid}/schema.json")
def schema_download(pid: int, db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", f"schema_{pid}")
    return Response(p.schema_json or "[]", media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{safe}.json"'})


# ------------------------------------------------------------------ mappings (agent)

@app.get("/projects/{pid}/mappings", response_class=HTMLResponse)
def mappings_page(pid: int, request: Request, edit: int = 0, dataset: str = "", db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    cur = db.get(Mapping, edit) if edit else None
    ds = cur.dataset if cur else (dataset or "sales")
    sql = cur.sql if cur else SQL_TEMPLATES.get(ds, "")
    return render(request, "mappings.html", _db=db, p=p, cur=cur, ds=ds, sql=sql, templates_sql=SQL_TEMPLATES,
                  map_templates=MT.all_templates(db), applied=request.query_params.get("applied"),
                  saved=request.query_params.get("saved"))


@app.post("/projects/{pid}/mappings")
def mappings_save(pid: int, dataset: str = Form(...), sql: str = Form(""), mode: str = Form("incremental"),
                  watermark_field: str = Form("_wm"), mid: int = Form(0), db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    if dataset not in DATASETS:
        raise HTTPException(400)
    if DATASETS[dataset]["kind"] == "snapshot":
        mode = "full"
    m = db.get(Mapping, mid) if mid else None
    if not m:
        m = Mapping(project_id=pid)
        db.add(m)
    if m.sql != sql or m.mode != mode:
        m.watermark_value = ""
    m.dataset, m.sql, m.mode, m.watermark_field = dataset, sql, mode, (watermark_field or "_wm").strip()
    m.enabled = True
    db.commit()
    db.add(AgentTask(project_id=pid, kind="sync_now", payload=json.dumps({"mapping_id": m.id})))
    db.commit()
    return RedirectResponse(f"/projects/{pid}/mappings", status_code=303)


@app.post("/projects/{pid}/mappings/template")
def mappings_apply_template(pid: int, key: str = Form(...), db=Depends(get_db), u=Depends(user)):
    """Create or replace every mapping of this project from a ready-made template."""
    project_or_404(db, pid)
    maps = MT.get_maps(db, key)
    if not maps:
        raise HTTPException(404)
    existing = {m.dataset: m for m in db.query(Mapping).filter(Mapping.project_id == pid)}
    for ds, spec in maps.items():
        m = existing.get(ds)
        if not m:
            m = Mapping(project_id=pid, dataset=ds)
            db.add(m)
        m.sql, m.mode, m.watermark_field = spec.get("sql", ""), spec.get("mode", "full"), spec.get("watermark_field", "_wm")
        m.watermark_value, m.enabled, m.last_error = "", True, ""
    db.commit()
    db.add(AgentTask(project_id=pid, kind="sync_now", payload="{}"))
    db.commit()
    ING.bump()
    return RedirectResponse(f"/projects/{pid}/mappings?applied={len(maps)}", status_code=303)


@app.post("/projects/{pid}/mappings/save_template")
def mappings_save_template(pid: int, label: str = Form(...), db=Depends(get_db), u=Depends(user)):
    """Save this project's mappings as a template to reuse with other projects on the same system."""
    p = project_or_404(db, pid)
    maps = {m.dataset: {"sql": m.sql, "mode": m.mode, "watermark_field": m.watermark_field}
            for m in db.query(Mapping).filter(Mapping.project_id == pid) if m.sql}
    if not maps:
        raise HTTPException(400)
    key = "u_" + re.sub(r"[^A-Za-z0-9]+", "_", secrets.token_hex(3))
    MT.save_user_template(db, key, label.strip() or p.system_name or p.name, json.loads(p.conn_json or "{}").get("engine", ""), maps,
                          note=f"محفوظ من مشروع {p.name}")
    return RedirectResponse(f"/projects/{pid}/mappings?saved=1", status_code=303)


@app.post("/projects/{pid}/mappings/{mid}/{action}")
def mapping_action(pid: int, mid: int, action: str, db=Depends(get_db), u=Depends(user)):
    m = db.get(Mapping, mid)
    if not m or m.project_id != pid:
        raise HTTPException(404)
    if action == "delete":
        db.delete(m)
    elif action == "toggle":
        m.enabled = not m.enabled
    elif action == "reset":
        m.watermark_value = ""
        db.query(Fact).filter(Fact.project_id == pid, Fact.dataset == m.dataset).delete()
    db.commit()
    back = f"/projects/{pid}/mappings" if m.project.connector == "agent" else f"/projects/{pid}"
    return RedirectResponse(back, status_code=303)


# ------------------------------------------------------------------ excel import

@app.get("/projects/{pid}/import", response_class=HTMLResponse)
def import_page(pid: int, request: Request, db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    return render(request, "import.html", _db=db, p=p, step=2 if p.status == "new" else 0)


@app.post("/projects/{pid}/import/upload")
async def import_upload(pid: int, dataset: str = Form("sales"), file: UploadFile = File(...),
                        db=Depends(get_db), u=Depends(user)):
    project_or_404(db, pid)
    ext = Path(file.filename or "x.xlsx").suffix.lower()
    if ext not in (".xlsx", ".xlsm", ".csv", ".txt"):
        raise HTTPException(400, "الملف يجب أن يكون xlsx أو csv (احفظ ملفات xls القديمة بصيغة xlsx)")
    fid = f"{pid}_{uuid.uuid4().hex[:10]}{ext}"
    (C.UPLOAD_DIR / fid).write_bytes(await file.read())
    return RedirectResponse(f"/projects/{pid}/import/{fid}?dataset={dataset}", status_code=303)


@app.get("/projects/{pid}/import/{fid}", response_class=HTMLResponse)
def import_map(pid: int, fid: str, request: Request, dataset: str = "sales", sheet: str = "",
               db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    path = C.UPLOAD_DIR / Path(fid).name
    if not path.exists():
        raise HTTPException(404)
    headers, rows, sheets = read_table(path, sheet or None, max_rows=8)
    guess = guess_mapping(dataset, headers)
    return render(request, "import_map.html", _db=db, p=p, fid=fid, dataset=dataset, headers=headers,
                  rows=rows, sheets=sheets, sheet=sheet, guess=guess)


@app.post("/projects/{pid}/import/{fid}")
async def import_do(pid: int, fid: str, request: Request, db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    form = await request.form()
    dataset = form.get("dataset")
    sheet = form.get("sheet") or None
    path = C.UPLOAD_DIR / Path(fid).name
    headers, rows, _ = read_table(path, sheet)
    mapping, consts = {}, {}
    for field in DATASETS[dataset]["fields"]:
        v = form.get(f"col_{field}")
        if v not in (None, ""):
            mapping[field] = int(v)
        c = (form.get(f"const_{field}") or "").strip()
        if c:
            consts[field] = c
    data = build_rows(dataset, headers, rows, mapping, consts)
    prefix = (form.get("batch") or path.stem)
    for d in data:
        if not any(d.get(k) for k in DATASETS[dataset]["key"] if k != "line"):
            d["uid"] = f"{prefix}-{d['line']}"
    replace_wh = dataset == "stock" and form.get("replace_wh") == "1"
    replace = (form.get("replace") == "1" or DATASETS[dataset]["kind"] == "snapshot") and not replace_wh
    if replace_wh:
        whs = sorted({str(d.get("warehouse") or "").strip() for d in data if str(d.get("warehouse") or "").strip()})
        if whs:
            from sqlalchemy import delete as _delete
            db.execute(_delete(Fact).where(Fact.project_id == pid, Fact.dataset == "stock", Fact.branch.in_(whs)))
    n = upsert(db, pid, dataset, data, replace=replace)
    p.last_sync_at, p.status = now(), "connected"
    if p.connector != "agent" and p.connector != "odoo":
        p.connector = "excel"
    db.commit()
    log(db, pid, dataset, n, True, f"استيراد ملف {fid}")
    _audit(db, "استيراد Excel", request.session.get("user", ""), f"{p.name} · {dataset} · {n} سطر" + (" (تحديث مخزن محدد)" if replace_wh else ""), _client_ip(request))
    try:
        path.unlink()
    except Exception:
        pass
    return RedirectResponse(f"/projects/{pid}?imported={n}", status_code=303)


# ------------------------------------------------------------------ dashboards & data

def _d(s):
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


@app.get("/projects/{pid}", response_class=HTMLResponse)
def dashboard(pid: int, request: Request, start: str = "", end: str = "", db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    if not p.connector:
        return RedirectResponse(f"/projects/{pid}/connect", status_code=303)
    d = CACHE.memo(("projdash", pid, start, end, ING.DATA_VERSION["v"], str(today())),
                   lambda: project_dashboard(db, pid, _d(start), _d(end)))
    logs = db.query(SyncLog).filter(SyncLog.project_id == pid).order_by(SyncLog.id.desc()).limit(10).all()
    return render(request, "dashboard.html", _db=db, p=p, d=d, logs=logs,
                  welcome=request.query_params.get("welcome"), imported=request.query_params.get("imported"))


@app.post("/projects/{pid}/sync")
def sync_now(pid: int, full: int = Form(0), db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    if p.connector == "odoo":
        sync_one_bg(pid, full=bool(full))
    elif p.connector == "agent":
        db.add(AgentTask(project_id=pid, kind="full_resync" if full else "sync_now", payload="{}"))
        db.commit()
    return RedirectResponse(f"/projects/{pid}?synced=1", status_code=303)


def _data_query(db, pid, dataset, start, end, q, item="", party=""):
    qry = db.query(Fact).filter(Fact.project_id == pid, Fact.dataset == dataset)
    if start:
        qry = qry.filter(Fact.date >= start)
    if end:
        qry = qry.filter(Fact.date <= end)
    if item:
        qry = qry.filter(Fact.item.ilike(f"%{item}%"))
    if party:
        qry = qry.filter(Fact.party.ilike(f"%{party}%"))
    if q:
        like = f"%{q}%"
        qry = qry.filter((Fact.party.ilike(like)) | (Fact.item.ilike(like)) | (Fact.doc.ilike(like)) | (Fact.branch.ilike(like))
                         | (Fact.channel.ilike(like)))
    return qry.order_by(Fact.date.desc().nullslast(), Fact.id.desc())


NUM_COLS = ("qty", "amount", "amount2", "fx", "rate")


def _data_totals(qry, spec):
    """Totals of the whole filtered selection (not only the rows shown)."""
    cols = [c for _f, (c, _l, _r) in spec.items() if c in ("qty", "amount", "amount2")]
    sub = qry.order_by(None).with_entities(func.count(Fact.id), func.count(func.distinct(Fact.doc)),
                                           func.min(Fact.date), func.max(Fact.date),
                                           *[func.sum(getattr(Fact, c)) for c in cols]).one()
    out = {"count": sub[0] or 0, "docs": sub[1] or 0, "first": sub[2], "last": sub[3]}
    for c, v in zip(cols, sub[4:]):
        out[c] = float(v or 0)
    return out


def _doc_list(qry, dataset, limit=500):
    """One row per invoice (purchases / sales), newest first."""
    from sqlalchemy import case as _case
    exp = func.coalesce(Fact.channel, "") == "مصاريف شراء"
    if dataset == "purchases":
        cols = [Fact.doc, func.min(Fact.date), func.max(_case((exp, None), else_=Fact.party)), func.max(_case((exp, None), else_=Fact.currency)),
                func.sum(_case((exp, 0), else_=func.coalesce(Fact.fx, Fact.amount))), func.sum(_case((exp, 0), else_=Fact.amount)),
                func.sum(_case((exp, Fact.amount), else_=0)), func.sum(_case((exp, 0), else_=1)), func.sum(Fact.qty), func.max(Fact.extra)]
    else:
        cols = [Fact.doc, func.min(Fact.date), func.max(Fact.party), func.max(Fact.currency), func.sum(Fact.amount),
                func.sum(func.coalesce(Fact.amount2, 0)), func.count(Fact.id), func.sum(Fact.qty), func.max(Fact.extra)]
    q2 = qry.order_by(None).with_entities(*cols).group_by(Fact.doc)
    data = q2.order_by(func.min(Fact.date).desc(), Fact.doc.desc()).limit(limit).all()
    n_docs = qry.order_by(None).with_entities(func.count(func.distinct(Fact.doc))).scalar() or 0
    out = []
    for r in data:
        ex = {}
        try:
            ex = json.loads(r[-1] or "{}")
        except ValueError:
            pass
        if dataset == "purchases":
            doc, d, party, cur, fx, loc, e, n, qty, _ = r
            fx, loc, e = float(fx or 0), float(loc or 0), float(e or 0)
            out.append({"doc": doc, "date": d, "party": party or "", "currency": (cur or "").strip(), "fx": fx,
                        "rate": loc / fx if fx else None, "amount": loc, "exp": e, "total": loc + e, "lines": int(n or 0),
                        "qty": float(qty or 0), "sysno": ex.get("رقم الفاتورة في المنظومة", "")})
        else:
            doc, d, party, cur, amt, cost, n, qty, _ = r
            amt, cost = float(amt or 0), float(cost or 0)
            out.append({"doc": doc, "date": d, "party": party or "", "amount": amt, "cost": cost, "profit": amt - cost,
                        "lines": int(n or 0), "qty": float(qty or 0), "sysno": ex.get("رقم الفاتورة في المنظومة", "")})
    return out, n_docs


@app.get("/projects/{pid}/data", response_class=HTMLResponse)
def data_page(pid: int, request: Request, dataset: str = "sales", start: str = "", end: str = "", q: str = "",
              item: str = "", party: str = "", view: str = "", db=Depends(get_db), u=Depends(user)):
    p = project_or_404(db, pid)
    if dataset not in DATASETS:
        dataset = "sales"
    if dataset not in ("purchases", "sales"):
        view = "lines"
    view = view or "docs"
    qry = _data_query(db, pid, dataset, _d(start), _d(end), q, item.strip(), party.strip())
    tot = _data_totals(qry, DATASETS[dataset]["fields"])
    docs, n_docs, rows = [], 0, []
    if view == "docs":
        docs, n_docs = _doc_list(qry, dataset)
        if dataset == "purchases":
            exp = func.coalesce(Fact.channel, "") == "مصاريف شراء"
            from sqlalchemy import case as _case
            g, e, fx = qry.order_by(None).with_entities(func.sum(_case((exp, 0), else_=Fact.amount)), func.sum(_case((exp, Fact.amount), else_=0)),
                                                       func.sum(_case((exp, 0), else_=func.coalesce(Fact.fx, Fact.amount)))).one()
            tot.update(goods=float(g or 0), exp=float(e or 0))
    else:
        rows = qry.limit(300).all()
    return render(request, "data.html", _db=db, p=p, dataset=dataset, rows=rows, total=tot["count"], tot=tot,
                  start=start, end=end, q=q, item=item, party=party, NUM_COLS=NUM_COLS, view=view, docs=docs, n_docs=n_docs)


@app.get("/projects/{pid}/suggest")
def data_suggest(pid: int, field: str = "item", dataset: str = "", q: str = "", db=Depends(get_db), u=Depends(user)):
    """Suggestions while typing an item or a customer: most used names that contain the typed text."""
    project_or_404(db, pid)
    col = {"item": Fact.item, "party": Fact.party}.get(field)
    q = q.strip()
    if col is None or len(q) < 1:
        return JSONResponse([])
    qry = select(col, func.count(Fact.id)).where(Fact.project_id == pid, col.ilike(f"%{q}%"), col != "")
    if dataset in DATASETS:
        qry = qry.where(Fact.dataset == dataset)
    qry = qry.group_by(col).order_by(func.count(Fact.id).desc()).limit(15)
    return JSONResponse([r[0] for r in db.execute(qry)])


@app.get("/projects/{pid}/data.csv")
def data_csv(pid: int, dataset: str = "sales", start: str = "", end: str = "", q: str = "",
             item: str = "", party: str = "", db=Depends(get_db), u=Depends(user)):
    project_or_404(db, pid)
    spec = DATASETS[dataset]["fields"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([lbl for _f, (_c, lbl, _r) in spec.items()])
    for r in _data_query(db, pid, dataset, _d(start), _d(end), q, item.strip(), party.strip()).yield_per(2000):
        w.writerow([getattr(r, col) if getattr(r, col) is not None else "" for _f, (col, _l, _r) in spec.items()])
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{dataset}_{pid}.csv"'})


# ------------------------------------------------------------------ reports (groups of projects)

def _project_group(db, g):
    """'p<id>' = one project on its own, so every project has the full reports without setting up a group."""
    try:
        p = db.get(Project, int(str(g)[1:]))
    except ValueError:
        return None
    if not p:
        return None
    # accounts between this unit and its sister units (e.g. warehouse <-> shop) come from the groups it belongs to
    internal = sorted({n for grp in R.load_groups(db) if p.id in [int(x) for x in grp.get("projects", [])]
                       for n in grp.get("internal", [])})
    exchange = sorted({n for grp in R.load_groups(db) if p.id in [int(x) for x in grp.get("projects", [])]
                       for n in grp.get("exchange", [])})
    return {"id": f"p{p.id}", "name": p.name, "projects": [p.id], "internal": internal, "exchange": exchange, "manual": []}


FKEYS = ("account", "branch", "warehouse", "stk_state", "low_thr", "item", "party", "qty", "cmp", "who", "user", "cols", "top", "nz", "sort", "dir")
FILTERS = contextvars.ContextVar("report_filters", default={})
FLABEL = {"account": "الخزينة", "branch": "الفرع", "warehouse": "المخزن", "stk_state": "حالة المخزون", "low_thr": "حد التنبيه", "item": "الصنف", "party": "الجهة", "qty": "كميات فقط", "cmp": "مقارنة مع الفترة السابقة", "who": "حسب اللي أدخل العملية", "user": "المستخدم", "cols": "أعمدة مختارة",
          "top": "أول", "nz": "بدون الصفوف الصفرية", "sort": "مرتب", "dir": ""}


def _flt_chips(f):
    out = []
    for k, v in f.items():
        if k in ("dir",):
            continue
        if k == "cols":
            out.append(("أعمدة مختارة", str(len([x for x in v.split(",") if x.strip()]))))
        elif k == "cmp":
            out.append(("مقارنة مع الفترة السابقة", "1"))
        elif k == "who":
            out.append(("حسب اللي أدخل العملية", "1"))
        elif k == "top":
            out.append((f"أول {v} صف", "1"))
        elif k == "sort":
            out.append(("مرتب " + ("تصاعدي" if f.get("dir") == "asc" else "تنازلي"), "1"))
        elif k == "stk_state":
            names = {"in": "متوفر فقط", "low": "كمية قليلة", "zero": "نافد (0)", "neg": "سالب"}
            out.append(("حالة المخزون", names.get(v, v)))
        else:
            out.append((FLABEL.get(k, k), v))
    return out


def _scope(db, g, start, end, gran, doc="", f=None):
    sc = _scope0(db, g, start, end, gran)
    if sc is not None:
        sc.doc = doc or ""
        sc.f = dict(FILTERS.get() if f is None else f)
    return sc


def _scope0(db, g, start, end, gran):
    allow = ACL.get()
    if allow is not None and g not in allow:
        g = allow[0]
    if g and str(g).startswith("p"):
        grp = _project_group(db, g)
    else:
        grp = R.get_group(db, g) if g else (R.load_groups(db) or [None])[0]
    if not grp and not g:
        first = db.query(Project).order_by(Project.id).first()
        grp = _project_group(db, f"p{first.id}") if first else None
    if not grp:
        return None
    return R.Scope(db, grp, _d(start), _d(end), gran or "month")


def _qs(sc, gran=True):
    q = f"start={sc.start}&end={sc.end}"
    return q + (f"&gran={sc.gran}" if gran else "")


@app.get("/reports", response_class=HTMLResponse)
def reports_home(request: Request, g: str = "", start: str = "", end: str = "", gran: str = "month",
                 db=Depends(get_db), u=Depends(user)):
    groups = R.load_groups(db)
    if ACL.get() is not None:
        groups = [x for x in groups if x["id"] in ACL.get()]
    g = g or request.cookies.get("scope", "")
    sc = _scope(db, g, start, end, gran)
    if not sc:
        return render(request, "reports_index.html", _db=db, groups=groups, g=None, all_projects=[])
    t = today()
    q0 = date(t.year, 3 * ((t.month - 1) // 3) + 1, 1)
    quick = [("هذا الأسبوع", R.period_key(t, "week"), t), ("هذا الشهر", t.replace(day=1), t),
             ("هذا الربع", q0, t), ("هذه السنة", date(t.year, 1, 1), t), ("كل الفترة", "", "")]
    members = db.query(Project).filter(Project.id.in_(sc.pids)).all()
    return render(request, "reports_index.html", _db=db, groups=groups, g=sc.group, sc=sc, S=R.summary(sc),
                  all_projects=db.query(Project).order_by(Project.id).all(),
                  qs=_qs(sc), qs_nog=_qs(sc, False), quick=quick, members=members)


@app.get("/reports/setup", response_class=HTMLResponse)
def reports_setup(request: Request, g: str = "", new: int = 0, db=Depends(get_db), u=Depends(user)):
    grp = None if new else (R.get_group(db, g) if g else (R.load_groups(db) or [None])[0])
    return render(request, "reports_setup.html", _db=db, g=grp, projects=db.query(Project).order_by(Project.id).all(),
                  manual=R.manual_text(grp.get("manual") if grp else []))


@app.post("/reports/setup")
async def reports_setup_save(request: Request, db=Depends(get_db), u=Depends(user)):
    form = await request.form()
    groups = R.load_groups(db)
    gid = form.get("gid") or ""
    if form.get("delete") and gid:
        R.save_groups(db, [x for x in groups if str(x["id"]) != gid])
        return RedirectResponse("/reports", status_code=303)
    grp = next((x for x in groups if str(x["id"]) == gid), None)
    if not grp:
        grp = {"id": "g" + secrets.token_hex(4)}
        groups.append(grp)
    grp["name"] = (form.get("name") or "مجموعة").strip()
    grp["projects"] = [int(x) for x in form.getlist("projects")]
    grp["internal"] = [x.strip() for x in (form.get("internal") or "").splitlines() if x.strip()]
    grp["exchange"] = [x.strip() for x in (form.get("exchange") or "").splitlines() if x.strip()]
    grp["manual"] = R.parse_manual(form.get("manual") or "")
    R.save_groups(db, groups)
    return RedirectResponse(f"/reports?g={grp['id']}", status_code=303)


@app.get("/reports/view", response_class=HTMLResponse)
def report_view(request: Request, g: str = "", module: str = "", report: str = "", start: str = "", end: str = "",
                gran: str = "month", db=Depends(get_db), u=Depends(user)):
    ck = CACHE.key_for(request, "view")
    hit = CACHE.get(ck)
    if hit:
        return HTMLResponse(hit[0])
    resp = _report_view(request, g, module, report, start, end, gran, db)
    if isinstance(resp, HTMLResponse) and resp.status_code == 200:
        CACHE.put(ck, resp.body, "text/html")
    return resp


def _report_view(request, g, module, report, start, end, gran, db):
    sc = _scope(db, g, start, end, gran, request.query_params.get("doc", ""))
    if not sc:
        return RedirectResponse("/reports", status_code=303)
    # a section without a chosen report opens the options page first
    if not report and request.query_params.get("all") != "1":
        section = request.query_params.get("section") or R.MODULE_SECTION.get(module)
        if section in R.SECTIONS:
            t = today()
            return render(request, "report_pick.html", _db=db, sc=sc, P=R.picker(section), today_s=str(t),
                          sel=request.query_params.get("sel", ""), have_dates=bool(start or end))
    if report and report not in R.REPORTS:
        raise HTTPException(404)
    sections = R.build(sc, module=module or None, report=report or None)
    heading = R.REPORTS[report][1] if report else R.MODULES.get(module, {}).get("title", "التقارير")
    keep = {"g": sc.group["id"]}
    keep.update({"module": module} if module else {})
    keep.update({"report": report} if report else {})
    keep.update({"doc": sc.doc} if sc.doc else {})
    keep.update(sc.f)
    qs = "&".join(f"{k}={quote(str(v))}" for k, v in keep.items()) + "&" + _qs(sc)
    qs_nog = _qs(sc) + (f"&doc={quote(sc.doc)}" if sc.doc else "")
    section = R.MODULE_SECTION.get(R.REPORTS[report][0]) if report else R.MODULE_SECTION.get(module)
    sec_title = R.SECTIONS[section]["title"] if section else ""
    return render(request, "report_view.html", _db=db, sc=sc, sections=sections, heading=heading, keep=keep,
                  qs=qs, qs_nog=qs_nog, section=section, sec_title=sec_title, fresh=_freshness(db, sc),
                  flt=_flt_chips(sc.f),
                  asof=report in R.ASOF, gran_on=report in R.NEEDS_GRAN, rdesc=R.REPORT_DESC.get(report, ""))


def _freshness(db, sc):
    """When the report's companies were last pulled from Odoo (shown on the page; the time is absolute so a
    cached page stays correct, and the browser works out "N minutes ago")."""
    ps = db.query(Project).filter(Project.id.in_(sc.pids), Project.connector == "odoo").all()
    if not ps:
        return None
    last = [p.last_sync_at for p in ps]
    oldest = None if any(x is None for x in last) else min(last)
    tz = ZoneInfo(C.TIMEZONE)
    return {"iso": (oldest.isoformat() + "Z") if oldest else "",
            "hm": oldest.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz).strftime("%H:%M") if oldest else "",
            "today": sc.end >= today(), "g": sc.group["id"], "units": [{"id": p.id, "name": p.name} for p in ps],
            "error": any(p.status == "error" for p in ps)}


@app.post("/reports/refresh.json")
def report_refresh(g: str = Form(""), db=Depends(get_db), u=Depends(user)):
    """Pull the report's Odoo companies right now and wait, so the page can reload with Odoo's latest."""
    sc = _scope0(db, g, None, None, "month")
    if not sc:
        raise HTTPException(404)
    pids = [p.id for p in db.query(Project).filter(Project.id.in_(sc.pids), Project.connector == "odoo")]
    v0 = ING.DATA_VERSION["v"]
    res = {pid: sync_one_wait(pid) for pid in pids}
    ok = all(str(r).startswith("ok") for r in res.values())
    return JSONResponse({"ok": ok, "changed": ING.DATA_VERSION["v"] != v0,
                         "error": "" if ok else "؛ ".join(str(r)[:200] for r in res.values() if not str(r).startswith("ok"))})


def _sections_from_request(sc, module, report, mods):
    if report and report not in R.REPORTS:
        raise HTTPException(404)
    return R.build(sc, module=module or None, report=report or None, modules=mods or None)


def _doc_title(module, report, full):
    if report:
        return R.REPORTS[report][1]
    if module:
        return "تقرير " + R.MODULES[module]["title"]
    return "التقرير المالي والتشغيلي"


def _print_html(request, sc, sections, title, cover, charts, pdf_mode, max_rows=400):
    font_base = (C.BASE_DIR / "static" / "fonts").as_uri() + "/" if pdf_mode else "/static/fonts/"
    tz_now = datetime.now(ZoneInfo(C.TIMEZONE)).strftime("%d/%m/%Y")
    return templates.get_template("report_print.html").render(
        request=request, sc=sc, sections=sections, doc_title=title, cover=cover, charts=charts,
        S=R.summary(sc) if cover else None, gran_label=R.GRANS[sc.gran], issued=tz_now, font_base=font_base,
        pdf_mode=pdf_mode, max_rows=max_rows, landscape=False, back=f"/reports?g={sc.group['id']}")


def _fname(sc, title, ext):
    safe = re.sub(r"[^\w\u0600-\u06FF-]+", "_", f"{sc.name}_{title}_{sc.end}").strip("_")
    from urllib.parse import quote
    return f"attachment; filename=\"report.{ext}\"; filename*=UTF-8''{quote(safe)}.{ext}"


@app.get("/reports/print", response_class=HTMLResponse)
def report_print(request: Request, g: str = "", module: str = "", report: str = "", start: str = "", end: str = "",
                 gran: str = "month", cover: int = 0, charts: int = 1, db=Depends(get_db), u=Depends(user)):
    sc = _scope(db, g, start, end, gran, request.query_params.get("doc", ""))
    mods = request.query_params.getlist("m")
    full = not module and not report
    sc.max_cols = 14
    sections = _sections_from_request(sc, module, report, mods)
    if full and not mods:
        cover = 1
    if full and mods and "charts" not in request.query_params:
        charts = 0
    html = _print_html(request, sc, sections, _doc_title(module, report, full), bool(cover), bool(charts), False, 40 if full else (3000 if report else 400))
    return HTMLResponse(html)


@app.get("/reports/export.pdf")
def report_pdf(request: Request, g: str = "", module: str = "", report: str = "", start: str = "", end: str = "",
               gran: str = "month", cover: int = 0, charts: int = 1, db=Depends(get_db), u=Depends(user)):
    sc = _scope(db, g, start, end, gran, request.query_params.get("doc", ""))
    if not sc:
        raise HTTPException(404)
    ck, sig = CACHE.key_for(request, "pdf"), CACHE.sig_for(request, "pdf")
    hit = CACHE.get(ck) or CACHE.finished(sig)
    if hit:
        if request.query_params.get("warm"):
            return Response(status_code=204)
        return Response(hit[0], media_type=hit[1], headers=hit[2])
    if request.query_params.get("warm") and CACHE.JOBS.get(sig):
        return Response(status_code=204)
    mods = request.query_params.getlist("m")
    full = not module and not report
    if full and not mods:
        cover = 1
    if full and mods and "charts" not in request.query_params:
        charts = 0
    title = _doc_title(module, report, full)
    job = CACHE.JOBS.get(sig)
    if job and job["state"] == "error":
        CACHE.JOBS.pop(sig, None)
        return HTMLResponse(_wait_page(title, error=job["err"], url=str(request.url)))
    gid, doc_q, f_q = sc.group["id"], sc.doc, dict(sc.f)

    def build():
        db2 = SessionLocal()
        try:
            sc2 = _scope(db2, gid, start, end, gran, doc_q, f_q)
            sc2.max_cols = 14
            sections = _sections_from_request(sc2, module, report, mods)
            mr = 40 if full else 400
            html = _print_html(request, sc2, sections, title, bool(cover), bool(charts), True, mr)
            pdf = to_pdf(html)
            if pdf is None:
                raise RuntimeError("محرك PDF غير متوفر على السيرفر")
            return pdf, "application/pdf", {"Content-Disposition": _fname(sc2, title, "pdf")}
        finally:
            db2.close()

    CACHE.run_job(sig, ck, build)
    if request.query_params.get("warm"):
        return Response(status_code=204)
    return HTMLResponse(_wait_page(title, url=str(request.url)))


def _wait_page(title, url="", error=""):
    if error:
        body = f'<div class="t">تعذّر تجهيز الملف</div><div class="s">{error}</div><a href="{url}">إعادة المحاولة</a>'
        meta = ""
    else:
        body = (f'<div class="sp"></div><div class="t">جاري تجهيز ملف PDF</div><div class="s">{title}</div>'
                '<div class="s">الملف ينزل تلقائياً أول ما يجهز. التقارير الكبيرة تاخد دقيقة أو اثنين.</div>')
        meta = '<meta http-equiv="refresh" content="3">'
    return f"""<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">{meta}<title>تجهيز PDF</title>
<style>body{{font-family:system-ui,Tahoma,sans-serif;background:#F4F6F8;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;color:#1B2430}}
.b{{background:#fff;border-radius:14px;padding:36px 44px;text-align:center;box-shadow:0 4px 20px rgba(0,0,0,.06);max-width:440px}}
.t{{font-size:19px;font-weight:700;margin:14px 0 6px}}.s{{color:#5B6B78;font-size:14px;margin-top:6px}}
.sp{{width:42px;height:42px;border:4px solid #D6EDE8;border-top-color:#0F766E;border-radius:50%;margin:auto;animation:r 1s linear infinite}}
@keyframes r{{to{{transform:rotate(360deg)}}}}a{{display:inline-block;margin-top:14px;color:#0F766E}}</style></head>
<body><div class="b">{body}</div></body></html>"""


@app.get("/reports/item", response_class=HTMLResponse)
def report_item(request: Request, g: str = "", item: str = "", start: str = "", end: str = "", gran: str = "month",
                db=Depends(get_db), u=Depends(user)):
    sc = _scope(db, g, start, end, gran)
    if not sc or not item:
        raise HTTPException(404)
    # resolve by exact name first, otherwise by exact/partial item code
    exists = db.execute(select(Fact.id).where(Fact.project_id.in_(sc.pids), Fact.dataset.in_(["stock", "sales", "purchases", "stock_moves"]), Fact.item == item).limit(1)).scalar()
    if not exists:
        hit = db.execute(select(Fact.item).where(Fact.project_id.in_(sc.pids), Fact.dataset.in_(["stock", "sales", "purchases"]),
                                                 or_(Fact.code == item, Fact.code.ilike(f"%{item}%")), Fact.item != "").limit(1)).scalar()
        if hit:
            item = hit
    wh_rep = R.item_warehouses(sc, item)
    mv_rep = R.item_card(sc, item)
    mv_rep["info"] = None  # info chips already shown above the warehouses table
    keep = {"g": sc.group["id"], "item": item}
    from urllib.parse import urlencode
    return render(request, "report_view.html", _db=db, sc=sc,
                  sections=[("بيانات الصنف والمخازن", [wh_rep, mv_rep])],
                  heading=f"بيانات الصنف: {item}", keep=keep,
                  qs=urlencode(keep) + "&" + _qs(sc), qs_nog=_qs(sc), single=True)


@app.get("/recon/run")
def recon_run(g: str = "", db=Depends(get_db), u=Depends(user)):
    """Take today's reconciliation snapshot now (the daily job does the same at report time)."""
    try:
        _recon_daily(db)
    except Exception:
        pass
    return RedirectResponse(f"/reports/view?g={quote(g)}&report=recon_balances", status_code=303)


_COLS = {}


@app.get("/reports/columns.json")
def report_columns(request: Request, g: str = "", report: str = "", start: str = "", end: str = "", gran: str = "month",
                   db=Depends(get_db), u=Depends(user)):
    """Column names of one report, as it will be shown with the chosen filters (so the options page can offer them)."""
    from fastapi.responses import JSONResponse
    if report not in R.REPORTS:
        return JSONResponse({"cols": []})
    f = {k: v for k, v in FILTERS.get().items() if k in ("account", "branch", "warehouse", "stk_state", "low_thr", "item", "party", "qty", "cmp", "who", "user")}
    key = (g, report, start, end, gran, tuple(sorted(f.items())), ING.DATA_VERSION["v"])
    if key not in _COLS:
        sc = _scope(db, g, start, end, gran, f=f)
        if not sc:
            return JSONResponse({"cols": []})
        r = R.build(sc, report=report)[0][1][0]
        if len(_COLS) > 300:
            _COLS.clear()
        _COLS[key] = {"cols": [{"i": i, "label": c["label"], "kind": c["kind"]} for i, c in enumerate(r["columns"])],
                      "rows": len(r["rows"]), "structured": any(st in ("sub", "head", "pct") for st in (r.get("styles") or []))}
    return JSONResponse(_COLS[key])


@app.get("/reports/options.json")
def report_options(g: str = "", kind: str = "item", q: str = "", db=Depends(get_db), u=Depends(user)):
    """Choices for the options page: cash boxes, items or parties of the chosen company."""
    from fastapi.responses import JSONResponse
    sc = _scope(db, g, "", "", "month", f={})
    if not sc:
        return JSONResponse([])
    if kind == "user":   # names of the users who entered receipts or expenses (kept in the extra JSON)
        names = set()
        q_ = select(Fact.extra).where(Fact.project_id.in_(sc.pids), Fact.dataset.in_(["cash", "expenses"]),
                                     Fact.extra.like('%"المستخدم"%')).order_by(Fact.date.desc()).limit(20000)
        for (ex,) in db.execute(q_).all():
            names.add(R._user_of(ex))
        return JSONResponse(sorted(n for n in names if n != "غير محدد"))
    col_ = Fact.branch if kind in ("account", "branch", "warehouse") else Fact.item if kind == "item" else Fact.party
    base = select(col_).where(Fact.project_id.in_(sc.pids))
    if kind == "account":
        base = base.where(Fact.dataset == "cash")
    elif kind == "branch":
        base = base.where(Fact.dataset.in_(["sales", "purchases"]))
    elif kind == "warehouse":
        base = base.where(Fact.dataset.in_(["stock", "stock_moves"]))
    elif kind == "item":
        base = base.where(Fact.dataset.in_(["sales", "purchases", "stock"]))
    else:
        base = base.where(Fact.dataset.in_(["sales", "purchases", "cash", "balances"]))
    base = base.where(col_.isnot(None), col_ != "")
    if q.strip():
        base = base.where(or_(col_.ilike(f"%{q.strip()}%"), Fact.code.ilike(f"%{q.strip()}%")) if kind == "item" else col_.ilike(f"%{q.strip()}%"))
    vals = [r[0] for r in db.execute(base.distinct().order_by(col_).limit(300 if kind in ("account", "branch", "warehouse") else 40)).all()]
    return JSONResponse(vals)


_TRACK = {}


@app.get("/reports/doc", response_class=HTMLResponse)
def report_doc(request: Request, g: str = "", doc: str = "", ds: str = "", db=Depends(get_db), u=Depends(user)):
    sc = _scope(db, g, "", "", "month")
    d = R.doc_detail(sc, doc, ds) if sc and doc else None
    if not d:
        raise HTTPException(404, "المستند غير موجود")
    if d["ds"] == "cash":
        return RedirectResponse(f"/reports/voucher?g={sc.group['id']}&doc={quote(doc)}", status_code=303)
    track = None
    if d["ds"] == "purchases":
        key = (sc.group["id"], doc, ING.DATA_VERSION["v"], str(R.today()))
        track = _TRACK.get(key)
        if track is None:
            track = R.invoice_tracking(sc, doc)
            if len(_TRACK) > 200:
                _TRACK.clear()
            _TRACK[key] = track
    return render(request, "doc_view.html", _db=db, sc=sc, d=d, track=track)


@app.get("/reports/statement", response_class=HTMLResponse)
def report_statement(request: Request, g: str = "", party: str = "", start: str = "", end: str = "", gran: str = "month",
                     db=Depends(get_db), u=Depends(user)):
    sc = _scope(db, g, start, end, gran)
    if not sc or not party:
        raise HTTPException(404)
    if not start:
        sc.start = date(2000, 1, 1)
        first = db.execute(select(func.min(Fact.date)).where(Fact.project_id.in_(sc.pids), Fact.party == party)).scalar()
        sc.start = first or sc.start
    r = R.statement(sc, party)
    keep = {"g": sc.group["id"], "party": party}
    from urllib.parse import urlencode
    return render(request, "report_view.html", _db=db, sc=sc, sections=[("كشف حساب", [r])], heading=r["title"], keep=keep,
                  qs=urlencode(keep) + "&" + _qs(sc), qs_nog=_qs(sc), single=True)


ODOO_DOC_MODELS = ["account.move", "account.payment", "sale.order", "stock.picking", "purchase.order", "pos.order", "hr.expense"]


@app.get("/reports/odoo")
def report_odoo_open(g: str = "", doc: str = "", db=Depends(get_db), u=Depends(user)):
    """Open a document of the report in Odoo itself: finds it by its number in the unit's Odoo and redirects there."""
    sc = _scope0(db, g, None, None, "month")
    doc = (doc or "").split(" · ")[0].strip()
    if doc.endswith(")") and " (" in doc:          # "INV/2026/00035 (S00012)"
        doc = doc.split(" (")[0].strip()
    if not sc or not doc:
        raise HTTPException(404)
    for p in db.query(Project).filter(Project.id.in_(sc.pids), Project.connector == "odoo"):
        try:
            oc = odoo.client_for(p)
            oc.login()
            for model in ODOO_DOC_MODELS:
                if not oc.has_model(model):
                    continue
                ids = oc.kw(model, "search", domain=[("name", "=", doc)], limit=1)
                if ids:
                    base = (p.conn.get("url") or "").rstrip("/")
                    return RedirectResponse(f"{base}/odoo/{model}/{ids[0]}", status_code=303)
        except Exception:
            continue
    return HTMLResponse(f"<p dir='rtl' style='font-family:sans-serif;padding:20px'>ما لقيتش المستند «{doc}» في أودو.</p>", status_code=404)


@app.get("/reports/voucher", response_class=HTMLResponse)
def report_voucher(request: Request, g: str = "", doc: str = "", pdf: int = 0, db=Depends(get_db), u=Depends(user)):
    sc = _scope(db, g, "", "", "month")
    v = R.voucher_detail(sc, doc) if sc else None
    if not v:
        raise HTTPException(404)
    font_base = (C.BASE_DIR / "static" / "fonts").as_uri() + "/" if pdf else "/static/fonts/"
    html = templates.get_template("voucher_print.html").render(request=request, sc=sc, v=v, font_base=font_base,
                                                               pdf_mode=bool(pdf), words=R.amount_words)
    if pdf:
        data = to_pdf(html)
        if data:
            return Response(data, media_type="application/pdf",
                            headers={"Content-Disposition": _fname(sc, "اذن_" + doc, "pdf")})
    return HTMLResponse(html)


@app.get("/reports/export.xlsx")
def report_xlsx(request: Request, g: str = "", module: str = "", report: str = "", start: str = "", end: str = "",
                gran: str = "month", db=Depends(get_db), u=Depends(user)):
    sc = _scope(db, g, start, end, gran, request.query_params.get("doc", ""))
    if not sc:
        raise HTTPException(404)
    ck = CACHE.key_for(request, "xlsx")
    hit = CACHE.get(ck)
    if hit:
        return Response(hit[0], media_type=hit[1], headers=hit[2])
    mods = request.query_params.getlist("m")
    sections = _sections_from_request(sc, module, report, mods)
    title = _doc_title(module, report, not module and not report)
    data = to_xlsx(sections, sc, title)
    _audit(db, "تصدير Excel", request.session.get("user", ""), f"{sc.name} · {title}", _client_ip(request))
    mt, hdr = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", {"Content-Disposition": _fname(sc, title, "xlsx")}
    CACHE.put(ck, data, mt, hdr)
    return Response(data, media_type=mt, headers=hdr)


@app.get("/reports/export.docx")
def report_docx(request: Request, g: str = "", module: str = "", report: str = "", start: str = "", end: str = "",
                gran: str = "month", db=Depends(get_db), u=Depends(user)):
    from .report_export import to_docx
    sc = _scope(db, g, start, end, gran, request.query_params.get("doc", ""))
    if not sc:
        raise HTTPException(404)
    ck = CACHE.key_for(request, "docx")
    hit = CACHE.get(ck)
    if hit:
        return Response(hit[0], media_type=hit[1], headers=hit[2])
    sc.max_cols = 14
    sections = _sections_from_request(sc, module, report, request.query_params.getlist("m"))
    title = _doc_title(module, report, not module and not report)
    data = to_docx(sections, sc, title)
    _audit(db, "تصدير Word", request.session.get("user", ""), f"{sc.name} · {title}", _client_ip(request))
    mt = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    hdr = {"Content-Disposition": _fname(sc, title, "docx")}
    CACHE.put(ck, data, mt, hdr)
    return Response(data, media_type=mt, headers=hdr)


# ------------------------------------------------------------------ settings

@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, msg: str = "", db=Depends(get_db), u=Depends(user)):
    s = {k: get_setting(db, k) for k in ("telegram_token", "telegram_chat", "report_hour")}
    return render(request, "settings.html", _db=db, s=s, msg=msg, preview=build_summary(db), audit=load_audit(db, 100))


@app.post("/settings")
def settings_save(telegram_token: str = Form(""), telegram_chat: str = Form(""), report_hour: str = Form("23"),
                  db=Depends(get_db), u=Depends(user)):
    set_setting(db, "telegram_token", telegram_token.strip())
    set_setting(db, "telegram_chat", telegram_chat.strip())
    set_setting(db, "report_hour", report_hour.strip() or "23")
    return RedirectResponse("/settings?msg=تم الحفظ", status_code=303)


@app.post("/settings/test")
def settings_test(db=Depends(get_db), u=Depends(user)):
    ok, msg = send_telegram(db, build_summary(db))
    return RedirectResponse(f"/settings?msg={msg}", status_code=303)


# ------------------------------------------------------------------ agent API (called by MarsadAgent)

def agent_project(db, token):
    if not token:
        raise HTTPException(401, "missing token")
    p = db.query(Project).filter(Project.agent_token == token).first()
    if not p:
        raise HTTPException(401, "bad token")
    return p


@app.post("/api/agent/hello")
async def api_hello(request: Request, x_agent_token: str = Header(""), db=Depends(get_db)):
    p = agent_project(db, x_agent_token)
    body = await request.json()
    p.agent_last_seen = now()
    p.agent_info = json.dumps(body, ensure_ascii=False)[:4000]
    if body.get("db_ok") and p.status == "new":
        p.status = "connected"
    db.commit()
    tasks = (db.query(AgentTask).filter(AgentTask.project_id == p.id, AgentTask.status == "pending")
             .order_by(AgentTask.id).limit(10).all())
    out_tasks = []
    for t in tasks:
        t.status = "sent"
        out_tasks.append({"id": t.id, "kind": t.kind, "payload": json.loads(t.payload or "{}")})
    db.commit()
    maps = [{"id": m.id, "dataset": m.dataset, "sql": m.sql, "mode": m.mode,
             "watermark_field": m.watermark_field, "watermark_value": m.watermark_value}
            for m in p.mappings if m.enabled and m.sql]
    active = time.time() - LAST_UI["t"] < 600 or bool(out_tasks)
    return {"project": p.name, "interval_minutes": int(p.conn.get("interval", 30)),
            "poll_seconds": 15 if active else C.AGENT_IDLE_POLL,
            "need_schema": not p.schema_json, "mappings": maps, "tasks": out_tasks}


@app.post("/api/agent/schema")
async def api_schema(request: Request, x_agent_token: str = Header(""), db=Depends(get_db)):
    p = agent_project(db, x_agent_token)
    body = await request.json()
    p.schema_json = json.dumps(body.get("tables", []), ensure_ascii=False, default=str)
    p.agent_last_seen = now()
    db.commit()
    return {"ok": True}


@app.post("/api/agent/task_result")
async def api_task_result(request: Request, x_agent_token: str = Header(""), db=Depends(get_db)):
    p = agent_project(db, x_agent_token)
    body = await request.json()
    t = db.get(AgentTask, int(body.get("id", 0)))
    if not t or t.project_id != p.id:
        raise HTTPException(404)
    t.status = "done" if body.get("ok") else "error"
    t.result = json.dumps({"ok": body.get("ok"), "error": body.get("error"), "data": body.get("data")},
                          ensure_ascii=False, default=str)[:2_000_000]
    t.finished_at = now()
    db.commit()
    return {"ok": True}


def _max_wm(vals):
    try:
        return str(max(vals, key=lambda v: float(v)))
    except ValueError:
        return max(vals)


@app.post("/api/agent/push")
async def api_push(request: Request, x_agent_token: str = Header(""), db=Depends(get_db)):
    p = agent_project(db, x_agent_token)
    body = await request.json()
    m = db.get(Mapping, int(body.get("mapping_id", 0)))
    if not m or m.project_id != p.id:
        raise HTTPException(404, "mapping not found")
    rows = body.get("rows") or []
    replace = bool(body.get("replace"))
    last = bool(body.get("last_chunk", True))
    if replace or m.mode == "full" or (p.id, m.dataset, m.id) in ING._SESS:
        n, _written, _removed = ING.sync_chunk(db, p.id, m.dataset, rows, m.id, first=replace, last=last)
    else:
        n = upsert(db, p.id, m.dataset, rows)
    wf = (m.watermark_field or "").lower()
    if m.mode == "incremental" and wf:
        vals = [str(r.get(wf) or r.get(m.watermark_field) or "") for r in rows]
        vals = [v for v in vals if v and v != "None"]
        if vals:
            m.watermark_value = _max_wm(vals + ([m.watermark_value] if m.watermark_value else []))[:60]
    if body.get("last_chunk", True):
        m.last_rows = int(body.get("total_rows", n))
        m.last_run = now()
        m.last_error = ""
        log(db, p.id, m.dataset, m.last_rows, True, "وكيل المزامنة")
    p.last_sync_at, p.agent_last_seen, p.status, p.last_error = now(), now(), "connected", ""
    db.commit()
    return {"ok": True, "rows": n, "watermark": m.watermark_value}


@app.post("/api/agent/error")
async def api_error(request: Request, x_agent_token: str = Header(""), db=Depends(get_db)):
    p = agent_project(db, x_agent_token)
    body = await request.json()
    msg = str(body.get("error", ""))[:2000]
    mid = body.get("mapping_id")
    if mid:
        m = db.get(Mapping, int(mid))
        if m and m.project_id == p.id:
            m.last_error, m.last_run = msg, now()
    p.last_error = msg
    p.agent_last_seen = now()
    db.commit()
    log(db, p.id, body.get("dataset", ""), 0, False, msg)
    return {"ok": True}
