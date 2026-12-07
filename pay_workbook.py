"""Export an XLSX copy with a new Pay adjustment, preserving Excel formula caches."""

from copy import copy
from decimal import Decimal
import os
from pathlib import Path
import posixpath
import re
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
from xml.dom import minidom
from xml.parsers.expat import ExpatError, ParserCreate
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook

from pricing import DataIssue, number


WORKBOOK = "xl/workbook.xml"
WORKBOOK_RELS = "xl/_rels/workbook.xml.rels"
SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
OFFICE_RELS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
CELL_PATH = tuple(f"{SHEET_NS} {tag}" for tag in ("worksheet", "sheetData", "row", "c"))
START_TAG = re.compile(rb"""<([^\s/>]+)((?:[^<>"']|"[^"]*"|'[^']*')*)>""")
ATTRIBUTE = re.compile(rb"""\s+([^\s=/>]+)\s*=\s*(?:"[^"]*"|'[^']*')""")


def _sheet_path(workbook, relationships):
    sheets = [sheet for sheet in workbook.getElementsByTagNameNS(SHEET_NS, "sheet")
              if sheet.getAttribute("name") == "Расчёт"]
    if len(sheets) != 1:
        raise DataIssue("В книге должен быть один лист «Расчёт»")
    relation_id = sheets[0].getAttributeNS(OFFICE_RELS, "id")
    targets = [relation.getAttribute("Target")
               for relation in relationships.getElementsByTagNameNS(PACKAGE_RELS, "Relationship")
               if relation_id and relation.getAttribute("Id") == relation_id
               and relation.getAttribute("Type") == OFFICE_RELS + "/worksheet"
               and relation.getAttribute("TargetMode") != "External"]
    if len(targets) != 1 or not targets[0]:
        raise DataIssue("Не найден файл листа «Расчёт» внутри книги")
    target = targets[0]
    return posixpath.normpath(target.lstrip("/") if target.startswith("/") else "xl/" + target)


def _updated_workbook_xml(workbook):
    root = workbook.documentElement
    settings = [node for node in root.childNodes if node.namespaceURI == SHEET_NS and node.localName == "calcPr"]
    if len(settings) > 1:
        raise DataIssue("В книге несколько блоков настроек пересчёта Excel")
    if settings:
        calc = settings[0]
    else:
        prefix = f"{root.prefix}:" if root.prefix else ""
        calc = workbook.createElementNS(SHEET_NS, prefix + "calcPr")
        # calcPr precedes these optional elements in the workbook schema.
        following = {"oleSize", "customWorkbookViews", "pivotCaches", "smartTagPr",
                     "smartTagTypes", "webPublishing", "fileRecoveryPr", "webPublishObjects", "extLst"}
        after = next((node for node in root.childNodes
                      if node.namespaceURI == SHEET_NS and node.localName in following), None)
        root.insertBefore(calc, after)
    calc.setAttribute("calcMode", "auto")
    calc.setAttribute("fullCalcOnLoad", "1")
    calc.setAttribute("forceFullCalc", "1")
    return workbook.toxml(encoding="UTF-8")


def _updated_sheet_xml(xml, rate):
    # Keep every byte outside B5, including the cached results of Excel formulas.
    parser = ParserCreate(namespace_separator=" ")
    stack = []
    cells = []
    cell_start = None
    value_start = None
    values = []

    def open_element(name, attrs):
        nonlocal cell_start, value_start
        stack.append(name)
        if len(stack) == 4 and tuple(stack) == CELL_PATH and attrs.get("r") == "B5":
            cell_start = parser.CurrentByteIndex
            values.clear()
        if cell_start is not None and len(stack) == 5:
            if name == f"{SHEET_NS} f":
                raise DataIssue("Ячейка «Расчёт»!B5 должна содержать значение, а не формулу")
            if name in {f"{SHEET_NS} v", f"{SHEET_NS} is"}:
                value_start = parser.CurrentByteIndex

    def close_element(name):
        nonlocal cell_start, value_start
        if value_start is not None and len(stack) == 5:
            end = parser.CurrentByteIndex
            value_tag = START_TAG.match(xml, value_start)
            if value_tag is None:
                raise DataIssue("Не удалось прочитать значение «Расчёт»!B5 внутри книги")
            if not value_tag[0].endswith(b"/>"):
                end = xml.index(b">", end) + 1
            values.append((value_start, end))
            value_start = None
        if cell_start is not None and len(stack) == 4:
            tag = START_TAG.match(xml, cell_start)
            if tag is None or len(values) != 1:
                raise DataIssue("Не удалось прочитать значение «Расчёт»!B5 внутри книги")
            cells.append((tag, *values[0]))
            cell_start = None
        stack.pop()

    parser.StartElementHandler = open_element
    parser.EndElementHandler = close_element
    parser.Parse(xml, True)
    if len(cells) != 1:
        raise DataIssue("В листе «Расчёт» должна быть одна ячейка B5")
    tag, start, end = cells[0]
    name, attrs = tag.groups()
    value_type = next((attr for attr in ATTRIBUTE.finditer(attrs) if attr[1] == b"t"), None)
    if value_type is not None:
        left, right = value_type.span()
        attrs = attrs[:left] + attrs[right:]
    value_tag = name[:-1] + b"v"
    value = str(rate).encode("ascii")
    value_element = b"<%s>%s</%s>" % (value_tag, value, value_tag)
    return xml[:tag.start()] + b"<" + name + attrs + b">" + xml[tag.end():start] + value_element + xml[end:]


def _validate_existing_value(source):
    workbook = load_workbook(source, read_only=True, keep_links=False)
    try:
        value = workbook["Расчёт"]["B5"].value
        if isinstance(value, str) and value.strip().endswith("%"):
            value = value.strip()[:-1]
        elif not isinstance(value, (int, float)):
            value = None
        if number(value) is None:
            raise DataIssue("Укажите в «Расчёт»!B5 число или процент")
    finally:
        workbook.close()


def export_pay_workbook(source: Path, destination: Path, rate: Decimal):
    """Create a separate XLSX copy with the numeric fractional rate in «Расчёт»!B5."""
    if destination.suffix.lower() != ".xlsx":
        raise DataIssue("Новый файл книги должен иметь расширение .xlsx")
    if os.path.lexists(destination):
        raise DataIssue(f"Файл уже существует: {destination}")
    if not rate.is_finite() or not 0 <= rate < 1:
        raise DataIssue("Поправка Пэй должна быть от 0 до 100% (исключая 100%)")

    temp = None
    try:
        with source.open("rb") as original, ZipFile(original) as workbook:
            entries = workbook.infolist()
            if len({entry.filename for entry in entries}) != len(entries):
                raise DataIssue("Внутри книги обнаружены повторяющиеся файлы")
            with minidom.parseString(workbook.read(WORKBOOK)) as metadata:
                with minidom.parseString(workbook.read(WORKBOOK_RELS)) as relationships:
                    sheet = _sheet_path(metadata, relationships)
                replacements = {
                    WORKBOOK: _updated_workbook_xml(metadata),
                    sheet: _updated_sheet_xml(workbook.read(sheet), rate),
                }
            _validate_existing_value(original)
            with NamedTemporaryFile(dir=destination.parent, prefix=".pay-", suffix=".xlsx",
                                    delete=False) as output:
                temp = Path(output.name)
                with ZipFile(output, "w") as new_workbook:
                    new_workbook.comment = workbook.comment
                    for entry in entries:
                        if entry.filename in replacements:
                            new_workbook.writestr(copy(entry), replacements[entry.filename])
                        else:
                            with workbook.open(entry) as part, new_workbook.open(copy(entry), "w") as target:
                                copyfileobj(part, target)
        try:
            if os.name == "nt":
                temp.rename(destination)  # On Windows rename fails if the destination exists.
            else:
                destination.hardlink_to(temp)
        except FileExistsError as error:
            raise DataIssue(f"Файл уже существует: {destination}") from error
    except (BadZipFile, ExpatError, KeyError) as error:
        raise DataIssue("Не удалось прочитать структуру книги Excel") from error
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)

