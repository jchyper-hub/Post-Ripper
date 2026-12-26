"use strict";
const settlementView = (() => {
  const get = id => document.getElementById(id);
  const node = (tag, text) => Object.assign(document.createElement(tag), {textContent:text});
  const paths = {
    clock:"M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 6v6l4 2",
    doc:"M5 3h10l4 4v14H5zM14 3v5h5M9 12h6m-6 4h6",
    cal:"M3 5h18v16H3zM7 3v4m10-4v4M3 10h18M7 14h2m4 0h2",
    lease:"M4 4h16v16H4zM4 9h16M4 14h16M10 9v11",
    car:"M3 17v3h3v-3m12 0v3h3v-3M2 17v-5l3-7h14l3 7v5zM3 10h18M5 14h2m10 0h2",
    money:"M20 6H5a2 2 0 0 1 0-4h13M3 4v15a2 2 0 0 0 2 2h15V6m0 5h-6v5h6",
    shield:"M12 2l9 4v6q-2 7-9 10-7-3-9-10V6zM8 12l3 3 5-6",
    hold:"M9 5v14M15 5v14",
    copy:"M8 8h12v13H8zM15 5V3H4v13h1", check:"M4 12l5 5L20 6", alert:"M12 6v8m0 4v.1",
    activity:"M2 12h5l3-8 4 16 3-8h5", arrow:"M9 6l6 6-6 6"
  };
  const icon = key => '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="'+paths[key]+'"/></svg>';
  const clock = ms => {
    const sec = Math.floor(ms/1000);
    return [Math.floor(sec/60),sec%60].map(v => String(v).padStart(2,"0")).join(":");
  };
  let summary = {}, timer, base = 0, since, waitingSince, waiting = "", completed = "", task = "", cooldown = 0;
  let recovering = false, intervention = false;
  let exporting=false, activityIcon="doc";
  const symbols={"Billing":"cal","Lease":"lease","Vehicle":"car","Registration Change event":"car",
    "Finance":"money","Finance payments":"money","Management fee":"money","Comprehensive insurance":"shield",
    "Payment variances":"lease","Employee contribution":"money","Complete":"shield"};

  function stageSummary(){
    const {name,complete,total,next,failed}=progress.processing();
    activityIcon=symbols[name] || "doc";
    get("stageCount").replaceChildren(node("b",complete+" of "+total)," stages complete");
    const upcoming=exporting && failed ? "Outstanding work" : next;
    get("nextStage").replaceChildren(...(upcoming ? ["Next  ",node("b",upcoming)] : []));
    const bar=get("stageMeter");
    bar.setAttribute("aria-valuemax",total);
    bar.setAttribute("aria-valuenow",complete);
    bar.firstElementChild.style.transform="scaleX("+complete/total+")";
  }

  function activityDetail(seconds){
    const first=summary.first?.split("-").reverse().join("/") || get("firstBilling").value;
    const facts=[
      summary.count && summary.count+" scheduled billings",
      first && "First billing · "+first,
      summary.cycle && "Pay frequency · "+summary.cycle,
      summary.term && "Lease term · "+summary.term+" months",
      summary.treatment && "FBT treatment · "+summary.treatment
    ].filter(Boolean);
    if(exporting){
      const lines=[task,"Using a copy of the original workbook",...facts,"Preparing advice from saved Lease amounts"];
      return lines[seconds%lines.length];
    }
    const saving=waiting.startsWith("Saving ");
    const budget=saving && /Lease budgets|ECM/.test(waiting);
    const reading=waiting.startsWith("Reading ");
    const response=budget?"Waiting for Catch-e to confirm the save":saving?"Awaiting save confirmation":reading?"Waiting for Catch-e to return the details":"Settlement processing is active";
    if(seconds===10 && budget)return "Larger Lease updates can take longer";
    if(seconds===20 && saving)return "Still waiting for Catch-e to confirm the save";
    if(seconds===30 && waiting)return "Keep Post Ripper open while this request is pending";
    const lines=[response];
    for(const fact of facts){
      lines.push(fact);
      if(lines.length===2 && budget)lines.push("Next check · saved Lease amounts");
      if(lines.length===4 && waiting)lines.push("Waiting for the Catch-e response");
    }
    lines.push(seconds>=30?"Keep Post Ripper open":"No action needed at this stage");
    if(seconds>=10 && budget)lines.push("Large schedules can take longer to save");
    return lines[seconds%lines.length];
  }
  function elapsed() {return base + (since == null ? 0 : performance.now()-since);}
  function tick() {
    const active = clock(elapsed());
    if (get("activeTime").textContent !== active) get("activeTime").textContent = active;
    const remaining = Math.max(0,Math.ceil((cooldown-performance.now())/1000));
    const seconds = Math.max(0,Math.floor((elapsed()-waitingSince)/1000));
    const action = intervention ? "Waiting for your decision" :
      remaining > 0 ? "Catch-e request limit reached" :
      exporting ? "Preparing payroll advice" :
      recovering ? "Checking whether Catch-e saved the adjustment" :
      waiting.startsWith("Saving ECM from billing") ? "Applying ECM adjustments" : completed || waiting || task;
    if (get("currentAction").textContent !== action) get("currentAction").textContent = action;
    // A save acknowledgement alone does not establish that the change was verified.
    const verified = /^(Verified |Lease GST already reconciled$|Checked [0-9]+ billing dates |Compared payment schedules |Calculated employee contributions )/.test(completed);
    const status = intervention ? "decision" : remaining > 0 ? "cooldown" :
      recovering || !completed ? "working" : verified ? "done" : "response";
    if (get("now").dataset.status !== status) get("now").dataset.status = status;
    const symbol=intervention?"hold":remaining>0?"clock":status==="done"?"check":activityIcon;
    const orbit=get("orbit");
    if(orbit.dataset.icon!==symbol){
      orbit.dataset.icon=symbol;
      orbit.innerHTML=icon(symbol);
    }
    const wait=get("waitTime");
    const text=intervention?"Review the open prompt to continue":remaining>0?"Resuming automatically in "+remaining+"s":
      !seconds && waiting.startsWith("Saving ECM from billing") ? waiting :
      !seconds && status==="done" ? "Verification complete" : activityDetail(seconds);
    if(wait.textContent!==text){
      wait.textContent=text;
      if(!matchMedia("(prefers-reduced-motion: reduce)").matches)
        wait.animate([{opacity:.5,transform:"translateY(2px)"},{opacity:1,transform:"none"}],{duration:120});
    }
    // Align the next refresh with the request and active clock boundaries.
    clearTimeout(timer);
    const untilChange=1000-(Math.max(0,elapsed()-waitingSince)%1000);
    timer=setTimeout(tick,Math.max(1,Math.ceil(Math.min(untilChange,1000-elapsed()%1000))));
  }
  function pause() {
    if (!timer || since == null) return;
    base = elapsed();
    since = null;
  }
  function intervene() {
    if (!timer) return;
    intervention = true;
    progress.pause(true);
    tick();
  }
  function resume() {
    if (timer && since == null) {
      since = performance.now();
      if (intervention) {
        intervention = false;
        progress.pause(false);
        completed = waiting = "";
        task = "Resuming settlement";
        tick();
      }
    }
  }
  function stage(message) {
    if (!timer) return;
    stageSummary();
    waitingSince = elapsed();
    cooldown = performance.now() + (message.cooldown || 0)*1000;
    task = message.ecmProgress || get("heading").textContent;
    completed = "";
    if (message.cooldown == null) {
      recovering = (message.stage || message) === "Recover variation";
      waiting = "";
    }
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
      ecm?.operating ? "ECM \u00b7 Operating" : ecm?.skip ? "Non-ECM" :
      ecm?.applied ? "ECM \u00b7 Statutory" : summary.treatment;
    get("treatment").hidden = !treatment;
    get("treatment").textContent = treatment || "";
    const interval = summary.cycle || ecm?.interval || "—";
    const money=v=>v!=null && Number.isFinite(Number(v)) ? dollars(v) : "—";
    const stats=[["Lease term",summary.term?summary.term+" months":"—"],
      ["Rental per pay",money(summary.rental)],["FBT treatment",treatment || "—"]];
    const live=get("liveFacts");
    live.replaceChildren(live.firstElementChild,...stats.map(([label,value])=>{
      const item=node("div","");
      item.className="pair";
      item.append(node("span",label),node("strong",value));
      return item;
    }));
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
      notify("Contract number copied");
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
        if (last && last.split===split && last.cost===r.cost && last.end+1===r.first) last.end=r.last;
        else groups.push({cost:r.cost,date:r.date,start:r.first,end:r.last,split,gross:r.contribution[2]});
      }
      const changes = plan.updates ?? groups.length;
      detail("ECM adjustments",review?"Review required":changes+(changes===1?" change verified":" changes verified"),
        plan.operating ? grid(["Effective date","Billings","Gross costs","Business","Private","Gross ECM"],
          groups.map(g=>[g.date,g.end-g.start+1,dollars(g.cost),plan.business+"%",plan.private+"%",dollars(g.gross)])) :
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
  function insurance() {return summary.insurance;}
  function begin(op) {
    if (op==="start") summary={};
    base=summary.activeMs || 0;
    since=performance.now();
    waitingSince=base;
    waiting=completed="";
    task=op==="start"?"Checking settlement details":"Resuming settlement";
    stageSummary();
    cooldown=0;
    intervention=recovering=false;
    layout("running","Processing settlement");
    facts();
    tick();
  }
  function payroll(message){
    if(!exporting){
      exporting=true;
      begin("payroll");
      document.querySelector("main").scrollTop=0;
    }
    task=message;
    waitingSince=elapsed();
    tick();
  }
  function endPayroll(state){
    if(!exporting)return;
    render(state);
  }
  function stop() {
    exporting=false;
    clearTimeout(timer);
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
  return {begin,render,stop,event,stage,pause,intervene,resume,insurance,payroll,endPayroll};
})();
