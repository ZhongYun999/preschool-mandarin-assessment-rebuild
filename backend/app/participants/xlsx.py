"""Read and write the single-sheet participant XLSX format."""

from collections import defaultdict
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass, field
from io import BytesIO
from typing import BinaryIO
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile
from zlib import error as CompressionError

from defusedxml.common import DefusedXmlException
from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import IllegalCharacterError, InvalidFileException
from pydantic import TypeAdapter, ValidationError

from app.participants.models import Participant
from app.participants.schemas import ParticipantCreate, RequiredText

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
COLUMNS = {
    "participant_code": "儿童编号",
    "name": "姓名",
    "grade_level": "学段",
    "kindergarten": "幼儿园",
    "class_name": "班级",
    "age": "年龄",
    "gender": "性别",
    "notes": "备注",
}
HEADERS = tuple(COLUMNS.values())
_code_validator = TypeAdapter(RequiredText)


@dataclass(frozen=True)
class Issue:
    row: int | None
    field: str | None
    code: str
    message: str


@dataclass
class ImportData:
    profiles: list[ParticipantCreate] = field(default_factory=list)
    code_rows: dict[str, list[int]] = field(default_factory=lambda: defaultdict(list))
    issues: list[Issue] = field(default_factory=list)


class UnrepresentableCell(ValueError):
    def __init__(self, row: int, field: str):
        self.issue = Issue(row, field, "unrepresentable_cell", "该文本无法完整写入 XLSX 单元格")
        super().__init__(self.issue.message)


def write_xlsx(profiles: Iterable[Participant] = ()) -> bytes:
    with closing(Workbook()) as workbook:
        sheet = workbook.active
        sheet.title = "受测者档案"
        sheet.freeze_panes = "A2"
        sheet.append(HEADERS)
        for column, field_name in enumerate(COLUMNS, start=1):
            dimension = sheet.column_dimensions[get_column_letter(column)]
            dimension.width = 18
            if field_name != "age":
                dimension.number_format = "@"

        for row, profile in enumerate(profiles, start=2):
            for column, field_name in enumerate(COLUMNS, start=1):
                value = getattr(profile, field_name)
                if value is None or value == "":
                    continue
                if isinstance(value, str) and (
                    len(value.encode("utf-16-le")) > 2 * 32767
                    or "\ufffe" in value
                    or "\uffff" in value
                ):
                    # Excel cells must fit in 32767 UTF-16 units and be representable in XML.
                    raise UnrepresentableCell(row, field_name)
                try:
                    cell = sheet.cell(row, column, value)
                except IllegalCharacterError:
                    raise UnrepresentableCell(row, field_name) from None
                if isinstance(value, str):
                    # Keep literal text, including strings openpyxl would classify as formulas.
                    cell.data_type = "s"

        output = BytesIO()
        workbook.save(output)
        return output.getvalue()


def read_xlsx(file: BinaryIO) -> ImportData:
    try:
        with closing(load_workbook(file, read_only=True, keep_links=False)) as workbook:
            if len(workbook.sheetnames) != 1 or len(workbook.worksheets) != 1:
                return ImportData(
                    issues=[Issue(None, None, "invalid_sheet_count", "文件必须包含一张工作表")]
                )
            sheet = workbook.worksheets[0]
            # Use the actual rows even when the producer wrote an inaccurate dimension.
            sheet.reset_dimensions()
            rows = sheet.iter_rows()
            header = tuple(cell.value for cell in next(rows, ()))
            if header[: len(HEADERS)] != HEADERS or any(
                value not in (None, "") for value in header[len(HEADERS) :]
            ):
                return ImportData(
                    issues=[Issue(1, None, "invalid_header", "表头或列顺序与导入模板不一致")]
                )

            result = ImportData()
            for row, cells in enumerate(rows, start=2):
                if any(cell.value not in (None, "") for cell in cells):
                    _read_row(result, row, cells)
    except (
        BadZipFile,
        CompressionError,
        DefusedXmlException,
        EOFError,
        InvalidFileException,
        IndexError,
        KeyError,
        OSError,
        ParseError,
        RuntimeError,
        TypeError,
        ValueError,
    ):
        return ImportData(issues=[Issue(None, None, "invalid_workbook", "无法读取 XLSX 文件")])

    for occurrences in result.code_rows.values():
        if len(occurrences) > 1:
            result.issues.extend(
                Issue(row, "participant_code", "duplicate_in_file", "文件内儿童编号重复")
                for row in occurrences
            )
    return result


def _read_row(result: ImportData, row: int, cells) -> None:
    if any(cell.value not in (None, "") for cell in cells[len(HEADERS) :]):
        result.issues.append(Issue(row, None, "unexpected_column", "模板列之外存在数据"))

    values = {}
    invalid_fields = set()
    for field_name, cell in zip(COLUMNS, cells, strict=False):
        if cell.data_type in ("f", "e"):
            issue = Issue(row, field_name, "invalid_cell", "请填写文本或数值，不能使用公式或错误值")
        elif (
            field_name == "participant_code"
            and cell.value not in (None, "")
            and not isinstance(cell.value, str)
        ):
            issue = Issue(row, field_name, "code_not_text", "儿童编号必须使用文本格式")
        else:
            value = cell.value
            if field_name == "age" and isinstance(value, float) and value.is_integer():
                value = int(value)
            if value not in (None, ""):
                values[field_name] = value
            continue
        result.issues.append(issue)
        invalid_fields.add(field_name)

    try:
        profile = ParticipantCreate.model_validate(values)
    except ValidationError as exc:
        for error in exc.errors(include_url=False, include_context=False, include_input=False):
            field_name = error["loc"][0]
            if field_name not in invalid_fields:
                result.issues.append(Issue(row, field_name, "invalid_field", error["msg"]))
        # A valid code still participates in conflict checks when other fields are invalid.
        try:
            code = _code_validator.validate_python(values.get("participant_code"))
        except ValidationError:
            return
    else:
        code = profile.participant_code
        result.profiles.append(profile)
    result.code_rows[code].append(row)
