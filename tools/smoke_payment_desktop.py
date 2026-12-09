"""Exercise payment review, approval and complete read-back in native WebView2."""

from contextlib import ExitStack
from dataclasses import asdict
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from app import APP_PAGE, run_desktop
from app_settings import SettingsStore
from contract_workspace import ContractWorkspace
from test_ecm_review import EcmReviewDate, EcmSample
from test_stage5_payments import PROFILE, PAYMENT_CONFIG_SAMPLE


SCRIPT = r"""(() => {
  const el = id => document.getElementById(id);
  const test = window.prPayments ??= {step: 0};
  if (el('contract-view').hidden || el('contract-id').disabled) return JSON.stringify(test);
  const review = type => el(type === 'finance' ? 'review-finance' : 'review-fee').click();
  const title = el('payment-review-title').textContent;
  const status = el('payment-review-status').textContent;
  if (test.step === 0) {
    test.manual = el('review-finance').disabled && el('review-fee').disabled;
    test.insurance = !el('insurance-follow-up').hidden && el('insurance-title').textContent === 'Provider-arranged insurance';
    el('confirm-payment-lease').click();
    test.step = 10;
  } else if (test.step === 10 && !el('review-finance').disabled) {
    test.ordered = el('review-fee').disabled && el('review-insurance').disabled;
    review('finance');
    test.progress = !el('setup-progress').hidden && el('setup-progress').dataset.busy === 'true';
    test.step = 1;
  } else if (test.step === 1 && title === 'Finance' && !el('payment-apply').hidden) {
    el('payment-apply').click();
    test.financeDialog = el('payment-approval').open;
    test.financeSummary = el('payment-approval-count').textContent.includes('47 payments · 1 deferred') &&
      el('payment-approval-first').textContent === '20 Jan 2027' &&
      el('payment-approval-frequency').textContent === 'Monthly · day 20' &&
      el('payment-approval-amounts').textContent.includes('Regular payments$200.10$20.01');
    test.approvalCopy = el('payment-approval-target').textContent.includes('Contract 123') &&
      el('payment-approval-account').textContent.includes('synthetic-payments') &&
      !el('payment-approval').querySelector('pre,details') &&
      el('payment-apply').textContent === 'Continue to approval';
    test.dialogFits = el('payment-approval').scrollWidth <= el('payment-approval').clientWidth &&
      el('payment-approval').scrollHeight <= el('payment-approval').clientHeight + 1;
    test.step = 9;
  } else if (test.step === 9 && (!window.prCapture || window.prCaptured)) {
    el('payment-cancel').click();
    test.step = 2;
  } else if (test.step === 2 && !el('payment-approval').open) {
    el('payment-apply').click();
    el('payment-confirm').click();
    test.step = 3;
  } else if (test.step === 3 && status === 'Created and verified') {
    const view = el('payment-review-values');
    test.financeVerified = view.textContent.includes('Net variance +$1.00') &&
      view.querySelectorAll('tbody tr').length === 47;
    test.feeNext = el('review-finance').hidden && !el('review-fee').hidden && !el('review-fee').disabled;
    review('management-fee');
    test.step = 4;
  } else if (test.step === 4 && title === 'Management Fee' && !el('payment-apply').hidden) {
    el('payment-apply').click();
    test.feeDialog = el('payment-approval').open;
    test.feeSummary = el('payment-approval-payee').textContent === 'INTERNAL · 800003' &&
      el('payment-approval-amounts').rows.length === 1 && el('payment-approval-first').textContent === '01 Jan 2027' &&
      el('payment-approval-amounts').textContent.includes('Each payment$30.00$3.00');
    el('payment-confirm').click();
    test.step = 5;
  } else if (test.step === 5 && title === 'Management Fee' && status === 'Created and verified') {
    const view = el('payment-review-values');
    test.feeVerified = view.textContent.includes('Net variance -$1.00') &&
      view.querySelectorAll('tbody tr').length === 48;
    test.insuranceNext = el('progress-count').textContent === '7 of 8 steps' &&
      el('manual-title').textContent === 'Next · Comprehensive Insurance' && !el('review-insurance').disabled;
    el('review-insurance').click();
    test.step = 11;
  } else if (test.step === 11 && title === 'Comprehensive Insurance' && !el('payment-apply').hidden) {
    el('payment-apply').click();
    test.insuranceDialog = el('payment-approval').open && el('payment-approval-payee').textContent === 'Insurance provider · 800272' &&
      el('payment-approval-first').textContent === '05 Dec 2026' && el('payment-approval-final').textContent === '01 Nov 2030' &&
      el('payment-approval-amounts').textContent.includes('Total each payment$321.00$30.30');
    el('payment-confirm').click();
    test.step = 12;
  } else if (test.step === 12 && title === 'Comprehensive Insurance' && status === 'Created and verified') {
    const view = el('payment-review-values');
    test.insuranceVerified = view.textContent.includes('Net variance +$0.37') &&
      view.textContent.includes('Stamp duty') && view.querySelectorAll('tbody tr').length === 192;
    test.complete = el('progress-count').textContent === '8 of 8 steps' && el('manual-title').textContent === 'Payment schedules verified';
    el('review-ecm').click();
    test.step = 13;
  } else if (test.step === 13 && !el('review-ecm').disabled) {
    const view = el('ecm-review-values');
    test.ecmReview = view.textContent.includes('$3,846.58') && view.textContent.includes('01 Apr 2027') &&
      view.textContent.includes('$12,000.00') && view.textContent.includes('Budget YTD') &&
      view.querySelectorAll('details tbody tr').length === 104 && !view.querySelector('button');
    test.fbtCrossCheck = view.querySelector('caption').textContent === 'Catch-e FBT cross-check' &&
      view.querySelector('tbody tr').cells[3].textContent === 'Budget shortfall';
    test.ecmFits = document.documentElement.scrollWidth <= window.innerWidth;
    const change = id => el(id).dispatchEvent(new Event('change', {bubbles:true}));
    el('ecm-period').value = '9';
    el('ecm-scope').value = 'future';
    el('ecm-lease-confirmed').checked = el('ecm-payroll-confirmed').checked = true;
    change('ecm-scope');
    test.ecmSelector = el('ecm-period').selectedOptions[0].textContent === '9 · 01 Apr 2027*' &&
      el('ecm-period-help').textContent.includes('96 proposed changes');
    el('ecm-update-form').requestSubmit();
    test.step = 14;
  } else if (test.step === 14 && el('ecm-approval').open) {
    const rows = el('ecm-approval-values').querySelectorAll('tbody tr');
    test.ecmVary = rows.length === 96 && rows[0].cells[0].textContent === '9 · 1' &&
      rows[0].cells[2].textContent === '2028' && rows[rows.length - 1].cells[2].textContent === '2031' &&
      rows[0].cells[3].textContent !== rows[rows.length - 1].cells[3].textContent;
    el('ecm-cancel').click();
    test.step = 15;
  } else if (test.step === 15 && !el('ecm-approval').open && !el('ecm-scope').disabled) {
    el('ecm-scope').value = 'period';
    el('ecm-scope').dispatchEvent(new Event('change', {bubbles:true}));
    el('ecm-update-form').requestSubmit();
    test.step = 16;
  } else if (test.step === 16 && el('ecm-approval').open) {
    const values = el('ecm-approval-values');
    test.ecmEdit = values.querySelectorAll('tbody tr').length === 1 && values.textContent.includes('"billing_period": 9');
    el('ecm-confirm').click();
    test.step = 17;
  } else if (test.step === 17 && !el('review-ecm').disabled) {
    test.ecmApplied = el('ecm-notice').textContent.includes('Verified Employee Contribution and ECM Clearing for 1 billing period');
    test.fbtAfterUpdate = el('ecm-notice').textContent.includes('post-tax shortfall for FBT year ending 2028');
    el('load-form').requestSubmit();
    test.step = 6;
  } else if (test.step === 6 && !el('review-finance').disabled) {
    review('finance');
    test.step = 7;
  } else if (test.step === 7 && title === 'Finance' && status === 'Arrangement verified') {
    test.reloadVerified = el('payment-apply').hidden && el('payment-review-values').querySelectorAll('tbody tr').length === 47;
    test.ecmInvalidated = !el('ecm-review-values').textContent && el('review-ecm').textContent === 'Review ECM and FBT';
    test.step = 8;
  }
  return JSON.stringify(test);
})()"""


def main():
    dark, compact, screenshot = (flag in sys.argv for flag in ("--dark", "--compact", "--capture"))
    with ExitStack() as stack:
        stack.enter_context(patch("ecm_review.date", EcmReviewDate))
        stack.enter_context(patch("payment_setup.known_status_account", lambda profile: profile == PROFILE))
        stack.enter_context(patch("contract_workspace.known_status_account", lambda profile: profile == PROFILE))
        stack.enter_context(patch("ecm_budget_update.known_status_account", lambda profile: profile == PROFILE))
        stack.enter_context(patch("payment_setup.PAYMENT_CREATION_CONFIGURATIONS", PAYMENT_CONFIG_SAMPLE))
        directory = stack.enter_context(TemporaryDirectory(prefix="pr-payments-smoke-"))
        store = SettingsStore(directory)
        if dark:
            store.save(theme="dark")
        workspace = ContractWorkspace(store, profile=PROFILE, client_factory=EcmSample, core_enabled=True,
                                      payments_enabled=True)
        stack.callback(workspace.close)
        assert workspace.sign_in(asdict(PROFILE), "fixture-password")["ok"]
        workspace.reader.add_provider_sources()
        assert workspace.load_contract("123")["ok"]
        outcome, callbacks = {}, []

        def on_ready(window):
            from System.Drawing import Size
            from System.Windows.Forms import Timer

            timer = Timer()
            timer.Interval = 180
            deadline = monotonic() + 45
            task = None
            capture = stream = None
            captured = False
            if compact:
                window.native.Size = Size(650, 590)

            def finish():
                outcome["posts"] = len(workspace.reader.posts)
                outcome["ecmUpdates"] = workspace.reader.ecm_updates
                timer.Stop()
                window.native.Close()

            def tick(_sender, _event):
                nonlocal task, capture, stream, captured
                core = window.native.webview.CoreWebView2
                if monotonic() >= deadline:
                    outcome["error"] = "Native smoke timed out."
                    finish()
                    return
                if capture is not None:
                    if capture.IsCompleted:
                        capture.GetAwaiter().GetResult()
                        stream.Close()
                        stream = capture = None
                        captured = True
                    else:
                        return
                if task is not None and task.IsCompleted:
                    try:
                        status = json.loads(str(task.Result))
                        status = json.loads(status) if isinstance(status, str) else status
                    except (ValueError, RuntimeError):
                        status = None
                    task = None
                    if status:
                        outcome.update(status)
                    if screenshot and not captured and status and status.get("step") == 9:
                        from Microsoft.Web.WebView2.Core import CoreWebView2CapturePreviewImageFormat
                        from System.IO import File, FileMode
                        preview = ROOT / "output" / ("stage5-payment-approval-" + store.theme + ".png")
                        stream = File.Open(str(preview), FileMode.Create)
                        capture = core.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png, stream)
                        outcome["screenshot"] = str(preview)
                        return
                    if status and status.get("step") == 8:
                        finish()
                        return
                if task is None and core is not None and str(core.Source) == APP_PAGE:
                    settings = f"window.prCapture = {json.dumps(screenshot)}; window.prCaptured = {json.dumps(captured)};\n"
                    task = core.ExecuteScriptAsync(settings + SCRIPT)

            timer.Tick += tick
            callbacks.extend((timer, tick))
            timer.Start()

        code = run_desktop(store, workspace, on_ready=on_ready)
        print(json.dumps(outcome, indent=2))
        expected = ("manual", "insurance", "ordered", "progress", "financeDialog", "financeSummary", "approvalCopy", "dialogFits",
                    "financeVerified", "feeNext", "feeDialog", "feeSummary", "feeVerified", "insuranceNext",
                    "insuranceDialog", "insuranceVerified", "complete", "reloadVerified", "ecmReview", "ecmFits", "ecmInvalidated",
                    "ecmSelector", "ecmVary", "ecmEdit", "ecmApplied", "fbtCrossCheck", "fbtAfterUpdate")
        return 0 if code == 0 and outcome.get("posts") == 3 and outcome.get("ecmUpdates") == [9] and all(outcome.get(key) is True for key in expected) else 1


if __name__ == "__main__":
    raise SystemExit(main())
