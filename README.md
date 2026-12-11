# Post Ripper

Post Ripper is a Windows desktop app for reviewing a settled Catch-e lease and preparing initial Payroll Advice PDFs. The public build has read-only access to Catch-e records. It displays the current setup, saved payment arrangements and the Employee Contribution Method (ECM) assessment for each fringe benefits tax (FBT) year.

After signing in with your Catch-e API credentials, load a contract and select **Review ECM and FBT**. The review uses the statutory rate, the applicable vehicle FBT value and days held. It allocates the contribution across the year's remaining pays and shows the proposed Employee Contribution and ECM Clearing amounts. When payroll dates are unavailable, it labels the saved Lease dates as the basis of the estimate. Years with earlier pays require reconciliation of contributions already made.

Use the billing period and scope controls to inspect one billing, the rest of its FBT year, or subsequent billings. The FBT cross-check flags positive budget or actual fringe benefit figures and shows when part of the result is unavailable.

## Review payment variances

Choose **Review payment variances** after loading a contract with saved payment schedules. Post Ripper compares net Life Billing Budget with net Life Payments and treats differences from −$1.00 to +$1.00 as within tolerance. For a fresh lease with an out-of-tolerance balance, it previews the net per-billing adjustment. Finance, Management Fee and Comprehensive Insurance are reviewed separately. Apply approved budget changes through the internal workflow after confirming GST treatment.

## Prepare Payroll Advice

Generate and populate one Catch-e Payroll Advice workbook, then load the same contract in Post Ripper and select the saved `.xlsx` file under **Payroll Advice**. The app checks saved amounts for every Lease billing and the saved FBT result for each applicable year before the final year. It shows an advice for each of the first two FBT years with billings. Where amounts change, the PDF includes a dated schedule. The second advice starts with the first saved billing in April or later. An EV marked **EV Exempt Reportable** has zero ECM.

The review shows the pre-tax deduction including the uploaded Luxury Car Charge, post-tax ECM, total deductions and the separate Lease invoice amount. Save a PDF for each reviewed year. This workflow requires desktop Microsoft Excel on Windows, opens the source workbook read-only, and applies to initial deductions before billing begins.

## Run from source

Use Python 3.12 and Microsoft Edge WebView2 on Windows.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-desktop.txt
.\.venv\Scripts\python.exe -B app.py
```

## Test and build

The tests and desktop smoke checks use synthetic contracts and a local test transport. Payment workflow tests cover 12-, 24-, 48- and 60-month schedules. Finance uses one deferred period. Management Fee and eligible insurance use the full term.

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -q
node --check frontend/app.js
.\.venv\Scripts\python.exe -B tools\smoke_desktop.py
.\.venv\Scripts\python.exe -B tools\smoke_payment_desktop.py --dark --compact
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\tools\build_windows.ps1 -Python .\.venv\Scripts\python.exe
```

The build outputs `output\post-ripper\Post Ripper\Post Ripper.exe`. Open it with `Start Post Ripper.cmd`.

## API diagnostics

To capture request counts, response status, elapsed time and cooldowns, start the app from source with a metrics file.

```powershell
.\.venv\Scripts\python.exe -B app.py --api-metrics "$env:TEMP\post-ripper-api.jsonl"
```

The countdown follows Catch-e's rate-limit response. A repository update does not change an active cooldown.
