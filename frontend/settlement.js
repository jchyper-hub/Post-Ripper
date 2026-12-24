"use strict";
const settlementView = (() => {
  const get = id => document.getElementById(id);
  const node = (tag, text) => Object.assign(document.createElement(tag), {textContent:text});
  const paths = {
    check:"M4 12l5 5L20 6", alert:"M12 6v8m0 4v.1",
    activity:"M2 12h5l3-8 4 16 3-8h5", arrow:"M9 6l6 6-6 6"
  };
  const icon = key => '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="'+paths[key]+'"/></svg>';
  const clock = ms => {
    const sec = Math.floor(ms/1000);
    return [Math.floor(sec/60),sec%60].map(v => String(v).padStart(2,"0")).join(":");
  };
  let summary = {}, timer, base = 0, since, waitingSince, waiting = "", completed = "", task = "", cooldown = 0;
  function elapsed() {return base + (since == null ? 0 : performance.now()-since);}
  function tick() {
    get("activeTime").textContent = clock(elapsed());
    const remaining = Math.ceil((cooldown-performance.now())/1000);
    const seconds = Math.floor((elapsed()-waitingSince)/1000);
    const action = remaining > 0 ? "Catch-e request limit reached" : completed || waiting || task;
    if (get("currentAction").textContent !== action) get("currentAction").textContent = action;
    const status = completed && remaining <= 0 ? "done" : "working";
    if (get("now").dataset.status !== status) get("now").dataset.status = status;
    get("waitTime").textContent = remaining > 0 ? "Resuming automatically in "+remaining+"s" :
      waiting ? "Waiting for Catch-e � "+Math.max(0,seconds)+"s elapsed" : "";
  }
  function pause() {
    if (!timer || since == null) return;
    base = elapsed();
    since = null;
  }
  function resume() {
    if (timer && since == null) since = performance.now();
  }
  function stage(message) {
    if (!timer) return;
    if (message.cooldown === 0) waitingSince = elapsed();
    cooldown = performance.now() + (message.cooldown || 0)*1000;
    task = message.ecmProgress || get("result").textContent || get("heading").textContent;
    completed = "";
    if (message.cooldown == null) waiting = "";
    tick();
  }
  function event(data) {
    if (!timer) return;
    base = data.activeMs;
    since = performance.now();
    summary = data;
    waiting = data.waiting;
    waitingSince = base;
    completed = data.line;
    facts();
    tick();
  }
  function facts(ecm) {
    const value = id => get(id).value.trim();
    get("summaryContract").textContent = value("contractId");
    get("plate").textContent = value("registration") || "TBA";
    get("vehicleName").textContent = summary.vehicle || "Lease details";
    const treatment = ecm?.skip === "FBT-exempt EV" ? "EV exempt" :
      ecm?.skip ? "Non-ECM" : ecm?.applied ? "ECM" : summary.treatment;
    get("treatment").hidden = !treatment;
    get("treatment").textContent = treatment || "";
    const interval = summary.cycle || ecm?.interval || "—";
    const pairs = [["Settlement date",value("settlement")],["First billing",summary.first ?
      summary.first.split("-").reverse().join("/") : value("firstBilling")],
      ["Frequency",interval[0].toUpperCase()+interval.slice(1)],["Billings",summary.count || ecm?.count || "—"],
      ["Finance ref.",value("financeRef")]];
    get("facts").replaceChildren(...pairs.map(([label,v])=>{
      const item = node("div","");
      item.append(node("small",label),node("strong",v));
      return item;
    }));
  }
  get("copyContract").onclick = async () => {
    const source = get("summaryContract"), button = get("copyContract");
    try {
      await navigator.clipboard.writeText(source.textContent);
      button.title = "Copied";
      button.innerHTML = icon("check");
      setTimeout(()=>{button.title="Copy contract number";button.innerHTML=icon("copy");},1400);
    } catch {
      window.getSelection().selectAllChildren(source);
      button.title = "Press Ctrl+C";
    }
  };
  function grid(headers,values) {
    const table = document.createElement("table");
    const head = table.createTHead().insertRow();
    headers.forEach(h=>head.append(node("th",h)));
    const body = table.createTBody();
    for (const row of values) {
      const tr = body.insertRow();
      row.forEach(v=>tr.insertCell().textContent=v);
    }
    return table;
  }
  function detail(label, outcome, content, status="done") {
    const block = document.createElement("details"), top = document.createElement("summary");
    const mark = node("span","");
    mark.className = "marker";
    const arrow = node("span","");
    arrow.innerHTML = icon("arrow");
    top.dataset.status=status;
    top.append(mark,node("span",label),node("strong",outcome),arrow);
    const body = node("div","");
    body.append(content);
    block.append(top,body);
    get("checkRows").append(block);
  }
  function reconcile(state,review) {
    const plan = state.ecm;
    get("checkRows").replaceChildren();
    const gst = summary.gst;
    const verified = ["verified","unchanged"].includes(gst);
    detail("Lease GST", verified ? "Verified" : gst==="manual" ? "Manual Lease" : "No check recorded",
      verified ? (gst==="verified" ? "Saved GST adjustments and remaining Lease amounts checked." : "All GST allocations reconciled without adjustment.") :
      gst==="manual" ? "Lease was completed manually. Check GST and Overridden in Catch-e." : "No independent GST verification is available for this session.",
      verified ? "done" : "unused");
    const before = summary.before || {}, after = summary.after || before;
    const keys = Object.keys(after);
    const check = summary.after ? "Adjustments verified" : "No adjustment required";
    const signed = value => value ? value.replace(/^([+-]?)/, sign => sign + "$") : "—";
    detail("Payment variances",keys.length ? check : "No check recorded",
      keys.length ? grid(["Payment","Before","After"],keys.map(k=>[k,signed(before[k]),signed(after[k])])) :
        "No variance results available for this session.", keys.length ? "done" : "unused");
    if (plan?.applied) {
      const groups = [];
      for (const r of plan.rows) {
        const last = groups.at(-1), split = r.contribution.join("/");
        if (last && last.split===split && last.end+1===r.first) last.end=r.last;
        else groups.push({date:r.date,start:r.first,end:r.last,split,gross:r.contribution[2]});
      }
      const changes = plan.updates ?? groups.length;
      detail("ECM adjustments",review?"Review required":changes+(changes===1?" change verified":" changes verified"),
        grid(["Effective date","Billings","Gross ECM"],groups.map(g=>[g.date,g.end-g.start+1,dollars(g.gross)])),review?"review":"done");
    } else if (plan?.skip) {
      detail(plan.skip==="FBT-exempt EV"?"FBT-exempt EV":"Employee contribution","ECM not required",plan.skip);
    }
    const note = get("reviewNote");
    note.hidden = !plan?.applied && !summary.incomplete;
    note.textContent = review ? "Positive first-year FBT balance. Check View ECM before issuing advice and confirm Overridden is unticked in Catch-e." :
      plan?.applied ? "ⓘ  Confirm Overridden remains unticked in Catch-e." : "";
    if (summary.incomplete) note.textContent += " Some activity details are unavailable.";
  }
  function layout(mode,title) {
    const work=get("work"), running=mode==="running";
    work.dataset.screen=mode;
    get("overview").hidden=false;
    get("feedBox").hidden=!running;
    get("checks").hidden=running || mode==="partial";
    get("outcomeTitle").textContent=title;
    get("seal").innerHTML=icon(running?"activity":mode==="complete"?"check":"alert");
    get("activeTime").textContent=clock(summary.activeMs || 0);
    if (!running) get("controls").prepend(get("run"));
  }
  function begin(op) {
    if (op==="start") summary={};
    base=summary.activeMs || 0;
    since=performance.now();
    waitingSince=base;
    waiting=completed="";
    task=get("result").textContent;
    cooldown=0;
    layout("running","Processing settlement");
    facts();
    tick();
    timer=setInterval(tick,250);
  }
  function stop() {
    clearInterval(timer);
    timer=null;
    get("overview").hidden=true;
    delete get("work").dataset.screen;
    get("work").insertBefore(get("run"), get("runWarning"));
  }
  function render(state,stopped) {
    stop();
    summary=state.summary || {};
    if (state.phase==="start" || !state.connected) {
      get("currentAction").textContent=get("waitTime").textContent="";
      get("checkRows").replaceChildren();
      get("vehicleName").textContent=get("summaryContract").textContent=get("plate").textContent="";
      get("facts").replaceChildren();
    }
    if (stopped || !["done","partial"].includes(state.phase)) return;
    const partial=state.phase==="partial", review=state.ecm?.reviewFbt;
    layout(partial?"partial":review?"review":"complete",partial?"Settlement incomplete":review?"Settlement needs review":"Settlement complete");
    facts(state.ecm);
    if (!partial) reconcile(state,review);
  }
  return {begin,render,stop,event,stage,pause,resume};
})();
