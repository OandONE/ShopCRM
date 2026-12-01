"""Small, interoperable CSV/XLSX export helpers for ShopCRM

The XLSX output intentionally uses conservative workbook features so it opens
consistently in Microsoft Excel and LibreOffice Calc
"""
from __future__ import annotations

import csv
import io
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Iterable, Sequence

from fastapi.responses import Response
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.utils import get_column_letter


CSV_MEDIA_TYPE = "text/csv; charset=utf-8"
XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _csv_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (datetime, date, time)):
        return value.isoformat(sep=" ") if isinstance(value, datetime) else value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, str):
        # Avoid CSV formula injection when the file is opened in spreadsheet apps
        if value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
            return "'" + value
    return value


def _excel_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.replace(tzinfo=None)
    if isinstance(value, time) and value.tzinfo is not None:
        return value.replace(tzinfo=None)
    return value


def _safe_sheet_name(value: str, used: set[str]) -> str:
    cleaned = "".join("_" if char in "[]:*?/\\" else char for char in str(value or "Data"))[:31] or "Data"
    candidate = cleaned
    suffix = 1
    while candidate.casefold() in used:
        tail = f"_{suffix}"
        candidate = cleaned[:31 - len(tail)] + tail
        suffix += 1
    used.add(candidate.casefold())
    return candidate


def export_response(
    headers: Sequence[Any],
    rows: Iterable[Sequence[Any]],
    filename: str,
    file_format: str,
    *,
    sheet_name: str = "گزارش",
) -> Response:
    """Build a UTF-8-BOM CSV or a simple, formatted, LibreOffice-friendly XLSX"""
    fmt = (file_format or "").lower().strip()
    if fmt == "csv":
        buffer = io.StringIO(newline="")
        buffer.write("\ufeff")
        writer = csv.writer(buffer, lineterminator="\r\n")
        writer.writerow([_csv_value(value) for value in headers])
        for row in rows:
            writer.writerow([_csv_value(value) for value in row])
        return Response(
            content=buffer.getvalue(),
            media_type=CSV_MEDIA_TYPE,
            headers={"Content-Disposition": f'attachment; filename="{filename}.csv"'},
        )

    if fmt != "xlsx":
        raise ValueError("فرمت خروجی پشتیبانی نمی‌شود")

    return export_workbook_response([(sheet_name, headers, rows)], filename)


def export_workbook_response(
    sheets: Sequence[tuple[str, Sequence[Any], Iterable[Sequence[Any]]]],
    filename: str,
) -> Response:
    """Create a multi-sheet XLSX with basic styles and filters supported by Calc"""
    workbook = Workbook()
    # The default worksheet is reused for the first dataset
    used_names: set[str] = set()

    for index, (title, headers, rows) in enumerate(sheets):
        sheet = workbook.active if index == 0 else workbook.create_sheet()
        sheet.title = _safe_sheet_name(title, used_names)
        sheet.sheet_view.rightToLeft = True
        sheet.freeze_panes = "A2"
        sheet.sheet_view.showGridLines = True

        header_values = list(headers)
        sheet.append([
            ILLEGAL_CHARACTERS_RE.sub("", str(value)) if value is not None else ""
            for value in header_values
        ])
        for cell in sheet[1]:
            cell.data_type = "s"
            cell.number_format = "@"
            cell.font = Font(name="Arial", size=10, bold=True, color="FFFFFF")
            cell.fill = PatternFill(fill_type="solid", fgColor="24527A")
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        sheet.row_dimensions[1].height = 30

        max_widths = [min(48, max(10, len(str(value or "")) + 2)) for value in header_values]
        for row in rows:
            values = list(row)
            if len(values) < len(header_values):
                values.extend([None] * (len(header_values) - len(values)))
            elif len(values) > len(header_values):
                values = values[:len(header_values)]
            values = [
                ILLEGAL_CHARACTERS_RE.sub("", value) if isinstance(value, str) else _excel_value(value)
                for value in values
            ]
            sheet.append(values)
            row_number = sheet.max_row
            for column_index, value in enumerate(values, start=1):
                cell = sheet.cell(row=row_number, column=column_index)
                if isinstance(value, str):
                    # Force literal text (not a formula) while preserving the original value
                    cell.data_type = "s"
                    cell.number_format = "@"
                elif isinstance(value, datetime):
                    cell.number_format = "yyyy-mm-dd hh:mm:ss"
                elif isinstance(value, date):
                    cell.number_format = "yyyy-mm-dd"
                elif isinstance(value, (int, float)) and not isinstance(value, bool):
                    cell.number_format = "#,##0.##"
                cell.alignment = Alignment(vertical="top", horizontal="right", wrap_text=False)
                display_value = value.isoformat() if isinstance(value, (date, datetime)) else str(value or "")
                max_widths[column_index - 1] = min(48, max(max_widths[column_index - 1], len(display_value) + 2))

        if header_values:
            sheet.auto_filter.ref = f"A1:{get_column_letter(len(header_values))}{sheet.max_row}"
        for index_width, width in enumerate(max_widths, start=1):
            sheet.column_dimensions[get_column_letter(index_width)].width = width

    workbook.properties.creator = "ShopCRM"
    workbook.properties.title = filename
    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    return Response(
        content=output.getvalue(),
        media_type=XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{filename}.xlsx"'},
    )
