"""Exportación a Excel (.xlsx) sin dependencias: el fichero se escribe a mano (es un zip de XML)."""
import datetime as _dt
import io
import re
import zipfile
from xml.sax.saxutils import escape as _esc

_ILEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _x(t):
    return _esc(_ILEGAL.sub("", str(t)), {'"': "&quot;"})


def col(n):
    """1 -> A, 27 -> AA"""
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


class F:
    """Fórmula con su valor ya calculado (para que se vea aunque no se recalcule)."""
    def __init__(self, formula, valor=None):
        self.formula, self.valor = formula, valor


# índices de estilo (cellXfs en styles.xml)
NORMAL, CABECERA, EURO, PCT, FECHA, TITULO, NEGRITA, EURO_N, PCT_N, SUBTIT, ENTERO, MUTED = range(12)


class Hoja:
    def __init__(self, nombre):
        self.nombre = nombre[:31]
        self.filas = []           # lista de listas de (valor, estilo)
        self.anchos = {}
        self.congelar = None      # fila de cabecera a congelar (1-based)
        self.filtro = None        # (fila_cabecera, ncols, nfilas)
        self.fila_total = None    # fila de totales (se omite en CSV)

    def fila(self, valores, estilo=NORMAL, estilos=None):
        self.filas.append([(v, (estilos[i] if estilos and i < len(estilos) and estilos[i] is not None else estilo))
                           for i, v in enumerate(valores)])
        return len(self.filas)

    def vacia(self):
        self.filas.append([])

    def xml(self):
        out = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
               'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">']
        out.append('<sheetViews><sheetView workbookViewId="0">')
        if self.congelar:
            out.append(f'<pane ySplit="{self.congelar}" topLeftCell="A{self.congelar + 1}" '
                       'activePane="bottomLeft" state="frozen"/>')
        out.append('</sheetView></sheetViews><sheetFormatPr defaultRowHeight="15"/>')
        if self.anchos:
            out.append("<cols>" + "".join(
                f'<col min="{c}" max="{c}" width="{w}" customWidth="1"/>' for c, w in sorted(self.anchos.items()))
                + "</cols>")
        out.append("<sheetData>")
        for r, fila in enumerate(self.filas, 1):
            celdas = []
            for c, (v, s) in enumerate(fila, 1):
                ref = f"{col(c)}{r}"
                if v is None or v == "":
                    if s != NORMAL:
                        celdas.append(f'<c r="{ref}" s="{s}"/>')
                    continue
                if isinstance(v, F):
                    cv = "" if v.valor is None else (
                        f"<v>{v.valor}</v>" if isinstance(v.valor, (int, float)) else f"<v>{_x(v.valor)}</v>")
                    t = ' t="str"' if isinstance(v.valor, str) else ""
                    celdas.append(f'<c r="{ref}" s="{s}"{t}><f>{_x(v.formula)}</f>{cv}</c>')
                elif isinstance(v, bool):
                    celdas.append(f'<c r="{ref}" s="{s}" t="inlineStr"><is><t>{"Sí" if v else "No"}</t></is></c>')
                elif isinstance(v, (int, float)):
                    celdas.append(f'<c r="{ref}" s="{s}"><v>{v}</v></c>')
                elif isinstance(v, (_dt.date, _dt.datetime)):
                    d = v if isinstance(v, _dt.datetime) else _dt.datetime(v.year, v.month, v.day)
                    serial = (d - _dt.datetime(1899, 12, 30)).total_seconds() / 86400
                    celdas.append(f'<c r="{ref}" s="{FECHA if s == NORMAL else s}"><v>{round(serial, 6)}</v></c>')
                else:
                    celdas.append(f'<c r="{ref}" s="{s}" t="inlineStr"><is><t xml:space="preserve">{_x(v)}</t></is></c>')
            out.append(f'<row r="{r}">' + "".join(celdas) + "</row>")
        out.append("</sheetData>")
        if self.filtro:
            f, n, nf = self.filtro
            out.append(f'<autoFilter ref="A{f}:{col(n)}{max(f, nf)}"/>')
        out.append('<pageMargins left="0.5" right="0.5" top="0.6" bottom="0.6" header="0.3" footer="0.3"/>')
        out.append("</worksheet>")
        return "".join(out)


def _styles(moneda):
    m = _x(moneda)
    return f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<numFmts count="3"><numFmt numFmtId="164" formatCode="#,##0.00\\ &quot;{m}&quot;;[Red]\\-#,##0.00\\ &quot;{m}&quot;"/>
<numFmt numFmtId="165" formatCode="0.0%;[Red]\\-0.0%"/><numFmt numFmtId="166" formatCode="dd/mm/yyyy"/></numFmts>
<fonts count="5"><font><sz val="11"/><name val="Calibri"/></font>
<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>
<font><b/><sz val="16"/><color rgb="FF14161A"/><name val="Calibri"/></font>
<font><b/><sz val="11"/><name val="Calibri"/></font>
<font><sz val="10"/><color rgb="FF6B7280"/><name val="Calibri"/></font></fonts>
<fills count="4"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FF1D2026"/><bgColor indexed="64"/></patternFill></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FFFFE6D2"/><bgColor indexed="64"/></patternFill></fill></fills>
<borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border>
<border><left/><right/><top/><bottom style="medium"><color rgb="FFFF7A1A"/></bottom><diagonal/></border></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="12">
<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment vertical="center" wrapText="1"/></xf>
<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
<xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
<xf numFmtId="166" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>
<xf numFmtId="0" fontId="3" fillId="0" borderId="0" xfId="0" applyFont="1"/>
<xf numFmtId="164" fontId="3" fillId="3" borderId="0" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1"/>
<xf numFmtId="165" fontId="3" fillId="3" borderId="0" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1"/>
<xf numFmtId="0" fontId="3" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>
<xf numFmtId="1" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
<xf numFmtId="0" fontId="4" fillId="0" borderId="0" xfId="0" applyFont="1"/>
</cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>'''


def construir(hojas, moneda="€"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                   '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                   + "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                             for i in range(1, len(hojas) + 1))
                   + '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
                   '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
                   "</Types>")
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                   '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
                   '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>'
                   "</Relationships>")
        ahora = _dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        z.writestr("docProps/core.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
                   'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
                   'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
                   '<dc:title>Garaje64 - Informe de la colección</dc:title><dc:creator>Garaje64</dc:creator>'
                   f'<dcterms:created xsi:type="dcterms:W3CDTF">{ahora}</dcterms:created>'
                   f'<dcterms:modified xsi:type="dcterms:W3CDTF">{ahora}</dcterms:modified></cp:coreProperties>')
        z.writestr("docProps/app.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
                   "<Application>Garaje64</Application></Properties>")
        nombres_def = "".join(
            f'<definedName name="_xlnm._FilterDatabase" localSheetId="{i}" hidden="1">'
            f"'{_x(h.nombre)}'!$A${h.filtro[0]}:${col(h.filtro[1])}${max(h.filtro[0], h.filtro[2])}</definedName>"
            for i, h in enumerate(hojas) if h.filtro)
        z.writestr("xl/workbook.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                   '<bookViews><workbookView activeTab="0"/></bookViews><sheets>'
                   + "".join(f'<sheet name="{_x(h.nombre)}" sheetId="{i}" r:id="rId{i}"/>' for i, h in enumerate(hojas, 1))
                   + "</sheets>" + (f"<definedNames>{nombres_def}</definedNames>" if nombres_def else "")
                   + '<calcPr calcId="191029" fullCalcOnLoad="1"/></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   + "".join(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
                             for i in range(1, len(hojas) + 1))
                   + f'<Relationship Id="rId{len(hojas) + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
                   "</Relationships>")
        z.writestr("xl/styles.xml", _styles(moneda))
        for i, h in enumerate(hojas, 1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", h.xml())
    return buf.getvalue()
