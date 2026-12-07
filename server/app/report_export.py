"""Rendering helpers for reports: number formats, SVG charts, Excel and PDF."""
import io
from datetime import date, datetime
from html import escape

from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .config import BASE_DIR

COLORS = ["#2F5D8A", "#E07B39", "#0F766E", "#9A3412", "#6B7A86"]


# ------------------------------------------------------------------ formats

def fmt(v, kind):
    if v is None or v == "":
        return ""
    if kind == "text":
        return str(v)
    if kind == "date":
        if isinstance(v, (date, datetime)):
            return v.strftime("%d/%m/%Y")
        return str(v)[:10]
    if kind == "pct":
        try:
            return f"{float(v) * 100:.1f}%"
        except Exception:
            return ""
    try:
        n = float(v)
    except Exception:
        return str(v)
    if kind == "int":
        return f"{n:,.0f}"
    if kind == "rate":
        return f"{n:,.4f}".rstrip("0").rstrip(".")
    s = f"{abs(n):,.0f}"
    return f"({s})" if n < 0 else s


def col_widths(columns):
    """Relative column widths (percent) so wide tables always fit the printed page."""
    w = []
    first_text = True
    for c in columns:
        k, lab = c.get("kind"), c.get("label", "")
        if lab == "#":
            x = 0.55
        elif k == "text":
            if lab in ("البيان", "الصنف", "المورد / الطرف", "الطرف", "الزبون", "الدائن", "البند") or first_text:
                x = 3.2
            else:
                x = 1.8
            first_text = False
        elif k == "date":
            x = 1.35
        elif k in ("int", "pct", "rate"):
            x = 1.0
        else:
            x = 1.55
        w.append(x)
    t = sum(w) or 1
    return [round(x * 100 / t, 2) for x in w]


def density(columns):
    n = len(columns)
    return "d3" if n >= 12 else "d2" if n >= 9 else "d1" if n >= 7 else ""


def short(n):
    n = float(n or 0)
    a = abs(n)
    if a >= 1e6:
        return f"{n / 1e6:.2f}M"
    if a >= 1e3:
        return f"{n / 1e3:.0f}K"
    return f"{n:.0f}"


# ------------------------------------------------------------------ SVG charts (work in browser and in WeasyPrint)

def svg_chart(chart, width=700, height=230):
    if not chart or not chart.get("labels"):
        return ""
    if chart.get("type") == "hbar":
        return _hbar(chart, width)
    named = [s for s in chart["series"] if s.get("name")]
    legend = "".join(
        f'<span style="display:inline-block;margin-left:14px"><span style="display:inline-block;width:9px;height:9px;'
        f'background:{COLORS[j % len(COLORS)]};border-radius:2px;margin-left:5px"></span>{escape(s["name"])}</span>'
        for j, s in enumerate(chart["series"]) if s.get("name"))
    lg = f'<div style="font-size:8.5pt;color:#3D4B57;margin-bottom:2px">{legend}</div>' if named else ""
    return lg + _bars(chart, width, height)


def _bars(chart, W, H):
    labels, series = chart["labels"], chart["series"]
    n, m = len(labels), len(series)
    vals = [v for s in series for v in s["values"] if v is not None]
    mx = max([v for v in vals] + [1])
    mn = min([v for v in vals] + [0])
    top, bottom, left, right = 22, 34, 8, 8
    ph = H - top - bottom
    rng = (mx - mn) or 1
    zero = top + ph * mx / rng
    slot = (W - left - right) / max(n, 1)
    bw = max(min(slot * 0.8 / m, 34), 2)
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="100%">']
    for g in range(5):
        y = top + ph * g / 4
        out.append(f'<line x1="{left}" x2="{W - right}" y1="{y:.1f}" y2="{y:.1f}" stroke="#EEF1F4" stroke-width="1"/>')
    out.append(f'<line x1="{left}" x2="{W - right}" y1="{zero:.1f}" y2="{zero:.1f}" stroke="#AEB9C2" stroke-width="1"/>')
    show_vals = n * m <= 16
    step = max(1, -(-n * 62 // W))
    for i, lab in enumerate(labels):
        x0 = left + slot * i + (slot - bw * m) / 2
        for j, s in enumerate(series):
            v = s["values"][i] or 0
            h = abs(v) / rng * ph
            y = zero - h if v >= 0 else zero
            c = COLORS[j % len(COLORS)]
            out.append(f'<rect x="{x0 + j * bw:.1f}" y="{y:.1f}" width="{bw - 1:.1f}" height="{max(h, 0.5):.1f}" fill="{c}" rx="1.5"/>')
            if show_vals and v:
                out.append(f'<text x="{x0 + j * bw + bw / 2:.1f}" y="{(y - 3) if v >= 0 else (y + h + 10):.1f}" font-size="9" text-anchor="middle" fill="{c}">{escape(short(v))}</text>')
        if i % step == 0:
            out.append(f'<text x="{left + slot * i + slot / 2:.1f}" y="{H - bottom + 14}" font-size="10" text-anchor="middle" fill="#5B6B78">{escape(str(lab))}</text>')
    out.append("</svg>")
    return "".join(out)


def _hbar(chart, W):
    """Horizontal bars as HTML (Arabic labels shape correctly in both browser and PDF)."""
    labels = chart["labels"]
    vals = chart["series"][0]["values"]
    mx = max([abs(v or 0) for v in vals] + [1])
    out = ['<table style="width:100%;border-collapse:collapse;font-size:8.5pt">']
    for lab, v in zip(labels, vals):
        lab = str(lab)
        lab = lab if len(lab) <= 34 else lab[:33] + "…"
        w = abs(v or 0) / mx * 100
        c = COLORS[0] if (v or 0) >= 0 else COLORS[3]
        out.append(f'<tr><td style="width:34%;padding:1.5px 4px;border:none;white-space:nowrap">{escape(lab)}</td>'
                   f'<td style="padding:1.5px 4px;border:none"><div style="background:{c};height:10px;border-radius:2px;width:{max(w, 0.5):.1f}%"></div></td>'
                   f'<td style="width:14%;padding:1.5px 4px;border:none;text-align:left;direction:ltr;white-space:nowrap">{escape(fmt(v, "money"))}</td></tr>')
    out.append("</table>")
    return "".join(out)


# ------------------------------------------------------------------ Excel

HEAD_FILL = PatternFill("solid", fgColor="13202B")
SUB_FILL = PatternFill("solid", fgColor="F2F6F9")
TOT_FILL = PatternFill("solid", fgColor="E3F4EF")
THIN = Side(style="thin", color="D5DBE0")
NUMFMT = {"money": '#,##0;(#,##0);"-"', "int": '#,##0', "pct": '0.0%', "date": 'dd/mm/yyyy', "rate": '0.0000'}


def _sheet_name(t, used):
    bad = '[]:*?/\\'
    s = "".join(ch for ch in t if ch not in bad)[:31] or "تقرير"
    base, i = s, 2
    while s in used:
        s = f"{base[:28]} {i}"
        i += 1
    used.add(s)
    return s


def to_xlsx(sections, scope, title):
    wb = Workbook()
    wb.remove(wb.active)
    used = set()
    font = "Arial"
    for _mod, reps in sections:
        for r in reps:
            ws = wb.create_sheet(_sheet_name(r["title"], used))
            ws.sheet_view.rightToLeft = True
            cols = r["columns"]
            ws.cell(1, 1, r["title"]).font = Font(name=font, size=14, bold=True)
            ws.cell(2, 1, f"{scope.name} · {r['subtitle']}").font = Font(name=font, size=10, color="5B6B78")
            hr = 4
            for j, c in enumerate(cols, 1):
                cell = ws.cell(hr, j, c["label"])
                cell.font = Font(name=font, bold=True, color="FFFFFF")
                cell.fill = HEAD_FILL
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            styles = r.get("styles") or []
            for i, row in enumerate(r["rows"]):
                st = styles[i] if i < len(styles) else ""
                for j, c in enumerate(cols, 1):
                    v = row[j - 1] if j - 1 < len(row) else None
                    kind = "pct" if st == "pct" and j > 1 else c["kind"]
                    if isinstance(v, datetime):
                        v = v.date()
                    if kind == "date" and isinstance(v, str):
                        try:
                            v = date.fromisoformat(v[:10])
                        except ValueError:
                            pass
                    cell = ws.cell(hr + 1 + i, j, v)
                    cell.font = Font(name=font, bold=st in ("sub", "total", "head"))
                    cell.border = Border(bottom=THIN)
                    if kind in NUMFMT:
                        cell.number_format = NUMFMT[kind]
                    if st == "sub":
                        cell.fill = SUB_FILL
                    elif st == "total":
                        cell.fill = TOT_FILL
            last = hr + len(r["rows"])
            if r.get("total"):
                last += 1
                for j, c in enumerate(cols, 1):
                    v = r["total"][j - 1] if j - 1 < len(r["total"]) else None
                    cell = ws.cell(last, j, v)
                    cell.font = Font(name=font, bold=True)
                    cell.fill = TOT_FILL
                    if c["kind"] in NUMFMT:
                        cell.number_format = NUMFMT[c["kind"]]
            for j, c in enumerate(cols, 1):
                w = 34 if (c["kind"] == "text" and j <= 2) else (6 if c["label"] == "#" else 15)
                ws.column_dimensions[get_column_letter(j)].width = w
            ws.freeze_panes = ws.cell(hr + 1, 2)
            for k, note in enumerate(r.get("notes") or []):
                ws.cell(last + 2 + k, 1, note).font = Font(name=font, italic=True, color="6B7A86")
            ch = r.get("chart")
            # native Excel chart for period reports (first column = period, numeric series columns)
            if ch and ch.get("type") == "bar" and r["key"].split("_")[0] in ("sales", "purchases", "cash") and len(r["rows"]) > 1:
                bc = BarChart()
                bc.type = "col"
                bc.title = r["title"]
                bc.height, bc.width = 7.5, 18
                bc.roundedCorners = False
                idx = {"sales": [5, 7], "purchases": [3], "cash": [2, 3]}[r["key"].split("_")[0]]
                for ci in idx:
                    bc.add_data(Reference(ws, min_col=ci, min_row=hr, max_row=hr + len(r["rows"])), titles_from_data=True)
                bc.set_categories(Reference(ws, min_col=1, min_row=hr + 1, max_row=hr + len(r["rows"])))
                bc.x_axis.delete = False
                bc.y_axis.delete = False
                bc.legend.overlay = False
                bc.title.overlay = False
                ws.add_chart(bc, ws.cell(last + 4, 1).coordinate)
    if not wb.sheetnames:
        wb.create_sheet("فارغ")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ------------------------------------------------------------------ PDF

FONT_DIR = BASE_DIR / "static" / "fonts"


def to_pdf(html):
    """Return PDF bytes, or None when WeasyPrint is not available on this server."""
    try:
        from weasyprint import HTML
    except Exception:
        return None
    return HTML(string=html, base_url=str(BASE_DIR / "static")).write_pdf()
