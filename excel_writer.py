"""Write companies + monthly reviews to an Excel workbook with embedded
thumbnails. Single-pass writer (not append) because image embedding requires
final row heights up front.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.hyperlink import Hyperlink

from config import (
    MAX_MONTH_CELL_CHARS,
    MAX_REVIEWS_PER_MONTH,
    PHOTO_THUMB_SIZE,
    PHOTOS_PER_ROW,
    REVIEW_DATE_CUTOFF,
)
from reviews import Review


BASE_COLS = ["公司名", "邮编", "地址", "城市", "州", "电话", "评分", "分类", "关键词"]


# Excel sizing: ~7 px per Excel column-width unit, ~0.75 px per row-height pt.
# We tune column width / row height so a thumbnail occupies a predictable area.
PX_PER_COL_UNIT = 7.0
PX_PER_ROW_POINT = 1.33   # 1 pt ≈ 1.33 px at 96 dpi
PHOTO_PAD = 4              # px padding between thumbnails


def month_columns_through(today: date, cutoff_iso: str = REVIEW_DATE_CUTOFF) -> list[str]:
    """Yield month labels 'YYYY-MM' from `today` back to the cutoff month,
    in descending order (newest first)."""
    cutoff = datetime.strptime(cutoff_iso, "%Y-%m-%d").date()
    cur = date(today.year, today.month, 1)
    months: list[str] = []
    while cur >= date(cutoff.year, cutoff.month, 1):
        months.append(f"{cur.year:04d}-{cur.month:02d}")
        # Go one month back.
        if cur.month == 1:
            cur = date(cur.year - 1, 12, 1)
        else:
            cur = date(cur.year, cur.month - 1, 1)
    return months


@dataclass
class CompanyRecord:
    business_row: dict   # base columns
    reviews: list[Review]


def _stars(n: int) -> str:
    n = max(0, min(5, int(n or 0)))
    return ("★" * n) + ("☆" * (5 - n))


def _format_review_text(r: Review) -> str:
    """Render the textual part of one review (no photos)."""
    return f"[{_stars(r.rating)} {r.posted_on}] {r.author or 'Anonymous'}\n{r.text}"


def _truncate(s: str, limit: int) -> str:
    if len(s) <= limit:
        return s
    return s[: limit - 30].rstrip() + "\n…(truncated)"


def _month_of(iso: str) -> str:
    return iso[:7]  # "YYYY-MM"


def write_workbook(
    out_path: Path,
    records: list[CompanyRecord],
    today: date | None = None,
) -> None:
    today = today or date.today()
    months = month_columns_through(today)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()
    ws = wb.active
    ws.title = "Results"

    headers = BASE_COLS + months
    ws.append(headers)

    # Header styling.
    header_font = Font(bold=True)
    header_fill = PatternFill("solid", fgColor="EAEAEA")
    for col_idx, _ in enumerate(headers, start=1):
        c = ws.cell(row=1, column=col_idx)
        c.font = header_font
        c.fill = header_fill
        c.alignment = Alignment(horizontal="center", vertical="center")

    # Column widths
    base_widths = {
        "公司名": 30, "邮编": 8, "地址": 28, "城市": 16, "州": 6,
        "电话": 14, "评分": 6, "分类": 22, "关键词": 10,
    }
    for i, col in enumerate(BASE_COLS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = base_widths[col]
    # Month columns: wide enough for PHOTOS_PER_ROW thumbnails + padding.
    month_col_px = PHOTOS_PER_ROW * (PHOTO_THUMB_SIZE + PHOTO_PAD) + 16
    month_col_width = month_col_px / PX_PER_COL_UNIT
    for i in range(len(months)):
        idx = len(BASE_COLS) + i + 1
        ws.column_dimensions[get_column_letter(idx)].width = month_col_width

    # Group reviews by month per company once.
    for r_idx, rec in enumerate(records, start=2):
        # Base columns.
        for c_idx, col in enumerate(BASE_COLS, start=1):
            cell = ws.cell(row=r_idx, column=c_idx, value=rec.business_row.get(col, ""))
            cell.alignment = Alignment(vertical="top", wrap_text=True)

        # Group this company's reviews by month.
        by_month: dict[str, list[Review]] = {}
        for rv in rec.reviews:
            by_month.setdefault(_month_of(rv.posted_on), []).append(rv)

        # For row-height computation: number of text lines + number of
        # photo rows across ALL month cells; row height = max across columns.
        max_text_lines = 1
        max_photo_rows = 0
        cell_plans: list[tuple[int, str, list[Review]]] = []  # (col_idx, text, reviews_with_thumbs)
        for m_idx, m_label in enumerate(months):
            col_idx = len(BASE_COLS) + m_idx + 1
            reviews_this_month = by_month.get(m_label, [])
            # Newest first within month (already sorted upstream, but enforce).
            reviews_this_month.sort(key=lambda x: x.posted_on, reverse=True)
            shown = reviews_this_month[:MAX_REVIEWS_PER_MONTH]
            extra = max(0, len(reviews_this_month) - MAX_REVIEWS_PER_MONTH)

            # Build text body.
            parts: list[str] = []
            for rv in shown:
                parts.append(_format_review_text(rv))
            text = "\n───\n".join(parts)
            if extra:
                text += f"\n───\n…还有 {extra} 条未显示"
            text = _truncate(text, MAX_MONTH_CELL_CHARS)

            cell = ws.cell(row=r_idx, column=col_idx, value=text)
            cell.alignment = Alignment(vertical="top", wrap_text=True)

            # Photo rows for this cell.
            total_photos = sum(len(rv.thumb_paths) for rv in shown)
            photo_rows = (total_photos + PHOTOS_PER_ROW - 1) // PHOTOS_PER_ROW

            # Text-line estimate: count \n + soft-wrapped lines.
            est_lines = text.count("\n") + 1
            wrap_chars = int(month_col_width * 1.6)  # rough chars-per-line
            for line in text.split("\n"):
                if len(line) > wrap_chars:
                    est_lines += len(line) // wrap_chars

            max_text_lines = max(max_text_lines, est_lines)
            max_photo_rows = max(max_photo_rows, photo_rows)
            cell_plans.append((col_idx, text, shown))

        # Set row height: text + photo area + padding.
        text_px = max_text_lines * 16  # ~16 px per wrapped line at default font
        photo_px = max_photo_rows * (PHOTO_THUMB_SIZE + PHOTO_PAD) + 8
        row_h_px = text_px + photo_px + 6
        ws.row_dimensions[r_idx].height = row_h_px / PX_PER_ROW_POINT

        # Embed thumbnails after the text area for each month cell.
        for col_idx, text, shown in cell_plans:
            if not shown:
                continue
            # Text line count for THIS cell (so each cell starts its photos
            # right after its own text, not the row max).
            cell_text_lines = text.count("\n") + 1
            wrap_chars = int(month_col_width * 1.6)
            for line in text.split("\n"):
                if len(line) > wrap_chars:
                    cell_text_lines += len(line) // wrap_chars
            y_start_px = cell_text_lines * 16 + 4

            # Iterate through every photo in display order.
            photo_index = 0  # global index within this cell
            for rv in shown:
                for thumb in rv.thumb_paths:
                    grid_row = photo_index // PHOTOS_PER_ROW
                    grid_col = photo_index % PHOTOS_PER_ROW
                    photo_index += 1
                    p = Path(thumb)
                    if not p.exists():
                        continue
                    try:
                        img = XLImage(str(p))
                    except Exception:
                        continue
                    img.width = PHOTO_THUMB_SIZE
                    img.height = PHOTO_THUMB_SIZE
                    # Anchor with column-letter + row, plus per-cell offsets in EMU.
                    cell_addr = f"{get_column_letter(col_idx)}{r_idx}"
                    # Convert pixel offsets to EMU (1 px = 9525 EMU).
                    off_x = grid_col * (PHOTO_THUMB_SIZE + PHOTO_PAD) + 4
                    off_y = y_start_px + grid_row * (PHOTO_THUMB_SIZE + PHOTO_PAD)
                    try:
                        img.anchor = _one_cell_anchor(cell_addr, off_x, off_y)
                    except Exception:
                        img.anchor = cell_addr
                    ws.add_image(img)

    # Freeze the header + first column.
    ws.freeze_panes = "B2"
    wb.save(out_path)


def _one_cell_anchor(cell_addr: str, off_x_px: int, off_y_px: int):
    """Build a one-cell anchor with pixel offsets."""
    from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, OneCellAnchor
    from openpyxl.drawing.xdr import XDRPositiveSize2D
    from openpyxl.utils.cell import coordinate_from_string, column_index_from_string

    col_str, row = coordinate_from_string(cell_addr)
    col = column_index_from_string(col_str) - 1
    row = row - 1
    EMU = 9525
    marker = AnchorMarker(col=col, colOff=off_x_px * EMU, row=row, rowOff=off_y_px * EMU)
    ext = XDRPositiveSize2D(cx=PHOTO_THUMB_SIZE * EMU, cy=PHOTO_THUMB_SIZE * EMU)
    return OneCellAnchor(_from=marker, ext=ext)
