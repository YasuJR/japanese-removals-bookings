"""Branded customer invoice PDFs (layout only — uses existing invoice math)."""

from __future__ import annotations

import io
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
import html as html_lib

import config
from extra_charges import charge_line_total
from integrations import company_config, xero_branding
from integrations import stripe as stripe_service
import invoice
import invoice_numbering

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    HRFlowable,
    Image,
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

# Production palette (v5)
JR_PRIMARY = colors.HexColor("#083d28")
JR_SECONDARY = colors.HexColor("#dff2e7")
JR_TEXT = colors.HexColor("#222222")
JR_WHITE = colors.white
JR_GREEN_TABLE = JR_PRIMARY
JR_GREEN_LIGHT = JR_SECONDARY
JR_BORDER_SUBTLE = JR_SECONDARY

PAGE_WIDTH, PAGE_HEIGHT = A4
MARGIN_H = 6 * mm
MARGIN_V = 12 * mm
CONTENT_WIDTH = PAGE_WIDTH - (2 * MARGIN_H)
LOGO_WIDTH = 58 * mm
LOGO_GAP = 3 * mm
SECTION_GAP = 4 * mm
BILL_GAP = 4 * mm
TOTAL_GAP = 5 * mm
TOTALS_TOP_GAP = 4 * mm
SUBTOTAL_BLOCK_W = 98 * mm
FOOTER_TAGLINE = "Trusted Service | Smart Solutions | Stress-Free Relocations"


def _website_display(settings: Dict[str, Any]) -> str:
    site = str(settings.get("company_website") or "").strip()
    for prefix in ("https://", "http://", "www."):
        if site.lower().startswith(prefix):
            site = site[len(prefix) :]
    return site.strip("/")


def _contact_lines(settings: Dict[str, Any]) -> List[str]:
    lines: List[str] = []
    phone = str(settings.get("company_phone") or "").strip()
    email = str(settings.get("company_email") or "").strip()
    website = _website_display(settings)
    if phone:
        lines.append("Phone: {0}".format(phone))
    if email:
        lines.append("Email: {0}".format(email))
    if website:
        lines.append("Website: {0}".format(website))
    return lines


def _contact_line(settings: Dict[str, Any]) -> str:
    return "<br/>".join(_contact_lines(settings))


def _issue_and_due_dates(booking: Dict[str, Any]) -> tuple:
    issue = (booking.get("invoice_issue_date") or booking.get("move_date") or "").strip()
    due = (booking.get("invoice_due_date") or "").strip()
    if issue and not due:
        try:
            due = (
                datetime.strptime(issue, "%Y-%m-%d").date()
                + timedelta(days=config.INVOICE_DUE_DAYS)
            ).isoformat()
        except ValueError:
            due = issue
    return issue, due


def _format_display_date(iso_date: str) -> str:
    if not iso_date:
        return "—"
    try:
        return datetime.strptime(iso_date[:10], "%Y-%m-%d").strftime("%d %B %Y")
    except ValueError:
        return iso_date


def _bank_details(booking: Dict[str, Any], settings: Dict[str, Any]) -> Dict[str, str]:
    account_name = (
        (booking.get("invoice_bank_account_name") or "").strip()
        or settings.get("bank_account_name")
        or ""
    )
    bsb = (booking.get("invoice_bank_bsb") or "").strip() or settings.get("bank_bsb") or ""
    account = (
        (booking.get("invoice_bank_account") or "").strip()
        or settings.get("bank_account_number")
        or ""
    )
    bank_name = str(settings.get("bank_name") or "Westpac").strip()
    return {
        "bank_name": bank_name,
        "account_name": str(account_name),
        "bsb": str(bsb),
        "account_number": str(account),
    }


def _pdf_markup(text: str) -> str:
    return html_lib.escape(str(text or ""), quote=False).replace("\n", "<br/>")


def _payment_reference(booking: Dict[str, Any]) -> str:
    displayed = invoice_numbering.display_invoice_number(booking)
    return displayed if displayed and displayed != "—" else ""


def _labour_description(booking: Dict[str, Any], totals: Dict[str, Any]) -> str:
    return invoice.invoice_description_markup(booking, totals)


def _line_items(booking: Dict[str, Any], totals: Dict[str, Any]) -> List[Dict[str, Any]]:
    # One Moving Labour line per work period (Period 2 is optional).
    items = [
        {
            "description_html": invoice.plain_text_to_invoice_markup(line["description"]),
            "quantity": "{0:.2f}".format(line["quantity"]),
            "unit_price": invoice.format_aud(line["unit_amount"]),
            "amount": invoice.format_aud(line["amount"]),
        }
        for line in invoice.invoice_labour_lines(booking, totals)
    ]
    callout_line = invoice.callout_line_parts(booking, totals)
    if callout_line:
        items.append(
            {
                "description_html": callout_line["description"],
                "quantity": "{0:.2f}".format(float(callout_line["quantity"])),
                "unit_price": invoice.format_aud(callout_line["unit_amount"]),
                "amount": invoice.format_aud(callout_line["amount"]),
            }
        )
    additional_callout = invoice.additional_callout_line_parts(booking, totals)
    if additional_callout:
        items.append(
            {
                "description_html": additional_callout["description"],
                "quantity": "{0:.2f}".format(float(additional_callout["quantity"])),
                "unit_price": invoice.format_aud(additional_callout["unit_amount"]),
                "amount": invoice.format_aud(additional_callout["amount"]),
            }
        )
    for charge in totals.get("extra_charges") or []:
        qty = float(charge.get("quantity") or 1)
        unit = float(charge.get("unit_price") or 0)
        items.append(
            {
                "description_html": (charge.get("description") or "Extra charge"),
                "quantity": "{0:.2f}".format(qty),
                "unit_price": invoice.format_aud(unit),
                "amount": invoice.format_aud(charge_line_total(charge)),
            }
        )
    return items


def build_invoice_document(booking: Dict[str, Any]) -> Dict[str, Any]:
    """Shared layout data for PDF output and HTML preview."""
    settings = company_config.get_settings()
    totals = invoice.calculate_invoice_totals(booking)
    issue_date, due_date = _issue_and_due_dates(booking)
    invoice_number = invoice_numbering.display_invoice_number(booking)
    logo_file = xero_branding.invoice_logo_path(hires=True)
    if not logo_file.is_file():
        logo_file = xero_branding.invoice_logo_path()
    company_abn = (
        str(settings.get("company_abn") or "").strip()
        or invoice_numbering.DEFAULT_ABN
    )
    payment_options = stripe_service.payment_options_for_booking(booking, totals["total"])
    bill_to = invoice.invoice_customer_bill_to(booking)

    return {
        "settings": settings,
        "booking": booking,
        "totals": totals,
        "company_name": settings.get("company_name") or config.COMPANY_NAME,
        "company_phone": settings.get("company_phone") or "",
        "company_email": settings.get("company_email") or "",
        "company_website": _website_display(settings),
        "company_contact_lines": _contact_lines(settings),
        "company_contact_line": _contact_line(settings),
        "company_abn": company_abn,
        "company_location": settings.get("company_location") or "",
        "customer_name": bill_to["customer_name"],
        "pickup_address": bill_to["pickup_address"],
        "dropoff_address": bill_to["dropoff_address"],
        "pickup_line": bill_to["pickup_line"],
        "pickup_lines": bill_to["pickup_lines"],
        "dropoff_line": bill_to["dropoff_line"],
        "invoice_number": invoice_number,
        "issue_date": _format_display_date(issue_date),
        "due_date": _format_display_date(due_date),
        "invoice_status": (booking.get("invoice_status") or "DRAFT").upper(),
        "line_items": _line_items(booking, totals),
        "bank": {
            **_bank_details(booking, settings),
            "payment_reference": _payment_reference(booking),
        },
        "logo_url": xero_branding.invoice_logo_url(),
        "logo_path": str(logo_file) if logo_file.is_file() else "",
        "show_company_name": False,
        "footer_tagline": FOOTER_TAGLINE,
        "gst_inclusive": bool(totals.get("gst_enabled")),
        "payment_options": payment_options,
    }


def _styles():
    base = getSampleStyleSheet()
    return {
        "company_name": ParagraphStyle(
            "CompanyName",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=28,
            leading=30,
            textColor=JR_PRIMARY,
            alignment=TA_LEFT,
            spaceAfter=4,
        ),
        "contact_line": ParagraphStyle(
            "ContactLine",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=7.5,
            leading=10,
            textColor=JR_TEXT,
            alignment=TA_LEFT,
        ),
        "invoice_title": ParagraphStyle(
            "InvoiceTitle",
            parent=base["Heading1"],
            fontName="Helvetica-Bold",
            fontSize=32,
            leading=34,
            textColor=JR_PRIMARY,
            alignment=TA_LEFT,
            spaceAfter=0,
            charSpace=1.2,
        ),
        "meta_label": ParagraphStyle(
            "MetaLabel",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=8,
            leading=9.5,
            textColor=JR_PRIMARY,
            alignment=TA_RIGHT,
        ),
        "meta_value": ParagraphStyle(
            "MetaValue",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=8,
            leading=9.5,
            textColor=JR_TEXT,
            alignment=TA_RIGHT,
        ),
        "section_heading": ParagraphStyle(
            "SectionHeading",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=7.5,
            leading=9,
            textColor=JR_PRIMARY,
            spaceBefore=0,
            spaceAfter=3,
            charSpace=0.8,
        ),
        "customer_name": ParagraphStyle(
            "CustomerName",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=10.5,
            leading=13,
            textColor=JR_TEXT,
        ),
        "customer_detail": ParagraphStyle(
            "CustomerDetail",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=9.5,
            leading=12,
            textColor=JR_TEXT,
        ),
        "body": ParagraphStyle(
            "Body",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=9.5,
            leading=12,
            textColor=JR_TEXT,
        ),
        "table_header": ParagraphStyle(
            "TableHeader",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=10.5,
            leading=12,
            textColor=JR_WHITE,
        ),
        "line_desc": ParagraphStyle(
            "LineDesc",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=9.5,
            leading=12,
            textColor=JR_TEXT,
            alignment=TA_LEFT,
        ),
        "payment_title": ParagraphStyle(
            "PaymentTitle",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=10.5,
            leading=12,
            textColor=JR_PRIMARY,
        ),
        "payment_label": ParagraphStyle(
            "PaymentLabel",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=9,
            leading=12,
            textColor=JR_PRIMARY,
        ),
        "payment_value": ParagraphStyle(
            "PaymentValue",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=9.5,
            leading=12,
            textColor=JR_TEXT,
        ),
        "footer": ParagraphStyle(
            "Footer",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=6.5,
            leading=8,
            textColor=JR_TEXT,
            alignment=TA_CENTER,
        ),
        "total_bar_label": ParagraphStyle(
            "TotalBarLabel",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=24,
            leading=26,
            textColor=JR_WHITE,
            alignment=TA_LEFT,
        ),
        "total_bar_amount": ParagraphStyle(
            "TotalBarAmount",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=24,
            leading=26,
            textColor=JR_WHITE,
            alignment=TA_RIGHT,
        ),
        "subtotal_label": ParagraphStyle(
            "SubtotalLabel",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=8.5,
            leading=10,
            textColor=JR_TEXT,
            alignment=TA_RIGHT,
        ),
        "subtotal_value": ParagraphStyle(
            "SubtotalValue",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=8.5,
            leading=10,
            textColor=JR_TEXT,
            alignment=TA_RIGHT,
        ),
    }


def _logo_flowable(logo_path: Optional[str]) -> Optional[Image]:
    if not logo_path or not Path(logo_path).is_file():
        return None
    img = Image(logo_path, mask="auto")
    aspect = img.imageHeight / float(img.imageWidth)
    img.drawWidth = LOGO_WIDTH
    img.drawHeight = LOGO_WIDTH * aspect
    img.hAlign = "LEFT"
    return img


def _meta_block(doc_data: Dict[str, Any], styles: Dict[str, ParagraphStyle]) -> Table:
    rows = [
        ("Invoice Date", doc_data["issue_date"]),
        ("Invoice Number", doc_data["invoice_number"]),
        ("ABN", doc_data["company_abn"]),
    ]
    meta_rows = [
        [
            Paragraph(label, styles["meta_label"]),
            Paragraph(value, styles["meta_value"]),
        ]
        for label, value in rows
    ]
    meta_table = Table(meta_rows, colWidths=[32 * mm, 38 * mm], hAlign="RIGHT")
    meta_table.setStyle(
        TableStyle(
            [
                ("ALIGN", (0, 0), (0, -1), "RIGHT"),
                ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 1),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
            ]
        )
    )
    return meta_table


def _payment_details_table(
    bank: Dict[str, str],
    styles: Dict[str, ParagraphStyle],
    box_width: float,
) -> Table:
    label_w = box_width * 0.42
    value_w = box_width - label_w
    payment_rows = [
        [Paragraph("PAYMENT DETAILS", styles["payment_title"]), ""],
        [
            Paragraph("<b>Bank Name:</b>", styles["payment_label"]),
            Paragraph(bank["bank_name"], styles["payment_value"]),
        ],
        [
            Paragraph("<b>Account Name:</b>", styles["payment_label"]),
            Paragraph(bank["account_name"], styles["payment_value"]),
        ],
        [
            Paragraph("<b>BSB:</b>", styles["payment_label"]),
            Paragraph(bank["bsb"], styles["payment_value"]),
        ],
        [
            Paragraph("<b>Account Number:</b>", styles["payment_label"]),
            Paragraph(bank["account_number"], styles["payment_value"]),
        ],
    ]
    reference = (bank.get("payment_reference") or "").strip()
    if reference:
        payment_rows.append(
            [
                Paragraph("<b>Payment Reference:</b>", styles["payment_label"]),
                Paragraph(reference, styles["payment_value"]),
            ]
        )
        payment_rows.append(
            [
                Paragraph(
                    "<i>Please use the Invoice Number as your bank transfer payment reference.</i>",
                    styles["payment_value"],
                ),
                "",
            ]
        )
    payment_table = Table(payment_rows, colWidths=[label_w, value_w])
    style_commands = [
        ("SPAN", (0, 0), (1, 0)),
        ("BACKGROUND", (0, 0), (-1, -1), JR_GREEN_LIGHT),
        ("BOX", (0, 0), (-1, -1), 1, JR_GREEN_TABLE),
        ("LEFTPADDING", (0, 0), (-1, -1), 12),
        ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (0, 1), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (1, 0), 10),
        ("BOTTOMPADDING", (0, 0), (1, 0), 6),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]
    if reference:
        style_commands.insert(1, ("SPAN", (0, len(payment_rows) - 1), (1, len(payment_rows) - 1)))
    payment_table.setStyle(TableStyle(style_commands))
    payment_table.splitByRow = 0
    return payment_table


def _payment_options_table(
    options: Dict[str, Any],
    styles: Dict[str, ParagraphStyle],
    box_width: float,
) -> Table:
    rows = [
        [Paragraph("PAYMENT METHOD", styles["payment_title"]), ""],
        [
            Paragraph("<b>Bank Transfer</b>", styles["payment_label"]),
            Paragraph(
                "Total: {0}<br/>No processing fee".format(
                    options.get("bank_total_display", "")
                ),
                styles["payment_value"],
            ),
        ],
    ]
    if options.get("card_payments_visible"):
        pct = options.get("surcharge_percent_display") or "0"
        rows.extend(
            [
                [
                    Paragraph("<b>Credit Card</b>", styles["payment_label"]),
                    Paragraph(
                        "Total: {0}<br/>Includes {1}% card processing fee".format(
                            options.get("card_total_display", ""),
                            pct,
                        ),
                        styles["payment_value"],
                    ),
                ],
                [
                    Paragraph(
                        "<i>{0}</i>".format(options.get("compliance_note", "")),
                        styles["payment_value"],
                    ),
                    "",
                ],
            ]
        )
    label_w = box_width * 0.38
    value_w = box_width - label_w
    table = Table(rows, colWidths=[label_w, value_w])
    style_commands = [
        ("SPAN", (0, 0), (1, 0)),
        ("BACKGROUND", (0, 0), (-1, -1), JR_GREEN_LIGHT),
        ("BOX", (0, 0), (-1, -1), 1, JR_GREEN_TABLE),
        ("LEFTPADDING", (0, 0), (-1, -1), 12),
        ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (0, 1), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 4),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]
    if options.get("card_payments_visible"):
        style_commands.insert(1, ("SPAN", (0, 3), (1, 3)))
    table.setStyle(TableStyle(style_commands))
    table.splitByRow = 0
    return table


def _pay_now_button_table(
    options: Dict[str, Any],
    styles: Dict[str, ParagraphStyle],
    box_width: float,
) -> Optional[Table]:
    pay_url = (options.get("pay_now_url") or "").strip()
    if not options.get("can_pay_now") or not pay_url:
        return None
    pct = options.get("surcharge_percent_display") or "0"
    card_total = options.get("card_total_display") or ""
    link_html = (
        '<a href="{0}" color="#083d28"><b>Pay Now by Credit Card — {1}</b></a>'
    ).format(pay_url, card_total)
    note_html = (
        "Secure online payment. Includes {0}% card processing surcharge."
    ).format(pct)
    table = Table(
        [
            [Paragraph(link_html, styles["payment_value"])],
            [Paragraph(note_html, styles["payment_value"])],
        ],
        colWidths=[box_width],
    )
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), JR_GREEN_LIGHT),
                ("BOX", (0, 0), (-1, -1), 1.5, JR_GREEN_TABLE),
                ("LEFTPADDING", (0, 0), (-1, -1), 18),
                ("RIGHTPADDING", (0, 0), (-1, -1), 18),
                ("TOPPADDING", (0, 0), (-1, -1), 10),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]
        )
    )
    return table


def _line_items_table(doc_data: Dict[str, Any], styles: Dict[str, ParagraphStyle]) -> Table:
    """Description / Qty / Unit price / Amount table (shared by the invoice and the receipt)."""
    desc_w = CONTENT_WIDTH * 0.48
    qty_w = CONTENT_WIDTH * 0.12
    unit_w = CONTENT_WIDTH * 0.20
    amt_w = CONTENT_WIDTH - desc_w - qty_w - unit_w

    table_header = [
        Paragraph("Description", styles["table_header"]),
        Paragraph("Qty", styles["table_header"]),
        Paragraph("Unit price", styles["table_header"]),
        Paragraph("Amount", styles["table_header"]),
    ]
    rows = [table_header]
    for item in doc_data["line_items"]:
        rows.append(
            [
                Paragraph(item["description_html"], styles["line_desc"]),
                Paragraph(item["quantity"], styles["line_desc"]),
                Paragraph(item["unit_price"], styles["line_desc"]),
                Paragraph(item["amount"], styles["line_desc"]),
            ]
        )

    line_table = Table(
        rows,
        colWidths=[desc_w, qty_w, unit_w, amt_w],
        repeatRows=1,
    )
    line_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), JR_GREEN_TABLE),
                ("TEXTCOLOR", (0, 0), (-1, 0), JR_WHITE),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, 0), 10.5),
                ("BOTTOMPADDING", (0, 0), (-1, 0), 10),
                ("TOPPADDING", (0, 0), (-1, 0), 10),
                ("LINEBELOW", (0, 0), (-1, 0), 1, JR_GREEN_TABLE),
                ("LINEBELOW", (0, 1), (-1, -2), 0.25, JR_BORDER_SUBTLE),
                ("LINEBELOW", (0, -1), (-1, -1), 0.75, JR_GREEN_TABLE),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [JR_WHITE, JR_GREEN_LIGHT]),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 1), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 1), (-1, -1), 8),
                ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
            ]
        )
    )
    return line_table


# Compact invoice layout (2026-12-16): the whole invoice fits on one A4 page and
# reads well as a phone image. Levels are tried in order; the first that fits on
# one page wins. Nothing is ever dropped: if even the tightest level needs more
# room, the tightest level simply continues on a second page.
INVOICE_DENSITY_LEVELS = (
    {"logo": 44 * mm, "title": 20, "body": 9.5, "lead": 11.5, "pad": 5, "hdr": 9.5, "gap": 3 * mm, "total": 15},
    {"logo": 38 * mm, "title": 18, "body": 8.8, "lead": 10.5, "pad": 3.2, "hdr": 9, "gap": 2.2 * mm, "total": 14},
    {"logo": 34 * mm, "title": 16, "body": 8.0, "lead": 9.4, "pad": 2, "hdr": 8.5, "gap": 1.6 * mm, "total": 13},
)


def _compact_styles(d: Dict[str, Any]) -> Dict[str, ParagraphStyle]:
    st = dict(_styles())

    def tweak(key, **kw):
        st[key] = ParagraphStyle(st[key].name + "Compact", parent=st[key], **kw)

    body, lead = d["body"], d["lead"]
    tweak("invoice_title", fontSize=d["title"], leading=d["title"] + 2, charSpace=0.8)
    tweak("contact_line", fontSize=min(7.5, body - 1), leading=min(10, lead - 1.5), alignment=TA_RIGHT)
    tweak("customer_name", fontSize=body + 1, leading=lead + 1)
    tweak("customer_detail", fontSize=body, leading=lead)
    tweak("table_header", fontSize=d["hdr"], leading=d["hdr"] + 2)
    tweak("line_desc", fontSize=body, leading=lead)
    tweak("payment_title", fontSize=body, leading=lead)
    tweak("payment_label", fontSize=body - 0.5, leading=lead)
    tweak("payment_value", fontSize=body - 0.5, leading=lead)
    tweak("subtotal_label", fontSize=body, leading=lead)
    tweak("subtotal_value", fontSize=body, leading=lead)
    tweak("total_bar_label", fontSize=d["total"], leading=d["total"] + 2)
    tweak("total_bar_amount", fontSize=d["total"], leading=d["total"] + 2)
    st["line_num"] = ParagraphStyle("LineNum", parent=st["line_desc"], alignment=TA_RIGHT)
    st["header_num"] = ParagraphStyle("HeaderNum", parent=st["table_header"], alignment=TA_RIGHT)
    return st


def _compact_line_items_table(doc_data: Dict[str, Any], st: Dict[str, ParagraphStyle], d: Dict[str, Any]) -> Table:
    """Wider Description column (60%) so descriptions wrap less."""
    desc_w = CONTENT_WIDTH * 0.60
    qty_w = CONTENT_WIDTH * 0.09
    unit_w = CONTENT_WIDTH * 0.155
    amt_w = CONTENT_WIDTH - desc_w - qty_w - unit_w
    rows = [[
        Paragraph("Description", st["table_header"]),
        Paragraph("Qty", st["header_num"]),
        Paragraph("Unit price", st["header_num"]),
        Paragraph("Amount", st["header_num"]),
    ]]
    for item in doc_data["line_items"]:
        rows.append([
            Paragraph(item["description_html"], st["line_desc"]),
            Paragraph(item["quantity"], st["line_num"]),
            Paragraph(item["unit_price"], st["line_num"]),
            Paragraph(item["amount"], st["line_num"]),
        ])
    pad = d["pad"]
    table = Table(rows, colWidths=[desc_w, qty_w, unit_w, amt_w], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), JR_GREEN_TABLE),
        ("LINEBELOW", (0, 0), (-1, 0), 1, JR_GREEN_TABLE),
        ("LINEBELOW", (0, 1), (-1, -2), 0.25, JR_BORDER_SUBTLE),
        ("LINEBELOW", (0, -1), (-1, -1), 0.75, JR_GREEN_TABLE),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [JR_WHITE, JR_GREEN_LIGHT]),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, 0), pad + 1),
        ("BOTTOMPADDING", (0, 0), (-1, 0), pad + 1),
        ("TOPPADDING", (0, 1), (-1, -1), pad),
        ("BOTTOMPADDING", (0, 1), (-1, -1), pad),
    ]))
    return table


def _combined_payment_table(
    doc_data: Dict[str, Any], st: Dict[str, ParagraphStyle], box_width: float, d: Dict[str, Any]
) -> Table:
    """Payment Method + Payment Details in one box (bank details and reference always kept)."""
    options = doc_data.get("payment_options") or {}
    bank = doc_data["bank"]
    label_w = box_width * 0.40
    rows: List[List[Any]] = [[Paragraph("PAYMENT \u2014 BANK TRANSFER", st["payment_title"]), ""]]
    span_rows = [0]
    if options.get("bank_total_display"):
        rows.append([
            Paragraph("<b>Amount:</b>", st["payment_label"]),
            Paragraph("{0} (no processing fee)".format(options.get("bank_total_display")), st["payment_value"]),
        ])
    for label, key in (
        ("Bank Name:", "bank_name"),
        ("Account Name:", "account_name"),
        ("BSB:", "bsb"),
        ("Account Number:", "account_number"),
    ):
        rows.append([
            Paragraph("<b>{0}</b>".format(label), st["payment_label"]),
            Paragraph(_pdf_markup(bank.get(key) or ""), st["payment_value"]),
        ])
    reference = (bank.get("payment_reference") or "").strip()
    if reference:
        rows.append([
            Paragraph("<b>Payment Reference:</b>", st["payment_label"]),
            Paragraph("<b>{0}</b>".format(_pdf_markup(reference)), st["payment_value"]),
        ])
        rows.append([Paragraph(
            "<i>Please use the Invoice Number as your bank transfer payment reference.</i>",
            st["payment_value"],
        ), ""])
        span_rows.append(len(rows) - 1)
    if options.get("card_payments_visible"):
        pct = options.get("surcharge_percent_display") or "0"
        rows.append([
            Paragraph("<b>Credit Card:</b>", st["payment_label"]),
            Paragraph("Total: {0} (includes {1}% card processing fee)".format(
                options.get("card_total_display", ""), pct), st["payment_value"]),
        ])
        rows.append([Paragraph("<i>{0}</i>".format(options.get("compliance_note", "")), st["payment_value"]), ""])
        span_rows.append(len(rows) - 1)
    table = Table(rows, colWidths=[label_w, box_width - label_w])
    pad = max(1.0, d["pad"] * 0.45)
    cmds = [
        ("BACKGROUND", (0, 0), (-1, -1), JR_GREEN_LIGHT),
        ("BOX", (0, 0), (-1, -1), 1, JR_GREEN_TABLE),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), pad),
        ("BOTTOMPADDING", (0, 0), (-1, -1), pad),
        ("TOPPADDING", (0, 0), (-1, 0), pad + 4),
        ("BOTTOMPADDING", (0, -1), (-1, -1), pad + 4),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]
    for r in span_rows:
        cmds.append(("SPAN", (0, r), (1, r)))
    table.setStyle(TableStyle(cmds))
    table.splitByRow = 0
    return table


def _compact_invoice_story(doc_data: Dict[str, Any], d: Dict[str, Any]) -> List[Any]:
    st = _compact_styles(d)
    gap = d["gap"]
    story: List[Any] = []

    # Header: small logo left, contact lines right (one row instead of two).
    logo = _logo_flowable(doc_data.get("logo_path"))
    if logo:
        aspect = logo.drawHeight / float(logo.drawWidth)
        logo.drawWidth = d["logo"]
        logo.drawHeight = d["logo"] * aspect
    contact = Paragraph(doc_data["company_contact_line"], st["contact_line"])
    header = Table([[logo or "", contact]], colWidths=[CONTENT_WIDTH * 0.42, CONTENT_WIDTH * 0.58])
    header.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.append(header)
    story.append(HRFlowable(width="100%", thickness=0.5, color=JR_BORDER_SUBTLE, spaceBefore=gap, spaceAfter=gap))

    title_row = Table(
        [[
            [Paragraph("TAX INVOICE", st["invoice_title"]),
             HRFlowable(width=40 * mm, thickness=0.5, color=JR_PRIMARY, spaceBefore=1.5 * mm, spaceAfter=0, hAlign="LEFT")],
            _meta_block(doc_data, st),
        ]],
        colWidths=[CONTENT_WIDTH * 0.52, CONTENT_WIDTH * 0.48],
        hAlign="LEFT",
    )
    title_row.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.append(title_row)
    story.append(Spacer(1, gap))

    story.append(Paragraph("BILL TO", st["section_heading"]))
    story.append(Paragraph(_pdf_markup(doc_data.get("customer_name") or ""), st["customer_name"]))
    for line in doc_data.get("pickup_lines") or [doc_data.get("pickup_line") or "Pickup:"]:
        story.append(Paragraph(_pdf_markup(line), st["customer_detail"]))
    story.append(Paragraph(_pdf_markup(doc_data.get("dropoff_line") or "Drop-off:"), st["customer_detail"]))
    story.append(Spacer(1, gap))

    story.append(_compact_line_items_table(doc_data, st, d))

    # Bottom: payment box (left) beside Subtotal / GST / Total (right).
    totals = doc_data["totals"]
    right_w = CONTENT_WIDTH * 0.44
    left_w = CONTENT_WIDTH - right_w - 4 * mm
    total_rows: List[List[Any]] = []
    if totals["gst_enabled"]:
        total_rows += [
            [Paragraph("Subtotal (ex GST)", st["subtotal_label"]), Paragraph(invoice.format_aud(totals["subtotal"]), st["subtotal_value"])],
            [Paragraph("GST (10%)", st["subtotal_label"]), Paragraph(invoice.format_aud(totals["gst_amount"]), st["subtotal_value"])],
        ]
    total_label = "TOTAL AUD (incl. GST)" if totals["gst_enabled"] else "TOTAL AUD"
    label_style = ParagraphStyle("TotalLbl", parent=st["total_bar_label"], fontSize=d["total"] - 5, leading=d["total"])
    total_rows.append([
        Paragraph(total_label, label_style),
        Paragraph(invoice.format_aud(totals["total"]), st["total_bar_amount"]),
    ])
    totals_table = Table(total_rows, colWidths=[right_w * 0.60, right_w * 0.40])
    last = len(total_rows) - 1
    totals_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 1.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
        ("BACKGROUND", (0, last), (-1, last), JR_GREEN_TABLE),
        ("TOPPADDING", (0, last), (-1, last), 7),
        ("BOTTOMPADDING", (0, last), (-1, last), 7),
        ("LINEABOVE", (0, 0), (-1, 0), 0.5, JR_BORDER_SUBTLE),
    ]))
    payment = _combined_payment_table(doc_data, st, left_w, d)
    bottom = Table([[payment, "", totals_table]], colWidths=[left_w, 4 * mm, right_w])
    bottom.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    bottom.splitByRow = 0
    bottom_story: List[Any] = [Spacer(1, gap * 1.5), bottom]

    pay_now_table = _pay_now_button_table(doc_data.get("payment_options") or {}, st, CONTENT_WIDTH)
    if pay_now_table:
        bottom_story += [Spacer(1, gap), pay_now_table]
    bottom_story += [
        Spacer(1, gap),
        HRFlowable(width="100%", thickness=0.4, color=JR_BORDER_SUBTLE, spaceAfter=gap * 0.6),
        Paragraph(doc_data["footer_tagline"], st["footer"]),
    ]
    story.append(KeepTogether(bottom_story))
    return story


def _render_invoice(doc_data: Dict[str, Any], d: Dict[str, Any]) -> tuple:
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=MARGIN_H,
        rightMargin=MARGIN_H,
        topMargin=10 * mm,
        bottomMargin=10 * mm,
        title="Tax Invoice {0}".format(doc_data.get("invoice_number") or ""),
    )
    doc.build(_compact_invoice_story(doc_data, d))
    return buffer.getvalue(), doc.page


def generate_invoice_pdf(booking: Dict[str, Any]) -> bytes:
    """Build a branded customer invoice PDF (A4 portrait, one page whenever possible)."""
    doc_data = build_invoice_document(booking)
    pdf_bytes = b""
    for level in INVOICE_DENSITY_LEVELS:
        pdf_bytes, pages = _render_invoice(doc_data, level)
        if pages <= 1:
            break
    return pdf_bytes


def generate_invoice_png(booking: Dict[str, Any], zoom: float = 3.0) -> bytes:
    """High-resolution PNG of the invoice (same layout as the PDF; pages stacked if more than one)."""
    import fitz  # PyMuPDF

    pdf = fitz.open(stream=generate_invoice_pdf(booking), filetype="pdf")
    try:
        matrix = fitz.Matrix(zoom, zoom)
        pixmaps = [page.get_pixmap(matrix=matrix, alpha=False) for page in pdf]
        from PIL import Image as PILImage, ImageChops

        pages = [PILImage.frombytes("RGB", (p.width, p.height), p.samples) for p in pixmaps]
        # Drop the blank paper below the footer of the last page so the image is
        # no taller than the invoice itself (better on a phone screen).
        last = pages[-1]
        bbox = ImageChops.difference(last, PILImage.new("RGB", last.size, "white")).getbbox()
        if bbox:
            bottom = min(last.height, bbox[3] + int(10 * mm * zoom))  # 10 mm bottom margin
            pages[-1] = last.crop((0, 0, last.width, bottom))
        width = max(p.width for p in pages)
        height = sum(p.height for p in pages)
        sheet = PILImage.new("RGB", (width, height), "white")
        y = 0
        for page_img in pages:
            sheet.paste(page_img, (0, y))
            y += page_img.height
        out = io.BytesIO()
        sheet.save(out, format="PNG", optimize=True)
        return out.getvalue()
    finally:
        pdf.close()


# ---------------------------------------------------------------------------- Receipt
# Same branding and the same invoice numbers (build_invoice_document), never recalculated.

RECEIPT_THANK_YOU = "Thank you for choosing Japanese Removals."


def build_receipt_document(booking: Dict[str, Any]) -> Dict[str, Any]:
    """Receipt layout data: the invoice document plus receipt / payment fields."""
    import receipts

    doc = build_invoice_document(booking)
    totals = doc["totals"]
    paid_on = receipts.payment_date(booking)
    amount_paid = booking.get("amount_paid")
    total_paid = totals["total"]
    # Full payment only for now; amount_paid / balance are ready for part payments.
    balance = 0.0
    doc.update(
        {
            "receipt_number": str(booking.get("receipt_number") or "").strip() or "—",
            "booking_number": "#{0}".format(booking.get("id")),
            "payment_date": _format_display_date(paid_on.isoformat()) if paid_on else "—",
            "payment_method": receipts.inferred_method(booking) or "—",
            "total_paid": total_paid,
            "amount_paid_recorded": float(amount_paid) if amount_paid not in (None, "") else None,
            "balance": balance,
            "paid_status_label": "PAID IN FULL" if balance <= 0.005 else "PAYMENT RECEIVED",
            "thank_you": RECEIPT_THANK_YOU,
        }
    )
    return doc


def _receipt_meta_block(doc_data: Dict[str, Any], styles: Dict[str, ParagraphStyle]) -> Table:
    rows = [
        ("Receipt Number", doc_data["receipt_number"]),
        ("Invoice Number", doc_data["invoice_number"]),
        ("Booking Number", doc_data["booking_number"]),
        ("Payment Date", doc_data["payment_date"]),
        ("ABN", doc_data["company_abn"]),
    ]
    table = Table(
        [[Paragraph(label, styles["meta_label"]), Paragraph(_pdf_markup(value), styles["meta_value"])] for label, value in rows],
        colWidths=[32 * mm, 38 * mm],
        hAlign="RIGHT",
    )
    table.setStyle(
        TableStyle(
            [
                ("ALIGN", (0, 0), (-1, -1), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 1),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
            ]
        )
    )
    return table


def _paid_stamp(label: str, styles: Dict[str, ParagraphStyle]) -> Table:
    stamp_style = ParagraphStyle(
        "PaidStamp", parent=styles["total_bar_label"], textColor=JR_PRIMARY, alignment=TA_CENTER, fontSize=15, leading=18
    )
    stamp = Table([[Paragraph(label, stamp_style)]], colWidths=[62 * mm], hAlign="LEFT")
    stamp.setStyle(
        TableStyle(
            [
                ("BOX", (0, 0), (-1, -1), 2, JR_PRIMARY),
                ("BACKGROUND", (0, 0), (-1, -1), JR_GREEN_LIGHT),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    return stamp


def _payment_received_table(doc_data: Dict[str, Any], styles: Dict[str, ParagraphStyle], box_width: float) -> Table:
    label_w = box_width * 0.42
    rows = [
        [Paragraph("PAYMENT RECEIVED", styles["payment_title"]), ""],
        [Paragraph("<b>Payment Method:</b>", styles["payment_label"]), Paragraph(_pdf_markup(doc_data["payment_method"]), styles["payment_value"])],
        [Paragraph("<b>Payment Date:</b>", styles["payment_label"]), Paragraph(doc_data["payment_date"], styles["payment_value"])],
        [Paragraph("<b>Amount Paid:</b>", styles["payment_label"]), Paragraph(invoice.format_aud(doc_data["total_paid"]), styles["payment_value"])],
        [Paragraph("<b>Balance Due:</b>", styles["payment_label"]), Paragraph(invoice.format_aud(doc_data["balance"]), styles["payment_value"])],
        [Paragraph("<b>For Invoice:</b>", styles["payment_label"]), Paragraph(doc_data["invoice_number"], styles["payment_value"])],
    ]
    table = Table(rows, colWidths=[label_w, box_width - label_w], hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("SPAN", (0, 0), (1, 0)),
                ("BACKGROUND", (0, 0), (-1, -1), JR_GREEN_LIGHT),
                ("BOX", (0, 0), (-1, -1), 1, JR_GREEN_TABLE),
                ("LEFTPADDING", (0, 0), (-1, -1), 12),
                ("RIGHTPADDING", (0, 0), (-1, -1), 12),
                ("TOPPADDING", (0, 1), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 1), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (1, 0), 10),
                ("BOTTOMPADDING", (0, 0), (1, 0), 6),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]
        )
    )
    table.splitByRow = 0
    return table


def generate_receipt_pdf(booking: Dict[str, Any]) -> bytes:
    """Branded payment receipt PDF (A4 portrait), using the invoice's figures."""
    doc_data = build_receipt_document(booking)
    styles = _styles()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=MARGIN_H,
        rightMargin=MARGIN_H,
        topMargin=MARGIN_V,
        bottomMargin=MARGIN_V,
        title="Receipt {0}".format(doc_data["receipt_number"]),
        author=doc_data["company_name"],
    )
    story: List[Any] = []
    logo = _logo_flowable(doc_data.get("logo_path"))
    if logo:
        story.append(logo)
        story.append(Spacer(1, 2 * mm))
    story.append(Paragraph(doc_data["company_contact_line"], styles["contact_line"]))
    story.append(Spacer(1, SECTION_GAP))
    story.append(HRFlowable(width="100%", thickness=0.5, color=JR_BORDER_SUBTLE, spaceAfter=SECTION_GAP))

    title_left = [
        Paragraph("RECEIPT", styles["invoice_title"]),
        Spacer(1, 2 * mm),
        HRFlowable(width=62 * mm, thickness=0.5, color=JR_PRIMARY, spaceAfter=3 * mm),
        _paid_stamp(doc_data["paid_status_label"], styles),
    ]
    title_row = Table(
        [[title_left, _receipt_meta_block(doc_data, styles)]],
        colWidths=[CONTENT_WIDTH * 0.52, CONTENT_WIDTH * 0.48],
        hAlign="LEFT",
    )
    title_row.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    story.append(title_row)
    story.append(Spacer(1, SECTION_GAP))

    story.append(Paragraph("RECEIVED FROM", styles["section_heading"]))
    story.append(Paragraph(_pdf_markup(doc_data.get("customer_name") or ""), styles["customer_name"]))
    for line in doc_data.get("pickup_lines") or [doc_data.get("pickup_line") or "Pickup:"]:
        story.append(Paragraph(_pdf_markup(line), styles["customer_detail"]))
    story.append(Paragraph(_pdf_markup(doc_data.get("dropoff_line") or "Drop-off:"), styles["customer_detail"]))
    story.append(Spacer(1, BILL_GAP))
    story.append(_line_items_table(doc_data, styles))

    totals = doc_data["totals"]
    bottom: List[Any] = [
        Spacer(1, TOTALS_TOP_GAP),
        HRFlowable(width="100%", thickness=0.5, color=JR_BORDER_SUBTLE, spaceAfter=TOTALS_TOP_GAP),
    ]
    if totals["gst_enabled"]:
        subtotal_rows = [
            ["Subtotal (ex GST)", invoice.format_aud(totals["subtotal"])],
            ["GST (10%)", invoice.format_aud(totals["gst_amount"])],
        ]
    else:
        subtotal_rows = [
            ["Subtotal", invoice.format_aud(totals["subtotal"])],
            ["GST", "Not charged"],
        ]
    subtotal_table = Table(
        [[Paragraph(a, styles["subtotal_label"]), Paragraph(b, styles["subtotal_value"])] for a, b in subtotal_rows],
        colWidths=[54 * mm, 44 * mm],
        hAlign="RIGHT",
    )
    subtotal_table.setStyle(
        TableStyle(
            [
                ("ALIGN", (0, 0), (-1, -1), "RIGHT"),
                ("TOPPADDING", (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    bottom += [subtotal_table, Spacer(1, TOTAL_GAP)]
    total_bar = Table(
        [[
            Paragraph("TOTAL PAID AUD" + (" (incl. GST)" if totals["gst_enabled"] else ""), styles["total_bar_label"]),
            Paragraph(invoice.format_aud(doc_data["total_paid"]), styles["total_bar_amount"]),
        ]],
        colWidths=[CONTENT_WIDTH * 0.7, CONTENT_WIDTH * 0.3],
        hAlign="LEFT",
    )
    total_bar.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), JR_GREEN_TABLE),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 10),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
                ("LEFTPADDING", (0, 0), (-1, -1), 12),
                ("RIGHTPADDING", (0, 0), (-1, -1), 12),
            ]
        )
    )
    bottom += [total_bar, Spacer(1, SECTION_GAP), _payment_received_table(doc_data, styles, SUBTOTAL_BLOCK_W)]
    bottom += [
        Spacer(1, SECTION_GAP),
        Paragraph(doc_data["thank_you"], styles["body"]),
        Spacer(1, SECTION_GAP),
        HRFlowable(width="100%", thickness=0.4, color=JR_BORDER_SUBTLE, spaceAfter=SECTION_GAP),
        Paragraph(doc_data["footer_tagline"], styles["footer"]),
    ]
    story.append(KeepTogether(bottom))
    doc.build(story)
    return buffer.getvalue()
