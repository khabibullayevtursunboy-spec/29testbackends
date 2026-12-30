import os
import re
import shutil
import subprocess
import tempfile
import uuid
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple

from docx import Document
from docx.text.paragraph import Paragraph
from docx.table import Table

QUESTION_RE = re.compile(r'^\s*(\d{1,3})[\.\)]\s*(\S.*)?$')
# option marker inside text (inline or line start). Supports Latin/Cyrillic A-D/E
OPT_MARK_RE = re.compile(r'(?:^|(?<=[\s\t]))([A-Fa-f\u0410-\u0415\u0430-\u0435])\s*[\)\.]\s+')


def _norm_space(text: str) -> str:
    text = (text or '').replace('\u00a0', ' ').replace('\ufeff', '').replace('\u200b', '')
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r' *\n *', '\n', text)
    return text.strip()


def _para_text(para: Paragraph) -> str:
    parts = []
    for run in para.runs:
        parts.append(run.text or '')
    return ''.join(parts) if parts else (para.text or '')


def _para_bold_ranges(para: Paragraph) -> List[Tuple[int, int]]:
    ranges: List[Tuple[int, int]] = []
    pos = 0
    for run in para.runs:
        t = run.text or ''
        start = pos
        end = pos + len(t)
        if t.strip() and (run.bold is True or (run.font is not None and run.font.bold is True)):
            ranges.append((start, end))
        pos = end
    return ranges


def _is_para_bold(para: Paragraph) -> bool:
    has_text = False
    all_bold = True
    for run in para.runs:
        t = run.text or ''
        if not t.strip():
            continue
        has_text = True
        b = run.bold is True or (run.font is not None and run.font.bold is True)
        if not b:
            all_bold = False
    return has_text and all_bold


def _bold_ratio(text: str, para: Paragraph) -> float:
    full = _para_text(para)
    if not full.strip() or not text:
        return 0.0
    idx = full.find(text)
    if idx == -1:
        stripped = text.strip()
        idx = full.find(stripped)
        if idx == -1:
            return 1.0 if _is_para_bold(para) else 0.0
        text = stripped
    start, end = idx, idx + len(text)
    bold_ranges = _para_bold_ranges(para)
    if not bold_ranges:
        return 0.0
    bold_chars = 0
    total = 0
    for i in range(start, end):
        ch = full[i]
        if ch.isspace():
            continue
        total += 1
        if any(b0 <= i < b1 for b0, b1 in bold_ranges):
            bold_chars += 1
    return (bold_chars / total) if total > 0 else 0.0


def _iter_block_items(parent):
    """Yield paragraphs and tables in document order."""
    from docx.oxml.text.paragraph import CT_P
    from docx.oxml.table import CT_Tbl
    parent_elm = parent.element.body if hasattr(parent, 'element') else parent
    for child in parent_elm.iterchildren():
        if isinstance(child, CT_P):
            yield Paragraph(child, parent)
        elif isinstance(child, CT_Tbl):
            yield Table(child, parent)


def _extract_images_from_para(para: Paragraph, doc: Document, media_dir: Optional[str], media_url_prefix: str) -> List[str]:
    urls: List[str] = []
    if not media_dir:
        return urls
    os.makedirs(media_dir, exist_ok=True)
    blips = para._element.xpath('.//a:blip')
    for blip in blips:
        embed = blip.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed')
        if not embed:
            continue
        try:
            part = doc.part.related_parts[embed]
        except Exception:
            continue
        content_type = getattr(part, 'content_type', '') or ''
        ext = {
            'image/png': '.png', 'image/jpeg': '.jpg', 'image/jpg': '.jpg',
            'image/gif': '.gif', 'image/webp': '.webp', 'image/bmp': '.bmp',
            'image/emf': '.emf', 'image/wmf': '.wmf',
        }.get(content_type, '')
        if not ext:
            partname = getattr(part, 'partname', '') or ''
            _, ext = os.path.splitext(str(partname))
            if not ext:
                ext = '.png'
        name = f"qimg_{uuid.uuid4().hex[:10]}{ext}"
        out_path = os.path.join(media_dir, name)
        with open(out_path, 'wb') as f:
            f.write(part.blob)
        urls.append(f"{media_url_prefix.rstrip('/')}/{name}" if media_url_prefix else name)
    return urls


def convert_doc_to_docx(input_path: str) -> Tuple[str, Optional[str]]:
    """Convert .doc to .docx using soffice (LibreOffice) or Word COM on Windows.
    Returns (docx_path, temp_dir_to_cleanup_or_None).
    """
    lower = input_path.lower()
    if lower.endswith('.docx'):
        return input_path, None
    if not lower.endswith('.doc'):
        return input_path, None

    tmp_dir = tempfile.mkdtemp(prefix='wordimport_')
    out_dir = tmp_dir

    # 1) try soffice (LibreOffice) - cross-platform
    soffice = shutil.which('soffice') or shutil.which('soffice.exe')
    if not soffice:
        for cand in [
            r'C:\Program Files\LibreOffice\program\soffice.exe',
            r'C:\Program Files (x86)\LibreOffice\program\soffice.exe',
        ]:
            if os.path.exists(cand):
                soffice = cand
                break
    if soffice:
        try:
            subprocess.run(
                [soffice, '--headless', '--nologo', '--nofirststartwizard',
                 '--convert-to', 'docx', '--outdir', out_dir, input_path],
                check=True, capture_output=True, timeout=120
            )
            base = os.path.splitext(os.path.basename(input_path))[0] + '.docx'
            cand = os.path.join(out_dir, base)
            if os.path.exists(cand):
                return cand, tmp_dir
        except Exception:
            pass

    # 2) try MS Word COM (Windows)
    try:
        src_path = os.path.abspath(input_path)
        dst_path = os.path.join(out_dir, os.path.splitext(os.path.basename(input_path))[0] + '.docx')
        ps = r"""
$ErrorActionPreference = "Stop"
$word = New-Object -ComObject Word.Application
$word.Visible = $false
$doc = $word.Documents.Open("SRC")
$doc.SaveAs([ref]"DST", [ref]16)
$doc.Close()
$word.Quit()
""".replace('SRC', src_path.replace("'", "''")).replace('DST', dst_path.replace("'", "''"))
        subprocess.run(['powershell', '-NoProfile', '-Command', ps], check=True, capture_output=True, timeout=120)
        if os.path.exists(dst_path):
            return dst_path, tmp_dir
    except Exception:
        pass

    shutil.rmtree(tmp_dir, ignore_errors=True)
    raise ValueError(".doc faylni o'qib bo'lmadi. LibreOffice (soffice) o'rnating yoki faylni .docx qilib saqlang.")


class _Line:
    __slots__ = ('text', 'bold_ratio', 'images', 'para', 'full_text')

    def __init__(self, text: str, bold_ratio: float = 0.0, images: Optional[List[str]] = None, para=None, full_text: str = ''):
        self.text = text
        self.bold_ratio = bold_ratio
        self.images = images or []
        self.para = para
        self.full_text = full_text or text  # original para text for span bold checks


def _collect_lines(doc: Document, media_dir: Optional[str], media_url_prefix: str) -> List[_Line]:
    lines: List[_Line] = []

    def add_para(para: Paragraph):
        text = _para_text(para).replace('\r', '')
        imgs = _extract_images_from_para(para, doc, media_dir, media_url_prefix)
        raw_parts = text.split('\n') if '\n' in text else [text]
        # image-only paragraph
        if (not raw_parts or all(not (p or '').strip() for p in raw_parts)):
            if imgs:
                lines.append(_Line('', 0.0, imgs, para, ''))
            return
        for i, part in enumerate(raw_parts):
            t = part.strip()
            if not t:
                continue
            br = _bold_ratio(part, para)
            line_imgs = imgs if i == 0 else []
            lines.append(_Line(t, br, line_imgs, para, part))

    def add_table(table: Table):
        for row in table.rows:
            cells = row.cells
            # dedupe merged cells
            seen = set()
            uniq = []
            for c in cells:
                cid = id(c._tc)
                if cid in seen:
                    continue
                seen.add(cid)
                uniq.append(c)
            # For 2-col layouts (side-by-side options/questions) we emit each cell's paragraphs in order.
            # This keeps question/option markers intact; downstream parser splits by markers.
            for c in uniq:
                for para in c.paragraphs:
                    add_para(para)

    for block in _iter_block_items(doc):
        if isinstance(block, Paragraph):
            add_para(block)
        elif isinstance(block, Table):
            add_table(block)
    return lines


def _split_options_from_text(text: str) -> List[Tuple[str, str, int, int]]:
    """Return list of (label, option_text, start, end) found inline in text."""
    matches = list(OPT_MARK_RE.finditer(text))
    if len(matches) == 0:
        return []
    out = []
    for i, m in enumerate(matches):
        label = m.group(1).upper()
        # normalize Cyrillic to Latin A-E where common
        cmap = {'\u0410':'A', '\u0412':'B', '\u0421':'C', '\u0414':'D', '\u0415':'E', '\u0430':'A', '\u0432':'B', '\u0441':'C', '\u0434':'D', '\u0435':'E'}
        label = cmap.get(label, label)
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        opt_text = text[start:end].strip()
        opt_text = opt_text.rstrip()
        if opt_text:
            out.append((label, opt_text, m.start(), end))
    return out


def _line_has_question(line: _Line) -> Optional[Tuple[int, str]]:
    m = QUESTION_RE.match(line.text)
    if not m:
        return None
    num = int(m.group(1))
    rest = (m.group(2) or '').strip()
    return num, rest


# ---------------------------------------------------------------- option / question parsing
# Letter labels: A) A. (A) А) etc. Latin A-F and Cyrillic А-Е
_LETTER_CLASS = r'A-Fa-f\u0410\u0412\u0421\u0414\u0415\u041a\u0420\u0425\u0430\u0432\u0441\u0434\u0435\u043a\u0440\u0445'
_OPT_LETTER_INLINE = re.compile(
    r'(?<![A-Za-z0-9\u0410-\u042f\u0430-\u044f])\(?([' + _LETTER_CLASS + r'])\s*[\)\.]\s*'
)
_OPT_LINE_LETTER = re.compile(
    r'^\s*\(?([' + _LETTER_CLASS + r'])\s*[\)\.]\s*(.*)$'
)
_OPT_LINE_NUM = re.compile(r'^\s*\(?(\d{1,2})\s*[\)\.]\s*(.*)$')
_QUESTION_LINE = re.compile(r'^\s*(\d{1,3})\s*\.\s*(.*)$')
_QUESTION_PAREN = re.compile(r'^\s*(\d{1,3})\s*\)\s*(.*)$')
_ANSWER_KEY_LINE = re.compile(
    r'(?:javob(?:lar)?|answer(?:s)?|kalit|to\'g\'ri\s+javob)\s*[:\-]?\s*(.*)$',
    re.IGNORECASE,
)
_PAIR_RE = re.compile(r'(\d{1,3})\s*[\.\-)\s]\s*\(?([' + _LETTER_CLASS + r'])\)?(?=$|[\s,;|])', re.IGNORECASE)
_LETTER_MAP = {'\u0410':'A','\u0412':'B','\u0421':'C','\u0414':'D','\u0415':'E','\u041a':'K','\u0420':'P','\u0425':'X',
               '\u0430':'A','\u0432':'B','\u0441':'C','\u0434':'D','\u0435':'E','\u043a':'K','\u0440':'P','\u0445':'X'}


def _norm_label(ch: str) -> str:
    return _LETTER_MAP.get(ch, ch.upper())


def _char_styles(para: Paragraph) -> Tuple[str, List[bool], List[bool], List[bool]]:
    """Return (text, bold_flags, underline_flags, highlight_flags) aligned per character."""
    chars: List[str] = []
    bold: List[bool] = []
    underline: List[bool] = []
    highlight: List[bool] = []
    for run in para.runs:
        t = run.text or ''
        if not t:
            continue
        is_bold = run.bold is True or (run.font is not None and run.font.bold is True)
        is_ul = run.underline is True or (run.font is not None and run.font.underline is True)
        rPr = getattr(run._element, 'rPr', None)
        is_hl = False
        color = None
        if rPr is not None:
            shd = rPr.find('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}shd')
            hl = rPr.find('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}highlight')
            if shd is not None or hl is not None:
                is_hl = True
            color_el = rPr.find('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}color')
            if color_el is not None and color_el.get('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val'):
                val = str(color_el.get('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val'))
                if val.lower() not in ('000000', 'auto', ''):
                    color = val
        # non-black font color also a correct-answer signal
        if color is not None:
            is_hl = True
        chars.extend(t)
        bold.extend([is_bold] * len(t))
        underline.extend([is_ul] * len(t))
        highlight.extend([is_hl] * len(t))
    if not chars and para.text:
        t = para.text
        return t, [False] * len(t), [False] * len(t), [False] * len(t)
    return ''.join(chars), bold, underline, highlight


def _span_emphasis(text: str, bold: List[bool], underline: List[bool], highlight: List[bool],
                   start: int, end: int) -> bool:
    """True if a span looks marked as correct (bold / underline / highlight / * / ✓)."""
    lo = max(0, start)
    hi = min(len(text), end)
    seg = text[lo:hi]
    if not seg.strip():
        return False
    total = 0
    marked = 0
    for i in range(lo, hi):
        if text[i].isspace():
            continue
        total += 1
        if (i < len(bold) and bold[i]) or (i < len(underline) and underline[i]) or (i < len(highlight) and highlight[i]):
            marked += 1
    if total > 0 and marked / total >= 0.55:
        return True
    # explicit marker characters
    if seg.strip().startswith(('*', '✓', '✅', '+', '»')) or seg.strip().endswith(('*', '✓', '✅')):
        return True
    return False


def _clean_option_text(text: str) -> str:
    t = _norm_space(text)
    t = re.sub(r'^[\*✓✅\+»\-\s]+', '', t)
    t = re.sub(r'[\*\s]+$', '', t)
    return t.strip()


def _split_inline_options(text: str) -> List[Tuple[str, str, int, int]]:
    """Find letter option markers inside a text; return (label, text, span_start, span_end)."""
    matches = list(_OPT_LETTER_INLINE.finditer(text))
    if len(matches) < 2:
        return []
    # require labels to be mostly sequential/alphabetical to avoid false positives
    labels = [_norm_label(m.group(1)) for m in matches]
    out = []
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end]
        if body.strip():
            out.append((labels[i], body, m.start(1), end))
    # Only accept if at least 2 distinct labels and they look like A,B,C...
    if len({l for l, *_ in out}) < 2:
        return []
    return out


class _RichLine:
    __slots__ = ('text', 'bold', 'underline', 'highlight', 'images', 'para')
    def __init__(self, text, bold, underline, highlight, images=None, para=None):
        self.text = text
        self.bold = bold
        self.underline = underline
        self.highlight = highlight
        self.images = images or []
        self.para = para

    def emphasis(self, start: int, end: int) -> bool:
        return _span_emphasis(self.text, self.bold, self.underline, self.highlight, start, end)


def _collect_rich_lines(doc: Document, media_dir: Optional[str], media_url_prefix: str) -> List[_RichLine]:
    from docx.oxml.text.paragraph import CT_P
    from docx.oxml.table import CT_Tbl
    lines: List[_RichLine] = []

    def add_para(para: Paragraph):
        raw, b, u, h = _char_styles(para)
        raw = raw.replace('\r', '')
        imgs = _extract_images_from_para(para, doc, media_dir, media_url_prefix)
        parts = raw.split('\n')
        offset = 0
        for idx, part in enumerate(parts):
            end = offset + len(part)
            if part.strip():
                lines.append(_RichLine(part.strip(), b[offset:end], u[offset:end], h[offset:end],
                                       imgs if idx == 0 else [], para))
            elif idx == 0 and imgs:
                lines.append(_RichLine('', [], [], [], imgs, para))
            offset = end + 1  # +1 for the newline char

    def walk_container(container):
        for child in container.iterchildren():
            if isinstance(child, CT_P):
                add_para(Paragraph(child, doc))
            elif isinstance(child, CT_Tbl):
                table = Table(child, doc)
                for row in table.rows:
                    seen = set()
                    for cell in row.cells:
                        if id(cell._tc) in seen:
                            continue
                        seen.add(id(cell._tc))
                        walk_container(cell._tc)

    walk_container(doc.element.body)
    return lines


def _apply_answer_key(key_text: str, key_map: Dict[int, str]) -> None:
    """Parse patterns like '1-A, 2-C, 3-D' or '1. A  2. B'."""
    for m in _PAIR_RE.finditer(key_text or ''):
        key_map[int(m.group(1))] = _norm_label(m.group(2))


def parse_docx_to_questions(
    file_bytes: bytes,
    filename: str = 'test.docx',
    media_dir: Optional[str] = None,
    media_url_prefix: str = '/media/question_images',
) -> Dict[str, Any]:
    """Parse a .doc/.docx test file into structured questions (no AI)."""
    warnings: List[str] = []
    name_lower = (filename or '').lower()

    tmp_src_dir = None
    try:
        tmp_src_dir = tempfile.mkdtemp(prefix='wordsrc_')
        src_name = 'input.docx' if name_lower.endswith('.docx') else ('input.doc' if name_lower.endswith('.doc') else 'input.docx')
        src_path = os.path.join(tmp_src_dir, src_name)
        with open(src_path, 'wb') as f:
            f.write(file_bytes)
        docx_path, conv_tmp = convert_doc_to_docx(src_path)
        doc = Document(docx_path)
        lines = _collect_rich_lines(doc, media_dir, media_url_prefix)
        if docx_path != src_path:
            conv_parent = os.path.dirname(docx_path)
            if conv_parent and os.path.basename(conv_parent).startswith('wordimport_'):
                shutil.rmtree(conv_parent, ignore_errors=True)
    except Exception as e:
        raise ValueError(str(e) or 'Word faylni o`qib bo`lmadi.')
    finally:
        if tmp_src_dir and os.path.isdir(tmp_src_dir):
            shutil.rmtree(tmp_src_dir, ignore_errors=True)

    # ---- pass 1: separate answer-key lines from body lines ----
    key_map: Dict[int, str] = {}
    body_lines: List[_RichLine] = []
    for ln in lines:
        t = ln.text.strip()
        if not t:
            continue
        km = _ANSWER_KEY_LINE.match(t)
        if km:
            before = len(key_map)
            _apply_answer_key(km.group(1), key_map)
            # If the whole line is basically answer pairs, skip as body
            rest = re.sub(r'\d{1,3}\s*[\.\-)\s]\s*\(?[' + _LETTER_CLASS + r']\)?', '', km.group(1))
            if len(key_map) > before and len(rest.strip(' ,;|\t')) < 8:
                continue
        body_lines.append(ln)
    # also detect trailing compact key like "1A 2C 3D 4B" or "1-A 2-C"
    if not key_map:
        for ln in body_lines[-8:]:
            _apply_answer_key(ln.text, key_map)

    # ---- pass 2: build questions ----
    questions: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    cur_opt: Optional[Dict[str, Any]] = None
    seen_numbers: List[int] = []

    def flush_option():
        nonlocal cur_opt
        if cur is not None and cur_opt is not None:
            txt = _clean_option_text(cur_opt['text'])
            if txt:
                cur['options'].append({'label': cur_opt['label'], 'text': txt,
                                       'is_correct': bool(cur_opt['_em'])})
        cur_opt = None

    def flush_question():
        nonlocal cur, cur_opt
        if cur is None:
            return
        flush_option()
        cur['question_text'] = _norm_space(cur['question_text'])
        imgs = cur.pop('_images', [])
        cur['image'] = imgs[0] if imgs else None
        if cur['question_text'] or cur['options'] or cur['image']:
            questions.append(cur)
        cur = None
        cur_opt = None

    def start_question(num: int, rest: str, ln: _RichLine):
        nonlocal cur, cur_opt
        flush_question()
        cur = {
            'number': num, 'question_text': rest.strip(), 'image': None,
            'options': [], 'correct_answer': None, '_images': list(ln.images),
            '_order': len(questions),
        }
        cur_opt = None
        if rest:
            inline = _split_inline_options(rest)
            if inline:
                cur['question_text'] = rest[:inline[0][2]].strip()
                for (label, body, s, e) in inline:
                    txt = _clean_option_text(body)
                    if txt:
                        cur['options'].append({'label': label, 'text': txt,
                                               'is_correct': ln.emphasis(s, e)})

    def ensure_question():
        nonlocal cur
        if cur is None:
            cur = {'number': 0, 'question_text': '', 'image': None,
                   'options': [], 'correct_answer': None, '_images': [], '_order': len(questions)}

    for ln in body_lines:
        t = ln.text.strip()
        if not t and ln.images:
            ensure_question()
            cur['_images'].extend(ln.images)
            continue
        if not t:
            continue

        qm = _QUESTION_LINE.match(t)
        if not qm and cur is None:
            qm = _QUESTION_PAREN.match(t)
        if qm and len(qm.group(1)) <= 3:
            num = int(qm.group(1))
            rest = (qm.group(2) or '').strip()
            start_question(num, rest, ln)
            seen_numbers.append(num)
            continue

        # numbered options 1) 2) 3) 4) inside a question
        nm = _OPT_LINE_NUM.match(t)
        if nm and cur is not None and 1 <= int(nm.group(1)) <= 8:
            inline = _split_inline_options(t)
            if inline and len(inline) >= 2:
                flush_option()
                for (label, body, s, e) in inline:
                    txt = _clean_option_text(body)
                    if txt:
                        cur['options'].append({'label': label, 'text': txt, 'is_correct': ln.emphasis(s, e)})
                cur_opt = None
            else:
                flush_option()
                idx = int(nm.group(1))
                label = chr(64 + idx)  # 1->A, 2->B...
                body = nm.group(2) or ''
                cur_opt = {'label': label, 'text': body, '_em': ln.emphasis(len(t) - len(body), len(t))}
            continue

        # letter option at line start
        lm = _OPT_LINE_LETTER.match(t)
        if lm and cur is not None:
            label = _norm_label(lm.group(1))
            inline = _split_inline_options(t)
            if len(inline) >= 2:
                flush_option()
                for (lab, body, s, e) in inline:
                    txt = _clean_option_text(body)
                    if txt:
                        cur['options'].append({'label': lab, 'text': txt, 'is_correct': ln.emphasis(s, e)})
                cur_opt = None
            else:
                flush_option()
                body = lm.group(2) or ''
                cur_opt = {'label': label, 'text': body, '_em': ln.emphasis(len(t) - len(body), len(t))}
            continue

        # inline letter options not at line start
        if cur is not None:
            inline = _split_inline_options(t)
            if len(inline) >= 2:
                flush_option()
                for (lab, body, s, e) in inline:
                    txt = _clean_option_text(body)
                    if txt:
                        cur['options'].append({'label': lab, 'text': txt, 'is_correct': ln.emphasis(s, e)})
                cur_opt = None
                continue

        # continuation
        if cur is None:
            continue
        if cur_opt is not None:
            cur_opt['text'] = (cur_opt['text'] + ' ' + t).strip()
            if ln.emphasis(0, len(t)):
                cur_opt['_em'] = True
        elif len(cur['options']) == 0:
            cur['question_text'] = (cur['question_text'] + ' ' + t).strip() if cur['question_text'] else t
            if ln.images:
                cur['_images'].extend(ln.images)
        elif cur['options']:
            cur['options'][-1]['text'] = (cur['options'][-1]['text'] + ' ' + t).strip()

    flush_question()

    # ---- pass 3: restore order for 2-column layouts & apply answer key ----
    # If question numbers are sequential-ish and out of document order, sort by number.
    numbered = [q for q in questions if q['number'] > 0]
    if len(numbered) >= 2:
        nums = [q['number'] for q in numbered]
        monotonic = all(nums[i] < nums[i + 1] for i in range(len(nums) - 1))
        if not monotonic and len(set(nums)) >= max(2, len(numbered) // 2):
            # sort all: numbered by number, unnumbered keep relative position
            questions.sort(key=lambda q: (q['number'] if q['number'] > 0 else 10 ** 6, q['_order']))

    cleaned = []
    for idx, q in enumerate(questions, start=1):
        opts = q.get('options') or []
        correct_labels = [o['label'] for o in opts if o.get('is_correct')]
        # answer key overrides bold
        qnum = q.get('number') or idx
        if qnum in key_map:
            key_label = key_map[qnum]
            if any(o['label'] == key_label for o in opts):
                for o in opts:
                    o['is_correct'] = (o['label'] == key_label)
                correct_labels = [key_label]
        reasons = []
        qtext = q.get('question_text') or ''
        if not qtext:
            reasons.append('Savol matni topilmadi')
        if len(opts) < 2:
            reasons.append('Variantlar 2 tadan kam')
        elif len(opts) not in (4, 5):
            reasons.append(f'Variantlar soni: {len(opts)} (4 ta kutilgan)')
        if len(correct_labels) == 0:
            reasons.append("To'g'ri javob (bold/kalit) aniqlanmadi")
        elif len(correct_labels) > 1:
            reasons.append(f"Bir nechta belgilangan javob: {', '.join(correct_labels)}")
        cleaned.append({
            'number': qnum,
            'question_text': qtext,
            'image': q.get('image'),
            'image_url': q.get('image'),
            'image_path': q.get('image'),
            'options': [{'label': o['label'], 'text': o['text'], 'is_correct': bool(o.get('is_correct'))} for o in opts],
            'correct_answer': correct_labels[0] if len(correct_labels) == 1 else (correct_labels[0] if correct_labels else None),
            'needs_review': len(reasons) > 0,
            'review_reasons': reasons,
        })

    if not cleaned:
        warnings.append('Savollar topilmadi. Hujjat formatini tekshiring (1. ... A) ... B) ...).')
    title = os.path.splitext(os.path.basename(filename or 'test'))[0][:200]
    return {'title': title, 'questions': cleaned, 'warnings': warnings}


def render_word_to_html(file_bytes: bytes, filename: str = 'test.docx', image_uploader=None):
    """Render .doc/.docx to formatted HTML + plain text for side-by-side preview.

    image_uploader: optional callable(blob: bytes, content_type: str, ext: str) -> public_url
    Returns: {"html": str, "text": str, "imageCount": int}
    """
    import mammoth
    import tempfile

    name_lower = (filename or '').lower()
    tmp_src_dir = None
    try:
        if name_lower.endswith('.doc') and not name_lower.endswith('.docx'):
            tmp_src_dir = tempfile.mkdtemp(prefix='wordprev_')
            src = os.path.join(tmp_src_dir, 'input.doc')
            with open(src, 'wb') as f:
                f.write(file_bytes)
            docx_path, conv_tmp = convert_doc_to_docx(src)
            with open(docx_path, 'rb') as f:
                file_bytes = f.read()
            if conv_tmp and os.path.isdir(conv_tmp):
                shutil.rmtree(conv_tmp, ignore_errors=True)
        elif not name_lower.endswith('.docx'):
            raise ValueError('Faqat .doc yoki .docx fayl qo`llab-quvvatlanadi.')

        state = {'count': 0, 'failed': 0}

        def _convert_image(image):
            # mammoth passes dict with 'content_type' and 'src' (data uri) or bytes via convert_image
            try:
                blob = image.open() if callable(getattr(image, 'open', None)) else None
                content_type = (image.content_type or 'image/png') if hasattr(image, 'content_type') else 'image/png'
                if blob is None:
                    src_val = image.get('src', '') if isinstance(image, dict) else getattr(image, 'src', '')
                    if src_val and ',' in src_val:
                        import base64
                        blob = BytesIO(base64.b64decode(src_val.split(',', 1)[1]))
                    else:
                        state['failed'] += 1
                        return {'src': '', 'alt': 'rasm'}
                data = blob.read()
            except Exception:
                state['failed'] += 1
                return {'src': '', 'alt': 'rasm'}

            ct_map = {
                'image/png': '.png', 'image/jpeg': '.jpg', 'image/jpg': '.jpg',
                'image/gif': '.gif', 'image/webp': '.webp', 'image/bmp': '.bmp',
            }
            ext = ct_map.get(content_type, '.png')
            state['count'] += 1
            if image_uploader is None:
                return {'src': '', 'alt': 'rasm'}
            try:
                url = image_uploader(data, content_type, ext)
                return {'src': url, 'alt': 'rasm'}
            except Exception:
                state['failed'] += 1
                return {'src': '', 'alt': 'rasm'}

        html_result = mammoth.convert_to_html(BytesIO(file_bytes), convert_image=_convert_image)
        import re as _re
        html = html_result.value or ''
        # strip empty image tags when upload not configured
        html = _re.sub(r'<img[^>]*src=""[^>]*/?>', '', html)
        plain = _re.sub(r'<[^>]+>', ' ', html)
        plain = _norm_space(_re.sub(r'[ \t]+', ' ', plain))
        return {'html': html, 'text': plain, 'imageCount': state['count']}
    finally:
        if tmp_src_dir and os.path.isdir(tmp_src_dir):
            shutil.rmtree(tmp_src_dir, ignore_errors=True)
