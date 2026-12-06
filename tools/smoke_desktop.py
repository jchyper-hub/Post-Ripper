"""Exercise the desktop WebView2 workflow using isolated synthetic Catch-e records."""

import json
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from time import monotonic

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from app import APP_PAGE, run_desktop
from app_settings import SettingsStore
from contract_workspace import ContractWorkspace
from test_stage3 import PROFILE, ReviewClient


SCRIPT = r"""(() => {
  const el = id => document.getElementById(id);
  if (!el('load-contract')) return null;
  const change = (id, value) => {
    el(id).value = value;
    el(id).dispatchEvent(new Event('input', {bubbles: true}));
  };
  const data = window.prSmoke ??= {step: 0};
  if (data.step === 0 && !el('load-contract').disabled) {
    change('contract-id', '123');
    el('load-form').requestSubmit();
    data.step = 1;
  } else if (data.step === 1 && !el('contract-view').hidden && !el('review-setup').disabled) {
    const fields = [...el('review-form').querySelectorAll('input')];
    data.editable = fields.map(field => field.id).join(',') === 'settlement-date,billing-date,finance-reference'
      && fields.every(field => !field.readOnly && !field.disabled);
    change('settlement-date', '2028-02-29');
    change('billing-date', '2028-03-01');
    change('finance-reference', 'UI-SYNTHETIC');
    el('review-form').requestSubmit();
    data.step = 2;
  } else if (data.step === 2 && el('review-title').textContent === 'Setup review' && !el('review-setup').disabled) {
    change('finance-reference', 'REVIEWED-REF');
    data.editInvalidated = el('review-title').textContent === 'Current setup' && el('variance-section').hidden;
    el('review-form').requestSubmit();
    data.step = 3;
  } else if (data.step === 3 && el('review-title').textContent === 'Setup review' && !el('review-setup').disabled) {
    const rows = el('setup-rows').textContent;
    const financeEnd = [...el('setup-rows').rows].find(row => row.cells[0].textContent === 'Finance end');
    const variances = el('variance-rows').textContent;
    el('payments-details').querySelector('summary').click();
    el('payment-schedules').querySelector('summary')?.click();
    Object.assign(data, {
      title: document.querySelector('h1').textContent,
      driver: el('driver-name').textContent,
      rows: el('setup-rows').querySelectorAll('tr:not(.group-heading)').length,
      payments: el('payment-count').textContent,
      theme: document.documentElement.dataset.theme,
      bodyFits: document.documentElement.scrollWidth <= window.innerWidth,
      applyButtons: [...document.querySelectorAll('button')].filter(b => b.getClientRects().length && /apply|update contract/i.test(b.textContent)).length,
      proofGate: rows.includes('Awaiting API proof'),
      updatedReference: rows.includes('REVIEWED-REF'),
      anniversary: rows.includes('28 Feb 2029') && rows.includes('20 Mar 2028'),
      financeEndCurrent: financeEnd?.cells[1].textContent,
      financeEndProposal: financeEnd?.cells[2].textContent,
      financeEndSource: financeEnd?.cells[3].textContent,
      financeEndGate: el('review-blockers').textContent.includes('Finance End is unavailable'),
      variance: variances.includes('+$0.13') && variances.includes('-$0.64'),
      schedules: !!el('payment-schedules').querySelector('details[open] .schedule-table tr'),
      handoff: el('manual-title').textContent.includes('Lease Overridden'),
      nativeBridge: !!window.chrome?.webview
    });
    const top = el('review-heading').getBoundingClientRect().top + window.scrollY;
    window.scrollTo(0, top - document.querySelector('.shell-header').offsetHeight - 16);
    data.step = 4;
  } else if (data.step === 5 && !el('reload-contract').disabled) {
    el('reload-contract').click();
    data.step = 6;
  } else if (data.step === 6 && !el('reload-contract').disabled && !el('contract-view').hidden
      && el('review-title').textContent === 'Current setup' && !el('settlement-date').value) {
    data.reloadInvalidated = el('variance-section').hidden && el('finance-reference').value === 'SYNTHETIC-REF';
    data.step = 7;
  }
  return JSON.stringify(data);
})()"""


def main():
    dark, compact = "--dark" in sys.argv, "--compact" in sys.argv
    with tempfile.TemporaryDirectory(prefix="pr-ui-smoke-") as directory:
        store = SettingsStore(directory)
        if dark:
            store.save(theme="dark")
        workspace = ContractWorkspace(store, profile=PROFILE, client_factory=ReviewClient)
        assert workspace.sign_in(asdict(PROFILE), "synthetic-password")["ok"]
        workspace.reader.missing_end = dark
        outcome = {"success": False}

        def on_ready(window):
            from Microsoft.Web.WebView2.Core import CoreWebView2CapturePreviewImageFormat
            from System.IO import File, FileAccess, FileMode
            from System.Windows.Forms import Timer

            timer = Timer()
            timer.Interval = 200
            deadline = monotonic() + 30
            task = capture = stream = None
            captured = False
            control = window.native
            if compact:
                control.Width, control.Height = 620, 740
            screenshot = ROOT / "output" / ("stage3-" + store.theme + ("-compact" if compact else "") + ".png")
            screenshot.parent.mkdir(parents=True, exist_ok=True)

            def tick(_sender, _args):
                nonlocal task, capture, stream, captured
                try:
                    core = control.webview.CoreWebView2
                    if monotonic() >= deadline:
                        outcome["error"] = "Desktop workflow did not finish before the smoke-test deadline."
                        outcome["last_step"] = outcome.get("step")
                        timer.Stop()
                        window.native.Close()
                        return
                    if capture is not None:
                        if capture.IsCompleted:
                            capture.GetAwaiter().GetResult()
                            stream.Close()
                            stream = capture = None
                            captured = True
                            outcome["screenshot"] = str(screenshot)
                            task = core.ExecuteScriptAsync("window.prSmoke.step = 5; null")
                        return
                    if task is not None and task.IsCompleted:
                        raw = json.loads(str(task.Result))
                        data = json.loads(raw) if isinstance(raw, str) else raw
                        task = None
                        if data:
                            outcome.update(data)
                            if not captured and data.get("step") == 4:
                                stream = File.Open(str(screenshot), FileMode.Create, FileAccess.Write)
                                capture = core.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png, stream)
                                return
                            if data.get("step") == 7:
                                passed = ("editable", "editInvalidated", "bodyFits", "proofGate", "updatedReference", "anniversary",
                                          "variance", "schedules", "handoff", "nativeBridge", "reloadInvalidated")
                                outcome["success"] = (all(data.get(key) is True for key in passed) and data.get("applyButtons") == 0
                                    and data.get("title") == "Contract setup" and data.get("driver") == "Example Driver"
                                    and data.get("rows", 0) >= 30 and data.get("theme") == store.theme
                                    and data.get("financeEndGate") == dark and data.get("financeEndSource") == "Populated by Catch-e"
                                    and data.get("financeEndCurrent") == ("Not set" if dark else "20 Jul 2028")
                                    and data.get("financeEndProposal") == ("Awaiting API proof" if dark else "")
                                    and data.get("payments") == "2 active · 0 inactive")
                                timer.Stop()
                                window.native.Close()
                                return
                    if task is None and core is not None and str(core.Source).startswith(APP_PAGE):
                        task = core.ExecuteScriptAsync(SCRIPT)
                except Exception as error:
                    outcome["error_type"] = type(error).__name__
                    if stream is not None:
                        stream.Close()
                    timer.Stop()
                    window.native.Close()

            timer.Tick += tick
            timer.Start()

        code = run_desktop(store, workspace, on_ready=on_ready)
        print(json.dumps(outcome, indent=2))
        return 0 if code == 0 and outcome["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
