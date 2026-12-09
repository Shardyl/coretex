// Mobility tab (owner, 8 Nov 2026): Matthew Smith's 8 flexibility pillars. Each pillar lists its assessment tests
// (his names, from setting fitness_mobility_tests on the server), takes the day's values per side, and keeps the
// owner's videos/photos of each test. Results and media are server-owned (/api/fitness/mobility), not in the sync
// document. Media is private: fetched with the device token and shown from a blob, never a public link.
// 9 Nov 2026 (owner: "I can't see what's been done and what's not been done"): the home shows a progress ring and a
// status per pillar plus a "Next to do" list; a pillar opens on a checklist grid (test x side) and its active vs
// passive gap. Everything is computed from the tests in the setting, so a new pillar's tests show up with no code.
(function(){
let _mob=null, _mobView='list', _mobDay=null;
const SIDE={L:'Left',R:'Right',both:'Both'};
const UNIT={deg:'°',cm:' cm',s:' s'};
const esc=s=>String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const today=()=>{const d=new Date();return new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,10);};
const fd=d=>new Date(d+'T12:00:00').toLocaleDateString('en-GB',{day:'numeric',month:'short',year:'numeric'});
const mb=b=>b>1e6?(b/1e6).toFixed(0)+' MB':Math.max(1,Math.round(b/1e3))+' KB';
const r1=v=>Math.round(v*10)/10;

// Tabler-style line icons (no emoji in product UI)
const ICON={check:'<path d="M5 12l5 5l10 -10"/>',empty:'<circle cx="12" cy="12" r="8"/>',
  camera:'<path d="M5 7h1a2 2 0 0 0 2 -2a1 1 0 0 1 1 -1h6a1 1 0 0 1 1 1a2 2 0 0 0 2 2h1a2 2 0 0 1 2 2v9a2 2 0 0 1 -2 2h-14a2 2 0 0 1 -2 -2v-9a2 2 0 0 1 2 -2"/><circle cx="12" cy="13" r="3"/>',
  alert:'<circle cx="12" cy="12" r="9"/><path d="M12 8v4"/><path d="M12 16h.01"/>',
  half:'<circle cx="12" cy="12" r="9"/><path d="M12 3a9 9 0 0 1 0 18z" fill="currentColor"/>',
  arrow:'<path d="M9 6l6 6l-6 6"/>'};
const icon=(k,c,s)=>`<svg width="${s||16}" height="${s||16}" viewBox="0 0 24 24" fill="none" stroke="${c||'currentColor'}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="color:${c||'currentColor'};flex-shrink:0" aria-hidden="true">${ICON[k]}</svg>`;
const ST={done:{c:'var(--teal)',i:'check',t:'Measured'},prov:{c:'var(--amber)',i:'alert',t:'Provisional'},
  partial:{c:'var(--amber)',i:'half',t:'Part measured'},filmed:{c:'var(--blue)',i:'camera',t:'Filmed, not measured'},
  empty:{c:'var(--ink3)',i:'empty',t:'Not done'}};

async function load(){
  try{_mob=await syncApi('/api/fitness/mobility');}catch(e){_mob=null;}
  return _mob;
}
const pillar=id=>(_mob&&_mob.pillars||[]).find(p=>p.id===id);
// A measure can depend on a choice in the same test: `show_if` {measure:'method', in:['Dip']} (or not_in). It is shown,
// saved, required and listed only when it applies (owner 15 Nov 2026: pick Dip and the push-up hand height goes).
const showIf=(m,get)=>{const c=m&&m.show_if;if(!c)return true;const v=get(c.measure);return c.in?c.in.includes(v):c.not_in?!c.not_in.includes(v):true;};
const fromRes=rs=>k=>{const r=rs.find(x=>x.measure===k);return r?(r.label!=null?r.label:r.value):undefined;};
const needed=(t,rs)=>{const base=t.measures.filter(m=>!m.optional&&showIf(m,fromRes(rs)));
  return base.filter(m=>{if(!m.group)return true;const g=t.measures.filter(x=>x.group===m.group);
    return !g.some(x=>rs.some(r=>r.measure===x.key))&&g[0]===m;});};
const resFor=(p,t,side,day)=>(_mob.results||[]).filter(r=>r.pillar===p&&r.test===t&&r.side===side&&(!day||r.date===day));
const clipsOf=(p,t)=>(_mob.media||[]).filter(m=>m.pillar===p&&m.test===t);
const fmtV=(m,r)=>!r?'':(r.label!=null?r.label:(r.value!=null?(m.unit==='deg'?Math.round(r.value):r1(r.value))+(UNIT[m.unit]||''):''));

// ---------- status, computed from the tests in the setting ----------
function cellState(p,t,side){
  const days=[...new Set(resFor(p.id,t.id,side).map(r=>r.date))].sort(), d=days[days.length-1]||null;
  const rs=d?resFor(p.id,t.id,side,d):[];
  const have=t.measures.filter(m=>rs.some(r=>r.measure===m.key)), missing=needed(t,rs).filter(m=>!have.includes(m));
  const clips=clipsOf(p.id,t.id).filter(x=>!x.source&&(x.side===side||x.side==='both'));
  const prov=rs.some(r=>r.provisional);
  const st=have.length&&!missing.length?(prov?'prov':'done'):have.length?(prov?'prov':'partial'):clips.length?'filmed':'empty';
  const first=have[0]?fmtV(have[0],rs.find(r=>r.measure===have[0].key)):'';
  return {st,d,rs,have,missing,clips,prov,first};
}
function testState(p,t){
  const cells=t.sides.map(s=>({side:s,...cellState(p,t,s)}));
  return {cells,done:cells.every(c=>c.st==='done'),touched:cells.some(c=>c.st!=='empty')};
}
function pillarState(p){
  const tests=(p.tests||[]).map(t=>({t,...testState(p,t)}));
  const done=tests.filter(x=>x.done).length, total=tests.length;
  const days=[...new Set((_mob.results||[]).filter(r=>r.pillar===p.id).map(r=>r.date))].sort();
  const status=!total?'none':done===total?'baseline':tests.some(x=>x.touched)?'progress':'start';
  return {tests,done,total,status,last:days[days.length-1]||null};
}
const sidesTxt=ss=>ss.length===2?'L and R':ss.map(s=>s==='both'?'':s).join('');
function todos(p){
  const out=[];
  pillarState(p).tests.forEach(({t,cells})=>{
    const by=k=>cells.filter(c=>c.st===k).map(c=>c.side), lr=s=>t.sides.length>1&&s.length?' ('+sidesTxt(s)+')':'';
    const e=by('empty'), f=by('filmed'), pa=cells.filter(c=>c.st==='partial'), pr=by('prov');
    if(e.length)out.push({p:p.id,t:t.id,k:'empty',txt:`${t.no_media?'Answer':'Film'} ${t.name}${lr(e)}`});
    if(f.length)out.push({p:p.id,t:t.id,k:'filmed',txt:`Measure ${t.name}${lr(f)}, clip uploaded`});
    if(pa.length)out.push({p:p.id,t:t.id,k:'partial',txt:`Measure ${t.name}: ${pa[0].missing.map(m=>m.label.toLowerCase()).join(', ')}${lr(pa.map(c=>c.side))}${pa.some(c=>c.clips.length)?', clip uploaded':''}`});
    if(pr.length)out.push({p:p.id,t:t.id,k:'prov',txt:`Retest ${t.name}${lr(pr)}, provisional`});
  });
  return out;
}
// active vs passive: the same shape reached with help (passive) and held by strength (active)
function gapFor(p){
  const g=p.gap;if(!g)return null;
  const tp=(p.tests||[]).find(t=>t.id===g.passive.test), ta=(p.tests||[]).find(t=>t.id===g.active.test);
  if(!tp||!ta)return null;
  const val=(t,side,key)=>{const c=cellState(p,t,side);const r=c.rs.find(x=>x.measure===key);return r&&r.value!=null?{v:r.value,prov:!!r.provisional}:null;};
  const rows=ta.sides.map(s=>{
    const a=val(ta,s,g.active.measure), pv=val(tp,tp.sides.includes(s)?s:tp.sides[0],g.passive.measure);
    return {side:s,a,pv,gap:a&&pv?Math.round(pv.v-a.v):null};});
  return {tp,ta,rows,any:rows.some(r=>r.gap!=null)};
}

function ring(f,c,txt){const r=15,C=2*Math.PI*r;
  return `<div style="position:relative;width:40px;height:40px;flex-shrink:0"><svg width="40" height="40" viewBox="0 0 40 40" aria-hidden="true"><circle cx="20" cy="20" r="${r}" fill="none" stroke="var(--border)" stroke-width="4"/>${f>0?`<circle cx="20" cy="20" r="${r}" fill="none" stroke="${c}" stroke-width="4" stroke-linecap="round" stroke-dasharray="${(f*C).toFixed(1)} ${C.toFixed(1)}" transform="rotate(-90 20 20)"/>`:''}</svg>
    <div style="position:absolute;inset:0;display:flex;align-items:center;justify-content:center;font-size:10.5px;font-weight:800">${txt}</div></div>`;}
const CHIP={none:['Tests not added yet','var(--ink3)'],start:['Not started','var(--ink3)'],progress:['In progress','var(--amber)'],baseline:['Baseline done','var(--teal)']};
const chip=k=>`<span style="font-size:10px;font-weight:800;letter-spacing:0.06em;text-transform:uppercase;color:${CHIP[k][1]};border:1px solid ${CHIP[k][1]};border-radius:10px;padding:1px 7px;white-space:nowrap">${CHIP[k][0]}</span>`;

// TYPED VALUES SURVIVE A REDRAW (owner 15 Nov 2026): an upload, a save elsewhere or a re-measure redraws the page,
// which used to wipe fields typed but not saved yet. Changed fields are kept per input id until that test saves.
const _mobTyped={};
const mobKeepTyped=()=>{document.querySelectorAll('#page-mobility-pillars input[id^="mob_"],#page-mobility-pillars select[id^="mob_"]').forEach(e=>{
  const changed=e.tagName==='SELECT'?[...e.options].some(o=>o.selected!==o.defaultSelected):e.value!==e.defaultValue;
  if(changed)_mobTyped[e.id]=e.value;});};
const mobRestoreTyped=()=>{const touched=new Set();Object.keys(_mobTyped).forEach(id=>{const e=document.getElementById(id);
  if(e&&e.value!==_mobTyped[id]){e.value=_mobTyped[id];const m=id.match(/^mob_(.+)_(L|R|both)_[^_]+(?:_[^_]+)*$/);if(m)touched.add(m[1]+'|'+m[2]);}});
  if(_mobView!=='list'&&!String(_mobView).startsWith('session:'))touched.forEach(k=>{const [tid,sd]=k.split('|');try{mobShowIf(_mobView,tid,sd);}catch(e){}});};
const mobForgetTyped=tid=>Object.keys(_mobTyped).forEach(id=>{if(id.startsWith('mob_'+tid+'_'))delete _mobTyped[id];});
window.renderMobility=async function(){
  const el=document.getElementById('page-mobility-pillars');if(!el)return;
  mobKeepTyped();
  if(!_mob){el.innerHTML='<div class="fd-note" style="padding:20px 0">Loading&hellip;</div>';await load();}
  if(!_mob){el.innerHTML='<div class="fd-note" style="padding:20px 0">Could not reach Cortex.</div>';return;}
  if(_mobView==='list')return renderList(el);
  if(String(_mobView).startsWith('session:'))return renderSession(el,String(_mobView).slice(8));
  renderPillar(el,pillar(_mobView));mobRestoreTyped();
  loadPositions();
};

function todoBlock(items,max,title){
  if(!items.length)return '';
  return `<div class="card" style="padding:12px 14px;margin-bottom:12px"><div style="font-size:13px;font-weight:800;margin-bottom:6px">${title}</div>
    ${items.slice(0,max).map(x=>`<div onclick="${x.on||`mobOpen('${x.p}','${x.t||''}')`}" style="display:flex;align-items:center;gap:8px;padding:6px 0;border-top:0.5px solid var(--border);cursor:pointer;font-size:13px">
      ${icon(ST[x.k].i,ST[x.k].c)}<span style="flex:1">${esc(x.txt)}</span>${icon('arrow','var(--ink3)',14)}</div>`).join('')}
    ${items.length>max?`<div style="font-size:11px;color:var(--ink3);margin-top:4px">and ${items.length-max} more</div>`:''}</div>`;
}

// focus pillars (owner, 14 Nov 2026): Next to do shows only these, plus any pillar with a running program
const focusIds=()=>{const f=new Set(_mob.focus||['pancake','shoulder_flexion']);(_mob.programs||[]).forEach(x=>{if(x.status==='active')f.add(x.pillar);});return f;};
function sessionTodos(p){const a=(_mob.programs||[]).find(x=>x.pillar===p.id&&x.status==='active');if(!a)return [];
  const n=a.sessions_done||0, N=a.sessions_per_phase||6;
  return [a.retest_due?{p:p.id,k:'prov',txt:`${p.name}: phase done, deload then retest`}
    :{p:p.id,k:'done',txt:`${p.name}: session ${n+1} of ${N}`,on:`mobSessionOpen('${a.id}')`}];}
window.mobFocus=async function(id,on){const f=new Set(_mob.focus||['pancake','shoulder_flexion']);on?f.add(id):f.delete(id);_mob.focus=[...f];
  try{await syncApi('/api/fitness/mobility/focus',{method:'POST',body:JSON.stringify({pillars:_mob.focus})});}catch(e){toast('Could not save.');}renderMobility();};
const physioBanner=()=>(_mob.physio_cautions||[]).map(c=>`<div style="display:flex;gap:6px;align-items:flex-start;font-size:12px;margin-bottom:10px;padding:8px 10px;border-radius:8px;background:rgba(255,176,32,0.12)"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="var(--amber)" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="flex-shrink:0" aria-hidden="true"><path d="M12 9v4"/><path d="M12 16v.01"/><path d="M10.4 3.9l-8 13.9a1.8 1.8 0 0 0 1.6 2.7h16a1.8 1.8 0 0 0 1.6 -2.7l-8 -13.9a1.8 1.8 0 0 0 -3.2 0z"/></svg><span><b>Physio:</b> ${esc(c.text)}</span></div>`).join('');
function renderList(el){
  const F=focusIds(), all=[];
  _mob.pillars.filter(p=>F.has(p.id)).forEach(p=>all.push(...sessionTodos(p)));
  _mob.pillars.filter(p=>F.has(p.id)).forEach(p=>all.push(...todos(p)));
  const order=[..._mob.pillars.filter(p=>F.has(p.id)),..._mob.pillars.filter(p=>!F.has(p.id))];
  el.innerHTML=`<div class="section-label">Flexibility pillars</div>
    <div style="font-size:12px;color:var(--ink3);margin-bottom:12px">Matthew Smith's eight skills. Your focus pillars are at the top; Next to do covers only those. Change focus inside any pillar.</div>
    ${physioBanner()}
    ${todoBlock(all,6,'Next to do')}
    ${(_mob.general_lessons||[]).length?`<details class="card" style="padding:12px 14px;margin-bottom:12px"><summary style="cursor:pointer;font-size:13px;font-weight:800">Key lessons &middot; ${_mob.general_lessons.length}</summary>
      <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:8px">${_mob.general_lessons.map(x=>lessonBtn(x,x.name)).join('')}</div></details>`:''}
    ${order.map((p,i)=>(i===F.size&&F.size<order.length?'<div class="section-label" style="margin-top:14px">Other pillars</div>':'')+(()=>{
      const s=pillarState(p), ready=s.total>0, g=ready?gapFor(p):null;
      const gtxt=g&&g.any?'Gap '+g.rows.filter(r=>r.gap!=null).map(r=>(g.ta.sides.length>1?r.side+' ':'')+r.gap+'°').join(' &middot; '):'';
      return `<div class="card" style="padding:12px 14px;margin-bottom:10px;${ready?'cursor:pointer':'opacity:0.55'}" ${ready?`onclick="mobOpen('${p.id}')"`:''}>
        <div style="display:flex;align-items:center;gap:12px">
          ${ready?ring(s.done/s.total,s.status==='baseline'?'var(--teal)':'var(--amber)',s.done+'/'+s.total):ring(0,'var(--border)','&ndash;')}
          <div style="flex:1;min-width:0"><div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap"><span style="font-size:15px;font-weight:800">${esc(p.name)}</span>${chip(s.status)}</div>
            <div style="font-size:12px;color:var(--ink3);margin-top:3px">${ready?`${s.total} tests &middot; ${s.last?'last assessed '+fd(s.last):'not assessed yet'}${gtxt?' &middot; <b style="color:var(--ink2)">'+gtxt+'</b>':''}`:'Tests added when we reach this assessment'}</div></div>
          ${ready?icon('arrow','var(--ink3)',18):''}</div></div>`;})()).join('')}`;
}

// position pictures are private: fetched with the token, cached as blobs for the session
const _posCache={};
async function loadPositions(){for(const im of document.querySelectorAll('img[data-pos]')){const n=im.dataset.pos;
  try{if(!_posCache[n]){const r=await fetch(API_BASE+'/api/fitness/position/'+encodeURIComponent(n),{headers:{'Authorization':'Bearer '+syncToken()}});if(!r.ok)continue;_posCache[n]=URL.createObjectURL(await r.blob());}
    im.src=_posCache[n];}catch(e){}}
  for(const im of document.querySelectorAll('img[data-thumb]')){const n=im.dataset.thumb;
    try{if(!_posCache['m:'+n]){const r=await fetch(API_BASE+'/api/fitness/mobility/media/'+encodeURIComponent(n),{headers:{'Authorization':'Bearer '+syncToken()}});if(!r.ok)continue;_posCache['m:'+n]=URL.createObjectURL(await r.blob());}
      im.src=_posCache['m:'+n];}catch(e){}}
  if(_scrollTo){setTimeout(()=>{scrollTarget(false);_scrollTo=null;},120);}}
window.mobSheets=function(pid){const p=pillar(pid);if(!p||!p.sheets)return;
  const ov=document.createElement('div');ov.style.cssText='position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,0.95);overflow-y:auto;padding:12px 8px 40px;box-sizing:border-box';
  ov.innerHTML=`<div style="position:sticky;top:0;display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:10px;z-index:1"><div style="color:#fff;font-weight:800;font-size:14px">${esc(p.sheets.label||"Smith's instructions")}</div><button class="btn-sm" onclick="this.closest('div[data-sheets]').remove()" style="font-weight:800">Close</button></div>`
    +p.sheets.pages.map(n=>`<img data-pos="${esc(n)}" alt="Smith's sheet page" style="display:block;width:100%;max-width:900px;margin:0 auto 10px;border-radius:6px;background:#222;min-height:120px"/>`).join('');
  ov.dataset.sheets='1';document.body.appendChild(ov);loadPositions();};
window.mobPosBig=function(im){if(!im.src)return;const ov=document.createElement('div');ov.style.cssText='position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,0.94);display:flex;align-items:center;justify-content:center;padding:10px';
  ov.innerHTML=`<img src="${im.src}" style="max-width:100%;max-height:92vh;border-radius:8px"/>`;ov.onclick=()=>ov.remove();document.body.appendChild(ov);};
// the position pictures load after the page draws; scroll again once they are in so the target does not get pushed
// down (owner 14 Nov 2026: Next to do landed one or two tests too high)
let _scrollTo=null;
const scrollTarget=smooth=>{const c=_scrollTo&&document.getElementById('mobt_'+_scrollTo);if(!c)return;
  const e=c.querySelector('img[data-pos]')||c;e.scrollIntoView({behavior:smooth?'smooth':'auto',block:'start'});};  // land on its picture (owner)
window.mobOpen=function(id,tid){_mobView=id;_mobDay=null;_scrollTo=tid||null;renderMobility();
  setTimeout(()=>{if(_scrollTo)scrollTarget(true);else window.scrollTo(0,0);},30);};
window.mobBack=function(){_mobView='list';renderMobility();};
window.mobDay=function(v){_mobDay=v||today();renderMobility();};

function inputFor(p,t,side,m,cur){
  const id=`mob_${t.id}_${side}_${m.key}`;
  const v=cur.find(r=>r.measure===m.key);
  const wrap=h=>`<div id="mobw_${t.id}_${side}_${m.key}"${showIf(m,fromRes(cur))?'':' style="display:none"'}>${h}</div>`;
  const drives=t.measures.some(x=>x.show_if&&x.show_if.measure===m.key);
  if(m.kind==='choice')return wrap(`<label class="form-label" style="margin-top:6px">${esc(m.label)}</label>
    <select id="${id}" style="width:100%;font-size:14px"${drives?` onchange="mobShowIf('${p.id}','${t.id}','${side}')"`:''}><option value="">Not done</option>${m.options.map(o=>`<option${v&&v.label===o?' selected':''}>${esc(o)}</option>`).join('')}</select>`);
  const u=m.unit==='deg'?'degrees':m.unit==='s'?'seconds':m.unit;
  return wrap(`<label class="form-label" style="margin-top:6px">${esc(m.label)}${u?' ('+esc(u)+')':''}</label>
    <input id="${id}" type="number" step="any" inputmode="decimal" class="fd-input" style="font-size:15px" value="${v&&v.value!=null?v.value:''}" placeholder="${m.angle?'Upload your video, then Auto-measure (type only if measuring by hand)':''}"/>`);
}
const domGet=(t,side)=>k=>{const e=document.getElementById(`mob_${t.id}_${side}_${k}`);return e&&e.value!==''?e.value:undefined;};
window.mobShowIf=function(pid,tid,side){const p=pillar(pid), t=p&&p.tests.find(x=>x.id===tid);if(!t)return;
  t.measures.forEach(m=>{if(!m.show_if)return;const w=document.getElementById(`mobw_${t.id}_${side}_${m.key}`);if(w)w.style.display=showIf(m,domGet(t,side))?'':'none';});};

function gridBlock(p,s){
  const two=p.tests.some(t=>t.sides.length>1);
  const cell=(c,span)=>{const k=ST[c.st];
    return `<td ${span?'colspan="2"':''} style="padding:6px 4px;text-align:center;vertical-align:middle">
      <div title="${esc(k.t)}" style="display:flex;flex-direction:column;align-items:center;gap:2px">${icon(k.i,k.c,18)}
      ${c.first?`<div style="font-size:10px;font-weight:700;color:${k.c};max-width:${span?150:70}px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(c.first)}</div>`:''}</div></td>`;};
  return `<div class="card" style="padding:12px 14px;margin:12px 0">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px"><div style="font-size:13px;font-weight:800">Assessment checklist</div>${ring(s.done/Math.max(1,s.total),s.status==='baseline'?'var(--teal)':'var(--amber)',s.done+'/'+s.total)}</div>
    <table style="width:100%;border-collapse:collapse;font-size:12px">
      ${two?'<tr style="font-size:10px;color:var(--ink3);font-weight:800"><td></td><td style="text-align:center;width:22%">LEFT</td><td style="text-align:center;width:22%">RIGHT</td></tr>':''}
      ${s.tests.map(({t,cells},i)=>`<tr onclick="document.getElementById('mobt_${t.id}').scrollIntoView({behavior:'smooth'})" style="border-top:0.5px solid var(--border);cursor:pointer">
        <td style="padding:6px 0;font-weight:700">${i+1}. ${esc(t.name)}${t.role?`<div style="font-size:10px;color:var(--ink3);font-weight:600">${t.role==='active'?'Active':'Passive'}</div>`:''}</td>
        ${t.sides.length>1?cells.map(c=>cell(c)).join(''):cell(cells[0],two)}</tr>`).join('')}
    </table>
    <div style="display:flex;flex-wrap:wrap;gap:10px;margin-top:8px;font-size:10.5px;color:var(--ink3)">${['done','filmed','partial','empty'].map(k=>`<span style="display:flex;align-items:center;gap:3px">${icon(ST[k].i,ST[k].c,12)}${ST[k].t}</span>`).join('')}</div></div>`;
}

function gapBlock(p){
  const g=gapFor(p);if(!g)return '';
  const unit=(g.ta.measures.find(m=>m.key===p.gap.active.measure)||{}).unit, U=UNIT[unit]||'';
  const bar=(v,c,lab)=>`<div style="display:flex;align-items:center;gap:6px;font-size:11px;margin-top:3px"><span style="width:52px;color:var(--ink3)">${lab}</span>
    <div style="flex:1;height:9px;border-radius:5px;background:var(--surface2);overflow:hidden">${v?`<div style="width:${Math.max(2,Math.min(100,v.v/180*100))}%;height:100%;background:${c};opacity:${v.prov?0.55:1}"></div>`:''}</div>
    <span style="width:44px;text-align:right;font-weight:800">${v?r1(v.v)+U+(v.prov?'*':''):'&ndash;'}</span></div>`;
  return `<div class="card" style="padding:12px 14px;margin-bottom:12px">
    <div style="font-size:13px;font-weight:800">Active vs passive</div>
    <div style="font-size:11px;color:var(--ink3);margin:2px 0 6px">${esc(g.tp.name)} (reached with help) against ${esc(g.ta.name)} (held by strength). The gap is the range you own passively but cannot yet hold.</div>
    ${g.rows.map(r=>`<div style="padding-top:6px;margin-top:4px;border-top:0.5px solid var(--border)">
      ${g.ta.sides.length>1?`<div style="display:flex;justify-content:space-between;font-size:12px;font-weight:800"><span>${SIDE[r.side]}</span><span style="color:var(--amber)">${r.gap!=null?'gap '+r.gap+U:''}</span></div>`:''}
      ${bar(r.pv,'var(--ink3)','Passive')}${bar(r.a,'var(--teal)','Active')}</div>`).join('')}
    ${g.rows.some(r=>(r.a&&r.a.prov)||(r.pv&&r.pv.prov))?'<div style="font-size:10.5px;color:var(--ink3);margin-top:6px">* provisional, counts after the retest</div>':''}
    ${!g.any?`<div style="font-size:11px;color:var(--ink3);margin-top:6px">Needs the ${esc(g.tp.name.toLowerCase())} and ${esc(g.ta.name.toLowerCase())} angles measured.</div>`:''}</div>`;
}

// "(both sides)" only where a left/right test has one clip covering both; a single-measurement test says nothing
// upload: one obvious button (icon, teal outline) and a real progress bar while it sends (owner 14 Nov 2026)
const UP_ICON='<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2 -2v-2"/><path d="M7 9l5 -5l5 5"/><path d="M12 4l0 12"/></svg>';
const upBtn=(label,pid,tid,sd)=>`<label style="display:flex;align-items:center;justify-content:center;gap:8px;width:100%;box-sizing:border-box;padding:12px 14px;border:2px dashed var(--teal);border-radius:10px;color:var(--teal);font-size:14px;font-weight:800;cursor:pointer;background:transparent">${UP_ICON}<span>${esc(label)}</span><input type="file" accept="video/*,image/*" style="display:none" onchange="mobUpload(this,'${pid}','${tid}','${sd}')"/></label>`;
function upProgress(el,pct,txt,state){if(!el)return;const c=state==='fail'?'var(--red, #e5484d)':state==='done'?'var(--teal)':'var(--teal)';
  el.style.cssText='display:block;width:100%;margin-top:6px';
  el.innerHTML=`<div style="display:flex;justify-content:space-between;font-size:12px;font-weight:700;color:${c};margin-bottom:4px"><span>${esc(txt)}</span><span>${pct!=null?pct+'%':''}</span></div>
    <div style="height:8px;border-radius:4px;background:var(--surface2);overflow:hidden"><div style="height:100%;width:${pct!=null?pct:100}%;background:${c};transition:width .25s${state==='busy'?';animation:mobPulse 1s ease-in-out infinite':''}"></div></div>`;}
if(!document.getElementById('mobKF')){const st=document.createElement('style');st.id='mobKF';st.textContent='@keyframes mobPulse{0%,100%{opacity:1}50%{opacity:.45}}';document.head.appendChild(st);}
const TICK='<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M8 12l3 3l5 -6"/></svg>';
function clipBtns(list,lr){
  // once measured, the measured still is the thing (green); the clip drops to a small "original video" link, kept for
  // re-measuring (owner 14 Nov 2026). Before measuring, the uploaded clip is the highlighted item.
  const measured=list.some(y=>y.source&&!isThumb(y)&&!String(y.note||'').startsWith('Clean frame'));
  const shown=list.filter(y=>!isThumb(y)&&!(y.source&&String(y.note||'').startsWith('Clean frame')));
  const hi=x=>measured?(x.source):(!x.source);
  return shown.sort((a,b)=>(hi(b)?1:0)-(hi(a)?1:0)).map((x,k)=>{const vid=x.mime.startsWith('video')&&!x.source;
    if(measured&&!x.source)return `<button title="${esc(x.note||'')}" onclick="mobPlay('${x.id}','${x.mime}')" style="background:none;border:none;padding:4px 2px;color:var(--ink3);font-size:11.5px;text-decoration:underline;cursor:pointer">original ${vid?'video':'photo'} &middot; ${mb(x.bytes)}</button>`;
    const lab=x.source?'Measured still':(vid?'Video uploaded':'Photo uploaded');
    return `<button title="${esc(x.note||'')}" onclick="mobPlay('${x.id}','${x.mime}')" style="display:inline-flex;align-items:center;gap:7px;padding:6px 12px 6px 8px;border-radius:10px;border:1px solid var(--teal);background:rgba(48,213,168,0.10);color:var(--teal);font-size:12.5px;font-weight:800;cursor:pointer">
      ${TICK}<span>${lab}${!x.source&&lr&&x.side==='both'?' (both sides)':''}</span><span style="font-weight:600;opacity:.75">${mb(x.bytes)}</span>${vid?'<span style="display:inline-flex;align-items:center;justify-content:center;width:20px;height:20px;border-radius:50%;background:var(--teal)"><svg width="10" height="10" viewBox="0 0 24 24" fill="#fff" style="margin-left:1px" aria-hidden="true"><path d="M7 4v16l13 -8z"/></svg></span>':''}</button>`;}).join('');
}
const noteLines=list=>list.filter(x=>x.note&&!x.source).map(x=>`<div style="font-size:11px;color:var(--ink3);margin-top:4px">Clip note: ${esc(x.note)}</div>`).join('');

// ---------- Program + sessions (owner, 14 Nov 2026) ----------
// A program is built by CODE on the server from his latest results (pancake: Smith's phase 1 tree; shoulders: our
// rules from the notes), shown as a draft, and only used once he starts it. Each session logs per drill the sets,
// the depth marker and whether he went deeper; the server returns next session's target (Smith's progression ladder).
let _mobDraft=null;
const progOf=pid=>(_mob.programs||[]).find(x=>x.pillar===pid&&x.status==='active');
const draftOf=pid=>(_mob.programs||[]).find(x=>x.pillar===pid&&x.status==='draft');
const setTxt=z=>(z.side?z.side+' ':'')+(z.reps!=null?z.reps+'r':'')+(z.hold_s!=null?z.hold_s+'s':'')+(z.kg?' @'+z.kg+'kg':'');
function doseLine(it,t){const d=it.dose||{}, sets=t&&t.sets||d.sets, reps=t&&t.reps!=null?t.reps:d.reps, hold=t&&t.hold_s!=null?t.hold_s:d.hold_s;
  const a=[];if(d.by_feel)a.push('by feel');else if(sets)a.push(sets+(String(sets)==='1'?' set':' sets'));if(reps)a.push(reps+(d.cr?' rounds':' reps'));if(hold)a.push(hold+' s hold');
  if(d.cr)a.push(d.cr);if(d.rest_s)a.push(d.rest_s+' s rest');
  return esc(a.join(' · '))+(it.unilateral?' &middot; each side':'')+(d.tempo?tempoGraphic(d.tempo):'');}
function itemRow(it,showTarget){const t=it.target;
  return `<div style="border-top:0.5px solid var(--border);padding:8px 0">
    <div style="display:flex;align-items:center;gap:8px"><span style="font-size:11px;font-weight:800;color:var(--teal);width:22px">${esc(it.code)}</span>
      <div style="flex:1;min-width:0"><div style="font-size:13px;font-weight:700">${esc(it.name)}${it.optional?' <span style="font-size:10px;color:var(--ink3)">optional</span>':''}</div>
      <div style="font-size:11px;color:var(--ink3)">${doseLine(it,showTarget?t:null)}</div></div>${lessonBtn(it)}</div>
    ${showTarget&&t?`<div style="font-size:12px;margin:4px 0 0 30px;color:var(--ink2)">${esc(t.text)}</div>`:''}
    ${!showTarget&&it.why?`<div style="font-size:11px;margin:3px 0 0 30px;color:var(--ink3)">${esc(it.why)}</div>`:''}
    ${(it.dose&&it.dose.filled&&it.dose.filled.length)?`<div style="font-size:10.5px;margin:2px 0 0 30px;color:var(--ink3)">${esc(it.dose.filled.join(', '))} from Smith's program design rules (his note gives none)</div>`:''}</div>`;}
function programBlock(p){
  if(!(_mob.program_pillars||['pancake','shoulder_flexion']).includes(p.id))return '';
  const a=progOf(p.id), d=draftOf(p.id);
  if(a){const sp=a.spec, n=a.sessions_done||0, N=a.sessions_per_phase||6;
    return `<div class="card" style="padding:12px 14px;margin:12px 0">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px"><div><div style="font-size:14px;font-weight:800">Phase ${a.phase} program</div>
        <div style="font-size:11px;color:var(--ink3)">Started ${a.started?fd(a.started):''} &middot; ${esc(sp.rules||'')}</div></div>${ring(Math.min(1,n/N),n>=N?'var(--teal)':'var(--amber)',n+'/'+N)}</div>
      ${a.retest_due?`<div style="font-size:12px;margin-top:8px;padding:8px;border-radius:6px;background:var(--surface2)"><b>Phase done.</b> Take a deload week, then retest (film the assessment) and build the next phase.</div>`:''}
      ${sp.items.map(it=>itemRow(it,true)).join('')}
      ${(sp.notes||[]).map(x=>`<div style="font-size:11px;color:var(--ink3);margin-top:6px">${esc(x)}</div>`).join('')}
      <button class="fd-btn" style="margin-top:10px" onclick="mobSessionOpen('${a.id}')">Log a session</button>
      ${sessionsList(a)}</div>`;}
  if(d)return draftCard(d.spec,d.id,p);
  if(_mobDraft&&_mobDraft.pillar===p.id)return draftCard(_mobDraft,null,p);
  return `<div class="card" style="padding:12px 14px;margin:12px 0"><div style="font-size:14px;font-weight:800">Program</div>
    <div style="font-size:12px;color:var(--ink3);margin:4px 0 8px">Built by code from your latest assessment: ${p.id==='pancake'?"Smith's pancake phase 1 decision tree":'our shoulder rules, written from the course notes'}. You see it as a draft first.</div>
    <button class="fd-btn" onclick="mobBuild('${p.id}')">Build my phase 1 program</button></div>`;
}
function draftCard(sp,id,p){
  if(!sp.ready){const qs=(p.questions||[]);
    return `<div class="card" style="padding:12px 14px;margin:12px 0"><div style="font-size:14px;font-weight:800">Program needs a bit more</div>
      ${(sp.missing||[]).map(m=>`<div style="font-size:12px;margin-top:4px">&bull; ${esc(m.why)}</div>`).join('')}
      ${qs.map(q=>`<label class="form-label" style="margin-top:8px">${esc(q.name)}</label><select id="mobq_${q.id}" style="width:100%;font-size:14px"><option value="">Choose</option>${q.options.map(o=>`<option value="${esc(o.value)}"${(sp.answers||{})[q.id]===o.value?' selected':''}>${esc(o.label)}</option>`).join('')}</select>`).join('')}
      <div style="font-size:11px;color:var(--ink3);margin-top:6px">Measure the tests above, answer any question here, then build again.</div>
      <button class="fd-btn" style="margin-top:8px" onclick="mobBuild('${p.id}')">Build again</button>
      <button class="btn-sm" style="margin-top:6px" onclick="mobDraftClear()">Close</button></div>`;}
  return `<div class="card" style="padding:12px 14px;margin:12px 0;border:1px solid var(--amber)">
    <div style="font-size:14px;font-weight:800">Draft: phase 1 program</div><div style="font-size:11px;color:var(--ink3)">${esc(sp.rules||'')} &middot; ${esc(sp.frequency||'')}</div>
    ${sp.items.map(it=>itemRow(it,false)).join('')}
    ${(sp.notes||[]).map(x=>`<div style="font-size:11px;color:var(--ink3);margin-top:6px">${esc(x)}</div>`).join('')}
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:10px">
      <button class="fd-btn" style="flex:1" onclick="mobStart('${p.id}',${id?`'${id}'`:'null'})">Start this program</button>
      ${id?`<button class="btn-sm" onclick="mobDiscard('${id}')">Discard</button>`:`<button class="btn-sm" onclick="mobKeepDraft('${p.id}')">Save as draft</button><button class="btn-sm" onclick="mobDraftClear()">Close</button>`}</div></div>`;
}
function sessionsList(a){const ss=(_mob.sessions||[]).filter(s=>s.program===a.id).slice().reverse();if(!ss.length)return '';
  return `<details style="margin-top:10px"><summary style="cursor:pointer;font-size:12px;font-weight:800">Sessions logged (${ss.length})</summary>
    ${ss.map(s=>`<div style="border-top:0.5px solid var(--border);padding:6px 0;font-size:12px"><div style="display:flex;justify-content:space-between"><b>${fd(s.date)}</b><button class="btn-sm" onclick="mobSessionDel('${s.id}')">Remove</button></div>
      ${s.items.filter(x=>x.code!=='_blocks').map(x=>`<div style="color:var(--ink2)">${esc(x.code)} ${esc(x.sets.map(setTxt).join(', '))}${x.marker?' &middot; '+esc(x.marker):''}${x.deeper==='yes'?' &middot; deeper':''}${x.warmup&&x.warmup.of?' &middot; warm-up '+x.warmup.sets_done+'/'+x.warmup.of:''}</div>`).join('')}
      ${s.note?`<div style="color:var(--ink3)">${esc(s.note)}</div>`:''}</div>`).join('')}</details>`;}
window.mobDraftClear=()=>{_mobDraft=null;renderMobility();};
window.mobBuild=async function(pid){
  const p=pillar(pid), answers={};(p.questions||[]).forEach(q=>{const e=document.getElementById('mobq_'+q.id);if(e&&e.value)answers[q.id]=e.value;});
  try{_mobDraft=await syncApi('/api/fitness/mobility/program/build',{method:'POST',body:JSON.stringify({pillar:pid,answers})});renderMobility();}
  catch(e){toast('Could not build it. Check your connection.');}
};
window.mobKeepDraft=async function(pid){try{await syncApi('/api/fitness/mobility/program',{method:'POST',body:JSON.stringify({pillar:pid,spec:_mobDraft,activate:false})});_mobDraft=null;await load();renderMobility();toast('Saved as a draft');}catch(e){toast('Could not save.');}};
window.mobStart=async function(pid,id){
  if(!confirm('Start this program? Your sessions will be logged against it.'))return;
  try{if(id)await syncApi('/api/fitness/mobility/program/'+id+'/start',{method:'POST'});
    else await syncApi('/api/fitness/mobility/program',{method:'POST',body:JSON.stringify({pillar:pid,spec:_mobDraft,activate:true})});
    _mobDraft=null;await load();renderMobility();toast('Program started');}catch(e){toast('Could not start it.');}
};
window.mobDiscard=async function(id){if(!confirm('Discard this draft?'))return;await syncApi('/api/fitness/mobility/program/'+id,{method:'DELETE'});await load();renderMobility();};
window.mobSessionDel=async function(id){if(!confirm('Remove this logged session?'))return;await syncApi('/api/fitness/mobility/session/'+id,{method:'DELETE'});await load();renderMobility();};
window.mobSessionOpen=function(id){_mobView='session:'+id;renderMobility();window.scrollTo(0,0);};

// the session screen: one card per drill, target first, then what he did
const nInt=x=>{const m=String(x==null?'':x).match(/[0-9]+/);return m?+m[0]:null;};
const isHold=(it)=>{const t=it.target||{}, d=it.dose||{};return t.hold_s!=null||(!d.reps&&!!d.hold_s);};
// warm-ups (lesson 06 cheatsheet): a ladder per drill to tick, then "reached ~85% of last session?"; bridge adds blocks
function warmBlock(it,k){const rows=it.warmup||[];if(!rows.length)return '';
  return `<div style="margin-top:8px;padding:8px;border-radius:6px;background:var(--surface2)">
    <div style="font-size:11px;font-weight:800;color:var(--ink3);text-transform:uppercase;letter-spacing:0.05em">Warm-up first &middot; same set-up and tempo</div>
    ${rows.map((r,i)=>`<label style="display:flex;align-items:flex-start;gap:8px;padding:4px 0;font-size:12.5px;cursor:pointer"><input type="checkbox" id="mobw_${k}_${i}" style="margin-top:2px"/>
      <span><b>${esc(r.label)}:</b> ${esc(r.do)} <span style="color:var(--ink3)">&middot; rest ${esc(r.rest)}</span></span></label>`).join('')}
    <div style="font-size:12px;margin-top:4px">Reached about 85% of last session's depth?</div>
    <div style="display:flex;gap:6px;margin-top:4px">${[['yes','Yes'],['no','Not near it']].map(([v,l])=>`<label class="btn-sm" style="cursor:pointer;display:flex;gap:4px;align-items:center"><input type="radio" name="mobw_${k}_r" value="${v}" onchange="mobWarmCheck(${k},this.value)"/>${l}</label>`).join('')}</div>
    <div id="mobw_${k}_msg"></div></div>`;}
window.mobWarmCheck=function(k,v){const m=document.getElementById(`mobw_${k}_msg`);if(!m)return;
  m.innerHTML=v==='no'?`<div style="font-size:12px;margin-top:6px;color:var(--amber)">${k<=1?"Smith: if you can't get near last session's range in the warm-up, you're not recovered. Take an extra rest day and come back.":'Fine to carry on lighter; note it.'}</div>`:'';};
function blockCards(pid,when){const bs=((_mob.blocks||{})[pid]||{})[when]||[];
  return bs.map(b=>`<div class="card" style="padding:12px 14px;margin-bottom:10px"><div style="display:flex;align-items:center;gap:8px"><div style="flex:1;font-size:14px;font-weight:800">${esc(b.name)}</div>${lessonBtn(b)}</div>
    <div style="font-size:12px;color:var(--ink3);margin:2px 0 4px">${esc(b.how)}</div>
    ${b.options.map((o,i)=>{const nm=typeof o==='string'?o:o.name;return `<label style="display:flex;gap:8px;align-items:center;font-size:12.5px;padding:3px 0;cursor:pointer"><input type="checkbox" data-blk="${esc(b.id)}" value="${esc(nm)}"/><span style="flex:1">${esc(nm)}</span>${typeof o==='object'?lessonBtn(o,'Demo'):''}</label>`;}).join('')}</div>`).join('');}

function renderSession(el,id){
  const a=(_mob.programs||[]).find(x=>x.id===id);if(!a){_mobView='list';return renderList(el);}
  const p=pillar(a.pillar);
  el.innerHTML=`${bigBack(`mobOpen('${a.pillar}')`,esc(p?p.name:'Back'))}
    <div style="font-size:18px;font-weight:800">Session ${(a.sessions_done||0)+1} of ${a.sessions_per_phase||6}</div>
    ${physioBanner()}
    <div style="font-size:12px;color:var(--ink3);margin:2px 0 8px">Warm up each drill first: 2-5 lighter sets until you reach 80-90% of last session's depth. If you can't get near it, rest another day.</div>
    <div style="display:flex;gap:8px;align-items:center;margin-bottom:10px"><label class="form-label" style="margin:0">Date</label><input id="mobSDay" type="date" value="${today()}" max="${today()}" class="fd-input" style="width:auto;font-size:14px"/></div>
    <div style="margin-bottom:10px">${lessonBtn(_mob.warmup_lesson||{},'How to warm up (lesson)')}</div>
    ${blockCards(a.pillar,'before')}
    <div id="mobWarnRest"></div>
    ${a.spec.items.map((it,k)=>{const t=it.target||{}, d=it.dose||{}, nS=Math.max(1,Math.min(6,t.sets||nInt(d.sets)||2));
      const hold=isHold(it), w=it.load&&it.load.uses_weight, sides=it.unilateral?['L','R']:[''], last=it.last;
      return `<div class="card" style="padding:12px 14px;margin-bottom:10px">
        <div style="display:flex;align-items:center;gap:8px"><span style="font-size:12px;font-weight:800;color:var(--teal)">${esc(it.code)}</span><div style="flex:1;font-size:14px;font-weight:800">${esc(it.name)}</div>${lessonBtn(it)}</div>
        <div style="font-size:12px;margin-top:4px"><b>Today:</b> ${doseLine(it,t)}</div>
        ${t.text?`<div style="font-size:12px;color:var(--ink2);margin-top:2px">${esc(t.text)}</div>`:''}
        ${last?`<div style="font-size:11px;color:var(--ink3);margin-top:4px">Last time: ${esc(last.sets.map(setTxt).join(', '))}${last.marker?' &middot; <b>'+esc(last.marker)+'</b>':''}</div>`:''}
        ${warmBlock(it,k)}
        <div style="font-size:11px;font-weight:800;color:var(--ink3);margin-top:8px;text-transform:uppercase;letter-spacing:0.05em">Working sets</div>
        <table style="width:100%;border-collapse:collapse;margin-top:6px;font-size:12px"><tr style="font-size:10px;color:var(--ink3)"><td style="width:28px">Set</td>${sides.map(sd=>`<td>${sd?SIDE[sd]+' ':''}${hold?'hold s':'reps'}</td>${w?`<td>${sd?sd+' ':''}kg</td>`:''}`).join('')}</tr>
          ${Array.from({length:nS},(_,i)=>`<tr><td style="padding:2px 0;color:var(--ink3)">${i+1}</td>${sides.map(sd=>`<td style="padding:2px 4px 2px 0"><input id="mobs_${k}_${i}_${sd||'x'}_v" type="number" inputmode="decimal" class="fd-input" style="font-size:14px;padding:6px" placeholder="${esc(hold?(t.hold_s==null?'':t.hold_s):(t.reps==null?'':t.reps))}"/></td>${w?`<td style="padding:2px 4px 2px 0"><input id="mobs_${k}_${i}_${sd||'x'}_kg" type="number" inputmode="decimal" class="fd-input" style="font-size:14px;padding:6px"/></td>`:''}`).join('')}</tr>`).join('')}</table>
        ${it.method!=='strength'?`<label class="form-label" style="margin-top:6px">Depth marker${it.marker&&it.marker.label?': '+esc(it.marker.label):''}</label>
        <input id="mobs_${k}_marker" class="fd-input" style="font-size:14px" placeholder="${last&&last.marker?'last: '+esc(last.marker):'e.g. 2 fingers, 3 blocks, 42 cm'}"/>
        <div style="display:flex;gap:6px;margin-top:6px">${[['yes','Deeper than last time'],['no','Not deeper']].map(([v,l])=>`<label class="btn-sm" style="cursor:pointer;display:flex;gap:4px;align-items:center"><input type="radio" name="mobs_${k}_deeper" value="${v}"/>${l}</label>`).join('')}</div>`:''}
        <input id="mobs_${k}_note" class="fd-input" style="font-size:13px;margin-top:6px" placeholder="Note (optional)"/>
        ${d.rest_s?`<button class="btn-sm" style="margin-top:6px" onclick="mobRest(${nInt(d.rest_s)||60})">Rest timer ${nInt(d.rest_s)||60} s</button>`:''}</div>`;}).join('')}
    ${blockCards(a.pillar,'after')}
    <input id="mobSNote" class="fd-input" style="font-size:13px;margin-bottom:8px" placeholder="Session note (how it felt, sleep, soreness)"/>
    <button class="fd-btn" onclick="mobSessionSave('${a.id}')">Save session</button>`;
}
window.mobSessionSave=async function(id){
  const a=(_mob.programs||[]).find(x=>x.id===id);if(!a)return;
  const items=a.spec.items.map((it,k)=>{const sides=it.unilateral?['L','R']:['x'], sets=[], hold=isHold(it);
    for(let i=0;i<8;i++)sides.forEach(sd=>{const v=document.getElementById(`mobs_${k}_${i}_${sd}_v`);if(!v||v.value==='')return;
      const kg=document.getElementById(`mobs_${k}_${i}_${sd}_kg`), row=hold?{hold_s:+v.value}:{reps:+v.value};
      if(kg&&kg.value!=='')row.kg=+kg.value;if(sd!=='x')row.side=sd;sets.push(row);});
    const mk=document.getElementById(`mobs_${k}_marker`), dp=document.querySelector(`input[name="mobs_${k}_deeper"]:checked`), nt=document.getElementById(`mobs_${k}_note`);
    const of=(it.warmup||[]).length, done=Array.from({length:of},(_,i)=>document.getElementById(`mobw_${k}_${i}`)).filter(e=>e&&e.checked).length;
    const rr=document.querySelector(`input[name="mobw_${k}_r"]:checked`);
    return {code:it.code,drill_id:it.drill_id,sets,marker:mk?mk.value:'',deeper:dp?dp.value:null,note:nt?nt.value:'',
      warmup:{sets_done:done,of,reached:rr?rr.value:null}};});
  const blocks=[];document.querySelectorAll('input[data-blk]').forEach(e=>{if(!e.checked)return;let b=blocks.find(x=>x.id===e.dataset.blk);if(!b)blocks.push(b={id:e.dataset.blk,picked:[]});b.picked.push(e.value);});
  const skipped=items.filter(x=>x.sets.length&&x.warmup.of&&x.warmup.sets_done<x.warmup.of).map(x=>x.code);
  if(skipped.length&&!confirm('Warm-up not completed for '+skipped.join(', ')+'. Save anyway?'))return;
  try{await syncApi('/api/fitness/mobility/session',{method:'POST',body:JSON.stringify({program:id,date:document.getElementById('mobSDay').value||today(),items,blocks,note:document.getElementById('mobSNote').value||''})});
    await load();_mobView=a.pillar;renderMobility();window.scrollTo(0,0);toast('Session saved');}
  catch(e){toast('Could not save. Log at least one set or marker, and check your connection.');}
};
window.mobRest=function(sec){
  const ov=document.createElement('div');ov.style.cssText='position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,0.9);display:flex;flex-direction:column;align-items:center;justify-content:center;color:#fff';
  let left=sec;ov.innerHTML=`<div style="font-size:13px;color:#aaa">Rest</div><div id="mobRT" style="font-size:72px;font-weight:800">${left}</div><button class="btn-sm" id="mobRX" style="margin-top:16px">Done</button>`;
  document.body.appendChild(ov);
  const beep=()=>{try{const c=new (window.AudioContext||window.webkitAudioContext)(),o=c.createOscillator();o.connect(c.destination);o.frequency.value=880;o.start();setTimeout(()=>{o.stop();c.close();},400);}catch(e){}};
  const iv=setInterval(()=>{left--;const e=ov.querySelector('#mobRT');if(e)e.textContent=Math.max(0,left);if(left<=0){clearInterval(iv);beep();if(navigator.vibrate)navigator.vibrate(300);setTimeout(()=>ov.remove(),1200);}},1000);
  ov.querySelector('#mobRX').onclick=()=>{clearInterval(iv);ov.remove();};
};

// ---------- Drill library (owner, 14 Nov 2026) ----------
// Every drill for the pillar from the course notes, grouped in Smith's session order (technique, isolated, main,
// attribute). Doses show only where his notes state them; each opens its lesson video and our cues in the app.
const SLOTS=[['technique','Technique','1 set, only where position matters'],['isolated','Isolated','2-3 sets, the weak link'],
  ['main','Main (compound)','3-4 sets, brings it together'],['attribute','Specific attribute','2-3 sets: active, isometric, contract-relax']];
const METHOD={passive:'Passive',loaded:'Loaded',isometric:'Isometric',contract_relax:'Contract-relax',active:'Active',
  ballistic:'Ballistic',technique:'Technique',soft_tissue:'Soft tissue',strength:'Strength'};
function doseTxt(d){if(!d)return '';const a=[];
  if(d.sets)a.push(d.sets+' sets');if(d.reps)a.push(d.reps+' reps');if(d.hold_s)a.push(d.hold_s+' s hold');
  if(d.cr)a.push(d.cr);if(d.rest_s)a.push(d.rest_s+' s rest');return a.join(' &middot; ')+(d.tempo?tempoGraphic(d.tempo):'');}
const listHtml=(t,xs)=>xs&&xs.length?`<div style="font-size:11px;font-weight:800;color:var(--ink3);margin-top:6px;text-transform:uppercase;letter-spacing:0.05em">${t}</div>${xs.map(x=>`<div style="font-size:12px;margin-top:2px">&bull; ${esc(x)}</div>`).join('')}`:'';
function drillRow(x){const ds=doseTxt(x.dose);
  return `<details style="border-top:0.5px solid var(--border);padding:7px 0"><summary style="cursor:pointer;list-style:none;display:flex;align-items:center;gap:8px">
      <div style="flex:1;min-width:0"><div style="font-size:13px;font-weight:700">${esc(x.name)}${x.unilateral?' <span style="font-size:10px;color:var(--ink3)">each side</span>':''}</div>
        <div style="font-size:11px;color:var(--ink3)">${esc(METHOD[x.method]||'Method not stated')}${ds?' &middot; '+ds:''}</div></div>
      ${lessonBtn(x)}</summary>
    <div style="padding:4px 0 2px 2px">
      ${x.marker&&x.marker.label?`<div style="font-size:12px;margin-top:4px;padding:6px 8px;border-radius:6px;background:var(--surface2)"><b>Log each session:</b> ${esc(x.marker.label)}</div>`:''}
      ${x.load&&x.load.uses_weight?`<div style="font-size:12px;margin-top:4px"><b>Weight:</b> ${esc(x.load.start||'not stated')}${x.load.how_to_choose?' &middot; '+esc(x.load.how_to_choose):''}</div>`:''}
      ${listHtml('Cues',x.cues)}${listHtml('Common mistakes',x.mistakes)}${listHtml('Progress by',x.progressions)}${listHtml('Make it easier',x.regressions)}
      ${!ds?'<div style="font-size:11px;color:var(--ink3);margin-top:6px">His notes give no sets or reps for this drill; the program sets them from the design rules.</div>':''}</div></details>`;}
function drillBlock(p){
  const ds=(_mob.drills||[]).filter(x=>(x.pillars||[]).includes(p.id));if(!ds.length)return '';
  return `<details class="card" style="padding:12px 14px;margin-bottom:12px"><summary style="cursor:pointer;font-size:13px;font-weight:800">Drill library &middot; ${ds.length} drills</summary>
    <div style="font-size:11px;color:var(--ink3);margin:4px 0 2px">In session order. Tap a drill for cues; Watch plays the lesson.</div>
    ${SLOTS.map(([k,n,h])=>{const xs=ds.filter(x=>x.slot===k);return xs.length?`<div style="margin-top:10px"><div style="font-size:12px;font-weight:800">${n} <span style="font-weight:400;color:var(--ink3)">${h}</span></div>${xs.map(drillRow).join('')}</div>`:'';}).join('')}</details>`;
}

const _mobEdit=new Set();
window.mobEditToggle=(id,on)=>{if(!on)mobForgetTyped(id);on?_mobEdit.add(id):_mobEdit.delete(id);renderMobility();
  setTimeout(()=>{const e=document.getElementById('mobt_'+id);if(e)e.scrollIntoView({block:'start'});},40);};
// the recorded result: per side the number(s), when, how (auto or by hand), its still; editing is a deliberate tap
function recordBlock(p,t,day){
  const allMed=(_mob.media||[]).filter(m=>m.pillar===p.id&&m.test===t.id&&m.date===day);
  const rows=t.sides.map(sd=>{const c=resFor(p.id,t.id,sd,day);
    const vals=t.measures.filter(m=>showIf(m,fromRes(c))&&(!m.group||c.some(x=>x.measure===m.key))).map(m=>{const r=c.find(x=>x.measure===m.key);return `<div style="display:flex;align-items:baseline;gap:8px;flex-wrap:wrap">
        ${t.measures.length>1?`<span style="font-size:11px;color:var(--ink3)">${esc(m.label)}</span>`:''}<span style="font-size:20px;font-weight:800;color:var(--teal)">${esc(fmtV(m,r))}</span>${r&&r.provisional?'<span style="font-size:10px;color:var(--amber);font-weight:800">PROVISIONAL</span>':''}</div>`;}).join('');
    const still=allMed.filter(x=>x.source&&!isThumb(x)&&!String(x.note||'').startsWith('Clean frame')&&(x.side===sd||x.side==='both'));
    const fo=formOnly(t), mine=x=>x.side===sd||x.side==='both';
    const fthumb=fo?(allMed.filter(x=>isThumb(x)&&mine(x)).pop()||allMed.filter(x=>!x.source&&String(x.mime).startsWith('image')&&mine(x)).pop()):null;
    const fclip=fthumb?(fthumb.source?allMed.find(x=>x.id===fthumb.source):fthumb):null;
    const how=still.length&&/auto-detected/.test(still[still.length-1].note||'')?'auto-measured':still.length?'measured on the clip':fthumb?'typed in, form clip saved':'typed in';
    const th=still.length?still[still.length-1]:null;
    return `<div style="display:flex;align-items:center;gap:10px;padding:8px 0;border-top:0.5px solid var(--border)">${icon('check','var(--teal)',18)}
      <div style="flex:1;min-width:0">${t.sides.length>1?`<div style="font-size:12px;font-weight:800;color:var(--ink2)">${SIDE[sd]}</div>`:''}${vals}
        <div style="font-size:11px;color:var(--ink3)">${fd(day)} &middot; ${how}</div></div>
      ${th?`<img data-thumb="${esc(th.id)}" alt="Measured still" onclick="mobPlay('${th.id}','${th.mime}')" style="width:96px;height:72px;object-fit:cover;border-radius:8px;background:var(--surface2);border:1px solid var(--teal);cursor:pointer;flex-shrink:0"/>`:''}
      ${!th&&fthumb?`<div onclick="mobPlay('${esc((fclip||fthumb).id)}','${esc((fclip||fthumb).mime)}')" title="Form clip" style="position:relative;width:96px;height:72px;flex-shrink:0;cursor:pointer"><img data-thumb="${esc(fthumb.id)}" alt="Form clip" style="width:96px;height:72px;object-fit:cover;border-radius:8px;background:var(--surface2);border:1px solid var(--teal)"/>${fclip&&String(fclip.mime).startsWith('video')?'<span style="position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);display:flex;align-items:center;justify-content:center;width:28px;height:28px;border-radius:50%;background:rgba(0,0,0,0.55)"><svg width="12" height="12" viewBox="0 0 24 24" fill="#fff" style="margin-left:2px" aria-hidden="true"><path d="M7 4v16l13 -8z"/></svg></span>':''}</div>`:''}</div>`;}).join('');
  const clips=allMed.filter(x=>!x.source), stills=allMed.filter(x=>x.source&&!String(x.note||'').startsWith('Clean frame'));
  const uniq=[...new Map(stills.map(x=>[x.side+'|'+x.note,x])).values()];
  return `<div style="margin-top:10px">${rows}

    <button style="background:none;border:none;padding:6px 0;color:var(--ink3);font-size:12px;text-decoration:underline;cursor:pointer" onclick="mobEditToggle('${t.id}',true)">Redo or edit this test</button></div>`;
}

// ---------- Force couple calculator (Smith lesson 149, decoded 11 Nov 2026; built 15 Nov 2026, owner) ----------
// The numbers are DATA on the push test (`calculator`): rep factors, push-up hand-height factors, the % of the estimated
// 1RM for each stabiliser. Code computes; nothing is guessed. Push-up load = bodyweight x hand-height factor; dip load =
// bodyweight + added weight; 1RM = load / rep factor; target for 5 reps = 1RM x the stabiliser's %, to 0.1 kg.
function fcCalc(p){
  const ft=p.tests.find(x=>x.calculator);if(!ft)return null;const C=ft.calculator;
  const rs=(_mob.results||[]).filter(r=>r.pillar===p.id&&r.test===ft.id);
  const days=[...new Set(rs.filter(r=>r.measure==='reps').map(r=>r.date))].sort(), d=days[days.length-1];
  if(!d)return{ft,C,err:'Do the force couple push test first: its result sets the dumbbell weight for each stabiliser test.'};
  const g=k=>rs.find(r=>r.date===d&&r.measure===k)||{};
  const dip=g('method').label==='Dip', bw=parseFloat(g('bodyweight_kg').value), reps=Math.round(parseFloat(g('reps').value)), add=parseFloat(g('added_kg').value)||0;
  const rf=C.rep_factor[String(reps)];
  if(!rf)return{ft,C,d,err:'The push test needs 1 to 6 reps to calculate (logged '+reps+'). Make it harder and retest.'};
  if(!(bw>0))return{ft,C,d,err:'Add your bodyweight to the push test to calculate the targets.'};
  let load;if(dip)load=bw+add;else{const ef=C.pushup_elevation[g('elevation').label];
    if(ef==null)return{ft,C,d,err:'Pick the push-up hand height on the push test to calculate the targets.'};load=bw*ef;}
  const orm=load/rf, pct=C.pct[dip?'dip':'push'], tg={};
  const step=parseFloat(C.dumbbell_step_kg)||2, db={};
  Object.entries(C.targets).forEach(([tid,k])=>{const x=orm*pct[k];tg[tid]=Math.round(x*10)/10;
    db[tid]=Math.max(step,Math.round((Math.floor(x/step+0.5+1e-9))*step*10)/10);});
  return{ft,C,d,dip,reps,orm,tg,db,step};
}
window.mobFcCalc=fcCalc;
function fcBlock(p,t){
  const isPush=!!t.calculator, isStab=!isPush&&p.tests.some(x=>x.calculator&&x.calculator.targets[t.id]);
  if(!isPush&&!isStab)return '';
  const c=fcCalc(p);if(!c)return '';
  const box=h=>`<div style="font-size:12.5px;margin-top:6px;padding:8px 10px;border-radius:8px;background:var(--surface2);line-height:1.5">${h}</div>`;
  if(c.err)return box(esc(c.err));
  const src=`from your ${c.dip?'dip':'push-up'} test on ${esc(c.d)}, ${c.reps} rep${c.reps>1?'s':''}`;
  if(isStab)return box(`<b>Use the ${c.db[t.id]} kg dumbbell for ${c.C.pass_reps} reps</b> (exact target ${c.tg[t.id]} kg, rounded to the nearest ${c.step} kg; ${src}). 4 s lowering, as many strict reps as you can. ${c.C.pass_reps}+ reps = not limiting your shoulder range.`);
  const repsOf=(tid,sd)=>{const r=(_mob.results||[]).filter(x=>x.pillar===p.id&&x.test===tid&&x.side===sd&&x.measure==='reps_exact').sort((a,b)=>a.date<b.date?-1:a.date>b.date?1:0).pop();
    return r&&r.value!=null?Math.round(parseFloat(r.value)):null;};
  const rows=[], low=[], untested=[];
  Object.keys(c.C.targets).forEach(tid=>{const st=p.tests.find(x=>x.id===tid);if(!st)return;const nm=(c.C.names||{})[tid]||st.name;
    const per=st.sides.map(sd=>({sd,n:repsOf(tid,sd)}));
    const cells=per.map(x=>x.n==null?`<span style="color:var(--ink3)">${x.sd} not tested</span>`:`<span style="color:${x.n>=c.C.pass_reps?'var(--teal)':'var(--amber)'};font-weight:700">${x.sd} ${x.n}</span>`).join(' &middot; ');
    const tested=per.filter(x=>x.n!=null);if(!tested.length)untested.push(nm);
    const worst=tested.length?Math.min(...tested.map(x=>x.n)):null;if(worst!=null&&worst<c.C.pass_reps)low.push({nm,worst});
    rows.push(`<div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap"><span>${esc(nm)}: <b>${c.db[tid]} kg</b> <span style="color:var(--ink3);font-size:11px">(exact ${c.tg[tid]})</span></span><span>${cells}</span></div>`);});
  low.sort((a,b)=>a.worst-b.worst);
  const verdict=low.length?`<b>Train:</b> ${low.slice(0,2).map(x=>esc(x.nm)+' ('+x.worst+' reps)').join(', ')}${low.length>2?', the weakest two of '+low.length+' under '+c.C.pass_reps:''}.`
    :untested.length?'':`<b>No stabiliser is limiting your range</b> (all ${c.C.pass_reps}+ reps).`;
  return box(`<b>Stabiliser targets for ${c.C.pass_reps} reps</b> (${src}; estimated 1RM ${Math.round(c.orm*10)/10} kg; dumbbells rounded to the nearest ${c.step} kg)<div style="margin-top:4px;display:grid;gap:3px">${rows.join('')}</div>`
    +(verdict?`<div style="margin-top:6px">${verdict}</div>`:'')+(untested.length?`<div style="margin-top:4px;color:var(--ink3)">Still to test: ${untested.map(esc).join(', ')} (max 2 a session).</div>`:''));
}

function renderPillar(el,p){
  if(!p){_mobView='list';return renderList(el);}
  const s=pillarState(p);
  const anyDays=[...new Set([...(_mob.results||[]),...(_mob.media||[])].filter(r=>r.pillar===p.id).map(r=>r.date))].sort();
  const day=_mobDay||anyDays[anyDays.length-1]||today();
  const days=[...new Set((_mob.results||[]).filter(r=>r.pillar===p.id).map(r=>r.date))].sort();
  const mediaDay=(t,side)=>clipsOf(p.id,t).filter(m=>m.side===side&&m.date===day);
  el.innerHTML=`${bigBack('mobBack()','All pillars')}
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap"><span style="font-size:18px;font-weight:800">${esc(p.name)}</span>${chip(s.status)}
      <label style="margin-left:auto;display:flex;align-items:center;gap:5px;font-size:12px;color:var(--ink2)"><input type="checkbox" ${focusIds().has(p.id)?'checked':''} onchange="mobFocus('${p.id}',this.checked)"/>Focus pillar</label></div>
    ${programBlock(p)}
    ${gridBlock(p,s)}
    ${gapBlock(p)}
    ${todoBlock(todos(p),8,'Still to do')}
    ${drillBlock(p)}
    ${p.setup?`<div style="font-size:12px;color:var(--ink2);margin:6px 0 4px;line-height:1.5">${esc(p.setup)}</div>`:''}
    <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:6px">${lessonBtn({name:p.name+' assessment',lesson_slug:p.lesson_slug,lesson_course:p.lesson_course,youtube:p.youtube},'Watch the assessment lesson')}
      ${p.lesson?`<a href="${esc(p.lesson)}" target="_blank" rel="noopener" style="font-size:12px;color:var(--blue)">On Smith's site</a>`:''}</div>
    ${(p.extra_lessons||[]).length?`<div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:6px">${p.extra_lessons.map(x=>lessonBtn(x,x.name)).join('')}</div>`:''}
    ${p.sheets&&(p.sheets.pages||[]).length?`<button class="btn-sm" onclick="mobSheets('${p.id}')" style="display:inline-flex;align-items:center;gap:7px;margin-top:8px;font-weight:800;padding:6px 14px;border-radius:999px;border:1px solid var(--teal);color:var(--teal);background:transparent"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 3v4a1 1 0 0 0 1 1h4"/><path d="M17 21h-10a2 2 0 0 1 -2 -2v-14a2 2 0 0 1 2 -2h7l5 5v11a2 2 0 0 1 -2 2z"/><path d="M9 13h6"/><path d="M9 17h6"/></svg>${esc(p.sheets.label||"Read Smith's instructions")}</button>`:''}
    <div style="display:flex;gap:8px;align-items:center;margin:12px 0">
      <label class="form-label" style="margin:0">Assessment date</label>
      <input type="date" value="${day}" max="${today()}" class="fd-input" style="width:auto;font-size:14px" onchange="mobDay(this.value)"/></div>
    ${p.tests.map((t,i)=>{const both=t.sides.length>1?mediaDay(t.id,'both'):[];
      const prov=t.sides.some(sd=>resFor(p.id,t.id,sd,day).some(r=>r.provisional));
      // measured = a record, not a form (owner 14 Nov 2026); "Redo or edit" unlocks it
      const done=t.sides.every(sd=>{const c=resFor(p.id,t.id,sd,day);return needed(t,c).every(m=>c.some(r=>r.measure===m.key));});
      const lock=done&&!_mobEdit.has(t.id);
      return `<div class="card" id="mobt_${t.id}" style="padding:12px 14px;margin-bottom:10px;scroll-margin-top:70px">
      <div style="font-size:14px;font-weight:800">${i+1}. ${esc(t.name)}${t.role?` <span style="font-size:10px;font-weight:700;color:var(--ink3)">${t.role==='active'?'ACTIVE':'PASSIVE'}</span>`:''}</div>
      ${t.camera&&!t.no_media?`<div style="font-size:12px;color:var(--ink2);margin-top:4px;padding:6px 8px;border-radius:6px;background:var(--surface2)"><b>Camera:</b> ${esc(t.camera)}<div style="margin-top:4px;color:var(--ink3)">${CAM_TIP}</div></div>`:''}
      ${t.position?`<div style="margin-top:8px"><img data-pos="${esc(t.position.img)}" alt="Correct position" onclick="mobPosBig(this)" style="width:100%;max-width:420px;aspect-ratio:16/9;object-fit:contain;scroll-margin-top:90px;border-radius:8px;background:var(--surface2);cursor:zoom-in;display:block"/>
        <div style="font-size:11.5px;color:var(--ink2);margin-top:3px"><b>Correct position:</b> ${esc(t.position.caption||'')}</div></div>`:''}
      ${holdOf(t)?holdGraphic(holdOf(t)):''}
      ${t.benchmark?`<div style="font-size:12px;margin-top:4px"><b>Benchmark:</b> ${esc(t.benchmark)}</div>`:''}
      ${t.tempo?tempoGraphic(t.tempo)+(t.tempo_note?`<div style="font-size:11px;color:var(--ink3);margin-top:2px">${esc(t.tempo_note)}</div>`:''):''}
      ${fcBlock(p,t)}
      ${t.cue?`<div style="font-size:12px;color:var(--ink2);margin-top:4px;line-height:1.45">${esc(t.cue)}</div>`:''}
      ${t.lesson_slug||t.youtube||(t.extra_lessons||[]).length?`<div style="margin-top:6px;display:flex;gap:6px;flex-wrap:wrap">${lessonBtn({name:t.name,lesson_slug:t.lesson_slug,lesson_course:t.lesson_course,youtube:t.youtube},'Watch how')}${(t.extra_lessons||[]).map(x=>lessonBtn(x,x.name)).join('')}</div>`:''}
      ${lock?recordBlock(p,t,day):''}
      ${!lock&&!t.no_media&&t.sides.length>1&&(t.one_clip||both.length)?`<div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:8px">${clipBtns(both,true)}
        ${t.one_clip?(recOK(p,t)?recBtn(p.id,t.id,'both','Record in the app (both sides)'):'')+upBtn(formOnly(t)?'Film your form (optional, one clip, both sides)':'Upload video or photo (one clip, both sides)',p.id,t.id,'both'):''}
        <span id="mobup_${t.id}_both" style="font-size:11px;color:var(--ink3)"></span></div>${noteLines(both)}`:''}
      ${lock?'':t.sides.map(sd=>{const cur=resFor(p.id,t.id,sd,day), med=mediaDay(t.id,sd);
        return `<div style="margin-top:10px;padding-top:8px;border-top:0.5px solid var(--border)">
          ${t.sides.length>1?`<div style="font-size:12px;font-weight:800;color:var(--ink2)">${SIDE[sd]}</div>`:''}
          ${t.measures.map(m=>inputFor(p,t,sd,m,cur)).join('')}
          ${t.no_media||t.one_clip&&!med.length?'':`<div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:8px">${clipBtns(med)}
            ${t.one_clip?'':(recOK(p,t)?recBtn(p.id,t.id,sd):'')+upBtn(formOnly(t)?'Film your form (optional)':(recOK(p,t)?'Or upload a video or photo':'Upload video or photo'),p.id,t.id,sd)}
            <span id="mobup_${t.id}_${sd}" style="font-size:11px;color:var(--ink3)"></span></div>${noteLines(med)}`}</div>`;}).join('')}
      ${lock?'':`
      <button class="fd-btn" style="margin-top:8px" onclick="mobSave('${p.id}','${t.id}')">Save ${esc(t.name)}</button>
      ${done?`<button class="btn-sm" style="margin-top:6px" onclick="mobEditToggle('${t.id}',false)">Cancel</button>`:''}`}</div>`;}).join('')}
    ${days.length?historyBlock(p,days):''}`;
}

function spark(vals){
  if(vals.length<2)return '';
  const lo=Math.min(...vals), hi=Math.max(...vals), W=56, H=16, sp=hi-lo||1;
  const pts=vals.map((v,i)=>`${(i/(vals.length-1)*W).toFixed(1)},${(H-2-(v-lo)/sp*(H-4)).toFixed(1)}`).join(' ');
  return `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" aria-hidden="true"><polyline points="${pts}" fill="none" stroke="var(--teal)" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round"/></svg>`;
}
function historyBlock(p,days){
  const rows=[];
  p.tests.forEach(t=>t.sides.forEach(s=>t.measures.forEach(m=>{
    const pts=days.map(d=>{const r=resFor(p.id,t.id,s,d).find(x=>x.measure===m.key);return r?{d,r}:null;}).filter(Boolean);
    if(!pts.length)return;
    const show=x=>fmtV(m,x.r)+(x.r.provisional?'*':'');
    const first=pts[0], last=pts[pts.length-1];
    rows.push(`<tr style="border-top:0.5px solid var(--border)"><td style="padding:4px 0">${esc(t.name)}${t.sides.length>1?' &middot; '+SIDE[s]:''}<div style="font-size:10px;color:var(--ink3)">${esc(m.label)}</div></td>
      <td style="text-align:right">${esc(show(first))}<div style="font-size:10px;color:var(--ink3)">${fd(first.d)}</div></td>
      <td style="text-align:right;font-weight:800">${pts.length>1?esc(show(last))+`<div style="font-size:10px;color:var(--ink3);font-weight:400">${fd(last.d)}</div>`:'&mdash;'}</td>
      <td style="text-align:right;width:60px">${spark(pts.map(x=>x.r.value).filter(v=>v!=null))}</td></tr>`);
  })));
  return `<div class="card" style="padding:12px 14px;margin-top:4px"><div style="font-size:13px;font-weight:800;margin-bottom:6px">History</div>
    <table style="width:100%;border-collapse:collapse;font-size:12px"><tr style="font-size:10px;color:var(--ink3)"><td></td><td style="text-align:right">Baseline</td><td style="text-align:right">Latest</td><td style="text-align:right">Trend</td></tr>${rows.join('')}</table>
    ${rows.some(r=>r.includes('*'))?'<div style="font-size:10.5px;color:var(--ink3);margin-top:6px">* provisional</div>':''}</div>`;
}

window.mobSave=async function(pid,tid){
  const p=pillar(pid), t=p.tests.find(x=>x.id===tid);
  const anyDays=[...new Set([...(_mob.results||[]),...(_mob.media||[])].filter(r=>r.pillar===pid).map(r=>r.date))].sort();
  const day=_mobDay||anyDays[anyDays.length-1]||today();
  const provisional=false;   // no provisional results (owner 15 Nov 2026)
  try{
    const per=t.sides.map(s=>{const values={};t.measures.forEach(m=>{if(!showIf(m,domGet(t,s)))return;const e=document.getElementById(`mob_${t.id}_${s}_${m.key}`);if(e&&e.value!=='')values[m.key]=m.kind==='number'?+e.value:e.value;});return [s,values];});
    // nothing filled in is not a save (owner 15 Nov 2026: an empty save said "Saved" and stored nothing)
    if(!per.some(([,v])=>Object.keys(v).length)){toast('Nothing filled in, so nothing was saved');return;}
    document.querySelectorAll('[data-mobmiss]').forEach(x=>x.remove());
    t.measures.forEach(m=>t.sides.forEach(sd=>{const e=document.getElementById(`mob_${t.id}_${sd}_${m.key}`);if(e)e.style.outline='';}));
    const miss=[];
    per.forEach(([sd,values])=>{if(!Object.keys(values).length)return;
      const rs=Object.keys(values).map(k=>({measure:k,value:values[k],label:typeof values[k]==='string'?values[k]:null}));
      needed(t,rs).filter(m=>!m.angle&&!(m.key in values)).forEach(m=>miss.push([sd,m]));});
    if(miss.length){
      miss.forEach(([sd,m])=>{const e=document.getElementById(`mob_${t.id}_${sd}_${m.key}`);if(!e)return;
        e.style.outline='2px solid var(--red)';e.style.outlineOffset='1px';
        const n=document.createElement('div');n.setAttribute('data-mobmiss','1');n.style.cssText='font-size:12px;font-weight:800;color:var(--red);margin-top:3px';
        n.textContent='Needed before this can save';e.insertAdjacentElement('afterend',n);});
      const first=document.getElementById(`mob_${t.id}_${miss[0][0]}_${miss[0][1].key}`);if(first)first.scrollIntoView({block:'center'});
      const names=miss.map(([sd,m])=>m.label+(t.sides.length>1?' ('+SIDE[sd]+')':''));
      toast('Not saved. Missing: '+names.join(', '));return;}
    let saved=0;
    for(const [s,values] of per){if(!Object.keys(values).length)continue;
      const r=await syncApi('/api/fitness/mobility/result',{method:'POST',body:JSON.stringify({date:day,pillar:pid,test:tid,side:s,values,provisional})});
      saved+=(r&&r.saved)||0;}
    if(!saved){toast('Nothing was saved. Check the fields and try again.');return;}
    mobForgetTyped(tid);_mobEdit.delete(tid);await load();renderMobility();toast('Saved');
  }catch(e){toast('Could not save. Check your connection.');}
};


// ---------- In-app recorder (owner 15 Nov 2026) ----------
// Films the test inside the app on a pillar/test marked `recorder`: front camera at 1x by default, the screen kept on, a
// get-ready countdown, then the test's own hold timed and called out (pre-generated ElevenLabs cues, beeps, the phone's
// voice as a fallback), recording stops 2 s after "Done" and uploads into the test and side. The clip note carries the
// hold window ("hold 10-25 s"), so Auto-measure reads only that stretch. The preview is NOT mirrored: it shows what the
// saved video shows. MP4 is asked for first; a WebM-only phone is converted to MP4 on the box.
const recOK=(p,t)=>!!t&&!t.no_media&&!!((p&&p.recorder)||t.recorder)&&!!(navigator.mediaDevices&&navigator.mediaDevices.getUserMedia&&window.MediaRecorder);
const REC_ICON='<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 10l4.553 -2.276a1 1 0 0 1 1.447 .894v6.764a1 1 0 0 1 -1.447 .894l-4.553 -2.276v-4z"/><path d="M3 8a2 2 0 0 1 2 -2h8a2 2 0 0 1 2 2v8a2 2 0 0 1 -2 2h-8a2 2 0 0 1 -2 -2z"/></svg>';
const recBtn=(pid,tid,sd,label)=>`<button onclick="mobRecord('${pid}','${tid}','${sd}')" style="display:flex;align-items:center;justify-content:center;gap:8px;width:100%;box-sizing:border-box;padding:12px 14px;margin-bottom:6px;border:2px solid var(--teal);border-radius:10px;color:#fff;background:var(--teal);font-size:14px;font-weight:800;cursor:pointer">${REC_ICON}<span>${esc(label||'Record in the app')}</span></button>`;
const _cues={};
async function loadCues(){for(const n of ['get_ready','hold','done','n1','n2','n3','n4','n5','n6','n7','n8','n9','n10']){if(_cues[n])continue;
  try{const r=await fetch(API_BASE+'/api/fitness/cue/'+n,{headers:{'Authorization':'Bearer '+syncToken()}});if(r.ok)_cues[n]=URL.createObjectURL(await r.blob());}catch(e){}}}
const CUE_WORDS={get_ready:'Get into position',hold:'Hold',done:'Done. Relax.'};
function cue(n){try{if(_cues[n]){new Audio(_cues[n]).play().catch(()=>{});return;}
  const w=CUE_WORDS[n]||(n[0]==='n'?String(+n.slice(1)):'');if(w&&window.speechSynthesis)speechSynthesis.speak(new SpeechSynthesisUtterance(w));}catch(e){}}
let _ac=null;
function beep(f,ms){try{_ac=_ac||new (window.AudioContext||window.webkitAudioContext)();const o=_ac.createOscillator(),g=_ac.createGain();o.frequency.value=f;o.connect(g);g.connect(_ac.destination);
  g.gain.setValueAtTime(0.3,_ac.currentTime);g.gain.exponentialRampToValueAtTime(0.001,_ac.currentTime+ms/1000);o.start();o.stop(_ac.currentTime+ms/1000);}catch(e){}}
const recMime=()=>['video/mp4;codecs=avc1','video/mp4','video/webm;codecs=vp9','video/webm;codecs=vp8','video/webm'].find(m=>{try{return MediaRecorder.isTypeSupported(m);}catch(e){return false;}})||'';
const holdSecs=t=>{const m=String(holdOf(t)||'').match(/(\d+)(?:-(\d+))?/);return m?+(m[2]||m[1]):5;};
async function uploadRecorded(blob,type,pid,tid,side,day,note,prog){
  const st=await syncApi('/api/fitness/mobility/media',{method:'POST',body:JSON.stringify({date:day,pillar:pid,test:tid,side,mime:type,bytes:blob.size,note})});
  if(!st||!st.id)throw new Error('start');const step=st.chunk||8000000;
  for(let i=0,off=0;off<blob.size;i++,off+=step){
    const r=await fetch(API_BASE+'/api/fitness/mobility/media/'+st.id+'/'+i,{method:'PUT',headers:{'Authorization':'Bearer '+syncToken(),'Content-Type':'application/octet-stream'},body:blob.slice(off,off+step)});
    if(!r.ok)throw new Error('chunk '+i);prog(Math.min(100,Math.round((off+step)/blob.size*100)));}
  await syncApi('/api/fitness/mobility/media/'+st.id+'/finish',{method:'POST'});return st.id;}
window.mobRecord=async function(pid,tid,side){
  const p=pillar(pid), t=p&&p.tests.find(x=>x.id===tid);if(!t)return;
  const holdS=holdSecs(t);let prep=10, facing='user';
  try{prep=+(localStorage.getItem('mobRecPrep20')||20)||20;facing=localStorage.getItem('mobRecFacing')||'user';}catch(e){}
  const anyDays=[...new Set([...(_mob.results||[]),...(_mob.media||[])].filter(r=>r.pillar===pid).map(r=>r.date))].sort();
  const day=_mobDay||anyDays[anyDays.length-1]||today();
  const ov=document.createElement('div');ov.style.cssText='position:fixed;inset:0;z-index:10000;background:#000;color:#fff;overflow:hidden';
  ov.innerHTML=`<div style="position:absolute;inset:0"><video playsinline muted autoplay style="position:absolute;inset:0;width:100%;height:100%;object-fit:cover;background:#000"></video>
    <div data-big style="position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;pointer-events:none;text-align:center;padding:0 16px;text-shadow:0 2px 14px #000"></div>
    <button data-back aria-label="Back" style="position:absolute;top:8px;left:8px;z-index:2;width:46px;height:46px;border-radius:50%;border:none;background:rgba(0,0,0,0.5);color:#fff;display:flex;align-items:center;justify-content:center;cursor:pointer"><svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 6l-6 6l6 6"/></svg></button>
    <div style="position:absolute;top:20px;left:64px;right:10px;font-size:13px;font-weight:800;text-shadow:0 1px 6px #000">${esc(t.name)}${side!=='both'?' &middot; '+SIDE[side]:''} &middot; hold ${holdS} s</div>
    <div data-rec style="position:absolute;top:40px;left:64px;display:none;align-items:center;gap:6px;font-size:12px;font-weight:800;color:#ff5a5a"><span style="width:10px;height:10px;border-radius:50%;background:#ff3b3b"></span>REC</div></div>
    <div data-bar style="position:absolute;left:0;right:0;bottom:0;display:flex;gap:8px;flex-wrap:wrap;justify-content:center;align-items:center;padding:14px 10px 16px;background:linear-gradient(to top,rgba(0,0,0,0.7),rgba(0,0,0,0))"></div>`;
  document.body.appendChild(ov);
  // v194 (owner 15 Nov 2026): no true full screen unless the phone insists: Android shows its own "to exit full screen"
  // banner every time. Ask for rotation first; only if that is refused go full screen and ask again.
  const land=async()=>{if(!(screen.orientation&&screen.orientation.lock))return;
    try{await screen.orientation.lock('any');return;}catch(e){}
    try{if(ov.requestFullscreen&&!document.fullscreenElement)await ov.requestFullscreen({navigationUI:'hide'});}catch(e){}
    try{await screen.orientation.lock('any');}catch(e){try{await screen.orientation.lock('landscape');}catch(x){}}};
  const v=ov.querySelector('video'), big=ov.querySelector('[data-big]'), bar=ov.querySelector('[data-bar]'), dot=ov.querySelector('[data-rec]');
  ov.querySelector('[data-back]').onclick=()=>cleanup();
  let stream=null, rec=null, chunks=[], wake=null, timers=[], stopped=false;
  const cleanup=()=>{stopped=true;timers.forEach(clearTimeout);try{if(rec&&rec.state!=='inactive'){rec.onstop=null;rec.stop();}}catch(e){}
    try{stream&&stream.getTracks().forEach(x=>x.stop());}catch(e){}try{wake&&wake.release();}catch(e){}unland();ov.remove();};
  function unland(){try{screen.orientation&&screen.orientation.unlock&&screen.orientation.unlock();}catch(e){}
    try{if(document.fullscreenElement&&document.exitFullscreen)document.exitFullscreen();}catch(e){}}
  const openCam=async()=>{try{stream&&stream.getTracks().forEach(x=>x.stop());}catch(e){}stream=null;
    const tries=[{facingMode:facing,width:{ideal:1920},height:{ideal:1080},frameRate:{ideal:30}},{facingMode:facing},true];
    let err=null;
    for(let round=0;round<2&&!stream;round++){for(const vc of tries){try{stream=await navigator.mediaDevices.getUserMedia({audio:false,video:vc});break;}
        catch(e){err=e;if(e&&e.name==='NotAllowedError')throw e;}}
      if(!stream)await new Promise(r=>setTimeout(r,700));}
    if(!stream)throw err||new Error('no camera');
    v.srcObject=stream;try{await v.play();}catch(e){}};
  const show=(main,sub,col)=>{big.innerHTML=`${main!==''?`<div style="font-size:min(30vw,32vh);font-weight:900;line-height:1;color:${col||'#fff'}">${main}</div>`:''}${sub?`<div style="font-size:20px;font-weight:800;margin-top:8px">${sub}</div>`:''}`;};
  const btn=(label,fn,primary)=>{const b=document.createElement('button');b.className='btn-sm';b.textContent=label;
    b.style.cssText='font-size:15px;font-weight:800;padding:10px 16px;'+(primary?'background:var(--teal);color:var(--on-teal);border-color:var(--teal)':'');b.onclick=fn;return b;};
  const sel=document.createElement('select');sel.style.cssText='font-size:14px;width:auto';
  [5,10,15,20,30].forEach(x=>{const o=document.createElement('option');o.value=x;o.textContent=x+' s to get ready';if(x===prep)o.selected=true;sel.appendChild(o);});
  sel.onchange=()=>{prep=+sel.value;try{localStorage.setItem('mobRecPrep20',prep);}catch(e){}};
  const flip=btn('Switch camera',async()=>{facing=facing==='user'?'environment':'user';try{localStorage.setItem('mobRecFacing',facing);}catch(e){}
    try{await openCam();}catch(e){toast('That camera is not available');}});
  bar.append(sel,flip,btn('Start',()=>run(),true),btn('Cancel',cleanup));
  const camFail=e=>{const n=e&&e.name||'';show('',n==='NotAllowedError'?'Camera permission is off for this app. Allow it in the browser site settings, then try again.'
      :n==='NotReadableError'||n==='AbortError'?'The camera is busy (another app or tab may be using it). Close it and try again.'
      :'The camera did not start ('+esc(n||(e&&e.message)||'unknown')+').');
    const again=btn('Try camera again',async()=>{again.remove();try{await openCam();await land();show('','Set the phone, check you are in frame, then tap Start');}catch(x){camFail(x);}},true);bar.prepend(again);};
  try{await openCam();await land();show('','Set the phone, check you are in frame, then tap Start');}
  catch(e){camFail(e);}
  loadCues();
  const at=(sec,fn)=>timers.push(setTimeout(()=>{if(!stopped)fn();},Math.round(sec*1000)));
  async function run(){
    if(!stream)return;
    try{_ac=_ac||new (window.AudioContext||window.webkitAudioContext)();_ac.resume();}catch(e){}
    try{if(navigator.wakeLock)wake=await navigator.wakeLock.request('screen');}catch(e){}
    bar.innerHTML='';bar.append(btn('Stop and discard',cleanup));
    const mime=recMime();chunks=[];
    try{rec=new MediaRecorder(stream,mime?{mimeType:mime,videoBitsPerSecond:8000000}:{videoBitsPerSecond:8000000});}catch(e){rec=new MediaRecorder(stream);}
    rec.ondataavailable=e=>{if(e.data&&e.data.size)chunks.push(e.data);};
    rec.start(1000);dot.style.display='flex';
    cue('get_ready');
    for(let k=prep;k>0;k--)at(prep-k,()=>{show(k,'Get into position','#ffd166');if(k<=3){if(k<prep)cue('n'+k);beep(660,150);}});
    at(prep,()=>{cue('hold');beep(990,350);});
    for(let k=holdS;k>0;k--)at(prep+holdS-k,()=>{show(k,'Hold','#30d5a8');if(k<=3&&k<holdS)cue('n'+k);});
    at(prep+holdS,()=>{show('Done','Relax');cue('done');beep(990,600);});
    at(prep+holdS+2,()=>finish(prep,prep+holdS));
  }
  function finish(a,b){
    if(stopped)return;dot.style.display='none';
    rec.onstop=()=>{const type=(rec.mimeType||'video/webm').split(';')[0];const blob=new Blob(chunks,{type});
      try{stream.getTracks().forEach(x=>x.stop());}catch(e){}
      const send=async()=>{bar.innerHTML='';
        try{await uploadRecorded(blob,type,pid,tid,side,day,'In-app recording, hold '+a+'-'+b+' s',pc=>show('','Saving the clip '+pc+'%'));
          try{wake&&wake.release();}catch(e){}stopped=true;unland();ov.remove();await load();renderMobility();toast('Recorded and saved. Tap the clip, then Auto-measure.');}
        catch(e){show('','Upload failed. Check your connection.');bar.append(btn('Try again',send,true),btn('Discard',cleanup));}};
      send();};
    rec.stop();
  }
};

window.mobUpload=async function(inp,pid,tid,side){
  const f=inp.files&&inp.files[0];if(!f)return;
  const st=document.getElementById(`mobup_${tid}_${side}`);
  const anyDays=[...new Set([...(_mob.results||[]),...(_mob.media||[])].filter(r=>r.pillar===pid).map(r=>r.date))].sort();
  const day=_mobDay||anyDays[anyDays.length-1]||today();
  const say=(t,p,s)=>upProgress(st,p,t,s);
  try{
    say('Starting upload',0,'busy');
    const start=await syncApi('/api/fitness/mobility/media',{method:'POST',body:JSON.stringify({date:day,pillar:pid,test:tid,side,mime:f.type||'video/mp4',bytes:f.size})});
    if(!start||!start.id)throw new Error('start');
    const step=start.chunk||8000000;
    for(let i=0,off=0;off<f.size;i++,off+=step){
      const r=await fetch(API_BASE+'/api/fitness/mobility/media/'+start.id+'/'+i,{method:'PUT',headers:{'Authorization':'Bearer '+syncToken(),'Content-Type':'application/octet-stream'},body:f.slice(off,off+step)});
      if(!r.ok)throw new Error('chunk '+i);
      say('Uploading '+(f.size>1e6?Math.round(f.size/1e6)+' MB':''),Math.min(100,Math.round((off+step)/f.size*100)),'busy');
    }
    say('Finishing',100,'busy');
    await syncApi('/api/fitness/mobility/media/'+start.id+'/finish',{method:'POST'});
    {const tt=pillar(pid)&&pillar(pid).tests.find(x=>x.id===tid);
     if(formOnly(tt)&&String(f.type||'video/mp4').startsWith('video')){try{say('Making the thumbnail',100,'busy');const th=await clipThumb(f);
       if(th&&th.blob){const s2=await syncApi('/api/fitness/mobility/media',{method:'POST',body:JSON.stringify({date:day,pillar:pid,test:tid,side,mime:'image/jpeg',bytes:th.blob.size,note:THUMB_NOTE,frame_s:Math.round(th.t*10)/10,source:start.id})});
         if(s2&&s2.id){await fetch(API_BASE+'/api/fitness/mobility/media/'+s2.id+'/0',{method:'PUT',headers:{'Authorization':'Bearer '+syncToken(),'Content-Type':'application/octet-stream'},body:th.blob});
           await syncApi('/api/fitness/mobility/media/'+s2.id+'/finish',{method:'POST'});}}}catch(e){}}}
    say('Uploaded',100,'done');
    await load();renderMobility();toast('Saved to Cortex');
  }catch(e){say('Upload failed: tap upload to try again',null,'fail');toast('Upload failed. Try again on wifi.');}
  inp.value='';
};

window.mobPlay=async function(id,mime){
  const ov=document.createElement('div');
  ov.style.cssText='position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,0.92);display:flex;flex-direction:column;align-items:center;justify-content:center;padding:16px;box-sizing:border-box';
  ov.innerHTML='<div style="color:#fff;font-size:13px">Loading&hellip;</div>';
  ov.onclick=e=>{if(e.target===ov){ov.remove();}};
  document.body.appendChild(ov);
  try{
    const r=await fetch(API_BASE+'/api/fitness/mobility/media/'+encodeURIComponent(id),{headers:{'Authorization':'Bearer '+syncToken()}});
    if(!r.ok)throw new Error('http');
    const url=URL.createObjectURL(await r.blob());
    const rec=mediaRec(id);
    ov.innerHTML=(mime.startsWith('video')?`<video src="${url}" controls playsinline autoplay style="max-width:100%;max-height:78vh;border-radius:10px"></video>`
      :`<img src="${url}" style="max-width:100%;max-height:78vh;border-radius:10px"/>`)
      +(rec&&rec.note?`<div style="color:#ccc;font-size:12px;margin-top:8px;text-align:center;max-width:520px">${esc(rec.note)}</div>`:'')
      +`<div style="display:flex;gap:10px;margin-top:12px;flex-wrap:wrap;justify-content:center">${hasAngle(id)&&!(rec&&rec.source)?`${mime.startsWith('video')&&hasPose(id)?`<button class="btn-sm" id="mobAuto" style="background:var(--teal);color:var(--on-teal);border-color:var(--teal)">Auto-measure</button>`:''}<button class="btn-sm" id="mobMeasure"${mime.startsWith('video')&&hasPose(id)?'':' style="background:var(--teal);color:var(--on-teal);border-color:var(--teal)"'}>Measure ${mime.startsWith('video')?'this frame by hand':'angle'}</button>`:''}<button class="btn-sm" id="mobDel">Delete</button><button class="btn-sm" id="mobClose">Close</button></div>`
      +(mime.startsWith('video')&&hasAngle(id)?'<div id="mobAutoMsg" style="color:#aaa;font-size:11px;margin-top:8px;text-align:center;max-width:520px">'+(hasPose(id)?'Auto-measure finds your end range and reads the angle. Or pause on your best position and measure by hand.':'Pause on your best position, then tap Measure.')+'</div>':'');
    ov.querySelector('#mobClose').onclick=()=>{URL.revokeObjectURL(url);ov.remove();};
    const mBtn=ov.querySelector('#mobMeasure');
    if(mBtn)mBtn.onclick=()=>{const src=ov.querySelector('video,img');if(src.tagName==='VIDEO')src.pause();mobMeasure(src,id,ov);};
    const aBtn=ov.querySelector('#mobAuto');
    if(aBtn)aBtn.onclick=()=>mobAutoMeasure(ov.querySelector('video'),id,ov,aBtn,ov.querySelector('#mobAutoMsg'));
    ov.querySelector('#mobDel').onclick=async()=>{if(!confirm('Remove this clip?'))return;await fetch(API_BASE+'/api/fitness/mobility/media/'+encodeURIComponent(id),{method:'DELETE',headers:{'Authorization':'Bearer '+syncToken()}});ov.remove();await load();renderMobility();};
  }catch(e){console.warn('mobPlay',e);ov.innerHTML='<div style="color:#fff">Could not load it.</div>';setTimeout(()=>ov.remove(),1500);}
};

// ---------- Lesson viewer (owner, 14 Nov 2026) ----------
// A drill or test names its lesson as {course, slug} (our private copy on Cortex, streamed through a short-lived
// signed link) and/or {youtube} (played from YouTube). Our note for the lesson shows under the video.
function noteHtml(md){
  return String(md||'').split('\n').filter(l=>!/^Library:/.test(l)).map(l=>{
    if(/^# /.test(l))return `<div style="font-size:14px;font-weight:800;margin:4px 0 6px">${esc(l.slice(2))}</div>`;
    if(!l.trim())return '<div style="height:6px"></div>';
    const s=esc(l).replace(/^App:/,'<b>App:</b>').replace(/^- /,'&bull; ');
    return `<div style="margin:2px 0">${s}</div>`;}).join('');
}
window.mobLesson=async function(course,slug,yt,title,vimeo){
  const ov=document.createElement('div');
  ov.style.cssText='position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,0.94);overflow-y:auto;padding:16px;box-sizing:border-box';
  ov.innerHTML='<div style="color:#fff;font-size:13px;text-align:center;margin-top:40vh">Loading&hellip;</div>';
  document.body.appendChild(ov);
  const close=()=>{const v=ov.querySelector('video');if(v){v.pause();v.removeAttribute('src');v.load();}ov.remove();};
  let L=null;
  if(course&&slug){try{L=await syncApi('/api/fitness/course/'+encodeURIComponent(course)+'/'+encodeURIComponent(slug));}catch(e){L=null;}}
  const vid=L&&L.video_url?`<video src="${API_BASE+L.video_url}" controls playsinline preload="metadata" style="width:100%;max-height:60vh;border-radius:10px;background:#000"></video>`
    :vimeo?`<div style="position:relative;width:100%;padding-top:56.25%"><iframe src="https://player.vimeo.com/video/${encodeURIComponent(vimeo)}?dnt=1" allow="autoplay; fullscreen; picture-in-picture" allowfullscreen style="position:absolute;inset:0;width:100%;height:100%;border:0;border-radius:10px"></iframe></div>`
    :yt?`<div style="position:relative;width:100%;padding-top:56.25%"><iframe src="https://www.youtube-nocookie.com/embed/${encodeURIComponent(String(yt).split('@')[0])}?rel=0&playsinline=1${String(yt).includes('@')?'&start='+(parseInt(String(yt).split('@')[1])||0):''}" allow="autoplay; encrypted-media; picture-in-picture; fullscreen" allowfullscreen style="position:absolute;inset:0;width:100%;height:100%;border:0;border-radius:10px"></iframe></div>`
    :'<div style="color:#aaa;font-size:13px;padding:20px 0;text-align:center">No video for this one yet.</div>';
  ov.innerHTML=`<div style="max-width:760px;margin:0 auto">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:10px">
      <div style="color:#fff;font-size:15px;font-weight:800">${esc(title||'Lesson')}</div><button class="btn-sm" id="mobLClose">Close</button></div>
    ${vid}
    ${L&&L.note?`<div style="background:var(--surface);color:var(--ink);border-radius:10px;padding:12px 14px;margin-top:12px;font-size:12.5px;line-height:1.5">${noteHtml(L.note)}</div>`:''}</div>`;
  ov.querySelector('#mobLClose').onclick=close;
};
// one button for any item that carries a lesson
// (registered by index, so a name with an apostrophe cannot break the onclick)
const _lessons=[];
window.mobLessonN=i=>{const x=_lessons[i];if(x)mobLesson(x.c,x.s,x.y,x.n,x.v);};
const lessonBtn=(x,label)=>{const s=x.lesson_slug||'', y=x.youtube||'', v=x.vimeo||'';
  if(!s&&!y&&!v)return '';
  const i=_lessons.push({c:s?(x.lesson_course||'mftk'):'',s,y,v,n:x.name})-1;
  return `<button class="btn-sm" style="display:inline-flex;align-items:center;gap:7px;font-weight:800;padding:4px 12px 4px 4px;border-radius:999px;border:1px solid var(--teal);color:var(--teal);background:transparent" onclick="event.stopPropagation();mobLessonN(${i})"><span style="display:inline-flex;align-items:center;justify-content:center;width:24px;height:24px;border-radius:50%;background:var(--teal);flex-shrink:0"><svg width="12" height="12" viewBox="0 0 24 24" fill="#fff" aria-hidden="true" style="margin-left:2px"><path d="M7 4v16l13 -8z"/></svg></span>${label||'Watch'}</button>`;};

// ---------- Tap to measure (owner, 8 Nov 2026; per-test angle definitions 9 Nov 2026) ----------
// The frame (a paused video or a photo) is drawn on a canvas and he taps the points the measure's `angle` spec names.
// Code computes the angle by its mode: "inside" = the angle at the middle point; "flex" = 180 minus it (how far the
// joint has folded, so a fold and a leg lift read on one scale); "vertical" = two points, the line's angle from a
// plumb line. Saving writes it into that test's measure for the day and the chosen side (other values kept), with
// the provisional flag, and uploads the marked-up frame as a still carrying the clip and the second it came from.
const CLEAN_NOTE='Clean frame, no angle lines';
// FORM CLIPS (owner 15 Nov 2026): a test with nothing measured from the video (reps, choices) still takes an optional
// clip as a record of technique for review (Smith, a coach, a report). On upload the phone makes a small thumbnail
// from the clip and stores it as a still noted THUMB_NOTE with `source` = the clip; the saved result shows it, a tap plays.
const THUMB_NOTE='Form clip thumbnail';
const isThumb=x=>String(x&&x.note||'').startsWith(THUMB_NOTE);
const formOnly=t=>!!t&&!t.no_media&&angleMeasures(t).length===0;
async function clipThumb(file){const u=URL.createObjectURL(file);try{const v=document.createElement('video');v.muted=true;v.playsInline=true;v.preload='auto';v.src=u;
  await new Promise((res,rej)=>{v.onloadeddata=res;v.onerror=rej;setTimeout(rej,15000);});
  const t=Math.min(1.5,(v.duration||3)/3);await new Promise(res=>{v.onseeked=res;v.currentTime=t;setTimeout(res,3000);});
  const k=Math.min(1,640/(v.videoWidth||640)), c=document.createElement('canvas');c.width=Math.round((v.videoWidth||640)*k);c.height=Math.round((v.videoHeight||360)*k);
  c.getContext('2d').drawImage(v,0,0,c.width,c.height);return{blob:await new Promise(r=>c.toBlob(r,'image/jpeg',0.8)),t};}finally{URL.revokeObjectURL(u);}}
// the hold time pulled out of the cue so it cannot be missed (owner, 14 Nov 2026: it was buried at the end)
// the hold as a big graphic at the tempo graphic's size (owner 15 Nov 2026: a reference before and after the test)
const holdGraphic=h=>{const m=String(h).match(/^([0-9]+(?:-[0-9]+)?) ?s$/);const n=m?m[1]:h;
  return `<div style="display:flex;align-items:stretch;gap:4px;margin:8px 0 2px;max-width:320px" aria-label="Hold ${esc(h)}">
    <div style="display:flex;align-items:center;font-size:10px;font-weight:800;color:var(--ink3);text-transform:uppercase;letter-spacing:0.05em;writing-mode:vertical-rl;transform:rotate(180deg)">Hold</div>
    <div style="flex:1;min-width:58px;text-align:center;padding:4px 8px 5px;border-radius:8px;background:var(--surface2)">
      <div style="font-size:26px;line-height:1.1;font-weight:800;color:var(--teal);font-variant-numeric:tabular-nums">${esc(n)}</div>
      <div style="font-size:10px;line-height:1.2;color:var(--ink2);margin-top:1px">seconds held for it to count</div></div></div>`;};
const holdOf=t=>{const m=String(t&&t.cue||'').match(/hold(?: (?:it|each|the [a-z ]+?))?(?: for)? ([0-9]+(?:-[0-9]+)? ?(?:s|sec|seconds))/i);return m?m[1].replace(/ ?(sec|seconds)$/,' s'):'';};
// Distance and lens (owner, 14 Nov 2026): Smith gives no distance, only 'whole body in frame, same spot every time';
// this is OUR guidance from camera geometry, labelled as such in the app.
const CAM_TIP='Our guide (Smith gives no distance): about 2.5 to 3 m away so your whole body fits with space around it; normal 1x lens, not ultra-wide (it bends lines and skews angles); square on to the movement with the joint you measure near the middle of the frame; tape the phone spot and your spot so retests match.';
const angleMeasures=t=>(t&&t.measures||[]).filter(m=>m.kind==='number'&&m.unit==='deg');
function mediaRec(id){return (_mob.media||[]).find(m=>m.id===id);}
function testOf(rec){const p=rec&&pillar(rec.pillar);return p&&p.tests.find(t=>t.id===rec.test);}
function hasAngle(id){return angleMeasures(testOf(mediaRec(id))).length>0;}
function angleAt(a,b,c){const v1=[a.x-b.x,a.y-b.y],v2=[c.x-b.x,c.y-b.y];
  const d=(v1[0]*v2[0]+v1[1]*v2[1])/(Math.hypot(v1[0],v1[1])*Math.hypot(v2[0],v2[1])||1);return Math.acos(Math.max(-1,Math.min(1,d)))*180/Math.PI;}
function fromVertical(a,b){const dx=b.x-a.x,dy=b.y-a.y,l=Math.hypot(dx,dy)||1;return Math.acos(Math.max(-1,Math.min(1,dy/l)))*180/Math.PI;}
const specOf=m=>(m&&m.angle)||{mode:'inside',points:['First point','The joint','Last point']};
const nPts=sp=>(sp.mode==='vertical'||sp.mode==='floor')?2:3;   // up_signed: elbow, wrist, other shoulder
const pivotOf=sp=>(sp.mode==='vertical'||sp.mode==='up_signed'||sp.mode==='floor')?0:1;
// "floor" = elbow then wrist: the forearm's angle from the flat floor line on the far side of the elbow (Smith's IR
// protractor: forearm straight up 90, flat on the floor 180). The line is level with the elbow, drawn by code.
const floorAngle=(e,w)=>Math.min(180,270-fromVertical(e,w));
const floorStub=(ctx,e,w,dash)=>{const L=Math.hypot(w.x-e.x,w.y-e.y),dir=w.x>=e.x?-1:1;ctx.save();ctx.setLineDash([dash,dash*0.8]);
  ctx.strokeStyle='#ffffff';ctx.beginPath();ctx.moveTo(e.x,e.y);ctx.lineTo(e.x+dir*L,e.y);ctx.stroke();ctx.restore();};
function readAngle(sp,pts){
  if(pts.length<nPts(sp))return null;
  if(sp.mode==='vertical')return fromVertical(pts[0],pts[1]);
  if(sp.mode==='floor')return floorAngle(pts[0],pts[1]);
  if(sp.mode==='up_signed'){const e=pts[0],w=pts[1],o=pts[2],dx=w.x-e.x,dy=w.y-e.y,l=Math.hypot(dx,dy)||1;
    const a=Math.acos(Math.max(-1,Math.min(1,-dy/l)))*180/Math.PI, out=Math.sign(e.x-o.x)||1;
    return (dx*out>=0?1:-1)*a;}
  const a=angleAt(pts[0],pts[1],pts[2]);return sp.mode==='flex'?180-a:a;
}
window.mobAngleAt=angleAt;window.mobReadAngle=readAngle;

// ---------- Auto-measure (owner, 9 Nov 2026) ----------
// A pose model (MediaPipe Pose Landmarker) runs IN THE BROWSER: the clip never leaves the phone. It finds the joints
// in every frame, code reads the angle with the same readAngle the tap tool uses, and the end-range frame per side
// is chosen by code (median of 5 neighbouring frames, so one jittery frame cannot win). Which joints and which side
// is the measure's `angle.pose` spec, which is data: {joints:[...], side:"visible"|"each"|"lifted", best:"max"|"min"}.
// "other:ankle" = the ankle of the other leg. He then accepts the points or drags one; the number is never a guess.
const MP_VER='0.10.14', MP_BASE='https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@'+MP_VER;
const MP_MODEL='https://storage.googleapis.com/mediapipe-models/pose_landmarker/pose_landmarker_full/float16/latest/pose_landmarker_full.task';
const LMI={shoulder:[11,12],elbow:[13,14],wrist:[15,16],hip:[23,24],knee:[25,26],ankle:[27,28],heel:[29,30],toe:[31,32],ear:[7,8]};
const VIS_MIN=0.35;
let _poseP=null, _poseTs=0;
function poseLoader(){
  if(_poseP)return _poseP;
  _poseP=(async()=>{const v=await import(MP_BASE+'/vision_bundle.mjs');const fs=await v.FilesetResolver.forVisionTasks(MP_BASE+'/wasm');
    const o=d=>({baseOptions:{modelAssetPath:MP_MODEL,delegate:d},runningMode:'IMAGE',numPoses:1});
    try{return await v.PoseLandmarker.createFromOptions(fs,o('GPU'));}catch(e){return await v.PoseLandmarker.createFromOptions(fs,o('CPU'));}})();
  _poseP.catch(()=>{_poseP=null;});
  return _poseP;
}
const poseSpecOf=t=>{const m=angleMeasures(t).find(x=>x.angle&&x.angle.pose);return m?{m,sp:specOf(m)}:null;};
function hasPose(id){return !!poseSpecOf(testOf(mediaRec(id)));}
function poseCandidates(P,L){
  // "other:" = the other side's joint; "mid:" = halfway between both; "high:"/"low:" = whichever of the pair is higher
  // or lower in the frame. Seen side-on the model often swaps left and right, so the leg lift is read by geometry.
  // "level:A@B" = a point level with joint A, under joint B: a line parallel to the floor (pancake, internal rotation)
  // "plumb:J" = a point straight below joint J in the frame: a true vertical with a level camera (Smith's Leahy line)
  const get=(n,s)=>{if(n.startsWith('plumb:')){const q=get(n.slice(6),s);return{x:q.x,y:Math.min(1,q.y+0.25),visibility:q.visibility};}
    if(n.startsWith('level:')){const [a2,b2]=n.slice(6).split('@'), pa=get(a2,s), pb=get(b2,s);
      return{x:pb.x,y:pa.y,visibility:Math.min(pa.visibility??1,pb.visibility??1)};}
    const [pre,j]=n.includes(':')?n.split(':'):['',n], A=L[LMI[j][0]], B=L[LMI[j][1]];
    if(pre==='mid')return{x:(A.x+B.x)/2,y:(A.y+B.y)/2,visibility:Math.min(A.visibility??1,B.visibility??1)};
    if(pre==='high')return A.y<B.y?A:B; if(pre==='low')return A.y<B.y?B:A;
    return L[LMI[j][pre==='other'?1-s:s]];};
  const cand=s=>{const pts=P.joints.map(n=>get(n,s));return{pts,vis:Math.min(...pts.map(p=>p.visibility==null?1:p.visibility))};};
  const sd=s=>s===0?'L':'R';   // the model's left is HIS left, whichever way he faces the camera
  if(P.side==='each'&&P.xside){
    // Left/right by POSITION in the frame, not the model's guess (owner 14 Nov 2026: it mirrored on the pec test).
    // xside 'left_is_left' = his left arm is on the left of the picture (filmed from the head end, lying on his back).
    const own=P.joints.map((n,i)=>n.startsWith('other:')?-1:i).filter(i=>i>=0);
    const a=cand(0), b=cand(1), mx=c=>own.reduce((z,i)=>z+c.pts[i].x,0)/own.length, [lft,rgt]=mx(a)<=mx(b)?[a,b]:[b,a];
    return P.xside==='left_is_left'?[{side:'L',...lft},{side:'R',...rgt}]:[{side:'R',...lft},{side:'L',...rgt}];}
  if(P.side==='each')return[0,1].map(s=>({side:sd(s),...cand(s)}));
  if(P.side==='lifted'){const s=L[LMI.ankle[0]].y<L[LMI.ankle[1]].y?0:1;return[{side:sd(s),...cand(s)}];}
  const a=cand(0),b=cand(1);return[{side:'both',...(a.vis>=b.vis?a:b)}];
}
const seekTo=(v,t)=>new Promise(res=>{let done=false;const fin=()=>{if(done)return;done=true;v.removeEventListener('seeked',fin);if(v.requestVideoFrameCallback){let ok=false;v.requestVideoFrameCallback(()=>{ok=true;res();});setTimeout(()=>{if(!ok)res();},400);}else res();};
  v.addEventListener('seeked',fin);setTimeout(fin,2000);v.currentTime=Math.min(t,Math.max(0,v.duration-0.05));});
// ---------- position + hold (owner, 14 Nov 2026: it measured him getting into position, not the held position) ----------
// posture: 'upright' = trunk within 35 deg of vertical; 'lying' = trunk more than 45 deg from vertical and the knees NOT
// well below the hips (lying, knees bent); 'all_fours' = trunk near horizontal and the knees well below the hips.
function postureOf(L){
  const m=(a,b)=>({x:(L[a].x+L[b].x)/2,y:(L[a].y+L[b].y)/2}), sh=m(11,12), hp=m(23,24), kn=m(25,26);
  const dx=sh.x-hp.x, dy=sh.y-hp.y, len=Math.hypot(dx,dy)||1e-6, fromVert=Math.acos(Math.min(1,Math.abs(dy)/len))*180/Math.PI;
  const kneeBelow=(kn.y-hp.y)/len;
  return {upright:fromVert<=35, horizontal:fromVert>=45, kneeBelow};
}
function postureOK(kind,L){if(!kind)return true;const p=postureOf(L);
  if(kind==='upright')return p.upright;
  if(kind==='lying')return p.horizontal&&p.kneeBelow<0.3;
  if(kind==='all_fours')return p.horizontal&&p.kneeBelow>=0.3;
  return true;}
// the best HELD position: a run of frames lasting the test's hold time, all in the right posture, the angle steady
// (spread <= 8 deg); its value is the median of the run (Smith: the average position held), its dots the frame nearest
function bestHeld(arr,best,holdS,step){
  // posture is judged per window (80% of its frames), so one borderline frame cannot break a real hold (owner 14 Nov:
  // all fours with a rounded back sits right on the old threshold and flickered)
  const ok=arr.filter(x=>x.vis>=VIS_MIN&&x.a!=null);
  const need=0.7*(holdS/step+1);let win=null;   // owner 14 Nov: the model loses an arm for a frame or two mid-hold
  for(let i=0;i<ok.length;i++){const w=[];for(let j=i;j<ok.length&&ok[j].t<=ok[i].t+holdS+1e-6;j++)w.push(ok[j]);
    if(w[w.length-1].t-w[0].t<holdS-step*1.5||w.length<need)continue;
    if(w.filter(x=>x.pos!==false).length<0.8*w.length)continue;
    const as=w.map(x=>x.a), med=as.slice().sort((a,b)=>a-b)[Math.floor(as.length/2)];
    if(as.filter(v=>Math.abs(v-med)<=6).length<0.8*as.length)continue;   // steady: 80% within 6 deg (owner 14 Nov)
    if(!win||(best==='min'?med<win.med:med>win.med))win={med,w};}
  if(!win)return null;
  const pick=win.w.reduce((a,b)=>Math.abs(b.a-win.med)<Math.abs(a.a-win.med)?b:a);
  // (kept for both-sides: the window's time span lets the other arm be read over the same moment)
  return {...pick,held:[win.w[0].t,win.w[win.w.length-1].t],med:Math.round(win.med*10)/10};
}
function bestOf(arr,best){
  const ok=arr.filter(x=>x.vis>=VIS_MIN&&x.a!=null);if(ok.length<3)return null;
  const sm=ok.map((x,i)=>{const w=ok.slice(Math.max(0,i-2),i+3).map(y=>y.a).sort((a,b)=>a-b);return w[Math.floor(w.length/2)];});
  let bi=0;sm.forEach((v,i)=>{if(best==='min'?v<sm[bi]:v>sm[bi])bi=i;});
  let pick=bi;for(let i=Math.max(0,bi-2);i<=Math.min(ok.length-1,bi+2);i++)if(Math.abs(ok[i].a-sm[bi])<Math.abs(ok[pick].a-sm[bi]))pick=i;
  return ok[pick];
}
async function poseScan(video,sp,prog,holdS,win){
  const lm=await poseLoader(), P=sp.pose, dur=video.duration, step=dur>40?0.25:0.2, W=video.videoWidth, H=video.videoHeight;
  const series={};video.pause();
  const _cv=document.createElement('canvas');_cv.width=W;_cv.height=H;
  // skip the first 5 s (getting into position, owner 14 Nov) when the clip still leaves room for the hold after it
  // an in-app recording knows when the hold was: read only that stretch (plus half a second each side)
  const t0=win?Math.max(0,win[0]-0.5):dur>=(holdS||3)+7?5:0, tEnd=win?Math.min(dur,win[1]+0.5):dur;
  for(let k=Math.round(t0/step);k*step<tEnd;k++){const t=Math.round(k*step*1000)/1000;
    await seekTo(video,t);
    _cv.getContext('2d').drawImage(video,0,0,W,H);
    const r=lm.detect(_cv), L=r&&r.landmarks&&r.landmarks[0];
    if(L){const pos=postureOK(P.posture,L);poseCandidates(P,L).forEach(c=>{const pts=c.pts.map(q=>({x:q.x*W,y:q.y*H}));(series[c.side]=series[c.side]||[]).push({t:Math.round(t*10)/10,a:readAngle(sp,pts),pts,vis:c.vis,pos});});
      if(P.range){for(const z of Object.values(series)){const q=z[z.length-1];if(q&&q.t===Math.round(t*10)/10&&(q.a<P.range[0]||q.a>P.range[1]))q.a=null;}}}
    prog(Math.min(1,(t-t0)/Math.max(0.1,tEnd-t0)));
  }
  const out={};Object.keys(series).forEach(s=>{let b=bestHeld(series[s],P.best,holdS||3,step);
    if(!b){b=bestHeld(series[s],P.best,Math.max(1.2,(holdS||3)/2),step);if(b)b.short=true;}
    if(b)out[s]=b;});
  if(P.side==='each'&&Object.keys(out).length===1&&series.L&&series.R){
    const have=Object.keys(out)[0], miss=have==='L'?'R':'L', [a0,a1]=out[have].held;
    const w=series[miss].filter(x=>x.t>=a0&&x.t<=a1&&x.vis>=VIS_MIN&&x.a!=null);
    if(w.length>=3){const as=w.map(x=>x.a).sort((a,b)=>a-b), med=as[Math.floor(as.length/2)];
      const pick=w.reduce((a,b)=>Math.abs(b.a-med)<Math.abs(a.a-med)?b:a);
      out[miss]={...pick,held:[a0,a1],med:Math.round(med*10)/10,shared:true};}}
  if(P.side==='each'&&out.L&&out.R){
    const lo=Math.max(out.L.held[0],out.R.held[0]), hi=Math.min(out.L.held[1],out.R.held[1]);
    const [w0,w1]=lo<=hi?[lo,hi]:out.L.held;
    const inW=s=>series[s].filter(x=>x.t>=w0&&x.t<=w1&&x.vis>=VIS_MIN&&x.a!=null);
    const med=a=>{const z=a.map(x=>x.a).sort((p,q)=>p-q);return z[Math.floor(z.length/2)];};
    const wl=inW('L'), wr=inW('R');
    if(wl.length&&wr.length){const ml=med(wl), mr=med(wr), byT={};wr.forEach(x=>byT[x.t]=x);
      let best=null;wl.forEach(x=>{const y=byT[x.t];if(!y)return;const sc=Math.abs(x.a-ml)+Math.abs(y.a-mr);if(!best||sc<best.sc)best={sc,x,y};});
      if(best){out.L={...best.x,held:[w0,w1],med:Math.round(ml*10)/10};out.R={...best.y,held:[w0,w1],med:Math.round(mr*10)/10};out._same=true;}}}
  return out;
}
window.mobPoseBest=bestOf;window.mobPoseCandidates=poseCandidates;
window.mobAutoMeasure=async function(video,id,ov,btn,msg){
  const ps=poseSpecOf(testOf(mediaRec(id)));if(!ps||!video)return;
  btn.disabled=true;btn.style.opacity=0.5;const say=t=>{if(msg)msg.textContent=t;};
  let wake=null;try{if(navigator.wakeLock)wake=await navigator.wakeLock.request('screen');}catch(e){}
  try{
    say('Loading the pose model (first time only)...');
    if(!video.duration||!isFinite(video.duration))await new Promise(r=>video.addEventListener('loadedmetadata',r,{once:true}));
    const hs=parseFloat(holdOf(testOf(mediaRec(id))))||3;
    const wm=String((mediaRec(id)||{}).note||'').match(/hold ([\d.]+)-([\d.]+) s/);
    const res=await poseScan(video,ps.sp,f=>say('Finding your held position... '+Math.round(f*100)+'%'),hs,wm?[+wm[1],+wm[2]]:null);
    // a one-sided test filmed one side per clip: the visible-side result belongs to the clip's own side
    {const rec=mediaRec(id), t=testOf(rec);if(res.both&&t&&!t.sides.includes('both')&&rec&&t.sides.includes(rec.side)){res[rec.side]=res.both;delete res.both;}}
    // the pose model can mirror left/right in some views (lying, filmed along the body); he corrects it once with
    // Swap and it is remembered for this test on this device (owner 14 Nov 2026, pec major)
    {const t2=testOf(mediaRec(id));let sw=false;try{sw=localStorage.getItem('mobSwap_'+(t2&&t2.id))==='1';}catch(e){}
     if(sw&&res.L&&res.R&&!(ps.sp.pose&&ps.sp.pose.xside)){const x=res.L;res.L=res.R;res.R=x;}}
    // a clip filed under one side (not a one-clip test) measures only that side, never the resting arm (owner 14 Nov)
    {const rc=mediaRec(id), tt=testOf(rc);if(rc&&tt&&!tt.one_clip&&(rc.side==='L'||rc.side==='R')&&res[rc.side]){const k=rc.side, v=res[k];for(const z of Object.keys(res))delete res[z];res[k]=v;}}
    const sides=Object.keys(res);
    if(!sides.length){say('No steady '+hs+' s hold in the test position found in this clip. Check the set-up and hold, refilm, or pause on your held position and measure by hand.');btn.disabled=false;btn.style.opacity=1;return;}
    await seekTo(video,res[sides[0]].t);
    if(res._same&&res.L&&res.R){mobMeasureBoth(video,id,ov,{m:ps.m,res});return;}
    delete res._same;
    mobMeasure(video,id,ov,{m:ps.m,res});
  }catch(e){say('Auto-measure could not start ('+(e&&e.message||'error')+'). Measure by hand instead.');btn.disabled=false;btn.style.opacity=1;}
  finally{try{if(wake)wake.release();}catch(e){}}
};

// ---------- both arms in one frame (owner 14 Nov 2026: "it should do two angles in one pic") ----------
// ---------- magnifier for dragging dots (owner 14 Nov 2026: the picture was too small to place a dot) ----------
function makeLoupe(cv){
  const D=150, Z=3, lp=document.createElement('canvas');lp.width=D;lp.height=D;
  lp.style.cssText='position:fixed;z-index:10001;width:'+D+'px;height:'+D+'px;border-radius:50%;border:3px solid #30d5a8;box-shadow:0 4px 18px rgba(0,0,0,.6);pointer-events:none;display:none;background:#000';
  document.body.appendChild(lp);
  return {show(e,img){const b=cv.getBoundingClientRect(), sx=cv.width/b.width, cx=(e.clientX-b.left)*sx, cy=(e.clientY-b.top)*sx;
      const g=lp.getContext('2d'), src=D/Z*sx;g.clearRect(0,0,D,D);g.save();g.beginPath();g.arc(D/2,D/2,D/2,0,7);g.clip();
      g.drawImage(img,cx-src/2,cy-src/2,src,src,0,0,D,D);g.restore();
      g.strokeStyle='#ffffff';g.lineWidth=1.5;g.beginPath();g.moveTo(D/2-12,D/2);g.lineTo(D/2+12,D/2);g.moveTo(D/2,D/2-12);g.lineTo(D/2,D/2+12);g.stroke();
      const top=e.clientY-D-40;lp.style.left=Math.max(4,Math.min(window.innerWidth-D-4,e.clientX-D/2))+'px';lp.style.top=(top<4?e.clientY+40:top)+'px';lp.style.display='block';},
    hide(){lp.style.display='none';}, remove(){lp.remove();}};
}

window.mobMeasureBoth=function(src,id,ov,auto){
  const rec=mediaRec(id), t=testOf(rec), m=auto.m, sp=specOf(m);
  const W=src.videoWidth, H=src.videoHeight, frameS=auto.res.L.t;
  const maxW=Math.min(window.innerWidth-16,1100), maxH=window.innerHeight*0.74, k=Math.min(maxW/W,maxH/H);
  const cv=document.createElement('canvas');cv.width=W;cv.height=H;
  cv.style.cssText='width:'+Math.round(W*k)+'px;max-width:100%;height:auto;border-radius:8px;touch-action:none';
  const ctx=cv.getContext('2d'), frame=document.createElement('canvas');frame.width=W;frame.height=H;frame.getContext('2d').drawImage(src,0,0,W,H);
  const P={L:auto.res.L.pts.map(q=>({x:q.x,y:q.y})),R:auto.res.R.pts.map(q=>({x:q.x,y:q.y}))}, R0=Math.max(10,W/90), COL={L:'#30d5a8',R:'#ffb020'};
  const tip=document.createElement('div');tip.style.cssText='color:#ddd;font-size:12px;margin-bottom:8px;text-align:center;max-width:560px';
  tip.textContent='Held '+auto.res.L.held[0]+' to '+auto.res.L.held[1]+' s; both arms read from the same frame ('+frameS+' s). Left is green, right is amber. Drag any dot that is off, then save.';
  const out=document.createElement('div');out.style.cssText='color:#fff;font-weight:800;font-size:15px;margin:10px 0 6px;text-align:center';
  const ang=s=>readAngle(sp,P[s]);
  const draw=()=>{ctx.drawImage(frame,0,0);['L','R'].forEach(s=>{const p=P[s];if(sp.level&&p.length>=2)p[0].y=p[1].y;ctx.lineWidth=Math.max(3,W/300);ctx.strokeStyle=COL[s];
      ctx.beginPath();ctx.moveTo(p[0].x,p[0].y);for(let i=1;i<p.length;i++)ctx.lineTo(p[i].x,p[i].y);ctx.stroke();
      if(sp.mode==='floor'&&p.length>1)floorStub(ctx,p[0],p[1],R0);
      p.forEach((q,i)=>{ctx.beginPath();ctx.arc(q.x,q.y,R0,0,7);ctx.fillStyle=i===pivotOf(sp)?'#ffffff':COL[s];ctx.fill();});
      const a=ang(s), pv=p[pivotOf(sp)];ctx.font='bold '+Math.round(W/26)+'px system-ui';ctx.lineWidth=Math.max(3,W/250);ctx.strokeStyle='#000';ctx.fillStyle=COL[s];
      const lab=(s==='L'?'L ':'R ')+Math.round(a)+'\u00b0';ctx.strokeText(lab,pv.x-R0*3,pv.y-R0*2.5);ctx.fillText(lab,pv.x-R0*3,pv.y-R0*2.5);});
    out.textContent='Left '+Math.round(ang('L'))+'\u00b0 \u00b7 Right '+Math.round(ang('R'))+'\u00b0';};
  const pos=e=>{const b=cv.getBoundingClientRect();return{x:(e.clientX-b.left)/b.width*W,y:(e.clientY-b.top)/b.height*H};};
  let drag=null;
  cv.addEventListener('pointerdown',e=>{e.preventDefault();const q=pos(e);let best=null;
    ['L','R'].forEach(s=>P[s].forEach((p,i)=>{const d=Math.hypot(p.x-q.x,p.y-q.y);if(d<R0*3&&(!best||d<best.d))best={s,i,d};}));drag=best;});
  const loupe=makeLoupe(cv);
  cv.addEventListener('pointermove',e=>{if(!drag)return;P[drag.s][drag.i]=pos(e);draw();loupe.show(e,cv);});
  cv.addEventListener('pointerup',()=>{drag=null;loupe.hide();});cv.addEventListener('pointerleave',()=>{drag=null;loupe.hide();});
  new MutationObserver((m,o)=>{if(!document.body.contains(ov)){loupe.remove();o.disconnect();}}).observe(document.body,{childList:true});
  const bar=document.createElement('div');bar.style.cssText='display:flex;gap:8px;flex-wrap:wrap;justify-content:center;align-items:center';
  const prov={checked:false};   // no provisional results (owner 15 Nov 2026)
  const save=document.createElement('button');save.className='btn-sm';save.textContent='Save both';save.style.cssText='background:var(--teal);color:var(--on-teal);border-color:var(--teal);font-weight:800';
  const close=document.createElement('button');close.className='btn-sm';close.textContent='Cancel';close.onclick=()=>ov.remove();
  ov.innerHTML='';ov.onclick=null;bar.append(save,close);ov.append(tip,cv,out,bar);draw();
  save.onclick=async()=>{save.disabled=true;save.textContent='Saving...';
    try{const done=[];
      for(const sd of ['L','R']){const a=Math.round(ang(sd)), values={};let wasProv=false;
        resFor(rec.pillar,rec.test,sd,rec.date).forEach(r=>{values[r.measure]=r.label!=null?r.label:r.value;if(r.provisional)wasProv=true;});
        values[m.key]=a;
        await syncApi('/api/fitness/mobility/result',{method:'POST',body:JSON.stringify({date:rec.date,pillar:rec.pillar,test:rec.test,side:sd,values,provisional:false})});
        done.push(SIDE[sd]+' '+Math.round(a)+'\u00b0');}
      const put=async(b,n)=>{const st=await syncApi('/api/fitness/mobility/media',{method:'POST',body:JSON.stringify({date:rec.date,pillar:rec.pillar,test:rec.test,side:'both',mime:'image/jpeg',bytes:b.size,note:n,frame_s:frameS,source:id})});
        if(st&&st.id){await fetch(API_BASE+'/api/fitness/mobility/media/'+st.id+'/0',{method:'PUT',headers:{'Authorization':'Bearer '+syncToken(),'Content-Type':'application/octet-stream'},body:b});
          await syncApi('/api/fitness/mobility/media/'+st.id+'/finish',{method:'POST'});}};
      await put(await new Promise(r=>cv.toBlob(r,'image/jpeg',0.85)),m.label+': '+done.join(', ')+', read at '+frameS+' s of the clip, auto-detected');
      await put(await new Promise(r=>frame.toBlob(r,'image/jpeg',0.9)),CLEAN_NOTE+', '+frameS+' s of the clip');
      ov.remove();await load();renderMobility();toast('Saved '+done.join(', '));
    }catch(e){save.disabled=false;save.textContent='Save both';toast('Could not save. Check your connection.');}};
};

window.mobMeasure=function(src,id,ov,auto){
  const rec=mediaRec(id), t=testOf(rec), ms=angleMeasures(t);
  const W=src.videoWidth||src.naturalWidth, H=src.videoHeight||src.naturalHeight;
  if(!W||!H){toast('Could not read this frame');return;}
  let frameS=src.tagName==='VIDEO'?Math.round(src.currentTime*10)/10:null;
  let m=auto?auto.m:ms[0], sp=specOf(m), moved=false;
  const maxW=Math.min(window.innerWidth-16,1100), maxH=window.innerHeight*0.74, k=Math.min(maxW/W,maxH/H);
  const cv=document.createElement('canvas');cv.width=W;cv.height=H;
  cv.style.cssText='width:'+Math.round(W*k)+'px;max-width:100%;height:auto;border-radius:8px;touch-action:none;cursor:crosshair';
  const ctx=cv.getContext('2d'), frame=document.createElement('canvas');frame.width=W;frame.height=H;frame.getContext('2d').drawImage(src,0,0,W,H);
  const pts=[], R=Math.max(10,W/90);
  const tip=document.createElement('div');tip.style.cssText='color:#ddd;font-size:12px;margin-bottom:8px;text-align:center;max-width:520px';
  const out=document.createElement('div');out.style.cssText='color:#fff;font-weight:800;font-size:15px;margin:10px 0 6px;text-align:center';
  const bar=document.createElement('div');bar.style.cssText='display:flex;gap:8px;flex-wrap:wrap;justify-content:center;align-items:center';
  const sel=(opts,cur)=>{const s=document.createElement('select');s.style.cssText='font-size:13px;width:auto';opts.forEach(([v,l])=>{const o=document.createElement('option');o.value=v;o.textContent=l;if(v===cur)o.selected=true;s.appendChild(o);});return s;};
  const pick=sel(ms.map(x=>[x.key,x.label]),m.key);if(ms.length<2)pick.style.display='none';
  const autoSides=auto?Object.keys(auto.res).filter(s=>t.sides.includes(s)):[];
  const _savedSides=new Set();
  const sides=t.sides, side=sel(sides.map(s=>[s,SIDE[s]]),autoSides[0]||(sides.includes(rec.side)?rec.side:sides[0]));if(sides.length<2)side.style.display='none';
  const loadAuto=async()=>{const r=auto&&auto.res[side.value];if(!r)return false;
    if(src.tagName==='VIDEO'&&Math.abs(src.currentTime-r.t)>0.05){await seekTo(src,r.t);frame.getContext('2d').drawImage(src,0,0,W,H);}
    frameS=r.t;pts.length=0;r.pts.forEach(q=>pts.push({x:q.x,y:q.y}));moved=false;return true;};
  const prov={checked:false};   // no provisional results (owner 15 Nov 2026)
  const save=document.createElement('button');save.className='btn-sm';save.textContent='Save angle';save.style.cssText='background:var(--teal);color:var(--on-teal);border-color:var(--teal)';
  const reset=document.createElement('button');reset.className='btn-sm';reset.textContent='Start again';
  const close=document.createElement('button');close.className='btn-sm';close.textContent='Cancel';close.onclick=()=>ov.remove();
  const setTip=()=>{if(auto&&auto.res[side.value]){const rr=auto.res[side.value];tip.textContent=(rr.short?'The model only saw your arm steadily for part of the hold, so this is read from that stretch. Check the dots carefully. ':'')+'Held '+rr.held[0]+' to '+rr.held[1]+' s (median of the hold '+Math.round(rr.med)+'°); shown at '+frameS+' s. Check the dots sit on your '+sp.points.join(', ').toLowerCase()+'; drag any that are off, then save.';return;}
    tip.textContent='Tap '+sp.points.map((p,i)=>i===pivotOf(sp)?p+' (yellow)':p).join(', then ')+'. Drag a point to adjust it.'+(sp.mode==='vertical'?' The dashed line is straight down.':sp.mode==='floor'?' The dashed line is the floor, level with your elbow.':sp.level?' The floor line snaps flat: put its dot anywhere on the side of your feet.':'');};
  // `level` (owner 15 Nov 2026): the first point is a floor point; it is held level with the vertex (point 2), so the
  // floor line is always flat, by hand or auto; only which side it points to is his to choose
  const draw=()=>{ctx.drawImage(frame,0,0);if(sp.level&&pts.length>=2)pts[0].y=pts[1].y;ctx.lineWidth=Math.max(3,W/300);ctx.strokeStyle='#30d5a8';
    if(pts.length>1){ctx.beginPath();ctx.moveTo(pts[0].x,pts[0].y);for(let i=1;i<pts.length;i++)ctx.lineTo(pts[i].x,pts[i].y);ctx.stroke();}
    if(sp.mode==='up_signed'&&pts.length){const L=pts[1]?Math.hypot(pts[1].x-pts[0].x,pts[1].y-pts[0].y):H/4;
      ctx.save();ctx.setLineDash([R,R*0.8]);ctx.strokeStyle='#ffffff';ctx.beginPath();ctx.moveTo(pts[0].x,pts[0].y);ctx.lineTo(pts[0].x,pts[0].y-L);ctx.stroke();ctx.restore();}
    if(sp.mode==='vertical'&&pts.length){const L=pts[1]?Math.hypot(pts[1].x-pts[0].x,pts[1].y-pts[0].y):H/4;
      ctx.save();ctx.setLineDash([R,R*0.8]);ctx.strokeStyle='#ffffff';ctx.beginPath();ctx.moveTo(pts[0].x,pts[0].y);ctx.lineTo(pts[0].x,pts[0].y+L);ctx.stroke();ctx.restore();}
    if(sp.mode==='floor'&&pts.length>1)floorStub(ctx,pts[0],pts[1],R);
    pts.forEach((p,i)=>{ctx.beginPath();ctx.arc(p.x,p.y,R,0,7);ctx.fillStyle=i===pivotOf(sp)?'#ffc53d':'#30d5a8';ctx.fill();});
    const a=readAngle(sp,pts);
    if(a!=null){ctx.font='bold '+Math.round(W/22)+'px system-ui';ctx.fillStyle='#fff';ctx.strokeStyle='#000';ctx.lineWidth=Math.max(3,W/250);
      const pv=pts[pivotOf(sp)], tx=pv.x+R*2, ty=pv.y-R*2, lab=Math.round(a)+'°';ctx.strokeText(lab,tx,ty);ctx.fillText(lab,tx,ty);}
    out.textContent=a!=null?m.label+': '+Math.round(a)+'°':'Tap '+sp.points[pts.length]+' ('+(pts.length+1)+' of '+nPts(sp)+')';
    save.disabled=a==null;save.style.opacity=a==null?0.4:1;};
  side.onchange=async()=>{if(await loadAuto()){setTip();draw();}};
  pick.onchange=()=>{m=ms.find(x=>x.key===pick.value)||ms[0];sp=specOf(m);pts.length=0;setTip();draw();};
  reset.onclick=()=>{pts.length=0;draw();};
  const pos=e=>{const b=cv.getBoundingClientRect();return{x:(e.clientX-b.left)/b.width*W,y:(e.clientY-b.top)/b.height*H};};
  let drag=-1;
  cv.addEventListener('pointerdown',e=>{e.preventDefault();const p=pos(e);
    const near=pts.findIndex(q=>Math.hypot(q.x-p.x,q.y-p.y)<R*3);
    if(near>=0)drag=near;else if(pts.length<nPts(sp)){pts.push(p);drag=pts.length-1;}draw();});
  const loupe=makeLoupe(cv);
  cv.addEventListener('pointermove',e=>{if(drag<0)return;pts[drag]=pos(e);moved=true;draw();loupe.show(e,cv);});
  cv.addEventListener('pointerup',()=>{drag=-1;loupe.hide();});
  new MutationObserver((m,o)=>{if(!document.body.contains(ov)){loupe.remove();o.disconnect();}}).observe(document.body,{childList:true});
  cv.addEventListener('pointerleave',()=>{drag=-1;loupe.hide();});
  ov.innerHTML='';ov.onclick=null;
  bar.append(pick,side,save,reset,close);ov.append(tip,cv,out,bar);
  if(auto){const found=autoSides.length>1?'Found '+autoSides.map(s=>SIDE[s]+' '+Math.round(auto.res[s].a)+'°').join(', ')+'. Switch side to check each.':'';
    if(found){const o=document.createElement('div');o.style.cssText='color:#aaa;font-size:11px;margin-top:6px;text-align:center';o.textContent=found;ov.append(o);}
    loadAuto().then(()=>{setTip();draw();});}else{setTip();draw();}
  const saveOne=async(batch)=>{
    const a=Math.round(readAngle(sp,pts)), sd=side.value, key=m.key;   // whole degrees (owner 14 Nov 2026)
    const values={};let wasProv=false;
    resFor(rec.pillar,rec.test,sd,rec.date).forEach(r=>{values[r.measure]=r.label!=null?r.label:r.value;if(r.provisional)wasProv=true;});
    values[key]=a;
    save.disabled=true;save.textContent='Saving...';
    try{
      await syncApi('/api/fitness/mobility/result',{method:'POST',body:JSON.stringify({date:rec.date,pillar:rec.pillar,test:rec.test,side:sd,values,provisional:false})});
      const blob=await new Promise(r=>cv.toBlob(r,'image/jpeg',0.85));
      const how=auto&&auto.res[sd]?(moved?', auto-detected then adjusted by hand':', auto-detected'):'';
      const note=m.label+' '+Math.round(a)+'°'+(sides.length>1?', '+SIDE[sd]:'')+(frameS!=null?', read at '+frameS+' s of the clip':'')+how;
      // Smith's program builder wants each test twice: with and without the angle lines. So the same frame is also
      // saved clean (the frame canvas, before any drawing), marked by its note.
      const clean=await new Promise(r=>frame.toBlob(r,'image/jpeg',0.9));
      const put=async(b,n)=>{const st=await syncApi('/api/fitness/mobility/media',{method:'POST',body:JSON.stringify({date:rec.date,pillar:rec.pillar,test:rec.test,side:sd,mime:'image/jpeg',bytes:b.size,note:n,frame_s:frameS,source:id})});
        if(st&&st.id){await fetch(API_BASE+'/api/fitness/mobility/media/'+st.id+'/0',{method:'PUT',headers:{'Authorization':'Bearer '+syncToken(),'Content-Type':'application/octet-stream'},body:b});
          await syncApi('/api/fitness/mobility/media/'+st.id+'/finish',{method:'POST'});}};
      await put(blob,note);
      await put(clean,CLEAN_NOTE+(sides.length>1?', '+SIDE[sd]:'')+(frameS!=null?', '+frameS+' s of the clip':''));
      // both sides found in one clip: after saving one, go straight to the other (owner 14 Nov 2026)
      _savedSides.add(sd);
      if(batch)return a;
      const nxt=autoSides.find(x=>!_savedSides.has(x));
      if(nxt){await load();side.value=nxt;await loadAuto();setTip();draw();save.disabled=false;save.textContent='Save angle';
        toast('Saved '+Math.round(a)+'° '+SIDE[sd]+'. Now check '+SIDE[nxt]+'.');return;}
      ov.remove();await load();renderMobility();toast('Saved '+Math.round(a)+'° to '+t.name);
    }catch(e){save.disabled=false;save.textContent='Save angle';toast('Could not save. Check your connection.');if(batch)throw e;}
  };
  save.onclick=()=>saveOne(false);
  // both arms found in one clip: one tap saves both, each with its own marked frame (owner 14 Nov 2026)
  if(autoSides.length>1){
    const both=document.createElement('button');both.className='btn-sm';
    both.textContent='Save both ('+autoSides.map(x=>SIDE[x]+' '+Math.round(auto.res[x].med!=null?auto.res[x].med:auto.res[x].a)+'\u00b0').join(', ')+')';
    both.style.cssText='background:var(--teal);color:var(--on-teal);border-color:var(--teal);font-weight:800';
    both.onclick=async()=>{both.disabled=true;const done=[];
      try{for(const x of autoSides){side.value=x;await loadAuto();setTip();draw();done.push(SIDE[x]+' '+Math.round(await saveOne(true))+'\u00b0');}
        ov.remove();await load();renderMobility();toast('Saved '+done.join(', '));}
      catch(e){both.disabled=false;}};
    const swap=document.createElement('button');swap.className='btn-sm';swap.textContent='Swap left/right';
    swap.onclick=async()=>{const x=auto.res.L;auto.res.L=auto.res.R;auto.res.R=x;
      let on=false;try{on=localStorage.getItem('mobSwap_'+t.id)==='1';localStorage.setItem('mobSwap_'+t.id,on?'0':'1');}catch(e){}
      both.textContent='Save both ('+autoSides.map(z=>SIDE[z]+' '+Math.round(auto.res[z].med!=null?auto.res[z].med:auto.res[z].a)+'\u00b0').join(', ')+')';
      await loadAuto();setTip();draw();toast('Left and right swapped; remembered for this test');};
    bar.prepend(both,swap);
  }
};
})();
