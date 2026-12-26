"""Post Ripper Windows desktop host."""

import ctypes
import json
import os
import sys
from pathlib import Path
from threading import Event, Lock, Thread
from uuid import uuid4

from catch_e_client import invalid_number, strict_object
from fields import valid_reference
from workspace import Workspace, preferences


APP_HOST = "post-ripper.example"
APP_ORIGIN = "https://" + APP_HOST
APP_PAGE = APP_ORIGIN + "/index.html"
ROOT = Path(__file__).resolve().parent


def allows_page(uri):
    return uri in (APP_PAGE, APP_PAGE + "#main")


def allows_resource(uri, method):
    return method == "GET" and isinstance(uri, str) and uri.startswith(APP_ORIGIN + "/")


class DesktopBridge:
    def __init__(self, workspace):
        self.workspace = workspace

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
        if operation == "continue" and set(request) == base | {"deferLease"}:
            return request if request["deferLease"] is True else None
        if operation == "start" and set(request) == base | {"resumeKey", "revision", "retryStage"}:
            return request if all(isinstance(request[k], str) for k in ("resumeKey", "revision", "retryStage")) else None
        if operation in ("acknowledge", "decline", "replace_finance"):
            if operation == "replace_finance":
                value = request.get("financeRef")
                if not isinstance(value, str) or not valid_reference(value.strip()):
                    return None
                base.add("financeRef")
            token = request.get("token")
            return request if set(request) == base | {"token"} and isinstance(token, str) and len(token) == 32 else None
        if operation in ("reconnect", "reports_folder", "skip_payroll", "get_state", "sign_out", "continue", "reset", "payroll", "payroll_drop", "payroll_folder", "payroll_default"):
            return request if set(request) == base else None
        fields = {"options": {"options"}, "payroll_open": {"index", "kind"}, "calculate_ecm": {"contractId"}, "cancel_quotes": {"quoteIds"}, "terminate": {"contractId", "date"}, "testing": {"enabled"}, "sign_in": {"profile", "password"}, "sign_in_saved": {"profile"},
                  "appearance": {"theme", "accent"}, "start": {"inputs"}}
        if isinstance(operation, str) and operation in fields and set(request) == base | fields[operation]:
            return request
        return None

    def respond(self, request, progress=lambda message: None, prompt=None):
        return {"id": request["id"], **self.workspace.handle(request, progress, prompt)}


def configure_content(control, assets, bridge, fail):
    from Microsoft.Web.WebView2.Core import CoreWebView2HostResourceAccessKind, CoreWebView2WebResourceContext
    from System import Action

    from System import Func, String
    from System.Windows.Forms import DialogResult, OpenFileDialog, FolderBrowserDialog
    from Microsoft.Web.WebView2.Core import CoreWebView2File

    def choose_folder():
        def select():
            dialog = FolderBrowserDialog()
            try:
                dialog.Description = "Select the default Payroll Advice output folder"
                dialog.SelectedPath = bridge.workspace.store.payroll_folder
                return dialog.SelectedPath if dialog.ShowDialog(control) == DialogResult.OK else ""
            finally:
                dialog.Dispose()
        return control.Invoke(Func[String](select))

    bridge.workspace.choose_folder = choose_folder

    def choose_payroll():
        def select():
            dialog = OpenFileDialog()
            try:
                dialog.Title = "Select Catch-e Payroll Advice"
                dialog.Filter = "Excel workbook (*.xlsx)|*.xlsx"
                dialog.RestoreDirectory = True
                return dialog.FileName if dialog.ShowDialog(control) == DialogResult.OK else ""
            finally:
                dialog.Dispose()
        return control.Invoke(Func[String](select))

    bridge.workspace.choose_payroll = choose_payroll
    operation_lock = Lock()
    waiting = {}

    def confirm_close(sender, args):
        from System.Windows.Forms import MessageBox, MessageBoxButtons, MessageBoxIcon, MessageBoxDefaultButton
        ws = bridge.workspace
        pending = ws.job and (ws.job.phase == "lease" or ws.payroll_pending)
        if not args.Cancel and (operation_lock.locked() or pending):
            answer = MessageBox.Show(control, "Closing now may leave work unfinished. Check any saved changes "
                                     "in Catch-e before restarting. Close Post Ripper?",
                                     "Work in progress", MessageBoxButtons.YesNo, MessageBoxIcon.Warning,
                                     MessageBoxDefaultButton.Button2)
            args.Cancel = answer != DialogResult.Yes

    control.FormClosing += confirm_close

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

        if request["op"] in ("acknowledge", "decline", "replace_finance"):
            decision = waiting.get((request["id"], request["token"]))
            if decision and not decision["event"].is_set():
                if request["op"] != "decline" and decision["replace"] != (request["op"] == "replace_finance"):
                    return
                decision["accepted"] = request.get("financeRef", request["op"] == "acknowledge")
                decision["event"].set()
            return

        def deliver(reply):
            if not control.IsDisposed and allows_page(str(sender.Source)):
                sender.PostWebMessageAsJson(json.dumps(reply, allow_nan=False))

        if request["op"] == "payroll_drop":
            try:
                files = list(args.AdditionalObjects)
                if len(files) != 1 or not isinstance(files[0], CoreWebView2File) or not files[0].Path:
                    raise ValueError
                request["selected"] = str(files[0].Path)
                request["op"] = "payroll"
            except Exception:
                deliver({"id": request["id"], "ok": False, "error": "Drop one local workbook or use Browse.",
                         "state": bridge.workspace.snapshot()})
                return

        if not operation_lock.acquire(blocking=False):
            deliver({"id": request["id"], "ok": False, "error": "Wait for the current request to finish.", "state": bridge.workspace.snapshot()})
            return

        def progress(message):
            if not control.IsDisposed:
                control.BeginInvoke(Action(lambda: deliver({"id": request["id"], "progress": message})))

        def prompt(failure):
            # Only the matching dialog response can release this worker. The UI thread stays responsive.
            token = uuid4().hex
            key = request["id"], token
            event = Event()
            decision = waiting[key] = {"event": event, "accepted": False, "replace": bool(failure.get("replaceFinance"))}
            try:
                if control.IsDisposed:
                    return False
                control.BeginInvoke(Action(lambda: deliver({"id": request["id"], "failure": failure, "token": token})))
                while not event.wait(1):
                    if control.IsDisposed or not bridge.workspace.client:
                        return False
                    bridge.workspace.client.check_session()
                return not control.IsDisposed and decision["accepted"]
            finally:
                waiting.pop(key, None)

        def work():
            try:
                try:
                    reply = bridge.respond(request, progress, prompt)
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
            sender.AllowExternalDrop = True
            core.Navigate(APP_PAGE)
        except Exception:
            fail("Post Ripper could not load its bundled interface.")

    control.webview.CoreWebView2InitializationCompleted += initialized


def startup_error(message):
    if os.name == "nt":
        ctypes.windll.user32.MessageBoxW(None, message, "Post Ripper", 0x10)
    else:
        print(message, file=sys.stderr)


def window_preferences(form, store):
    from System.Windows.Forms import FormWindowState, FormStartPosition, Screen
    from System.Drawing import Rectangle

    path = store.directory / "window.json"
    if path.is_file():
        try:
            if path.stat().st_size > 1024:
                raise ValueError
            x, y, width, height, maximised = json.loads(path.read_text(encoding="utf-8"))
            if type(maximised) is not bool or not all(type(n) is int and abs(n) < 100000 for n in (x,y,width,height)):
                raise ValueError
            bounds = Rectangle(x, y, width, height)
            if store.options["remember"] and width >= 540 and height >= 500:
                area = Screen.FromRectangle(bounds).WorkingArea
                if area.IntersectsWith(bounds):
                    width, height = min(width, area.Width), min(height, area.Height)
                    form.StartPosition = FormStartPosition.Manual
                    form.SetBounds(max(area.Left, min(x, area.Right-width)), max(area.Top, min(y, area.Bottom-height)), width, height)
            if store.options["maximise"] and maximised:
                form.WindowState = FormWindowState.Maximized
        except (OSError, TypeError, ValueError):
            store.notice = "Window position unavailable. Using the default size."

    def save(sender, args):
        if args.Cancel:
            return
        try:
            bounds = form.Bounds if form.WindowState == FormWindowState.Normal else form.RestoreBounds
            store.directory.mkdir(parents=True, exist_ok=True)
            saved = [bounds.X, bounds.Y, bounds.Width, bounds.Height, form.WindowState == FormWindowState.Maximized]
            path.write_text(json.dumps(saved), encoding="utf-8")
        except OSError:
            # A failed window preference must not prevent shutdown.
            return
    form.FormClosing += save


def run_desktop(store, workspace, *, on_ready=None):
    if os.name != "nt":
        startup_error("Post Ripper requires Windows and Microsoft Edge WebView2.")
        return 1
    assets = ROOT / "frontend"
    if not all((assets / name).is_file() for name in ("index.html", "styles.css", "progress.js", "settlement.css", "settlement.js", "app.js", "workspace.css", "workspace.js", "calculators.js", "desktop.js", "desktop.css", "post-ripper.ico")):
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
    window = webview.create_window("Post Ripper 1.2.31", width=1080, height=740, min_size=(540, 500),
                                   background_color="#17171e" if store.theme == "dark" else "#faf9fc")
    failed = False

    def fail(message):
        nonlocal failed
        failed = True
        startup_error(message)
        window.native.Close()

    def prepare():
        configure_content(window.native, assets, DesktopBridge(workspace), fail)
        window_preferences(window.native, store)
        if on_ready:
            on_ready(window)

    window.events.before_show += prepare
    window.events.closed += workspace.close
    webview.start(gui="edgechromium", debug=False, private_mode=True, icon=str(assets / "post-ripper.ico"))
    return int(failed)



if __name__ == "__main__":
    store = preferences()
    raise SystemExit(run_desktop(store, Workspace(store)))
