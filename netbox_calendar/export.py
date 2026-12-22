"""
The objects an event affects (devices, virtual machines and things not in
NetBox) as one file: CSV, Excel (.xlsx) or PDF.

Both binary formats are written here with the standard library, so the
plugin needs no spreadsheet or PDF package: the workbook is one sheet of
inline strings, the PDF one table in the built-in Helvetica font.
"""
import csv
import io
import re
import zipfile
from xml.sax.saxutils import escape

from django.utils.translation import gettext as _

#: Export formats: (file extension, content type).
FORMATS = {
    'csv': ('csv', 'text/csv; charset=utf-8'),
    'xlsx': ('xlsx', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'),
    'pdf': ('pdf', 'application/pdf'),
}


def headers():
    return [_('Type'), _('Name'), _('Site'), _('Cluster'), _('Role'), _('Description'), _('Link')]


def rows(devices, vms, others, absolute_url):
    """One row per affected object, devices first, as lists of strings."""
    found = []
    for kind, objects in ((_('Device'), devices), (_('Virtual machine'), vms)):
        for obj in objects:
            found.append([
                kind, str(obj), str(obj.site or ''), str(obj.cluster or ''), str(obj.role or ''),
                obj.description, absolute_url(obj.get_absolute_url()),
            ])
    found += [[_('Other'), name, '', '', '', '', ''] for name in others]
    return found


#: A cell starting with one of these is run as a formula by Excel and LibreOffice.
FORMULA_START = ('=', '+', '-', '@', '\t', '\r')

#: Characters XML 1.0 does not allow (control characters but tab, newline and carriage return).
XML_INVALID = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]')


def csv_safe(value):
    """A CSV cell that opens as text, never as a formula: a leading ' before a risky first character."""
    value = str(value)
    return f"'{value}" if value.startswith(FORMULA_START) else value


def xml_text(value):
    """`value` escaped for XML text, without the characters XML can't hold at all."""
    return escape(XML_INVALID.sub('', str(value)))


def to_csv(head, body):
    out = io.StringIO()
    # The byte order mark makes Excel read the file as UTF-8.
    out.write('\ufeff')
    csv.writer(out).writerows([[csv_safe(value) for value in row] for row in [head, *body]])
    return out.getvalue().encode('utf-8')


def _column(index):
    """Spreadsheet column letters: 0 -> A, 26 -> AA."""
    letters = ''
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def to_xlsx(head, body, title):
    """A one-sheet workbook: a bold header row with a filter, then the rows."""
    def row_xml(number, values, style):
        cells = ''.join(
            f'<c r="{_column(i)}{number}" t="inlineStr"{style}><is><t '
            f'xml:space="preserve">{xml_text(value)}</t></is></c>'
            for i, value in enumerate(values)
        )
        return f'<row r="{number}">{cells}</row>'

    lines = [row_xml(1, head, ' s="1"')] + [row_xml(n, values, '') for n, values in enumerate(body, start=2)]
    # Columns about as wide as their longest value, within reason.
    widths = [min(max(len(value) for value in column) + 2, 60) for column in zip(head, *body)]
    cols = ''.join(f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>' for i, w in enumerate(widths, start=1))
    last = f'{_column(len(head) - 1)}{len(body) + 1}'
    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" '
        'state="frozen"/></sheetView></sheetViews>'
        f'<cols>{cols}</cols><sheetData>{"".join(lines)}</sheetData>'
        f'<autoFilter ref="A1:{last}"/></worksheet>'
    )
    # Sheet names: at most 31 characters, none of []:*?/\
    name = ''.join(c for c in XML_INVALID.sub('', title) if c not in '[]:*?/\\')[:31] or 'Affected'
    files = {
        '[Content_Types].xml': (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/styles.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            '</Types>'
        ),
        '_rels/.rels': (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/>'
            '</Relationships>'
        ),
        'xl/workbook.xml': (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets><sheet name="{escape(name, {chr(34): "&quot;"})}" sheetId="1" r:id="rId1"/></sheets>'
            '<definedNames><definedName name="_xlnm._FilterDatabase" localSheetId="0" hidden="1">'
            f"'{escape(name.replace(chr(39), chr(39) * 2))}'!$A$1:${_column(len(head) - 1)}${len(body) + 1}"
            '</definedName></definedNames></workbook>'
        ),
        'xl/_rels/workbook.xml.rels': (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '</Relationships>'
        ),
        # Style 0 plain, style 1 bold (the header row).
        'xl/styles.xml': (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name '
            'val="Calibri"/></font></fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill '
            'patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
            '</styleSheet>'
        ),
        'xl/worksheets/sheet1.xml': sheet,
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as archive:
        for path, text in files.items():
            archive.writestr(path, text)
    return out.getvalue()


#: A4 landscape in points, its margin, and the text sizes.
PAGE_W, PAGE_H, MARGIN = 842, 595, 36
SIZE, LEADING = 8, 14
#: The share of the line each column gets (the Link column is left out of the PDF).
PDF_COLUMNS = (0.11, 0.21, 0.15, 0.15, 0.12, 0.26)


def _pdf_text(text):
    """Text for a PDF string in WinAnsi: brackets and backslashes escaped, other scripts as '?'."""
    text = text.encode('cp1252', errors='replace').decode('cp1252')
    return text.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')


def _fit(text, width):
    """`text` cut to about `width` points of Helvetica at SIZE (an average glyph is about half the size)."""
    chars = int(width / (SIZE * 0.52))
    return text if len(text) <= chars else text[:max(chars - 1, 1)] + '…'


def to_pdf(head, body, title, subtitle):
    """A table on A4 landscape pages: the title on the first, the header row on each."""
    head, body = head[:len(PDF_COLUMNS)], [values[:len(PDF_COLUMNS)] for values in body]
    usable = PAGE_W - 2 * MARGIN
    lefts, x = [], MARGIN
    for share in PDF_COLUMNS:
        lefts.append(x)
        x += share * usable

    def line(values, y, font):
        parts = [f'BT /{font} {SIZE} Tf {left:.1f} {y} Td ({_pdf_text(_fit(value, share * usable - 6))}) Tj ET'
                 for value, left, share in zip(values, lefts, PDF_COLUMNS)]
        return '\n'.join(parts)

    pages, rows_left, first = [], list(body), True
    while first or rows_left:
        y, ops = PAGE_H - MARGIN, []
        if first:
            ops.append(f'BT /F2 13 Tf {MARGIN} {y - 10} Td ({_pdf_text(title)}) Tj ET')
            ops.append(f'BT /F1 {SIZE} Tf {MARGIN} {y - 24} Td ({_pdf_text(subtitle)}) Tj ET')
            y -= 44
        ops.append(line(head, y, 'F2'))
        ops.append(f'0.6 G 0.5 w {MARGIN} {y - 4} m {PAGE_W - MARGIN} {y - 4} l S')
        y -= LEADING + 2
        while rows_left and y > MARGIN:
            ops.append(line(rows_left.pop(0), y, 'F1'))
            y -= LEADING
        pages.append('\n'.join(ops))
        first = False

    # Objects: 1 catalog, 2 page tree, 3 and 4 fonts, then a page and its content for each page.
    objects = [
        '<< /Type /Catalog /Pages 2 0 R >>',
        '<< /Type /Pages /Kids [{}] /Count {} >>'.format(
            ' '.join(f'{5 + 2 * i} 0 R' for i in range(len(pages))), len(pages)),
        '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>',
        '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>',
    ]
    for i, content in enumerate(pages):
        data = content.encode('cp1252')
        objects.append(
            f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_W} {PAGE_H}] '
            f'/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents {6 + 2 * i} 0 R >>'
        )
        objects.append(data)

    out = io.BytesIO()
    out.write(b'%PDF-1.4\n')
    offsets = []
    for number, obj in enumerate(objects, start=1):
        offsets.append(out.tell())
        if isinstance(obj, bytes):
            out.write(f'{number} 0 obj\n<< /Length {len(obj)} >>\nstream\n'.encode() + obj + b'\nendstream\nendobj\n')
        else:
            out.write(f'{number} 0 obj\n{obj}\nendobj\n'.encode('cp1252'))
    xref = out.tell()
    out.write(f'xref\n0 {len(objects) + 1}\n0000000000 65535 f \n'.encode())
    for offset in offsets:
        out.write(f'{offset:010d} 00000 n \n'.encode())
    out.write(f'trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode())
    return out.getvalue()
