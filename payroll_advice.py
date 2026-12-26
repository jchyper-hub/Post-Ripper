"""Prepare full-term payroll advice from a populated Catch-e workbook and saved Lease budgets."""

from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from itertools import groupby
from time import monotonic
from xml.etree import ElementTree
from pathlib import Path
from tempfile import TemporaryDirectory
from shutil import copyfile
from zipfile import BadZipFile, ZipFile

import ecm
from external_apps import external_launch
from app_settings import known_status_account
from billing_count import billing_dates
from catch_e_client import APIError, identifier
from variance import amount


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


def check_workbook(path):
    if path.suffix.lower() != ".xlsx" or path.stat().st_size > 32_000_000:
        raise APIError("Select a populated Catch-e Payroll Advice .xlsx workbook (up to 32 MB).")
    try:
        with ZipFile(path) as workbook:
            if sum(entry.file_size for entry in workbook.infolist()) > 128_000_000:
                raise APIError("The workbook is too large to open.")
            if any(name.startswith(("xl/macrosheets/", "xl/externallinks/", "xl/embeddings/", "xl/activex/", "xl/querytables/"))
                   or name in ("xl/connections.xml", "xl/vbaproject.bin")
                   for name in map(str.lower, workbook.namelist())):
                raise APIError("Select a Catch-e workbook without macros, external links or data connections.")
    except BadZipFile as error:
        raise APIError("The selected file is not a readable .xlsx workbook.") from error



def deductions(contract, quote, billing, budgets, cycle, lcc):
    if any(not contract.get(k) or str(contract[k]) != str(quote.get(k)) for k in ("client_id", "driver_id")):
        raise APIError("Contract and quote have different client or driver details.")
    skip = ecm.eligibility(contract, quote)
    ev = contract.get("fbt_treatment_type") == "ev-exempt-reportable"
    zero_ecm = ev or bool(skip and skip.get("operating"))
    if skip and not zero_ecm:
        raise APIError("Payroll Advice supports statutory ECM, Operating Cost ECM and exempt EV contracts.")
    try:
        start = date.fromisoformat(contract["contract_start"])
        structure = billing["billing_structure"]
        count = structure["periodic_billings"]
        summary = billing["rental_billing_summary"]
        if (billing.get("previous_period") != 0 or structure.get("initial_billings") != 0
                or billing.get("billing_started_flag", billing.get("billing_started")) != "no"):
            raise APIError("Use a new Lease with pending periodic billings only.")
        if cycle != structure["billing_interval"]:
            raise APIError("Payroll and Lease billing cycles differ.")
        dates = billing_dates(structure["periodic_start_date"], contract["contract_end"], cycle,
                              count, summary["final"]["billing_date"], contract.get("billing_common_day"))
        if len(dates) != count or dates[1] < start.isoformat():
            raise APIError("Check the saved Lease billing dates and count.")
    except (ValueError, KeyError, TypeError, AttributeError):
        raise APIError("Incomplete contract dates or Lease billing details.") from None

    periods = defaultdict(dict)
    for row in budgets:
        i, code = row.get("billing_period"), row.get("posting_class_code")
        if (type(i) is not int or i not in dates or dates[i] != row.get("billing_date")
                or row.get("billing_type_flag") != "periodic" or row.get("status_flag") != "pending"
                or not code or code in periods[i]):
            raise APIError("Check duplicate, misaligned or processed Lease budgets.")
        periods[i][code] = amount(row.get("amount_net")), amount(row.get("amount_gst"))

    entries = []
    zero = Decimal("0.00")
    for i, day in dates.items():
        rows = periods[i]
        if "FIN" not in rows:
            raise APIError("Missing Finance budget for " + day)
        net, gst = rows.get("ECM", (zero, zero))
        if (rows.get("ECMC", (zero, zero)) != (-net, -gst) or gst < 0
                or (zero_ecm and (net or gst)) or (not zero_ecm and net <= 0)):
            raise APIError("Check the saved ECM and ECM Clearing amounts for " + day)
        rental, tax = map(sum, zip(*rows.values()))
        invoice = rental + tax
        if i == 1:
            first = summary.get("next") or {}
            if (first.get("billing_date") != day or amount(first.get("net")) != rental
                    or amount(first.get("total")) != invoice):
                raise APIError("The first Lease invoice does not match the Billing summary.")
        post = net + gst
        total = rental + gst + lcc
        pre = total - post
        if rental <= 0 or pre < 0 or tax < gst:
            raise APIError("Cannot reconcile deductions with the invoice for " + day)
        entries.append((day, dict(rental=rental, ecmGst=gst, preTax=pre, postTax=post,
                                      total=total, remitGst=tax-gst, invoice=invoice)))
    rates = []
    for values, group in groupby(entries, key=lambda entry: entry[1]):
        days = [day for day, _ in group]
        rates.append({"from": days[0], "through": days[-1], "count": len(days),
                      **{key: format(value, ".2f") for key, value in values.items()}})
    return dict(type="EV" if ev else "ECM", rates=rates)


def read_lease(api, target, cycle, lcc, job=None):
    if job and job.phase == "done" and job.target == target and job.quote:
        saved = job.payroll_data
        if (saved and 0 <= monotonic() - saved["at"] <= 300
                and str(saved["contract"].get("contract_id")) == target
                and (saved["billing"].get("rental_billing_summary") or {}).get("next")):
            return deductions(saved["contract"], job.quote, saved["billing"], saved["budgets"], cycle, lcc)
    contract = api.entity("contract", target)
    quote = api.entity("quote", str(contract.get("quote_id")))
    return deductions(contract, quote, api.billing(target), api.lease_budgets(target), cycle, lcc)


def sheet_id(value):
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return identifier(str(value))


def luxury_charge(cell):
    # Catch-e divides the annual charge by the pay frequency without rounding.
    value = cell.Value2
    if type(value) not in (int, float) or not 0 <= value < 1e15:
        raise APIError("Check the Luxury Car Charge in the workbook.")
    if cell.HasFormula:
        cell.Formula = "=ROUND(" + cell.Formula[1:] + ",2)"
        cell.Calculate()
    return amount(cell.Value2)


def inspect_template(book):
    sheet = book.Worksheets("Packaged Novated Lease Estimate")
    data = book.Worksheets("data")
    if (sheet.Range("C40").Value2 or not sheet.Range("H30").HasFormula or any(sheet.Range(k).Value2 != v for k, v in LABELS.items())
            or sheet.PageSetup.PrintArea != "$A$2:$R$63"):
        raise APIError("Select the original Catch-e Payroll Advice template.")
    target = sheet_id(sheet.Range("H18").Value2)
    if any(sheet_id(v) != target for v in (sheet.Range("M50").Value2, book.Worksheets("Field List").Range("B1").Value2)):
        raise APIError("The workbook contract and payment references differ.")
    cycle = str(data.Range("C7").Value2).lower()
    if cycle != str(data.Range("C6").Value2).lower():
        raise APIError("Workbook billing and pay cycles differ.")
    lcc = luxury_charge(sheet.Range("I34"))
    if lcc < 0 or amount(sheet.Range("I32").Value2) != 0:
        raise APIError("Check the Luxury Car Charge and FBT Budget in the workbook.")
    return sheet, target, cycle, lcc


def display(day):
    return date.fromisoformat(day).strftime("%d/%m/%Y")



CELLS = {"I31": "rental", "I33": "ecmGst", "I37": "preTax", "I38": "postTax",
         "H45": "remitGst", "G50": "invoice", "I35": "total", "I39": "total"}


def heading(rate, cycle):
    count = rate["count"]
    return (f"{display(rate['from'])} – {display(rate['through'])}\n"
            f"{count} {cycle.title()} Deduction{'s' if count != 1 else ''}")


def excel_matches(value, expected):
    # XLSX can serialize an exact cent value like 38.45 as 38.450000000000003.
    try:
        actual = Decimal(str(value))
        return actual.is_finite() and abs(actual - amount(expected)) < Decimal("0.00000001")
    except InvalidOperation:
        return False


def update_sheet(sheet, rate, cycle):
    title = sheet.Range("H30")
    title.Value2 = heading(rate, cycle)
    title.HorizontalAlignment = title.VerticalAlignment = -4108
    title.ShrinkToFit = False
    title.WrapText = True
    title.Font.Size = 9
    for cell, key in CELLS.items():
        if key != "total":
            sheet.Range(cell).Value2 = float(rate[key])
    sheet.Range("I35").Formula = "=ROUND(SUM(I31:I34),2)"
    sheet.Range("I39").Formula = "=ROUND(SUM(I37:I38),2)"
    sheet.Range("C53:F53").ClearContents()
    sheet.Range("C54").ClearContents()
    sheet.Calculate()
    if any(not excel_matches(sheet.Range(cell).Value2, rate[key]) for cell, key in CELLS.items()):
        raise APIError("Excel totals do not match the saved deductions.")


def verify_pair(output, pdf, target, rate, cycle):
    from pypdf import PdfReader

    try:
        with ZipFile(output) as saved:
            if saved.testzip():
                raise ValueError
            root = ElementTree.fromstring(saved.read("xl/worksheets/sheet1.xml"))
            values = {c.get("r"): c.findtext("{*}v") for c in root.iterfind(".//{*}c")}
            strings = ElementTree.fromstring(saved.read("xl/sharedStrings.xml"))
            title = "".join(strings[int(values["H30"])].itertext())
            if title != heading(rate, cycle) or any(not excel_matches(values[cell], rate[key])
                                                     for cell, key in CELLS.items()):
                raise ValueError
        with pdf.open("rb") as stream:
            reader = PdfReader(stream)
            if len(reader.pages) != 1:
                raise ValueError
            text = "".join(reader.pages[0].extract_text().split()).replace(",", "")
            required = [target, display(rate["from"]), display(rate["through"]),
                        heading(rate, cycle).splitlines()[1].replace(" ", "")]
            required.extend(rate[key] for key in ("preTax", "postTax", "total", "invoice") if Decimal(rate[key]))
            if not all(value in text for value in required):
                raise ValueError
    except Exception as error:
        raise APIError(f"Could not verify the Excel and single-page PDF pair for {display(rate['from'])}. No files published.") from error


def export(source, folder, reader, status, expected=None):
    import pythoncom
    from pywintypes import com_error
    from win32com.client import DispatchEx

    pythoncom.CoInitialize()
    excel = book = None
    failure = "Desktop Microsoft Excel is required for Payroll Advice."
    try:
        with external_launch():
            excel = DispatchEx("Excel.Application")
        excel.Visible = False
        excel.DisplayAlerts = False
        excel.EnableEvents = False
        excel.AutomationSecurity = 3
        failure = "Excel could not read the Catch-e Payroll Advice template."
        book = excel.Workbooks.Open(str(source), UpdateLinks=0, ReadOnly=True, AddToMru=False)
        excel.CalculateFull()
        sheet, target, cycle, lcc = inspect_template(book)
        if expected and target != expected:
            raise APIError("Choose the workbook for settled contract " + expected + ".")
        status("Reading saved Lease billings for " + target + "...")
        advice = reader(target, cycle, lcc)
        failure = "Excel could not export Payroll Advice. Check PDF support and the output folder."
        rates = advice["rates"]
        sheet.PageSetup.Zoom = False
        sheet.PageSetup.FitToPagesWide = 1
        sheet.PageSetup.FitToPagesTall = 1
        for number, rate in enumerate(rates, 1):
            status(f"Creating and verifying Excel and PDF {number} of {len(rates)}...")
            update_sheet(sheet, rate, cycle)
            stem = f"{target} - Payroll Advice - {number:02} - {display(rate['from']).replace('/', '.')}"
            output = folder / (stem + ".xlsx")
            pdf = folder / (stem + ".pdf")
            book.SaveCopyAs(str(output))
            sheet.ExportAsFixedFormat(0, str(pdf), 0, False, False)
            verify_pair(output, pdf, target, rate, cycle)
            rate["stem"] = stem
        return target, advice
    except com_error as error:
        raise APIError(failure) from error
    finally:
        try:
            if book is not None:
                book.Close(False)
        finally:
            try:
                if excel is not None:
                    excel.Quit()
            finally:
                pythoncom.CoUninitialize()


def prepare(api, choose, progress, job=None, directory=""):
    if not api or not known_status_account(api.profile):
        raise APIError("Sign in to the mapped Live account for Payroll Advice.")
    api.check_session()
    if not choose:
        raise APIError("Use the desktop app to choose a workbook.")
    selected = choose()
    if not selected:
        return None
    path = Path(selected)
    root = Path(directory) if directory else path.parent
    if not root.is_dir():
        raise APIError("The payroll output folder is unavailable. Choose a different folder and try again.")

    def status(text):
        progress({"payroll": text})

    try:
        status("Checking the workbook in desktop Excel...")
        check_workbook(path)
        with TemporaryDirectory(prefix=".pr-", dir=root) as tmp:
            source = Path(tmp) / "source.xlsx"
            copyfile(path, source)
            check_workbook(source)
            folder = Path(tmp) / "copies"
            folder.mkdir()
            target, advice = export(source, folder, lambda *args: read_lease(api, *args, job=job),
                                    status, job.target if job else None)
            for index in range(1, 1000):
                suffix = "" if index == 1 else f" ({index})"
                destination = root / (target + suffix)
                try:
                    folder.rename(destination)
                    break
                except FileExistsError:
                    continue
            else:
                raise APIError("Choose a different folder for the source workbook.")
            return dict(contractId=target, **advice, folder=str(destination))
    except (BadZipFile, OSError) as error:
        raise APIError("Check the workbook is readable and the output folder allows new files.") from error

