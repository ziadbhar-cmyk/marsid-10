from collections import defaultdict
"""Turn rows (dicts using the unified field names) into Fact records."""
import hashlib
from datetime import date, datetime

from sqlalchemy import delete, select

from .datasets import DATASETS
from .db import Fact, now

DATE_FORMATS = ["%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%d/%m/%Y",
                "%d/%m/%Y %H:%M:%S", "%d-%m-%Y", "%Y/%m/%d", "%m/%d/%Y", "%d.%m.%Y"]


def parse_date(v):
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, (int, float)):  # Excel serial number
        try:
            from datetime import timedelta
            return (datetime(1899, 12, 30) + timedelta(days=float(v))).date()
        except Exception:
            return None
    s = str(v).strip()
    s = s.replace("Z", "")
    if len(s) > 19 and s[:4].isdigit():   # 2026-11-15 10:20:30.123 -> trim fraction
        s = s[:19]
    for f in DATE_FORMATS:
        try:
            return datetime.strptime(s, f).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s).date()
    except Exception:
        return None


def parse_num(v):
    if v is None or v == "":
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "").replace("٬", "").replace("٫", ".")
    arabic = "٠١٢٣٤٥٦٧٨٩"
    s = "".join(str(arabic.index(c)) if c in arabic else c for c in s)
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    try:
        n = float(s)
    except ValueError:
        return 0.0
    return -n if neg else n


def _txt(v, n=250):
    if v is None:
        return ""
    return str(v).strip()[:n]


def make_uid(dataset, row):
    if row.get("uid") not in (None, ""):
        raw = str(row["uid"])
    else:
        keys = DATASETS[dataset]["key"]
        raw = "|".join(_txt(row.get(k)) for k in keys)
        if not raw.strip("|"):
            raw = "|".join(f"{k}={row[k]}" for k in sorted(row))
    return hashlib.sha1(f"{dataset}|{raw}".encode()).hexdigest()


def row_to_fact(project_id, dataset, row):
    spec = DATASETS[dataset]["fields"]
    lower = {str(k).lower(): v for k, v in row.items()}
    vals = {}
    for field, (col, _label, _req) in spec.items():
        v = lower.get(field)
        if col == "date":
            vals[col] = parse_date(v)
        elif col in ("qty", "amount"):
            vals[col] = parse_num(v)
        elif col == "code":
            vals[col] = _txt(v, 80) or None
        elif col in ("amount2", "fx", "rate"):
            vals[col] = None if v in (None, "") else parse_num(v)
        else:
            vals[col] = _txt(v, 300 if col == "item" else (20 if col == "currency" else 250))
    if "doc" in vals:
        vals["doc"] = vals["doc"][:120]
    # any column named x_<label> is kept as an extra attribute shown on documents and item pages
    ext = {str(k)[2:].strip(): v for k, v in row.items() if str(k).lower().startswith("x_") and v not in (None, "") and str(v).strip() not in ("", "N/A")}
    if ext:
        import json as _json
        vals["extra"] = _json.dumps({k: (v if isinstance(v, (int, float)) else str(v).strip()) for k, v in ext.items()},
                                    ensure_ascii=False, default=str)[:4000]
    fp = hashlib.sha1(repr(sorted((k, str(v)) for k, v in vals.items())).encode()).hexdigest()
    return Fact(project_id=project_id, dataset=dataset, uid=make_uid(dataset, lower), h=fp,
                synced_at=now(), **vals)


def upsert(db, project_id, dataset, rows, replace=False):
    """Insert rows; same uid overwrites. replace=True wipes the dataset first."""
    if dataset not in DATASETS:
        raise ValueError(f"unknown dataset {dataset}")
    if replace:
        db.execute(delete(Fact).where(Fact.project_id == project_id, Fact.dataset == dataset))
    facts = {}
    for r in rows:
        f = row_to_fact(project_id, dataset, r)
        facts[f.uid] = f          # last one wins inside the batch
    if not replace and facts:
        uids = list(facts)
        for i in range(0, len(uids), 500):
            db.execute(delete(Fact).where(Fact.project_id == project_id, Fact.dataset == dataset,
                                          Fact.uid.in_(uids[i:i + 500])))
    db.add_all(facts.values())
    db.commit()
    bump()
    return len(facts)


# ------------------------------------------------------------------ change-only sync
# A full sync arrives in chunks. Instead of wiping the dataset and writing everything again,
# compare every row with what is stored: insert new rows, rewrite changed rows, and at the
# last chunk delete rows that disappeared. Unchanged data costs no writes, and readers never
# see a half-empty dataset in the middle of a sync.

_SESS = {}
DATA_VERSION = {"v": 0}


def bump():
    DATA_VERSION["v"] += 1


def sync_chunk(db, project_id, dataset, rows, key, first, last):
    """Returns (rows received, rows written, rows deleted)."""
    if dataset not in DATASETS:
        raise ValueError(f"unknown dataset {dataset}")
    sk = (project_id, dataset, key)
    if first:
        existing = defaultdict(list)
        for fid, uid, h in db.execute(select(Fact.id, Fact.uid, Fact.h).where(
                Fact.project_id == project_id, Fact.dataset == dataset)):
            existing[uid].append((fid, h))
        _SESS[sk] = {"existing": existing, "seen": set()}
    sess = _SESS.get(sk)
    if sess is None:            # server restarted in the middle of a sync: plain upsert, no deletions
        n = upsert(db, project_id, dataset, rows)
        if n:
            bump()
        return n, n, 0
    facts = {}
    for r in rows:
        f = row_to_fact(project_id, dataset, r)
        facts[f.uid] = f
    ex, seen = sess["existing"], sess["seen"]
    drop, add = [], []
    for uid, f in facts.items():
        seen.add(uid)
        old = ex.get(uid)
        if old and len(old) == 1 and old[0][1] == f.h:
            continue
        drop += [fid for fid, _ in (old or [])]
        ex[uid] = []
        add.append(f)
    removed = 0
    if last:
        gone = [fid for uid, lst in ex.items() if uid not in seen for fid, _ in lst]
        removed = len(gone)
        drop += gone
        _SESS.pop(sk, None)
    for i in range(0, len(drop), 500):
        db.execute(delete(Fact).where(Fact.id.in_(drop[i:i + 500])))
    if add:
        db.add_all(add)
    db.commit()
    if add or drop:
        bump()
    return len(facts), len(add), removed
