"""Prepare initial payroll advice from a populated Catch-e workbook and saved Lease budgets."""

import hashlib
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from catch_e_client import APIError
from contract_setup import calendar_date, record_id
from core_setup import fields
from ecm_review import CENT, CONTRACT_FIELDS, amount_for_year, annual_fbt_check, fbt_year_ending, rounded_fbt, saved_calendar, saved_pairs


LABELS = {
    "C18": "Contract ID",
    "C30": "Package Allocation",
    "C31": "Rental (excluding GST)",
    "C32": "FBT Budget",
    "C33": "GST on Employee Contribution",
    "C34": "Luxury Car Charge",
    "C37": "Pre Tax Deduction - Salary Sacrifice (excluding GST)",
    "C38": "Post Tax Deduction - Employee Contribution (including GST)",
    "C39": "Total Salary Deductions",
    "J50": "Payment Reference",
}


def workbook_digest(path):
    if path.suffix.lower() != ".xlsx" or path.stat().st_size > 32_000_000:
        raise APIError("Select a populated Catch-e Payroll Advice .xlsx workbook (up to 32 MB).")
    try:
        with ZipFile(path) as workbook:
            if sum(entry.file_size for entry in workbook.infolist()) > 128_000_000:
                raise APIError("The workbook is too large to open.")
            if any(name.startswith(("xl/externallinks/", "xl/embeddings/", "xl/activex/", "xl/querytables/"))
                   or name in ("xl/connections.xml", "xl/vbaproject.bin")
                   for name in map(str.lower, workbook.namelist())):
                raise APIError("Select a Catch-e workbook without macros, external links or data connections.")
    except BadZipFile as error:
        raise APIError("The selected file is not a readable .xlsx workbook.") from error
    return hashlib.sha256(path.read_bytes()).hexdigest()


def excel_workbook(path, *, advice=None, output=None):
    try:
        import pythoncom
        from pywintypes import com_error
        from win32com.client import DispatchEx
    except ImportError as error:
        raise APIError("The Excel automation component is missing. Use the complete Post Ripper installation.") from error
    pythoncom.CoInitialize()
    excel = workbook = None
    failure = "Desktop Microsoft Excel is required to open and export Payroll Advice."
    try:
        excel = DispatchEx("Excel.Application")
        excel.Visible = False
        excel.DisplayAlerts = False
        excel.EnableEvents = False
        excel.AutomationSecurity = 3  # Disable macros when opening files.
        failure = "Excel could not open the selected Catch-e Payroll Advice workbook."
        workbook = excel.Workbooks.Open(str(path), UpdateLinks=0, ReadOnly=True)
        failure = "This workbook does not match the supported Catch-e Payroll Advice template."
        sheet = workbook.Worksheets("Packaged Novated Lease Estimate")
        data = workbook.Worksheets("data")
        if (any(sheet.Range(cell).Value2 != label for cell, label in LABELS.items())
                or sheet.PageSetup.PrintArea != "$A$2:$R$63" or sheet.Range("H30").MergeArea.Address != "$H$30:$J$30"):
            raise APIError(failure)
        identifier = sheet.Range("H18").Value2
        if type(identifier) is float and identifier.is_integer():
            identifier = str(int(identifier))
        cycle = data.Range("C7").Value2
        billing_cycle = data.Range("C6").Value2
        lcc, invoice, fbt_budget = (sheet.Range(cell).Value2 for cell in ("I34", "G50", "I32"))
        if (not record_id(identifier) or not isinstance(cycle, str) or not isinstance(billing_cycle, str)
                or cycle.lower() != billing_cycle.lower() or type(invoice) not in (int, float) or invoice <= 0
                or type(lcc) not in (int, float) or (fbt_budget is not None and type(fbt_budget) not in (int, float))):
            raise APIError("Select a populated Catch-e Payroll Advice with matching payroll and billing cycles.")
        if advice:
            failure = "Excel could not update or export the Payroll Advice PDF."
            update_sheet(sheet, advice)
            sheet.ExportAsFixedFormat(0, str(output), 0, False, False)
        return {"contractId": identifier, "cycle": cycle.lower(), "lcc": lcc, "fbtBudget": fbt_budget or 0}
    except com_error as error:
        raise APIError(failure) from error
    finally:
        try:
            if workbook is not None:
                workbook.Close(False)
        finally:
            try:
                if excel is not None:
                    excel.Quit()
            finally:
                pythoncom.CoUninitialize()


def update_sheet(sheet, advice):
    rate = advice["rates"][0]
    sheet.Range("H30").Value2 = advice["label"]
    sheet.Range("H30").ShrinkToFit = True
    amounts = {"I31": "rental", "I33": "ecmGst", "I37": "preTax", "I38": "postTax", "H45": "remitGst", "G50": "invoice"}
    for cell, key in amounts.items():
        sheet.Range(cell).Value2 = float(rate[key])
    sheet.Range("I35").Formula = "=ROUND(SUM(I31:I34),2)"
    sheet.Range("I39").Formula = "=ROUND(SUM(I37:I38),2)"
    sheet.Range("C53:F53").ClearContents()
    sheet.Range("C54").ClearContents()
    effective = date.fromisoformat(rate["from"]).strftime("%d/%m/%Y")
    sheet.Range("C40:P40").Merge()
    sheet.Range("C40").Value2 = f"Deductions apply from the billing on {effective}."
    sheet.Range("C40").ShrinkToFit = True
    if len(advice["rates"]) == 2:
        extra = advice["rates"][1]
        extra_date = date.fromisoformat(extra["from"]).strftime("%d/%m/%Y")
        sheet.Range("C42:P42").Merge()
        sheet.Range("C42").Value2 = (f"From {extra_date} for {extra['count']} billing(s): pre-tax ${extra['preTax']}, "
                                   f"post-tax ${extra['postTax']}, total ${extra['total']}.")
        sheet.Range("C42").ShrinkToFit = True
    sheet.Calculate()
    if any(rounded_fbt(sheet.Range(cell).Value2) != Decimal(rate["total"]) for cell in ("I35", "I39")):
        raise APIError("Excel's package and salary totals did not match the reviewed figures.")


def invoice_budget(reader, contract_id, period, day):
    rows = reader.budgets(contract_id, None, period=period)
    if not rows or any(row.get("billing_type_flag") != "periodic" or row.get("status_flag") != "pending"
                       or calendar_date(row.get("billing_date")) != day for row in rows):
        raise APIError("The pending invoice budget could not be verified for " + day.isoformat() + ".")
    amounts = [tuple(rounded_fbt(row.get(key)) for key in ("amount_net", "amount_gst")) for row in rows]
    if any(None in pair for pair in amounts):
        raise APIError("Catch-e returned an incomplete invoice budget for " + day.isoformat() + ".")
    net, gst = map(sum, zip(*amounts))
    if net <= 0 or gst < 0:
        raise APIError("The saved invoice totals need review for " + day.isoformat() + ".")
    return net, net + gst


def lease_advice(reader, contract, quote, workbook, *, as_of=None):
    contract_id = record_id(contract.get("contract_id"))
    if not contract_id or workbook.get("contractId") != contract_id:
        raise APIError("The workbook's Contract ID does not match the loaded contract.")
    start, end = (calendar_date(contract.get(key)) for key in ("contract_start", "contract_end"))
    if not start or not end or end <= start:
        raise APIError("Verify the contract start and end dates in Catch-e first.")
    lcc = rounded_fbt(workbook.get("lcc"))
    if lcc is None or lcc < 0 or rounded_fbt(workbook.get("fbtBudget")) != 0:
        raise APIError("This workbook requires a valid Luxury Car Charge and a zero FBT Budget.")

    treatment = contract.get("fbt_treatment_type"), contract.get("fbt_benefit_type"), contract.get("ecm_flag")
    if treatment != (quote.get("fbt_treatment_type"), quote.get("fbt_benefit_type"), quote.get("ecm_flag")):
        raise APIError("The contract and linked quote have different FBT or ECM settings.")
    statutory = treatment == ("standard", "statutory", "yes")
    exempt_ev = treatment[0] == "ev-exempt-reportable"
    if not (statutory or exempt_ev or (treatment[0] == "standard" and treatment[1] in ("statutory", "operating", "exempt")
                                       and treatment[2] == "no")):
        raise APIError("Review this contract's FBT treatment before preparing payroll advice.")

    billing = reader.billing(contract_id)
    finance, contributions, clearings = (reader.budgets(contract_id, code) for code in ("FIN", *reader.ECM_CLASSES))
    calendar = saved_calendar(billing, finance, start, end)
    first_day = next(iter(calendar.values()))[0]
    if billing.get("previous_period") != 0 or first_day < (as_of or date.today()) or any(
            status != "pending" for _, status in calendar.values()):
        raise APIError("Payroll Advice covers initial deductions only. This contract has billings already due or processed.")
    cycle = billing["billing_structure"]["billing_interval"]
    if workbook.get("cycle") != cycle:
        raise APIError("The workbook's payroll cycle differs from the saved Lease billing interval.")
    pair_status, pairs = saved_pairs(calendar, contributions, clearings)
    if not pairs and (statutory or contributions or clearings):
        raise APIError("Verify the saved Employee Contribution and ECM Clearing budgets first. " + pair_status + ".")
    if pairs and (any(pair["status"] != "pending" for pair in pairs.values()) or
                  (not statutory and any(any(pair["amounts"]) for pair in pairs.values()))):
        raise APIError("The saved Lease ECM rows disagree with the contract's pending status or ECM treatment.")

    current_year = fbt_year_ending(start)
    advices = []
    for year in (current_year, current_year + 1):
        periods = [(period, day, pairs[period]["amounts"] if pairs else (Decimal(0), Decimal(0)))
                   for period, (day, _) in calendar.items() if fbt_year_ending(day) == year]
        if not periods:
            continue
        label = f"{(year - 1) % 100:02}/{year % 100:02} FBT Year"
        annual_ecm = sum(sum(amounts) for _, _, amounts in periods)
        days_held = None
        if statutory:
            fbt = reader.contract_fbt(contract_id, year)
            check = annual_fbt_check(year, fbt)
            detail = {}
            target = amount_for_year(contract, fbt or {}, start, end, year, detail)
            if check["incomplete"] or check["shortfalls"] or target is None or annual_ecm != target:
                raise APIError(f"Reconcile the saved ECM and FBT tab for {label} before preparing advice.")
            days_held = detail["coveredDays"]

        rates = []
        for (ecm_net, ecm_gst), entries in groupby(periods, key=lambda row: row[2]):
            group = list(entries)
            period, day, _ = group[0]
            rental, invoice = invoice_budget(reader, contract_id, period, day)
            # The first live invoice is independently available via the billing summary.
            if period == 1:
                first = billing["rental_billing_summary"].get("next") or {}
                if (calendar_date(first.get("billing_date")) != day or
                        (rounded_fbt(first.get("net")), rounded_fbt(first.get("total"))) != (rental, invoice)):
                    raise APIError("The first Lease invoice total does not match the saved Billing summary.")
            post_tax = ecm_net + ecm_gst
            total = rental + ecm_gst + lcc
            pre_tax, remit_gst = total - post_tax, invoice - rental - ecm_gst
            if pre_tax < 0 or remit_gst < 0:
                raise APIError(f"The saved invoice and deductions cannot be reconciled for {label}.")
            amounts = {"rental": rental, "ecmGst": ecm_gst, "lcc": lcc, "preTax": pre_tax,
                       "postTax": post_tax, "total": total, "remitGst": remit_gst, "invoice": invoice}
            rates.append({"from": day.isoformat(), "through": group[-1][1].isoformat(), "count": len(group),
                          **{key: format(value.quantize(CENT, rounding=ROUND_HALF_UP), ".2f") for key, value in amounts.items()}})
        if len(rates) > 2 or (len(rates) == 2 and any(
                rates[0][key] != rates[1][key] for key in ("rental", "lcc", "invoice"))):
            raise APIError(f"The saved billing changes for {label} cannot be represented as one initial advice.")
        advices.append({"year": year, "label": label, "rates": rates, "count": len(periods), "daysHeld": days_held,
                        "annualEcm": format(annual_ecm, ".2f"), "evExempt": exempt_ev, "statutory": statutory})
    if not advices:
        raise APIError("No billings fall in the first two FBT years of this contract.")
    if (billing != reader.billing(contract_id) or
            fields(reader.entity("contract", contract_id), CONTRACT_FIELDS) != fields(contract, CONTRACT_FIELDS)):
        raise APIError("The saved contract or billing changed during the review. Load it again.")
    return advices


def export_pdf(input_path, digest, advice, destination):
    if destination.suffix.lower() != ".pdf":
        raise APIError("Choose a filename ending in .pdf.")
    with TemporaryDirectory(prefix=".post-ripper-", dir=destination.parent) as directory:
        source = Path(directory) / "source.xlsx"
        source.write_bytes(input_path.read_bytes())
        if workbook_digest(source) != digest:
            raise APIError("The workbook changed since review. Select it again before exporting.")
        output = Path(directory) / "advice.pdf"
        excel_workbook(source, advice=advice, output=output)
        with output.open("rb") as generated:
            if generated.read(5) != b"%PDF-":
                raise APIError("Excel did not return a valid PDF.")
        output.replace(destination)
    return destination.name
