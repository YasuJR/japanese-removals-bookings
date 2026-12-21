"""Shared booking form validation."""

from typing import Any, Dict, List, Tuple

import invoice_dates
import standard_rates
import job_status
import pickups
import work_periods
from crew import crew_from_storage
from booking_times import normalize_time_input, validate_times
from callout_pricing import parse_callout_minutes_form, resolve_callout_fee
from crew import crew_storage_value, merge_crew_for_edit, parse_crew_from_form
from extra_charges import parse_extra_charges_from_form


def parse_booking_form(
    form: Any, existing_crew_csv: str = "", existing_work_period_2_crew: str = ""
) -> Tuple[Dict[str, Any], List[str]]:
    """Read and validate booking fields from a Flask form."""
    customer_name = form.get("customer_name", "")
    phone = form.get("phone", "")
    email = form.get("email", "")
    pickup_address = form.get("pickup_address", "")
    delivery_address = form.get("delivery_address", "")
    move_date = form.get("move_date", "")
    num_movers_raw = form.get("num_movers", "")
    notes = form.get("notes", "")
    start_time = form.get("start_time", "")
    finish_time = form.get("finish_time", "")
    duration_hours = form.get("duration_hours", "")

    errors = []
    if not customer_name:
        errors.append("Customer name is required.")
    if not pickup_address:
        errors.append("Pickup address is required.")
    if not delivery_address:
        errors.append("Delivery address is required.")
    if not move_date:
        errors.append("Move date is required.")

    num_movers = None
    try:
        num_movers = int(num_movers_raw)
        if num_movers < 1:
            raise ValueError
    except (TypeError, ValueError):
        errors.append("Number of movers must be at least 1.")

    start_norm, finish_norm, duration_storage, time_errors = validate_times(
        start_time, finish_time, duration_hours
    )
    errors.extend(time_errors)

    if existing_crew_csv:
        crew_names = merge_crew_for_edit(existing_crew_csv, form)
    else:
        crew_names = parse_crew_from_form(form)

    hourly_rate = None
    callout_fee = None
    callout_minutes = None
    try:
        hourly_rate = float((form.get("hourly_rate") or "0").strip() or "0")
        if hourly_rate < 0:
            raise ValueError
    except (TypeError, ValueError):
        errors.append("Hourly rate must be a non-negative number.")

    # Standard rate by day of the week × movers (standard_rates). Only when the form says
    # the rate is still on the standard (hourly_rate_auto = 1, Booking New / Edit); a typed
    # special rate (auto = 0) or a form without the flag keeps the posted rate. The server
    # is the source of truth, so the saved rate never depends on the browser's clock.
    hourly_rate_auto = (form.get("hourly_rate_auto") or "").strip() == "1"
    if hourly_rate_auto and move_date and num_movers:
        standard = standard_rates.rate_for(move_date, num_movers)
        if standard is not None:
            hourly_rate = standard

    callout_minutes, callout_minute_errors = parse_callout_minutes_form(form)
    errors.extend(callout_minute_errors)
    if callout_minutes is not None and hourly_rate is not None:
        override_raw = (form.get("callout_fee_override") or "").strip()
        if not override_raw:
            override_raw = None
        callout_fee = resolve_callout_fee(
            hourly_rate,
            callout_minutes,
            override_fee=override_raw,
        )
    elif callout_minutes is None:
        callout_fee = None

    gst_enabled = 1 if form.get("gst_enabled") == "on" else 0
    payment_status = (form.get("payment_status") or "Unpaid").strip() or "Unpaid"
    invoice_status = (form.get("invoice_status") or "").strip()
    invoice_custom_text = (form.get("invoice_custom_text") or "").strip()
    invoice_description_present = "invoice_description" in form
    if invoice_description_present:
        invoice_description = form.get("invoice_description") or ""
    else:
        invoice_description = ""
    invoice_description_custom = (form.get("invoice_description_custom") or "").strip()
    invoice_bank_account_name = (form.get("invoice_bank_account_name") or "").strip()
    invoice_bank_bsb = (form.get("invoice_bank_bsb") or "").strip()
    invoice_bank_account = (form.get("invoice_bank_account") or "").strip()
    # Invoice Date (Booking Edit only; invoice_dates.resolve_from_form). Absent = unchanged.
    invoice_issue_date_present = "invoice_issue_date" in form
    invoice_issue_date, issue_date_error = invoice_dates.parse_form_date(
        form.get("invoice_issue_date")
    )
    if invoice_issue_date_present and issue_date_error:
        errors.append(issue_date_error)

    extra_charges, extra_errors = parse_extra_charges_from_form(form)
    errors.extend(extra_errors)

    status_raw = form.get("status", job_status.DEFAULT_STATUS)
    status = job_status.validate(status_raw)
    if status is None:
        errors.append("Invalid job status.")

    data = {
        "customer_name": customer_name,
        "phone": (phone or "").strip(),
        "email": (email or "").strip(),
        "pickup_address": pickup_address,
        "delivery_address": delivery_address,
        "move_date": move_date,
        "num_movers": num_movers,
        "notes": notes,
        "start_time": start_norm,
        "finish_time": finish_norm,
        "duration_hours": duration_storage,
        "crew": crew_names,
        "crew_csv": crew_storage_value(crew_names),
        "hourly_rate": hourly_rate if hourly_rate is not None else 0.0,
        "callout_fee": callout_fee if callout_fee is not None else 0.0,
        "callout_minutes": callout_minutes if callout_minutes is not None else 0,
        "gst_enabled": gst_enabled,
        "payment_status": payment_status,
        "invoice_status": invoice_status,
        "invoice_custom_text": invoice_custom_text,
        "invoice_description": invoice_description,
        "invoice_description_custom": invoice_description_custom,
        "invoice_description_present": invoice_description_present,
        "invoice_bank_account_name": invoice_bank_account_name,
        "invoice_bank_bsb": invoice_bank_bsb,
        "invoice_bank_account": invoice_bank_account,
        "invoice_issue_date": invoice_issue_date
        if not issue_date_error
        else (form.get("invoice_issue_date") or "").strip(),
        "invoice_issue_date_original": (form.get("invoice_issue_date_original") or "").strip(),
        "invoice_issue_date_follow": (form.get("invoice_issue_date_follow") or "1").strip(),
        "invoice_issue_date_present": invoice_issue_date_present and not issue_date_error,
        "hourly_rate_auto": "1" if hourly_rate_auto else ("0" if "hourly_rate_auto" in form else ""),
        "extra_charges": extra_charges,
        "truck_assigned": (form.get("truck_assigned") or "").strip(),
        "status": status or job_status.DEFAULT_STATUS,
    }
    # Optional second billing period (Booking Edit only). None = the form had no
    # work-period section, so the saved Period 2 is left as it is.
    work_period_2, period_errors = work_periods.parse_form(
        form, start_time=start_norm, finish_time=finish_norm,
        existing_crew_value=existing_work_period_2_crew,
    )
    errors.extend(period_errors)
    # Optional second pickup. None = form without the Pickup 2 section (keep saved value).
    pickup_2 = pickups.parse_form(form)
    data["pickup_address_2_present"] = pickup_2 is not None
    data[pickups.FIELD] = pickup_2 or ""
    data[pickups.FORM_FLAG] = "1" if pickup_2 else "0"
    data["work_period_2_present"] = work_period_2 is not None
    data[work_periods.FORM_FLAG] = "1" if str(form.get(work_periods.FORM_FLAG) or "") == "1" else "0"
    data.update(work_period_2 or work_periods.empty_fields())
    data["work_period_2_crew_list"] = crew_from_storage(data.get("work_period_2_crew"))
    if hourly_rate is not None and callout_fee is not None:
        import invoice as invoice_mod

        totals = invoice_mod.calculate_from_form_data(data)
        if totals["total"] < 0:
            errors.append("Invoice total cannot be negative.")
    return data, errors
