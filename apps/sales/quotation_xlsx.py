"""A quotation as an Excel file, laid out like the quotations Al-Burhan's sales team made by hand
(QUT/ALBR/MB00455): the letterhead, the reference block, one table grouped by product family
with a photo, code and full specification per item, the totals with the discount, the amount in
words, the notes and the terms. Customers can be sent the file as it is, or staff can adjust it.
"""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from io import BytesIO
from pathlib import Path

from openpyxl import Workbook
from openpyxl.drawing.image import Image as SheetImage
from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, OneCellAnchor
from openpyxl.drawing.xdr import XDRPositiveSize2D
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.utils.units import pixels_to_EMU
from PIL import Image

from apps.catalog.services import spec_text
from apps.core.words import amount_in_words

LETTERHEAD = Path(__file__).parent / "assets" / "letterhead.png"
LOGO_WIDTH_PX = 520
HEADER_FILL = PatternFill("solid", fgColor="CFDCEC")
GROUP_FILL = PatternFill("solid", fgColor="F2F2F2")
RED = "C00000"
THIN = Side(style="thin", color="808080")
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
PHOTO_PX = 110
# A..O as on the hand-made sheet: S.N. | photo (B:C) | code (D:E) | description (F:I) | unit |
# qty | unit price | total | remarks (N:O)
WIDTHS = {
    "A": 6,
    "B": 10,
    "C": 8,
    "D": 10,
    "E": 9,
    "F": 12,
    "G": 12,
    "H": 12,
    "I": 10,
    "J": 7,
    "K": 7,
    "L": 10,
    "M": 12,
    "N": 7,
    "O": 7,
}


def _column_px(width: float) -> int:
    """Excel's on-screen width of a column, in pixels, for a width in characters."""
    return int(width * 7 + 5)


def _centre_on_first_row(sheet, picture) -> None:
    """Anchor the letterhead in the middle of row 1, across columns A..O."""
    offset = (sum(_column_px(w) for w in WIDTHS.values()) - picture.width) // 2
    column = 0
    for width in WIDTHS.values():
        if offset < _column_px(width):
            break
        offset -= _column_px(width)
        column += 1
    marker = AnchorMarker(col=column, colOff=pixels_to_EMU(offset), row=0, rowOff=pixels_to_EMU(4))
    size = XDRPositiveSize2D(pixels_to_EMU(picture.width), pixels_to_EMU(picture.height))
    picture.anchor = OneCellAnchor(_from=marker, ext=size)
    sheet.add_image(picture)


TERMS = [
    ("Payment", "100%  Advance"),
    ("Offer Validity", "{validity}"),
    ("Return", "15 Days"),
]


def _person(user) -> str:
    if user is None:
        return ""
    return f"{user.first_name} {user.last_name}".strip() or user.email


def _thumbnail(field) -> BytesIO | None:
    """The product photo shrunk to fit its cell, or None when it can't be read."""
    if not field:
        return None
    try:
        with field.open("rb") as handle:
            picture = Image.open(handle)
            picture.load()
        picture = picture.convert("RGBA") if picture.mode in ("P", "LA") else picture
        picture.thumbnail((PHOTO_PX * 2, PHOTO_PX * 2))
        out = BytesIO()
        picture.save(out, format="PNG")
        out.seek(0)
        return out
    except Exception:  # noqa: BLE001 - a missing photo must not stop the download
        return None


def _place(sheet, data: BytesIO, anchor: str, box_px: int = PHOTO_PX):
    picture = SheetImage(data)
    scale = min(box_px / picture.width, box_px / picture.height, 1)
    picture.width, picture.height = int(picture.width * scale), int(picture.height * scale)
    sheet.add_image(picture, anchor)


def build_quotation_xlsx(quotation) -> bytes:
    company = quotation.company
    currency = quotation.currency_id
    money_label = "KD" if currency == "KWD" else currency
    decimals = 3 if currency in ("KWD", "BHD", "OMR") else 2
    money_format = "#,##0." + "0" * decimals
    lines = list(
        quotation.lines.select_related(
            "product", "product__uom", "product__category", "product__brand"
        ).order_by("sequence", "id")
    )

    book = Workbook()
    sheet = book.active
    sheet.title = "Quotation"
    sheet.sheet_view.showGridLines = False
    for column, width in WIDTHS.items():
        sheet.column_dimensions[column].width = width
    bold = Font(bold=True, size=11)

    def put(cell: str, value, font=bold, align="left", wrap=False, fill=None, number=None):
        target = sheet[cell]
        target.value = value
        target.font = font
        target.alignment = Alignment(horizontal=align, vertical="center", wrap_text=wrap)
        if fill is not None:
            target.fill = fill
        if number:
            target.number_format = number
        return target

    def merge(cells: str, value=None, **style):
        sheet.merge_cells(cells)
        return put(cells.split(":")[0], value, **style)

    def box(first_row: int, last_row: int):
        for row in sheet.iter_rows(min_row=first_row, max_row=last_row, min_col=1, max_col=15):
            for cell in row:
                cell.border = BOX

    # --- Letterhead and reference block -----------------------------------------------------
    logo = _thumbnail(company.logo) if company.logo else None
    if logo is None and LETTERHEAD.exists():
        logo = BytesIO(LETTERHEAD.read_bytes())
    if logo is not None:
        picture = SheetImage(logo)
        scale = LOGO_WIDTH_PX / picture.width
        picture.width, picture.height = LOGO_WIDTH_PX, int(picture.height * scale)
        _centre_on_first_row(sheet, picture)
        sheet.row_dimensions[1].height = picture.height * 0.75 + 8
    merge("A2:O2", "QUOTATION", font=Font(bold=True, size=16), align="center")
    sheet.row_dimensions[2].height = 26

    contact = quotation.customer.contacts.filter(is_primary=True).first()
    attention = contact.name if contact else ""
    phone = quotation.customer.mobile or quotation.customer.phone
    project = quotation.project.name if quotation.project_id else quotation.reference
    rows = [
        ("QUT. REF. No.", quotation.number or "DRAFT", "", ""),
        ("Client", quotation.customer.name, "SALES CONTACT", ""),
        ("Attention To", attention or phone, "NAME", _person(quotation.salesperson)),
        ("Date", quotation.date.strftime("%d/%m/%Y"), "PREPARED BY", _person(quotation.created_by)),
        ("Project", project, "E-mail", company.email or ""),
    ]
    row = 4
    for left_label, left_value, right_label, right_value in rows:
        merge(f"A{row}:B{row}", left_label)
        merge(f"C{row}:G{row}", left_value)
        put(f"H{row}", right_label)
        merge(f"J{row}:O{row}", right_value, font=Font(size=11, bold=right_label != "E-mail"))
        row += 1

    # --- The items, grouped by product family -----------------------------------------------
    row += 1
    header_row = row
    for cells, label in (
        ("A", "S.N."),
        ("B:C", "Product Image"),
        ("D:E", "Model No."),
        ("F:I", "Product Description"),
        ("J", "Unit"),
        ("K", "Qty"),
        ("L", f"Unit Price\n{money_label}"),
        ("M", f"Total\n{money_label}"),
        ("N:O", "Remarks"),
    ):
        ref = f"{cells.split(':')[0]}{row}:{cells.split(':')[-1]}{row}"
        target = merge(ref, label, font=Font(bold=True, size=10), align="center", wrap=True)
        target.fill = HEADER_FILL
        for column in range(ord(cells.split(":")[0]) - 64, ord(cells.split(":")[-1]) - 64 + 1):
            sheet.cell(row=row, column=column).fill = HEADER_FILL
    sheet.row_dimensions[row].height = 30

    with ThreadPoolExecutor(max_workers=8) as pool:
        photos = list(
            pool.map(
                lambda ln: (
                    _thumbnail(ln.product.image) if ln.product.product_type != "service" else None
                ),
                lines,
            )
        )

    first_item_row = row + 1
    group_name, group_number, serial = None, 0, 0
    gross_total = Decimal(0)
    for line, photo in zip(lines, photos, strict=True):
        family = line.product.category.name.upper() if line.product.category_id else ""
        if family != group_name:
            group_name, serial = family, 0
            group_number += 1
            row += 1
            put(f"A{row}", group_number, font=Font(bold=True, size=14), align="center")
            merge(f"B{row}:O{row}", family, font=Font(bold=True, size=12), fill=GROUP_FILL)
            sheet[f"A{row}"].fill = GROUP_FILL
            sheet.row_dimensions[row].height = 20
        row += 1
        serial += 1
        product = line.product
        # The model number is the product's name (e.g. SD002-10W-W-3000K); the stock code is
        # for the shop only and is not shown to the customer.
        family_name = product.category.name if product.category_id else ""
        description = spec_text(product) or product.name
        if description.strip() == product.name.strip() and family_name:
            description = f"{family_name}\n{product.name}"
        remarks = line.description if line.description and line.description != product.name else ""
        put(f"A{row}", serial, font=Font(size=11), align="center")
        sheet.merge_cells(f"B{row}:C{row}")
        if photo is not None:
            _place(sheet, photo, f"B{row}")
        merge(f"D{row}:E{row}", product.name, align="center", wrap=True)
        merge(f"F{row}:I{row}", description, font=Font(size=10), wrap=True)
        put(
            f"J{row}",
            "Nos." if product.uom.code == "PCS" else product.uom.code,
            Font(size=11),
            "center",
        )
        put(f"K{row}", float(line.quantity), Font(size=11), "center", number="#,##0.##")
        put(f"L{row}", float(line.unit_price), Font(size=11), "center", number=money_format)
        put(f"M{row}", f"=K{row}*L{row}", Font(size=11), "center", number=money_format)
        merge(f"N{row}:O{row}", remarks, font=Font(size=10, color=RED), align="center", wrap=True)
        text_height = 14 * (description.count("\n") + 1)
        sheet.row_dimensions[row].height = max(PHOTO_PX * 0.8, text_height)
        gross_total += line.quantity * line.unit_price
    last_item_row = row
    box(header_row, last_item_row)

    # --- Totals ------------------------------------------------------------------------------
    net_total = quotation.subtotal
    discount = max(gross_total - net_total, Decimal(0))
    percents = {line.discount_percent for line in lines}
    percent = f" {next(iter(percents)).normalize():f}%" if len(percents) == 1 and discount else ""
    total_rows = [
        (f" TOTAL ({money_label})", f"=SUM(M{first_item_row}:M{last_item_row})"),
        (f"DISCOUNT GIVEN{percent} ({money_label})", float(round(discount, decimals))),
    ]
    if quotation.tax_total:
        total_rows.append((f"VAT ({money_label})", float(quotation.tax_total)))
    row += 1
    first_total = row
    for label, value in total_rows:
        merge(f"A{row}:L{row}", label, font=Font(bold=True, size=12), align="right")
        merge(
            f"M{row}:O{row}",
            value,
            font=Font(bold=True, size=13),
            align="center",
            number=money_format,
        )
        row += 1
    sums = "-".join(f"M{first_total + i}" for i in range(2))
    tax = f"+M{first_total + 2}" if quotation.tax_total else ""
    merge(
        f"A{row}:L{row}",
        f"GRAND TOTAL AFTER DISCOUNT({money_label})",
        font=Font(bold=True, size=12),
        align="right",
    )
    merge(
        f"M{row}:O{row}",
        f"={sums}{tax}",
        font=Font(bold=True, size=13),
        align="center",
        number=money_format,
    )
    row += 1
    merge(f"A{row}:B{row}", " TOTAL IN WORDS", font=Font(bold=True, size=8))
    words = amount_in_words(quotation.total, currency).upper().replace(" AND ", " & ")
    merge(f"C{row}:O{row}", f"{words} ONLY", font=Font(bold=True, size=12), wrap=True)
    sheet.row_dimensions[row].height = 32
    box(first_total, row)

    # --- Notes and terms -----------------------------------------------------------------------
    row += 2
    put(f"A{row}", "NOTE:-", font=Font(bold=True, size=12, color=RED))
    notes = [
        "Any Changes in Above mentioned Qty, Price shall be made accordingly.",
        f"Issue the payment against {company.legal_name or 'Al-Burhan Regional Co.'}",
        *[text.strip() for text in quotation.notes.splitlines() if text.strip()],
    ]
    for number, text in enumerate(notes, start=1):
        row += 1
        merge(f"A{row}:O{row}", f"{number}, {text}", font=Font(size=12), wrap=True)
    validity = (
        f"{(quotation.valid_until - quotation.date).days} Days" if quotation.valid_until else ""
    )
    row += 2
    put(f"A{row}", "Terms & Condition", font=Font(bold=True, size=12, color=RED))
    for label, text in TERMS:
        row += 1
        merge(f"A{row}:B{row}", label, font=Font(bold=True, size=12))
        merge(f"C{row}:O{row}", text.format(validity=validity), font=Font(size=12))
    row += 3
    merge(f"L{row}:O{row}", "Thanks & Regards", font=bold)
    row += 3
    merge(f"L{row}:O{row}", _person(quotation.salesperson) or _person(quotation.created_by))

    setup = sheet.page_setup
    setup.paperSize = sheet.PAPERSIZE_A4
    setup.orientation = "portrait"
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    setup.fitToWidth, setup.fitToHeight = 1, 0
    sheet.print_area = f"A1:{get_column_letter(15)}{row}"
    sheet.print_title_rows = f"{header_row}:{header_row}"

    out = BytesIO()
    book.save(out)
    return out.getvalue()
