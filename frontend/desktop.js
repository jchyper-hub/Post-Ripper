"use strict";

const pages = [...el("pages").children], pop = el("popup");
const systemDark = matchMedia("(prefers-color-scheme: dark)");
let options = {landing:"new",remember:true,maximise:true,confirmations:true,autoOpen:false,systemTheme:false};
let sessionTick, connectionLost=false;
let desktopState = {}, sessionUntil = 0, warningTimer, draft = null;
const usesDarkTheme = () => options.systemTheme ? systemDark.matches : el("theme").value === "dark";
systemDark.onchange = () => { paint(); themeIcon(); };
const safe=x=>String(x).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
const pair=(a,b,c='')=>'<div class="pair"><span>'+safe(a)+'</span><strong class="'+c+'">'+safe(b)+'</strong></div>';
function notify(title,detail='',type='',action=null){
 if(el('alerts').querySelector('.error')&&type!=='error')return;
 if(!type&&!options.confirmations)return;
 const t=document.createElement('div');t.className='toast '+type;
 t.innerHTML='<b>'+(type?'!':'✓')+'</b><div>'+safe(title)+(detail?'<small>'+safe(detail)+'</small>':'')+'</div><button class="plain">'+(action?'Reconnect':'×')+'</button>';
 t.querySelector('button').onclick=()=>{t.remove();if(action)action()};
 const bottom=el('start').getBoundingClientRect().bottom;
 el('alerts').style.bottom=phase==='done'?'100px':bottom>innerHeight-145?'auto':'15px';
 el('alerts').style.top=phase!=='done'&&bottom>innerHeight-145?'74px':'auto';
 if(phase==='done' && (innerHeight<720||innerWidth<930)){
 el('alerts').style.bottom='auto';el('alerts').style.top='74px';
 }
 el('alerts').replaceChildren(t);if(type!=='error')setTimeout(()=>t.remove(),type?6200:3000);
}
function popup(title,content,actions=[],wide=false){
 pop.classList.toggle('wide',wide);el('popTitle').textContent=title;el('popContent').innerHTML=content;
 el('popActions').replaceChildren();
 for(const [label,fn,primary] of actions){
  const b=document.createElement('button');b.textContent=label;b.className=primary?'primary':'';
  b.onclick=()=>{pop.close();if(fn)fn()};el('popActions').append(b)
 }
 if(!pop.open)pop.showModal();pop.scrollTop=0;
}
el('popX').onclick=()=>pop.close();

function accountKey(profile) {
  return JSON.stringify([profile?.environment,profile?.client_id,profile?.username]);
}
function retainDraft() {
  draft = {account:accountKey(desktopState.profile), inputs:fields.map(k=>el(k).value)};
}
function restoreDraft(state) {
  if (draft && draft.account === accountKey(state.profile) && state.phase === "start") {
    fields.forEach((k,i)=>el(k).value=draft.inputs[i]);
  }
  draft = null;
  el("alerts").replaceChildren();
}
function timeLeft() { return Math.max(0, Math.ceil((sessionUntil-Date.now())/60000)); }
function updateSession() {
  const minutes = timeLeft(), expired = desktopState.expired || (connected && !minutes);
  const low = connected && minutes > 0 && minutes <= 5;
  const label = connectionLost ? "Connection lost" : expired ? "Session expired" : !connected ? "Signed out" : low ? "Expires in "+minutes+" min" : "Connected";
  const username = connected ? desktopState.profile?.username || "" : "";
  el("session").dataset.state = expired || connectionLost ? "lost" : low ? "low" : connected ? "normal" : "";
  el("session").title = connected && !connectionLost ? username+" / "+minutes+" min remaining" : "Connection settings";
  el("connection").textContent = label;
  el("operator").textContent = username;
  el("connection").classList.toggle("ok",connected && !connectionLost && !low && !expired);
  el("connectionInfo").innerHTML = pair("Signed in as",username || "Signed out")+
    pair("Environment",desktopState.profile?.environment?.toUpperCase() || "Not selected")+
    pair("Session",connected && !connectionLost && minutes ? minutes+" min remaining" : label,low || expired ? "warningText":"")+
    (desktopState.profile ? '<button id="reconnect">Reconnect with saved login</button>' : "");
  if (el("reconnect")) el("reconnect").onclick = () => reconnect();
}
function scheduleExpiry(state) {
  clearTimeout(expiry);
  clearTimeout(sessionTick);
  clearTimeout(warningTimer);
  if (!state.connected) {
    if (state.expired) notify("Session expired","Reconnect to resume your work.","error",()=>reconnect());
    return;
  }
  function refreshTime() {
    if (!connected) return;
    if (!busy && !prefs.open) updateSession();
    sessionTick=setTimeout(refreshTime,30000);
  }
  sessionTick=setTimeout(refreshTime,30000);
  const remind = () => {
    updateSession();
    if (!busy && connected && timeLeft()) notify("Session expires in "+timeLeft()+" min","Reconnect to keep working.","warn",()=>reconnect());
  };
  warningTimer = setTimeout(remind,Math.max(0,sessionUntil-Date.now()-300000));
  function expire() {
    if (busy) expiry = setTimeout(expire,1000);
    else send("get_state");
  }
  expiry = setTimeout(expire,Math.max(0,sessionUntil-Date.now()+150));
}

async function reconnect(start=false) {
  if (busy) return;
  if (prefs.open) prefs.close();
  const reply = await send("reconnect");
  if (reply?.ok && connected && start && phase==="start") el("start").click();
  if (!reply?.ok) {
    el("alerts").replaceChildren();
    if (connected && !connectionLost) notify("Reconnection failed",reply?.error || "Check the saved login.","warn");
    else notify("Reconnection failed",reply?.error || "Check the connection and try again.","error",()=>reconnect());
  }
}
function warnBeforeStart() {
  if (connectionLost) {
    popup("Connection lost","<p>Reconnect before starting. Previous changes will not be replayed automatically.</p>",
      [["Cancel"],["Reconnect",()=>reconnect(),true]]);
    return true;
  }
  if (timeLeft()>5) return false;
  popup("Reconnect before starting?", "<p>The current session has "+timeLeft()+" minutes remaining. Your settlement details will be kept.</p>",
    [["Cancel"],...(timeLeft() ? [["Start anyway",()=>send("start",{inputs:Object.fromEntries(fields.map(k=>[k,el(k).value]))})]] : []),
     ["Reconnect and start",()=>reconnect(true),true]]);
  return true;
}

const paths=['M4 7h16M4 17h16M8 4v6M16 14v6','M12 3a9 9 0 1 0 9 9Q12 13 12 3Z','M4 5h6l2 3h9v12H4Z','M10 14l4-4M7 12l-2 2a4 4 0 0 0 6 6l3-3M17 12l2-2a4 4 0 0 0-6-6l-3 3','M2 12h5l3-8 4 16 3-8h5','M12 3l8 3v6q0 6-8 10Q4 18 4 12V6Z','M12 3a9 9 0 1 0 0 18 9 9 0 1 0 0-18M12 10v6M12 7v1'];
pages.forEach((page,i)=>{
 const b=document.createElement('button');b.className='plain';b.innerHTML=symbol(paths[i])+page.querySelector('h2').textContent;
 b.onclick=()=>openSettings(i);el('tabs').append(b)
});

function openSettings(i=0) {
  if (busy) return;
  updateSession();
  showDiagnostics();
  el("saveStatus").textContent="Changes save automatically";
  pages.forEach((page,n)=>{
    page.hidden=n!==i;
    const tab=el("tabs").children[n];
    if (n===i) tab.setAttribute("aria-current","page");
    else tab.removeAttribute("aria-current");
  });
  if (!prefs.open) prefs.showModal();
  el("pages").scrollTop=0;
}
el("session").onclick=()=>openSettings(3);
el("settings").onclick=()=>openSettings();
el("reportsFolder").onclick=async()=>{
  const reply=await send("reports_folder");
  if (!reply?.ok) el("saveStatus").textContent=reply?.error || "Unable to open reports.";
};
const toggles=["remember","maximise","confirmations","autoOpen"];
function syncDesktop(state) {
  desktopState=state;
  if (state.options) options=state.options;
  sessionUntil=state.connected ? Date.now()+state.expiresIn*1000 : 0;
  updateSession();
  for(const key of toggles) el(key).checked=options[key];
  el("landing").selectedIndex=options.landing==="quick"?1:0;
  const choice=options.systemTheme?"system":state.theme;
  for(const b of el("looks").children)b.setAttribute("aria-pressed",b.dataset.theme===choice);
  for(const b of el("swatches").children)b.setAttribute("aria-pressed",b.dataset.hex===state.accent);
  showDiagnostics();
}
async function saveOptions(changes) {
  const reply=await send("options",{options:{...options,...changes}});
  if (!reply?.ok) el("saveStatus").textContent=reply?.error||"Could not save preferences.";
  else saved();
  return !!reply?.ok;
}
function saved() {
  el("saveStatus").textContent="Settings saved";
  if (!prefs.open) notify("Settings saved");
}
for (const key of toggles) el(key).onchange=()=>saveOptions({[key]:el(key).checked});
el("landing").onchange=()=>saveOptions({landing:el("landing").selectedIndex?"quick":"new"});
async function theme(choice) {
  if (options.systemTheme !== (choice==="system") && !await saveOptions({systemTheme:choice==="system"})) return;
  if(choice!=="system"){
    el("theme").value=choice;
    await saveAppearance();
  } else {paint();themeIcon();}
}
for(const label of ['Light','Dark','System']){
 const b=document.createElement('button');b.dataset.theme=label.toLowerCase();b.innerHTML='<i></i>'+label;b.onclick=()=>theme(b.dataset.theme);el('looks').append(b);
}
el('mode').onclick=()=>theme(usesDarkTheme()?'light':'dark');
function accent(hex) {el("accent").value=hex;saveAppearance();}
for(const [name,hex] of Object.entries({'Electric blue':'#155be0',Ocean:'#087e99',Pine:'#15755d',Indigo:'#594abe',Berry:'#ac3765',Copper:'#ae561a'})){
 const b=document.createElement('button');b.style.background=hex;b.dataset.hex=hex;b.title=name;b.setAttribute('aria-label',name);b.onclick=()=>accent(hex);el('swatches').append(b)
}

function showDiagnostics() {
  const r=desktopState.report;
  el("diagSample").innerHTML=r ? pair("Run reference",r.reference || "Unavailable")+pair("Settlement",r.result)
    : "<p>No report for this session yet.</p>";
  el("viewReport").hidden=!r;
}
function showReport() {
  const r=desktopState.report;
  if (!r) return;
  const payroll=r.payroll, attempts=payroll?.attempts || [];
  let body=pair("Run reference",r.reference || "Unavailable")+pair("Settlement",r.result)+
    pair("Processing time",((r.processing_ms||0)/1000).toFixed(1)+" seconds")+
    pair("API requests",r.request_count||0)+pair("Settlement issues",r.issues);
  if(r.performance){
    const p=r.performance, seconds=ms=>(ms/1000).toFixed(1)+" s";
    body+="<h3>Performance</h3>"+pair("Lease budget reads",seconds(p.reads))+
      pair("Lease budget saves",seconds(p.saves))+pair("Pacing and cooldown (included)",seconds(p.wait))+
      pair("Response data",(p.bytes/1048576).toFixed(2)+" MiB")+
      pair("Compressed responses",p.gzip+" ("+((p.decoded-p.bytes)/1048576).toFixed(2)+" MiB saved)");
  }
  if(r.gst_basis?.length){
    body+="<h3>Lease GST before adjustment</h3>";
    for(const line of r.gst_basis){
      body+=pair(line.code+" / "+line.outcome,
        dollars(line.net)+" net, "+dollars(line.saved)+" GST, "+dollars(line.rounded)+" at 10%");
    }
  }
  if(payroll){
    body+="<h3>Payroll advice</h3>"+pair("Status",payroll.status)+
      pair("Verified Excel / PDF",(payroll.excel||0)+" / "+(payroll.pdf||0))+
      pair("Verification",payroll.verified?"Passed":"No verified export");
    if (payroll.periods?.length) {
      const day=x=>safe(x.split("-").reverse().join("/"));
      body+='<div class="ecmScroll"><table><tr><th>Effective dates</th><th>Pays</th><th>Pre-tax</th><th>Post-tax</th><th>Total</th></tr>'+
        payroll.periods.map(p=>"<tr><td>"+day(p.from)+" &ndash; "+day(p.through)+"</td><td>"+p.count+"</td><td>"+
          dollars(p.preTax)+"</td><td>"+dollars(p.postTax)+"</td><td>"+dollars(p.total)+"</td></tr>").join("")+"</table></div>";
    }
    for (const a of attempts) body+=pair(a.reason || a.status,(a.ms/1000).toFixed(1)+" seconds");
  }
  body+=pair("Outcome",(r.outcome||r.result).replaceAll("_"," "));
  popup("Settlement run report",body,[["Copy reference",async()=>{
    try {await navigator.clipboard.writeText(r.reference);notify("Run reference copied");}
    catch {notice("Select the run reference and press Ctrl+C.");}
  }],["Done",null,true]],true);
}
document.addEventListener("click",event=>{if(event.target.closest('[data-go="report"]'))showReport()});

function summaryView(status) {
  const final=status!=="pending",ok=status==="generated", plan=desktopState.ecm;
  const compact=final && !reviewFbt && !desktopState.summary?.incomplete && desktopState.summary?.gst!=="manual";
  el("work").classList.toggle("final",compact);
  el("recap").hidden=!final;
  if(!final)return;
  const method=!plan?"Settlement":plan?.operating?"Operating Cost":plan?.skip||"Statutory ECM";
  const count=el("payRows").rows.length;
  const action=reviewFbt?"Review first-year FBT":!ok?"Prepare payroll advice":
    (desktopState.summary?.incomplete || desktopState.summary?.gst==="manual")?"Review reconciliation":"None recorded";
  el("recap").innerHTML='<div class="row"><h2>Settlement summary</h2>'+
    (desktopState.runReference?'<button type="button" class="plain" data-go="report">View run report</button>':"")+
    (compact?'<button class="plain" type="button" id="showChecks">Show reconciliation</button>':"")+"</div>"+
    pair(method,!plan?"Recovered":plan?.applied?"Verified / "+plan.count+" billings":"ECM not required","okText")+
    pair("Payroll advice",ok?count+" Excel / "+count+" PDF":"Skipped",ok?"okText":"warningText")+
    pair("Outstanding actions",action,action==="None recorded"?"okText":"warningText");
  if(compact)el("showChecks").onclick=()=>{
    const hide=el("work").classList.toggle("final");
    el("showChecks").textContent=hide?"Show reconciliation":"Hide reconciliation";
  };
}
function payrollError(reply) {
  const error=reply.error || "Check the workbook before retrying.";
  const actions=[["Review later"]];
  if (/folder/i.test(error)) actions.push(["Change folder",async()=>{
    const result=await send("payroll_folder");
    if(result?.ok)payStatus.textContent="Output folder: "+el("payFolder").textContent+". Choose the original workbook to retry.";
  }]);
  actions.push(["Browse again",()=>generateAdvice(),true]);
  popup("Payroll advice needs attention","<p>"+safe(error)+"</p>"+
    (phase==="done"?"<p>Your settlement has been saved. Only the document step needs to be repeated.</p>":"")+
    (reply.reference?pair("Error reference",reply.reference):""),actions);
}
document.addEventListener("keydown",event=>{
  if (!event.ctrlKey || busy || document.querySelector("dialog[open]")) return;
  if (event.key===",") {event.preventDefault();openSettings();}
  if (event.key==="Enter" && phase==="start" && selected==="new" && connected) {
    event.preventDefault();el("start").click();
  }
});
send("get_state").then(()=>{if(options.landing==="quick")route("quick")});
