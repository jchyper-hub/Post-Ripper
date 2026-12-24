"use strict";
const el = id => document.getElementById(id);
const bridge = window.chrome?.webview;
const fields = ["contractId", "settlement", "firstBilling", "financeRef", "registration"];
let connected = false, busy = false, sequence = 0, expiry;
let phase = "start", currentSkipped = [], pendingVariance = false, pendingEcm = false;
const pending = new Map();

function notice(text) {
  el("notice").textContent = text || "";
  el("notice").hidden = !text;
}

function result(text = "", status = "") {
  el("result").textContent = text;
  el("result").className = status;
}

function showReference(code) {
  el("reference").hidden = !code;
  el("code").textContent = code || "";
  el("copy").textContent = "Copy reference";
}

async function copyCode(code, button, source) {
  try {
    await navigator.clipboard.writeText(code);
    if (button.dataset.code === code) {
      button.textContent = "Copied";
      setTimeout(() => {
        if (button.dataset.code === code) button.textContent = button === source ? code : "Copy reference";
      }, 1500);
    }
  } catch {
    const range = document.createRange();
    range.selectNodeContents(source);
    window.getSelection().removeAllRanges();
    window.getSelection().addRange(range);
    if (button !== source) button.textContent = "Press Ctrl+C";
  }
}

el("copy").onclick = () => {
  const code = el("code").textContent;
  el("copy").dataset.code = code;
  copyCode(code, el("copy"), el("code"));
};

el("copyRun").onclick = () => {
  const code = el("runCode").textContent;
  el("copyRun").dataset.code = code;
  copyCode(code, el("copyRun"), el("runCode"));
};

function referenceButton(button, code) {
  button.hidden = !code;
  button.dataset.code = code || "";
  button.textContent = code || "";
  button.title = "Copy error reference";
  button.onclick = () => copyCode(code, button, button);
}

function failurePopup({stage, message, reference, after}, acknowledge) {
  const dialog = el("failure");
  el("failureTitle").textContent = (stage || "Operation") + " failed";
  el("failureMessage").textContent = message;
  el("failureNext").textContent = after;
  referenceButton(el("copyFailure"), reference);
  el("ack").onclick = () => {
    if (!dialog.open) return;
    dialog.close();
    el("ack").onclick = null;
    acknowledge?.();
  };
  dialog.showModal();
  el("ack").focus();
}

el("failure").oncancel = event => event.preventDefault();

el("dismissLease").onclick = () => el("leasePrompt").close();
el("confirmLease").onclick = () => {
  if (busy || !connected || phase !== "lease" || !el("leasePrompt").open) return;
  el("leasePrompt").close();
  send("continue");
};

function showSkipped(items) {
  const list = el("skipped");
  list.replaceChildren();
  list.hidden = !items.length;
  for (const item of items) {
    const row = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "plain";
    referenceButton(button, item.reference);
    row.append(item.stage === "Finance" ? "Finance and Finance payments" : item.stage, button);
    list.append(row);
  }
}

function paint() {
  const root = document.documentElement;
  const colour = el("accent").value;
  root.classList.toggle("dark", el("theme").value === "dark");
  root.style.setProperty("--accent", colour);
  const rgb = colour.match(/[a-f0-9]{2}/gi).map(hex => {
    const n = parseInt(hex, 16) / 255;
    return n <= .04045 ? n / 12.92 : ((n + .055) / 1.055) ** 2.4;
  });
  const light = rgb[0] * .2126 + rgb[1] * .7152 + rgb[2] * .0722;
  root.style.setProperty("--on", light > .18 ? "#101018" : "#fff");
}

function environment() {
  const tag = el("environmentTag");
  const value = el("environment").value;
  tag.hidden = !value;
  tag.textContent = value.toUpperCase();
  tag.className = value;
}

const payroll = el("payroll");
const drop = el("payChoose");
const payStatus = el("payStatus");
let payOwner;
function positionPayroll(state) {
  const inline = state.phase === "done";
  const owner = inline ? state.inputs.contractId : state.connected ? "standalone" : null;
  el("payFolder").textContent = state.payrollFolder || "Beside the original workbook";
  if (owner === payOwner) return;
  payOwner = owner;
  payroll.close();
  el("paySlot").hidden = !inline;
  (inline ? el("paySlot") : payroll).append(el("payPanel"));
  el("payClose").hidden = inline;
  el("payInfo").textContent = inline ? "Drop Catch-e payroll advice (.xlsx) here or" : "Drop the Catch-e payroll advice (.xlsx) here or";
  el("payResults").hidden = true;
  el("payRows").replaceChildren();
  const folderButton = el("payPath");
  if (inline) el("controls").insertBefore(folderButton,el("showEcm"));
  else el("payAgain").before(folderButton);
  folderButton.hidden = true;
  folderButton.title = "";
  drop.hidden = false;
  el("payCount").textContent = "Optional";
  payStatus.textContent = "";
}
el("folderChoose").onclick = () => send("payroll_folder");
el("folderReset").onclick = () => send("payroll_default");
el("openPayroll").onclick = () => {
  if (phase === "done") {
    el("appearance").hidden = true;
    el("settings").setAttribute("aria-expanded", "false");
    const target = drop.hidden ? el("payAgain") : drop;
    target.focus();
    target.scrollIntoView({block:"center"});
  } else payroll.showModal();
};
el("payClose").onclick = () => payroll.close();
payroll.oncancel = event => { if (busy) event.preventDefault(); };
async function openAdvice(index, kind) {
  if (busy) return;
  const reply = await send("payroll_open", {index,kind});
  if (!reply.ok) {
    payStatus.classList.add("error");
    payStatus.textContent = reply.error;
  }
}
function documentButton(index, kind, date) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "doc " + kind;
  const name = kind === "pdf" ? "PDF" : "Excel";
  button.title = "Open " + name + " from " + date;
  button.setAttribute("aria-label",button.title);
  button.innerHTML = '<svg viewBox="0 0 24 28" aria-hidden="true"><path d="M3 1h12l6 6v20H3Z"/><path d="M15 1v6h6"/></svg><b>' + (kind === "pdf" ? "PDF" : "X") + '</b>';
  button.onclick = () => openAdvice(index, kind);
  return button;
}
async function generateAdvice(file) {
  if (busy) return;
  payStatus.textContent = file ? "Checking workbook…" : "Select the original .xlsx file…";
  payStatus.classList.remove("error");
  drop.disabled = el("payClose").disabled = true;
  const reply = await send(file ? "payroll_drop" : "payroll", {}, file);
  el("payMeter").hidden = true;
  drop.disabled = el("payClose").disabled = false;
  if (!reply.ok || !reply.advice) {
    payStatus.textContent = reply.error || "No file selected.";
    payStatus.classList.toggle("error", !reply.ok);
    if (!reply.ok) { el("payResults").hidden = true; drop.hidden = false; el("payCount").textContent = "Retry available"; }
    return;
  }
  const {contractId,type,rates,folder} = reply.advice;
  payStatus.textContent = phase === "done" ? "" : contractId + " · " + type;
  el("payCount").textContent = (rates.length * 2) + " files generated";
  drop.hidden = true;
  const rows = el("payRows");
  rows.replaceChildren();
  const day = value => value.split("-").reverse().join("/");
  rates.forEach((rate,index) => {
    const row = rows.insertRow();
    for (const value of [day(rate.from)+" – "+day(rate.through), rate.count, "$"+rate.preTax, "$"+rate.postTax, "$"+rate.total])
      row.insertCell().textContent = value;
    row.insertCell().append(documentButton(index,"xlsx",day(rate.from)),documentButton(index,"pdf",day(rate.from)));
  });
  el("payPath").hidden = false;
  el("payPath").title = folder;
  el("payPath").onclick = () => openAdvice(0,"folder");
  el("payResults").hidden = false;
  el("payResults").scrollIntoView({block:"nearest"});
}
el("payAgain").onclick = () => {
  el("payResults").hidden = true;
  el("payPath").hidden = true;
  el("payCount").textContent = "Optional";
  drop.hidden = false;
  payStatus.textContent = "";
  drop.focus();
};
drop.onclick = () => generateAdvice();
for (const event of ["dragover","drop"]) window.addEventListener(event, e => e.preventDefault());
drop.ondragover = e => {
  e.preventDefault();
  if (!busy) { e.dataTransfer.dropEffect = "copy"; drop.classList.add("over"); }
};
drop.ondragleave = () => drop.classList.remove("over");
drop.ondrop = e => {
  e.preventDefault();
  drop.classList.remove("over");
  if (busy) return;
  const files = e.dataTransfer.files;
  if (files.length !== 1 || !/\.xlsx$/i.test(files[0].name)) {
    payStatus.classList.add("error");
    payStatus.textContent = "Drop one original Catch-e .xlsx workbook.";
    return;
  }
  generateAdvice(files[0]);
};
const calc = el("calculator");
const calcId = el("calcId");
const calcStatus = el("calcStatus");
function clearComparison() {
  el("calcResults").hidden = true;
  calcStatus.textContent = "";
  calcStatus.classList.remove("error");
  for (const table of ["calcYears", "calcPeriods"]) el(table).tBodies[0].replaceChildren();
}
el("openCalculator").onclick = () => {
  clearComparison();
  calcId.value = "";
  calc.showModal();
  calcId.focus();
};
calcId.oninput = clearComparison;
el("calcClose").onclick = () => calc.close();
calc.oncancel = event => { if (busy) event.preventDefault(); };
function showAnnual(annual) {
  el("calcYears").hidden = !annual;
  el("calcPeriods").hidden = annual;
  el("calcAnnual").classList.toggle("primary", annual);
  el("calcRates").classList.toggle("primary", !annual);
  el("calcHint").textContent = annual
    ? "Years end 31 March. Over / under compares proposed deductions with the target. Budget and actual FBT come from Catch-e. A dash means unavailable."
    : "Saved gross shows the range when amounts vary. Proposed net and GST are per billing. ECM Clearing would offset both.";
}
el("calcAnnual").onclick = () => showAnnual(true);
el("calcRates").onclick = () => showAnnual(false);
el("calcForm").onsubmit = async event => {
  event.preventDefault();
  if (busy) return;
  clearComparison();
  const target = calcId.value;
  for (const control of calc.querySelectorAll("input,button")) control.disabled = true;
  calcStatus.textContent = "Reading Catch-e…";
  const reply = await send("calculate_ecm", {contractId:target});
  for (const control of calc.querySelectorAll("input,button")) control.disabled = false;
  const plan = reply.comparison;
  if (!reply.ok || plan.skip) {
    calcStatus.textContent = reply.ok ? plan.skip : reply.error;
    calcStatus.classList.toggle("error", !reply.ok);
    calcId.select();
    return;
  }
  calcStatus.textContent = ecmSummary(target, plan);
  for (const item of plan.years) {
    const row = el("calcYears").tBodies[0].insertRow();
    row.insertCell().textContent = item.year;
    for (const key of ["target", "saved", "proposed", "difference", "budget", "actual"]) {
      const cell = row.insertCell();
      cell.textContent = item[key] == null ? "—" : dollars(item[key]);
      if (key === "difference" && Number(item[key]) < 0) cell.className = "error";
    }
  }
  for (const item of plan.rows) {
    const saved = item.saved ? [...new Set(item.saved.map(dollars))].join(" – ") : "—";
    const row = el("calcPeriods").tBodies[0].insertRow();
    const range = item.first === item.last ? item.first : item.first + "–" + item.last;
    for (const value of [item.year, range, dollars(item.base), item.divisor, saved, ...item.contribution.map(dollars)]) {
      row.insertCell().textContent = value;
    }
    row.cells[0].append(Object.assign(document.createElement("small"), {textContent:item.days + " days"}));
    row.cells[1].append(Object.assign(document.createElement("small"), {textContent:item.date}));
  }
  el("calcNotes").hidden = !plan.notes.length;
  el("calcNotes").textContent = plan.notes.join("\n");
  showAnnual(true);
  el("calcResults").hidden = false;
};
const currency = new Intl.NumberFormat("en-AU", {style:"currency", currency:"AUD"});
const dollars = value => currency.format(Number(value));
function ecmSummary(target, plan) {
  return ["Contract " + target, plan.count + " " + plan.interval + " billings",
          plan.rate + "% statutory rate", plan.gst === "yes" ? "GST included" : "No GST"].join(" · ");
}

el("showEcm").onclick = () => el("ecmReview").showModal();

function renderEcm(plan, target, review = null) {
  el("ecmRows").replaceChildren();
  if (!plan?.rows) return;
  el("ecmSummary").textContent = ecmSummary(target, plan);
  el("ecmTitle").textContent = review ? "Review employee contribution" : "Saved employee contribution";
  el("ecmClose").textContent = review ? "Later" : "Close";
  el("applyEcm").hidden = !review;
  el("ecmAction").textContent = review
    ? (review.completed ? review.completed + " earlier updates verified. " : "") +
      "Apply ECM and matching negative ECM Clearing to Live contract " + target +
      " from billing " + review.periods.join(", ") + " onwards. Each change replaces the rate for all future billings."
    : "ECM and ECM Clearing verified across all billings. Confirm Overridden remains unticked in Catch-e.";
  el("ecmClose").onclick = () => el("ecmReview").close();
  el("ecmReview").oncancel = null;
  el("applyEcm").onclick = null;
  for (const item of plan.rows) {
    const row = el("ecmRows").insertRow();
    const range = item.first === item.last ? item.first : item.first + "–" + item.last;
    const values = [item.year, range, dollars(item.base), dollars(item.target), item.divisor,
                    ...item.contribution.map(dollars)];
    values.forEach((value, i) => {
      const cell = row.insertCell();
      cell.textContent = value;
      if (i < 2) {
        const detail = document.createElement("small");
        detail.textContent = i === 0 ? item.days + " days" : item.date;
        cell.append(detail);
      }
    });
  }
  el("ecmNotes").hidden = !plan.notes.length;
  el("ecmNotes").textContent = plan.notes.join("\n");
}

function render(state, stoppedStage) {
  connected = state.connected;
  el("login").hidden = connected;
  el("logout").hidden = !connected;
  el("connection").textContent = connected ? "Connected" : "Signed out";
  el("connection").classList.toggle("ok", connected);
  el("testing").checked = !!state.testing;
  el("run").hidden = !state.runReference;
  el("runCode").textContent = state.runReference || "";
  el("copyRun").textContent = "Copy reference";
  el("runWarning").hidden = !state.runWarning;
  el("runWarning").textContent = state.runWarning || "";
  el("theme").value = state.theme;
  el("accent").value = state.accent;
  paint();
  environment();
  clearTimeout(expiry);
  if (connected) expiry = setTimeout(() => send("get_state"), Math.ceil(state.expiresIn * 1000) + 100);
  phase = state.phase;
  pendingVariance = state.pendingVariance;
  pendingEcm = state.pendingEcm;
  if (!connected || phase !== "lease") el("leasePrompt").close();
  el("action").textContent = {start:"Start", lease:pendingEcm ? "Review ECM" : pendingVariance ? "Verify adjustment" : "Continue", done:"New settlement", partial:"New settlement"}[phase];
  el("clear").hidden = phase !== "lease";
  if (state.inputs) for (const key of fields) el(key).value = state.inputs[key];
  const skipped = state.skipped || [];
  currentSkipped = skipped;
  showSkipped(skipped);
  if (stoppedStage) progress.stopped(stoppedStage, phase);
  else progress.render(phase, skipped, state.ecm, pendingEcm, state.summary?.insurance);
  positionPayroll(state);
  settlementView.render(state, stoppedStage);
  el("showEcm").hidden = !state.ecm?.applied;
  renderEcm(state.ecm, state.inputs?.contractId);
  if (phase === "partial") result("Check the skipped steps below in Catch-e.", "error");
  else if (phase === "lease" && pendingEcm) result("ECM is pending. Review the saved Lease and remaining changes before continuing.");
  else if (phase === "lease" && pendingVariance) result("Verify the saved adjustment without changing Lease again.");
  else if (phase === "lease") {
    const prefix = skipped.some(item => item.stage === "Billing")
      ? "Check or complete Billing in Catch-e first. " : "";
    el("billingReminder").hidden = !prefix;
    el("leaseReason").textContent = state.leaseReason || "";
    el("leaseContract").textContent = el("contractId").value;
    result(prefix + "Waiting for you to confirm that Overridden is unticked and the Lease is saved.");
  }
  else if (phase === "done" && state.ecm?.reviewFbt) result("Positive first-year FBT balance. Check View ECM and confirm Overridden is unticked.");
  else if (phase === "done") result(state.ecm?.rows
    ? "ECM and ECM Clearing saved and verified. Confirm Overridden remains unticked in Catch-e."
    : "Payment schedules saved and applicable variances checked." + (state.ecm?.skip ? " " + state.ecm.skip + "." : ""), "ok");
  else if (!connected) result("Sign in to Catch-e to start a settlement.");
  else result("Start runs settlement, including Lease GST reconciliation.");
  notice(state.notice);
}

function lock(active) {
  busy = active;
  for (const control of document.querySelectorAll("#settings, main input, main select, main button, #payPanel button")) control.disabled = active;
  if (phase !== "start") {
    for (const field of el("details").querySelectorAll("input, .date button")) field.disabled = true;
  }
  el("start").disabled = active || !connected;
  el("openPayroll").disabled = active || !connected || !["start","done"].includes(phase);
  el("openCalculator").disabled = active || !connected;
  el("openCalculator").title = connected ? "" : "Sign in first";
  el("openCancelQuotes").disabled = el("openTerminate").disabled = active || !connected || phase === "lease" || pendingVariance;
  el("openCancelQuotes").title = el("openTerminate").title = !connected ? "Sign in first" : phase === "lease" || pendingVariance ? "Finish or clear the settlement first" : "";
}

let cooldownTimer;
bridge?.addEventListener("message", ({data}) => {
  if (!pending.has(data.id)) return;
  if (data.progress?.activity) {
    settlementView.event(data.progress.activity);
    return;
  }
  clearInterval(cooldownTimer);
  if (data.failure) {
    const request = pending.get(data.id);
    request.pause();
    if (data.failure.ecm) {
      const dialog = el("ecmReview");
      renderEcm(data.failure.ecm, data.failure.target, data.failure);
      const answer = op => {
        if (!dialog.open) return;
        dialog.close();
        request.resume();
        bridge.postMessage({id:data.id, op, token:data.token});
      };
      el("ecmClose").onclick = () => answer("decline");
      el("applyEcm").onclick = () => answer("acknowledge");
      dialog.oncancel = event => { event.preventDefault(); answer("decline"); };
      dialog.showModal();
      el("ecmClose").focus();
      return;
    }
    if (data.failure.replaceFinance) {
      const {current, suggested, contract, duplicate} = data.failure;
      const dialog = el("financeReview");
      const input = el("replacement");
      el("financeTitle").textContent = duplicate ? "Finance reference already exists" : "Finance schedule missing";
      el("financeMessage").textContent = "Contract " + contract + (duplicate
        ? " | Catch-e has already used reference " + current + "."
        : " | Current reference " + current + ". The previous Finance payment was not saved.");
      input.value = suggested;
      input.oninput = () => {
        const value = input.value.trim();
        el("retryFinance").disabled = !value || value === current || /[\p{C}\p{Z}]/u.test(value.replaceAll(" ", ""));
      };
      input.oninput();
      function answer(op, fields = {}) {
        dialog.close();
        input.value = "";
        request.resume();
        bridge.postMessage({id:data.id, op, token:data.token, ...fields});
      }
      el("replaceForm").onsubmit = event => {
        event.preventDefault();
        if (!el("retryFinance").disabled) answer("replace_finance", {financeRef:input.value.trim()});
      };
      el("skipFinance").onclick = () => answer("decline");
      dialog.oncancel = event => event.preventDefault();
      dialog.showModal();
      input.select();
      return;
    }
    if (data.failure.approval) {
      const dialog = el("countReview");
      const rows = data.failure.rows;
      dialog.classList.toggle("variance", !!rows);
      const terminating = data.failure.termination;
      const cancelling = data.failure.cancellation;
      const action = cancelling && (cancelling === 1 ? "Cancel 1 quote" : "Cancel " + cancelling + " quotes");
      dialog.classList.toggle("termination", !!terminating || !!cancelling);
      el("countTitle").textContent = cancelling ? action + "?" : terminating ? (terminating === 1 ? "Terminate this contract?" : "Terminate " + terminating + " contracts?") : rows ? "Review payment variances" : "Adjust billing count?";
      el("stopCount").textContent = cancelling ? "Go back" : terminating ? "Cancel" : rows ? "Skip" : "Stop here";
      el("applyCount").textContent = cancelling ? action : terminating ? (terminating === 1 ? "Terminate contract" : "Terminate " + terminating + " contracts") : rows ? "Apply adjustments" : "Apply correction";
      el("varianceTable").hidden = !rows;
      el("varianceRows").replaceChildren();
      for (const row of rows || []) {
        const tr = el("varianceRows").insertRow();
        for (const key of ["label", "variance", "current", "proposed", "residual"]) {
          const value = row[key];
          const dollars = value.match(/^([+-]?)([0-9,.]+)$/);
          tr.insertCell().textContent = dollars ? dollars[1] + "$" + dollars[2] : value;
        }
      }
      el("countContract").textContent = data.failure.message;
      el("countContract").scrollTop = 0;
      el("countChange").textContent = data.failure.after;
      const answer = op => {
        if (!dialog.open) return;
        dialog.close();
        request.resume();
        if ((terminating || cancelling) && op === "acknowledge") el("terminationResult").textContent = cancelling ? "Updating quotes..." : "Saving and verifying in Catch-e...";
        bridge.postMessage({id:data.id, op, token:data.token});
      };
      el("stopCount").onclick = () => answer("decline");
      dialog.oncancel = event => { event.preventDefault(); answer("decline"); };
      el("applyCount").onclick = () => answer("acknowledge");
      dialog.showModal();
      return;
    }
    progress.failure(data.failure.stage);
    failurePopup(data.failure, () => {
      request.resume();
      bridge.postMessage({id:data.id, op:"acknowledge", token:data.token});
    });
    return;
  }
  if (data.progress?.payroll) {
    pending.get(data.id).pause();
    pending.get(data.id).resume();
    const pair = data.progress.payroll.match(/(\d+) of (\d+)/);
    if (pair) {
      el("payMeter").hidden = false;
      el("payMeter").max = Number(pair[2]);
      el("payMeter").value = Number(pair[1])-1;
    }
    el("payStatus").textContent = data.progress.payroll;
    return;
  }
  if (data.progress?.calculator) {
    const request = pending.get(data.id);
    request.pause();
    request.resume();
    el("calcStatus").textContent = data.progress.calculator;
    return;
  }
  if (data.progress?.termination || data.progress?.cancellation) {
    const request = pending.get(data.id);
    request.pause();
    request.resume();
    el("terminationResult").textContent = data.progress.termination || data.progress.cancellation;
    return;
  }
  if (data.progress) {
    if (typeof data.progress === "object") {
      const {stage, cooldown} = data.progress;
      progress.update(stage);
      if (data.progress.ecmProgress) result(data.progress.ecmProgress);
      const operation = pending.get(data.id);
      operation.pause();
      operation.resume();
      if (cooldown > 0) {
        const end = Date.now() + cooldown * 1000;
        const tick = () => {
          const seconds = Math.max(0, Math.ceil((end - Date.now()) / 1000));
          result("Waiting for Catch-e. Resuming automatically in " + seconds + " seconds.");
        };
        tick();
        cooldownTimer = setInterval(tick, 1000);
      }
    } else progress.update(data.progress);
    settlementView.stage(data.progress);
    return;
  }
  pending.get(data.id).resolve(data);
});

async function send(op, body = {}, file = null) {
  if (busy) return;
  lock(true);
  const id = ++sequence;
  const wasConnected = connected;
  let timeout;
  try {
    if (!bridge) throw new Error();
    if (op === "start" || op === "continue") {
      progress.render(phase, op === "start" ? [] : currentSkipped);
      result();
      progress.update(op === "start" ? "Settlement details" : "Lease");
      settlementView.begin(op);
      el("work").scrollIntoView({block:"start"});
    }
    if (op.startsWith("sign_in")) el("connection").textContent = "Signing in…";
    const reply = await new Promise((resolve, reject) => {
      const resume = () => { timeout = setTimeout(reject, ["start", "continue", "terminate", "cancel_quotes", "calculate_ecm", "payroll", "payroll_drop"].includes(op) ? 900000 : 120000); };
      const tracking = op === "start" || op === "continue";
      pending.set(id, {resolve, pause: () => {clearTimeout(timeout); if (tracking) settlementView.pause();},
        resume: () => {resume(); if (tracking) settlementView.resume();}});

      resume();
      if (file) bridge.postMessageWithAdditionalObjects({id, op}, [file]);
      else bridge.postMessage({id, op, ...body});
    });
    if (["payroll", "payroll_drop", "payroll_open"].includes(op) || op === "calculate_ecm" || op === "terminate" || op === "cancel_quotes") {
      if (el("countReview").open) el("countReview").close();
      if (!reply.state.connected) render(reply.state);
      return reply;
    }
    if (el("ecmReview").open && ["start","continue"].includes(op)) el("ecmReview").close();
    if (el("financeReview").open) el("financeReview").close();
    if (el("countReview").open) el("countReview").close();
    if (el("failure").open) el("failure").close();
    const state = reply.state;
    if (op === "get_state" && !wasConnected && state.profile) {
      el("client").value = state.profile.client_id;
      el("username").value = state.profile.username;
      el("environment").value = state.profile.environment;
    }
    render(state, !reply.ok && ["start","continue"].includes(op) ? reply.stage : null);
    if (!reply.ok || !["appearance", "testing", "get_state"].includes(op)) showReference(reply.reference);
    if (!reply.ok && ["start","continue"].includes(op)) {
      result(reply.error, "error");
    }
    else if (!reply.ok) notice(reply.error);
    else if (op === "get_state" && wasConnected && !connected) notice("Session expired. Sign in again.");
    if (reply.reference) {
      const section = el(["start", "continue"].includes(op) ? "details" : "login").closest("section");
      section.append(el("reference"));
      el("reference").scrollIntoView({block:"nearest"});
    }
    if (reply.ok && op === "start" && phase === "start") result("Stopped before correction. Order and initial Billing are saved. Press Start to review again.");
    if (reply.ok && op === "start" && phase === "lease" && !pendingEcm) el("leasePrompt").showModal();
    if (op === "sign_out" || op === "reset") el("details").reset();
    if (phase === "partial" && ["start","continue"].includes(op)) el("work").scrollIntoView({block:"start"});
    if (!reply.ok && ["start","continue","sign_in","sign_in_saved"].includes(op)) {
      const stage = reply.stage || "Operation";
      const prefix = stage + " - ";
      const message = reply.error.startsWith(prefix) ? reply.error.slice(prefix.length) : reply.error;
      failurePopup({stage, message, reference:reply.reference,
                    after:"PR cannot safely continue until this is resolved."});
    }
  } catch {
    if (op === "payroll_drop") return {ok:false, error:"Drop could not be completed. Check the output folder or use Browse."};
    if (op === "payroll_open") return {ok:false, error:"Could not open this document."};
    if (op === "payroll") return {ok:false, error:"No response. Check the workbook folder before retrying."};
    if (op === "calculate_ecm") return {ok:false, error:"No response from the ECM calculator. Reopen Post Ripper."};
    if (op === "cancel_quotes") return {ok:false, error:"No response. Check the quotes in Catch-e before continuing."};
    if (op === "terminate") return {ok:false, error:"No response. Check the contract in Catch-e before continuing."};
    settlementView.stop();
    progress.render(phase, currentSkipped);
    el("connection").textContent = "Desktop unavailable";
    notice("Could not reach the desktop app. Reopen Post Ripper 1.2.");
    connected = false;
  } finally {
    clearTimeout(timeout);
    clearInterval(cooldownTimer);
    pending.delete(id);
    lock(false);
    if ((!wasConnected || op === "reset") && connected) el("contractId").focus();
  }
}

function signIn(saved) {
  el("password").required = !saved;
  if (!el("login").reportValidity()) return;
  const profile = {environment: el("environment").value, client_id: el("client").value, username: el("username").value};
  const password = el("password").value;
  el("password").value = "";
  send(saved ? "sign_in_saved" : "sign_in", saved ? {profile} : {profile, password});
}

el("login").onsubmit = event => { event.preventDefault(); signIn(false); };
el("saved").onclick = () => signIn(true);
el("logout").onclick = () => send("sign_out");
el("environment").onchange = environment;
el("details").oninput = () => result(connected ? "Start runs settlement, including Lease GST reconciliation." : "Sign in to Catch-e to start a settlement.");
el("details").onsubmit = event => event.preventDefault();
el("clear").onclick = () => send("reset");
el("start").onclick = () => {
  if (!connected || busy) return;
  if (phase === "done" || phase === "partial") return send("reset");
  if (phase === "lease") return pendingEcm || pendingVariance ? send("continue") : el("leasePrompt").showModal();
  if (el("details").reportValidity()) {
    send("start", {inputs: Object.fromEntries(fields.map(key => [key, el(key).value]))});
  }
};

for (const key of ["settlement", "firstBilling"]) {
  const input = el(key);
  const picker = document.createElement("input");
  picker.type = "date";
  picker.tabIndex = -1;
  picker.setAttribute("aria-hidden", "true");
  const button = document.createElement("button");
  button.type = "button";
  button.className = "plain";
  button.setAttribute("aria-label", "Choose " + input.closest("label").textContent.trim().toLowerCase());
  button.innerHTML = '<svg viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="16" rx="3"/><path d="M7 3v4m10-4v4M3 10h18"/></svg>';
  input.after(picker, button);
  input.oninput = () => {
    if (/^\d{8}$/.test(input.value)) input.value = input.value.replace(/^(..)(..)(....)$/, "$1/$2/$3");
  };
  button.onclick = () => {
    picker.value = /^\d{2}\/\d{2}\/\d{4}$/.test(input.value) ? input.value.split("/").reverse().join("-") : "";
    picker.showPicker();
  };
  picker.onchange = () => {
    input.value = picker.value.split("-").reverse().join("/");
    el("details").oninput();
    input.focus();
  };
}
el("settings").onclick = () => {
  el("appearance").hidden = !el("appearance").hidden;
  el("settings").setAttribute("aria-expanded", String(!el("appearance").hidden));
  if (!el("appearance").hidden) el("appearance").scrollIntoView({block:"start"});
};
const termination = el("termination");
const contractHelp = el("batchHelp").textContent;
el("openTerminate").onclick = () => openBatch(false);
el("openCancelQuotes").onclick = () => openBatch(true);
function openBatch(quotes) {
  termination.dataset.operation = quotes ? "cancel_quotes" : "terminate";
  el("terminationTitle").textContent = quotes ? "Cancel quotes" : "Terminate contracts";
  el("batchHelp").textContent = quotes
    ? "Paste up to 50 Live quote IDs, separated by spaces, commas or new lines. Every listed quote will be updated to Cancelled, regardless of its current status."
    : contractHelp;
  el("batchLabel").textContent = quotes ? "Quote IDs" : "Contract IDs";
  el("reviewTerminate").textContent = quotes ? "Review quotes" : "Review contracts";
  el("terminateDate").closest("label").hidden = quotes;
  el("terminateDate").disabled = quotes;
  const today = new Date();
  today.setMinutes(today.getMinutes() - today.getTimezoneOffset());
  el("terminateDate").value = today.toISOString().slice(0, 10);
  el("terminateId").value = "";
  el("terminationResult").textContent = "";
  termination.showModal();
};
el("closeTerminate").onclick = () => termination.close();
termination.oncancel = event => { if (busy) event.preventDefault(); };
el("terminationForm").onsubmit = async event => {
  event.preventDefault();
  if (busy) return;
  const id = el("terminateId");
  const output = el("terminationResult");
  const controls = el("terminationForm").elements;
  for (const control of controls) control.disabled = true;
  output.classList.remove("error");
  const op = termination.dataset.operation;
  const quotes = op === "cancel_quotes";
  output.textContent = quotes ? "Preparing quote IDs..." : "Checking contracts...";
  const reply = await send(op, quotes ? {quoteIds:id.value} : {contractId:id.value, date:el("terminateDate").value});
  for (const control of controls) control.disabled = false;
  el("terminateDate").disabled = quotes;
  output.textContent = reply.ok ? reply.message : reply.error;
  output.scrollTop = 0;
  output.classList.toggle("error", !reply.ok);
  if (reply.finished) id.value = "";
  id.focus();
  id.select();
};
function saveAppearance() {
  paint();
  send("appearance", {theme: el("theme").value, accent: el("accent").value});
}
el("testing").onchange = () => send("testing", {enabled:el("testing").checked});
el("accent").oninput = paint;
el("accent").onchange = el("theme").onchange = saveAppearance;
el("reset").onclick = () => { el("accent").value = "#6342b5"; saveAppearance(); };
progress.render("start");
send("get_state");

