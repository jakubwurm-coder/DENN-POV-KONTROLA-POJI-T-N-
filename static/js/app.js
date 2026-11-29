let state={results:[],summary:{},sources:{},running:false,progress:{percent:0,phase:'Připraveno',eta_seconds:0}};
let activeFilter='ATTENTION';
let sessionCheckStarted=false;
let initialStateLoaded=false;

const $=id=>document.getElementById(id);

const filterNames={
  'VŠE':'Všechna vozidla','ACTIVE':'Aktivní ke kontrole','OK_TOTAL':'Pojištění v pořádku','OK_UNIQA':'Pojištění nalezeno','OK_ALLIANZ':'Pojištění nalezeno','MISSING':'Chybí pojištění','ABSENT_INSURED':'Nepřítomné, ale pojištěno','ABSENT_UNINSURED':'Nepřítomné, ale nepojištěno','DEPOSIT':'Nepojištěno, ale depozit','DEPOSIT_INSURED':'Depozit, ale pojištěno','SOLD_UNIQA':'Prodané, ale pojištěno','EXTRA_UNIQA':'Pojištění navíc','UNWANTED_INSURANCE':'Pojištění navíc'
};

function esc(v){return String(v??'').replace(/[&<>'\"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','\"':'&quot;'}[c]));}
function displaySpz(r){return (r.spz_tir||r.spz_uniqa||'').trim();}
function resultKey(r){const vin=(r.vin||'').trim().toUpperCase();const spz=displaySpz(r).toUpperCase();return vin||('SPZ:'+spz);}
const redInsuranceStatuses=['NEPŘÍTOMNÉ, ALE POJIŠTĚNÉ','PRODANÉ, ALE POJIŠTĚNÉ','NAVÍC V UNIQA','NAVÍC V ALLIANZ','DEPOZIT, ALE POJIŠTĚNÉ'];
function isRedInsuranceStatus(r){
  return redInsuranceStatuses.includes(String(r.status_raw||'').toUpperCase());
}
function isManualOk(r){return isUnusual(r)&&['RUČNĚ OK','V POŘÁDKU'].includes(String(r.workflow_status||'').toUpperCase());}
function isFollowup(r){return isUnusual(r)&&['VYŘEŠENO','K DOŘEŠENÍ'].includes(String(r.workflow_status||'').toUpperCase());}
function workflowLabel(r){return isManualOk(r)?'RUČNĚ OK':isFollowup(r)?'K DOŘEŠENÍ':needsAttention(r)?'Nové':'—';}
function workflowTime(value){const text=String(value||'');if(/^\d{2}\.\d{2}\.\d{4}(?:\s|$)/.test(text))return text;const date=new Date(text);return text&&!Number.isNaN(date.getTime())?date.toLocaleString('cs-CZ',{timeZone:'Europe/Prague'}):text;}
function fetchedDate(value){const text=String(value||'');if(/^\d{2}\.\d{2}\.\d{4}(?:\s|$)/.test(text))return text.slice(0,10);const date=new Date(text);return text&&!Number.isNaN(date.getTime())?date.toLocaleDateString('cs-CZ',{timeZone:'Europe/Prague'}):text;}
function workflowCredit(r){return r.workflow_status?'Účet: '+(r.workflow_updated_by||'autor nezaznamenán')+' · '+(workflowTime(r.workflow_updated_at)||'čas potvrzení nezaznamenán'):'';}
function badgeClass(r){
  const raw=String(r.status_raw||'').toUpperCase();
  const workflow=String(r.workflow_status||'').toUpperCase();
  if(isManualOk(r)) return 'badge-ok';
  if(isFollowup(r)) return 'badge-warning';
  if(isUnusual(r)) return 'badge-missing';
  if(isRedInsuranceStatus(r)) return 'badge-missing';
  return ({'OK':'badge-ok','CHYBÍ V UNIQA':'badge-missing','NEPŘÍTOMNÉ, ALE POJIŠTĚNÉ':'badge-error','NEPŘÍTOMNÉ, ALE NEPOJIŠTĚNÉ':'badge-ok','NEPOJIŠTĚNO, ALE DEPOZIT':'badge-ok','DEPOZIT, ALE POJIŠTĚNÉ':'badge-error','PRODANÉ, ALE POJIŠTĚNÉ':'badge-sold','NAVÍC V UNIQA':'badge-extra','NAVÍC V ALLIANZ':'badge-extra','SPZ NESOUHLASÍ':'badge-warning','NELZE OVĚŘIT':'badge-error'}[r.status_raw]||'badge-error');
}
function visibleSystemText(value){
  return String(value??'');
}

function rowBadgeClass(r){
  const raw=String(r.status_raw||'').toUpperCase();
  const workflow=String(r.workflow_status||'').toUpperCase();
  const forceExtraRed=(activeFilter==='EXTRA_UNIQA'||activeFilter==='UNWANTED_INSURANCE')
    && (raw==='NEPŘÍTOMNÉ, ALE POJIŠTĚNÉ'||raw==='NAVÍC V UNIQA'||raw==='NAVÍC V ALLIANZ'||raw==='DEPOZIT, ALE POJIŠTĚNÉ')
    && !isFollowup(r)&&!isManualOk(r);
  return forceExtraRed?'badge-missing':badgeClass(r);
}

function rowPriority(r){
  if(needsAttention(r)) return 0;
  if(isResolvedUnusual(r)) return 1;
  if(['OK','NEPŘÍTOMNÉ, ALE NEPOJIŠTĚNÉ','NEPOJIŠTĚNO, ALE DEPOZIT'].includes(String(r.status_raw||'').toUpperCase())) return 2;
  return 3;
}

function source(name,prefix){
  const s=state.sources[name]||{};
  $(prefix+'Dot').className='status-dot '+(s.state||'idle');
  const detail=s.detail?(' · '+visibleSystemText(s.detail)):'';
  $(prefix+'Status').textContent=visibleSystemText(s.status||'Zatím nenačteno')+detail;
  $(prefix+'Detail').textContent='';
}

function hideSources(){const section=$('sourceSection');if(section)section.hidden=true;const btn=$('navSources');if(btn)btn.classList.remove('active');}
function hideBreakdown(){const section=$('breakdownSection');if(section)section.hidden=true;}
function hideData(){const section=$('dataSection');if(section)section.hidden=true;}
function hideChanges(){const section=$('changesSection');if(section)section.hidden=true;const btn=$('navChanges');if(btn)btn.classList.remove('active');}
function hideManualHistory(){const section=$('manualHistorySection');if(section)section.hidden=true;const btn=$('navManualHistory');if(btn)btn.classList.remove('active');}
function hideHowItWorks(){const section=$('howItWorksSection');if(section)section.hidden=true;const btn=$('navHowItWorks');if(btn)btn.classList.remove('active');}
function showHowItWorks(){
  hideSources();hideBreakdown();hideChanges();hideManualHistory();hideData();
  const section=$('howItWorksSection');if(!section)return;
  section.hidden=false;
  document.querySelectorAll('.nav-item').forEach(x=>x.classList.remove('active'));
  const nav=$('navHowItWorks');if(nav)nav.classList.add('active');
  section.scrollIntoView({behavior:'smooth',block:'start'});
}
function showData(){hideChanges();hideManualHistory();hideHowItWorks();const section=$('dataSection');if(!section)return;section.dataset.userOpened='1';section.hidden=false;section.scrollIntoView({behavior:'smooth',block:'start'});}
function showChanges(){
  hideSources();hideBreakdown();hideManualHistory();hideHowItWorks();hideData();
  const section=$('changesSection');if(!section)return;
  section.hidden=false;
  document.querySelectorAll('.nav-item').forEach(x=>x.classList.remove('active'));
  const nav=$('navOthers');if(nav)nav.classList.add('active');
  renderChanges();
  section.scrollIntoView({behavior:'smooth',block:'start'});
}
function showSources(){
  const section=$('sourceSection');if(!section)return;
  hideBreakdown();hideChanges();hideManualHistory();hideHowItWorks();hideData();
  section.hidden=false;
  document.querySelectorAll('.nav-item').forEach(x=>x.classList.remove('active'));
  const nav=$('navOthers');if(nav)nav.classList.add('active');
  section.scrollIntoView({behavior:'smooth',block:'start'});
}
function showBreakdown(){
  const section=$('breakdownSection');if(!section)return;
  hideSources();hideChanges();hideManualHistory();hideHowItWorks();hideData();
  section.hidden=false;
  document.querySelectorAll('.nav-item').forEach(x=>x.classList.remove('active'));
  const nav=$('navOverview');if(nav)nav.classList.add('active');
  section.scrollIntoView({behavior:'smooth',block:'start'});
}

async function showManualHistory(){
  hideSources();hideBreakdown();hideChanges();hideHowItWorks();hideData();
  const section=$('manualHistorySection');if(!section)return;
  section.hidden=false;
  document.querySelectorAll('.nav-item').forEach(x=>x.classList.remove('active'));
  const nav=$('navOthers');if(nav)nav.classList.add('active');
  section.scrollIntoView({behavior:'smooth',block:'start'});
  const body=$('manualHistoryRows');
  if(body)body.innerHTML='<tr class="empty-row"><td colspan="6" class="empty">Načítám historii…</td></tr>';
  try{
    const r=await fetch('/api/manual-history?limit=500',{cache:'no-store'});
    const d=await r.json();
    const items=Array.isArray(d.history)?d.history:[];
    if($('manualHistoryFooter'))$('manualHistoryFooter').textContent='Záznamů: '+items.length;
    if(!body)return;
    if(!items.length){
      body.innerHTML='<tr class="empty-row"><td colspan="6" class="empty">Zatím nejsou uložené žádné ruční změny.</td></tr>';
      return;
    }
    body.innerHTML=items.map(x=>{
      const status=['VYŘEŠENO','K DOŘEŠENÍ'].includes(x.new_workflow_status)?'K DOŘEŠENÍ':['RUČNĚ OK','V POŘÁDKU'].includes(x.new_workflow_status)?'RUČNĚ OK':x.new_workflow_status||'Původní status';
      const note=(x.new_note||'') || ((x.old_note||'')?'Poznámka odstraněna':'—');
      return '<tr><td>'+esc(x.changed_at||'—')+'<span class="note-indicator">'+esc(x.changed_by||'Autor nezaznamenán')+'</span></td><td>'+esc(x.vin||x.vehicle_key||'—')+'</td><td>'+esc(x.spz||'—')+'</td><td>'+esc(visibleSystemText(x.original_status||'—'))+'</td><td><span class="status-badge '+(status==='RUČNĚ OK'?'badge-ok':'badge-warning')+'">'+esc(status)+'</span></td><td>'+esc(note)+'</td></tr>';
    }).join('');
  }catch(e){
    if(body)body.innerHTML='<tr class="empty-row"><td colspan="6" class="empty">Historii se nepodařilo načíst.</td></tr>';
  }
}

const unusualStatuses=['CHYBÍ V UNIQA','NEPŘÍTOMNÉ, ALE POJIŠTĚNÉ','PRODANÉ, ALE POJIŠTĚNÉ','NAVÍC V UNIQA','NAVÍC V ALLIANZ','DEPOZIT, ALE POJIŠTĚNÉ','SPZ NESOUHLASÍ','DVOJÍ POJIŠTĚNÍ','NELZE OVĚŘIT'];
function isUnusual(r){
  return unusualStatuses.includes(String(r.status_raw||r.status||'').toUpperCase());
}
function needsAttention(r){
  const raw=String(r.status_raw||'').toUpperCase();
  const workflow=String(r.workflow_status||'').toUpperCase();
  return isUnusual(r)&&!isFollowup(r)&&!isManualOk(r);
}
function isResolvedUnusual(r){
  return isFollowup(r);
}
function resultLabel(r){
  return insuranceState(r)==='INSURED'?'Pojištěno':insuranceState(r)==='UNINSURED'?'Nepojištěno':'Nelze ověřit';
}
// Coverage is independent of purchase dates, vehicle state and manual approval.
function insuranceState(r){
  const raw=String(r.status_raw||'').toUpperCase();
  if(['OK','SPZ NESOUHLASÍ','DVOJÍ POJIŠTĚNÍ',...redInsuranceStatuses].includes(raw))return 'INSURED';
  if(['CHYBÍ V UNIQA','NEPŘÍTOMNÉ, ALE NEPOJIŠTĚNÉ','NEPOJIŠTĚNO, ALE DEPOZIT','PRODANÉ, NEPOJIŠTĚNÉ','MIMO POV'].includes(raw))return 'UNINSURED';
  return 'UNKNOWN';
}
filterNames.INSURED='Pojištěno';
filterNames.UNINSURED='Nepojištěno';
filterNames.UNKNOWN='Nelze ověřit';
filterNames.ATTENTION='Aktuální k řešení';
filterNames.OPEN='Aktuální k řešení';
filterNames.RESOLVED='K dořešení';
filterNames.MANUAL_OK='Ručně OK';
function actionGroup(r){
  if(isManualOk(r))return 'OK';
  if(isFollowup(r))return 'REVIEW';
  const raw=String(r.status_raw||r.status||'').toUpperCase();
  if(raw==='CHYBÍ V UNIQA')return 'INSURE';
  if(['NEPŘÍTOMNÉ, ALE POJIŠTĚNÉ','PRODANÉ, ALE POJIŠTĚNÉ','DEPOZIT, ALE POJIŠTĚNÉ'].includes(raw))return 'CANCEL';
  if(['OK','NEPŘÍTOMNÉ, ALE NEPOJIŠTĚNÉ','NEPOJIŠTĚNO, ALE DEPOZIT','PRODANÉ, NEPOJIŠTĚNÉ'].includes(raw))return 'OK';
  if(raw==='MIMO POV')return 'OUTSIDE';
  return 'REVIEW';
}
const actionLabels={OK:'V pořádku',INSURE:'Pojistit',CANCEL:'Odpojistit',REVIEW:'K prověření',OUTSIDE:'Mimo POV'};
const actionReasons={'CHYBÍ V UNIQA':'Chybí pojištění','NEPŘÍTOMNÉ, ALE POJIŠTĚNÉ':'Nepřítomné','PRODANÉ, ALE POJIŠTĚNÉ':'Prodáno','DEPOZIT, ALE POJIŠTĚNÉ':'Depozit','NAVÍC V UNIQA':'Nestandardní evidence · UNIQA','NAVÍC V ALLIANZ':'Nestandardní evidence · Allianz','SPZ NESOUHLASÍ':'Nesoulad SPZ','DVOJÍ POJIŠTĚNÍ':'Dvojí pojištění','NELZE OVĚŘIT':'Nelze ověřit','NEPŘÍTOMNÉ, ALE NEPOJIŠTĚNÉ':'Nepřítomné','NEPOJIŠTĚNO, ALE DEPOZIT':'Depozit'};
function shortReason(r){return actionReasons[String(r.status_raw||r.status||'').toUpperCase()]|| (actionGroup(r)==='REVIEW'?'Nestandardní výsledek':'');}
for(const [key,label] of Object.entries(actionLabels))filterNames['ACTION_'+key]=label;
function matches(r){
  if(activeFilter.startsWith('ACTION_'))return actionGroup(r)===activeFilter.slice(7);
  if(activeFilter==='VŠE')return true;
  if(['INSURED','UNINSURED','UNKNOWN'].includes(activeFilter))return insuranceState(r)===activeFilter;
  if(activeFilter==='ATTENTION')return needsAttention(r);
  if(activeFilter==='OPEN')return needsAttention(r);
  if(activeFilter==='RESOLVED')return isFollowup(r);
  if(activeFilter==='MANUAL_OK')return isManualOk(r);
  if(activeFilter==='ACTIVE'&&typeof r.pov_active==='boolean')return r.pov_active;
  if(activeFilter==='ACTIVE')return ['OK','CHYBÍ V UNIQA','NEPŘÍTOMNÉ, ALE POJIŠTĚNÉ','NEPŘÍTOMNÉ, ALE NEPOJIŠTĚNÉ','SPZ NESOUHLASÍ','NELZE OVĚŘIT'].includes(r.status_raw);
  if(activeFilter==='OK_TOTAL'){
    const raw=String(r.status_raw||'').toUpperCase();
    const workflow=String(r.workflow_status||'').toUpperCase();
    return raw==='OK';
  }
  if(activeFilter==='OK_UNIQA')return r.status_raw==='OK'&&r.pojistovna==='UNIQA';
  if(activeFilter==='OK_ALLIANZ')return r.status_raw==='OK'&&r.pojistovna==='ALLIANZ';
  if(activeFilter==='MISSING')return r.status_raw==='CHYBÍ V UNIQA';
  if(activeFilter==='ABSENT_INSURED')return r.status_raw==='NEPŘÍTOMNÉ, ALE POJIŠTĚNÉ';
  if(activeFilter==='ABSENT_UNINSURED')return r.status_raw==='NEPŘÍTOMNÉ, ALE NEPOJIŠTĚNÉ';
  if(activeFilter==='DEPOSIT')return r.status_raw==='NEPOJIŠTĚNO, ALE DEPOZIT';
  if(activeFilter==='DEPOSIT_INSURED')return r.status_raw==='DEPOZIT, ALE POJIŠTĚNÉ';
  if(activeFilter==='SOLD_UNIQA')return r.status_raw==='PRODANÉ, ALE POJIŠTĚNÉ';
  if(activeFilter==='EXTRA_UNIQA'){
    return ['NAVÍC V UNIQA','NAVÍC V ALLIANZ'].includes(r.status_raw);
  }
  if(activeFilter==='UNWANTED_INSURANCE'){
    return ['NAVÍC V UNIQA','NAVÍC V ALLIANZ','NEPŘÍTOMNÉ, ALE POJIŠTĚNÉ','PRODANÉ, ALE POJIŠTĚNÉ','DEPOZIT, ALE POJIŠTĚNÉ'].includes(r.status_raw);
  }
  if(activeFilter==='DOUBLE_INSURED')return r.status_raw==='DVOJÍ POJIŠTĚNÍ';
  return false;
}

function renderActiveFilter(){const box=$('activeFilter');if(['VŠE','ATTENTION'].includes(activeFilter)){box.hidden=true;return;}$('activeFilterLabel').textContent=filterNames[activeFilter]||activeFilter;box.hidden=false;}

function renderRows(){
  renderActiveFilter();
  document.querySelectorAll('.view-switch button').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.filter===activeFilter)));
  $('clearBtn').hidden=!$('search').value;


  if(!sessionCheckStarted&&!state.running){
    $('footerRight').textContent='Zobrazeno: 0 z 0';
    $('rows').innerHTML='<tr class="empty-row"><td colspan="3" class="empty">Nejdříve spusťte aktuální kontrolu pojištění.</td></tr>';
    return;
  }

  if(state.running||(sessionCheckStarted&&!state.error&&!state.running&&!!state.finished_at&&connectionVisualPercent<100)){
    $('footerRight').textContent='Zobrazeno: 0 z 0';
    $('rows').innerHTML='<tr class="empty-row"><td colspan="3" class="empty">Kontrola právě probíhá. Výsledky se zobrazí až po jejím dokončení na 100 %.</td></tr>';
    return;
  }

  if(state.error&&!state.results.length){
    $('footerRight').textContent='Výsledek není k dispozici';
    $('rows').innerHTML='<tr class="empty-row"><td colspan="3" class="empty">Kontrola se nezdařila. Hodnota 0 není výsledkem kontroly. Spusťte ji znovu po obnovení spojení.</td></tr>';
    return;
  }

  const q=$('search').value.trim().toUpperCase();
  const rows=state.results
    .filter(r=>matches(r)&&(!q||Object.values(r).join(' ').toUpperCase().includes(q)||[r.vin,r.spz_tir,r.spz_uniqa].some(v=>String(v||'').replace(/[^A-Z0-9]/gi,'').toUpperCase().includes(q.replace(/[^A-Z0-9]/g,'')))))
    .sort((a,b)=>{
      const order={INSURE:0,CANCEL:1,REVIEW:2,OK:3,OUTSIDE:4}; const priority=order[actionGroup(a)]-order[actionGroup(b)];
      if(priority!==0)return priority;
      return String(displaySpz(a)||a.vin||'').localeCompare(String(displaySpz(b)||b.vin||''),'cs',{numeric:true,sensitivity:'base'});
    });
  $('footerRight').textContent='Zobrazeno: '+rows.length+' z '+state.results.length;
  if(!rows.length){
    const emptyMessage=activeFilter==='ATTENTION'&&!q?'Žádné aktuální případy k řešení. Případy k dořešení najdete v oranžovém přehledu.':activeFilter==='OPEN'&&!q?'Žádné otevřené případy.':'Žádná vozidla pro zvolené hledání nebo filtr.';
    $('rows').innerHTML=`<tr class="empty-row"><td colspan="3" class="empty">${emptyMessage}</td></tr>`;
    return;
  }
  $('rows').innerHTML=rows.map(r=>{
    const index=state.results.indexOf(r);
    const badge=badgeClass(r);
    const vehicle=(r.vozidlo||[r.znacka,r.model].filter(Boolean).join(' ')||r.obchodni_oznaceni||r.tovarni_znacka||'').trim();
    const workflow=workflowLabel(r);
    const workflowClass=isManualOk(r)?'badge-ok':isFollowup(r)?'badge-warning':needsAttention(r)?'badge-missing':'badge-neutral';
    const rowClass=needsAttention(r)?'problem-row':isFollowup(r)?'resolved-unusual-row':isManualOk(r)?'manual-ok-row':'';
    const group=actionGroup(r);
    const color={INSURE:'badge-missing',CANCEL:'badge-warning',REVIEW:'badge-warning',OK:'badge-ok',OUTSIDE:'badge-neutral'}[group];
    return `<tr class="${rowClass}" data-index="${index}"><td><button class="vehicle-open" type="button" data-index="${index}">${esc(displaySpz(r)||r.vin||'Bez identifikátoru')}</button><span style="display:inline-block;margin-left:8px;font-size:12px;opacity:.8;white-space:nowrap" title="Interní číslo vozidla v TIRBazar">${esc(r.cislo_vozidla||'—')}</span>${vehicle?'<span class="vehicle-name">'+esc(vehicle)+'</span>':''}</td><td><span class="status-badge ${color}">${esc(actionLabels[group])}</span>${shortReason(r)?'<span class="note-indicator">'+esc(shortReason(r))+'</span>':''}</td><td>${isFollowup(r)?'<span class="status-badge badge-warning">K dořešení</span>':isManualOk(r)?'<span class="status-badge badge-ok">Ručně OK</span>':'—'}${r.note?'<span class="note-indicator">Poznámka</span>':''}</td></tr>`;
  }).join('');
  document.querySelectorAll('.vehicle-open').forEach(button=>button.addEventListener('click',event=>{event.stopPropagation();showDetail(state.results[Number(button.dataset.index)]);}));
  document.querySelectorAll('#rows tr[data-index]').forEach(tr=>tr.addEventListener('click',()=>showDetail(state.results[Number(tr.dataset.index)])));
}

function primaryIssueCounts(){
  const s=state.summary||{};
  const missing=Number(s.missing)||0;
  const absent=Number(s.absent_insured)||0;
  const sold=Number(s.sold_uniqa)||0;
  const extra=Number(s.extra_uniqa)||0;
  const depositInsured=categoryBreakdown('DEPOZIT, ALE POJIŠTĚNÉ').open;
  return {missing,absent,sold,extra,depositInsured,unwanted:absent+sold+extra+depositInsured,total:missing+absent+sold+extra+depositInsured};
}

function categoryBreakdown(rawStatus){
  const statuses=(Array.isArray(rawStatus)?rawStatus:[rawStatus]).map(v=>String(v).toUpperCase());
  const rows=(state.results||[]).filter(r=>statuses.includes(String(r.status_raw||'').toUpperCase()));
  const isResolved=r=>isFollowup(r)||isManualOk(r);
  const resolved=rows.filter(isResolved).length;
  return {total:rows.length,resolved,open:Math.max(0,rows.length-resolved)};
}

function setStatusCard(cardId,textId,ok,okText,badText){
  const card=$(cardId), textEl=$(textId);
  if(!card||!textEl)return;
  card.classList.toggle('status-ok',ok);
  card.classList.toggle('status-problem',!ok);
  textEl.textContent=ok?okText:badText;
}

let connectionVisualPercent=0;

let checkActivity=[];
let checkActivityKey='';
let progressMotionOverride=null;
function progressMotionEnabled(){
  if(typeof progressMotionOverride==='boolean')return progressMotionOverride;
  try{const stored=localStorage.getItem('povProgressMotion');if(stored==='on'||stored==='off')return stored==='on';}catch(e){}
  // The user explicitly enabled activity animation for this panel. Other UI
  // animations retain the system preference; this panel can be opted out below.
  return true;
}
function toggleProgressMotion(){
  progressMotionOverride=!progressMotionEnabled();
  try{localStorage.setItem('povProgressMotion',progressMotionOverride?'on':'off');}catch(e){}
  renderProgress();
}
function renderProgress(){
  const running=!!state.running;
  const failed=!!state.error;
  const completed=!running&&!failed&&sessionCheckStarted&&!!state.finished_at;
  const panel=$('progressPanel');
  panel.hidden=!running&&!failed&&!completed;
  panel.dataset.status=failed?'error':completed?'done':running?'running':'idle';
  panel.setAttribute('aria-busy',String(running&&!failed));
  const motion=progressMotionEnabled();
  panel.dataset.motion=motion?'on':'off';
  const motionToggle=$('progressMotionToggle');
  if(motionToggle){motionToggle.hidden=!running||failed;motionToggle.textContent=motion?'Vypnout animaci':'Zapnout animaci';motionToggle.setAttribute('aria-pressed',String(motion));}
  const percent=completed?100:Math.max(0,Math.min(100,Number((state.progress||{}).percent)||0));
  connectionVisualPercent=running?percent:100;
  $('progressPercent').textContent=failed?'!':Math.round(percent)+' %';
  $('progressEta').textContent=failed?'Přerušeno':completed?'Dokončeno':'Probíhá';
  $('checkLiveBadge').textContent=failed?'CHYBA':completed?'DOKONČENO':'ŽIVĚ';
  $('progressHeadline').textContent=failed?'Kontrola vyžaduje pozornost':completed?'Kontrola dokončena':'Kontrola pojištění probíhá';
  const phase=failed?'Kontrola přerušena: '+visibleSystemText(state.error):completed?'Výsledky jsou připravené k prohlédnutí.':visibleSystemText((state.progress||{}).phase||'Předávám požadavek ke kontrole');
  $('progressPhase').textContent=phase;
  $('progressBar').style.width=percent+'%';
  panel.querySelector('[role="progressbar"]').setAttribute('aria-valuenow',String(percent));
  const visual=$('connectionVisual');
  visual.style.setProperty('--connection-progress',String(percent));
  visual.className='connection-visual '+(failed?'error':completed?'done':running?'running':'idle');
  $('connectionVisualIcon').textContent=failed?'!':completed?'✓':'↻';
  const stageIndex=percent<=8?0:percent<=15?1:percent<=82?2:3;
  [...$('checkStages').children].forEach((step,index)=>{
    const sourceError=index===1?(state.sources?.tirbazar?.state==='error'):index===2?['uniqa','allianz'].some(name=>state.sources?.[name]?.state==='error'):false;
    const status=sourceError?'error':completed?'done':index<stageIndex?'done':index===stageIndex?(failed?'error':'active'):'waiting';
    step.className='check-stage '+status;
    step.querySelector('.check-step-icon').textContent=status==='done'?'✓':String(index+1).padStart(2,'0');
    step.querySelector('small').textContent={done:'Dokončeno',active:'Probíhá',waiting:'Čeká',error:'Přerušeno'}[status];
  });
  const key=String(state.started_at||'');
  if(key!==checkActivityKey){checkActivity=[];checkActivityKey=key;}
  if(!panel.hidden&&checkActivity.at(-1)?.phase!==phase){
    checkActivity.push({phase,time:new Date().toLocaleTimeString('cs-CZ',{hour:'2-digit',minute:'2-digit',second:'2-digit'})});
    checkActivity=checkActivity.slice(-4);
  }
  $('checkActivityLog').innerHTML=checkActivity.map(item=>'<li><time>'+esc(item.time)+'</time><span>'+esc(item.phase)+'</span></li>').join('');
  $('checkRunTime').textContent=state.started_at?'Spuštěno '+shortDateTime(state.started_at):'';
}

function renderChanges(){
  const changes=state.changes||{};
  const items=Array.isArray(changes.items)?changes.items:[];
  if($('changesCount'))$('changesCount').textContent=changes.count||items.length||0;
  if($('changesFooter'))$('changesFooter').textContent='Změny: '+(changes.count||items.length||0);
  if($('changesComparedTo'))$('changesComparedTo').textContent=changes.compared_to?'Denní historie navazuje na stav z: '+shortDateTime(changes.compared_to):'Pro dnešní den zatím není výchozí předchozí stav.';
  const body=$('changeRows');if(!body)return;
  if(!items.length){
    body.innerHTML='<tr class="empty-row"><td colspan="5" class="empty">Dnes zatím nebyla zachycena žádná změna.</td></tr>';
    return;
  }
  const typeLabel={NEW:'Nové vozidlo',REMOVED:'Vozidlo zmizelo',STATUS:'Změna stavu',SPZ:'Změna SPZ'};
  body.innerHTML=items.map(x=>{
    const oldValue=x.old_status||x.old_spz||'—';
    const newValue=x.new_status||x.new_spz||'—';
    return '<tr><td><span class="status-badge badge-warning">'+esc(typeLabel[x.type]||x.type||'Změna')+'</span></td><td>'+esc(x.vin||'—')+'</td><td>'+esc(x.spz||'—')+'</td><td>'+esc(visibleSystemText(oldValue))+'</td><td>'+esc(visibleSystemText(newValue))+'</td></tr>';
  }).join('');
}

function shortDateTime(value){
  if(!value)return 'zatím neproběhla';
  const text=String(value).trim();
  const match=text.match(/^(\d{2}\.\d{2}\.\d{4})\s+(\d{2}:\d{2})/);
  return match?(match[1]+' · '+match[2]):text;
}

function render(){
  const s=state.summary||{};
  const freshnessWarning=$('freshnessWarning');
  if(freshnessWarning){freshnessWarning.hidden=!state.freshness?.stale;freshnessWarning.textContent=state.freshness?.message||'';}
  const issues=primaryIssueCounts();
  const attention=(state.results||[]).filter(needsAttention).length;
  const unusual=(state.results||[]).filter(isUnusual).length;
  const resolvedUnusual=(state.results||[]).filter(isFollowup).length;
  const sourceError=Object.values(state.sources||{}).some(source=>source&&source.state==='error');
  const absentBreakdown=categoryBreakdown('NEPŘÍTOMNÉ, ALE POJIŠTĚNÉ');
  const soldBreakdown=categoryBreakdown('PRODANÉ, ALE POJIŠTĚNÉ');
  const extraBreakdown=categoryBreakdown(['NAVÍC V UNIQA','NAVÍC V ALLIANZ']);
  const depositInsuredBreakdown=categoryBreakdown('DEPOZIT, ALE POJIŠTĚNÉ');
  const extraProblemCount=extraBreakdown.open;

  const waitingFreshPage=!sessionCheckStarted&&!state.running;
  const visualCompletionPending=false;
  const suppressFinalResults=waitingFreshPage||state.running||visualCompletionPending;
  const setText=(id,value)=>{const el=$(id);if(el)el.textContent=value;};
  const shown=(value)=>suppressFinalResults?0:(Number(value)||0);
  for(const category of ['INSURED','UNINSURED','UNKNOWN']){
    setText('coverage'+category,shown((state.results||[]).filter(r=>insuranceState(r)===category).length));
  }
  setText('navManualOkCount',shown((state.results||[]).filter(isManualOk).length));
  document.body.classList.toggle('check-running',!!state.running);
  // Po novém otevření stránky zobrazíme jen hlavní kartu se spuštěním kontroly.
  // Vyhledávání, filtry, export a tabulka se objeví až po spuštění kontroly.
  const dataSection=$('dataSection');
  if(dataSection && !dataSection.dataset.userOpened) dataSection.hidden=true;
  setText('attentionCount',suppressFinalResults?'—':attention);
  setText('openCount',suppressFinalResults?'—':attention);
  setText('olderCount',suppressFinalResults?'—':resolvedUnusual);
  setText('navOlderCount',suppressFinalResults?'—':resolvedUnusual);
  setText('currentOverallCount',suppressFinalResults?'—':attention);
  setText('olderOverallCount',suppressFinalResults?'—':resolvedUnusual);
  setText('resolvedExceptionCount',shown(resolvedUnusual));
  setText('allCount',suppressFinalResults?'—':state.results.length);
  setText('cActive',shown(s.active));setText('cActiveHover',shown(s.active));setText('cActiveOverview',shown(s.active));setText('cOkTotal',shown(s.ok_total));
  setText('cOkUniqa',shown(s.ok_total));setText('cOkAllianz',shown(s.ok_allianz));setText('cMissing',shown(issues.missing));
  setText('tipMissingOverall',shown(issues.missing));setText('tipExtraOverall',shown(issues.unwanted));
  setText('cAbsentInsured',shown(absentBreakdown.total));setText('cAbsentInsuredTop',shown(issues.absent));setText('cAbsentUninsured',shown(s.absent_uninsured));
  setText('cAbsentResolved',shown(absentBreakdown.resolved));setText('cAbsentOpen',shown(absentBreakdown.open));
  setText('cDeposit',shown(s.deposit));setText('cSold',shown(soldBreakdown.total));setText('cSoldTop',shown(issues.sold));
  setText('cSoldResolved',shown(soldBreakdown.resolved));setText('cSoldOpen',shown(soldBreakdown.open));
  setText('cExtra',shown(extraBreakdown.total));setText('cExtraResolved',shown(extraBreakdown.resolved));setText('cExtraOpen',shown(extraBreakdown.open));
  setText('cDepositInsured',shown(depositInsuredBreakdown.total));setText('cDepositInsuredResolved',shown(depositInsuredBreakdown.resolved));setText('cDepositInsuredOpen',shown(depositInsuredBreakdown.open));
  setText('cExtraHover',shown(issues.extra));setText('cExtraTop',shown(issues.unwanted));setText('navExtraCount',shown(issues.unwanted));setText('cTodayChanges',shown((state.changes&&state.changes.count)||0));

  const navExtraCount=$('navExtraCount');
  if(navExtraCount){
    const showExtraIndicator=!suppressFinalResults&&sessionCheckStarted&&!!state.finished_at&&!state.error&&attention>0;
    navExtraCount.textContent=showExtraIndicator?String(attention):'0';
    navExtraCount.classList.toggle('is-alert',showExtraIndicator);
    navExtraCount.classList.toggle('is-hidden',!showExtraIndicator);
    navExtraCount.hidden=!showExtraIndicator;
  }

  const setMetricProblemState=(filter,problemCount)=>{
    const card=document.querySelector('.metric-card[data-filter="'+filter+'"]');
    if(!card)return;
    card.classList.remove('metric-danger','metric-success');
    if(!suppressFinalResults){
      card.classList.add(problemCount>0?'metric-danger':'metric-success');
    }
  };
  setMetricProblemState('ABSENT_INSURED',absentBreakdown.open);
  setMetricProblemState('SOLD_UNIQA',soldBreakdown.open);
  setMetricProblemState('EXTRA_UNIQA',extraProblemCount);
  setMetricProblemState('DEPOSIT_INSURED',depositInsuredBreakdown.open);

  const overallCounts=$('overallCounts');
  if(overallCounts){
    overallCounts.hidden=suppressFinalResults||!!state.error;
  }

  const summaryCards=document.querySelectorAll('.overview-sticky .summary-card');
  summaryCards.forEach(card=>card.classList.toggle('status-running',!!state.running));
  const missingDot=$('missingStatusDot');
  if(missingDot){
    missingDot.classList.remove('ok','problem','loading');
    if(state.running||visualCompletionPending) missingDot.classList.add('loading');
    else if(sessionCheckStarted) missingDot.classList.add(issues.missing===0?'ok':'problem');
  }

  if(state.running||visualCompletionPending){
    sessionCheckStarted=true;
    const pendingText=state.running?'Probíhá kontrola':'Dokončuji kontrolu';
    setText('overallStatusText',pendingText);
    setText('missingStatusText',pendingText);
    setText('extraStatusText',pendingText);
    setText('activeStatusText',pendingText);
    summaryCards.forEach(card=>{card.classList.remove('status-ok','status-problem');});
  }else if(!sessionCheckStarted){
    setText('overallStatusText','Čeká na kontrolu');
    setText('missingStatusText','Čeká na kontrolu');
    setText('extraStatusText','Čeká na kontrolu');
    setText('activeStatusText','Čeká na kontrolu');
    summaryCards.forEach(card=>{card.classList.remove('status-ok','status-problem');});
  }else{
    setStatusCard('overallCard','overallStatusText',!!state.finished_at&&!state.error&&!sourceError&&attention===0,'Bez aktuálních případů',state.error?'Chyba kontroly':sourceError?'Neúplná kontrola':attention?'Aktuální případy k řešení':'Případy k dořešení');
    if(!state.error&&!sourceError&&attention===0&&resolvedUnusual>0) setText('overallStatusText','Případy k dořešení');
    const missingCard=document.querySelector('.summary-card[data-filter="MISSING"]');
    if(missingCard){missingCard.classList.toggle('status-ok',issues.missing===0);missingCard.classList.toggle('status-problem',issues.missing>0);}
    const extraCard=document.querySelector('.summary-card[data-filter="UNWANTED_INSURANCE"]');
    if(extraCard){extraCard.classList.toggle('status-ok',issues.unwanted===0);extraCard.classList.toggle('status-problem',issues.unwanted>0);}
    setText('missingStatusText',issues.missing===0?'V pořádku':'Vyžaduje kontrolu');
    setText('extraStatusText',issues.unwanted===0?'V pořádku':'Vyžaduje kontrolu');
    setText('activeStatusText','Evidence načtena');
  }
  const hasOlderOnly=sessionCheckStarted&&!state.running&&!state.error&&!sourceError&&attention===0&&resolvedUnusual>0;
  $('overallCard').classList.toggle('status-followup',hasOlderOnly);
  setText('overallIcon',state.running?'↻':state.error||sourceError||attention||hasOlderOnly?'!':sessionCheckStarted?'✓':'—');
  source('tirbazar','tir');source('uniqa','uniqa');source('allianz','allianz');renderProgress();
  const runBtn=$('runBtn');
  runBtn.disabled=state.running;
  const runSmall=runBtn.querySelector('.run-check-cta-copy small');
  const runStrong=runBtn.querySelector('.run-check-cta-copy strong');
  const runIcon=runBtn.querySelector('.run-check-cta-icon .play');
  if(runSmall)runSmall.textContent=state.running?'PROBÍHÁ AKTUÁLNÍ OVĚŘENÍ':'SPUSTIT NOVÉ OVĚŘENÍ';
  if(runStrong)runStrong.textContent=state.running?'Kontrola probíhá…':'Spustit kontrolu';
  if(runIcon)runIcon.textContent=state.running?'↻':'▶';
  const csvBtn=$('csvBtn');
  const exportReady=!!state.csv_available&&!state.running&&sessionCheckStarted&&!!state.finished_at&&!state.error;
  const exportDisabled=!sessionCheckStarted||!state.csv_available||state.running||!!state.error;
  csvBtn.classList.toggle('disabled',exportDisabled);
  csvBtn.classList.toggle('export-ready',exportReady);
  csvBtn.setAttribute('aria-disabled',exportDisabled?'true':'false');
  const live=$('liveDot');if(state.running){live.className='status-dot loading';$('liveStatus').textContent='Kontrola probíhá';}else if(sessionCheckStarted&&state.error){live.className='status-dot error';$('liveStatus').textContent='Chyba kontroly';}else if(sessionCheckStarted&&state.finished_at){live.className='status-dot ok';$('liveStatus').textContent='Kontrola dokončena';}else{live.className='status-dot idle';$('liveStatus').textContent='Připraveno';}
  const lastCheck=$('lastCheck');if(lastCheck){lastCheck.textContent=state.running&&sessionCheckStarted?'Právě probíhá':sessionCheckStarted?shortDateTime(state.finished_at):'—';}
  $('footerLeft').textContent=state.running&&state.started_at
    ?'Spuštěno: '+state.started_at
    :(sessionCheckStarted&&state.error&&state.results.length
      ?'Kontrola selhala · zobrazen poslední platný stav: '+(state.last_successful_at||'čas neuveden')
      :(sessionCheckStarted&&state.finished_at?'Dokončeno: '+state.finished_at:'Připraveno'));
  renderActionDashboard();
  renderRows();renderChanges();
}

function renderActionDashboard(){
  let panel=$('actionDashboard');
  if(!panel){
    panel=document.createElement('section');panel.id='actionDashboard';
    panel.className='metric-grid';panel.style.cssText='display:grid;grid-template-columns:repeat(auto-fit,minmax(135px,1fr));gap:12px;margin:12px 0';
    $('progressPanel').before(panel);
  }
  const available=sessionCheckStarted&&!state.running&&!state.error&&!!state.finished_at&&!state.freshness?.stale&&!Object.values(state.sources||{}).some(s=>s?.state==='error');
  panel.hidden=!available;panel.style.display=available?'grid':'none';
  if(!available)return;
  const rows=state.results||[];
  const colors={OK:'#16834b',INSURE:'#d43838',CANCEL:'#bd7517',REVIEW:'#64748b'};
  panel.innerHTML=['OK','INSURE','CANCEL','REVIEW'].map(g=>{
    const n=rows.filter(r=>actionGroup(r)===g).length;
    return '<button type="button" class="metric-card" data-action-group="'+g+'" style="border-top:3px solid '+colors[g]+'"><span class="metric-label">'+actionLabels[g]+'</span><strong style="color:'+colors[g]+'">'+n+'</strong></button>';
  }).join('');
  panel.querySelectorAll('button').forEach(b=>b.onclick=()=>setFilter('ACTION_'+b.dataset.actionGroup));
  const counts=$('overallCounts');if(counts)counts.hidden=true;
  const hint=document.querySelector('#dataSection .table-hint');if(hint)hint.textContent='Kliknutím na vozidlo otevřete podrobnosti a poznámky.';
}
async function refresh(){try{
  const r=await fetch('/api/state',{cache:'no-store'});
  if(!r.ok)throw new Error('Načtení selhalo');
  state=await r.json();
  if(!state.running)connectionVisualPercent=100;
  if(!initialStateLoaded){
    // Nově otevřená stránka začíná vždy čistě. Uložený poslední výsledek
    // zůstává na serveru kvůli historii, ale na dashboardu se neukáže,
    // dokud uživatel v této relaci nespustí novou kontrolu.
    sessionCheckStarted=Boolean(state.finished_at||state.last_successful_at||state.results?.length);
    if(!state.running)connectionVisualPercent=100;
    initialStateLoaded=true;
  }
  render();
  if(sessionCheckStarted&&state.error)toast(visibleSystemText(state.error),true);
}catch(e){toast('Nepodařilo se načíst stav aplikace.',true);}}
async function run(){
  const previousState=state;
  state={...state};
  sessionCheckStarted=true;
  document.body.classList.remove('check-finalized');
  state.running=true;
  state.summary={};
  state.results=[];
  state.changes={count:0,items:[]};
  connectionVisualPercent=0;
  checkActivity=[];checkActivityKey='';
  state.started_at=null;state.progress={percent:0,phase:'Předávám požadavek ke kontrole'};
  state.error=null;
  activeFilter='ATTENTION';
  render();
  try{const r=await fetch('/api/run',{method:'POST'});const d=await r.json();if(!r.ok)toast(d.message||'Kontrolu se nepodařilo spustit.',true);await refresh();}catch(e){state=previousState;render();toast('Kontrolu se nepodařilo spustit.',true);}}

function kostkaDate(value){
  const match=String(value||'').match(/^(\d{4})-(\d{2})-(\d{2})(?:T.*)?$/);
  return match?`${match[3]}/${match[2]}/${match[1]}`:(value||'—');
}
function kostkaRows(data){
  const rows=[
    ['Stav vozidla',data.StatusNazev],
    ['Registrační značka',data.RegistracniZnacka],
    ['Země původu',data.ZemePuvodu],
    ['Tovární značka',data.TovarniZnacka],
    ['Obchodní označení',data.ObchodniOznaceni],
    ['První registrace',kostkaDate(data.DatumPrvniRegistrace)],
    ['Palivo',data.Palivo],
    ['Objem motoru (cm³)',data.MotorZdvihObjem],
    ['Výkon (kW)',data.MotorMaxVykon],
    ['Barva',data.VozidloKaroserieBarva],
    ['Kategorie',data.Kategorie],
    ['Technická prohlídka do',kostkaDate(data.PravidelnaTechnickaProhlidkaDo)]
  ];
  return rows.map(([label,value])=>`<dt>${esc(label)}</dt><dd>${esc(value||'—')}</dd>`).join('');
}
async function loadKostka(vin){
  const section=$('kostkaSection'),status=$('kostkaStatus');
  if(!section||!status)return;
  status.textContent='Načítám uložené údaje…';
  try{
    for(let attempt=0;attempt<13;attempt++){
      if($('kostkaSection')!==section||!$('detailDialog').open)return;
      const response=await fetch('/api/vehicle-technical/'+encodeURIComponent(vin),{cache:'no-store'});
      const result=await response.json();
      if(!response.ok||!result.ok)throw new Error(result.message||'Údaje se nepodařilo načíst.');
      if($('kostkaSection')!==section||!$('detailDialog').open)return;
      if(result.data){
        const rows=kostkaRows(result.data);
        const vehicleName=[result.data.TovarniZnacka,result.data.ObchodniOznaceni]
          .map(value=>String(value||'').trim())
          .filter(Boolean)
          .join(' ');
        const vehicleDetailValue=$('vehicleDetailValue');
        if(vehicleDetailValue&&vehicleName)vehicleDetailValue.textContent=vehicleName;
        status.textContent='Zdroj: '+(result.source_label||'Datová kostka')+(result.oid!=null?' · OID '+result.oid:'')+(result.fetched_at?' · načteno '+fetchedDate(result.fetched_at):'');
        $('kostkaData').innerHTML=rows?`<dl class="detail-grid kostka-grid">${rows}</dl>`:'';
        return;
      }
      status.textContent=(result.source_label?'Zdroj: '+result.source_label+' · ':'')+(result.message||'Technické údaje zatím nejsou dostupné.');
      if(!result.pending)return;
      if(attempt<12)await new Promise(resolve=>setTimeout(resolve,10000));
    }
    if($('kostkaSection')===section)status.textContent='Údaje zatím nejsou dostupné. Zobrazí se po další kontrole.';
  }catch(error){if($('kostkaSection')===section)status.textContent=error.message||'Načtení se nezdařilo.';}
}
function showDetail(r){
  const original=`<div class="workflow-credit">${esc(workflowCredit(r))}</div>`;
  const vehicle=(r.vozidlo||[r.znacka,r.model].filter(Boolean).join(' ')).trim()||'—';
  const spzValue=displaySpz(r)||'—';
  $('detailBody').innerHTML=`<dl class="detail-grid"><dt>Ruční stav</dt><dd><span class="status-badge ${badgeClass(r)}">${esc(workflowLabel(r))}</span>${original}</dd><dt>Automatický výsledek</dt><dd>${esc(resultLabel(r))}</dd><dt>Pojišťovna</dt><dd>${esc(r.pojistovna||'—')}</dd><dt>Vozidlo</dt><dd id="vehicleDetailValue">${esc(vehicle)}</dd><dt>VIN</dt><dd>${esc(r.vin||'—')}</dd><dt>SPZ</dt><dd>${esc(spzValue)}</dd><dt>Interní číslo vozidla</dt><dd>${esc(r.cislo_vozidla||'—')}</dd><dt>Datum výkupu</dt><dd>${esc(r.vykup||'—')}</dd><dt>Datum prodeje</dt><dd>${esc(r.prodej||'—')}</dd><dt>Výsledek</dt><dd>${esc(visibleSystemText(r.original_detail||r.detail||'—'))}</dd></dl><section id="kostkaSection" class="kostka-section"><div class="kostka-heading"><div><h3>Technické údaje vozidla</h3><p id="kostkaStatus">Načítám uložené údaje…</p></div></div><div id="kostkaData"></div></section><div style="padding:0 22px 22px;border-top:1px solid #eef2f7"><h3 style="margin:16px 0 10px;font-size:14px">Interní poznámka a stav řešení</h3><label style="display:block;font-size:11px;font-weight:700;color:#64748b;margin-bottom:5px">STATUS</label><select id="workflowStatus" style="width:100%;padding:9px;border:1px solid #cbd5e1;border-radius:8px;margin-bottom:12px"><option value="">Původní status</option><option value="K DOŘEŠENÍ">K DOŘEŠENÍ · převzato k řešení</option><option value="RUČNĚ OK">RUČNĚ OK · osobní potvrzení</option></select><label style="display:block;font-size:11px;font-weight:700;color:#64748b;margin-bottom:5px">POZNÁMKA</label><textarea id="vehicleNote" rows="4" maxlength="2000" placeholder="Např. zrušení pojištění zadáno 14.9., čekáme na potvrzení…" style="width:100%;resize:vertical;padding:9px;border:1px solid #cbd5e1;border-radius:8px;font:inherit">${esc(r.note||'')}</textarea><div style="display:flex;justify-content:flex-end;margin-top:12px"><button id="saveMeta" class="btn btn-primary" type="button">Uložit</button></div></div>`;
  $('workflowStatus').value=isFollowup(r)?'K DOŘEŠENÍ':isManualOk(r)?'RUČNĚ OK':r.workflow_status||'';
  $('saveMeta').addEventListener('click',()=>saveMeta(r));
  $('detailDialog').showModal();
  const vin=String(r.vin||'').replace(/\s/g,'').toUpperCase();
  if(/^[A-HJ-NPR-Z0-9]{17}$/.test(vin))loadKostka(vin);
  else $('kostkaStatus').textContent='Vozidlo nemá platné VIN pro vyhledání.';
}

async function saveMeta(r){
  const btn=$('saveMeta');btn.disabled=true;
  try{const res=await fetch('/api/result-meta',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({key:resultKey(r),note:$('vehicleNote').value,workflow_status:$('workflowStatus').value})});const d=await res.json();if(!res.ok)throw new Error(d.message||'Uložení selhalo.');toast('Poznámka a status uloženy.');$('detailDialog').close();await refresh();}catch(e){toast(e.message||'Uložení selhalo.',true);}finally{btn.disabled=false;}
}

function setFilter(filter){
  hideSources();hideBreakdown();showData();activeFilter=filter;
  document.querySelectorAll('[data-filter]').forEach(x=>x.classList.toggle('selected',x.dataset.filter===filter));
  document.querySelectorAll('.nav-item').forEach(x=>x.classList.remove('active'));
  const side=document.querySelector(`.nav-item[data-filter="${filter}"]`);
  if(side)side.classList.add('active');else if(filter==='OPEN')document.querySelector('.nav-item[data-filter="ATTENTION"]')?.classList.add('active');
  renderRows();
}
function clearFilter(){
  hideSources();hideBreakdown();showData();activeFilter='VŠE';$('search').value='';
  document.querySelectorAll('[data-filter]').forEach(x=>x.classList.remove('selected'));
  document.querySelectorAll('.nav-item').forEach(x=>x.classList.remove('active'));
  renderRows();
}
let lastToast='';function toast(msg,error=false){if(!msg||msg===lastToast)return;lastToast=msg;const t=$('toast');t.textContent=msg;t.className='toast'+(error?' error':'');t.hidden=false;setTimeout(()=>{t.hidden=true;lastToast='';},5000);}


$('runBtn').addEventListener('click',run);
if($('progressMotionToggle'))$('progressMotionToggle').addEventListener('click',toggleProgressMotion);
$('search').addEventListener('input',renderRows);$('clearBtn').addEventListener('click',()=>{$('search').value='';renderRows();});$('clearFilterInline').addEventListener('click',clearFilter);$('navOverview').addEventListener('click',showBreakdown);$('navHowItWorks').addEventListener('click',showHowItWorks);document.querySelectorAll('[data-filter]').forEach(c=>c.addEventListener('click',()=>setFilter(c.dataset.filter)));$('closeDialog').addEventListener('click',()=>$('detailDialog').close());$('detailDialog').addEventListener('click',e=>{if(e.target===$('detailDialog'))$('detailDialog').close();});
$('csvBtn').addEventListener('click', event=>{
  event.preventDefault();
  if($('csvBtn').getAttribute('aria-disabled')==='true')return;
  window.DenniExport.start({refresh:true});
});
setInterval(refresh,2000);refresh();

function lookupStatusClass(text){
  const s=String(text||'').toUpperCase();
  if(s.includes('CHYBÍ')||s.includes('NAVÍC')||s.includes('POJIŠTĚNÉ')&&s.includes('NEPŘÍTOMNÉ'))return 'lookup-state-bad';
  if(s.includes('FILTROVÁNO')||s.includes('DEPOZIT')||s.includes('MIMO POV'))return 'lookup-state-neutral';
  if(s.includes('POŘÁDKU')||s==='OK'||s.includes('ZAŘAZENO'))return 'lookup-state-ok';
  return 'lookup-state-warn';
}
function renderLookupMain(v){
  const panel=$('lookupVehiclePanel'),content=$('lookupVehicleContent');
  if(!panel||!content)return;
  hideSources();hideBreakdown();hideChanges();hideManualHistory();hideHowItWorks();hideData();
  const filter=v.filter||{},ins=v.insurance||{};
  const title=[v.znacka,v.model].filter(Boolean).join(' ')||v.spz||v.vin||'Vozidlo';
  const insuranceStatus=ins.in_last_check?(ins.status||ins.status_raw||'Výsledek nalezen'):(filter.expected==='MIMO POV'?'Nekontrolováno – mimo POV':'Není v posledním výsledku');
  const item=(label,value)=>'<div class="lookup-main-item"><span>'+esc(label)+'</span><strong>'+esc(value||'—')+'</strong></div>';
  content.innerHTML=
    '<div class="lookup-main-head"><div><span class="section-kicker">TIRBAZAR SQL</span><h2>'+esc(title)+'</h2><div class="lookup-main-ident"><span>'+esc(v.spz||'Bez SPZ')+'</span><span>'+esc(v.vin||'Bez VIN')+'</span></div></div><button type="button" class="lookup-main-close" id="lookupMainClose" aria-label="Zavřít detail">Zavřít</button></div>'+
    '<div class="lookup-main-status-row">'+
      '<div class="lookup-status-card '+lookupStatusClass(filter.decision)+'"><span>ZAŘAZENÍ DO POV</span><strong>'+esc(filter.decision||'Neurčeno')+'</strong><small>'+esc(filter.reason||'')+'</small></div>'+
      '<div class="lookup-status-card '+lookupStatusClass(insuranceStatus)+'"><span>VÝSLEDEK POJIŠTĚNÍ</span><strong>'+esc(insuranceStatus)+'</strong><small>'+esc(ins.detail||(ins.last_check?'Poslední kontrola: '+ins.last_check:'V poslední kontrole není k dispozici výsledek.'))+'</small></div>'+
    '</div>'+
    '<div class="lookup-main-grid">'+
      '<article><h3>Vozidlo</h3><div class="lookup-main-items">'+item('VIN',v.vin)+item('SPZ',v.spz)+item('Stav v TIRBazar',v.stav)+item('OID',v.oid)+item('Země původu',v.zeme_puvodu)+'</div></article>'+
      '<article><h3>Evidence</h3><div class="lookup-main-items">'+item('Datum výkupu',v.datum_vykupu)+item('Datum prodeje',v.datum_prodeje)+item('Stav',filter.expected)+item('Pojišťovna',ins.insurer)+item('SPZ v pojištění',ins.spz_insurance)+'</div></article>'+
    '</div>';
  panel.hidden=false;
  const close=$('lookupMainClose');if(close)close.addEventListener('click',()=>{panel.hidden=true;});
  panel.scrollIntoView({behavior:'smooth',block:'start'});
}
async function runTirLookup(event){
  event.preventDefault();
  const input=$('tirLookupInput'),button=$('tirLookupBtn'),box=$('tirLookupResult');
  const query=String(input?.value||'').trim().toUpperCase();
  if(!query){box.hidden=true;box.textContent='';return;}
  button.disabled=true;button.textContent='Hledám…';box.hidden=false;box.textContent='Dotazuji TIRBazar SQL…';
  try{
    let response=await fetch('/api/vehicle-lookup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({query})});
    let data=await response.json();
    for(let attempt=0;attempt<18 && data.status==='pending';attempt++){
      await new Promise(resolve=>setTimeout(resolve,1500));
      response=await fetch('/api/vehicle-lookup/'+encodeURIComponent(query),{cache:'no-store'});
      data=await response.json();
    }
    if(data.status==='pending'){box.innerHTML='<span class="tir-lookup-message">Agent zatím nevrátil výsledek. Zkuste Hledat znovu.</span>';return;}
    if(data.error){box.innerHTML='<span class="tir-lookup-message error">'+esc(data.error)+'</span>';return;}
    if(!data.found||!data.vehicle){box.innerHTML='<span class="tir-lookup-message">V TIRBazar nebylo nalezeno vozidlo pro <strong>'+esc(query)+'</strong>.</span>';return;}
    box.innerHTML='<span class="tir-lookup-message">Nalezeno · detail zobrazen na hlavní stránce.</span>';
    renderLookupMain(data.vehicle);
  }catch(e){box.innerHTML='<span class="tir-lookup-message error">Vyhledání se nepodařilo. Zkuste to znovu.</span>';}
  finally{button.disabled=false;button.textContent='Hledat';}
}
if($('tirLookupForm'))$('tirLookupForm').addEventListener('submit',runTirLookup);
