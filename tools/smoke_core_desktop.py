"""Exercise Stage 4 Apply through the native WebView2 bridge."""

import argparse
from contextlib import ExitStack
from dataclasses import asdict
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from app import APP_PAGE, run_desktop
from app_settings import SettingsStore, read_profile
from contract_workspace import ContractWorkspace
from core_setup import fingerprint
from test_stage4_core_proof import PILOT_PROFILE, PilotSampleClient
from test_stage3 import DRAFT


SCRIPT = r"""(() => {
  const el = id => document.getElementById(id);
  const test = window.prCoreSmoke ??= {step: 0};
  const form = el('review-form');
  if (!form) return JSON.stringify(test);
  if (test.step === 0 && !el('contract-view').hidden && !el('review-setup').disabled) {
    Object.entries(window.prInputs).forEach(([id, value]) => {
      el(id).value = value;
      el(id).dispatchEvent(new Event('input', {bubbles: true}));
    });
    form.requestSubmit();
    test.step = 1;
  } else if (test.step === 1 && !el('core-apply').hidden && !el('core-apply').disabled) {
    test.step = 2;
  } else if (test.step === 3) {
    el('core-apply').click();
    test.dialog = el('core-approval').open;
    test.groupedApproval = Array.from(el('core-approval-changes').querySelectorAll('h3'), h => h.textContent).join('|') ===
      'Order|Billing|Lease · manual step|Vehicle|Finance';
    test.compactReview = !el('setup-breakdown').open;
    test.step = 4;
  } else if (test.step === 4 && test.dialog) {
    el('core-confirm').click();
    test.progressShown = !el('setup-progress').hidden && el('setup-progress').dataset.busy === 'true';
    test.step = 5;
  } else if (test.step === 5 && !el('core-result').hidden) {
    const title = el('core-result-title').textContent;
    if (window.prCorrectBilling && title.includes('Billing needs review') && !el('review-setup').disabled) {
      const billing = el('billing-coverage-dates').textContent;
      test.correctionPause = el('core-lease-step').hidden && billing.includes('4 saved · 5 needed') &&
        billing.includes('Final invoice') && billing.includes('Contract End') && billing.includes('Next scheduled invoice');
      form.requestSubmit();
      test.step = 10;
    }
    if (!el('core-lease-step').hidden && !el('confirm-core-lease').disabled) {
      test.leaseStep = el('progress-count').textContent === '2 of 7 steps' &&
        el('core-result-verified').textContent.includes('Initial billing') &&
        !el('core-result-verified').textContent.includes('Vehicle dates');
      el('confirm-core-lease').click();
    }
    if (/Core setup verified|Core setup stopped|Finance End needs verification/.test(title)) {
      if (window.prGuided && title.includes('Core setup verified') && el('review-finance').disabled) return JSON.stringify(test);
      test.verified = title.includes('Core setup verified');
      test.paymentHandoff = !el('review-finance').disabled && el('confirm-payment-lease').hidden;
      test.step = 6;
    }
  } else if (test.step === 10 && !el('core-apply').hidden && !el('core-apply').disabled) {
    el('core-apply').click();
    const changes = el('core-approval-changes').textContent;
    test.correctionDialog = el('core-approval').open && changes.includes('Revised billings5') &&
      changes.includes('Revised final invoice') && changes.includes('Contract End');
    test.step = 11;
  } else if (test.step === 11 && test.correctionDialog) {
    el('core-confirm').click();
    test.step = 5;
  }
  return JSON.stringify(test);
})()"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-contract")
    parser.add_argument("--approved-preview")
    parser.add_argument("--settlement")
    parser.add_argument("--first-billing")
    parser.add_argument("--guided", action="store_true")
    parser.add_argument("--billing-correction", action="store_true")
    args = parser.parse_args()
    if args.billing_correction and not args.guided:
        parser.error("--billing-correction requires the synthetic guided flow.")
    if args.live_contract and (args.guided or not all((args.approved_preview, args.settlement, args.first_billing))):
        parser.error("Supply the approved preview fingerprint and both reviewed dates for a Live run.")

    with ExitStack() as stack:
        if args.live_contract:
            profile = read_profile(ROOT / "connection.local.json")
            if profile.environment != "live":
                parser.error("The approved desktop pilot requires the Live profile.")
            store = SettingsStore()
            workspace = ContractWorkspace(store, profile=profile, core_enabled=True)
            auth = workspace.sign_in(asdict(profile), use_saved=True)
            inputs = {"settlement-date": args.settlement, "billing-date": args.first_billing,
                      "finance-reference": sys.stdin.readline(128).strip()}
        else:
            for name in ("contract_workspace", "contract_setup", "core_setup"):
                stack.enter_context(patch(f"{name}.known_status_account", lambda item: item == PILOT_PROFILE))
            store = SettingsStore(stack.enter_context(TemporaryDirectory(prefix="pr-core-smoke-")))
            workspace = ContractWorkspace(store, profile=PILOT_PROFILE, client_factory=PilotSampleClient, core_enabled=True,
                                          payments_enabled=args.guided)
            auth = workspace.sign_in(asdict(PILOT_PROFILE), "synthetic-password")
            inputs = {"settlement-date": DRAFT["settlementDate"], "billing-date": DRAFT["billingDate"],
                      "finance-reference": DRAFT["financeReference"].strip()}
        stack.callback(workspace.close)
        if not auth["ok"]:
            print(auth["error"])
            return 1
        target = args.live_contract or "123"
        loaded = workspace.load_contract(target)
        if not loaded["ok"]:
            print(loaded["error"])
            return 1
        if args.billing_correction:
            workspace.reader.periodic_count = 4
            stack.enter_context(patch("core_setup.PROVED_BILLING_COUNT", {("fortnightly", 2, "19")}))
        load_contract = stack.enter_context(patch.object(workspace, "load_contract", wraps=workspace.load_contract))

        outcome = {"success": False}
        references = []

        def on_ready(window):
            from System.Windows.Forms import Timer

            timer = Timer()
            timer.Interval = 200
            deadline = monotonic() + (150 if args.live_contract else 30)
            task = None
            armed = False
            script = (f"window.prInputs = {json.dumps(inputs)}; window.prGuided = {json.dumps(args.guided)}; "
                      f"window.prCorrectBilling = {json.dumps(args.billing_correction)};\n" + SCRIPT)

            def finish():
                outcome["result"] = workspace.snapshot()["coreResult"]
                timer.Stop()
                window.native.Close()

            def tick(_sender, _event):
                nonlocal task, armed
                core = window.native.webview.CoreWebView2
                if monotonic() >= deadline:
                    outcome["error"] = "Native pilot did not finish within the test period."
                    finish()
                    return
                if task is not None and task.IsCompleted:
                    try:
                        raw = json.loads(str(task.Result))
                        state = json.loads(raw) if isinstance(raw, str) else raw
                    except (ValueError, RuntimeError):
                        outcome["error"] = "The native smoke could not read the desktop state."
                        finish()
                        return
                    task = None
                    if state and state.get("step") == 2 and not armed:
                        prepared = workspace._core_review
                        if not prepared or (args.live_contract and fingerprint(prepared) != args.approved_preview):
                            outcome["error"] = "The desktop review does not match the approved Live preview."
                            finish()
                            return
                        armed = True
                        task = core.ExecuteScriptAsync("window.prCoreSmoke.step = 3; null")
                        return
                    if state and state.get("step") == 6:
                        outcome["success"] = state.get("verified") is True and state.get("dialog") is True
                        if args.guided:
                            outcome["leaseStep"] = state.get("leaseStep")
                            outcome["progressShown"] = state.get("progressShown")
                            outcome["paymentHandoff"] = state.get("paymentHandoff")
                            outcome["extraContractLoads"] = load_contract.call_count
                            outcome["success"] &= load_contract.call_count == 0 and all(
                                state.get(key) is True for key in ("leaseStep", "progressShown", "paymentHandoff", "groupedApproval", "compactReview"))
                        if args.billing_correction:
                            outcome["correctionPause"] = state.get("correctionPause")
                            outcome["correctionDialog"] = state.get("correctionDialog")
                            outcome["success"] &= (state.get("correctionPause") is True and state.get("correctionDialog") is True and
                                                   workspace.reader.sent == ["status", "billing", "billing_count", "vehicle", "finance"])
                        finish()
                        return
                if task is None and core is not None and str(core.Source) == APP_PAGE:
                    task = core.ExecuteScriptAsync(script)

            timer.Tick += tick
            references.extend((timer, tick))
            timer.Start()

        code = run_desktop(store, workspace, on_ready=on_ready)
        print(json.dumps(outcome, indent=2))
        return 0 if code == 0 and outcome["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
