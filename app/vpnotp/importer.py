"""파일로 여러 계정 추가: 양식 만들기와 업로드 파일 읽기 (Python 표준 라이브러리만 사용).

지원 형식
  .xlsx           엑셀 2007 이후 (첫 번째 시트)
  .txt / .csv     탭 또는 쉼표로 구분, UTF-8(BOM 포함 가능) 또는 CP949(한글 윈도우 메모장·엑셀 기본)
지원하지 않는 형식
  .xls            엑셀 97-2003 → .xlsx 로 다시 저장해 달라고 안내
양식은 머리글(계정, 이름, 메일, 부서, 메모) 한 줄만 들어 있다. 부서는 비워도 되고, 조직도에 없는 이름이면 최상위에 새로 만든다.
"""
import csv
import io
import re
import zipfile
from xml.etree import ElementTree as ET

from .errors import AppError

HEADERS = ["계정", "이름", "메일", "부서", "메모"]
ALIASES = {
    "계정": "username", "아이디": "username", "계정명": "username", "id": "username", "username": "username",
    "account": "username", "user": "username",
    "이름": "name", "성명": "name", "name": "name",
    "메일": "email", "이메일": "email", "메일주소": "email", "email": "email", "e-mail": "email", "mail": "email",
    "메모": "memo", "비고": "memo", "memo": "memo", "note": "memo",
    "부서": "dept", "부서명": "dept", "팀": "dept", "dept": "dept", "department": "dept",
}
REQUIRED = ("username", "name", "email")
MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 500
MAX_XML = 20 * 1024 * 1024

NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"


class ImportFileError(AppError):
    pass


# ---- 양식 -------------------------------------------------------------------------
def template_txt(headers=None, rows=None):
    """탭으로 구분한 UTF-8(BOM) 텍스트. 메모장·엑셀 모두에서 한글이 깨지지 않는다."""
    lines = ["\t".join(headers or HEADERS)] + ["\t".join(str(c).replace("\t", " ") for c in r) for r in (rows or [])]
    return ("\ufeff" + "\r\n".join(lines) + "\r\n").encode("utf-8")


def _esc(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def template_xlsx(headers=None, rows=None, sheet="계정", widths=None):
    """머리글 + (있으면) 내용 줄이 든 .xlsx (머리글 굵게, 열 너비 지정, 첫 줄 고정, 모든 칸 글자 형식)."""
    headers = headers or HEADERS
    widths = widths or [22, 16, 34, 18, 28]
    cells = "".join('<c r="%s1" t="inlineStr" s="1"><is><t>%s</t></is></c>' % (chr(65 + i), _esc(h))
                    for i, h in enumerate(headers))
    body = '<row r="1">%s</row>' % cells
    for n, r in enumerate(rows or [], start=2):
        body += '<row r="%d">%s</row>' % (n, "".join('<c r="%s%d" t="inlineStr" s="2"><is><t xml:space="preserve">%s</t></is></c>' % (
            chr(65 + i), n, _esc(str(v))) for i, v in enumerate(r) if str(v) != ""))
    cols = "".join('<col min="%d" max="%d" width="%d" style="2" customWidth="1"/>' % (i + 1, i + 1, widths[i] if i < len(widths) else 20)
                   for i in range(len(headers)))
    files = {
        "[Content_Types].xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            '</Types>',
        "_rels/.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="%s">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>' % NS_PKG,
        "xl/workbook.xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="%s" xmlns:r="%s"><sheets><sheet name="%s" sheetId="1" r:id="rId1"/></sheets></workbook>' % (NS_MAIN, NS_REL, _esc(sheet)),
        "xl/_rels/workbook.xml.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="%s">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '</Relationships>' % NS_PKG,
        "xl/styles.xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="%s">'
            '<fonts count="2"><font><sz val="11"/><name val="Arial"/></font><font><b/><sz val="11"/><name val="Arial"/></font></fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="3"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
            '<xf numFmtId="49" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs>'
            '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
            '</styleSheet>' % NS_MAIN,
        "xl/worksheets/sheet1.xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="%s">'
            '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
            '<sheetFormatPr defaultRowHeight="15"/>'
            '<cols>%s</cols><sheetData>%s</sheetData></worksheet>' % (NS_MAIN, cols, body),
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in ("[Content_Types].xml", "_rels/.rels", "xl/workbook.xml", "xl/_rels/workbook.xml.rels",
                     "xl/styles.xml", "xl/worksheets/sheet1.xml"):
            zf.writestr(name, files[name])
    return buf.getvalue()


# ---- 읽기 -------------------------------------------------------------------------
def read_table(filename, data):
    """업로드 파일 → 행 목록(문자열 목록)."""
    name = (filename or "").lower()
    if not data:
        raise ImportFileError("파일이 비어 있습니다", "선택한 파일에 내용이 없습니다", "양식에 계정을 채운 뒤 다시 올리세요")
    if len(data) > MAX_BYTES:
        raise ImportFileError("파일이 너무 큽니다", "%.1fMB 로 2MB 를 넘습니다" % (len(data) / 1048576.0),
                              "%d명 이하로 나눠서 올리세요" % MAX_ROWS)
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" or name.endswith(".xls"):
        raise ImportFileError("엑셀 97-2003 형식(.xls)은 읽을 수 없습니다", "예전 엑셀 형식입니다",
                              "엑셀에서 '다른 이름으로 저장 > Excel 통합 문서(*.xlsx)'로 저장한 뒤 올리세요")
    if data[:4] == b"PK\x03\x04":
        return _read_xlsx(data)
    if name.endswith((".xlsx", ".xlsm")):
        raise ImportFileError("엑셀 파일을 읽지 못했습니다", "확장자는 .xlsx 인데 내용이 엑셀 형식이 아닙니다",
                              "엑셀에서 다시 저장하거나 웹의 양식을 내려받아 쓰세요")
    if not name.endswith((".txt", ".csv", ".tsv")):
        raise ImportFileError("지원하지 않는 파일입니다", "파일 이름: %s" % (filename or "(없음)"),
                              "엑셀(.xlsx) 또는 텍스트(.txt, .csv) 파일을 올리세요")
    return _read_text(data)


def _decode(data):
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16")
    for enc in ("utf-8-sig", "cp949"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ImportFileError("텍스트 파일의 글자를 읽지 못했습니다", "UTF-8 도 CP949(한글 윈도우)도 아닌 인코딩입니다",
                          "메모장에서 '다른 이름으로 저장 > 인코딩: UTF-8'로 저장하세요")


def _read_text(data):
    text = _decode(data)
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    delim = "\t" if "\t" in first else ("," if "," in first else ("；" if "；" in first else ";" if ";" in first else "\t"))
    if "\x00" in text:
        raise ImportFileError("텍스트 파일이 아닙니다", "파일 안에 이진 데이터가 들어 있습니다", "엑셀(.xlsx)이나 텍스트(.txt)로 저장하세요")
    return [row for row in csv.reader(io.StringIO(text), delimiter=delim)]


def _col_index(ref):
    letters = re.match(r"([A-Z]+)", ref or "")
    if not letters:
        return None
    n = 0
    for ch in letters.group(1):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _read_xlsx(data):
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ImportFileError("엑셀 파일을 읽지 못했습니다", "파일이 손상됐거나 엑셀 형식이 아닙니다", "엑셀에서 다시 저장한 뒤 올리세요")
    infos = {i.filename: i for i in zf.infolist()}
    if sum(i.file_size for i in infos.values()) > 5 * MAX_XML:
        raise ImportFileError("엑셀 파일이 너무 큽니다", "압축을 푼 크기가 지나치게 큽니다", "계정 목록만 남겨 다시 저장하세요")

    def xml(path):
        if path not in infos:
            raise ImportFileError("엑셀 파일을 읽지 못했습니다", "필요한 부분(%s)이 없습니다" % path, "엑셀에서 다시 저장하세요")
        if infos[path].file_size > MAX_XML:
            raise ImportFileError("엑셀 파일이 너무 큽니다", "%s 가 20MB 를 넘습니다" % path, "계정 목록만 남겨 다시 저장하세요")
        raw = zf.read(path)
        if b"<!DOCTYPE" in raw[:4096].upper():
            raise ImportFileError("엑셀 파일을 읽지 못했습니다", "허용하지 않는 XML 선언(DOCTYPE)이 들어 있습니다", "엑셀에서 다시 저장하세요")
        try:
            return ET.fromstring(raw)
        except ET.ParseError as exc:
            raise ImportFileError("엑셀 파일을 읽지 못했습니다", "%s 형식 오류: %s" % (path, exc), "엑셀에서 다시 저장하세요")

    m = "{%s}" % NS_MAIN
    wb = xml("xl/workbook.xml")
    sheet = wb.find("%ssheets/%ssheet" % (m, m))
    if sheet is None:
        raise ImportFileError("엑셀 파일을 읽지 못했습니다", "시트가 없습니다", "양식을 내려받아 쓰세요")
    rid = sheet.get("{%s}id" % NS_REL)
    target = "worksheets/sheet1.xml"
    if "xl/_rels/workbook.xml.rels" in infos and rid:
        for rel in xml("xl/_rels/workbook.xml.rels"):
            if rel.get("Id") == rid:
                target = rel.get("Target", target)
    path = target.lstrip("/") if target.startswith("/") else "xl/" + target
    path = re.sub(r"[^/]+/\.\./", "", path)

    shared = []
    if "xl/sharedStrings.xml" in infos:
        for si in xml("xl/sharedStrings.xml").findall(m + "si"):
            parts = []
            for child in si:
                if child.tag == m + "t":
                    parts.append(child.text or "")
                elif child.tag == m + "r":
                    t = child.find(m + "t")
                    parts.append(t.text if t is not None and t.text else "")
            shared.append("".join(parts))

    rows = {}
    seq = 0
    for row in xml(path).iter(m + "row"):
        r = row.get("r")
        seq = int(r) if r and r.isdigit() else seq + 1
        cells = {}
        col_seq = -1
        for c in row.findall(m + "c"):
            col = _col_index(c.get("r"))
            col = col if col is not None else col_seq + 1
            col_seq = col
            t = c.get("t")
            v = c.find(m + "v")
            if t == "s" and v is not None:
                try:
                    val = shared[int(v.text)]
                except (ValueError, IndexError):
                    val = ""
            elif t == "inlineStr":
                val = "".join(x.text or "" for x in c.iter(m + "t"))
            elif t == "b":
                val = "TRUE" if v is not None and v.text == "1" else "FALSE"
            else:
                val = v.text if v is not None and v.text else ""
                if t not in ("str", "e") and re.match(r"^-?\d+\.0+$", val):
                    val = val.split(".")[0]
            cells[col] = val
        if cells:
            rows[seq] = cells
    out = []
    for n in range(1, (max(rows) if rows else 0) + 1):
        cells = rows.get(n, {})
        out.append([cells.get(i, "") for i in range((max(cells) + 1) if cells else 0)])
    return out


def parse_rows(table):
    """머리글을 찾아 [{"line", "username", "name", "email", "memo"}] 로 바꾼다. line 은 파일의 실제 줄(행) 번호."""
    hdr_at = next((i for i, r in enumerate(table) if any((c or "").strip() for c in r)), None)
    if hdr_at is None:
        raise ImportFileError("파일에 내용이 없습니다", "머리글과 계정 줄을 찾지 못했습니다", "양식에 계정을 채운 뒤 다시 올리세요")
    colmap = {}
    for i, h in enumerate(table[hdr_at]):
        key = ALIASES.get(re.sub(r"[\s_*()（）]", "", (h or "").strip().lower().lstrip("\ufeff")))
        if key and key not in colmap:
            colmap[key] = i
    missing = [k for k in REQUIRED if k not in colmap]
    if missing:
        label = {"username": "계정", "name": "이름", "email": "메일"}
        raise ImportFileError("머리글을 찾지 못했습니다",
                              "첫 줄에 %s 머리글이 없습니다 (읽은 첫 줄: %s)" % (
                                  ", ".join(label[k] for k in missing), " | ".join(c for c in table[hdr_at] if c)[:120]),
                              "웹에서 내려받은 양식의 머리글(계정, 이름, 메일, 부서, 메모)을 그대로 두고 채우세요")
    rows = []
    for i in range(hdr_at + 1, len(table)):
        r = table[i]
        if not any((c or "").strip() for c in r):
            continue

        def get(key):
            j = colmap.get(key)
            return (r[j] if j is not None and j < len(r) else "").strip()
        rows.append({"line": i + 1, "username": get("username").lower(), "name": get("name"),
                     "email": get("email"), "memo": get("memo"), "dept": get("dept")})
    if not rows:
        raise ImportFileError("추가할 계정이 없습니다", "머리글 아래에 채운 줄이 없습니다", "양식의 둘째 줄부터 계정을 채우세요")
    if len(rows) > MAX_ROWS:
        raise ImportFileError("계정이 너무 많습니다", "%d명으로 한 번에 올릴 수 있는 %d명을 넘습니다" % (len(rows), MAX_ROWS),
                              "파일을 나눠서 올리세요")
    return rows
