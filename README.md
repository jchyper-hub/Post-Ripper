# Post Ripper

Post Ripper is a Windows desktop app for reviewing a settled Catch-e lease. The public build is read-only apart from signing in. It displays the current setup, saved payment arrangements and the Employee Contribution Method (ECM) assessment for each fringe benefits tax (FBT) year.

After signing in with your Catch-e API credentials, load a contract and select **Review ECM and FBT**. The review uses the statutory rate, the applicable vehicle FBT value and days held. It allocates the contribution across the year's remaining pays and shows the proposed Employee Contribution and ECM Clearing amounts. When payroll dates are unavailable, it labels the saved Lease dates as the basis of the estimate. Years with earlier pays require reconciliation of contributions already made.

Use the billing period and scope controls to inspect one billing, the rest of its FBT year, or subsequent billings. The FBT cross-check flags positive budget or actual fringe benefit figures and shows when part of the result is unavailable.

## Run from source

Use Python 3.12 and Microsoft Edge WebView2 on Windows.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-desktop.txt
.\.venv\Scripts\python.exe -B app.py
```

## Test and build

The tests and desktop smoke checks use synthetic contracts and a local test transport.

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -q
node --check frontend/app.js
.\.venv\Scripts\python.exe -B tools\smoke_desktop.py
.\.venv\Scripts\python.exe -B tools\smoke_payment_desktop.py --dark --compact
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\tools\build_windows.ps1 -Python .\.venv\Scripts\python.exe
```

The build outputs `output\post-ripper\Post Ripper\Post Ripper.exe`. Open it with `Start Post Ripper.cmd`.
