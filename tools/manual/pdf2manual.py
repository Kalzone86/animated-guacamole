#!/usr/bin/env python3
"""Rebuild the RMF Field Manual PDF as one self-contained, scrollable HTML page.

The PDF was printed from HTML by Chromium, so every structural element has a
fixed visual signature (font, size, colour, drawn box). This script reads those
signatures back into semantic HTML: headings, paragraphs, lists, tables, the
coloured callout boxes, in-manual link chips and source-pointer chips.

usage: python3 -I pdf2manual.py manual.pdf template.html out.html
"""
import html
import re
import sys
from dataclasses import dataclass, field

import pymupdf

PAGE_LEFT, PAGE_RIGHT = 54.0, 558.7
INDEX_PAGES = {5, 6, 7, 8}
COVER_PAGE = 1

CALLOUT_BG = {
    "#eef4fb": "blue", "#fdf1e8": "orange", "#edf6f0": "green", "#fdeeee": "red",
    "#f1eefb": "purple", "#e9f4f6": "teal", "#fdf6e3": "amber", "#f3f0e8": "olive",
}
CALLOUT_LABEL_COLORS = {
    "#1a5490", "#c1622a", "#2e7d4f", "#b3261e", "#5b3fa8", "#17697c", "#9a6b1f", "#6b6b3f",
}
WARN = []


def warn(msg):
    WARN.append(msg)


def hexcolor(c):
    if c is None:
        return None
    if isinstance(c, int):
        return "#%06x" % c
    return "#%02x%02x%02x" % tuple(int(round(v * 255)) for v in c[:3])


def near(a, b, tol=0.3):
    return abs(a - b) <= tol


# ---------------------------------------------------------------- spans/lines

@dataclass
class Span:
    text: str
    font: str
    size: float
    color: str
    x0: float
    y0: float
    x1: float
    y1: float
    base: float

    @property
    def bold(self):
        return "Bold" in self.font

    @property
    def italic(self):
        return "Italic" in self.font or "Oblique" in self.font

    @property
    def mono(self):
        return "Mono" in self.font

    @property
    def kind(self):
        c, s = self.color, self.size
        if self.bold and near(s, 8.1) and c == "#17548f":
            return "sec"
        if self.bold and near(s, 8.1) and c == "#276b46":
            return "app"
        if self.bold and near(s, 8.1) and c == "#513a94":
            return "part"
        if self.bold and near(s, 7.4) and c == "#3d4855":
            return "srcdoc"
        if not self.bold and near(s, 7.4) and c == "#5f6b7a":
            return "srcloc"
        if self.mono:
            return "code"
        return "text"

    def is_style(self, bold, size, color):
        return self.bold == bold and near(self.size, size) and self.color == color


@dataclass
class Line:
    spans: list

    @property
    def x0(self):
        return min(s.x0 for s in self.spans)

    @property
    def x1(self):
        return max(s.x1 for s in self.spans)

    @property
    def y0(self):
        return min(s.y0 for s in self.spans)

    @property
    def y1(self):
        return max(s.y1 for s in self.spans)

    @property
    def base(self):
        main = max(self.spans, key=lambda s: (s.kind == "text", s.size))
        return main.base

    @property
    def size(self):
        txt = [s for s in self.spans if s.kind == "text" and s.text.strip()]
        return max((s.size for s in txt), default=max(s.size for s in self.spans))

    @property
    def text(self):
        return "".join(s.text for s in self.spans)

    @property
    def first(self):
        for s in self.spans:
            if s.text.strip():
                return s
        return self.spans[0]


def group_lines(spans, tol=2.6):
    """Group spans that share a baseline into visual lines, top to bottom."""
    spans = sorted(spans, key=lambda s: (s.base, s.x0))
    lines = []
    for s in spans:
        if lines and abs(lines[-1].base - s.base) <= tol:
            lines[-1].spans.append(s)
        else:
            lines.append(Line([s]))
    for ln in lines:
        ln.spans.sort(key=lambda s: s.x0)
    lines.sort(key=lambda ln: ln.base)
    return lines


def split_gaps(line, gap=30):
    parts, cur = [], [line.spans[0]]
    for a, b in zip(line.spans, line.spans[1:]):
        if b.x0 - a.x1 > gap:
            parts.append(Line(cur))
            cur = []
        cur.append(b)
    parts.append(Line(cur))
    return parts


def column_ordered(lines):
    """Yield (sort_key, line). Rows split into two columns (a CSS multi-column
    list) are re-read column by column, with the right column shifted left so
    list-marker positions line up."""
    out, block = [], []

    def flush():
        if not block:
            return
        top = block[0][1].y0
        right = [ln for c, ln in block if c == 1]
        shift = (min(ln.x0 for ln in right) - PAGE_LEFT) if right else 0
        for i, (c, ln) in enumerate(sorted(block, key=lambda cl: (cl[0], cl[1].base))):
            if c == 1:
                for sp in ln.spans:
                    sp.x0 -= shift
                    sp.x1 -= shift
            out.append((top + i * 0.001, ln))
        warn(f"two-column layout read column-wise: {[ln.text[:20] for _, ln in block]}")
        block.clear()

    for ln in lines:
        parts = split_gaps(ln)
        if len(parts) == 2 and parts[1].x0 > 280:
            block.extend([(0, parts[0]), (1, parts[1])])
        else:
            flush()
            out.append((ln.y0, ln))
    flush()
    return out


def page_spans(page):
    out = []
    for b in page.get_text("dict")["blocks"]:
        for l in b.get("lines", []):
            for s in l["spans"]:
                if not s["text"]:
                    continue
                x0, y0, x1, y1 = s["bbox"]
                out.append(Span(s["text"], s["font"], round(s["size"], 2), hexcolor(s["color"]),
                                x0, y0, x1, y1, s["origin"][1]))
    return out


# ---------------------------------------------------------------- drawings

@dataclass
class Box:
    x0: float
    y0: float
    x1: float
    y1: float

    def contains(self, s, tol=1.0):
        cx, cy = (s.x0 + s.x1) / 2, (s.y0 + s.y1) / 2
        return self.x0 - tol <= cx <= self.x1 + tol and self.y0 - tol <= cy <= self.y1 + tol

    def inside(self, other, tol=1.0):
        return (self.x0 >= other.x0 - tol and self.x1 <= other.x1 + tol
                and self.y0 >= other.y0 - tol and self.y1 <= other.y1 + tol)


@dataclass
class Callout:
    box: Box
    color: str
    tables: list = field(default_factory=list)


@dataclass
class Table:
    box: Box
    cols: list          # [(x0, x1)]
    header: tuple       # (y0, y1) or None
    bounds: list        # row boundary y values (top .. bottom)


def page_drawings(page):
    callouts, hdr_cells, rules, bullets = [], [], [], []
    for d in page.get_drawings():
        r = d["rect"]
        fill = hexcolor(d.get("fill"))
        kinds = {it[0] for it in d["items"]}
        if fill in CALLOUT_BG and kinds == {"re"} and r.width > 200:
            callouts.append(Callout(Box(r.x0, r.y0, r.x1, r.y1), CALLOUT_BG[fill]))
        elif fill == "#eef1f4" and kinds == {"re"}:
            hdr_cells.append(Box(r.x0, r.y0, r.x1, r.y1))
        elif fill in ("#e6e9ec", "#c3c9d0") and kinds == {"re"} and r.height < 2:
            rules.append((Box(r.x0, r.y0, r.x1, r.y1), fill == "#c3c9d0"))
        elif fill == "#1a1a1a" and kinds == {"c"} and r.width < 6 and r.height < 6:
            bullets.append(((r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2))
    return callouts, hdr_cells, rules, bullets


def cluster_rows(boxes, key):
    rows = []
    for b in sorted(boxes, key=key):
        if rows and abs(key(rows[-1][0]) - key(b)) < 1.0:
            rows[-1].append(b)
        else:
            rows.append([b])
    return rows


def find_tables(hdr_cells, rules, line_starts):
    """Rebuild tables from header-cell fills and row-separator rules.

    line_starts: [(y, x0)] of every text line on the page, used to stop a table
    when a paragraph/heading starts at the table's left margin.
    """
    events = []
    for row in cluster_rows(hdr_cells, key=lambda b: b.y0):
        row.sort(key=lambda b: b.x0)
        events.append(("hdr", row[0].y0, row))
    for row in cluster_rows([b for b, _ in rules], key=lambda b: b.y0):
        uniq = {}
        for b in row:
            uniq.setdefault((round(b.x0), round(b.x1)), b)
        row = sorted(uniq.values(), key=lambda b: b.x0)
        events.append(("rule", row[0].y0, row))
    events.sort(key=lambda e: (e[1], 0 if e[0] == "hdr" else 1))

    tables = []
    cur = None
    for kind, y, row in events:
        x0, x1 = row[0].x0, row[-1].x1
        cols = [(b.x0, b.x1) for b in row]
        if kind == "hdr":
            cur = {"x0": x0, "x1": x1, "cols": cols, "header": (y, max(b.y1 for b in row)),
                   "rules": [], "top": y}
            tables.append(cur)
            continue
        same = cur is not None and near(cur["x0"], x0, 1.5) and near(cur["x1"], x1, 1.5)
        if same:
            last = cur["rules"][-1] if cur["rules"] else cur["header"][1]
            breaker = any(last + 1 < ly < y - 1 and lx < cur["x0"] + 4 for ly, lx in line_starts)
            if not breaker:
                cur["rules"].append(y)
                if cur["header"] is None and len(cols) > len(cur["cols"]):
                    cur["cols"] = cols
                continue
        cur = {"x0": x0, "x1": x1, "cols": cols, "header": None, "rules": [y], "top": None}
        tables.append(cur)

    out = []
    for t in tables:
        if not t["rules"]:
            continue
        if t["header"] is None:
            # Headerless: the first row starts below the nearest text line that
            # begins at (or left of) the table margin, above the first rule.
            first = t["rules"][0]
            above = [ly for ly, lx in line_starts if ly < first - 1 and lx < t["x0"] + 4]
            t["top"] = (max(above) + 4) if above else first - 40
            warn(f"headerless table at y={first:.0f} x={t['x0']:.0f}-{t['x1']:.0f}")
        bounds = ([t["header"][1]] if t["header"] else [t["top"]]) + t["rules"]
        bounds = sorted(set(round(b, 1) for b in bounds))
        out.append(Table(Box(t["x0"], t["top"], t["x1"], t["rules"][-1] + 1), t["cols"], t["header"], bounds))
    return out


# ---------------------------------------------------------------- page model

HEADING_STYLES = [
    ("part_title", True, 22.0, "#1a5490"),
    ("part_sub", False, 10.6, "#4a5361"),
    ("h2", True, 15.0, "#111111"),
    ("h3", True, 11.0, "#1a5490"),
    ("h4", True, 9.6, "#1f2937"),
]


def is_header_footer(s):
    if s.y1 < 77 and near(s.size, 6.9) and s.color == "#6b7280":
        return True
    if s.y1 < 77 and s.kind == "part" and s.x0 > 300:
        return True
    if s.y0 > 760 and near(s.size, 7.5) and s.color == "#3f4348":
        return True
    return False


def classify(line, container):
    f = line.first
    for name, bold, size, color in HEADING_STYLES:
        if f.is_style(bold, size, color):
            return name
    if container == "callout" and f.bold and near(f.size, 7.1) and f.color in CALLOUT_LABEL_COLORS:
        return "label"
    if f.text.strip() in ("SOURCE", "SOURCES") and f.is_style(True, 6.9, "#8a929c"):
        return "sources"
    if near(f.size, 8.2) and f.color == "#4b5563":
        return "note"
    if near(f.size, 7.7) and f.color == "#9aa1ab":
        return "colophon"
    if all(s.kind == "part" or not s.text.strip() for s in line.spans):
        return "part_chip"
    if all(s.kind in ("srcdoc", "srcloc") or not s.text.strip() for s in line.spans):
        return "srcline"
    return "text"


NUM_RE = re.compile(r"^\s*(\d{1,3})\.\s")


def parse_flow(items, left, bullets, page):
    """items: sorted list of ('line', Line) / ('table', el) / ('callout', el).

    Returns a list of block elements.
    """
    out = []
    cur = None           # open paragraph / list / heading dict
    prev_line = None

    def close():
        nonlocal cur
        if cur is not None:
            out.append(cur)
        cur = None

    lines_only = [it[1] for it in items if it[0] == "line"]

    def next_line_of(ln):
        i = lines_only.index(ln)
        return lines_only[i + 1] if i + 1 < len(lines_only) else None

    for kind, obj in items:
        if kind != "line":
            close()
            out.append(obj)
            prev_line = None
            continue
        ln = obj
        c = classify(ln, "callout" if left > PAGE_LEFT + 5 else "main")
        gap_ok = prev_line is not None and (ln.base - prev_line.base) <= 1.75 * max(ln.size, prev_line.size)

        if c in ("part_title", "part_sub", "h2", "h3", "h4", "label"):
            if cur is not None and cur["t"] == c and gap_ok:
                cur["lines"].append(ln)
            else:
                close()
                cur = {"t": c, "lines": [ln], "page": page}
            prev_line = ln
            continue
        if c == "part_chip":
            close()
            out.append({"t": "part_chip", "lines": [ln], "page": page})
            prev_line = ln
            continue
        if c in ("sources", "note", "colophon", "srcline"):
            if cur is not None and cur["t"] == "p" and cur["cls"] == c and gap_ok and c != "colophon":
                cur["lines"].append(ln)
            elif (cur is not None and cur["t"] == "p" and cur["cls"] == c == "colophon" and gap_ok
                  and not ln.first.bold):
                cur["lines"].append(ln)
            else:
                close()
                cur = {"t": "p", "cls": c, "lines": [ln], "left": left, "page": page}
            prev_line = ln
            continue

        # ---- body text: list item, list continuation, or paragraph
        mid = (ln.y0 + ln.y1) / 2
        bullet = any(abs(by - mid) < 4.5 and ln.x0 - 20 < bx < ln.x0 - 3 for bx, by in bullets)
        m = NUM_RE.match(ln.text)
        numbered = False
        if m and not bullet and ln.x0 <= left + 12:
            nxt = next_line_of(ln)
            follows = (nxt is not None and (nxt.base - ln.base) <= 1.75 * ln.size
                       and nxt.x0 < left + 6 and not NUM_RE.match(nxt.text))
            numbered = not follows
        if bullet or numbered:
            ordered = numbered
            if (cur is not None and cur["t"] == "list" and cur["ordered"] == ordered
                    and abs(cur["marker_x"] - ln.x0) < 12 + (6 if ordered else 0)):
                cur["items"].append({"lines": [ln]})
            elif cur is not None and cur["t"] == "list" and bullet and ln.x0 > cur["text_left"] + 4:
                # nested bullet inside the current item
                item = cur["items"][-1]
                sub = item.setdefault("sub", {"t": "list", "ordered": False, "items": [],
                                              "marker_x": ln.x0, "text_left": ln.x0})
                sub["items"].append({"lines": [ln]})
                warn(f"p{page}: nested list item: {ln.text[:50]!r}")
            else:
                close()
                cur = {"t": "list", "ordered": ordered, "items": [{"lines": [ln]}],
                       "start": int(m.group(1)) if ordered else 1,
                       "marker_x": ln.x0, "text_left": ln.x0 + (10 if ordered else 0), "page": page}
            prev_line = ln
            continue

        if ln.x0 >= left + 10:
            # hanging-indent continuation of a list item (possibly from previous page)
            if cur is not None and cur["t"] == "list" and gap_ok:
                item = cur["items"][-1]
                tgt = item["sub"]["items"][-1] if "sub" in item and ln.x0 > item["sub"]["text_left"] - 2 else item
                tgt["lines"].append(ln)
                prev_line = ln
                continue
            if cur is None and prev_line is None and not out:
                cur = {"t": "listcont", "lines": [ln], "page": page}
                prev_line = ln
                continue
            if cur is not None and cur["t"] == "listcont" and gap_ok:
                cur["lines"].append(ln)
                prev_line = ln
                continue
            warn(f"p{page}: indented line outside list: {ln.text[:60]!r}")
        if cur is not None and cur["t"] == "p" and cur["cls"] == "text" and gap_ok:
            cur["lines"].append(ln)
        else:
            close()
            cur = {"t": "p", "cls": "text", "lines": [ln], "left": left, "page": page}
        prev_line = ln
    close()
    return out


def cell_lines(spans, bullets):
    """Turn the spans of one table cell into a list of (Line, starts_new_line)."""
    out = []
    lines = group_lines(spans)
    prev = None
    for ln in lines:
        mid = (ln.y0 + ln.y1) / 2
        bullet = any(abs(by - mid) < 4.5 and ln.x0 - 20 < bx < ln.x0 - 2 for bx, by in bullets)
        brk = prev is not None and (bool(NUM_RE.match(ln.text)) or bullet
                                    or (ln.base - prev.base) > 1.75 * ln.size)
        out.append((ln, brk, bullet))
        prev = ln
    return out


def build_table(t, spans, bullets, page):
    ncol = len(t.cols)

    def col_of(s):
        cx = (s.x0 + s.x1) / 2
        for i, (a, b) in enumerate(t.cols):
            if a - 1 <= cx <= b + 1:
                return i
        return None

    header = None
    if t.header:
        hy0, hy1 = t.header
        hs = [s for s in spans if hy0 - 1 <= (s.y0 + s.y1) / 2 <= hy1 + 1]
        header = [cell_lines([s for s in hs if col_of(s) == i], bullets) for i in range(ncol)]
    rows = []
    for a, b in zip(t.bounds, t.bounds[1:]):
        rs = [s for s in spans if a <= (s.y0 + s.y1) / 2 <= b]
        if not any(s.text.strip() for s in rs):
            continue
        cells = [cell_lines([s for s in rs if col_of(s) == i], bullets) for i in range(ncol)]
        lost = [s for s in rs if col_of(s) is None and s.text.strip()]
        if lost:
            warn(f"p{page}: table spans outside columns: {[s.text for s in lost][:3]}")
        rows.append(cells)
    return {"t": "table", "header": header, "rows": rows, "page": page, "ncol": ncol}


def parse_page(doc, pno):
    page = doc[pno - 1]
    spans = [s for s in page_spans(page) if not is_header_footer(s)]
    callouts, hdr_cells, rules, bullets = page_drawings(page)
    all_lines = group_lines(spans)
    line_starts = [(ln.base, ln.x0) for ln in all_lines]
    tables = find_tables(hdr_cells, rules, line_starts)

    # nest tables in callouts
    top_tables = []
    for t in tables:
        host = next((c for c in callouts if t.box.inside(c.box)), None)
        (host.tables if host else top_tables).append(t)

    def take(pred):
        nonlocal spans
        got = [s for s in spans if pred(s)]
        spans = [s for s in spans if not pred(s)]
        return got

    def region_items(tbls, cos, rest_spans, left):
        items = []
        for t in tbls:
            ts = [s for s in rest_spans if t.box.contains(s)]
            rest_spans = [s for s in rest_spans if not t.box.contains(s)]
            items.append((t.box.y0, "table", build_table(t, ts, bullets, pno)))
        for co in cos:
            cs = [s for s in rest_spans if co.box.contains(s)]
            rest_spans = [s for s in rest_spans if not co.box.contains(s)]
            inner = region_items(co.tables, [], cs, co.box.x0 + 13.2)
            el = {"t": "callout", "color": co.color, "children": parse_flow(inner, co.box.x0 + 13.2, bullets, pno),
                  "y0": co.box.y0, "y1": co.box.y1, "page": pno}
            items.append((co.box.y0, "callout", el))
        for key, ln in column_ordered(group_lines(rest_spans)):
            items.append((key, "line", ln))
        items.sort(key=lambda it: it[0])
        return [(k, o) for _, k, o in items]

    items = region_items(top_tables, callouts, spans, PAGE_LEFT)
    return parse_flow(items, PAGE_LEFT, bullets, pno)


# ---------------------------------------------------------------- cross-page merge

def ends_mid_sentence(p, right):
    last = p["lines"][-1]
    return last.x1 > right - 40


def merge_flows(a, b, right):
    """Append flow b (start of next page) onto flow a (end of previous page)."""
    while b:
        head = b[0]
        tail = a[-1] if a else None
        if tail is None:
            break
        if (head["t"] == "p" and head["cls"] == "text" and tail["t"] == "p" and tail["cls"] == "text"
                and ends_mid_sentence(tail, right) and not NUM_RE.match(head["lines"][0].text)):
            tail["lines"].extend(head["lines"])
            b = b[1:]
            continue
        if head["t"] == "listcont" and tail["t"] == "list":
            tail["items"][-1]["lines"].extend(head["lines"])
            b = b[1:]
            continue
        if head["t"] == "listcont" and tail["t"] == "p":
            tail["lines"].extend(head["lines"])
            b = b[1:]
            continue
        if (head["t"] == "list" and tail["t"] == "list" and head["ordered"] == tail["ordered"]
                and (not head["ordered"] or head["start"] == tail["start"] + len(tail["items"]))):
            tail["items"].extend(head["items"])
            b = b[1:]
            continue
        if head["t"] == "table" and tail["t"] == "table" and head["ncol"] == tail["ncol"]:
            ht = [cell_text(c) for c in head["header"]] if head["header"] else None
            tt = [cell_text(c) for c in tail["header"]] if tail["header"] else None
            if ht == tt or ht is None:
                tail["rows"].extend(head["rows"])
                b = b[1:]
                continue
        if (head["t"] == "callout" and tail["t"] == "callout" and head["color"] == tail["color"]
                and head["y0"] < 70 and tail["y1"] > 730
                and not (head["children"] and head["children"][0]["t"] == "label")):
            tail["children"] = merge_flows(tail["children"], head["children"], right - 11)
            tail["y1"] = head["y1"]
            b = b[1:]
            continue
        break
    return a + b


def cell_text(cell):
    return " ".join(ln.text.strip() for ln, _, _ in cell)


# ---------------------------------------------------------------- HTML rendering

def esc(t):
    return html.escape(t, quote=False)


ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8, "IX": 9,
         "X": 10, "XI": 11, "XII": 12}


def chip_href(kind, text):
    t = text.replace("\xa0", " ").strip()
    if kind == "sec":
        m = re.match(r"(?i)(?:sections?\s+)?(\d{1,2})$", t)
        return f"#s{int(m.group(1))}" if m else None
    if kind == "app":
        m = re.match(r"(?i)(?:appendix\s+)?([A-L])$", t)
        return f"#app-{m.group(1).lower()}" if m else None
    if kind == "part":
        m = re.match(r"(?i)(?:part\s+)?([IVX]+)$", t)
        return f"#part-{m.group(1).lower()}" if m else None
    return None


def render_inline(lines, plain=False):
    """Render a run of Lines as inline HTML. plain=True drops bold (headings)."""
    toks = []  # (kind, text, bold, italic)
    prev_tail = ""
    for i, ln in enumerate(lines):
        if i > 0:
            if prev_tail.endswith("-") and len(prev_tail) > 1 and prev_tail[-2] != " ":
                pass
            elif prev_tail.endswith("—") and len(prev_tail) > 1 and prev_tail[-2] != " ":
                pass
            elif prev_tail.endswith("/") and len(prev_tail) > 1 and prev_tail[-2] != " ":
                pass
            else:
                toks.append(["text", " ", False, False])
        for s in ln.spans:
            k = s.kind
            if not s.text.strip():
                # padding spaces drawn inside a chip are not part of the sentence
                if k == "text":
                    toks.append(["text", " ", False, False])
                continue
            toks.append([k, s.text, s.bold and k == "text" and not plain, s.italic and k in ("text", "code")])
        prev_tail = ln.text.rstrip()

    # merge neighbours of identical formatting
    merged = []
    for t in toks:
        if merged and merged[-1][0] == t[0] and t[0] in ("text", "code") and merged[-1][2:] == t[2:]:
            merged[-1][1] += t[1]
        elif merged and t[0] == "text" and t[1] == " " and merged[-1][0] == "text":
            merged[-1][1] += " "
        else:
            merged.append(list(t))

    out = []
    i = 0
    while i < len(merged):
        k, text, b, it = merged[i]
        text = re.sub(r"[ \t]+", " ", text)
        if k == "srcdoc":
            loc = ""
            if i + 1 < len(merged) and merged[i + 1][0] == "srcloc":
                loc = merged[i + 1][1]
                i += 1
            out.append(f'<span class="src"><b>{esc(text.strip())}</b>{(" " + esc(loc.strip())) if loc.strip() else ""}</span>')
        elif k == "srcloc":
            out.append(f'<span class="src">{esc(text.strip())}</span>')
        elif k in ("sec", "app", "part"):
            label = text.replace("\xa0", " ").strip()
            href = chip_href(k, label)
            lead = " " if text[:1].isspace() else ""
            if href:
                out.append(f'{lead}<a class="chip chip-{k}" href="{href}">{esc(label)}</a>')
            else:
                warn(f"chip without target: {label!r}")
                out.append(f'{lead}<span class="chip chip-{k}">{esc(label)}</span>')
        elif k == "code":
            out.append(f"<code>{esc(text.strip())}</code>" if text.strip() else " ")
            if text.endswith(" "):
                out.append(" ")
        else:
            h = esc(text)
            if b and it:
                h = f"<strong><em>{h}</em></strong>"
            elif b:
                h = f"<strong>{h}</strong>"
            elif it:
                h = f"<em>{h}</em>"
            out.append(h)
        i += 1
    s = "".join(out)
    s = re.sub(r"\s+", " ", s).strip()
    # tidy spaces that ended up inside tags
    s = re.sub(r"<(strong|em)>\s+", r" <\1>", s)
    s = re.sub(r"\s+</(strong|em)>", r"</\1> ", s)
    s = re.sub(r"\s{2,}", " ", s)
    s = re.sub(r"\(\s+<a", "(<a", s)
    s = re.sub(r"</a>\s+\)", "</a>)", s)
    s = re.sub(r"</a>\s+([,.;:])", r"</a>\1", s)
    return s.strip()


def render_cell(cell):
    parts = []
    for ln, brk, bullet in cell:
        if brk and parts:
            parts.append("<br>")
        if bullet:
            parts.append("• ")
        parts.append(render_inline([ln]))
    # join consecutive non-break lines with spaces, respecting hyphenation
    html_out = ""
    buf = []
    for ln, brk, bullet in cell:
        if brk and buf:
            html_out += render_inline(buf) + "<br>"
            buf = []
        if bullet:
            html_out += "• "
        buf.append(ln)
    if buf:
        html_out += render_inline(buf)
    return html_out


def slug_section(text):
    t = text.strip()
    m = re.match(r"^(\d{1,2})\s+(.*)$", t)
    if m:
        return f"s{m.group(1)}", m.group(1), m.group(2)
    m = re.match(r"^([A-L])\s+(.*)$", t)
    if m:
        return f"app-{m.group(1).lower()}", m.group(1), m.group(2)
    return re.sub(r"[^a-z0-9]+", "-", t.lower()).strip("-"), None, t


def heading_text(el):
    return " ".join(ln.text.strip() for ln in el["lines"]).replace("\xa0", " ")


class Renderer:
    def __init__(self):
        self.toc = []        # [{"id","label","title","sections":[...]}]
        self.front = []      # sections before Part I
        self.pending_chip = None

    def render(self, els, depth=0):
        out = []
        for el in els:
            out.append(self.render_el(el, depth))
        return "\n".join(o for o in out if o)

    def render_el(self, el, depth):
        t = el["t"]
        if t == "part_chip":
            self.pending_chip = heading_text(el)
            return ""
        if t == "part_title":
            chip = (self.pending_chip or "").replace("\xa0", " ").strip()
            self.pending_chip = None
            m = re.match(r"(?i)part\s+([IVX]+)", chip)
            roman = m.group(1).upper() if m else None
            pid = f"part-{roman.lower()}" if roman else "part"
            title = heading_text(el)
            self.toc.append({"id": pid, "label": f"Part {roman}" if roman else "", "title": title, "sections": []})
            return (f'<header class="part-head" id="{pid}">'
                    f'<div class="part-chip">Part {esc(roman or "")}</div>'
                    f"<h1>{esc(title)}</h1>")
        if t == "part_sub":
            return f'<p class="part-sub">{render_inline(el["lines"])}</p></header>'
        if t == "h2":
            text = heading_text(el)
            sid, num, title = slug_section(text)
            entry = {"id": sid, "num": num, "title": title}
            (self.toc[-1]["sections"] if self.toc else self.front).append(entry)
            numhtml = f'<span class="sec-num">{esc(num)}</span> ' if num else ""
            return f'<h2 id="{sid}">{numhtml}{esc(title)}</h2>'
        if t == "h3":
            return f"<h3>{render_inline(el['lines'], plain=True)}</h3>"
        if t == "h4":
            return f"<h4>{render_inline(el['lines'], plain=True)}</h4>"
        if t == "label":
            return f'<div class="callout-label">{render_inline(el["lines"], plain=True)}</div>'
        if t == "p":
            cls = {"text": "", "note": ' class="note"', "sources": ' class="sources"',
                   "colophon": ' class="colophon"', "srcline": ' class="srcline"'}[el["cls"]]
            body = render_inline(el["lines"])
            if el["cls"] == "sources":
                body = re.sub(r"^<strong>(SOURCES?)</strong>", r'<span class="sources-label">\1</span>', body)
                if not body.startswith('<span class="sources-label">'):
                    body = re.sub(r"^(SOURCES?)\b", r'<span class="sources-label">\1</span>', body)
            return f"<p{cls}>{body}</p>"
        if t == "listcont":
            warn(f"p{el['page']}: orphan list continuation: {el['lines'][0].text[:50]!r}")
            return f"<p>{render_inline(el['lines'])}</p>"
        if t == "list":
            return self.render_list(el)
        if t == "table":
            return self.render_table(el)
        if t == "callout":
            inner = self.render(el["children"], depth + 1)
            return f'<aside class="callout c-{el["color"]}">\n{inner}\n</aside>'
        raise ValueError(t)

    def render_list(self, el):
        tag = "ol" if el["ordered"] else "ul"
        start = f' start="{el["start"]}"' if el["ordered"] and el["start"] != 1 else ""
        items = []
        for it in el["items"]:
            lines = it["lines"]
            body = render_inline(lines)
            if el["ordered"]:
                body = re.sub(r"^\d{1,3}\.\s*", "", body)
            if "sub" in it:
                body += self.render_list(it["sub"])
            items.append(f"<li>{body}</li>")
        return f"<{tag}{start}>" + "".join(items) + f"</{tag}>"

    def render_table(self, el):
        rows = []
        if el["header"]:
            ths = "".join(f"<th>{esc(cell_text(c))}</th>" for c in el["header"])
            rows.append(f"<thead><tr>{ths}</tr></thead>")
        body = []
        for r in el["rows"]:
            tds = "".join(f"<td>{render_cell(c)}</td>" for c in r)
            body.append(f"<tr>{tds}</tr>")
        rows.append("<tbody>" + "".join(body) + "</tbody>")
        cls = f' class="cols-{el["ncol"]}"'
        return f'<div class="table-wrap"><table{cls}>' + "".join(rows) + "</table></div>"


# ---------------------------------------------------------------- cover

def parse_cover(doc):
    page = doc[COVER_PAGE - 1]
    spans = [s for s in page_spans(page) if not is_header_footer(s)]
    lines = group_lines(spans)

    def pick(pred):
        return [ln for ln in lines if pred(ln.first)]

    eyebrow = " ".join(ln.text.strip() for ln in pick(lambda f: f.is_style(True, 7.8, "#6b7280")))
    title = [ln.text.strip() for ln in pick(lambda f: near(f.size, 30.0))]
    desc = " ".join(ln.text.strip() for ln in pick(lambda f: f.is_style(False, 11.2, "#3b4350")))
    cons = " ".join(ln.text.strip() for ln in pick(lambda f: f.is_style(True, 9.2, "#123c68")))
    disc = " ".join(ln.text.strip() for ln in pick(lambda f: near(f.size, 7.6) and f.color == "#9aa1ab"))
    rows = []
    for ln in lines:
        lab = [s for s in ln.spans if s.is_style(True, 8.5, "#222222")]
        val = [s for s in ln.spans if s.is_style(False, 8.5, "#333333")]
        if lab:
            rows.append([" ".join(s.text.strip() for s in lab), [Line(val)] if val else []])
        elif val and rows:
            rows[-1][1].append(Line(val))
    meta = "".join(f"<tr><th>{esc(k)}</th><td>{render_inline(v)}</td></tr>" for k, v in rows)
    return (f'<section class="cover" id="top">'
            f'<div class="eyebrow">{esc(eyebrow)}</div>'
            f'<h1 class="cover-title">{"<br>".join(esc(t) for t in title)}</h1>'
            f'<p class="cover-desc">{esc(desc)}</p>'
            f'<p class="cover-cons">{esc(cons)}</p>'
            f'<table class="cover-meta">{meta}</table>'
            f'<p class="cover-disc">{esc(disc)}</p>'
            f"</section>")


def index_note(doc):
    page = doc[7]
    spans = [s for s in page_spans(page) if near(s.size, 8.0) and s.color == "#6b7280"]
    return " ".join(ln.text.strip() for ln in group_lines(spans))


# ---------------------------------------------------------------- main

def build(pdf_path, template_path, out_path):
    doc = pymupdf.open(pdf_path)
    flow = []
    for pno in range(1, doc.page_count + 1):
        if pno == COVER_PAGE or pno in INDEX_PAGES:
            continue
        els = parse_page(doc, pno)
        flow = merge_flows(flow, els, PAGE_RIGHT) if flow else els

    r = Renderer()
    body = r.render(flow)
    cover = parse_cover(doc)
    note = index_note(doc)

    # sanity: every chip link must resolve
    ids = set(re.findall(r'id="([^"]+)"', body))
    for href in sorted(set(re.findall(r'href="#([^"]+)"', body))):
        if href not in ids:
            warn(f"broken in-manual link #{href}")

    toc = []
    for s in r.front:
        toc.append(f'<li class="toc-front"><a href="#{s["id"]}">{esc(s["title"])}</a></li>')
    for p in r.toc:
        secs = "".join(
            f'<li><a href="#{s["id"]}"><span class="toc-num">{esc(s["num"] or "")}</span>{esc(s["title"])}</a></li>'
            for s in p["sections"])
        toc.append(f'<li class="toc-part"><a class="toc-part-link" href="#{p["id"]}">'
                   f'<span class="toc-part-label">{esc(p["label"])}</span>{esc(p["title"])}</a>'
                   f"<ol>{secs}</ol></li>")

    tpl = open(template_path, encoding="utf-8").read()
    page = (tpl.replace("{{COVER}}", cover)
               .replace("{{TOC}}", "\n".join(toc))
               .replace("{{INDEX_NOTE}}", esc(note))
               .replace("{{BODY}}", body))
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(page)
    n_sec = sum(len(p["sections"]) for p in r.toc) + len(r.front)
    print(f"wrote {out_path}: {len(page):,} bytes, {len(r.toc)} parts, {n_sec} sections")
    for w in WARN:
        print("WARN", w)


if __name__ == "__main__":
    build(sys.argv[1], sys.argv[2], sys.argv[3])
