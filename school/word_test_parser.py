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


def _line_option(line: _Line) -> Optional[Tuple[str, str]]:
    m = re.match(r'^\s*([A-Fa-f?-??-?])\s*[\)\.]\s*(.*)$', line.text)
    if not m:
        return None
    label = m.group(1).upper()
    cmap = {'\u0410':'A', '\u0412':'B', '\u0421':'C', '\u0414':'D', '\u0415':'E', '\u0430':'A', '\u0432':'B', '\u0441':'C', '\u0434':'D', '\u0435':'E'}
    label = cmap.get(label, label)
    return label, (m.group(2) or '').strip()


def parse_docx_to_questions(
    file_bytes: bytes,
    filename: str = 'test.docx',
    media_dir: Optional[str] = None,
    media_url_prefix: str = '/media/question_images',
) -> Dict[str, Any]:
    """Parse a .doc/.docx test file into structured questions.

    Returns:
      {
        "title": str,
        "questions": [
           {
             "number": int,
             "question_text": str,
             "image": str|None,
             "options": [{"label":"A","text":"...","is_correct":bool}, ...],
             "correct_answer": "A"|None,
             "needs_review": bool,
             "review_reasons": [str]
           }, ...
        ],
        "warnings": [str]
      }
    """
    warnings: List[str] = []
    name_lower = (filename or '').lower()

    tmp_src_dir = None
    docx_path = None
    try:
        tmp_src_dir = tempfile.mkdtemp(prefix='wordsrc_')
        src_name = 'input.docx' if name_lower.endswith('.docx') else ('input.doc' if name_lower.endswith('.doc') else 'input.docx')
        src_path = os.path.join(tmp_src_dir, src_name)
        with open(src_path, 'wb') as f:
            f.write(file_bytes)

        docx_path, conv_tmp = convert_doc_to_docx(src_path)
        try:
            doc = Document(docx_path)
        finally:
            # cleanup conversion temp, but keep src tmp until end
            if conv_tmp and os.path.isdir(conv_tmp):
                # if docx_path is inside conv_tmp we already loaded it into memory? python-docx reads on open; safe to keep until after
                pass
        lines = _collect_lines(doc, media_dir, media_url_prefix)

        # cleanup conv tmp after reading
        # (safe because Document() read file)
        # find conv tmp dir by checking parent
        if docx_path != src_path:
            conv_parent = os.path.dirname(docx_path)
            if conv_parent and os.path.basename(conv_parent).startswith('wordimport_'):
                shutil.rmtree(conv_parent, ignore_errors=True)
    except Exception as e:
        if tmp_src_dir and os.path.isdir(tmp_src_dir):
            shutil.rmtree(tmp_src_dir, ignore_errors=True)
        raise
    finally:
        if tmp_src_dir and os.path.isdir(tmp_src_dir):
            shutil.rmtree(tmp_src_dir, ignore_errors=True)

    # ---- build questions ----
    questions: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    cur_opt: Optional[Dict[str, Any]] = None

    def flush_option():
        nonlocal cur_opt
        if cur and cur_opt is not None:
            cur_opt['text'] = _norm_space(cur_opt['text'])
            if cur_opt['text']:
                cur['options'].append(cur_opt)
        cur_opt = None

    def flush_question():
        nonlocal cur, cur_opt
        if cur is None:
            return
        flush_option()
        # finalize
        qtext = _norm_space(cur.get('question_text', ''))
        cur['question_text'] = qtext
        # mark correct by bold ratio
        for opt in cur['options']:
            opt['is_correct'] = bool(opt.get('_bold', False))
            opt.pop('_bold', None)
            opt.pop('_bold_chars', None)
            opt.pop('_total_chars', None)
        # if none bold but exactly one option had whole-line bold marker
        corrects = [o['label'] for o in cur['options'] if o.get('is_correct')]
        cur['correct_answer'] = corrects[0] if len(corrects) == 1 else (corrects[0] if corrects else None)
        # needs_review
        reasons = []
        if not qtext:
            reasons.append('Savol matni topilmadi')
        if len(cur['options']) < 2:
            reasons.append('Variantlar 2 tadan kam')
        if len(cur['options']) != 4:
            # common case 4; flag if not 4 but still allow
            if len(cur['options']) > 0:
                reasons.append(f"Variantlar soni: {len(cur['options'])} (4 ta kutilgan)")
        if len(corrects) == 0:
            reasons.append("To'g'ri javob (bold) aniqlanmadi")
        if len(corrects) > 1:
            reasons.append(f"Bir nechta bold variant: {', '.join(corrects)}")
        cur['needs_review'] = len(reasons) > 0
        cur['review_reasons'] = reasons
        # image: pick first
        imgs = cur.get('_images') or []
        cur['image'] = imgs[0] if imgs else None
        if len(imgs) > 1:
            cur['extra_images'] = imgs[1:]
        cur.pop('_images', None)
        # keep only valid
        if qtext or cur['options'] or cur['image']:
            questions.append(cur)
        cur = None
        cur_opt = None

    def start_question(num: int, rest: str, line: _Line):
        nonlocal cur, cur_opt
        flush_question()
        cur = {
            'number': num,
            'question_text': rest.strip(),
            'image': None,
            'options': [],
            'correct_answer': None,
            'needs_review': False,
            'review_reasons': [],
            '_images': list(line.images),
        }
        cur_opt = None
        # maybe options inline in rest
        if rest:
            inline = _split_options_from_text(rest)
            if inline:
                # question text is before first option
                first_start = inline[0][2]
                cur['question_text'] = rest[:first_start].strip()
                for (label, opt_text, _s, _e) in inline:
                    # detect boldness by checking the option span in original full text
                    # use line.full_text for ratio over the option span
                    is_bold = _bold_ratio(opt_text, line.para) >= 0.6 if line.para is not None else False
                    # also if whole para bold
                    if not is_bold and line.para is not None:
                        is_bold = _bold_ratio(label + ') ' + opt_text, line.para) >= 0.8
                    cur['options'].append({'label': label, 'text': _norm_space(opt_text), 'is_correct': False, '_bold': is_bold})

    def ensure_question():
        nonlocal cur
        if cur is None:
            cur = {
                'number': len(questions) + 1,
                'question_text': '',
                'image': None,
                'options': [],
                'correct_answer': None,
                'needs_review': False,
                'review_reasons': [],
                '_images': [],
            }

    for line in lines:
        # image-only line
        if not line.text and line.images:
            ensure_question()
            cur['_images'].extend(line.images)
            continue
        if not line.text:
            continue

        qmatch = _line_has_question(line)
        if qmatch:
            num, rest = qmatch
            # but ignore if it looks like an option line like "1) foo" inside options? heuristic:
            # if we already have a current question and it has no options yet and rest starts with option-like maybe not
            start_question(num, rest, line)
            continue

        # option line?
        optm = _line_option(line)
        if optm and cur is not None:
            flush_option()
            label, opt_text = optm
            # inline more options in same line
            inline = _split_options_from_text(line.text)
            if len(inline) >= 2:
                # multiple options in one line
                for (lab, otext, _s, _e) in inline:
                    is_bold = _bold_ratio(otext, line.para) >= 0.6 if line.para is not None else (line.bold_ratio >= 0.6)
                    cur['options'].append({'label': lab, 'text': _norm_space(otext), 'is_correct': False, '_bold': is_bold})
                cur_opt = None
            else:
                is_bold = False
                if line.para is not None:
                    # check boldness of the option text span
                    is_bold = _bold_ratio(opt_text, line.para) >= 0.6
                    if not is_bold and line.bold_ratio >= 0.95:
                        is_bold = True
                else:
                    is_bold = line.bold_ratio >= 0.6
                cur_opt = {'label': label, 'text': opt_text, 'is_correct': False, '_bold': is_bold}
            continue

        # line contains inline options but didn't start with option marker (continuation + options)
        if cur is not None:
            inline = _split_options_from_text(line.text)
            if len(inline) >= 2:
                # treat as options line
                flush_option()
                for (lab, otext, _s, _e) in inline:
                    is_bold = _bold_ratio(otext, line.para) >= 0.6 if line.para is not None else (line.bold_ratio >= 0.6)
                    cur['options'].append({'label': lab, 'text': _norm_space(otext), 'is_correct': False, '_bold': is_bold})
                cur_opt = None
                continue

        # continuation: append to current option or question text
        if cur is None:
            # stray text before first question -> ignore but warn once
            continue
        if cur_opt is not None:
            # continuation of option
            cur_opt['text'] = (cur_opt['text'] + ' ' + line.text).strip()
            # if this continuation is bold, keep bold flag
            if line.para is not None and _bold_ratio(line.text, line.para) >= 0.6:
                cur_opt['_bold'] = True
        elif len(cur['options']) == 0:
            # continuation of question text
            if cur['question_text']:
                cur['question_text'] = cur['question_text'] + ' ' + line.text
            else:
                cur['question_text'] = line.text
            if line.images:
                cur['_images'].extend(line.images)
        else:
            # after options, maybe extra text - append to last option as continuation
            if cur['options']:
                cur['options'][-1]['text'] = (cur['options'][-1]['text'] + ' ' + line.text).strip()

    flush_question()

    # post-process: normalize labels, ensure is_correct boolean
    cleaned = []
    for q in questions:
        opts = []
        for o in q.get('options', []):
            opts.append({
                'label': o.get('label'),
                'text': _norm_space(o.get('text', '')),
                'is_correct': bool(o.get('is_correct')),
            })
        corrects = [o['label'] for o in opts if o['is_correct']]
        reasons = list(q.get('review_reasons') or [])
        # recompute reasons cleanly
        reasons = []
        if not q.get('question_text'):
            reasons.append('Savol matni topilmadi')
        if len(opts) < 2:
            reasons.append('Variantlar 2 tadan kam')
        if len(opts) not in (4, 5) and len(opts) > 0:
            reasons.append(f"Variantlar soni: {len(opts)} (4 ta kutilgan)")
        if len(corrects) == 0:
            reasons.append("To'g'ri javob (bold) aniqlanmadi")
        if len(corrects) > 1:
            reasons.append(f"Bir nechta bold variant: {', '.join(corrects)}")
        cleaned.append({
            'number': q.get('number'),
            'question_text': q.get('question_text', ''),
            'image': q.get('image'),
            'image_url': q.get('image'),
            'image_path': q.get('image'),
            'options': opts,
            'correct_answer': corrects[0] if len(corrects) == 1 else (corrects[0] if corrects else None),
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
