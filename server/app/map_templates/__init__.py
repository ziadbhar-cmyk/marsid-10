"""Ready-made data mappings per source system.

A template is a set of SELECT queries (one per dataset) written once for a system,
then applied to any new project that uses the same system in one click.
Built-in templates live in folders next to this file (one .sql file per dataset);
templates saved from the UI are stored in the settings table.
"""
import json
from pathlib import Path

from ..datasets import DATASETS
from ..db import get_setting, set_setting

HERE = Path(__file__).parent

BUILTIN = {
    "abughris": {"label": "أبو غريس 2024 (SQL Server)", "engine": "sqlserver",
                 "note": "قاعدة أبو غريس: فواتير البيع والشراء والمرتجعات، القبض والصرف، الخزائن، المخزون وحركته، الأرصدة."},
    "opera": {"label": "Opera POS (SQL Server)", "engine": "sqlserver",
              "note": "Opera POS: فواتير البيع والمرتجعات بطريقة الدفع، المشتريات، المخزون لكل مخزن وحركته، "
                      "والخزائن والمصاريف والأرصدة من دفتر الأستاذ (القيود المرحّلة)."},
}


def _builtin_maps(key):
    folder = HERE / key
    maps = {}
    for f in sorted(folder.glob("*.sql")):
        ds = f.stem
        if ds in DATASETS:
            maps[ds] = {"sql": f.read_text(encoding="utf-8"), "mode": "full"}
    return maps


def user_templates(db):
    try:
        return json.loads(get_setting(db, "map_templates", "{}") or "{}")
    except Exception:
        return {}


def all_templates(db):
    out = {k: dict(v, builtin=True) for k, v in BUILTIN.items()}
    for k, v in user_templates(db).items():
        out[k] = dict(v, builtin=False)
    return out


def get_maps(db, key):
    if key in BUILTIN:
        return _builtin_maps(key)
    t = user_templates(db).get(key)
    return (t or {}).get("maps", {})


def save_user_template(db, key, label, engine, maps, note=""):
    ts = user_templates(db)
    ts[key] = {"label": label, "engine": engine, "note": note, "maps": maps}
    set_setting(db, "map_templates", json.dumps(ts, ensure_ascii=False))


def delete_user_template(db, key):
    ts = user_templates(db)
    ts.pop(key, None)
    set_setting(db, "map_templates", json.dumps(ts, ensure_ascii=False))
