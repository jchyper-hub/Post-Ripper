const manualTools=(()=>{
  const get=id=>document.getElementById(id);
  const fmt=new Intl.NumberFormat('en-AU',{style:'currency',currency:'AUD'});
  const counts={Weekly:52,Fortnightly:26,Monthly:12};
  const glyph=path=>`<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${path}"/></svg>`;
  const copyIcon=glyph('M9 8h12v13H9zM15 4V3H3v13h2');
  const field=(id,title,money=false)=>`<label>${title}<span class="unit">${money?'<span>$</span>':''}<input id="${id}" autocomplete="off" inputmode="${money?'decimal':'numeric'}" placeholder="${money?'0.00':'Enter value'}"></span></label>`;
  const dateField=(id,title)=>`<div><label for="${id}">${title}</label><div class="date">
    <input id="${id}" autocomplete="off" inputmode="numeric" maxlength="10" placeholder="DD/MM/YYYY">
    <input type="date" tabindex="-1" aria-hidden="true"><button type="button" class="plain" aria-label="Choose ${title.toLowerCase()}">${glyph('M3 5h18v16H3zM7 3v4m10-4v4M3 10h18')}</button></div></div>`;
  const result=(id,label)=>`<strong id="${id}"></strong><button type="button" class="plain copy" data-copy="${id}" title="Copy ${label}" aria-label="Copy ${label}">${copyIcon}</button>`;
  const metric=(id,label,major=false)=>`<div class="metric ${major?'major':''}"><span>${label}</span>${result(id,label)}</div>`;
  const fbtRows=[['gutv','Grossed-up taxable value'],['fbt','FBT payable'],['rebate','Rebate'],['rebated','FBT after rebate']];
  const columns=[['','Selected period'],['Pay','Per pay'],['Annual','Annual']];
  let manualDays=false,year;
  function template(){
    return `<div class="row heading"><h1>ECM &amp; FBT</h1><button class="clearCalc">Clear</button></div>
      <p class="description">Estimate contributions, count days or split an amount across pays.</p>
      <div class="columns">
        <section class="box">
          <div class="row periodHeader"><h2>Calculation details</h2>
            <div><button id="prevFbt" class="plain" aria-label="Previous FBT year">${glyph('M15 6l-6 6 6 6')}</button>
            <small id="yearLabel"></small><button id="nextFbt" class="plain" aria-label="Next FBT year">${glyph('M9 6l6 6-6 6')}</button></div>
          </div>
          <div class="periodFields">
            ${dateField('startDate','Start date')}${dateField('endDate','End date')}
            ${field('days','Days held')}<div class="dayTools"><span id="daySource">Both dates included</span><button id="useDays" class="plain link" hidden>Use dates ↺</button></div>
            ${field('qValue','Taxable value',true)}
            <label>Pay frequency<select id="frequency">${Object.keys(counts).map(k=>`<option>${k}</option>`).join('')}</select></label>
          </div>
          <p class="problem" role="alert"></p>
        </section>
        <section class="box totals"><h2>Employee contribution</h2>
          ${metric('annual','Annual ECM')}${metric('daily','Daily ECM')}${metric('gross','ECM incl. GST')}${metric('net','ECM ex GST')}${metric('proRata','Pro-rata ECM',true)}
        </section>
      </div>
      <details class="box" id="splitSection"><summary>Split an amount</summary>
        <div class="columns"><div class="inputs">${field('share','ECM to collect',true)}${field('pays','Pays remaining')}
          <button id="useAmount" class="plain link">Use pro-rata ECM →</button></div>
          <div><h2>Per pay</h2>${metric('split','ECM incl. GST',true)}${metric('ex','ECM ex GST')}${metric('tax','GST')}</div>
        </div><p class="problem" role="alert"></p>
      </details>
      <details class="box" id="fbtSection"><summary>FBT estimate</summary>
        <table><thead><tr><th scope="col">Estimate</th>${columns.map(([id,title])=>`<th scope="col">${title}${id==='Pay'?'<small id="perFrequency"></small>':''}</th>`).join('')}</tr></thead>
        <tbody>${fbtRows.map(([id,label])=>`<tr><th scope="row">${label}</th>${columns.map(([suffix,title])=>`<td><span>${title}</span><div>${result(id+suffix,label+' / '+title)}</div></td>`).join('')}</tr>`).join('')}</tbody></table>
        <p class="note" id="basisNote"></p>
        <h2>Spread selected period over remaining pays</h2>
        <div class="columns">${field('fbtPays','Pays remaining')}<div>${metric('remainingFbt','FBT per remaining pay')}${metric('remainingRebated','After rebate per pay',true)}</div></div>
        <p class="problem" role="alert"></p>
        <p class="note">Workbook factors · 2.0802 gross-up, 47% FBT and a 47% rebate. The amount after rebate is 53% of FBT.</p>
      </details>
      <p class="note foot">Manual estimate · Annual ECM uses 20% and a 365-day year. Figures are displayed to cents.</p>`;
  }

  function parseDate(text){
    const match=/^(\d{2})(\/?)(\d{2})\2(\d{2}|\d{4})$/.exec(text);
    if(!match)return null;
    const d=+match[1],m=+match[3],y=+match[4]+(match[4].length===2?2000:0);
    const value=new Date(Date.UTC(y,m-1,d));
    if(y<1000 || value.getUTCFullYear()!==y || value.getUTCMonth()!==m-1 || value.getUTCDate()!==d)return null;
    return value;
  }
  const formatted=date=>date.toISOString().slice(0,10).split('-').reverse().join('/');
  function setYear(start,soft=false){
    year=start;
    for(const [id,value] of [['startDate',`01/04/${year}`],['endDate',`31/03/${year+1}`]]){
      get(id).value=value;
      get(id).classList.toggle('suggested',soft);
    }
    manualDays=false;
    update();
  }
  function bindDate(id){
    const input=get(id), picker=input.nextElementSibling, button=picker.nextElementSibling;
    input.onfocus=()=>{input.classList.remove('suggested');input.select()};
    input.onclick=()=>input.select();
    input.onblur=()=>{
      const date=parseDate(input.value);
      if(date)input.value=formatted(date);
      update();
    };
    button.onclick=()=>{
      const date=parseDate(input.value);
      picker.value=date?date.toISOString().slice(0,10):'';
      input.classList.remove('suggested');
      picker.showPicker();
    };
    picker.onchange=()=>{
      input.value=picker.value.split('-').reverse().join('/');
      manualDays=false;
      update();
      input.focus();
    };
  }
  function num(id,integer=false){
    const input=get(id), value=input.value.trim();
    if(!value)return null;
    const raw=integer?value:value.replace(/^\$/,'');
    const x=Number(raw.replace(/,/g,''));
    if(!/^(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d*)?$|^\.\d+$/.test(raw)||!Number.isFinite(x)||x<0||(integer&&(!Number.isSafeInteger(x)||x===0))){
      input.setAttribute('aria-invalid','true');
      return null;
    }
    return x;
  }
  function show(id,value){
    const target=get(id),button=target.nextElementSibling,valid=Number.isFinite(value);
    target.textContent=valid?fmt.format(value):'—';
    button.disabled=!valid;
    button.dataset.value=valid?target.textContent.replace(/[$,]/g,''):'';
  }
  function update(){
    const page=get('quickPage');
    page.querySelectorAll('[aria-invalid]').forEach(x=>x.removeAttribute('aria-invalid'));
    const start=parseDate(get('startDate').value),end=parseDate(get('endDate').value);
    const valid=start && end && end>=start;
    if(start)year=start.getUTCFullYear()-(start.getUTCMonth()<3?1:0);
    get('yearLabel').textContent=`FBT ${year}–${String(year+1).slice(-2)}`;
    get('prevFbt').disabled=year<=1000;
    get('nextFbt').disabled=year>=9998;
    if(!manualDays){
      get('days').value=valid?(end-start)/86400000+1:'';
      if(!start)get('startDate').setAttribute('aria-invalid','true');
      if(!end || (start && end<start))get('endDate').setAttribute('aria-invalid','true');
    }
    get('daySource').textContent=manualDays?'Manual entry':'Both dates included';
    get('useDays').hidden=!manualDays;
    const days=num('days',true),v=num('qValue'),frequency=get('frequency').value,count=counts[frequency];
    const annual=v==null?null:v*.2,gross=annual==null?null:annual/count,daily=annual==null?null:annual/365;
    get('gross').previousElementSibling.textContent=frequency+' incl. GST';
    get('net').previousElementSibling.textContent=frequency+' ex GST';
    show('annual',annual);show('daily',daily);show('gross',gross);show('net',gross==null?null:gross/1.1);
    const pro=days && daily!=null?days*daily:null;
    get('useAmount').disabled=pro==null;
    show('proRata',pro);
    const t=num('share'),p=num('pays',true),split=t!=null&&p?t/p:null;
    show('split',split);show('ex',split==null?null:split/1.1);show('tax',split==null?null:split-split/1.1);

    get('perFrequency').textContent=frequency;
    const held=days?days+(days===1?' day held':' days held'):'Days held';
    get('basisNote').textContent=held+'. Standard '+frequency.toLowerCase()+' amounts use '+count+' pays per year.';
    const remaining=num('fbtPays',true);
    for(const [suffix,base] of [['',pro],['Pay',gross],['Annual',annual]]){
      const gutv=base==null?null:base*2.0802,fbt=gutv==null?null:gutv*.47;
      show('gutv'+suffix,gutv);show('fbt'+suffix,fbt);
      show('rebate'+suffix,fbt==null?null:fbt*.47);
      show('rebated'+suffix,fbt==null?null:fbt*.53);
      if(!suffix){
        show('remainingFbt',remaining && fbt!=null?fbt/remaining:null);
        show('remainingRebated',remaining && fbt!=null?fbt*.53/remaining:null);
      }
    }
    for(const box of page.querySelectorAll('.box:has(.problem)')){
      const bad=box.querySelector('[aria-invalid=true]');
      box.querySelector('.problem').textContent=!bad?'':bad.closest('.date')?
        (!start||!end?'Enter a valid date as DD/MM/YYYY.':'End date must be on or after start date.'):
        ['pays','days','fbtPays'].includes(bad.id)?'Enter a positive whole number of days or pays.':'Enter a valid non-negative amount.';
    }
  }
  function clear(){
    const page=get('quickPage'),today=new Date();
    page.querySelectorAll('input').forEach(x=>x.value='');
    page.querySelectorAll('details').forEach(d=>d.open=false);
    get('frequency').value='Fortnightly';
    setYear(today.getFullYear()-(today.getMonth()<3?1:0),true);
  }
  function init(){
    const page=document.createElement('section');
    page.id='quickPage';page.hidden=true;page.innerHTML=template();
    get('manual').append(page);
    bindDate('startDate');bindDate('endDate');
    page.querySelector('.clearCalc').onclick=clear;
    get('prevFbt').onclick=()=>setYear(year-1);
    get('nextFbt').onclick=()=>setYear(year+1);
    page.oninput=({target})=>{
      if(target.id==='days')manualDays=true;
      if(target.closest('.date'))manualDays=false;
      update();
    };
    get('useDays').onclick=()=>{manualDays=false;update()};
    get('useAmount').onclick=()=>{get('share').value=get('proRata').nextElementSibling.dataset.value;update()};
    page.onclick=async e=>{
      const button=e.target.closest('[data-copy]');if(!button)return;
      try{await navigator.clipboard.writeText(button.dataset.value);button.innerHTML=glyph('m5 12 5 5 9-10');setTimeout(()=>button.innerHTML=copyIcon,1200)}
      catch{window.getSelection().selectAllChildren(get(button.dataset.copy));button.title='Press Ctrl+C'}
    };
    clear();
  }
  return {init,clear};
})();
