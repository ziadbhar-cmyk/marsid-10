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

def has_millimes(n):
    """True when an amount has a fraction of a dinar (ignoring float noise), so it is shown to the millime."""
    try:
        n = float(n)
    except Exception:
        return False
    return abs(n - round(n)) >= 0.0005


def money_text(n):
    """1,234 for whole dinars, 1,234.250 when there are millimes (like Odoo shows them)."""
    n = float(n)
    return f"{n:,.3f}" if has_millimes(n) else f"{n:,.0f}"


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
    s = money_text(abs(n))
    return f"({s})" if n < 0 and s.strip("0.,") else s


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

HEAD_FILL = PatternFill("solid", fgColor="6B4763")
SUB_FILL = PatternFill("solid", fgColor="F2F6F9")
TOT_FILL = PatternFill("solid", fgColor="E3F4EF")
THIN = Side(style="thin", color="D5DBE0")
MONEY_MILLIMES = '#,##0.000;(#,##0.000);"-"'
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
                        cell.number_format = MONEY_MILLIMES if kind == "money" and has_millimes(v) else NUMFMT[kind]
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
                        cell.number_format = MONEY_MILLIMES if c["kind"] == "money" and has_millimes(v) else NUMFMT[c["kind"]]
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


# ------------------------------------------------------------------ Word

def to_docx(sections, scope, title):
    """Word file of the same reports: right-to-left, one table per report, landscape for wide tables."""
    from docx import Document
    from docx.enum.section import WD_ORIENT
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt, RGBColor

    FONT = "Arial"
    doc = Document()
    st = doc.styles["Normal"]
    st.font.name, st.font.size = FONT, Pt(9.5)
    st.element.rPr.rFonts.set(qn("w:cs"), FONT)
    st.element.rPr.rFonts.set(qn("w:eastAsia"), FONT)
    szcs = OxmlElement("w:szCs"); szcs.set(qn("w:val"), "19"); st.element.rPr.append(szcs)

    def rtl_par(p, align=WD_ALIGN_PARAGRAPH.RIGHT):
        ppr = p._p.get_or_add_pPr()
        b = OxmlElement("w:bidi"); b.set(qn("w:val"), "1"); ppr.append(b)
        p.alignment = align
        p.paragraph_format.space_after = Pt(2)
        return p

    def run(p, text, bold=False, size=None, color=None):
        r = p.add_run(text)
        rpr = r._r.get_or_add_rPr()
        x = OxmlElement("w:rtl"); x.set(qn("w:val"), "1"); rpr.append(x)
        r.bold = bold
        if bold:
            bcs = OxmlElement("w:bCs"); rpr.append(bcs)
        if size:
            r.font.size = Pt(size)
            s2 = OxmlElement("w:szCs"); s2.set(qn("w:val"), str(int(size * 2))); rpr.append(s2)
        if color:
            r.font.color.rgb = RGBColor.from_string(color)
        r.font.name = FONT
        r._r.rPr.rFonts.set(qn("w:cs"), FONT)
        return r

    def shade(cell, hex_):
        tcpr = cell._tc.get_or_add_tcPr()
        sh = OxmlElement("w:shd"); sh.set(qn("w:val"), "clear"); sh.set(qn("w:color"), "auto"); sh.set(qn("w:fill"), hex_)
        tcpr.append(sh)

    def set_orient(sec, wide):
        sec.orientation = WD_ORIENT.LANDSCAPE if wide else WD_ORIENT.PORTRAIT
        w, h = Cm(29.7), Cm(21.0)
        sec.page_width, sec.page_height = (w, h) if wide else (h, w)
        sec.left_margin = sec.right_margin = Cm(1.3)
        sec.top_margin = sec.bottom_margin = Cm(1.3)

    first = True
    reps = [r for _m, rs in sections for r in rs]
    wide_any = any(len(r["columns"]) >= 8 for r in reps)
    set_orient(doc.sections[0], wide_any and len(reps) == 1)
    p = rtl_par(doc.add_paragraph()); run(p, reps[0]["title"] if len(reps) == 1 else title, True, 16, "6B4763")
    p = rtl_par(doc.add_paragraph()); run(p, scope.name, False, 10, "5B6B78")
    for r in reps:
        if not first and len(reps) > 1:
            from docx.enum.section import WD_SECTION
            sec = doc.add_section(WD_SECTION.NEW_PAGE)
            set_orient(sec, len(r["columns"]) >= 8)
        first = False
        if len(reps) > 1:
            p = rtl_par(doc.add_paragraph()); run(p, r["title"], True, 13, "1D2B36")
        p = rtl_par(doc.add_paragraph()); run(p, r.get("subtitle") or "", False, 9, "5B6B78")
        cols = r["columns"]
        rows = r["rows"][:3000]
        tot = r.get("total")
        t = doc.add_table(rows=1 + len(rows) + (1 if tot else 0), cols=len(cols))
        t.style = "Table Grid"
        t.alignment = WD_TABLE_ALIGNMENT.CENTER
        tblpr = t._tbl.tblPr
        bv = OxmlElement("w:bidiVisual"); bv.set(qn("w:val"), "1"); tblpr.append(bv)
        widths = col_widths(cols)
        for j, c in enumerate(cols):
            cell = t.rows[0].cells[j]
            shade(cell, "6B4763")
            p = rtl_par(cell.paragraphs[0], WD_ALIGN_PARAGRAPH.CENTER); run(p, c["label"], True, 9, "FFFFFF")
        styles = r.get("styles") or []
        for i, row in enumerate(rows, 1):
            stl = styles[i - 1] if i - 1 < len(styles) else ""
            for j, c in enumerate(cols):
                v = row[j] if j < len(row) else None
                kind = "pct" if stl == "pct" and j > 0 else c["kind"]
                cell = t.rows[i].cells[j]
                al = WD_ALIGN_PARAGRAPH.RIGHT if c["kind"] == "text" else WD_ALIGN_PARAGRAPH.CENTER
                p = rtl_par(cell.paragraphs[0], al); run(p, fmt(v, kind), stl in ("sub", "total", "head"), 8.5)
                if stl in ("sub", "total"):
                    shade(cell, "E3F4EF" if stl == "total" else "F2F6F9")
                elif stl == "warn":
                    shade(cell, "FDECEA")
        if tot:
            k = len(rows) + 1
            for j, c in enumerate(cols):
                v = tot[j] if j < len(tot) else None
                cell = t.rows[k].cells[j]
                shade(cell, "E3F4EF")
                p = rtl_par(cell.paragraphs[0], WD_ALIGN_PARAGRAPH.RIGHT if c["kind"] == "text" else WD_ALIGN_PARAGRAPH.CENTER)
                run(p, fmt(v, c["kind"]) if not isinstance(v, str) else v, True, 8.5)
        tw = 26.5 if len(cols) >= 8 else 18.0
        tot_w = sum(widths) or 1
        t.autofit = False
        lay = OxmlElement("w:tblLayout"); lay.set(qn("w:type"), "fixed"); tblpr.append(lay)
        grid = t._tbl.tblGrid
        for j, gc in enumerate(grid.findall(qn("w:gridCol"))):
            gc.set(qn("w:w"), str(int(Cm(tw * widths[j] / tot_w).twips)))
        for j, wgt in enumerate(widths):
            for rr in t.rows:
                rr.cells[j].width = Cm(tw * wgt / tot_w)
        if len(r["rows"]) > 3000:
            p = rtl_par(doc.add_paragraph()); run(p, f"معروض أول 3000 سطر من {len(r['rows'])}. للكل استعمل Excel.", False, 8, "A15C00")
        for note in r.get("notes") or []:
            p = rtl_par(doc.add_paragraph()); run(p, "• " + note, False, 8.5, "6B7A86")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
