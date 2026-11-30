# -*- coding: utf-8 -*-
"""Convert 交接文档/*.md into one standard .docx handover document.

Supported markdown constructs (all used by the handover md set):
  #/##/### headings, > blockquote, | tables (with \\| escapes),
  ``` fenced code, - bullets, - [ ] checklists, '1.' numbered items
  (rendered literally), **bold**, `inline code`, --- rules (skipped).
"""
import os
import re
import glob
from docx import Document
from docx.shared import Pt, Cm, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml.ns import qn
from docx.oxml import OxmlElement

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # project root
OUT = os.path.join(ROOT, "交接文档", "Dunning-交接文档-v1.0.docx")
FILES = sorted(glob.glob(os.path.join(ROOT, "交接文档", "*.md")))
ACCENT = RGBColor(0x1F, 0x4E, 0x79)
GRAY_FILL = "F2F2F2"
QUOTE_FILL = "EDF2F8"
HDR_FILL = "D9E2F3"
EA_FONT = "微软雅黑"


# ---------------------------------------------------------------- helpers
def set_ea(run, latin="Calibri"):
    run.font.name = latin
    rpr = run._element.get_or_add_rPr()
    rf = rpr.find(qn("w:rFonts"))
    if rf is None:
        rf = OxmlElement("w:rFonts")
        rpr.append(rf)
    rf.set(qn("w:ascii"), latin)
    rf.set(qn("w:hAnsi"), latin)
    rf.set(qn("w:eastAsia"), EA_FONT)


def shade(paragraph, fill):
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:fill"), fill)
    paragraph._p.get_or_add_pPr().append(shd)


def add_inline(p, text, size=10.5, color=None):
    """Render **bold** and `code` inline markup into paragraph p."""
    for tok in re.split(r"(\*\*.+?\*\*|`[^`]+`)", text):
        if not tok:
            continue
        if tok.startswith("**") and tok.endswith("**") and len(tok) > 4:
            r = p.add_run(tok[2:-2])
            r.bold = True
            r.font.size = Pt(size)
            set_ea(r)
        elif tok.startswith("`") and tok.endswith("`") and len(tok) > 2:
            r = p.add_run(tok[1:-1])
            r.font.size = Pt(size - 1)
            set_ea(r, "Consolas")
        else:
            r = p.add_run(tok)
            r.font.size = Pt(size)
            set_ea(r)
        if color is not None:
            r.font.color.rgb = color


def split_row(line):
    cells = re.split(r"(?<!\\)\|", line.strip().strip("|"))
    return [c.replace("\\|", "|").strip() for c in cells]


def is_sep_row(line):
    cells = split_row(line)
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", c) for c in cells if c != "")


def flush_table(doc, rows):
    if not rows:
        return
    header = split_row(rows[0])
    body = [split_row(r) for r in rows[2:]]  # rows[1] is the --- separator
    t = doc.add_table(rows=1, cols=len(header))
    t.style = "Table Grid"
    t.alignment = WD_TABLE_ALIGNMENT.LEFT
    for i, h in enumerate(header):
        cell = t.rows[0].cells[i]
        cell.text = ""
        p = cell.paragraphs[0]
        r = p.add_run(re.sub(r"\*\*(.+?)\*\*", r"\1", h))
        r.bold = True
        r.font.size = Pt(9.5)
        set_ea(r)
        shade(p, HDR_FILL)
    for row in body:
        cells = t.add_row().cells
        for i in range(len(header)):
            val = row[i] if i < len(row) else ""
            cells[i].text = ""
            add_inline(cells[i].paragraphs[0], val, size=9.5)
    doc.add_paragraph().paragraph_format.space_after = Pt(2)


def add_code(doc, lines):
    for ln in lines:
        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.left_indent = Cm(0.4)
        r = p.add_run(ln if ln else " ")
        r.font.size = Pt(8.5)
        set_ea(r, "Consolas")
        shade(p, GRAY_FILL)
    sp = doc.add_paragraph()
    sp.paragraph_format.space_after = Pt(2)


def add_quote(doc, text):
    p = doc.add_paragraph()
    p.paragraph_format.left_indent = Cm(0.5)
    p.paragraph_format.space_after = Pt(2)
    add_inline(p, text, size=9.5, color=RGBColor(0x40, 0x50, 0x60))
    shade(p, QUOTE_FILL)


def add_bullet(doc, text, checkbox=None):
    p = doc.add_paragraph(style="List Bullet")
    p.paragraph_format.space_after = Pt(2)
    if checkbox is True:
        r = p.add_run("\u2610 ")
        r.font.size = Pt(10.5)
        set_ea(r)
    elif checkbox is False:
        r = p.add_run("\u2611 ")
        r.font.size = Pt(10.5)
        set_ea(r)
    add_inline(p, text)


def add_numbered(doc, line):
    """Keep the literal number text (stable across Word list renumbering)."""
    p = doc.add_paragraph()
    p.paragraph_format.left_indent = Cm(0.75)
    p.paragraph_format.first_line_indent = Cm(-0.35)
    p.paragraph_format.space_after = Pt(2)
    add_inline(p, line)


def add_heading(doc, text, level):
    h = doc.add_heading("", level=level)
    add_inline(h, text, size={1: 16, 2: 13, 3: 11.5}.get(level, 11.5),
               color=ACCENT)
    for r in h.runs:
        r.bold = True


# ---------------------------------------------------------------- markdown loop
def convert_md(doc, md_text):
    lines = md_text.split("\n")
    i, table_buf, code_buf, in_code = 0, [], [], False
    while i < len(lines):
        line = lines[i]
        if line.startswith("```"):
            if in_code:
                add_code(doc, code_buf)
                code_buf, in_code = [], False
            else:
                flush_table(doc, table_buf)
                table_buf = []
                in_code = True
            i += 1
            continue
        if in_code:
            code_buf.append(line)
            i += 1
            continue
        if line.startswith("|"):
            table_buf.append(line)
            i += 1
            continue
        flush_table(doc, table_buf)
        table_buf = []
        s = line.strip()
        if s == "" or s == "---":
            i += 1
            continue
        m = re.match(r"^(#{1,4})\s+(.*)$", s)
        if m:
            add_heading(doc, m.group(2).strip(), min(len(m.group(1)), 3))
        elif line.startswith(">"):
            add_quote(doc, s.lstrip("> ").strip())
        elif s.startswith("- [ ] "):
            add_bullet(doc, s[6:], checkbox=True)
        elif s.startswith("- [x] ") or s.startswith("- [X] "):
            add_bullet(doc, s[6:], checkbox=False)
        elif s.startswith("- "):
            add_bullet(doc, s[2:])
        elif re.match(r"^\d+\.\s", s):
            add_numbered(doc, s)
        else:
            p = doc.add_paragraph()
            p.paragraph_format.space_after = Pt(4)
            add_inline(p, s)
        i += 1
    flush_table(doc, table_buf)
    if in_code:
        add_code(doc, code_buf)


# ---------------------------------------------------------------- document
doc = Document()
doc.core_properties.title = "Dunning / Collection 模块交接文档"
doc.core_properties.subject = "Handover Documentation - business SQL, config, ops, tools"
doc.core_properties.author = "Dunning Tool Maintainers"

sec = doc.sections[0]
sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
sec.left_margin = sec.right_margin = Cm(2.0)
sec.top_margin, sec.bottom_margin = Cm(2.0), Cm(1.8)

normal = doc.styles["Normal"]
normal.font.size = Pt(10.5)
set_ea_style = normal.element.get_or_add_rPr()
rf = OxmlElement("w:rFonts")
rf.set(qn("w:ascii"), "Calibri")
rf.set(qn("w:hAnsi"), "Calibri")
rf.set(qn("w:eastAsia"), EA_FONT)
set_ea_style.append(rf)
for li in (1, 2, 3):
    doc.styles["Heading %d" % li].font.color.rgb = ACCENT

# footer: doc name + page number field
fp = sec.footer.paragraphs[0]
fp.alignment = WD_ALIGN_PARAGRAPH.CENTER
r = fp.add_run("Dunning / Collection 交接文档 v1.0 — 内部资料    |    第 ")
r.font.size = Pt(8)
r.font.color.rgb = RGBColor(0x80, 0x80, 0x80)
set_ea(r)
fld = OxmlElement("w:fldSimple")
fld.set(qn("w:instr"), "PAGE")
fp._p.append(fld)
r2 = fp.add_run(" 页")
r2.font.size = Pt(8)
r2.font.color.rgb = RGBColor(0x80, 0x80, 0x80)
set_ea(r2)

# ---------------- cover
t = doc.add_heading("Dunning / Collection 模块交接文档", 0)
for r in t.runs:
    r.font.color.rgb = ACCENT
sub = doc.add_paragraph()
r = sub.add_run("Handover Documentation（业务 SQL · 配置管理 · 日常运维 · 工具部署与维护）")
r.bold = True
r.font.size = Pt(12)
r.font.color.rgb = ACCENT
set_ea(r)

tbl = doc.add_table(rows=0, cols=2)
tbl.style = "Table Grid"
meta = [
    ("文档版本", "v1.0"),
    ("整理来源", "Dunning-交接文档-lastest.docx + DunningTool_v4 工程源码（逐行核对）"),
    ("适用读者", "接手的开发 / 运维工程师"),
    ("适用环境", "计费测试环境（业务配置变更涉及生产，见第 02 章警示）"),
    ("文档结构", "共 7 章：00 总览 / 01 业务流程与SQL / 02 配置管理 / 03 日常运维 / 04 工具部署 / 05 工具维护 / 06 脚本工具清单"),
]
for k, v in meta:
    row = tbl.add_row().cells
    row[0].text = ""
    rr = row[0].paragraphs[0].add_run(k)
    rr.bold = True
    rr.font.size = Pt(10)
    set_ea(rr)
    shade(row[0].paragraphs[0], HDR_FILL)
    row[1].text = ""
    rr = row[1].paragraphs[0].add_run(v)
    rr.font.size = Pt(10)
    set_ea(rr)

doc.add_heading("目录", level=1)
p = doc.add_paragraph()
fld = OxmlElement("w:fldSimple")
fld.set(qn("w:instr"), r'TOC \o "1-2" \h \z \u')
inner = OxmlElement("w:r")
it = OxmlElement("w:t")
it.text = "（目录域：在 Word 中全选后按 F9，或右键此处 → 更新域，即可生成页码目录）"
inner.append(it)
fld.append(inner)
p._p.append(fld)
doc.add_page_break()

# ---------------- body: each md becomes a chapter
for path in FILES:
    with open(path, encoding="utf-8") as fh:
        convert_md(doc, fh.read())

doc.save(OUT)
print("saved:", OUT, "| chapters:", len(FILES))
