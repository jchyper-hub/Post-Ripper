"""Developer-only offline comparison. Pass run references, or use the six most recently updated reports."""
import argparse
from html import escape
import json
import os
from pathlib import Path
import re


def flatten(prefix, value):
    if isinstance(value, dict):
        for key, part in value.items():
            yield from flatten(f"{prefix} / {key}" if prefix else key, part)
    elif isinstance(value, list):
        for n, part in enumerate(value, 1):
            yield from flatten(f"{prefix} {n}", part)
    else:
        yield prefix, "Missing" if value is None else str(value)


def summarise(run):
    counts = run["counts"]
    summary = {
        "Outcome": run["result"], "Report": "Incomplete" if run.get("incomplete") else "OK",
        "Started (UTC)": run["started_utc"][:19].replace("T", " "),
        "Version": run["version"], "Environment": run["environment"],
        "Requests": run["request_count"],
        "GET / POST / PATCH": " / ".join(str(counts.get(k, 0)) for k in ("GET", "POST", "PATCH")),
        "Processing (s)": f'{run["processing_ms"]/1000:.3f}',
        "Lease wait (s)": f'{run["lease_ms"]/1000:.1f}', "Popup wait (s)": f'{run["popup_ms"]/1000:.1f}',
        "Stage failures": len(run["issues"]),
    }
    for key, label in (("pacing_ms", "Pacing (ms)"), ("cooldown_ms", "Cooldown (ms)"),
                       ("network_ms", "Time to response headers (ms)"), ("budget_pages", "Budget pages"),
                       ("budget_rows", "Budget rows read")):
        if key in run:
            summary[label] = run[key]
    stages, writes, receipts = {}, {}, {}
    for step in run["stages"]:
        name = step["stage"]
        detail = f'{step["status"]} · {sum(step["counts"].values())} calls · {step["ms"]:.0f} ms'
        stages[name] = (stages[name] + " | " if name in stages else "") + detail
    for req in run["requests"]:
        if req["method"] == "GET":
            continue
        key = req["stage"]
        if key in writes:
            index = 2
            while f"{key} #{index}" in writes:
                index += 1
            key = f"{key} #{index}"
        writes[key] = req.get("payload", {})
        receipts[key] = {k: req[k] for k in ("status","failure","validation","receipt") if k in req}
    return {"Run summary": summary, "Billing calendar": run.get("billing_calendars", []),
            "GST checks": run.get("gst_checks", []), "Net variances": run.get("variances", {}), "Decisions": run["decisions"], "Stages": stages,
            "Source values": run["sources"], "Submitted fields": writes,
            "Write responses": receipts, "Errors and acknowledgements": run["issues"]}


def comparison(runs):
    columns = [summarise(run) for run in runs]
    html = ["""<!doctype html><html lang="en"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline'">
<title>Post Ripper | Run comparison</title>
<style>
body{font:14px 'Segoe UI',sans-serif;color:#231f35;margin:24px;background:#faf9fc}
table{border-spacing:0;width:100%;font-variant-numeric:tabular-nums}
td,th{background:white;text-align:left;vertical-align:top;padding:9px 12px;border-bottom:1px solid #e8e6ef}
td{min-width:145px;max-width:240px;overflow-wrap:anywhere}
tr>th:first-child{position:sticky;left:0;min-width:205px;max-width:280px;overflow-wrap:anywhere}
thead th{position:sticky;top:0;z-index:2;color:white;background:#533999;white-space:nowrap}
thead th:first-child{z-index:3}
.group th{background:#eae3ff;color:#503196;font-size:15px}
.diff td{background:#fff5df}
h1{margin:0;font-size:24px}p{color:#625876}
</style><h1>Post Ripper run comparison</h1>
<p>Amber rows differ across runs. A dash means the field was absent. Counts exclude sign-in.
Processing time excludes the manual Lease step and error popups.</p><table><thead><tr><th>Run reference</th>"""]
    html.extend(f'<th>{escape(run["reference"])}</th>' for run in runs)
    html.append("</tr></thead><tbody>")
    for group in columns[0]:
        values = [dict(flatten("", column[group])) for column in columns]
        names = dict.fromkeys(key for column in values for key in column)
        if not names:
            continue
        html.append(f'<tr class="group"><th colspan="{len(runs)+1}">{escape(group)}</th></tr>')
        for name in names:
            cells = [column.get(name, "—") for column in values]
            style = "diff" if len(set(cells)) > 1 else ""
            html.append(f'<tr class="{style}"><th>{escape(name)}</th>')
            html.extend(f"<td>{escape(cell)}</td>" for cell in cells)
            html.append("</tr>")
    html.append("</tbody></table></html>")
    return "".join(html)


def load_reports(folder, references):
    if references:
        if any(not re.fullmatch(r"RUN-[0-9]{4}-[0-9]{4}", ref) for ref in references):
            raise ValueError("Use full RUN-0000-0000 references.")
        paths = [folder / (ref + ".json") for ref in references]
    else:
        paths = sorted(folder.glob("RUN-????-????.json"), key=lambda p:p.stat().st_mtime_ns)[-6:]
    if not paths:
        raise ValueError("No testing reports found.")
    return [json.loads(path.read_text(encoding="utf-8")) for path in paths]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("references", nargs="*", type=str.upper)
    parser.add_argument("--folder", type=Path, default=Path(os.environ["LOCALAPPDATA"]) / "Post Ripper 1.2" / "runs")
    args = parser.parse_args()
    try:
        reports = load_reports(args.folder, args.references)
        output = args.folder / "Run comparison.html"
        output.write_text(comparison(reports), encoding="utf-8")
        print(output)
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
        parser.error(f"Could not compare run reports. {exc}")

