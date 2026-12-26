"use strict";
const nav=el('nav'),rail=document.querySelector('.rail'),main=document.querySelector('main'),prefs=el('prefs');
const symbol=path=>'<svg viewBox="0 0 24 24" aria-hidden="true"><path d="'+path+'"/></svg>';
const themeIcon=()=>el('mode').innerHTML=symbol(usesDarkTheme()?'M16 12a4 4 0 1 1-8 0 4 4 0 1 1 8 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1 1m12 12 1 1M5 19l1-1M18 6l1-1':'M20.9 13.4A9 9 0 0 1 10.6 3.1a9 9 0 1 0 10.3 10.3Z');
el('home').innerHTML=symbol('M20 12H4m6-6-6 6 6 6')+'Home';
el('closePrefs').onclick=()=>prefs.close();

manualTools.init();
let selected = "new", docStage = "", reviewFbt = false;

function route(key) {
  selected = key;
  for (const button of nav.querySelectorAll("[data-page]")) {
    if (key === button.dataset.page) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  el("work").hidden = !connected || key !== "new";
  el("manual").hidden = key === "new";
  for (const page of el("manual").children) page.hidden = page.id !== key + "Page";
  main.scrollTop = 0;
}
nav.onclick = event => {
  const button = event.target.closest("[data-page]");
  if (button && !busy) route(button.dataset.page);
};

function freeze(active) {
  for (const key of ["home", "logout", "mode", "settings"]) el(key).disabled = active;
  if (el("stageStatus").dataset.status === "failed" && !rail.hidden) el("mode").disabled = true;
  nav.inert = el("manual").inert = active;
}

function startTracker() {
  nav.hidden = el("settings").hidden = true;
  rail.hidden = el("home").hidden = false;
  main.scrollTop = rail.scrollTop = 0;
}

function displayStage(state, stopped) {
  themeIcon();
  const tracking = phase !== "start" || !!stopped;
  nav.hidden = el("settings").hidden = tracking;
  rail.hidden = !tracking;
  el("home").hidden = !tracking || phase === "lease";
  el("work").hidden = !connected || selected !== "new";
  el("work").classList.remove("final");
  el("recap").hidden = true;
  el("payNotice").hidden = el("skipDocs").hidden = true;
  el("start").hidden = false;
  reviewFbt = !!state.ecm?.reviewFbt;
  if (phase === "start") {
    if (!stopped) el("heading").textContent = "Post Settlement";
    el("action").textContent = "Start settlement";
  } else if ((phase === "done" || state.payrollReady) && !stopped) {
    if (state.payrollClosed && !state.payrollReady) {
      el("outcomeTitle").textContent = "Outstanding work completed";
      el("paySlot").hidden = true;
      docStage = "";
    } else finishDocs(docStage);
  }
}

function finishDocs(status) {
  docStage = status;
  const pending = status === "pending", skipped = status === "skipped";
  progress.documents(status, reviewFbt, phase === "partial");
  el("payNotice").hidden = false;
  el("payNotice").textContent = pending
    ? "Use the payroll advice workbook generated in the Catch-e Finance tab."
    : skipped ? "Payroll advice skipped. Prepare it later from Documents."
    : "Payroll advice prepared in Excel and PDF.";
  el("paySlot").hidden = skipped;
  el("payTitle").textContent = "Payroll Advice";
  if (pending && !payStatus.classList.contains("error")) el("payCount").textContent = "Final step";
  if (!reviewFbt && phase !== "partial") {
    el("outcomeTitle").textContent = pending ? "Prepare payroll advice" : "Settlement complete";
    el("seal").innerHTML = symbol(pending ? "M5 3h14v18H5V3ZM9 8h6M9 12h6M9 16h4" : "M4 12l5 5L20 6");
  }
  el("skipDocs").hidden = !pending;
  el("clear").hidden = !pending;
  el("start").hidden = pending;
  if (phase !== "partial") summaryView(status);
}
el("skipDocs").onclick = async () => {
  const reply = await send("skip_payroll");
  if (reply?.ok && connected) { finishDocs("skipped"); main.scrollTop = 0; }
  else if (reply?.error) notice(reply.error);
};
el("payAgain").addEventListener("click", () => { if (phase === "done" || phase === "partial") finishDocs("pending"); });
el("home").onclick = () => docStage === "pending" ? el("leave").showModal() : send("reset");
el("stay").onclick = () => el("leave").close();
el("exitJob").onclick = async () => {
  el("leave").close();
  const reply = await send("skip_payroll");
  if (reply?.ok && connected) await send("reset");
  else if (reply?.error) notice(reply.error);
};
el("logout").onclick = () => el("logoutConfirm").showModal();
el("cancelLogout").onclick = () => el("logoutConfirm").close();
el("confirmLogout").onclick = () => { el("logoutConfirm").close(); send("sign_out"); };

function clearWorkspace(expired) {
  if (expired) retainDraft();
  for (const dialog of document.querySelectorAll("dialog[open]")) dialog.close();
  manualTools.clear();

  el("details").reset();
  route("new");
}

route("new");
progress.render("start");

function displayRecovery(state) {
  const panel=el("recoveries"), rows=el("resumeRows");
  rows.replaceChildren();
  const partial=state.phase==="partial";
  const records=(state.recoveries||[]).filter(r=>!partial || r.contract===state.inputs?.contractId);
  panel.hidden=!state.connected || !["start","partial"].includes(state.phase) || (!records.length && !state.recoveryWarning);
  el("recoveryWarning").hidden=!state.recoveryWarning;
  if(panel.hidden)return;
  panel.querySelector("h2").textContent=partial?"Outstanding work":"Unfinished settlements";
  for(const r of records){
    const row=document.createElement("div"), label=document.createElement("div");
    const title=document.createElement("strong"), info=document.createElement("small");
    title.textContent="Contract "+r.contract+" / "+r.settlement;
    info.textContent=r.skipped.length?r.skipped.join(", "):r.payroll?"Payroll advice pending":"Last stage: "+r.stage;
    label.append(title,info);
    row.append(label);
    const select=document.createElement("select");
    select.setAttribute("aria-label","Action for contract "+r.contract);
    select.add(new Option("Resume settlement",""));
    for(const name of r.retry)select.add(new Option(name==="Payroll advice"?"Payroll advice only":"Retry "+name,name));
    if(r.retry.length)row.append(select);
    const button=document.createElement("button");
    button.type="button";
    button.textContent=r.payroll?"Prepare advice":r.retry.length?"Review":"Resume";
    button.onclick=()=>{
      const stage=select.value;
      const docs=r.payroll || stage==="Payroll advice";
      const message=docs?"Open payroll advice without repeating settlement changes.":
        stage?"Recheck the contract and retry only "+stage+". Other outstanding work will remain on the list.":
        "Check saved details in Catch-e and continue outstanding work. This can save changes to the contract.";
      popup("Contract "+r.contract,"<p>"+safe(message)+"</p>",[["Cancel"],[docs?"Open payroll":stage?"Retry stage":"Resume",async()=>{
        if(phase==="partial" && !(await send("reset"))?.ok)return;
        el("details").reset();
        el("contractId").value=r.contract;
        el("settlement").value=r.settlement;
        await send("start",{resumeKey:r.key,revision:r.revision,retryStage:stage});
      },true]]);
    };
    row.append(button);
    rows.append(row);
  }
}
