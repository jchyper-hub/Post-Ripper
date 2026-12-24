"""Signed-in contract entry session."""
from settlement import Settlement
import payroll_advice
from settlement_activity import Activity
from ecm_calculator import compare_contract
from termination import terminate
from cancellation import cancel_quotes
from diagnostics import report
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
import os

import run_log

from app_settings import Profile, SettingsError, SettingsStore
from catch_e_client import APIError, CatchEClient, identifier
from credentials import CredentialError, load_saved_login


def preferences():
    store = SettingsStore(Path(os.environ["LOCALAPPDATA"]) / "Post Ripper 1.2")
    if not store.path.exists():
        store.profile = SettingsStore().profile
    return store


def capture(inputs):
    keys = {"contractId", "settlement", "firstBilling", "financeRef"}
    if (not isinstance(inputs, dict) or set(inputs) - {"registration"} != keys
            or not all(isinstance(inputs[k], str) and inputs[k].strip() for k in keys)
            or not isinstance(inputs.get("registration", ""), str)):
        raise ValueError("Enter all four required details.")
    values = inputs.copy()
    values["registration"] = inputs.get("registration", "").strip() or "TBA"
    values["contractId"] = identifier(values["contractId"].strip())
    for key in ("settlement", "firstBilling"):
        try:
            values[key] = datetime.strptime(values[key], "%d/%m/%Y").date().isoformat()
        except ValueError:
            raise ValueError("Enter dates as DD/MM/YYYY.") from None
    return values


class Workspace:
    def __init__(self, store, factory=CatchEClient, saved_login=load_saved_login):
        self.store = store
        self.activity = Activity()
        self.choose_payroll = None
        self.choose_folder = None
        self.advice = None
        self.factory = factory
        self.saved_login = saved_login
        self.client = None
        self.inputs = None
        self.job = None
        self.testing_file = self.store.directory / "testing.enabled"
        try:
            self.testing = self.testing_file.is_file()
        except OSError:
            self.testing = False
            self.store.notice = "Testing Mode preference unavailable. Recording is off."
        self.recording = None

    def close(self):
        if self.client:
            self.client.close()
        self.advice = None
        self.activity = Activity()
        self.client = self.inputs = self.job = None

    def snapshot(self):
        remaining = 0
        if self.client:
            remaining = self.client.expires_at - self.client.clock() if self.client.verified else 0
            if remaining <= 0:
                self.close()
        profile = self.client.profile if self.client else self.store.profile
        return {"summary": self.activity.snapshot() if self.job else {}, "testing": self.testing, "payrollFolder": self.store.payroll_folder,
                "runReference": self.recording.reference if self.recording else None,
                "runWarning": self.recording.warning if self.recording else None,
                "phase": self.job.phase if self.job else "start",
                "ecm": self.job.ecm if self.job and self.job.phase == "done" else None,
                "leaseReason": self.job.lease_reason if self.job else "",
                "pendingEcm": bool(self.job and self.job.receipts.get("ecm")),
                "pendingVariance": bool(self.job and self.job.receipts.get("variance")),
                "skipped": self.job.skipped if self.job else [],
                "inputs": self.inputs if self.job and self.job.phase != "start" else None,
                "connected": bool(self.client), "profile": asdict(profile) if profile else None,
                "theme": self.store.theme, "accent": self.store.accent,
                "expiresIn": max(0, remaining), "notice": self.store.notice}

    def open_advice(self, index, kind):
        if (not self.client or not self.advice or type(index) is not int
                or not 0 <= index < len(self.advice["rates"]) or kind not in ("xlsx", "pdf", "folder")):
            raise APIError("Select a document from the latest export.")
        self.client.check_session()
        path = Path(self.advice["folder"])
        if kind != "folder":
            path /= self.advice["rates"][index]["stem"] + "." + kind
        try:
            if path.is_symlink() or not (path.is_dir() if kind == "folder" else path.is_file()):
                raise OSError
            os.startfile(path)
        except OSError:
            raise APIError("Could not open the saved document or folder. Check the output location.") from None

    def connect(self, request):
        if self.client:
            raise APIError("Sign out before changing the connection.")
        profile = Profile.parse(request["profile"])
        if request["op"] == "sign_in_saved":
            saved = self.saved_login()
            if saved["clientId"] != profile.client_id or saved["catchUsername"] != profile.username:
                raise CredentialError("Saved login does not match the Client ID and username. Enter the API password.")
            password = saved["catchPassword"]
        else:
            password = request["password"]
        client = self.factory(profile)
        client.authenticate(password)
        self.client = client
        self.store.save(profile=profile)

    def handle(self, request, progress=lambda message: None, prompt=None):
        op = request["op"]
        if op in ("reset", "sign_out"):
            self.activity = Activity()
        if op == "start" and (self.job is None or self.job.phase == "start"):
            self.activity = Activity()
            self.recording = run_log.Run(self.store.directory, self.client.profile.environment if self.client else None) if self.testing else None
        if op in ("start", "reset", "sign_out"):
            self.advice = None
        if op in ("reset", "sign_out"):
            self.recording = None
        if op not in ("start", "continue") or not self.recording:
            return self._handle(request, progress, prompt)
        token = run_log.activate(self.recording)
        try:
            run_log.observe("begin", op)
            reply = self._handle(request, progress, prompt)
            run_log.observe("finish", reply["state"]["phase"] if reply["ok"] else "failed")
            reply["state"]["runWarning"] = self.recording.warning
            return reply
        finally:
            run_log.deactivate(token)

    def _handle(self, request, progress, prompt):
        op = request["op"]
        error = reference = stage = None

        recording = self.recording if op in ("start", "continue") else None
        prompted_error = None

        def record_failure(stage, environment, job, exc):
            if recording is not None:
                run_log.observe("issue", stage, job, exc)
                return None
            return report(self.store.directory, op, stage, environment, job, exc)

        def acknowledge(job, exc, after):
            nonlocal prompted_error
            reference = record_failure(job.stage, self.client.profile.environment, job, exc)
            message = str(exc) if isinstance(exc, APIError) else "A required Catch-e value is missing or unusable."
            if not reference and recording is None:
                message += " Local error report could not be saved."
            item = {"stage": job.stage, "reference": reference}
            accepted = False
            run_log.observe("popup")
            try:
                accepted = prompt({**item, "message": message, "after": after})
            finally:
                run_log.observe("resume", accepted)
            if not accepted:
                prompted_error = (exc, reference)
                return None
            return item

        try:
            if op in ("payroll_folder", "payroll_default"):
                folder = self.choose_folder() if op == "payroll_folder" else ""
                if folder or op == "payroll_default":
                    self.store.save(payroll_folder=folder)
                return {"ok": True, "state": self.snapshot()}
            if op == "payroll_open":
                self.open_advice(request["index"], request["kind"])
                return {"ok": True, "state": self.snapshot()}
            if op == "payroll":
                if self.job and self.job.phase != "done":
                    raise APIError("Finish or clear the current settlement first.")
                choose = (lambda: request["selected"]) if "selected" in request else self.choose_payroll
                advice = payroll_advice.prepare(self.client, choose, progress, self.job, self.store.payroll_folder)
                if advice:
                    self.advice = advice
                return {"ok": True, "advice": advice, "state": self.snapshot()}
            if op == "calculate_ecm":
                plan = compare_contract(self.client, request["contractId"], progress)
                return {"ok": True, "comparison": plan, "state": self.snapshot()}
            if op in ("terminate", "cancel_quotes"):
                if self.job and (self.job.phase == "lease" or self.job.receipts.get("lease_gst")
                                 or self.job.receipts.get("variance")):
                    raise APIError("Finish or clear the current settlement first.")
                operation = terminate if op == "terminate" else cancel_quotes
                message, finished = operation(self.client, request, prompt, progress)
                return {"ok": True, "finished": finished, "message": message, "state": self.snapshot()}
            if op in ("sign_in", "sign_in_saved"):
                self.connect(request)
            elif op == "sign_out":
                self.close()
            elif op == "testing":
                if type(request["enabled"]) is not bool:
                    raise SettingsError("Invalid testing preference.")
                try:
                    if request["enabled"]:
                        self.store.directory.mkdir(parents=True, exist_ok=True)
                        self.testing_file.touch()
                    else:
                        self.testing_file.unlink(missing_ok=True)
                except OSError:
                    raise SettingsError("Could not save Testing Mode. Check local storage.") from None
                self.testing = request["enabled"]
            elif op == "appearance":
                self.store.save(theme=request["theme"], accent=request["accent"])
            elif op == "reset":
                self.job = self.inputs = None
            elif op in ("start", "continue"):
                if not self.client:
                    raise APIError("Sign in to Catch-e first.")
                self.client.check_session()
                if op == "start":
                    if self.job and self.job.phase != "start":
                        raise APIError("Finish or clear the current contract first.")
                    values = capture(request["inputs"])
                    self.job = Settlement(self.client, values, self.store.directory)
                    self.inputs = dict(request["inputs"], registration=values["registration"])
                if not self.job:
                    raise APIError("Enter the original details and press Start to resume.")
                try:
                    with self.activity.track(progress):
                        self.job.run(op, progress, acknowledge if prompt else None, confirm=prompt)
                finally:
                    self.inputs["financeRef"] = self.job.inputs["financeRef"]
            elif op != "get_state":
                raise APIError("Unknown action.")
        except Exception as exc:
            job = self.job if op in ("start", "continue") else None
            stage = job.stage if job else {"sign_in": "Sign in", "sign_in_saved": "Saved login",
                                          "start": "Settlement details"}.get(op, op)
            environment = self.client.profile.environment if self.client else None
            if not environment and isinstance(request.get("profile"), dict):
                selected = request["profile"].get("environment")
                if selected in ("live", "support"):
                    environment = selected
            # A dismissed prompt propagates the same exception to this handler.
            if prompted_error and prompted_error[0] is exc:
                reference = prompted_error[1]
                prompted_error = None
            else:
                reference = record_failure(stage, environment, job, exc)
            if isinstance(exc, (APIError, CredentialError, SettingsError, ValueError)):
                error = str(exc)
            else:
                error = "Post Ripper could not complete this step. Check the last saved change in Catch-e."
            if job:
                error = stage + " - " + error
            if not reference and recording is None:
                error += " Local error report could not be saved."
        return {"ok": error is None, "error": error, "reference": reference, "stage": stage,
                "state": self.snapshot()}

