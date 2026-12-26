"use strict";

// Presentation only. Every transition comes from a desktop event or a returned phase.
const progress = (() => {
  const get = id => document.getElementById(id);
  const names = ["Settlement details", "Contract", "Order", "Billing", "Lease", "Vehicle", "Registration Change event",
    "Finance", "Finance payments", "Management fee", "Comprehensive insurance", "Payment variances", "Employee contribution", "Payroll Advice", "Complete"];
  const descriptions = {
    "Settlement details": "Reading your settlement details.",
    "Contract": "Loading the contract and its billing status from Catch-e.",
    "Linked quote": "Loading the linked quote and billing cycle.",
    "Order": "Setting the contract to Active and the order to Settled.",
    "Billing": "Applying the settlement date, first billing date and billing cycle.",
    "Billing count": "Checking the final billing date and number of billings against contract end.",
    "Lease": "Checking GST across all billing periods.",
    "Save Lease GST": "Reconciling Lease GST without changing net amounts.",
    "Verify Lease GST": "Checking the saved GST and all other Lease amounts.",
    "Fuel card": "Reading the vehicle fuel type for the fuel card.",
    "Roadside assistance": "Reading roadside cover and the supplier on the linked plan.",
    "Vehicle": "Saving registration, CTP, odometer date and applicable vehicle options.",
    "Registration change": "Creating the Registration Change event in Catch-e.",
    "Finance": "Saving the finance reference, start date and payment dates.",
    "Contract refresh": "Reloading the saved vehicle and finance details.",
    "Payment arrangements": "Loading existing payment arrangements from Catch-e.",
    "Finance payments": "Setting up monthly payments to the financier.",
    "Management fee": "Setting up the monthly management fee from the quote.",
    "Save variation": "Saving the approved Lease budgets. Large schedules can take up to two minutes.",
    "Verify variation": "Verifying saved Lease amounts, GST and payment schedules.",
    "Recover variation": "No save confirmation received. Checking Catch-e without resending the adjustment.",
    "Employee contribution": "Projecting employee contributions from saved Lease dates.",
    "Payment variances": "Comparing Lease budgets with the saved payment schedules.",
    "Comprehensive insurance": "Setting up monthly Vero insurance payments."
  };
  const groups = {"Save Lease GST": "Lease", "Verify Lease GST": "Lease", "Billing count": "Billing", "Linked quote": "Contract", "Fuel card": "Vehicle",
    "Roadside assistance": "Vehicle", "Registration change": "Registration Change event",
    "Contract refresh": "Finance"};
  const statusText = {waiting:"Waiting", current:"Current step", working:"In progress",
    paused:"Manual step", done:"Completed", failed:"Failed or skipped", unused:"Not required",
    review:"Review required", partial:"Finished with skipped steps"};
  const work = get("work");
  const rows = new Map();
  const failed = new Set();
  let active, paymentStage, confirming = false, insuranceSeen = false;

  function row(list, name) {
    const li = document.createElement("li");
    const icon = document.createElement("span");
    icon.className = "marker";
    icon.setAttribute("aria-hidden", "true");
    const label = document.createElement("span");
    label.textContent = name;
    li.append(icon, label);
    list.append(li);
    return li;
  }
  for (const name of names) rows.set(name, row(get("stages"), name));

  function mark(li, status) {
    li.dataset.status = status;
    li.title = statusText[status];
    li.setAttribute("aria-label", li.children[1].textContent + ", " + statusText[status]);
  }

  function group(stage) {
    if (["Save variation", "Verify variation", "Recover variation"].includes(stage)) return "Payment variances";
    if (stage === "Payment arrangements") return paymentStage || "Finance payments";
    return groups[stage] || stage;
  }

  function show(name, status, title, description) {
    const target = rows.get(name);
    if (active) active.removeAttribute("aria-current");
    active = target;
    target.setAttribute("aria-current", "step");
    mark(target, status);
    const rail = get("stages").parentElement;
    const box = target.getBoundingClientRect(), viewport = rail.getBoundingClientRect();
    if (name === names[0]) rail.scrollTop = 0;
    else if (box.bottom > viewport.bottom || box.top < viewport.top) {
      rail.scrollTop += box.top - viewport.top - rail.clientHeight / 2;
    }
    const entry = status === "current";
    work.dataset.view = entry ? "entry" : status;
    get("heading").textContent = title;
    get("stageStatus").hidden = entry;
    get("stageStatus").dataset.status = status;
    get("stageLabel").textContent = statusText[status];
    get("controls").hidden = status === "working";
    get("tasks").hidden = true;
    if (description) get("result").textContent = description;
  }

  function pause(paused) {
    if (active?.dataset.status === (paused ? "working" : "paused")) mark(active, paused ? "paused" : "working");
  }

  function failure(stage) {
    failed.add(stage);
    const name = group(stage);
    if (rows.has(name)) mark(rows.get(name), "failed");
    if (stage === "Finance") mark(rows.get("Finance payments"), "failed");
  }

  function stopped(stage, phase) {
    const name = group(stage);
    show(rows.has(name) ? name : names[0], "failed", stage + " failed");
    if (phase === "start") work.dataset.view = "entry";
  }

  function vehicleTasks(stage) {
    const tasks = get("tasks");
    tasks.replaceChildren();
    tasks.hidden = false;
    const steps = ["Fuel card", "Roadside assistance", "Vehicle"];
    for (const [i, step] of steps.entries()) {
      const label = ["Fuel card eligibility", "Roadside cover on the quote", "Registration, CTP and odometer date"][i];
      mark(row(tasks, label), failed.has(step) ? "failed" : i < steps.indexOf(stage) ? "done" :
        step === stage ? "working" : "waiting");
    }
  }

  function update(stage) {
    if (stage === "Contract refresh") confirming = true;
    if (stage === "Comprehensive insurance") insuranceSeen = true;
    if (stage === "Payment arrangements") {
      paymentStage = names.slice(names.indexOf("Finance payments"), names.indexOf("Payment variances"))
        .find(name => !["done", "failed"].includes(rows.get(name).dataset.status));
    }
    // Catch-e reports Vehicle and Finance again during the same contract refresh.
    const confirmingFields = confirming && ["Vehicle", "Finance"].includes(stage);
    const name = confirmingFields ? "Finance" : group(stage);
    const index = names.indexOf(name);
    if (index < 0) return;
    for (const earlier of names.slice(0, index)) {
      const li = rows.get(earlier);
      if (li.dataset.status !== "failed") mark(li, "done");
    }
    if (index >= names.indexOf("Payment variances") && !insuranceSeen && !failed.has("Comprehensive insurance")) mark(rows.get("Comprehensive insurance"), "unused");
    const title = ["Payment arrangements", "Contract refresh"].includes(stage) ? stage : name;
    const subtitle = confirmingFields ? "Confirming the saved " + stage.toLowerCase() + " details." : descriptions[stage];
    show(name, "working", title, subtitle);
    if (name === "Vehicle") vehicleTasks(stage);
    if (Array.from(failed).some(step => group(step) === name)) mark(rows.get(name), "failed");
  }

  function render(phase, skipped = [], ecm = null, pendingEcm = false, insurance = null, pendingVariance = false) {
    rows.get("Payroll Advice").children[1].textContent = "Payroll Advice";
    failed.clear();
    confirming = false;
    paymentStage = null;
    if (phase === "start" || phase === "lease") insuranceSeen = insurance === "included";
    const finished = phase === "done" || phase === "partial";
    rows.get("Complete").children[1].textContent = phase === "partial" ? "Incomplete" : "Complete";
    for (const [i, name] of names.entries()) {
      const beforeLease = phase === "lease" && i < names.indexOf(pendingEcm ? "Employee contribution" : pendingVariance ? "Payment variances" : "Lease");
      mark(rows.get(name), finished || beforeLease ? "done" : "waiting");
    }
    for (const item of skipped) {
      failure(item.stage);
      const affected = item.stage === "Finance" ? ["Finance", "Finance payments"] : [group(item.stage)];
      for (const name of affected) {
        const row = rows.get(name);
        if (!row) continue;
        row.title = "Skipped";
        row.setAttribute("aria-label", row.children[1].textContent + ", skipped");
      }
    }
    if ((pendingEcm || pendingVariance) && insurance && insurance !== "included" && !failed.has("Comprehensive insurance"))
      mark(rows.get("Comprehensive insurance"), "unused");
    if (finished) {
      if (!insuranceSeen && insurance !== "included" && !failed.has("Comprehensive insurance"))
        mark(rows.get("Comprehensive insurance"), "unused");
      const contribution = rows.get("Employee contribution");
      if (skipped.some(item=>item.stage==="Lease")) mark(rows.get("Payment variances"),"waiting");
      if (ecm?.skip) mark(contribution, "unused");
      else if (!ecm) mark(contribution, "waiting");
      const partial = phase === "partial";
      mark(rows.get("Payroll Advice"), "waiting");
      show("Complete", phase, partial ? "Setup incomplete" : "Settlement complete");
      if (!partial && ecm?.reviewFbt) {
        mark(contribution, "review");
        mark(rows.get("Complete"), "review");
      }
    } else {
      if (pendingEcm) show("Employee contribution", "paused", "Review employee contribution");
      else if (pendingVariance) show("Payment variances", "paused", "Verify adjustment");
      else if (phase === "lease") show("Lease", "paused", "Complete Lease in Catch-e");
      else show(names[0], "current", names[0]);
    }
  }

  function documents(status, review, partial = false) {
    const docs = rows.get("Payroll Advice"), end = rows.get("Complete");
    const pending = status === "pending", skipped = status === "skipped";
    if (active) active.removeAttribute("aria-current");
    active = pending ? docs : end;
    active.setAttribute("aria-current", "step");
    docs.children[1].textContent = skipped ? "Payroll Advice \u00b7 Skipped" : "Payroll Advice";
    mark(docs, pending ? "current" : skipped ? "unused" : "done");
    if (skipped) docs.title = "Skipped";
    mark(end, partial ? "partial" : pending ? "waiting" : review ? "review" : "done");
    active.scrollIntoView({block:"nearest"});
  }

  function processing() {
    const index = names.findIndex(name => rows.get(name) === active);
    const complete = names.filter(name => ["done","unused"].includes(rows.get(name).dataset.status)).length;
    const next = names.slice(index + 1).find(name => rows.get(name).dataset.status === "waiting");
    return {name:names[index], complete, total:names.length, next, failed:failed.size > 0};
  }
  return {render, update, failure, stopped, pause, documents, processing};
})();
