"""Post Ripper Windows desktop host."""

import argparse
import ctypes
import json
import os
import re
import sys
from pathlib import Path
from threading import Lock, Thread

from app_settings import SettingsError, SettingsStore, read_profile
from catch_e_client import invalid_number, strict_object
from contract_setup import INPUTS
from payment_setup import PAYMENT_OPERATIONS
from ecm_review import ECM_SCOPES
from contract_workspace import ContractWorkspace


APP_HOST = "post-ripper.example"
APP_ORIGIN = "https://" + APP_HOST
APP_PAGE = APP_ORIGIN + "/index.html"
ROOT = Path(__file__).resolve().parent


def allows_page(uri):
    return uri in (APP_PAGE, APP_PAGE + "#main")


def allows_resource(uri, method):
    return method == "GET" and isinstance(uri, str) and uri.startswith(APP_ORIGIN + "/")


class DesktopBridge:
    def __init__(self, workspace, choose_workbook=None, choose_pdf=None):
        self.workspace = workspace
        self.choose_workbook = choose_workbook
        self.choose_pdf = choose_pdf

    def decode(self, source, message):
        if not allows_page(source) or not isinstance(message, str) or len(message) > 16384:
            return None
        try:
            request = json.loads(message, object_pairs_hook=strict_object, parse_constant=invalid_number)
        except (ValueError, TypeError):
            return None
        if not isinstance(request, dict) or type(request.get("id")) is not int or not 1 <= request["id"] <= 2**53 - 1:
            return None
        operation = request.get("op")
        base = {"id", "op"}
        if operation in ("get_state", "sign_out"):
            return request if set(request) == base else None
        if operation == "set_theme":
            return request if set(request) == base | {"theme"} and request["theme"] in ("light", "dark") else None
        if operation == "load_contract":
            return request if set(request) == base | {"contractId"} and isinstance(request["contractId"], str) and len(request["contractId"]) <= 10 else None
        if operation == "review_payment_variances":
            contract_id, version = request.get("contractId"), request.get("sourceVersion")
            return request if (set(request) == base | {"contractId", "sourceVersion"}
                               and isinstance(contract_id, str) and re.fullmatch(r"[1-9][0-9]{0,9}", contract_id)
                               and type(version) is int and 1 <= version <= 2**53 - 1) else None
        if operation == "save_payroll_pdf":
            year, review_id = request.get("year"), request.get("reviewId")
            return request if (self.choose_pdf and set(request) == base | {"reviewId", "year"}
                               and type(year) is int and 1000 <= year <= 9999
                               and isinstance(review_id, str) and re.fullmatch(r"[0-9a-f]{32}", review_id)) else None
        if operation in ("apply_setup", "apply_payment", "apply_ecm_update"):
            review_id = request.get("reviewId")
            enabled = self.workspace.core_enabled if operation == "apply_setup" else self.workspace.payments_enabled
            return request if (enabled and set(request) == base | {"reviewId"}
                               and isinstance(review_id, str) and re.fullmatch(r"[0-9a-f]{32}", review_id)) else None
        if operation in ("confirm_lease", "review_payment", "review_ecm", "preview_ecm_update", "review_payroll"):
            contract_id, version, kind = request.get("contractId"), request.get("sourceVersion"), request.get("kind")
            expected = base | {"contractId", "sourceVersion"}
            if operation == "review_payment":
                expected.add("kind")
            if operation == "preview_ecm_update":
                expected.update(("period", "scope", "leaseConfirmed", "payrollConfirmed"))
                if (type(request.get("period")) is not int or not 1 <= request["period"] <= 999
                        or request.get("scope") not in ECM_SCOPES
                        or any(type(request.get(key)) is not bool for key in ("leaseConfirmed", "payrollConfirmed"))):
                    return None
            return request if ((operation in ("review_ecm", "review_payroll") or self.workspace.payments_enabled)
                               and set(request) == expected
                               and isinstance(contract_id, str) and re.fullmatch(r"[1-9][0-9]{0,9}", contract_id)
                               and type(version) is int and 1 <= version <= 2**53 - 1
                               and (operation != "review_payroll" or self.choose_workbook)
                               and (operation != "review_payment" or isinstance(kind, str) and kind in PAYMENT_OPERATIONS)) else None
        if operation in ("invalidate_review", "review_setup"):
            version = request.get("sourceVersion")
            if type(version) is not int or not 1 <= version <= 2**53 - 1:
                return None
            expected = base | {"sourceVersion"}
            if operation == "invalidate_review":
                return request if set(request) == expected else None
            contract_id, inputs = request.get("contractId"), request.get("inputs")
            if (set(request) != expected | {"contractId", "inputs"} or not isinstance(contract_id, str)
                    or not 1 <= len(contract_id) <= 10 or not isinstance(inputs, dict) or set(inputs) != set(INPUTS)
                    or any(not isinstance(value, str) or len(value) > 64 for value in inputs.values())):
                return None
            return request
        if operation in ("sign_in", "sign_in_saved"):
            expected = base | {"profile"} | ({"password"} if operation == "sign_in" else set())
            if set(request) != expected or not isinstance(request["profile"], dict):
                return None
            if operation == "sign_in" and (not isinstance(request["password"], str) or not 0 < len(request["password"]) <= 64):
                return None
            return request
        return None

    def respond(self, request):
        operation = request["op"]
        reply = {"id": request["id"]}
        if operation == "sign_in":
            password = request.pop("password")
            try:
                reply.update(self.workspace.sign_in(request["profile"], password))
            finally:
                password = None
        elif operation == "sign_in_saved":
            reply.update(self.workspace.sign_in(request["profile"], use_saved=True))
        elif operation == "sign_out":
            reply.update(self.workspace.sign_out())
        elif operation == "load_contract":
            reply.update(self.workspace.load_contract(request["contractId"]))
        elif operation == "invalidate_review":
            reply.update(self.workspace.invalidate_review(request["sourceVersion"]))
        elif operation == "review_setup":
            reply.update(self.workspace.review_setup(request["contractId"], request["sourceVersion"], request["inputs"]))
        elif operation == "apply_setup":
            reply.update(self.workspace.apply_setup(request["reviewId"]))
        elif operation == "confirm_lease":
            reply.update(self.workspace.confirm_lease(request["contractId"], request["sourceVersion"]))
        elif operation == "review_payment":
            reply.update(self.workspace.review_payment(request["contractId"], request["sourceVersion"], request["kind"]))
        elif operation == "review_ecm":
            reply.update(self.workspace.review_ecm(request["contractId"], request["sourceVersion"]))
        elif operation == "review_payment_variances":
            reply.update(self.workspace.review_payment_variances(request["contractId"], request["sourceVersion"]))
        elif operation == "review_payroll":
            reply.update(self.workspace.review_payroll(request["contractId"], request["sourceVersion"], self.choose_workbook))
        elif operation == "save_payroll_pdf":
            reply.update(self.workspace.save_payroll_pdf(request["reviewId"], request["year"], self.choose_pdf))
        elif operation == "preview_ecm_update":
            reply.update(self.workspace.preview_ecm_update(request["contractId"], request["sourceVersion"], request["period"],
                                                          request["scope"], request["leaseConfirmed"], request["payrollConfirmed"]))
        elif operation == "apply_ecm_update":
            reply.update(self.workspace.apply_ecm_update(request["reviewId"]))
        elif operation == "apply_payment":
            reply.update(self.workspace.apply_payment(request["reviewId"]))
        elif operation == "set_theme":
            try:
                self.workspace.store.save(theme=request["theme"])
                reply["ok"] = True
            except SettingsError as error:
                reply.update(ok=False, error=str(error))
        elif operation != "get_state":
            raise ValueError("Unsupported desktop operation")
        reply["state"] = self.workspace.snapshot()
        return reply


def configure_content(control, assets, bridge, fail):
    from Microsoft.Web.WebView2.Core import CoreWebView2HostResourceAccessKind, CoreWebView2WebResourceContext
    from System import Action

    operation_lock = Lock()

    def guard_navigation(_sender, args):
        args.Cancel = not allows_page(str(args.Uri))

    def guard_resource(sender, args):
        if not allows_resource(str(args.Request.Uri), str(args.Request.Method)):
            args.Response = sender.Environment.CreateWebResourceResponse(None, 403, "Forbidden", "")

    def block_popup(_sender, args):
        args.Handled = True

    def block_download(_sender, args):
        args.Cancel = True

    def receive_message(sender, args):
        request = bridge.decode(str(args.Source), str(args.WebMessageAsJson))
        if request is None:
            return

        def deliver(reply):
            if not control.IsDisposed and allows_page(str(sender.Source)):
                sender.PostWebMessageAsJson(json.dumps(reply, allow_nan=False))

        if request["op"] in ("get_state", "invalidate_review"):
            deliver(bridge.respond(request))
            return
        if not operation_lock.acquire(blocking=False):
            deliver({"id": request["id"], "ok": False, "error": "Wait for the current request to finish.", "state": bridge.workspace.snapshot()})
            return

        def work():
            try:
                try:
                    reply = bridge.respond(request)
                except Exception:
                    reply = {"id": request["id"], "ok": False, "error": "The request could not be completed. Reload the view or sign in again.", "state": bridge.workspace.snapshot()}
                if not control.IsDisposed:
                    control.BeginInvoke(Action(lambda: deliver(reply)))
            except Exception:
                # A read may finish after the user closes the window. Do not log payloads.
                pass
            finally:
                operation_lock.release()

        Thread(target=work, daemon=True).start()

    def initialized(sender, args):
        if not args.IsSuccess:
            fail("WebView2 could not start. Check the Microsoft Edge WebView2 Runtime.")
            return
        try:
            core = sender.CoreWebView2
            core.SetVirtualHostNameToFolderMapping(APP_HOST, str(assets), CoreWebView2HostResourceAccessKind.Deny)
            core.NavigationStarting += guard_navigation
            core.AddWebResourceRequestedFilter("*", CoreWebView2WebResourceContext.All)
            core.WebResourceRequested += guard_resource
            core.NewWindowRequested -= control.browser.on_new_window_request
            core.NewWindowRequested += block_popup
            core.DownloadStarting += block_download
            sender.WebMessageReceived -= control.browser.on_script_notify
            sender.NavigationCompleted -= control.browser.on_navigation_completed
            core.WebMessageReceived += receive_message
            core.Settings.AreDefaultScriptDialogsEnabled = False
            sender.AllowExternalDrop = False
            core.Navigate(APP_PAGE)
        except Exception:
            fail("Post Ripper could not load its bundled interface.")

    control.webview.CoreWebView2InitializationCompleted += initialized


def startup_error(message):
    if os.name == "nt":
        ctypes.windll.user32.MessageBoxW(None, message, "Post Ripper", 0x10)
    else:
        print(message, file=sys.stderr)


def run_desktop(store, workspace, *, on_ready=None):
    if os.name != "nt":
        startup_error("Post Ripper requires Windows and Microsoft Edge WebView2.")
        return 1
    assets = ROOT / "frontend"
    if not all((assets / name).is_file() for name in ("index.html", "styles.css", "app.js")):
        startup_error("The Post Ripper interface files are missing. Use the complete application folder.")
        return 1
    try:
        import webview
        from webview.platforms import winforms
    except ImportError:
        startup_error("Desktop components are missing. Use the packaged Post Ripper application or install requirements-desktop.txt.")
        return 1
    if not winforms.is_chromium:
        startup_error("Post Ripper requires the Microsoft Edge WebView2 Runtime.")
        return 1
    webview.settings.update(ALLOW_DOWNLOADS=False, ALLOW_FILE_URLS=False, OPEN_EXTERNAL_LINKS_IN_BROWSER=False)
    window = webview.create_window("Post Ripper", width=1180, height=850, min_size=(540, 500),
                                   background_color="#17171e" if store.theme == "dark" else "#f4f5f8")
    failed = False

    def fail(message):
        nonlocal failed
        failed = True
        startup_error(message)
        window.native.Close()

    def choose_workbook():
        selected = window.create_file_dialog(webview.FileDialog.OPEN, file_types=("Excel workbook (*.xlsx)",))
        return Path(selected[0]) if selected else None

    def choose_pdf(filename):
        selected = window.create_file_dialog(webview.FileDialog.SAVE, save_filename=filename,
                                             file_types=("PDF document (*.pdf)",))
        return Path(selected[0]) if selected else None

    def prepare():
        configure_content(window.native, assets, DesktopBridge(workspace, choose_workbook, choose_pdf), fail)
        if on_ready:
            on_ready(window)

    window.events.before_show += prepare
    window.events.closing += workspace.close
    webview.start(gui="edgechromium", debug=False, private_mode=True)
    return int(failed)


def main(*, core_enabled=False, payments_enabled=False):
    from catch_e_metrics import configure_api_metrics
    parser = argparse.ArgumentParser(description="Post Ripper contract setup.")
    parser.add_argument("--profile", type=Path, help="Optional non-secret connection profile.")
    parser.add_argument("--api-metrics", type=Path, help="Append API workflow metrics to a JSON Lines file.")
    arguments = parser.parse_args()
    try:
        if arguments.api_metrics:
            configure_api_metrics(arguments.api_metrics)
        store = SettingsStore()
        profile = read_profile(arguments.profile) if arguments.profile else None
    except (SettingsError, OSError) as error:
        startup_error(str(error))
        return 1
    return run_desktop(store, ContractWorkspace(store, profile=profile, core_enabled=core_enabled,
                                                payments_enabled=payments_enabled))


if __name__ == "__main__":
    raise SystemExit(main())
