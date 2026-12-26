"""Non-secret Post Ripper connection and appearance preferences."""

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile


TERMINATED_STATUS_ID = "100004"


class SettingsError(ValueError):
    pass


@dataclass(frozen=True)
class Profile:
    environment: str
    client_id: str
    username: str

    @classmethod
    def parse(cls, value):
        if not isinstance(value, dict) or set(value) != {"environment", "client_id", "username"}:
            raise SettingsError("Enter environment, Client ID and API username.")
        environment = value["environment"]
        client = value["client_id"]
        username = value["username"]
        if environment not in ("live", "support"):
            raise SettingsError("Choose Live or Support explicitly.")
        if not isinstance(client, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,128}", client.strip()):
            raise SettingsError("Enter a valid Catch-e Client ID.")
        if not isinstance(username, str) or not re.fullmatch(r"[a-zA-Z0-9.@ _-]{1,200}", username.strip()):
            raise SettingsError("Enter a valid Catch-e API username.")
        return cls(environment, client.strip(), username.strip())


def read_profile(path):
    try:
        path = Path(path)
        if path.stat().st_size > 8192:
            raise SettingsError("The connection profile is too large.")
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        # Quote Ripper may also hold a report identifier, which PR does not use.
        if isinstance(raw, dict) and set(raw) == {"environment", "client_id", "username", "quote_closure_report_id"}:
            raw = {key: raw[key] for key in ("environment", "client_id", "username")}
        return Profile.parse(raw)
    except (OSError, ValueError) as error:
        if isinstance(error, SettingsError):
            raise
        raise SettingsError("The connection profile could not be read.") from None


DEFAULT_OPTIONS = {"landing": "new", "remember": True, "maximise": True, "confirmations": True,
                   "autoOpen": False, "systemTheme": False}


def valid_options(options):
    return (isinstance(options, dict) and options.keys() == DEFAULT_OPTIONS.keys()
            and options["landing"] in ("new", "quick")
            and all(type(v) is bool for k, v in options.items() if k != "landing"))


class SettingsStore:
    def __init__(self, directory=None):
        self.directory = Path(directory) if directory else Path(os.environ["LOCALAPPDATA"]) / "Post Ripper"
        self.path = self.directory / "preferences.json"
        self.payroll_folder = ""
        self.theme = "light"
        self.accent = "#155be0"
        self.profile = None
        self.notice = None
        self.options = DEFAULT_OPTIONS.copy()
        self.options_path = self.directory / "desktop.json"
        if self.options_path.exists():
            try:
                if self.options_path.stat().st_size > 4096:
                    raise ValueError
                options = json.loads(self.options_path.read_text(encoding="utf-8"))
                if not valid_options(options):
                    raise ValueError
                self.options = options
            except (ValueError, OSError):
                self.notice = "Desktop preferences unavailable. Using defaults."
        if self.path.exists():
            try:
                if self.path.stat().st_size > 8192:
                    raise ValueError
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                folder = raw.pop("payrollFolder", "") if isinstance(raw, dict) else ""
                if not isinstance(folder, str) or (folder and not Path(folder).is_absolute()):
                    raise ValueError
                if not isinstance(raw, dict) or set(raw) not in ({"theme", "profile"}, {"theme", "profile", "accent"}):
                    raise ValueError
                if raw["theme"] not in ("light", "dark"):
                    raise ValueError
                if not re.fullmatch(r"#[0-9a-fA-F]{6}", str(raw.get("accent", self.accent))):
                    raise ValueError
                self.accent = raw.get("accent", self.accent)
                self.payroll_folder = folder
                self.theme = raw["theme"]
                self.profile = Profile.parse(raw["profile"]) if raw["profile"] is not None else None
            except (OSError, ValueError):
                self.notice = "Saved preferences could not be read. Enter your connection details."

    def save_options(self, options):
        if not valid_options(options):
            raise SettingsError("Invalid desktop preferences.")
        temp = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile("w", encoding="utf-8", dir=self.directory, delete=False) as stream:
                temp = Path(stream.name)
                json.dump(options, stream)
            temp.replace(self.options_path)
            self.options = options.copy()
        except OSError:
            raise SettingsError("Could not save desktop preferences. Check local storage.") from None
        finally:
            if temp is not None and temp.exists():
                temp.unlink(missing_ok=True)

    def save(self, *, profile=None, theme=None, accent=None, payroll_folder=None):
        folder = self.payroll_folder if payroll_folder is None else payroll_folder
        chosen_accent = self.accent if accent is None else accent
        if not isinstance(chosen_accent, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", chosen_accent):
            raise SettingsError("Choose a valid colour.")
        chosen_theme = self.theme if theme is None else theme
        chosen_profile = self.profile if profile is None else profile
        if chosen_theme not in ("light", "dark"):
            raise SettingsError("Choose a valid appearance.")
        temporary = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.directory, suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump({"payrollFolder": folder, "accent": chosen_accent, "theme": chosen_theme, "profile": asdict(chosen_profile) if chosen_profile else None}, stream)
                stream.write("\n")
            temporary.replace(self.path)
            self.payroll_folder = folder
            self.accent = chosen_accent
            self.profile, self.theme = chosen_profile, chosen_theme
        except OSError:
            raise SettingsError("Could not save local connection preferences.") from None
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    self.notice = "A temporary preferences file could not be removed."



ACCOUNT_MAPPING = "0535c79936838c1a429c45b5121e63bad9a3bfe621ed542a45b859704d12b459"


def smart_drive_account(profile):
    return profile is not None and hashlib.sha256(f"live:{profile.client_id}".encode()).hexdigest() == ACCOUNT_MAPPING


def known_status_account(profile):
    return smart_drive_account(profile) and profile.environment == "live"



