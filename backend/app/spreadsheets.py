"""Shared XLSX cell serialization for teacher downloads."""

from openpyxl.utils.exceptions import IllegalCharacterError

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class UnrepresentableCell(ValueError):
    def __init__(self, row: int, field: str):
        self.row = row
        self.field = field
        super().__init__("该内容无法完整写入 XLSX 单元格")


def write_cell(sheet, row: int, column: int, field: str, value):
    if value is None or value == "":
        return None
    if isinstance(value, str) and (
        len(value.encode("utf-16-le")) > 2 * 32767 or "\ufffe" in value or "\uffff" in value
    ):
        raise UnrepresentableCell(row, field)
    try:
        cell = sheet.cell(row, column, value)
    except (IllegalCharacterError, ValueError):
        raise UnrepresentableCell(row, field) from None
    if isinstance(value, str):
        # Write literal text even when openpyxl would classify the value as a formula.
        cell.data_type = "s"
    return cell
