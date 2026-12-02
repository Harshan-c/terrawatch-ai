"""Render TerraWatch AI JSON reports as human-readable PDF documents.

The renderer consumes the exact ``report`` dict produced by ``/analyze`` and
never invents values: sections are only emitted when the matching data exists.
Any keys it does not explicitly lay out are still rendered generically in an
"Other report data" section so no information is dropped.
"""
import base64
import hashlib
import io
import json
import os
from datetime import datetime, timezone
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    CondPageBreak, Image, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate,
    Spacer, Table, TableStyle,
)

APP_NAME = "TerraWatch AI"
REPORT_TITLE = "Satellite Change Detection Report"

BRAND_DARK = colors.HexColor("#091523")
BRAND_ACCENT = colors.HexColor("#b8f36b")
TEXT_MUTED = colors.HexColor("#5b6b7d")
TABLE_HEAD = colors.HexColor("#17293a")
TABLE_STRIPE = colors.HexColor("#f3f6f9")
GRID = colors.HexColor("#d5dde6")
WARN_BG = colors.HexColor("#fff7e6")
WARN_BORDER = colors.HexColor("#e9ba67")

PAGE_W, PAGE_H = A4
MARGIN = 18 * mm
CONTENT_W = PAGE_W - 2 * MARGIN

# Friendlier labels for known keys; anything else is title-cased automatically.
LABELS = {
    "exg": "ExG",
    "pct": "%",
    "id": "ID",
    "url": "URL",
    "x": "X",
    "y": "Y",
}


# --------------------------------------------------------------------------- #
# Fonts: prefer a Unicode TTF so special characters render; fall back safely.
# --------------------------------------------------------------------------- #
def _register_fonts():
    candidates = [
        ("DejaVuSans", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        ("Arial", os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "arial.ttf"),
         os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "arialbd.ttf")),
        ("Arial", "/Library/Fonts/Arial.ttf", "/Library/Fonts/Arial Bold.ttf"),
    ]
    for name, regular, bold in candidates:
        if os.path.isfile(regular) and os.path.isfile(bold):
            try:
                pdfmetrics.registerFont(TTFont(f"{name}-TW", regular))
                pdfmetrics.registerFont(TTFont(f"{name}-TW-Bold", bold))
                pdfmetrics.registerFontFamily(
                    f"{name}-TW", normal=f"{name}-TW", bold=f"{name}-TW-Bold",
                    italic=f"{name}-TW", boldItalic=f"{name}-TW-Bold",
                )
                return f"{name}-TW", f"{name}-TW-Bold"
            except Exception:  # pragma: no cover - corrupt/unsupported font file
                continue
    return "Helvetica", "Helvetica-Bold"


FONT, FONT_BOLD = _register_fonts()


def _styles():
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle("TWTitle", parent=base["Title"], fontName=FONT_BOLD,
                                fontSize=20, leading=24, alignment=TA_LEFT,
                                textColor=BRAND_DARK, spaceAfter=4),
        "subtitle": ParagraphStyle("TWSub", parent=base["Normal"], fontName=FONT,
                                   fontSize=9.5, leading=13, textColor=TEXT_MUTED),
        "h1": ParagraphStyle("TWH1", parent=base["Heading1"], fontName=FONT_BOLD,
                             fontSize=13.5, leading=17, textColor=BRAND_DARK,
                             spaceBefore=14, spaceAfter=6),
        "h2": ParagraphStyle("TWH2", parent=base["Heading2"], fontName=FONT_BOLD,
                             fontSize=10.5, leading=14, textColor=TABLE_HEAD,
                             spaceBefore=8, spaceAfter=4),
        "body": ParagraphStyle("TWBody", parent=base["Normal"], fontName=FONT,
                               fontSize=9.5, leading=13.5, splitLongWords=1),
        "cell": ParagraphStyle("TWCell", parent=base["Normal"], fontName=FONT,
                               fontSize=8.5, leading=11, splitLongWords=1),
        "cell_bold": ParagraphStyle("TWCellB", parent=base["Normal"], fontName=FONT_BOLD,
                                    fontSize=8.5, leading=11, splitLongWords=1),
        "cell_head": ParagraphStyle("TWCellH", parent=base["Normal"], fontName=FONT_BOLD,
                                    fontSize=8.5, leading=11, textColor=colors.white,
                                    splitLongWords=1),
        "bullet": ParagraphStyle("TWBullet", parent=base["Normal"], fontName=FONT,
                                 fontSize=9.5, leading=13.5, leftIndent=12,
                                 bulletIndent=2, splitLongWords=1),
    }


S = _styles()


# --------------------------------------------------------------------------- #
# Value formatting helpers
# --------------------------------------------------------------------------- #
def humanize_key(key):
    words = str(key).replace("-", "_").split("_")
    out = []
    for w in words:
        if not w:
            continue
        low = w.lower()
        out.append(LABELS.get(low, w if w.isupper() else w.capitalize()))
    return " ".join(out) or str(key)


def _parse_datetime(value):
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def format_datetime(dt):
    if dt.tzinfo is not None:
        return dt.strftime("%d %b %Y, %H:%M:%S %Z").replace("UTC+00:00", "UTC")
    return dt.strftime("%d %b %Y, %H:%M:%S")


def format_scalar(value, key=None):
    if value is None:
        return "Not available"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        text = f"{value:,.3f}".rstrip("0").rstrip(".")
        if key and str(key).endswith("percentage"):
            text += " %"
        return text
    dt = _parse_datetime(value)
    if dt is not None:
        return format_datetime(dt)
    return str(value)


def P(text, style="body"):
    return Paragraph(escape(str(text)), S[style])


def _is_scalar(v):
    return v is None or isinstance(v, (str, int, float, bool))


def _is_point(v):
    return isinstance(v, (list, tuple)) and len(v) in (2, 3) and all(
        isinstance(n, (int, float)) and not isinstance(n, bool) for n in v)


def _inline(value, key=None):
    """Short readable text for values placed inside a table cell."""
    if _is_scalar(value):
        return format_scalar(value, key)
    if _is_point(value):
        return "(" + ", ".join(format_scalar(n) for n in value) + ")"
    if isinstance(value, (list, tuple)):
        if all(_is_scalar(v) or _is_point(v) for v in value):
            return "; ".join(_inline(v) for v in value) if value else "None"
    if isinstance(value, dict) and all(_is_scalar(v) for v in value.values()):
        return "; ".join(f"{humanize_key(k)}: {format_scalar(v, k)}" for k, v in value.items())
    return None


def _deep_text(value, key=None, depth=0):
    """Readable text for arbitrarily nested values (used inside table cells)."""
    if _is_scalar(value) or _is_point(value):
        return _inline(value, key)
    wrap = (lambda s: f"({s})") if depth else (lambda s: s)
    if isinstance(value, dict):
        if not value:
            return "None"
        return wrap("; ".join(f"{humanize_key(k)}: {_deep_text(v, k, depth + 1)}"
                              for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        if not value:
            return "None"
        return wrap("; ".join(_deep_text(v, None, depth + 1) for v in value))
    return str(value)


# --------------------------------------------------------------------------- #
# Table builders
# --------------------------------------------------------------------------- #
def _base_table_style(header=True):
    cmds = [
        ("GRID", (0, 0), (-1, -1), 0.5, GRID),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("ROWBACKGROUNDS", (0, 1 if header else 0), (-1, -1), [colors.white, TABLE_STRIPE]),
    ]
    if header:
        cmds.append(("BACKGROUND", (0, 0), (-1, 0), TABLE_HEAD))
    return TableStyle(cmds)


def key_value_table(pairs, label_width=0.36):
    """pairs: list of (label, value_flowable_or_text)."""
    if not pairs:
        return None
    rows = []
    for label, value in pairs:
        cell = value if not isinstance(value, str) else P(value, "cell")
        rows.append([P(label, "cell_bold"), cell])
    widths = [CONTENT_W * label_width, CONTENT_W * (1 - label_width)]
    table = Table(rows, colWidths=widths, repeatRows=0)
    table.setStyle(_base_table_style(header=False))
    return table


def records_table(records, max_columns=9):
    """List of dicts -> table with union of keys as columns (split if wide)."""
    columns = []
    for rec in records:
        for k in rec.keys():
            if k not in columns:
                columns.append(k)
    flowables = []
    for start in range(0, len(columns), max_columns):
        cols = columns[start:start + max_columns]
        data = [[P(humanize_key(c), "cell_head") for c in cols]]
        for rec in records:
            row = []
            for c in cols:
                v = rec.get(c)
                text = _inline(v, c)
                if text is None:
                    text = _deep_text(v, c)
                row.append(P(text if c in rec else "-", "cell"))
            data.append(row)
        table = Table(data, colWidths=[CONTENT_W / len(cols)] * len(cols), repeatRows=1)
        table.setStyle(_base_table_style(header=True))
        flowables.append(table)
        flowables.append(Spacer(1, 4))
    return flowables


def points_table(points):
    has_z = any(len(p) == 3 for p in points)
    head = ["#", "X", "Y"] + (["Z"] if has_z else [])
    data = [[P(h, "cell_head") for h in head]]
    for i, p in enumerate(points, 1):
        data.append([P(i, "cell")] + [P(format_scalar(n), "cell") for n in p])
    table = Table(data, colWidths=[CONTENT_W / len(head)] * len(head), repeatRows=1)
    table.setStyle(_base_table_style(header=True))
    return table


def bullet_list(items):
    return [Paragraph(escape(_inline(i) or _deep_text(i)),
                      S["bullet"], bulletText="\u2022") for i in items]


def render_value(value, title=None, level="h2"):
    """Generic renderer: converts arbitrary JSON into headings/tables/lists."""
    out = []
    if title:
        out.append(P(title, level))
    if _is_scalar(value):
        out.append(P(format_scalar(value)))
    elif isinstance(value, dict):
        pairs, nested = [], []
        for k, v in value.items():
            text = _inline(v, k)
            if text is not None:
                pairs.append((humanize_key(k), text))
            else:
                nested.append((k, v))
        table = key_value_table(pairs)
        if table is not None:
            out.append(table)
        for k, v in nested:
            out.extend(render_value(v, humanize_key(k), "h2"))
    elif isinstance(value, (list, tuple)):
        if not value:
            out.append(P("None reported."))
        elif all(_is_point(v) for v in value):
            out.append(points_table(value))
        elif all(isinstance(v, dict) for v in value):
            out.extend(records_table(value))
        elif all(_is_scalar(v) or _is_point(v) for v in value):
            out.extend(bullet_list(value))
        else:
            for i, v in enumerate(value, 1):
                out.extend(render_value(v, f"Item {i}", "h2"))
    return out


def callout_box(items, background=WARN_BG, border=WARN_BORDER):
    rows = [[Paragraph(escape(str(i)), S["cell"], bulletText="\u2022")] for i in items]
    table = Table(rows, colWidths=[CONTENT_W])
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), background),
        ("BOX", (0, 0), (-1, -1), 0.8, border),
        ("LEFTPADDING", (0, 0), (-1, -1), 14),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    return table


def _image_from_data_url(data_url, max_w=CONTENT_W, max_h=105 * mm):
    if not isinstance(data_url, str) or not data_url.startswith("data:image/") or "," not in data_url:
        return None
    try:
        raw = base64.b64decode(data_url.split(",", 1)[1], validate=False)
        reader = ImageReader(io.BytesIO(raw))
        iw, ih = reader.getSize()
        scale = min(max_w / iw, max_h / ih)
        return Image(io.BytesIO(raw), width=iw * scale, height=ih * scale)
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Report-specific section builders
# --------------------------------------------------------------------------- #
def report_reference(report):
    digest = hashlib.sha1(
        json.dumps(report, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    return "TW-" + digest[:10].upper()


def _section(title, flowables):
    if not flowables:
        return []
    return [CondPageBreak(40 * mm), P(title, "h1")] + flowables


def build_report_story(report, images=None, index=None, total=None):
    """Return flowables for one report dict. Consumed keys are tracked so the
    remainder can be rendered generically (nothing is silently dropped)."""
    report = dict(report or {})
    images = images or {}
    used = set()

    def take(key, default=None):
        if key in report:
            used.add(key)
            return report[key]
        return default

    story = []

    # 1. Header ------------------------------------------------------------- #
    title = REPORT_TITLE if not total or total == 1 else f"{REPORT_TITLE} ({index} of {total})"
    story.append(P(title, "title"))
    project = take("project")
    generated = take("generated_at")
    header_pairs = []
    if project:
        header_pairs.append(("Application", project))
    header_pairs.append(("Report reference", report_reference(report)))
    if generated:
        header_pairs.append(("Analysis generated", format_scalar(generated)))
    header_pairs.append(("PDF generated", format_datetime(datetime.now(timezone.utc))))
    story.append(Spacer(1, 4))
    story.append(key_value_table(header_pairs, label_width=0.3))

    results = take("results") or {}
    alignment = take("alignment") or {}
    warnings = take("warnings") or []
    interpretation = take("interpretation")

    # 2. Executive summary --------------------------------------------------- #
    summary = []
    status_pairs = []
    if isinstance(results, dict):
        if "change_level" in results:
            status_pairs.append(("Overall result", format_scalar(results["change_level"])))
        if "changed_area_percentage" in results:
            status_pairs.append(("Flagged analysis area",
                                 f"{format_scalar(results['changed_area_percentage'])} %"))
        if "detected_regions" in results:
            status_pairs.append(("Detected regions", format_scalar(results["detected_regions"])))
    if isinstance(alignment, dict) and "succeeded" in alignment:
        status_pairs.append(("Image alignment",
                             "Succeeded" if alignment["succeeded"] else "Failed"))
    if status_pairs:
        summary.append(key_value_table(status_pairs, label_width=0.36))
    overview_bits = []
    before_name = report.get("before_filename")
    after_name = report.get("after_filename")
    if before_name and after_name:
        overview_bits.append(
            f"This report compares the earlier capture \u201c{before_name}\u201d with the later "
            f"capture \u201c{after_name}\u201d to identify candidate visual changes.")
    if interpretation:
        overview_bits.append(str(interpretation))
    for bit in overview_bits:
        summary.append(Spacer(1, 5))
        summary.append(P(bit))
    if warnings:
        summary.append(Spacer(1, 5))
        summary.append(P(f"Important findings: {len(warnings)} warning(s) were raised during "
                         f"analysis \u2014 see Additional Findings.", "body"))
    story += _section("Executive Summary", summary)

    overlay = _image_from_data_url(images.get("overlay"))
    if overlay is not None:
        story += _section("Visual Change Map", [
            KeepTogether([overlay, Spacer(1, 3),
                          P("Candidate change regions highlighted in red on the later capture.",
                            "subtitle")])])

    # 3. Detailed analysis --------------------------------------------------- #
    detailed = []
    input_pairs = []
    for key in ("before_filename", "after_filename"):
        if key in report:
            input_pairs.append((humanize_key(key), format_scalar(take(key))))
    dims = take("image_dimensions")
    if isinstance(dims, dict) and "width" in dims and "height" in dims:
        input_pairs.append(("Comparison canvas",
                            f"{format_scalar(dims['width'])} \u00d7 {format_scalar(dims['height'])} px"))
        extra = {k: v for k, v in dims.items() if k not in ("width", "height")}
        for k, v in extra.items():
            input_pairs.append((humanize_key(k), _inline(v, k) or _deep_text(v, k)))
    elif dims is not None:
        detailed += render_value(dims, "Image Dimensions")
    if input_pairs:
        detailed.append(P("Input Imagery", "h2"))
        detailed.append(key_value_table(input_pairs))
    if alignment:
        detailed += render_value(alignment, "Image Alignment")
    analysis = take("analysis")
    if analysis:
        detailed += render_value(analysis, "Analysis Method & Parameters")
    story += _section("Detailed Analysis", detailed)

    # 4. Classification results --------------------------------------------- #
    classification = []
    if isinstance(results, dict) and "change_level" in results:
        cls_pairs = [("Change classification", format_scalar(results["change_level"]))]
        if "changed_area_percentage" in results:
            cls_pairs.append(("Classification score (flagged area)",
                              f"{format_scalar(results['changed_area_percentage'])} %"))
        if isinstance(analysis, dict) and analysis.get("method"):
            cls_pairs.append(("Classification method", format_scalar(analysis["method"])))
        classification.append(key_value_table(cls_pairs, label_width=0.36))
    story += _section("Classification Results", classification)

    # 5. Extracted information ---------------------------------------------- #
    extracted = []
    if isinstance(results, dict) and results:
        extracted += render_value(results, "Result Metrics")
    elif results:
        extracted += render_value(results, "Results")
    regions = take("regions")
    if isinstance(regions, list):
        extracted.append(P(f"Detected Regions ({len(regions)})", "h2"))
        if regions:
            extracted.append(P("Bounding boxes are in pixel coordinates of the comparison canvas.",
                               "subtitle"))
            extracted.append(Spacer(1, 3))
            extracted += render_value(regions)
        else:
            extracted.append(P("No significant change regions were detected."))
    elif regions is not None:
        extracted += render_value(regions, "Regions")
    story += _section("Extracted Information", extracted)

    # 6. Additional findings ------------------------------------------------- #
    findings = []
    if warnings:
        findings.append(P("Warnings", "h2"))
        findings.append(callout_box(warnings if isinstance(warnings, list) else [warnings]))
    limitations = take("limitations")
    if limitations:
        findings.append(P("Limitations", "h2"))
        findings += (bullet_list(limitations) if isinstance(limitations, list)
                     else [P(limitations)])
    if interpretation:
        findings.append(P("Interpretation", "h2"))
        findings.append(P(interpretation))
    story += _section("Additional Findings", findings)

    # Anything not yet rendered: keep it, rendered generically. ------------- #
    remaining = {k: v for k, v in report.items() if k not in used}
    if remaining:
        story += _section("Other Report Data", render_value(remaining))

    return story


# --------------------------------------------------------------------------- #
# Page decoration (header band + footer with page numbers)
# --------------------------------------------------------------------------- #
def _make_canvas_class(generated_label):
    from reportlab.pdfgen import canvas as rl_canvas

    class NumberedCanvas(rl_canvas.Canvas):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._saved_pages = []

        def showPage(self):
            self._saved_pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._saved_pages)
            for state in self._saved_pages:
                self.__dict__.update(state)
                self._decorate(total)
                super().showPage()
            super().save()

        def _decorate(self, total):
            # Header band with simple logo mark.
            self.saveState()
            self.setFillColor(BRAND_DARK)
            self.rect(0, PAGE_H - 14 * mm, PAGE_W, 14 * mm, stroke=0, fill=1)
            self.setFillColor(BRAND_ACCENT)
            self.roundRect(MARGIN, PAGE_H - 11 * mm, 8 * mm, 8 * mm, 1.8 * mm, stroke=0, fill=1)
            self.setFillColor(BRAND_DARK)
            self.setFont(FONT_BOLD, 8)
            self.drawCentredString(MARGIN + 4 * mm, PAGE_H - 8 * mm, "TW")
            self.setFillColor(colors.white)
            self.setFont(FONT_BOLD, 11)
            self.drawString(MARGIN + 11 * mm, PAGE_H - 8.2 * mm, APP_NAME)
            self.setFillColor(colors.HexColor("#9badc0"))
            self.setFont(FONT, 8)
            self.drawRightString(PAGE_W - MARGIN, PAGE_H - 8.2 * mm, REPORT_TITLE)
            # Footer.
            self.setStrokeColor(GRID)
            self.setLineWidth(0.5)
            self.line(MARGIN, 13 * mm, PAGE_W - MARGIN, 13 * mm)
            self.setFillColor(TEXT_MUTED)
            self.setFont(FONT, 7.5)
            self.drawString(MARGIN, 9 * mm, APP_NAME)
            self.drawCentredString(PAGE_W / 2, 9 * mm, f"Generated {generated_label}")
            self.drawRightString(PAGE_W - MARGIN, 9 * mm, f"Page {self._pageNumber} of {total}")
            self.restoreState()

    return NumberedCanvas


def build_report_pdf(reports, images=None):
    """Build a PDF from one report dict or a list of report dicts.

    ``images`` may be a dict (applied to a single report) or a list aligned with
    ``reports``; each may contain an ``overlay`` data URL.
    """
    if isinstance(reports, dict):
        reports = [reports]
        images = [images or {}]
    images = images if isinstance(images, list) else [images or {}] * len(reports)

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, leftMargin=MARGIN, rightMargin=MARGIN,
        topMargin=22 * mm, bottomMargin=20 * mm,
        title=REPORT_TITLE, author=APP_NAME, subject="Change detection analysis report",
    )
    story = []
    total = len(reports)
    for i, report in enumerate(reports, 1):
        if i > 1:
            story.append(PageBreak())
        img = images[i - 1] if i - 1 < len(images) else {}
        story += build_report_story(report, img, index=i, total=total)

    generated_label = format_datetime(datetime.now(timezone.utc))
    doc.build(story, canvasmaker=_make_canvas_class(generated_label))
    return buffer.getvalue()


def report_filename(report):
    dt = _parse_datetime((report or {}).get("generated_at")) if isinstance(report, dict) else None
    day = (dt or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
    return f"TerraWatch_Change_Report_{day}.pdf"
