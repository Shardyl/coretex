// Food tracker + Health Connect day view for the Fitness PWA.
//
// Data lives in the main script's globals (foods, foodLog, foodTargets, healthData) and syncs with
// the rest of the document. Nutrition is stored per 100 g and a log row is stamped with the kcal /
// protein it worked out at the time, so editing a food later never rewrites what was eaten.
// Figures come from Open Food Facts / USDA (via the box) or are typed in; nothing is estimated.
(function(){
'use strict';

const MEALS=[['breakfast','Breakfast'],['lunch','Lunch'],['dinner','Dinner'],['snacks','Snacks']];
// 8 Oct 2026 (owner): no breakfast/lunch/dinner slots to fill. Food is just food plus a time; the meal is DERIVED from
// the eaten-at time (before 12:00 breakfast, 12:00-15:59 lunch, 16:00+ dinner). Snacks stay a separate list.
// Untimed (planned) food counts as dinner until break-fast stamps its time.
function mealFor(at,snack){
  if(snack)return 'snacks';
  if(!at)return 'dinner';
  const h=new Date(at).getHours();
  return h<12?'breakfast':h<16?'lunch':'dinner';
}
function mealLabel(k){return (MEALS.find(m=>m[0]===k)||[,'Food'])[1];}
let foodDay=localDay(new Date());
let histChart=null;

// ---------- helpers ----------
function localDay(d){const z=new Date(d.getTime()-d.getTimezoneOffset()*60000);return z.toISOString().slice(0,10);}
function shiftDay(day,n){const d=new Date(day+'T12:00:00');d.setDate(d.getDate()+n);return localDay(d);}
// Android's installed-app time box only highlights hh/mm and cannot be edited (5 Oct 2026), so every time
// in the Food screens is two plain dropdowns writing into a hidden input with the original id.
// Time field: one button showing HH:MM; tapping it opens a wheel picker (hours | minutes) with quick offsets.
// The value lives in a hidden input with the given id, so every caller still reads document.getElementById(id).value.
// (7 Oct 2026: replaced the two dropdowns, which took four taps per edit. The phone's native picker can't be used
// inside the app's panels, which is why this is custom.)
function timePick(id,val,allowEmpty){
  return `<span style="display:inline-flex;align-items:center">
    <button type="button" id="${id}_btn" class="fd-input" style="width:auto;min-width:86px;padding:8px 14px;font-size:17px;font-weight:800;letter-spacing:0.02em;cursor:pointer;text-align:center"
      onclick="foodTimeWheel('${id}',${allowEmpty?'true':'false'})">${val||'--:--'}</button>
    <input type="hidden" id="${id}" value="${val||''}"/></span>`;
}
const TW_ROW=44;
window.foodTimeWheel=function(id,allowEmpty){
  const inp=document.getElementById(id);if(!inp)return;
  const now=new Date(), cur=(inp.value||'').split(':');
  let h=cur.length===2?+cur[0]:now.getHours(), m=cur.length===2?+cur[1]:now.getMinutes();
  const col=(n,sel,key)=>`<div class="tw-col" id="tw_${key}" style="min-width:0;height:${TW_ROW*5}px;overflow-y:scroll;scroll-snap-type:y mandatory;-webkit-overflow-scrolling:touch;scrollbar-width:none;flex:1;text-align:center">
    <div style="height:${TW_ROW*2}px"></div>${Array.from({length:n},(_,i)=>`<div style="height:${TW_ROW}px;line-height:${TW_ROW}px;scroll-snap-align:center;font-size:24px;font-weight:800">${String(i).padStart(2,'0')}</div>`).join('')}<div style="height:${TW_ROW*2}px"></div></div>`;
  const ov=document.createElement('div');ov.id='twOverlay';
  ov.style.cssText='position:fixed;inset:0;box-sizing:border-box;overflow:hidden;z-index:10000;background:rgba(0,0,0,0.45);display:flex;align-items:flex-end;justify-content:center';
  ov.innerHTML=`<div style="width:100%;box-sizing:border-box;max-height:90vh;overflow:hidden;max-width:440px;background:var(--surface);border-radius:16px 16px 0 0;padding:14px 16px calc(env(safe-area-inset-bottom,0px) + 16px)" onclick="event.stopPropagation()">
    <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px">
      ${[['Now',0],['−5 min',5],['−15 min',15],['−30 min',30],['−1 h',60]].map(([l,o])=>`<button class="btn-sm" onclick="foodTimeWheelOffset(${o})">${l}</button>`).join('')}
    </div>
    <div style="position:relative;display:flex;gap:8px;align-items:center">
      <div style="position:absolute;left:0;right:0;top:${TW_ROW*2}px;height:${TW_ROW}px;border-top:1px solid var(--border2);border-bottom:1px solid var(--border2);background:var(--border);opacity:0.35;pointer-events:none;border-radius:8px"></div>
      ${col(24,h,'h')}<div style="font-size:24px;font-weight:800">:</div>${col(60,m,'m')}
    </div>
    <div style="display:flex;gap:8px;margin-top:12px">
      ${allowEmpty?`<button class="fd-btn sec" style="margin:0;flex:1" onclick="foodTimeWheelSet('${id}',true)">Clear</button>`:''}
      <button class="fd-btn sec" style="margin:0;flex:1" onclick="foodTimeWheelClose()">Cancel</button>
      <button class="fd-btn" style="margin:0;flex:2" onclick="foodTimeWheelSet('${id}')">Set</button>
    </div></div>`;
  ov.onclick=foodTimeWheelClose;
  document.body.appendChild(ov);
  document.getElementById('tw_h').scrollTop=h*TW_ROW;
  document.getElementById('tw_m').scrollTop=m*TW_ROW;
};
function twRead(key,max){const el=document.getElementById('tw_'+key);return Math.max(0,Math.min(max,Math.round(el.scrollTop/TW_ROW)));}
window.foodTimeWheelOffset=function(mins){
  const d=new Date(Date.now()-mins*60000);
  document.getElementById('tw_h').scrollTo({top:d.getHours()*TW_ROW,behavior:'smooth'});
  document.getElementById('tw_m').scrollTo({top:d.getMinutes()*TW_ROW,behavior:'smooth'});
};
window.foodTimeWheelClose=function(){const o=document.getElementById('twOverlay');if(o)o.remove();};
window.foodTimeWheelSet=function(id,clear){
  const v=clear?'':String(twRead('h',23)).padStart(2,'0')+':'+String(twRead('m',59)).padStart(2,'0');
  const inp=document.getElementById(id), b=document.getElementById(id+'_btn');
  if(inp){inp.value=v;inp.dispatchEvent(new Event('change'));}
  if(b)b.textContent=v||'--:--';
  foodTimeWheelClose();
};
// Eaten-at for food logged on the day. He fasts until break-fast and often logs dinner hours ahead to plan, so food
// logged before today's break-fast is PLANNED (no time); settleEatenTimes() stamps it when the fast is broken.
// owner, 9 Dec 2026: meals are often logged the day before, so a new entry defaults to the usual break-fast
// time (16:00) on the day being logged, never the clock at the moment of typing. "Now" overrides it.
const EAT_DEFAULT='16:00';
// owner, 11 Dec 2026: TODAY's food logged after 16:00 defaults to the time it is logged; before 16:00, and any other
// day (he logs tomorrow's meals the evening before), it defaults to 16:00. Now always overrides.
function defaultHM(day){day=day||foodDay;const n=nowHM();return day===localDay(new Date())&&n>EAT_DEFAULT?n:EAT_DEFAULT;}
function defaultAt(day){return atTime(day||foodDay,defaultHM(day));}
window.foodTimeNow=function(id){const v=nowHM(),i=document.getElementById(id),b=document.getElementById(id+'_btn');if(i)i.value=v;if(b)b.textContent=v;};
function nowAt(){
  if(foodDay!==localDay(new Date()))return null;
  const f=fastDay(foodDay);
  return f&&f.brokeAt?new Date().toISOString():null;
}
// Every entry on `day` with no time, or a time before that day's break-fast, moves to the break-fast time.
const EATEN_FIX_FROM='2026-10-04';   // owner: data is accurate from 4 Oct 2026; older days are left as they were
function settleEatenTimes(day){
  const f=fastDay(day);if(!f||!f.brokeAt||day<EATEN_FIX_FROM||day>=AUTO_FAST_FROM)return false;
  const b=new Date(f.brokeAt);let n=0;
  foodLog.forEach(e=>{if(e.date===day&&(!e.at||new Date(e.at)<b)){e.at=f.brokeAt;e.meal=mealFor(e.at);n++;}});
  return n>0;
}
function settleAllEatenTimes(){
  let any=false;
  fastDays.forEach(f=>{if(f.date>=EATEN_FIX_FROM&&settleEatenTimes(f.date))any=true;});
  if(any)saveFoodLog();
}
// Times arrive as '...+04:00' (server) or '...Z' (this device): always compare as instants, never as text.
function tAt(x){return x&&x.at?new Date(x.at).getTime():0;}
function tWhen(x){return x&&x.at?new Date(x.at).getTime():(x&&x.date?new Date(x.date+'T12:00:00').getTime():0);}
function newId(p){return p+'_'+Date.now().toString(36)+Math.random().toString(36).slice(2,6);}
function r0(v){return v==null||isNaN(v)?null:Math.round(v);}
function r1(v){return v==null||isNaN(v)?null:Math.round(v*10)/10;}
function fmtN(v){return v==null?'—':Math.round(v).toLocaleString();}
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function dayLabel(day){
  const t=localDay(new Date());
  if(day===t)return'Today';
  if(day===shiftDay(t,-1))return'Yesterday';
  if(day===shiftDay(t,1))return'Tomorrow';
  return new Date(day+'T12:00:00').toLocaleDateString('en-GB',{weekday:'short',day:'numeric',month:'short'});
}
function entriesFor(day){return foodLog.filter(e=>e.date===day);}
function totals(list){
  return list.reduce((a,e)=>({kcal:a.kcal+(+e.kcal||0),protein:a.protein+(+e.protein||0),
    carbs:a.carbs+(+e.carbs||0),fat:a.fat+(+e.fat||0)}),{kcal:0,protein:0,carbs:0,fat:0});
}
function healthDay(day){return (healthData.days||[]).find(d=>d.date===day)||null;}
// Burned = the FULL day's BMR from midnight (owner, 6 Dec 2026: "plan the full day's deficit" and watch it change as
// workouts and meals come in, not a figure that accrues by the clock) + everyday movement (Health Connect active kcal, which on his
// phone EXCLUDES workouts) + watch workouts (Samsung SDK) minus the resting burn inside them, which the
// BMR already counts. Steam room is left out: heat raises heart rate without real energy cost.
function burnedParts(day){
  const h=healthDay(day), today=localDay(new Date());
  if(day>today)return null;
  const bmr=+foodTargets.bmr||1873;
  if(!h||(h.activeKcal==null&&h.steps==null)){if(day!==today)return null;}   // today before the first sync: BMR alone
  // Walking is never a workout (owner, 7 Dec 2026): a walk counts once, through its steps, live as it happens.
  const work=sessionsOn(day).filter(s=>!/steam/i.test(s.title||'')&&!isWalk(s)&&s.kcal!=null)
    .reduce((a,s)=>a+Math.max(0,s.kcal-bmr*(s.minutes||0)/1440),0);
  // Movement split (owner, 7 Dec 2026): the watch gives ONE movement total, so the steps part is estimated from his
  // steps outside cardio sessions x his weight; other movement (standing, fidgeting) is the rest. A day whose steps
  // estimate beats the watch's figure counts the steps estimate, so an extra walk always shows up.
  const watch=+((h&&h.activeKcal)||0), st=stepsOutside(day), stepK=Math.round(st*STEP_KCAL_PER_KG*weightNear(day));
  const move=Math.round(Math.max(watch,stepK));
  const p={bmr:Math.round(bmr),move,work:Math.round(work),steps:st,stepKcal:stepK,other:Math.max(0,move-stepK)};
  p.total=p.bmr+p.move+p.work;
  return p;
}
// Net cost of a step above resting: ~0.5 kcal per kg per km, ~0.75 m a step (84 kg -> ~32 kcal per 1,000 steps).
const STEP_KCAL_PER_KG=0.00038;
function isWalk(s){return /WALKING/i.test(s.typeName||'')&&!/treadmil|incline/i.test(s.title||'');}
function weightNear(day){const w=bodyweightLog.filter(b=>b.date<=day&&+b.kg>0).sort((a,b)=>a.date<b.date?1:-1)[0];return w?+w.kg:84;}
// Day steps minus steps taken in cardio sessions (treadmill, elliptical...); a cardio session the watch gave no
// steps for is estimated at 120 a minute. Walks stay IN: their steps are the walk's only count.
function stepsOutside(day){
  const h=healthDay(day);if(!h||h.steps==null)return 0;
  const gym=sessionsOn(day).filter(s=>/TREADMILL|ELLIPTICAL|RUNNING|STAIR/i.test(s.typeName||'')||/treadmil/i.test(s.title||''))
    .reduce((a,s)=>a+(+s.steps>0?+s.steps:Math.round((s.minutes||0)*120)),0);
  return Math.max(0,Math.round(h.steps-gym));
}
function burnedFor(day){const p=burnedParts(day);return p?p.total:null;}
// Owner's rule: anything under 10 minutes is not a workout (watch false starts, short walks). Ignore it.
const MIN_WORKOUT_MIN=10;
function sessionsOn(day){return (healthData.sessions||[]).filter(s=>s.date===day&&(s.minutes==null||s.minutes>=MIN_WORKOUT_MIN));}
function portion(f,g){
  const k=g/100;
  return {kcal:r0(f.kcal100*k),protein:r1((f.protein100||0)*k),carbs:r1((f.carbs100||0)*k),fat:r1((f.fat100||0)*k)};
}
function lastQty(fid){const e=foodLog.filter(x=>x.foodId===fid&&x.qtyG!=null).sort((a,b)=>tWhen(b)-tWhen(a))[0];return e?e.qtyG:null;}
function lastUsed(){const m={};foodLog.forEach(e=>{if(e.foodId&&(!m[e.foodId]||e.date>m[e.foodId]))m[e.foodId]=e.date;});return m;}
function sessionName(s){
  if(s.title)return s.title;
  const t=(s.typeName||'').replace(/^EXERCISE_TYPE_/,'').replace(/_/g,' ').toLowerCase();
  return t?t.charAt(0).toUpperCase()+t.slice(1):'Workout';
}

// ---------- styles (scoped to food pages) ----------
const css=`
.fd-daynav{display:flex;align-items:center;justify-content:space-between;margin-bottom:10px}
.fd-daynav button{background:var(--surface);border:0.5px solid var(--border2);border-radius:20px;width:36px;height:32px;font-size:16px;color:var(--ink2);cursor:pointer}
.fd-daynav .fd-day{font-size:15px;font-weight:800}
.fd-big{font-size:34px;font-weight:800;letter-spacing:-1px;line-height:1}
.fd-sub{font-size:11px;color:var(--ink3);font-weight:600;text-transform:uppercase;letter-spacing:0.05em}
.fd-row{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:12px}
.fd-cell{background:var(--surface2);border-radius:var(--radius);padding:8px 10px}
.fd-cell .v{font-size:17px;font-weight:800}
.fd-cell .l{font-size:10px;color:var(--ink3);font-weight:700;text-transform:uppercase;letter-spacing:0.04em}
.fd-bar{height:8px;background:var(--surface3);border-radius:4px;overflow:hidden;margin-top:6px}
.fd-bar>div{height:100%;background:var(--teal);border-radius:4px}
.fd-bar.over>div{background:var(--amber)}
.fd-bar.way>div{background:var(--red)}
.fd-meal{background:var(--surface);border:0.5px solid var(--border);border-radius:var(--radius-lg);padding:12px 14px;margin-bottom:10px}
.fd-meal-h{display:flex;justify-content:space-between;align-items:center;margin-bottom:4px}
.fd-meal-h b{font-size:14px}
.fd-meal-h span{font-size:12px;color:var(--ink3);font-weight:700}
.fd-entry{display:flex;justify-content:space-between;gap:10px;padding:8px 0;border-top:0.5px solid var(--border);cursor:pointer}
.fd-entry .n{font-size:13px;font-weight:600}
.fd-entry .q{font-size:11px;color:var(--ink3)}
.fd-entry .k{font-size:13px;font-weight:800;text-align:right;white-space:nowrap}
.fd-ecg{display:block;width:100%;max-width:124px;height:56px;margin:-4px 0 4px -4px}
.fd-ecg path{animation:fdEcg 1.6s ease-in-out infinite}
@keyframes fdEcg{0%,100%{opacity:.6}12%{opacity:1;filter:drop-shadow(0 0 3px var(--teal))}40%{opacity:.75}}
@media (prefers-reduced-motion:reduce){.fd-ecg path{animation:none}}
.fd-vo2{font-family:'Orbitron',system-ui,sans-serif;font-size:27px;font-weight:900;line-height:1.1;letter-spacing:0.01em;color:var(--teal);background:linear-gradient(90deg,var(--teal),var(--blue));-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent}
.fd-actions{display:flex;gap:8px;margin-top:10px}
.fd-actions-top{margin:8px 0 10px}
.fd-act{flex:1;min-height:46px;border-radius:var(--radius);font-size:14px;font-weight:800;cursor:pointer;background:var(--surface);color:var(--ink);border:0.5px solid var(--border2)}
.fd-act.main{background:var(--teal);color:var(--on-teal);border:none}
.fd-act.danger{background:none;color:var(--red);border:1px solid var(--red)}
.fd-entry.sel{background:var(--teal);background:color-mix(in srgb,var(--teal) 22%,transparent);border-radius:8px;outline:1.5px solid var(--teal)}
@keyframes fdFlash{0%,100%{background:transparent}30%{background:color-mix(in srgb,var(--amber) 35%,transparent)}}
.fd-entry.flash{animation:fdFlash 1.1s ease-in-out 2;border-radius:8px}
.fd-entry{-webkit-user-select:none;user-select:none;-webkit-touch-callout:none}
.fd-add{width:100%;margin-top:8px;background:none;border:1px dashed var(--border2);border-radius:var(--radius);padding:8px;font-size:12px;font-weight:700;color:var(--teal);cursor:pointer}
.fd-chip{display:inline-block;font-size:9px;font-weight:800;text-transform:uppercase;letter-spacing:0.05em;padding:2px 6px;border-radius:6px;background:var(--surface3);color:var(--ink2);margin-left:6px;vertical-align:middle}
.fd-sheet{position:fixed;inset:0;background:var(--surface2);z-index:9000;display:flex;flex-direction:column;max-width:520px;margin:0 auto}
.fd-sheet-h{display:flex;align-items:center;justify-content:space-between;padding:calc(env(safe-area-inset-top,0px) + 12px) 16px 10px;background:var(--surface);border-bottom:0.5px solid var(--border)}
.fd-sheet-h b{font-size:16px}
.fd-sheet-h button{background:none;border:none;font-size:14px;font-weight:700;color:var(--teal);cursor:pointer}
.fd-tabs{display:flex;background:var(--surface);border-bottom:0.5px solid var(--border)}
.fd-tabs button{flex:1;background:none;border:none;padding:10px 4px;font-size:12px;font-weight:600;color:var(--ink3);border-bottom:2.5px solid transparent;cursor:pointer}
.fd-tabs button.on{color:var(--teal);border-bottom-color:var(--teal)}
.fd-sheet-b{flex:1;overflow-y:auto;padding:14px 16px calc(env(safe-area-inset-bottom,0px) + 20px)}
.fd-item{background:var(--surface);border:0.5px solid var(--border);border-radius:var(--radius);padding:10px 12px;margin-bottom:8px;cursor:pointer}
.fd-item .n{font-size:13px;font-weight:700}
.fd-item .m{font-size:11px;color:var(--ink3);margin-top:2px}
.fd-input{width:100%;font-size:16px;padding:10px 12px;border:0.5px solid var(--border2);border-radius:var(--radius);background:var(--surface);color:var(--ink)}
.fd-btn{width:100%;background:var(--teal);color:var(--on-teal);border:none;border-radius:var(--radius);padding:12px;font-size:14px;font-weight:800;cursor:pointer;margin-top:10px}
.fd-btn.ghost{background:none;color:var(--red);border:0.5px solid var(--border2)}
.fd-btn.sec{background:var(--surface);color:var(--ink);border:0.5px solid var(--border2)}
.fd-video{width:100%;border-radius:var(--radius);background:#000;aspect-ratio:4/3;object-fit:cover}
.fd-note{font-size:12px;color:var(--ink3);margin:6px 0 10px;line-height:1.5}
.fd-hrow{display:grid;grid-template-columns:62px 1fr 1fr 1fr 1fr;gap:6px;font-size:12px;padding:7px 0;border-bottom:0.5px solid var(--border);align-items:center}
.fd-hrow.h{font-size:10px;color:var(--ink3);font-weight:800;text-transform:uppercase;letter-spacing:0.04em}
.fd-pos{color:var(--teal);font-weight:700}.fd-neg{color:var(--amber);font-weight:700}
`;
const st=document.createElement('style');st.textContent=css;document.head.appendChild(st);

// ---------- router ----------
window.renderFood=function(sub){
  try{settleAllEatenTimes();}catch(e){}
  try{renderMission();}catch(e){}
  if(sub==='today')renderToday();
  else if(sub==='history')renderHistory();
  else if(sub==='foods')renderFoodsPage();
  else if(sub==='weight')renderWeight();
  else if(sub==='fasting')renderFasting();
  else if(sub==='recovery')renderRecovery();
  else if(sub==='bloods')renderBloods();
  else if(sub==='glucose')renderGlucose();
};
window.renderFoodCurrent=function(){
  if(typeof currentSection!=='undefined'&&currentSection==='food')window.renderFood(currentSubpage.food);
};

// ---------- Today ----------
function renderToday(){renderTodayInner();try{drawCgm();}catch(e){}refreshBadges();}
function renderTodayInner(){
  const el=document.getElementById('page-food-today');
  const list=entriesFor(foodDay);
  const t=totals(list);
  const tgt=foodTargets.kcal||0, ptgt=foodTargets.protein||0;
  const remain=tgt-t.kcal;
  const h=healthDay(foodDay);
  const isToday=foodDay===localDay(new Date());
  const burned=burnedFor(foodDay);
  const isFuture=foodDay>localDay(new Date());
  const pPct=ptgt?Math.min(100,t.protein/ptgt*100):0;
  const kPct=tgt?Math.min(100,t.kcal/tgt*100):0;
  let balance='';
  if(burned!=null&&list.length){
    const d=burned-t.kcal;
    balance=`<div style="margin-top:10px;font-size:12px;color:var(--ink2)">${isToday?'Today, full day: ':''}burned ${fmtN(burned)} &minus; eaten ${fmtN(t.kcal)} = <span style="color:${ragDeficit(d)};font-weight:800">${d>=0?'deficit':'surplus'} ${fmtN(Math.abs(d))} kcal</span></div>`;
  }
  const sess=sessionsOn(foodDay);
  el.innerHTML=`
    <div class="fd-daynav">
      <button onclick="foodShiftDay(-1)" aria-label="Previous day">&lsaquo;</button>
      <div class="fd-day">${dayLabel(foodDay)}</div>
      <button onclick="foodShiftDay(1)" aria-label="Next day" ${foodDay>=shiftDay(localDay(new Date()),7)?'disabled style="opacity:0.3"':''}>&rsaquo;</button>
    </div>

    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:flex-end;gap:12px">
        <div style="flex:1 1 0;min-width:0"><svg class="fd-ecg" viewBox="0 0 120 44" preserveAspectRatio="none" fill="none" stroke="var(--teal)" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 26h20l5-6l5 6h8l4-20l6 34l5-22l4 8h14l5-7l6 7h34"/></svg><div class="fd-sub">${remain>=0?'Remaining':'Over target'}</div>
        <div class="fd-big" style="color:${remain>=0?'var(--teal)':remain>=-KCAL_OVER_AMBER?'var(--amber)':'var(--red)'}">${fmtN(Math.abs(remain))} <span style="font-size:14px;font-weight:700;color:var(--ink3)">kcal</span></div></div>
        ${(()=>{const bp=burnedParts(foodDay);if(!h||isFuture)return '';
          const gl=cgmOn(foodDay), gLast=gl.length?gl[gl.length-1]:null;
          return `<div style="flex:0 0 auto;display:grid;grid-template-columns:auto auto auto;gap:6px 12px;text-align:right;white-space:nowrap">
            <div><div style="font-size:17px;font-weight:800;line-height:1.1;color:${kpiUp(h.steps,KPI.steps[0],KPI.steps[1],kpiPace(foodDay))}">${h.steps!=null?fmtN(h.steps):'—'}</div><div class="fd-sub" style="font-size:10px">Steps</div></div>
            <div><div style="font-size:17px;font-weight:800;line-height:1.1;color:${bp?kpiUp(bp.move+bp.work,KPI.active[0],KPI.active[1],kpiPace(foodDay)):''}">${bp?fmtN(bp.move+bp.work):'—'}</div><div class="fd-sub" style="font-size:10px">Active kcal</div></div>
            ${gLast?`<div><div style="font-size:17px;font-weight:800;line-height:1.1;color:${kpiGlucose(Math.round(gLast.mmol*18.0182),gLast.at)}">${gShow(gLast.mmol)}<span style="font-size:13px;color:var(--ink3)"> ${TREND_ARROW[gLast.trend]||''}</span></div><div class="fd-sub" style="font-size:10px">Glucose ${foodDay===localDay(new Date())?Math.max(0,Math.round((Date.now()-new Date(gLast.at))/60000))+'m':tOf(gLast.at)}</div></div>`:(()=>{const w=weekBalance(foodDay);if(!w)return '';
              return `<div><div style="font-size:17px;font-weight:800;line-height:1.1;color:${w.col}">${w.bal>0?'+':w.bal<0?'-':''}${fmtN(Math.abs(w.bal))}</div><div class="fd-sub" style="font-size:10px">${w.label}</div></div>`;})()}
            ${(()=>{const sl=nightFor(foodDay), hr=nightHR(sl);
              return `<div onclick="foodGoRecovery()" style="cursor:pointer"><div style="font-size:17px;font-weight:800;line-height:1.1;color:${kpiSleepScore(sl&&sl.score)}">${sl&&sl.score!=null?fmtN(sl.score):'—'}</div><div class="fd-sub" style="font-size:10px">Sleep score</div>${sl&&sl.awake!=null&&sl.awake>=5?`<div style="font-size:9px;color:${sl.awake>=45?'var(--amber)':'var(--ink3)'};font-weight:700">${durHM(sl.awake)} awake</div>`:''}</div>
              <div onclick="foodGoRecovery()" style="cursor:pointer"><div style="font-size:17px;font-weight:800;line-height:1.1;color:${kpiSleepHR(hr)}">${hr!=null?fmtN(hr):'—'}</div><div class="fd-sub" style="font-size:10px">Sleep HR</div></div>
              <div onclick="foodGoRecovery()" style="cursor:pointer"><div style="font-size:17px;font-weight:800;line-height:1.1;color:${kpiHrv(sl&&sl.hrv,foodDay)}">${sl&&sl.hrv!=null?fmtN(sl.hrv):'—'}</div><div class="fd-sub" style="font-size:10px">HRV ms</div></div>`;})()}</div>`;})()}
      </div>
      <div class="fd-bar${t.kcal>tgt+KCAL_OVER_AMBER?' way':t.kcal>tgt?' over':''}"><div style="width:${kPct}%"></div></div>
      <div class="fd-row">
        <div class="fd-cell" onclick="foodEditTargets()" style="cursor:pointer"><div class="v">${fmtN(tgt)}</div><div class="l">Target</div></div>
        <div class="fd-cell"><div class="v">${fmtN(t.kcal)}</div><div class="l">Eaten</div></div>
        <div class="fd-cell"><div class="v">${burned!=null?fmtN(burned):'—'}</div><div class="l">${isFuture?'Planned day':'Burned'+(isToday&&burned!=null?' so far':'')}</div></div>
      </div>
      ${(()=>{const bp=burnedParts(foodDay);return bp?`<div style="margin-top:8px;font-size:11px;color:var(--ink3);text-align:right">Burned: BMR ${fmtN(bp.bmr)} &middot; Steps ${fmtN(bp.stepKcal)} (${fmtN(bp.steps)}) &middot; Other movement ${fmtN(bp.other)} &middot; Workouts ${fmtN(bp.work)}</div>`:'';})()}
      ${(()=>{   // Protein is the one that counts (owner, 4 Nov 2026): big, with its bar; carbs and fat small on the right, reference only
        return `<div style="display:flex;justify-content:space-between;align-items:flex-end;margin-top:14px;gap:10px">
          <div><div style="font-size:11px;font-weight:700;color:var(--ink3)">Protein</div>
            <div style="font-size:24px;font-weight:800;line-height:1.1">${fmtN(t.protein)}<span style="font-size:13px;font-weight:700;color:var(--ink3)"> / ${fmtN(ptgt)} g</span></div></div>
          <div style="text-align:right;font-size:12px;color:var(--ink3);line-height:1.5">Carbs <b style="color:var(--ink2)">${fmtN(t.carbs)} g</b><br>Fat <b style="color:var(--ink2)">${fmtN(t.fat)} g</b></div></div>
        <div class="fd-bar" style="height:12px;border-radius:6px"><div style="width:${pPct}%;background:${kpiProtein(t.protein,ptgt)};border-radius:6px"></div></div>`;})()}
      ${balance}
      ${projectToday()}
    </div>
    ${isFuture?'':fastCard()}
    ${isFuture?'':readingsCard()}
    ${isFuture?'':creatineCard()}
    ${isToday?weighCard():''}
    ${isFuture?'':healthCard(h,sess)}
    ${foodCard(list)}
    ${list.length&&shiftDay(foodDay,1)<=shiftDay(localDay(new Date()),7)?`<button class="fd-btn sec" onclick="foodCopyDay()">Copy ${dayLabel(foodDay).toLowerCase()}'s food to ${dayLabel(shiftDay(foodDay,1)).toLowerCase()}</button>`:''}
  `;
}
// ---------- fasting (break-fast / close eating window) ----------
// AUTOMATIC from 15 Oct 2026 (owner): he logs at the first bite, so the food log IS the eating window. The first food
// with calories breaks the fast, the last one closes the window once the day is over (04:00 next morning: a snack after
// midnight still belongs to the evening before). Zero-calorie items (black coffee, water, creatine) never count.
// Days before AUTO_FAST_FROM keep the times he set by hand. To correct a time, edit the food's time.
const AUTO_FAST_FROM='2026-10-15', LATE_HOUR=4;
function eatDay(e){
  if(!e.at)return e.date;const d=new Date(e.at);
  return d.getHours()<LATE_HOUR&&localDay(d)===e.date?shiftDay(e.date,-1):e.date;
}
function foodTimes(day){return foodLog.filter(e=>e.at&&+e.kcal>0&&eatDay(e)===day).map(e=>new Date(e.at).getTime()).sort((a,b)=>a-b);}
function lastFoodBefore(t){let b=null;foodLog.forEach(e=>{if(!e.at||!(+e.kcal>0))return;const x=new Date(e.at).getTime();if(x<t&&(b==null||x>b))b=x;});return b==null?null:new Date(b);}
function autoFasts(){
  const today=localDay(new Date()), late=new Date().getHours()<LATE_HOUR, days=new Set();
  foodLog.forEach(e=>{if(e.at&&+e.kcal>0){const d=eatDay(e);if(d>=AUTO_FAST_FROM)days.add(d);}});
  fastDays.forEach(f=>{if(f.date>=AUTO_FAST_FROM)days.add(f.date);});
  const same=(a,b)=>(a?new Date(a).getTime():null)===(b?new Date(b).getTime():null);
  let changed=false;
  days.forEach(d=>{
    const ts=foodTimes(d), over=d<today&&!(late&&d===shiftDay(today,-1));
    const broke=ts.length?new Date(ts[0]).toISOString():null, closed=ts.length&&over?new Date(ts[ts.length-1]).toISOString():null;
    let f=fastDay(d);
    if(!f){if(!broke)return;f={date:d,brokeAt:null,closedAt:null};fastDays.push(f);}
    if(same(f.brokeAt,broke)&&same(f.closedAt,closed))return;
    f.brokeAt=broke;f.closedAt=closed;f.auto=true;
    // the server coalesces nulls, so an emptied time is sent as cleared
    f.cleared=['brokeAt','closedAt'].filter(k=>!f[k]);
    changed=true;
  });
  if(changed)saveFasts();
  return changed;
}
window.autoFasts=autoFasts;
function fastDay(day){return fastDays.find(f=>f.date===day)||null;}
// Free day: the Today button was removed 7 Oct 2026 at the owner's request (the data shows such days anyway);
// tags still render for any day flagged earlier. Originally: one tap on Today, stored on the day's fast_days row with the time it
// was set, so the newest change wins on every device. Tagged in History, Weight, Fasting and Recovery (the night after).
function isFree(day){const f=fastDay(day);return !!(f&&f.freeDay);}
const FREE_TAG='<span style="font-size:9px;font-weight:800;color:var(--amber);margin-left:4px">FREE</span>';
window.foodToggleFree=function(){
  let f=fastDay(foodDay);if(!f){f={date:foodDay,brokeAt:null,closedAt:null};fastDays.push(f);}
  f.freeDay=!f.freeDay;f.freeDayAt=new Date().toISOString();
  saveFasts();renderToday();try{renderMission();}catch(e){}toast(f.freeDay?'Marked as a free day':'Free day removed');
};
function hm(ms){if(ms==null||ms<0)return '—';const m=Math.round(ms/60000);return Math.floor(m/60)+'h '+String(m%60).padStart(2,'0')+'m';}
function tOf(iso){return iso?new Date(iso).toLocaleTimeString('en-GB',{hour:'2-digit',minute:'2-digit'}):'';}
// The last eating-window close before time t, from ANY earlier day, so a 2-3 day fast (no break-fast or
// close on the days in between) is measured from where it really started.
function lastCloseBefore(t){
  let best=null;
  fastDays.forEach(f=>{if(f.closedAt&&new Date(f.closedAt)<t&&(!best||new Date(f.closedAt)>new Date(best)))best=f.closedAt;});
  // ...unless he ate after that close: a later break-fast means the fast was already broken
  if(best&&fastDays.some(f=>f.brokeAt&&new Date(f.brokeAt)>new Date(best)&&new Date(f.brokeAt)<t))return null;
  return best?new Date(best):null;
}
// The fast that ENDED on `day` with its break-fast.
function fastLength(day){
  const f=fastDay(day);
  if(!f||!f.brokeAt)return null;
  const start=lastCloseBefore(new Date(f.brokeAt));
  return start?new Date(f.brokeAt)-start:null;
}
function longHM(ms){const h=ms/3600000;return h>=24?Math.floor(h/24)+'d '+Math.floor(h%24)+'h '+String(Math.round(ms/60000)%60).padStart(2,'0')+'m':hm(ms);}
function atTime(day,hhmm){const [h,m]=(hhmm||'').split(':').map(Number);const d=new Date(day+'T00:00:00');d.setHours(h||0,m||0,0,0);return d.toISOString();}
function nowHM(){const n=new Date();return String(n.getHours()).padStart(2,'0')+':'+String(n.getMinutes()).padStart(2,'0');}
function fastCard(){
  try{autoFasts();}catch(e){}
  const f=fastDay(foodDay), isToday=foodDay===localDay(new Date()), auto=foodDay>=AUTO_FAST_FROM;
  if(!f||!f.brokeAt){
    const since=isToday?(lastCloseBefore(new Date())||lastFoodBefore(Date.now())):null;
    const sinceTxt=since?(localDay(since)===shiftDay(localDay(new Date()),-1)?tOf(since.toISOString())+' yesterday':since.toLocaleString('en-GB',{weekday:'short',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'})):'';
    return `<div class="card" style="padding:12px 16px">
      <div class="fd-sub">Fasting${since?' &middot; since '+sinceTxt:''}</div>
      ${since?`<div class="fd-big" style="font-size:28px;color:${ragFast(Date.now()-since)}" id="fdFastLive" data-since="${since.toISOString()}">${longHM(Date.now()-since)}</div>
        <div style="font-size:12px;color:var(--ink3);margin-top:2px">${(Math.floor((Date.now()-since)/360000)/10).toFixed(1)} hours total</div>`:''}
      <div class="fd-note" style="margin:6px 0 0">${isToday?'Your first food with calories breaks the fast.':'No food logged this day.'}</div></div>`;
  }
  const len=fastLength(foodDay);
  if(!f.closedAt){
    const ts=foodTimes(foodDay), last=ts.length?ts[ts.length-1]:null;
    return `<div class="card" style="padding:12px 16px">
    <div class="fd-sub">Fast ${len!=null?'&middot; '+ragSpan(longHM(len),ragFast(len)):''} &middot; broken at ${tOf(f.brokeAt)}</div>
    <div style="font-size:13px;font-weight:700;margin-top:4px">Eating window open${last?` &middot; last food ${tOf(new Date(last).toISOString())} so far ${ragSpan('('+hm(last-new Date(f.brokeAt))+')',ragWindow(last-new Date(f.brokeAt)))}`:''}</div>
    ${auto?'<div class="fd-note" style="margin:4px 0 0">Closes on its own at your last food once the day is over.</div>':''}</div>`;
  }
  return `<div class="card" style="padding:12px 16px">
    <div class="fd-sub">Fast ${len!=null?ragSpan(longHM(len),ragFast(len)):''}</div>
    <div style="font-size:13px;font-weight:700">Eating window ${tOf(f.brokeAt)} to ${tOf(f.closedAt)} ${ragSpan('('+hm(new Date(f.closedAt)-new Date(f.brokeAt))+')',ragWindow(new Date(f.closedAt)-new Date(f.brokeAt)))}</div></div>`;
}
window.foodFastSet=function(field,inputId){
  const v=document.getElementById(inputId).value;if(!v){toast('Pick a time');return;}
  let f=fastDay(foodDay);if(!f){f={date:foodDay,brokeAt:null,closedAt:null};fastDays.push(f);}
  f[field]=atTime(foodDay,v);if(f.cleared)f.cleared=f.cleared.filter(x=>x!==field);
  if(field==='closedAt'&&f.brokeAt&&new Date(f.closedAt)<new Date(f.brokeAt)){f.closedAt=atTime(shiftDay(foodDay,1),v);}   // window closed after midnight (compare as dates: server times carry +04:00, local ones Z)
  if(field==='brokeAt'&&settleEatenTimes(foodDay))saveFoodLog();
  saveFasts();renderToday();toast(field==='brokeAt'?'Fast broken':'Eating window closed');
};
window.foodFastClear=function(field){const f=fastDay(foodDay);if(!f)return;
  if(!confirm(field==='brokeAt'?'Undo the break-fast time? Your fast will show as still running.':'Reopen the eating window?'))return;
  f[field]=null;f.cleared=Array.from(new Set([...(f.cleared||[]),field]));saveFasts();renderToday();};

setInterval(()=>{const el=document.getElementById('fdFastLive');if(el&&el.offsetParent){const ms=Date.now()-new Date(el.dataset.since);el.textContent=longHM(ms);const n=el.nextElementSibling;if(n)n.textContent=(Math.floor(ms/360000)/10).toFixed(1)+' hours total';}},30000);

// ---------- ketone + glucose readings (stored in mmol/L) ----------
// Display unit. Default mg/dL: his finger-prick meter reads in mg/dL (94). Stored values stay mmol/L.
function gUnit(){try{return localStorage.getItem('fitness_glucose_unit')||'mgdl';}catch(e){return 'mgdl';}}
function gShow(mmol){return gUnit()==='mgdl'?Math.round(mmol*18):r1(mmol);}
// Traffic-light colours for Today's top metrics, owner's thresholds (7 Oct 2026). Steps and active kcal on TODAY are
// judged against the time of day (active 06:00-20:00) so a normal morning is not red; past days use the full numbers.
// Calories: up to 400 over target is amber (owner: still a small deficit at ~2,500), more than 400 over is red.
const KCAL_OVER_AMBER=400;
const KPI={steps:[4000,8000],   // steps: 8,000+ green, 4,000-7,999 amber, under 4,000 red (owner, 10 Oct 2026)
  active:[250,400]};
function kpiPace(day){
  if(day!==localDay(new Date()))return 1;
  const n=new Date(), h=n.getHours()+n.getMinutes()/60;
  return Math.max(0.1,Math.min(1,(h-6)/14));
}
// EVERY colour is judged on the number as SHOWN (owner, 12 Oct 2026: 160 of 160 protein showed amber at 159.6).
function kpiUp(v,lo,hi,f){if(v==null)return '';f=f||1;v=Math.round(v);return v>=hi*f?'var(--teal)':v>=lo*f?'var(--amber)':'var(--red)';}
// Glucose (owner, 8 Oct 2026): up to 90 green, 91-130 amber, 131+ red.
// Protein (owner, 8 Oct 2026): at/over target (160) green, 75% of it (120) up to target amber, below red.
// Nothing logged yet (still fasting) stays the neutral blue, so the day doesn't open red.
function kpiProtein(v,tgt){if(!v||!tgt)return 'var(--blue)';v=Math.round(v);return v>=tgt?'var(--teal)':v>=tgt*0.75?'var(--amber)':'var(--red)';}
// Exercise-made glucose (owner, 13 Oct 2026): a reading during a workout or up to 45 min after it is GREEN, whatever the
// number (adrenaline releases liver glucose; healthy, not a food spike). 45-60 min after: amber only above 130. A reading
// in or just after the steam room/sauna is heat noise on the sensor: grey. `at` = the reading's time; omitted = plain bands.
function glucoseContext(at){
  if(!at)return null;const t=new Date(at).getTime();
  const ss=(healthData.sessions||[]).filter(s=>s.start&&s.end&&!(s.minutes!=null&&s.minutes<MIN_WORKOUT_MIN));
  const heat=s=>/steam|sauna/i.test((s.title||'')+' '+(s.typeName||'')), T=x=>new Date(x).getTime();
  if(ss.some(s=>heat(s)&&t>=T(s.start)&&t<=T(s.end)+15*60000))return 'heat';     // heat noise wins over everything
  if(ss.some(s=>!heat(s)&&t>=T(s.start)&&t<=T(s.end)+45*60000))return 'workout';
  if(ss.some(s=>!heat(s)&&t>T(s.end)+45*60000&&t<=T(s.end)+60*60000))return 'settling';
  return null;
}
function kpiGlucose(mg,at){if(mg==null)return '';
  const cx=glucoseContext(at);
  if(cx==='heat')return 'var(--ink3)';
  if(cx==='workout')return 'var(--teal)';
  if(cx==='settling')return Math.round(mg)>130?'var(--amber)':'var(--teal)';
  if(typeof gUnit==='function'&&gUnit()!=='mgdl'){const m=Math.round(mg/18.0182*10)/10;return m>=7.3?'var(--red)':m>5.0?'var(--amber)':'var(--teal)';}   // shown in mmol/L
  mg=Math.round(mg);return mg>=131?'var(--red)':mg>90?'var(--amber)':'var(--teal)';}
// Sleep score (owner, 15 Oct 2026, matching Eight Sleep's own green): 80+ green, 70-79 amber, under 70 red.
function kpiSleepScore(v){if(v==null)return '';v=Math.round(v);return v>=80?'var(--teal)':v>=70?'var(--amber)':'var(--red)';}
// HRV vs his own 14-night average (full nights only, before this day): at/above green, up to 10% below amber, worse red.
function hrvBaseline(day){
  const v=[];for(let i=1;i<=14;i++){const sl=nightFor(shiftDay(day,-i));if(sl&&sl.hrv!=null)v.push(+sl.hrv);}
  return v.length>=3?v.reduce((a,b)=>a+b,0)/v.length:null;
}
// HRV fixed bands (owner, 10 Oct 2026; his nights mostly run 30-39 ms): 30+ green, 25-29 amber, under 25 red.
function kpiHrv(v,day){if(v==null)return '';const r=Math.round(v);return r>=30?'var(--teal)':r>=25?'var(--amber)':'var(--red)';}
function kpiSleepHR(v){if(v==null)return '';const r=Math.round(v);return r<=50?'var(--teal)':r<=55?'var(--amber)':'var(--red)';}
const RAG={g:'var(--teal)',a:'var(--amber)',r:'var(--red)'};
function ragSpan(txt,col){return col?`<span style="color:${col};font-weight:800">${txt}</span>`:txt;}
function ragDeficit(d){if(d!=null)d=Math.round(d);return d==null?'':d>=850?RAG.g:d>=400?RAG.a:RAG.r;}                 // daily kcal deficit
function ragProj(kg5w){if(kg5w!=null)kg5w=r1(kg5w);return kg5w==null?'':kg5w<=-4?RAG.g:kg5w<=-2?RAG.a:RAG.r;}          // 5-week projected change
function ragFast(ms){if(ms==null)return '';const h=Math.round(ms/60000)/60;return h>=16?RAG.g:h>=14?RAG.a:RAG.r;}
function ragWindow(ms){if(ms==null)return '';const h=Math.round(ms/60000)/60;return h<=8?RAG.g:h<=10?RAG.a:RAG.r;}
function ragKcalDay(k,tgt){if(!k)return '';k=Math.round(k);return k<=tgt?RAG.g:k<=tgt+KCAL_OVER_AMBER?RAG.a:RAG.r;}
function ragProteinDay(p,tgt){if(!p)return '';p=Math.round(p);return p>=tgt?RAG.g:p>=tgt*0.75?RAG.a:RAG.r;}
function ragWeekChange(v){if(v!=null)v=r1(v);return v==null?'':v<=-0.5?RAG.g:v<=0?RAG.a:RAG.r;}               // kg vs last week
function ragWaist(v){if(v!=null)v=r1(v);return v==null?'':v<-0.5?RAG.g:v<=0.5?RAG.a:RAG.r;}                   // cm vs last
const TREND_ARROW={1:'&darr;',2:'&searr;',3:'&rarr;',4:'&nearr;',5:'&uarr;'};
// Light glucose refresh while the app is open: only new points since the last one held, every 2 minutes.
async function refreshCgm(){
  if(document.hidden||typeof syncApi!=='function')return;
  const last=(cgmData||[]).length?cgmData[cgmData.length-1].at:null;
  let pts=null;try{pts=await syncApi('/api/fitness/cgm'+(last?'?since='+encodeURIComponent(last):''));}catch(e){return;}
  if(!pts||!pts.length)return;
  const cut=Date.now()-3*86400000;
  cgmData=(cgmData||[]).concat(pts).filter(x=>new Date(x.at).getTime()>cut);
  try{store(CGM_KEY,cgmData);}catch(e){}
  if(typeof currentSection!=='undefined'&&currentSection==='food'&&currentSubpage.food==='today')renderToday();
}
setInterval(refreshCgm,120000);
window.refreshCgm=refreshCgm;
function cgmOn(day){return (cgmData||[]).filter(x=>localDay(new Date(x.at))===day);}
// ---------- glucose chart with meal markers (owner, 11 Oct 2026) ----------
// A meal = food logged within 30 min of the previous item. Each meal gets a dot on the chart's floor; tapping it shows
// the foods and the response (rise over the 30-min baseline, peak, time to peak), with a jump to the foods in the log.
function mealsOn(day){
  const L=entriesFor(day).filter(e=>e.at).sort((a,b)=>tAt(a)-tAt(b)), out=[];
  L.forEach(e=>{const t=tAt(e);const m=out[out.length-1];if(m&&t-m.lastT<=30*60000){m.items.push(e);m.lastT=t;}else out.push({t0:t,lastT:t,items:[e]});});
  return out;
}
function mealResponse(m,next){
  const pts=(cgmData||[]).map(x=>({t:new Date(x.at).getTime(),v:x.mmol*18.0182}));
  const before=pts.filter(p=>p.t>=m.t0-30*60000&&p.t<=m.t0).map(p=>p.v).sort((a,b)=>a-b);
  const end=Math.min(m.t0+150*60000,next?Math.max(next.t0,m.t0+45*60000):Infinity);
  const after=pts.filter(p=>p.t>=m.t0&&p.t<=end);
  if(!before.length||!after.length)return null;
  const base=before[Math.floor(before.length/2)], pk=after.reduce((a,b)=>b.v>a.v?b:a);
  const rise=Math.round(pk.v-base);
  return {base:Math.round(base),peak:Math.round(pk.v),rise,toPeak:Math.round((pk.t-m.t0)/60000),rag:rise<30?RAG.g:rise<=50?RAG.a:RAG.r};
}
// Workouts on the glucose chart (owner, 12 Oct 2026): a square at each session's start (10+ min), tap for what it did.
// Heat (steam/sauna) distorts the sensor, and no real glucose moves faster than ~5 mg/dL a minute (judged over 3+ minutes), so both are flagged.
function workoutsOn(day){return sessionsOn(day).filter(s=>s.start).map(s=>{
  const c=(cardioSessions||[]).find(x=>x&&x.watch&&x.watch.uid===s.id), d=c&&typeof getCardioExDef==='function'?getCardioExDef(c.exerciseId):null;
  const name=(d&&d.name)||s.title||String(s.typeName||'Workout').replace(/_/g,' ').toLowerCase().replace(/^./,x=>x.toUpperCase());
  return {t0:new Date(s.start).getTime(),t1:new Date(s.end).getTime(),name,s,heat:/steam|sauna/i.test(name+' '+(s.title||''))};
}).sort((a,b)=>a.t0-b.t0);}
function workoutResponse(w,next){              // the window stops where the next session starts
  const pts=(cgmData||[]).map(x=>({t:new Date(x.at).getTime(),v:x.mmol*18.0182})).sort((a,b)=>a.t-b.t);
  const before=pts.filter(p=>p.t>=w.t0-15*60000&&p.t<=w.t0).map(p=>p.v).sort((a,b)=>a-b);
  const stop=next?next.t0:Infinity, win=pts.filter(p=>p.t>=w.t0&&p.t<=Math.min(w.t1+45*60000,stop));
  if(!before.length||!win.length)return null;
  const base=before[Math.floor(before.length/2)], pk=win.reduce((a,b)=>b.v>a.v?b:a), lo=win.reduce((a,b)=>b.v<a.v?b:a);
  const during=pts.filter(p=>p.t>=w.t0&&p.t<=Math.min(w.t1+15*60000,stop));let jump=false;
  for(let i=1;i<during.length;i++){const q=during.slice(0,i).reverse().find(p=>during[i].t-p.t>=3*60000);if(!q)continue;const dt=(during[i].t-q.t)/60000;if(dt<=10&&Math.abs(during[i].v-q.v)/dt>5)jump=true;}   // over 3+ min: 1-min readings are noisy
  return {base:Math.round(base),peak:Math.round(pk.v),low:Math.round(lo.v),rise:Math.round(pk.v-base),peakAt:pk.t,artefact:w.heat||jump};
}
function drawCgm(){
  const el=document.getElementById('fdCgmChart');if(!el)return;
  const cg=cgmOn(foodDay), cs=getComputedStyle(document.documentElement), c=cs.getPropertyValue('--blue').trim()||'#185FA5', txc=cs.getPropertyValue('--ink3').trim()||'#888';
  const ms=mealsOn(foodDay), vals=cg.map(x=>+gShow(x.mmol)), floor=vals.length?Math.min(...vals):0;
  window._cgmMeals=ms;
  if(window._cgmChart)window._cgmChart.destroy();
  const resp=ms.map((m,i)=>mealResponse(m,ms[i+1]));
  const ws=workoutsOn(foodDay);window._cgmWorkouts=ws;
  const col=v=>v.replace(/var\(([^)]+)\)/,(a,b)=>cs.getPropertyValue(b).trim());
  window._cgmChart=new Chart(el,{type:'line',data:{datasets:[
      {data:cg.map(x=>({x:new Date(x.at).getTime(),y:+gShow(x.mmol)})),borderColor:c,borderWidth:2,pointRadius:0,tension:0.3},
      {type:'scatter',data:ms.map(m=>({x:m.t0,y:floor})),pointRadius:7,pointHoverRadius:9,pointStyle:'triangle',
        backgroundColor:resp.map(r=>r?r.rag.replace(/var\(([^)]+)\)/,(a,b)=>cs.getPropertyValue(b).trim()):txc),borderColor:'transparent'},
      {type:'scatter',data:ws.map(w=>({x:w.t0,y:floor})),pointRadius:6,pointHoverRadius:8,pointStyle:'rect',
        backgroundColor:ws.map(w=>w.heat?txc:col('var(--teal)')),borderColor:'transparent'}]},
    options:{responsive:true,maintainAspectRatio:false,plugins:{legend:{display:false},tooltip:{enabled:false}},
      onClick:(ev,els)=>{const hit=els.find(e=>e.datasetIndex===1);if(hit)return foodMealPanel(hit.index);const w=els.find(e=>e.datasetIndex===2);if(w)foodWorkoutPanel(w.index);},
      scales:{x:{type:'linear',ticks:{color:txc,font:{size:9},maxTicksLimit:6,callback:v=>new Date(v).toLocaleTimeString('en-GB',{hour:'2-digit',minute:'2-digit'})},grid:{display:false}},
        y:{ticks:{color:txc,font:{size:9},maxTicksLimit:4},grid:{display:false},suggestedMin:floor-4}}}});
}
window.foodMealPanel=function(i){
  const ms=window._cgmMeals||[], m=ms[i];if(!m)return;
  const r=mealResponse(m,ms[i+1]), u=gUnit()==='mgdl'?'mg/dL':'mmol/L', cv=v=>u==='mg/dL'?v:r1(v/18.0182);
  const ov=document.createElement('div');ov.id='mealOverlay';
  ov.style.cssText='position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,0.5);display:flex;align-items:flex-end;justify-content:center';
  ov.innerHTML=`<div onclick="event.stopPropagation()" style="width:100%;max-width:440px;box-sizing:border-box;background:var(--surface);border-radius:16px 16px 0 0;padding:16px 16px calc(env(safe-area-inset-bottom,0px) + 16px)">
    <div class="fd-sub">Meal at ${new Date(m.t0).toLocaleTimeString('en-GB',{hour:'2-digit',minute:'2-digit'})}</div>
    <div style="margin:6px 0 10px;font-size:13px;line-height:1.5">${m.items.map(e=>esc(e.name)).join(', ')}</div>
    ${r?`<div class="fd-row" style="margin-top:0">
      <div class="fd-cell"><div class="v" style="color:${r.rag}">${r.rise>0?'+':''}${cv(r.rise)}</div><div class="l">Rise ${u}</div></div>
      <div class="fd-cell"><div class="v" style="color:${kpiGlucose(r.peak)}">${cv(r.peak)}</div><div class="l">Peak (from ${cv(r.base)})</div></div>
      <div class="fd-cell"><div class="v">${r.toPeak}m</div><div class="l">To peak</div></div></div>`
      :'<div class="fd-note">No sensor readings around this meal.</div>'}
    <div class="fd-actions"><button class="fd-act main" onclick="foodMealShow(${i})">Show in log</button><button class="fd-act" onclick="document.getElementById('mealOverlay').remove()">Close</button></div></div>`;
  ov.onclick=()=>ov.remove();document.body.appendChild(ov);
};
window.foodWorkoutPanel=function(i){
  const w=(window._cgmWorkouts||[])[i];if(!w)return;
  const r=workoutResponse(w,(window._cgmWorkouts||[])[i+1]), u=gUnit()==='mgdl'?'mg/dL':'mmol/L', cv=v=>u==='mg/dL'?v:r1(v/18.0182), hm=t=>new Date(t).toLocaleTimeString('en-GB',{hour:'2-digit',minute:'2-digit'});
  const ov=document.createElement('div');ov.id='mealOverlay';
  ov.style.cssText='position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,0.5);display:flex;align-items:flex-end;justify-content:center';
  ov.innerHTML=`<div onclick="event.stopPropagation()" style="width:100%;max-width:440px;box-sizing:border-box;background:var(--surface);border-radius:16px 16px 0 0;padding:16px 16px calc(env(safe-area-inset-bottom,0px) + 16px)">
    <div class="fd-sub">${esc(w.name)}</div>
    <div style="margin:6px 0 10px;font-size:13px;color:var(--ink2)">${hm(w.t0)} to ${hm(w.t1)} &middot; ${Math.round((w.t1-w.t0)/60000)} min${w.s.avgHR!=null?' &middot; avg '+Math.round(w.s.avgHR)+' / max '+Math.round(w.s.maxHR)+' bpm':''}</div>
    ${r?`<div class="fd-row" style="margin-top:0">
      <div class="fd-cell"><div class="v">${r.rise>0?'+':''}${cv(r.rise)}</div><div class="l">Rise ${u}</div></div>
      <div class="fd-cell"><div class="v" style="color:${kpiGlucose(r.peak,r.peakAt)}">${cv(r.peak)}</div><div class="l">Peak at ${hm(r.peakAt)} (from ${cv(r.base)})</div></div>
      <div class="fd-cell"><div class="v">${cv(r.low)}</div><div class="l">Low</div></div></div>
      <div class="fd-note" style="margin:8px 0 0">${w.heat?'Heat distorts the sensor: readings in and just after the steam room or sauna are not real glucose.':r.artefact?'Some readings moved faster than glucose can, likely sensor noise (heat, pressure or sweat). Read the shape, not the exact peak.':'Hard efforts raise glucose: adrenaline releases liver sugar faster than the muscles use it. Normal, and it settles within the hour.'}</div>`
      :'<div class="fd-note">No sensor readings around this session.</div>'}
    <div class="fd-actions"><button class="fd-act" onclick="document.getElementById('mealOverlay').remove()">Close</button></div></div>`;
  ov.onclick=()=>ov.remove();document.body.appendChild(ov);
};
window.foodMealShow=function(i){
  const m=(window._cgmMeals||[])[i];const o=document.getElementById('mealOverlay');if(o)o.remove();if(!m)return;
  const els=m.items.map(e=>document.querySelector(`.fd-entry[data-id="${e.id}"]`)).filter(Boolean);
  if(!els.length)return;
  els[0].scrollIntoView({behavior:'smooth',block:'center'});
  els.forEach(el=>{el.classList.add('flash');setTimeout(()=>el.classList.remove('flash'),2200);});
};

// ---------- Glucose tab: every meal's response + a food leaderboard (server-computed, 30 days) ----------
function sparkSvg(curve,base){
  if(!curve||curve.length<2)return '';
  const W=120,H=36, xs=curve.map(p=>p[0]), ys=curve.map(p=>p[1]).concat([base]);
  const x0=-30,x1=150, y0=Math.min(...ys)-3, y1=Math.max(...ys)+3;
  const X=x=>((x-x0)/(x1-x0)*W).toFixed(1), Y=y=>(H-(y-y0)/(y1-y0)*H).toFixed(1);
  return `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" aria-hidden="true"><line x1="${X(0)}" x2="${X(0)}" y1="0" y2="${H}" stroke="var(--border2)" stroke-dasharray="2 2"/><line x1="0" x2="${W}" y1="${Y(base)}" y2="${Y(base)}" stroke="var(--border2)"/><polyline fill="none" stroke="var(--blue)" stroke-width="1.8" points="${curve.map(p=>X(p[0])+','+Y(p[1])).join(' ')}"/></svg>`;
}
async function renderGlucose(){
  const el=document.getElementById('page-food-glucose');if(!el)return;
  el.innerHTML='<div class="card"><div class="fd-note" style="margin:0">Loading&hellip;</div></div>';
  let d=null;try{d=await syncApi('/api/fitness/glucose/meals?days=30');}catch(e){}
  if(!d){el.innerHTML='<div class="card"><div class="fd-note" style="margin:0">Could not reach Cortex.</div></div>';return;}
  const col=r=>r==='green'?RAG.g:r==='amber'?RAG.a:r==='red'?RAG.r:'';
  const lb=d.leaderboard||[], ms=d.meals||[];
  el.innerHTML=`${lb.length?`<div class="card" style="padding:10px 12px"><div class="fd-sub">Food leaderboard &middot; average rise of meals containing it</div>
      <div style="margin-top:6px">${lb.map(x=>`<div style="display:flex;justify-content:space-between;padding:5px 0;border-bottom:0.5px solid var(--border);font-size:13px"><span>${esc(x.name)} <span style="color:var(--ink3);font-size:11px">&times;${x.meals}</span></span><span style="font-weight:800;color:${col(x.rag)}">+${x.avgRise} <span style="font-weight:600;font-size:11px;color:var(--ink3)">(${x.min} to ${x.max})</span></span></div>`).join('')}</div>
      <div class="fd-note" style="margin:6px 0 0">Foods eaten in 2+ meals. Mixed meals share the credit, so read it as a guide.</div></div>`:''}
    ${ms.map(m=>`<div class="card" style="padding:10px 12px">
      <div style="display:flex;justify-content:space-between;align-items:baseline"><div style="font-size:12px;font-weight:800">${fmtDate(m.date)} &middot; ${new Date(m.at).toLocaleTimeString('en-GB',{hour:'2-digit',minute:'2-digit'})}</div>
        <div style="font-size:15px;font-weight:900;color:${col(m.rag)}">${m.rise>0?'+':''}${m.rise}</div></div>
      <div style="display:flex;gap:10px;align-items:center;margin-top:6px">
        ${sparkSvg(m.curve,m.baseline)}
        <div style="font-size:11px;color:var(--ink3);line-height:1.5">${m.baseline} &rarr; <b style="color:${kpiGlucose(m.peak)}">${m.peak}</b> mg/dL<br>peak at ${m.toPeak} min${m.back!=null?' &middot; back in '+m.back+' min':''}<br>${fmtN(m.kcal)} kcal &middot; ${m.carbs} g carbs</div></div>
      <div style="font-size:12px;margin-top:6px;line-height:1.45">${m.foods.map(f=>esc(f.name)).join(', ')}</div>
      ${m.tags.length?`<div style="display:flex;gap:4px;flex-wrap:wrap;margin-top:6px">${m.tags.map(t=>`<span style="font-size:10px;font-weight:700;padding:2px 7px;border-radius:9px;background:var(--border);color:var(--ink2)">${esc(t)}</span>`).join('')}</div>`:''}
    </div>`).join('')||'<div class="card"><div class="fd-note" style="margin:0">No meals with sensor data yet.</div></div>'}
    <div class="fd-note">Rise = peak minus the median of the 30 minutes before the first bite; green under +30, amber +30 to 50, red over 50 mg/dL. Window: up to 2.5 h, or until the next meal.</div>`;
}

function readingsOn(day){return readings.filter(x=>(x.kind==='ketones'||x.kind==='glucose')&&localDay(new Date(x.at))===day).sort((a,b)=>tAt(a)-tAt(b));}
// What state was he in when the reading was taken? Worked out from the actual times, not from the
// moment it was saved: before break-fast = fasted (since last night's window close); after = time
// since the last food with an eaten-at time.
function readingState(x){
  const day=localDay(new Date(x.at)), t=new Date(x.at), f=fastDay(day), prev=fastDay(shiftDay(day,-1));
  const ate=foodLog.filter(e=>e.at&&new Date(e.at)<=t&&localDay(new Date(e.at))===day).sort((a,b)=>tAt(b)-tAt(a))[0];
  const broke=f&&f.brokeAt?new Date(f.brokeAt):null;
  if((!broke||t<broke)&&!ate){
    const since=lastCloseBefore(t);
    return {fasted:true,label:since?'fasted '+longHM(t-since):(x.context==='pre break-fast'?'fasted':(x.context||''))};
  }
  if(ate)return {fasted:false,label:hm(t-new Date(ate.at))+' after '+ate.name.split(',')[0].split(' (')[0].toLowerCase()};
  return {fasted:false,label:hm(t-broke)+' after break-fast'};
}
function gki(list){   // glucose-ketone index from a glucose and ketone reading taken within 30 minutes
  const k=list.filter(x=>x.kind==='ketones'), g=list.filter(x=>x.kind==='glucose');
  for(const a of k)for(const b of g)if(Math.abs(new Date(a.at)-new Date(b.at))<=30*60000&&a.value>0)return r1(b.value/a.value);
  return null;
}
// Manual finger-prick entry is OFF by default (owner, 6 Oct 2026: no ketone strips for a while, the Libre covers
// glucose). The Libre block still shows whenever sensor data exists; the switch is on the Fasting page.
function manualReadingsOn(){try{return localStorage.getItem('fitness_manual_readings')==='1';}catch(e){return false;}}
window.foodToggleManualReadings=function(){try{localStorage.setItem('fitness_manual_readings',manualReadingsOn()?'0':'1');}catch(e){}renderFasting();toast(manualReadingsOn()?'Finger-prick entry shown on Today':'Finger-prick entry hidden');};
function readingsCard(){
  const list=readingsOn(foodDay), f=fastDay(foodDay), g=gki(list), u=gUnit();
  const manual=manualReadingsOn()||list.length>0;
  // one-tap ketone entry (owner, 15 Oct 2026): just the number, time and date stamped automatically
  const ketBtn=foodDay===localDay(new Date())?`<button class="btn-sm" style="float:right" onclick="foodQuickKetones()">+ Ketones</button>`:'';
  if(!manual&&!cgmOn(foodDay).length)return ketBtn?`<div class="card" style="padding:10px 16px;display:flex;justify-content:space-between;align-items:center"><div class="fd-sub">Ketones</div>${ketBtn}</div>`:'';
  const ctx=!f||!f.brokeAt?'pre break-fast':'after eating';
  const cg=cgmOn(foodDay), last=cg.length?cg[cg.length-1]:null;
  return `<div class="card" style="padding:12px 16px">
    ${last?`<div style="display:flex;justify-content:space-between;align-items:baseline;margin-bottom:6px">
      <div class="fd-sub">Libre sensor</div><div style="font-size:12px;color:var(--ink3)">${ketBtn} ${tOf(last.at)}${foodDay===localDay(new Date())?' &middot; '+Math.round((Date.now()-new Date(last.at))/60000)+' min ago':''}</div></div>
      <div style="display:flex;gap:16px;align-items:baseline;margin-bottom:6px"><div class="fd-big" style="font-size:28px;color:${kpiGlucose(Math.round(last.mmol*18.0182),last.at)}">${gShow(last.mmol)} <span style="font-size:13px;color:var(--ink3)">${u==='mgdl'?'mg/dL':'mmol/L'}</span></div>
      <div style="font-size:12px;color:var(--ink3)">day ${gShow(Math.min(...cg.map(x=>x.mmol)))} to ${ragSpan(gShow(Math.max(...cg.map(x=>x.mmol))),(()=>{const hi=cg.reduce((a,x)=>x.mmol>a.mmol?x:a);return kpiGlucose(Math.round(hi.mmol*18.0182),hi.at);})())}, avg ${ragSpan(gShow(cg.reduce((a,x)=>a+x.mmol,0)/cg.length),kpiGlucose(Math.round(cg.reduce((a,x)=>a+x.mmol,0)/cg.length*18.0182)))}</div></div>
      <div style="position:relative;height:90px;margin-bottom:10px"><canvas id="fdCgmChart" role="img" aria-label="Glucose today"></canvas></div>`:''}
    ${!manual?'</div>':''}${!manual?'':`
    <div class="fd-sub" style="margin-bottom:6px">Ketones and glucose${g!=null?` &middot; GKI ${g}`:''}${last?'':ketBtn}</div>
    ${list.map(x=>`<div class="fd-entry" style="cursor:default;padding:5px 0"><div class="n" style="font-size:13px">${x.kind==='ketones'?'Ketones '+r1(x.value)+' mmol/L':'Glucose '+gShow(x.value)+(u==='mgdl'?' mg/dL':' mmol/L')}</div>
      <div class="q">${tOf(x.at)} &middot; ${esc(readingState(x).label)}${x.notes?' &middot; '+esc(x.notes):''} <button class="hist-del" onclick="foodDelReading('${x.id}')">&times;</button></div></div>`).join('')}
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:6px">
      <div><div style="font-size:10px;color:var(--ink3);font-weight:700">KETONES mmol/L</div><input class="fd-input" type="number" step="0.1" inputmode="decimal" id="fdKet"/></div>
      <div><div style="font-size:10px;color:var(--ink3);font-weight:700">GLUCOSE <a href="#" onclick="foodToggleGUnit();return false" style="color:var(--teal)">${u==='mgdl'?'mg/dL':'mmol/L'}</a></div><input class="fd-input" type="number" step="0.1" inputmode="decimal" id="fdGlu"/></div>
    </div>
    <input class="fd-input" id="fdRdNote" placeholder="Note (optional), e.g. 2 slices biltong 5 min before" style="margin-top:8px;font-size:14px"/>
    <div style="display:flex;gap:8px;margin-top:8px;align-items:center">
      <span style="font-size:11px;color:var(--ink3);font-weight:700;white-space:nowrap">TAKEN AT</span>
      ${timePick('fdRdT',foodDay===localDay(new Date())?nowHM():'',true)}</div>
    <div style="display:flex;gap:8px;margin-top:8px">
      <select id="fdCtx" class="fd-input" style="font-size:14px">${['pre break-fast','after eating','random'].map(c=>`<option ${c===ctx?'selected':''}>${c}</option>`).join('')}</select>
      <button class="fd-btn" style="width:auto;margin:0;padding:0 18px" onclick="foodSaveReadings()">Save</button></div></div>`}`;
}
window.foodQuickKetones=function(){
  openModal('Ketones',`<div class="form-group"><label class="form-label">Ketones (mmol/L)</label>
    <input type="number" step="0.1" inputmode="decimal" id="fdQK" style="font-size:22px" autofocus/></div>
    <div class="form-group"><label class="form-label">Note (optional)</label><input type="text" id="fdQKN" placeholder="e.g. after the 4x4"/></div>
    <div class="fd-note" style="margin:0">Saved with today's date and the time now.</div>`,
  function(){
    const v=+document.getElementById('fdQK').value;
    if(document.getElementById('fdQK').value===''||!(v>=0&&v<15)){toast('Enter ketones in mmol/L');return;}
    const f=fastDay(localDay(new Date()));
    readings.push({id:newId('rd'),at:new Date().toISOString(),kind:'ketones',value:r1(v),
      context:!f||!f.brokeAt?'pre break-fast':'after eating',notes:(document.getElementById('fdQKN').value||'').trim()||null});
    saveReadings();closeModal();renderToday();toast('Ketones '+r1(v)+' saved');
  });
  setTimeout(()=>{const el=document.getElementById('fdQK');if(el)el.focus();},150);
};
window.foodToggleGUnit=function(){try{localStorage.setItem('fitness_glucose_unit',gUnit()==='mgdl'?'mmol':'mgdl');}catch(e){}renderToday();};
window.foodSaveReadings=function(){
  const k=document.getElementById('fdKet').value, g=document.getElementById('fdGlu').value, ctx=document.getElementById('fdCtx').value;
  if(k===''&&g===''){toast('Enter a reading');return;}
  const tv=document.getElementById('fdRdT').value;
  if(!tv){toast('Set the time it was taken');return;}
  const at=atTime(foodDay,tv);
  if(k!==''){const v=+k;if(!(v>=0&&v<15)){toast('Ketones look wrong');return;}readings.push({id:newId('rd'),at,kind:'ketones',value:r1(v),context:ctx,notes:(document.getElementById('fdRdNote').value||'').trim()||null});}
  const note=(document.getElementById('fdRdNote').value||'').trim()||null;
  if(g!==''){let v=+g;
    // A meter in mg/dL typed into mmol/L mode (94 instead of 5.2): no real reading is over 30 mmol/L, so convert.
    if(gUnit()==='mgdl'||v>30){if(gUnit()!=='mgdl')toast(v+' looks like mg/dL: saved as '+r1(v/18.0182)+' mmol/L');v=v/18.0182;}
    if(!(v>1&&v<35)){toast('Glucose looks wrong');return;}
    readings.push({id:newId('rd'),at,kind:'glucose',value:Math.round(v*100)/100,context:ctx,notes:note});}
  saveReadings();renderToday();toast('Reading saved');
};
window.foodDelReading=function(id){const i=readings.findIndex(x=>x.id===id);if(i<0)return;markDeleted('readings',id);readings.splice(i,1);saveReadings();renderToday();};

let fastChart=null;
function renderFasting(){
  const el=document.getElementById('page-food-fasting'), today=localDay(new Date());
  const days=[];for(let i=0;i<30;i++)days.push(shiftDay(today,-i));
  const rows=days.map(d=>{const L=readingsOn(d), pre=L.filter(x=>readingState(x).fasted);
    const kk=pre.find(x=>x.kind==='ketones')||L.find(x=>x.kind==='ketones'), gg=pre.find(x=>x.kind==='glucose')||L.find(x=>x.kind==='glucose');
    return {d,len:fastLength(d),f:fastDay(d),k:kk?kk.value:null,g:gg?gg.value:null,gki:gki(pre.length?pre:L)};});
  const lens=rows.slice(0,7).map(r=>r.len).filter(x=>x!=null);
  const avg=lens.length?lens.reduce((a,b)=>a+b,0)/lens.length:null;
  const u=gUnit();
  el.innerHTML=`<div class="card"><div class="fd-row" style="margin-top:0">
      <div class="fd-cell"><div class="v">${hm(avg)}</div><div class="l">Avg fast, 7 days</div></div>
      <div class="fd-cell"><div class="v">${lens.length}</div><div class="l">Fasts logged</div></div>
      <div class="fd-cell"><div class="v">${hm(rows.map(r=>r.len).filter(x=>x!=null).reduce((a,b)=>Math.max(a,b),0)||null)}</div><div class="l">Longest, 30 days</div></div>
    </div></div>
    <div class="chart-section"><div class="chart-title" style="margin-bottom:8px">Fast length and pre break-fast ketones</div>
      <div style="position:relative;width:100%;height:210px"><canvas id="fdFastChart" role="img" aria-label="Fast length and ketones"></canvas></div></div>
    <div class="card" style="padding:8px 12px">
      <div class="fd-hrow h"><div>Day</div><div>Fast</div><div>Ketones</div><div>Glucose</div><div>GKI</div></div>
      ${rows.map(r=>`<div class="fd-hrow"><div>${dayLabel(r.d).replace('Yesterday','Yest.')}${isFree(r.d)?FREE_TAG:''}</div><div>${r.len!=null?ragSpan(hm(r.len),ragFast(r.len)):'—'}</div><div>${r.k!=null?r1(r.k):'—'}</div><div>${r.g!=null?gShow(r.g):'—'}</div><div>${r.gki??'—'}</div></div>`).join('')}
    </div>
    <div class="card" style="display:flex;justify-content:space-between;align-items:center;padding:12px 16px"><div><div class="fd-sub">Finger-prick entry on Today</div><div class="fd-note" style="margin:2px 0 0">Ketone and glucose strips</div></div>
      <button class="btn-sm" onclick="foodToggleManualReadings()">${manualReadingsOn()?'Hide':'Show'}</button></div>
    <div class="card" id="fdLibreCard"><div class="fd-sub">FreeStyle Libre</div><div class="fd-note" style="margin:4px 0">Checking&hellip;</div></div>
    <div class="fd-note">Glucose in ${u==='mgdl'?'mg/dL':'mmol/L'} (tap the unit on Today to switch). GKI = glucose / ketones, both in mmol/L, from readings taken within 30 minutes of each other.</div>`;
  libreCard();
  const cr=rows.slice().reverse(), cs=getComputedStyle(document.documentElement);
  const teal=cs.getPropertyValue('--teal').trim()||'#1D9E75', purple=cs.getPropertyValue('--purple').trim()||'#534AB7', txc=cs.getPropertyValue('--ink3').trim()||'#888', gc=cs.getPropertyValue('--border').trim()||'rgba(0,0,0,0.1)';
  if(fastChart)fastChart.destroy();
  fastChart=new Chart(document.getElementById('fdFastChart'),{type:'bar',data:{labels:cr.map(r=>fmtDate(r.d)),datasets:[
    {type:'bar',label:'Fast (hours)',data:cr.map(r=>r.len!=null?r1(r.len/3600000):null),backgroundColor:teal+'99',borderRadius:3,yAxisID:'y'},
    {type:'line',label:'Ketones mmol/L',data:cr.map(r=>r.k),borderColor:purple,backgroundColor:purple,pointRadius:3,spanGaps:true,yAxisID:'y1'}
  ]},options:{responsive:true,maintainAspectRatio:false,plugins:{legend:{labels:{color:txc,boxWidth:10,font:{size:11}}}},
    scales:{x:{ticks:{color:txc,font:{size:9},maxRotation:60},grid:{display:false}},y:{ticks:{color:txc,font:{size:10}},grid:{color:gc}},
      y1:{position:'right',ticks:{color:txc,font:{size:10}},grid:{display:false}}}}});
}

// ---------- FreeStyle Libre connection (LibreLinkUp follower login, stored server-side only) ----------
async function libreCard(){
  const el=document.getElementById('fdLibreCard');if(!el)return;
  let st=null;try{st=await syncApi('/api/fitness/libre/status');}catch(e){}
  const form=`<div class="fd-note" style="margin:4px 0 8px">Enter the LibreLinkUp <b>follower</b> login you created for Cortex. It is checked with Abbott, stored on the server, and never shown again.</div>
    <input class="fd-input" id="lbE" type="email" autocomplete="off" placeholder="Follower email" style="margin-bottom:8px"/>
    <input class="fd-input" id="lbP" type="password" autocomplete="new-password" placeholder="Follower password"/>
    <button class="fd-btn" onclick="foodLibreConnect()">Connect Libre</button>`;
  if(!st||!st.connected){el.innerHTML='<div class="fd-sub">FreeStyle Libre</div>'+form;return;}
  el.innerHTML=`<div class="fd-sub">FreeStyle Libre &middot; connected</div>
    <div style="font-size:13px;margin-top:4px">${st.latest?`Latest ${gShow(st.latest.mmol)} at ${tOf(st.latest.at)}`:'No readings yet (the sensor needs 60 minutes to warm up)'}</div>
    <div class="fd-note" style="margin:4px 0 0">Follower ${esc(st.email||'')} &middot; checked every 5 minutes${st.last_poll?', last '+new Date(st.last_poll*1000).toLocaleTimeString('en-GB',{hour:'2-digit',minute:'2-digit'}):''}</div>
    <details style="margin-top:8px"><summary style="font-size:12px;color:var(--ink3)">Change login</summary>${form}</details>`;
}
window.foodLibreConnect=async function(){
  const e=document.getElementById('lbE').value.trim(), p=document.getElementById('lbP').value;
  if(!e||!p){toast('Enter email and password');return;}
  toast('Checking with Abbott…');
  try{
    const t=syncToken();
    const r=await fetch(API_BASE+'/api/fitness/libre/connect',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+t},body:JSON.stringify({email:e,password:p})});
    const j=await r.json();
    if(!r.ok){toast(j.detail||'Could not connect');return;}
    toast(j.points!=null?'Connected: '+j.points+' readings pulled':'Connected');
    libreCard();if(typeof syncNow==='function')syncNow(false);
  }catch(err){toast('Could not reach Cortex');}
};

// ---------- recovery: sleep (Eight Sleep score + Health Connect detail) and resting HR, night vs day ----------
// A night belongs to the day it ENDED on (the server keys both sources that way).
function durHM(min){return min==null?'—':Math.floor(min/60)+'h '+String(Math.round(min%60)).padStart(2,'0');}
function pick(a,b){return a!=null?a:(b!=null?b:null);}
function sleepFor(day){
  const e=(healthData.eightSleep||[]).find(x=>x.date===day)||null, h=healthDay(day)||{};
  const min=pick(e&&e.durationMin,h.sleepMin);
  if(!e&&min==null)return null;
  return {score:e?e.score:null, min,
    deep:pick(e&&e.deepMin,h.sleepDeepMin), rem:pick(e&&e.remMin,h.sleepRemMin), light:pick(e&&e.lightMin,h.sleepLightMin),
    awake:pick(h.sleepAwakeMin), hrMin:pick(h.sleepHRMin), hrAvg:pick(h.sleepHRAvg,e&&e.hr),
    hrv:pick(h.sleepHrvMs,e&&e.hrv), resp:pick(h.sleepResp,e&&e.resp), start:h.sleepStart||null, end:h.sleepEnd||null};
}
const NAP_MIN=180;   // a sleep under 3 hours is a nap: listed, but never "last night", an average or a chart point
function isNap(sl){return !!sl&&sl.min!=null&&sl.min<NAP_MIN;}
function nightFor(day){const sl=sleepFor(day);return sl&&!isNap(sl)?sl:null;}
function nightHR(sl){return sl?pick(sl.hrMin,sl.hrAvg):null;}
window.foodGoRecovery=function(){
  const b=[...document.querySelectorAll('button')].find(x=>x.textContent.trim()==='Recovery');if(b)b.click();
};
let recChart=null;
function renderRecovery(){
  const el=document.getElementById('page-food-recovery'), today=localDay(new Date());
  const days=[];for(let i=0;i<30;i++)days.push(shiftDay(today,-i));
  const rows=days.map(d=>{const any=sleepFor(d), sl=isNap(any)?null:any, h=healthDay(d);
    return {d,any,sl,nap:isNap(any),night:nightHR(sl),day:h?pick(h.dayRestingHR):null};});
  const last=rows.find(r=>r.sl)||null, sl=last&&last.sl;
  const avg=(k,n)=>{const v=rows.slice(0,n).map(k).filter(x=>x!=null);return v.length?v.reduce((a,b)=>a+b,0)/v.length:null;};
  const cell=(v,l)=>`<div class="fd-cell"><div class="v">${v}</div><div class="l">${l}</div></div>`;
  const stage=(m,l,c)=>m?`<div style="flex:${m};background:${c};height:10px" title="${l}"></div>`:'';
  const a7s=avg(r=>r.sl&&r.sl.score,7), a7n=avg(r=>r.night,7), a7d=avg(r=>r.day,7);
  el.innerHTML=`${sl?`<div class="card">
      <div class="fd-sub">${last.d===today?'Last night':'Latest night, ending '+dayLabel(last.d).toLowerCase()}${sl.start&&sl.end?` &middot; ${tOf(sl.start)} to ${tOf(sl.end)}`:''}</div>
      <div class="fd-row">${cell(sl.score!=null?ragSpan(fmtN(sl.score),kpiSleepScore(sl.score)):'—','Sleep score')}${cell(durHM(sl.min),'Asleep')}${cell(sl.hrv!=null?ragSpan(fmtN(sl.hrv),kpiHrv(sl.hrv,last.d)):'—','HRV ms')}</div>
      ${sl.deep!=null||sl.rem!=null?`<div style="display:flex;border-radius:5px;overflow:hidden;margin-top:12px;gap:1px">${stage(sl.deep,'Deep','var(--purple)')}${stage(sl.rem,'REM','var(--blue)')}${stage(sl.light,'Light','var(--teal)')}${stage(sl.awake,'Awake','var(--amber)')}</div>
      <div style="font-size:11px;color:var(--ink3);margin-top:6px">Deep ${durHM(sl.deep)} &middot; REM ${durHM(sl.rem)} &middot; Light ${durHM(sl.light)}${sl.awake!=null?' &middot; Awake '+durHM(sl.awake):''}</div>`:''}
      <div class="fd-row">${cell(nightHR(sl)!=null?ragSpan(fmtN(nightHR(sl)),kpiSleepHR(nightHR(sl))):'—',sl.hrMin!=null?'Sleeping HR (low)':'Sleeping HR')}${cell(last.day!=null?fmtN(last.day):'—','Day resting HR')}${cell(sl.resp!=null?r1(sl.resp):'—','Breaths/min')}</div>
    </div>`:`<div class="card"><div class="fd-sub">Sleep</div><div class="fd-note" style="margin:4px 0 0">No sleep data yet. Eight Sleep writes to Health Connect each morning (Bridge 1.3.0 reads it); the score comes from the Eight Sleep connection below.</div></div>`}
    <div class="card"><div class="fd-row" style="margin-top:0">
      ${cell(a7s!=null?fmtN(a7s):'—','Avg score, 7 days')}${cell(a7n!=null?fmtN(a7n):'—','Sleeping HR, 7d')}${cell(a7d!=null?fmtN(a7d):'—','Day resting HR, 7d')}
    </div><div class="fd-note" style="margin:8px 0 0">Sleeping HR is the lowest 5-minute average overnight (mattress); naps under 3 hours are left out of everything but the table. Day resting HR is the lowest 10-minute average on the watch between 6am and 8pm, away from workouts. Both falling over weeks is the aerobic base coming back.</div></div>
    <div class="chart-section"><div class="chart-title" style="margin-bottom:8px">Sleep score and resting heart rate, 30 days</div>
      <div style="position:relative;width:100%;height:220px"><canvas id="fdRecChart" role="img" aria-label="Sleep score and resting heart rate"></canvas></div></div>
    <div class="card" style="padding:8px 12px">
      <div class="fd-hrow h"><div>Night to</div><div>Score</div><div>Asleep</div><div>Sleep HR</div><div>Day HR</div></div>
      ${rows.map(r=>{const x=r.any;return `<div class="fd-hrow"${r.nap?' style="color:var(--ink3)"':''}><div>${dayLabel(r.d).replace('Yesterday','Yest.')}${isFree(shiftDay(r.d,-1))?FREE_TAG:''}</div><div>${r.nap?'nap':(x&&x.score!=null?ragSpan(fmtN(x.score),kpiSleepScore(x.score)):'—')}</div><div>${x?durHM(x.min):'—'}</div><div>${r.nap?'—':(r.night!=null?ragSpan(fmtN(r.night),kpiSleepHR(r.night)):'—')}</div><div>${r.day!=null?fmtN(r.day):'—'}</div></div>`;}).join('')}
    </div>
    <div class="card" id="fdEightCard"><div class="fd-sub">Eight Sleep</div><div class="fd-note" style="margin:4px 0">Checking&hellip;</div></div>`;
  eightCard();
  const cr=rows.slice().reverse(), cs=getComputedStyle(document.documentElement);
  const teal=cs.getPropertyValue('--teal').trim()||'#1D9E75', purple=cs.getPropertyValue('--purple').trim()||'#534AB7', amber=cs.getPropertyValue('--amber').trim()||'#BA7517', txc=cs.getPropertyValue('--ink3').trim()||'#888', gc=cs.getPropertyValue('--border').trim()||'rgba(0,0,0,0.1)';
  if(recChart)recChart.destroy();
  recChart=new Chart(document.getElementById('fdRecChart'),{type:'bar',data:{labels:cr.map(r=>fmtDate(r.d)),datasets:[
    {type:'bar',label:'Sleep score',data:cr.map(r=>r.sl&&r.sl.score),backgroundColor:teal+'88',borderRadius:3,yAxisID:'y'},
    {type:'line',label:'Sleeping HR',data:cr.map(r=>r.night),borderColor:purple,backgroundColor:purple,pointRadius:2,spanGaps:true,yAxisID:'y1'},
    {type:'line',label:'Day resting HR',data:cr.map(r=>r.day),borderColor:amber,backgroundColor:amber,pointRadius:2,spanGaps:true,yAxisID:'y1'}
  ]},options:{responsive:true,maintainAspectRatio:false,plugins:{legend:{labels:{color:txc,boxWidth:10,font:{size:11}}}},
    scales:{x:{ticks:{color:txc,font:{size:9},maxRotation:60},grid:{display:false}},y:{min:0,max:100,ticks:{color:txc,font:{size:10}},grid:{color:gc}},
      y1:{position:'right',ticks:{color:txc,font:{size:10}},grid:{display:false}}}}});
}

// ---------- Eight Sleep connection (his Eight Sleep login, stored server-side only) ----------
async function eightCard(){
  const el=document.getElementById('fdEightCard');if(!el)return;
  let st=null;try{st=await syncApi('/api/fitness/eightsleep/status');}catch(e){}
  const form=`<div class="fd-note" style="margin:4px 0 8px">Your Eight Sleep app login, used only to read the nightly sleep score (Health Connect has no score). It is checked with Eight Sleep, stored on the server, and never shown again.</div>
    <input class="fd-input" id="esE" type="email" autocomplete="off" placeholder="Eight Sleep email" style="margin-bottom:8px"/>
    <input class="fd-input" id="esP" type="password" autocomplete="new-password" placeholder="Eight Sleep password"/>
    <button class="fd-btn" onclick="foodEightConnect()">Connect Eight Sleep</button>`;
  if(!st||!st.connected){el.innerHTML='<div class="fd-sub">Eight Sleep</div>'+form;return;}
  el.innerHTML=`<div class="fd-sub">Eight Sleep &middot; connected</div>
    <div style="font-size:13px;margin-top:4px">${st.latest?`Latest score ${fmtN(st.latest.score)} (${esc(st.latest.day)})`:'No nights yet'}</div>
    <div class="fd-note" style="margin:4px 0 0">${esc(st.email||'')}${st.last_poll?' &middot; last checked '+new Date(st.last_poll*1000).toLocaleTimeString('en-GB',{hour:'2-digit',minute:'2-digit'}):''}</div>
    <details style="margin-top:8px"><summary style="font-size:12px;color:var(--ink3)">Change login</summary>${form}</details>`;
}
window.foodEightConnect=async function(){
  const e=document.getElementById('esE').value.trim(), p=document.getElementById('esP').value;
  if(!e||!p){toast('Enter email and password');return;}
  toast('Checking with Eight Sleep…');
  try{
    const r=await fetch(API_BASE+'/api/fitness/eightsleep/connect',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+syncToken()},body:JSON.stringify({email:e,password:p})});
    const j=await r.json();
    if(!r.ok){toast(j.detail||'Could not connect');return;}
    toast(j.days!=null?'Connected: '+j.days+' nights pulled':'Connected');
    eightCard();if(typeof syncNow==='function')syncNow(false);
  }catch(err){toast('Could not reach Cortex');}
};

// ---------- mission strip (top of every screen): goal weight + date, progress bar, one pep line ----------
// The goal numbers are the owner's (foodTargets.mission, synced). Everything shown is computed from his own
// logs: 7-day average weight, a straight-line pace from start to goal, logging streaks, real deficits.
function missionDays(a,b){return Math.round((new Date(b+'T12:00:00')-new Date(a+'T12:00:00'))/86400000);}
// Body fat from the Hume (owner, 10 Dec 2026): the 7-day average of MORNING readings (the server serves only the
// first reading before noon). A trend line, not the truth: it reads high when dehydrated. Calorie maths stays on
// the DEXA lean mass (mission.leanKg); this is display only.
function humeFat(to,days){
  to=to||localDay(new Date());days=days||7;const from=shiftDay(to,-(days-1));
  const v=(healthData.weights||[]).filter(w=>w.bodyFatPct!=null&&w.date>=from&&w.date<=to).map(w=>+w.bodyFatPct);
  return v.length?{avg:v.reduce((a,b)=>a+b,0)/v.length,n:v.length}:null;
}
function humeLatest(){return (healthData.weights||[]).filter(w=>w.bodyFatPct!=null).sort((a,b)=>a.date<b.date?-1:1).pop()||null;}
function weightMilestones(){return (healthData.milestones||[]).slice().sort((a,b)=>a.date<b.date?-1:1);}
function missionStats(){
  const m=foodTargets.mission;if(!m||!m.goalKg||!m.startKg||!m.goalDate||!m.startDate)return null;
  const today=localDay(new Date()), all=weighIns().filter(w=>w.date>=m.startDate);
  const cur=baseWeight(), total=m.startKg-m.goalKg;
  const span=missionDays(m.startDate,m.goalDate), day=missionDays(m.startDate,today)+1, left=missionDays(today,m.goalDate);
  const lost=cur!=null?m.startKg-cur:null;
  const pct=lost!=null&&total>0?Math.max(0,Math.min(100,lost/total*100)):0;
  const paceKg=m.startKg-total*Math.min(1,Math.max(0,(day-1)/span));          // where the straight line says today
  const vsPace=cur!=null?paceKg-cur:null;                                      // + = ahead
  const hf=humeFat(), fat=hf?hf.avg:(m.leanKg&&cur?(1-m.leanKg/cur)*100:null);
  const low=all.length?Math.min(...all.map(w=>w.kg)):null;
  const todayW=all.find(w=>w.date===today);
  let streak=0;for(let d=today;;d=shiftDay(d,-1)){if(d<m.startDate)break;if(entriesFor(d).length)streak++;else if(d!==today)break;}
  const yd=shiftDay(today,-1), ye=entriesFor(yd), yb=fullDayBurn(yd), yDef=ye.length&&yb!=null?yb-totals(ye).kcal:null;
  let eta=null;
  if(lost!=null&&lost>0&&day>=14){const rate=lost/(day-1);eta=shiftDay(today,Math.ceil((cur-m.goalKg)/rate));}
  return {m,today,cur,total,day,left,lost,pct,paceKg,vsPace,fat,low,todayW,streak,yDef,eta};
}
function missionPep(s){
  const m=s.m;
  if(s.cur!=null&&s.cur<=m.goalKg)return `Goal reached: ${r1(s.cur)} kg. You did it.`;
  if(s.todayW&&s.low!=null&&s.todayW.kg<=s.low&&s.todayW.kg<m.startKg)return `New low this morning: ${r1(s.todayW.kg)} kg. Down ${r1(m.startKg-s.todayW.kg)} kg since day one.`;
  if(m.milestoneKg&&s.cur!=null&&s.cur<=m.milestoneKg)return `Milestone hit: under ${r1(m.milestoneKg)} kg${m.milestoneFat?', sub-'+m.milestoneFat+'%':''}. Now for ${r1(m.goalKg)}.`;
  if(s.vsPace!=null&&s.day>=7&&s.vsPace>=0.3)return `${r1(s.vsPace)} kg ahead of pace. Keep doing exactly this.`;
  if(s.vsPace!=null&&s.day>=7&&s.vsPace<=-0.3)return `${r1(-s.vsPace)} kg behind pace. One tight week closes it.`;
  return '';
}
// Weekly checkpoints: every Sunday from the start to the goal date has a target on the straight line from start to goal.
// A week is judged on the 7-day average up to that Sunday (owner's call: one salty day must not fail a week).
// Targets stay on the ORIGINAL line: a missed week does not make the next one easier.
function missionWeeks(m){
  const span=missionDays(m.startDate,m.goalDate), total=m.startKg-m.goalKg, out=[], all=weighIns(), today=localDay(new Date());
  let d=m.startDate;while(new Date(d+'T12:00:00').getDay()!==0)d=shiftDay(d,1);
  if(d===m.startDate)d=shiftDay(d,7);
  for(;d<=m.goalDate;d=shiftDay(d,7)){
    const target=Math.round((m.startKg-total*missionDays(m.startDate,d)/span)*10)/10;
    const raw=avgBetween(all,shiftDay(d,-6),d), avg=raw==null?null:Math.round(raw*10)/10;   // judge on the 1-decimal figure he sees
    const state=d>today?'future':(avg==null?'nodata':(avg<=target?'hit':(avg-target<=AMBER_KG?'close':'miss')));
    out.push({date:d,target,avg,state,current:d>=today&&shiftDay(d,-6)<=today});
  }
  return out;
}
// NOW is judged against TODAY's point on the straight line (owner, 12 Oct 2026), not Sunday's checkpoint:
// on or under pace green, up to AMBER_KG (1 kg, owner 15 Nov 2026) over amber, more red. Both sides rounded to the 1 decimal he sees.
// Sunday recap (owner, 18 Oct 2026): once Sunday's weigh-in is in, the week is over. Show how it went and the next
// target straight away. Verdict uses the checkpoint bands (hit by 0.3+ = smashed, on/under = done, up to AMBER_KG over = just short).
// Deficit = the 7 days up to this morning's weigh-in (last Sunday to Saturday, owner 18 Oct 2026), days with both food and watch data only.
function weekRecap(m,wk){
  const today=localDay(new Date());
  if(new Date(today+'T12:00:00').getDay()!==0)return null;
  const i=wk.findIndex(w=>w.date===today);if(i<0)return null;
  if(!weighIns().some(w=>w.date===today))return null;
  const w=wk[i], next=wk[i+1]||null;if(w.avg==null)return null;
  const diff=Math.round((w.avg-w.target)*10)/10;
  const v=diff<=-0.3?{t:'Smashed it',c:RAG.g}:diff<=0?{t:'Done it',c:RAG.g}:diff<=AMBER_KG?{t:'Just short',c:RAG.a}:{t:'Missed it',c:RAG.r};
  let def=0,n=0;
  for(let k=1;k<=7;k++){const d=shiftDay(today,-k),e=entriesFor(d),b=fullDayBurn(d);if(e.length&&b!=null){def+=b-totals(e).kcal;n++;}}
  return {w,next,diff,v,def:n?Math.round(def):null,perDay:n?Math.round(def/n):null,n};
}
function recapLines(r){
  const dTxt=r.diff===0?'on target':(r.diff<0?r1(-r.diff)+' under':r1(r.diff)+' over');
  return `<div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px;margin-top:7px;padding-top:6px;border-top:0.5px solid var(--border)">
      <span style="font-size:15px;font-weight:900;font-style:italic;letter-spacing:0.06em;text-transform:uppercase;color:${r.v.c}">${r.v.t}</span>
      <span style="font-size:11px;color:var(--ink2);text-align:right">week avg <b>${r.w.avg}</b> vs ${r.w.target} &middot; <b style="color:${r.v.c}">${dTxt}</b></span></div>
    <div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px;margin-top:3px;font-size:11px">
      <span style="color:var(--ink2)">${r.def!=null?`7-day deficit <b style="color:${ragDeficit(r.perDay)}">${fmtN(r.def)} kcal</b>${r.n<7?' ('+r.n+' days)':''}`:''}</span>
      ${r.next?`<span>Next <b style="color:var(--teal);font-size:13px">${r.next.target} kg</b> by Sun ${fmtDate(r.next.date)}</span>`:''}</div>`;
}
// weight RAG bands (owner 15 Nov 2026): on or under = green, up to 1 kg over = amber, more than 1 kg over = red,
// for today's pace point, the weekly checkpoints, the Sunday recap and the 7-day average alike
const AMBER_KG=1.0;
function ragPace(s){if(s.cur==null||s.paceKg==null)return 'inherit';const d=Math.round((r1(s.cur)-r1(s.paceKg))*10)/10;return d<=0?RAG.g:d<=AMBER_KG?RAG.a:RAG.r;}
window.renderMission=function(){
  const el=document.getElementById('missionStrip');if(!el)return;
  const s=missionStats();
  if(!s){el.innerHTML=`<button onclick="foodEditMission()" style="width:100%;margin:8px 0 2px;background:none;border:0.5px dashed var(--border2);border-radius:var(--radius);padding:8px;font-size:12px;font-weight:700;color:var(--ink3);cursor:pointer">Set your mission goal</button>`;return;}
  const m=s.m;
  const wk=missionWeeks(m), recap=weekRecap(m,wk);
  // once Sunday's weigh-in is in, "this week" is next week
  const sunDone=new Date(s.today+'T12:00:00').getDay()===0&&weighIns().some(w=>w.date===s.today);
  const cw=(sunDone?wk.find(w=>w.date>s.today):null)||wk.find(w=>w.current)||wk.find(w=>w.state==='future')||null;
  const cur1=s.cur!=null?r1(s.cur):null, pep=missionPep(s), wkTxt=cw&&cur1!=null?(cur1<=cw.target?'on target':r1(cur1-cw.target)+' kg to go'):'';
  const msg=pep||(s.eta?`On your current trend: ${r1(m.goalKg)} kg around ${fmtDate(s.eta)}.`:'');
  el.innerHTML=`<div onclick="foodEditMission()" style="cursor:pointer;margin:6px 0 2px;padding:8px 11px;border-radius:var(--radius);background:var(--bg,transparent);border:0.5px solid var(--border)">
    <div style="display:flex;justify-content:space-between;align-items:flex-end;gap:10px">
      <div>
        <div style="display:flex;align-items:center;gap:5px;font-size:10px;font-weight:800;letter-spacing:0.12em;color:var(--teal)"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1"/></svg>MISSION</div>
        <div style="font-size:30px;font-weight:900;line-height:1.05;color:var(--teal);letter-spacing:-0.02em">${r1(m.goalKg)}<span style="font-size:15px;font-weight:800"> kg</span></div>
        <div style="font-size:10.5px;color:var(--ink3);font-weight:700;white-space:nowrap">${m.goalFat?m.goalFat+'% &middot; ':''}by ${fmtDate(m.goalDate)}</div>
      </div>
      ${(()=>{const v=(typeof vo2Records!=='undefined'?vo2Records:[]).filter(x=>x&&x.value!=null).sort((a,b)=>a.date<b.date?-1:1).pop();if(!v)return '';
        return `<div style="text-align:center">
        <div style="display:flex;align-items:center;justify-content:center;gap:4px;font-size:10px;font-weight:800;letter-spacing:0.12em;color:var(--blue)"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13 3l0 7l6 0l-8 11l0 -7l-6 0l8 -11"/></svg>VO2 MAX</div>
        <div class="fd-vo2">${r1(v.value)}</div>
        <div style="font-size:10.5px;color:var(--ink3);font-weight:700;white-space:nowrap">tested ${fmtDate(v.date)}</div></div>`;})()}
      <div style="text-align:right">
        <div style="font-size:10px;font-weight:800;letter-spacing:0.12em;color:var(--ink3)">NOW</div>
        <div style="font-size:22px;font-weight:900;line-height:1.1;color:${ragPace(s)}">${s.cur!=null?r1(s.cur)+'<span style="font-size:13px;font-weight:800"> kg</span>':'&mdash;'}</div>
        ${s.fat!=null?`<div class="fd-fatnow" style="font-size:19px;font-weight:900;line-height:1.1;color:var(--ink)">~${Math.round(s.fat)}<span style="font-size:12px;font-weight:800">% fat</span></div>`:''}
        <div style="font-size:10.5px;color:var(--ink3);font-weight:700;white-space:nowrap">${s.cur!=null?'<span style="color:var(--amber)">'+r1(Math.max(0,s.cur-m.goalKg))+' to go</span>':''}</div>
      </div>
    </div>
    <div style="display:flex;gap:4px;margin-top:7px;align-items:center" title="Weekly checkpoints">
      ${wk.map(w=>`<div title="Sun ${fmtDate(w.date)}: target ${w.target} kg${w.avg!=null&&w.state!=='future'?', 7-day avg '+w.avg+' kg':''}" style="flex:1;height:8px;border-radius:4px;background:${w.state==='hit'?'var(--teal)':w.state==='close'?'var(--amber)':w.state==='miss'?'var(--red)':'var(--border)'};${w.current?'outline:1.5px solid var(--ink);outline-offset:1px':''}"></div>`).join('')}
      <div style="font-size:10px;color:var(--ink3);white-space:nowrap;margin-left:4px">${s.left>0?s.left+'d left':'deadline'}</div>
    </div>
    ${recap?recapLines(recap):''}
    ${!recap&&cw?`<div style="display:flex;justify-content:space-between;align-items:baseline;margin-top:6px;font-size:11px">
      <span>This week <b>${cw.target} kg</b> by Sun ${fmtDate(cw.date)}</span>
      <span style="font-weight:800;color:${cur1!=null&&cur1<=cw.target?'var(--teal)':'var(--amber)'}">${wkTxt}</span></div>`:''}
    ${!recap&&msg?`<div style="margin-top:4px;font-size:11px;font-weight:700;color:var(--teal)">${esc(msg)}</div>`:''}
  </div>`;
};
window.foodEditMission=function(){
  const m=foodTargets.mission||{};
  const f=(id,l,v,t)=>`<div class="form-group"><label class="form-label">${l}</label><input type="${t||'number'}" step="0.1" id="${id}" value="${v==null?'':v}"/></div>`;
  openModal('Mission',`
    ${f('msGk','Goal weight (kg)',m.goalKg)}${f('msGf','Goal body fat (%)',m.goalFat)}${f('msGd','Goal date',m.goalDate,'date')}
    ${f('msMk','Milestone weight (kg)',m.milestoneKg)}${f('msMf','Milestone body fat (%)',m.milestoneFat)}
    ${f('msSk','Start weight (kg)',m.startKg)}${f('msSd','Start date',m.startDate,'date')}${f('msLk','Lean mass from DEXA (kg)',m.leanKg)}
    <div class="fd-note">Body fat shown is the 7-day average of your morning Hume readings (a trend: it reads high when you are dehydrated). With no Hume readings it falls back to 1 minus lean mass over your 7-day average weight. Calories always use the DEXA lean mass. The amber marker is where a straight line from start to goal says you should be today.</div>`,
  function(){
    const v=id=>{const x=document.getElementById(id).value;return x===''?null:x;};
    foodTargets.mission={goalKg:+v('msGk')||null,goalFat:+v('msGf')||null,goalDate:v('msGd'),milestoneKg:+v('msMk')||null,
      milestoneFat:+v('msMf')||null,startKg:+v('msSk')||null,startDate:v('msSd'),leanKg:+v('msLk')||null};
    saveTargets();closeModal();renderMission();toast('Mission saved');
  });
};

// ---------- Bloods: lab results by panel, year on year, plus the next-test checklist ----------
// Server-owned (fitness.lab_results via the pull); values are the lab's own, flags computed on the server.
const LAB_PANELS=['Metabolic','Lipids','Advanced lipids','Liver','Kidney','Iron','Vitamins','Minerals','Thyroid','Hormones','Inflammation','Blood count','Screening','Urine','Heavy metals','Body composition','Other'];
function labRag(r){
  if(!r||r.value==null)return '';
  if(!r.flag)return (r.low!=null||r.high!=null)?RAG.g:'';
  const lim=r.flag==='high'?r.high:r.low;if(lim==null||!lim)return RAG.a;
  return Math.abs(r.value-lim)/Math.abs(lim)>0.25?RAG.r:RAG.a;
}
function labVal(r){if(!r)return '—';return r.value!=null?(Math.round(r.value*1000)/1000).toLocaleString():esc(r.text||'—');}
function labRange(r){
  if(!r)return '';
  if(r.low!=null&&r.high!=null)return r.low+'–'+r.high;
  if(r.high!=null)return '< '+r.high;
  if(r.low!=null)return '> '+r.low;
  return esc(r.ref||'');
}
let labsOpen=null;
function renderBloods(){
  const el=document.getElementById('page-food-bloods');
  const res=(labsData&&labsData.results)||[], wish=(labsData&&labsData.wishlist)||[];
  const blood=res.filter(r=>r.panel!=='Body composition');
  const dates=[...new Set(blood.map(r=>r.date))].sort().slice(-3);
  const latest=dates[dates.length-1];
  const flagged=blood.filter(r=>r.date===latest&&r.flag);
  const byPanel={};
  blood.forEach(r=>{(byPanel[r.panel]=byPanel[r.panel]||{});(byPanel[r.panel][r.marker]=byPanel[r.panel][r.marker]||{})[r.date]=r;});
  const due=latest?shiftDay(latest,365):null;
  const yr=d=>new Date(d+'T12:00:00').toLocaleDateString('en-GB',{month:'short',year:'numeric'});
  const cell=(r)=>`<div style="text-align:right;color:${labRag(r)};font-weight:${r&&r.flag?800:600}">${labVal(r)}${r&&r.flag?(r.flag==='high'?' ↑':' ↓'):''}</div>`;
  const panels=LAB_PANELS.filter(p=>byPanel[p]).map(p=>{
    const rows=Object.entries(byPanel[p]);
    const nFlag=rows.filter(([m,v])=>v[latest]&&v[latest].flag).length;
    const open=labsOpen===null?nFlag>0:labsOpen===p;
    return `<div class="card" style="padding:10px 12px">
      <div onclick="foodLabsToggle('${p}')" style="display:flex;justify-content:space-between;cursor:pointer;align-items:center">
        <div style="font-size:13px;font-weight:800">${p}</div>
        <div style="font-size:11px;color:${nFlag?'var(--amber)':'var(--ink3)'};font-weight:700">${nFlag?nFlag+' out of range':rows.length+(rows.length===1?' marker':' markers')+', all in range'}</div></div>
      ${open?`<div style="display:grid;grid-template-columns:1fr ${dates.map(()=>'56px').join(' ')} 74px;gap:4px 8px;font-size:12px;margin-top:8px;align-items:baseline">
        <div class="fd-sub" style="font-size:10px">Marker</div>${dates.map(d=>`<div class="fd-sub" style="font-size:10px;text-align:right">${yr(d)}</div>`).join('')}<div class="fd-sub" style="font-size:10px;text-align:right">Range</div>
        ${rows.map(([m,v])=>{const any=v[latest]||v[dates[dates.length-2]]||Object.values(v)[0];
          return `<div>${esc(m)}<span style="color:var(--ink3);font-size:10px"> ${esc(any.unit||'')}</span></div>${dates.map(d=>cell(v[d])).join('')}<div style="text-align:right;color:var(--ink3);font-size:10px">${labRange(any)}</div>`;}).join('')}
      </div>`:''}
    </div>`;}).join('');
  const body=res.filter(r=>r.panel==='Body composition'), bdate=body.length?body[body.length-1].date:null;
  const pr={high:0,medium:1,low:2};
  const todo=wish.filter(w=>!w.done).sort((a,b)=>(pr[a.priority]??3)-(pr[b.priority]??3));
  const doneW=wish.filter(w=>w.done);
  el.innerHTML=`<div class="card"><div class="fd-row" style="margin-top:0">
      <div class="fd-cell"><div class="v">${latest?yr(latest):'—'}</div><div class="l">Last bloods</div></div>
      <div class="fd-cell"><div class="v" style="${flagged.length?'color:var(--amber)':''}">${flagged.length}</div><div class="l">Out of range</div></div>
      <div class="fd-cell"><div class="v">${due?yr(due):'—'}</div><div class="l">Next due</div></div>
    </div>
    ${flagged.length?`<div class="fd-note" style="margin:10px 0 0">Out of range last time: ${flagged.map(r=>esc(r.marker)+' '+labVal(r)).join(', ')}. Flags use the lab's own ranges; they are questions for your doctor, not a diagnosis.</div>`:''}
    </div>
    ${panels||'<div class="card"><div class="fd-note" style="margin:0">No lab results yet.</div></div>'}
    ${body.length?`<div class="card" style="padding:10px 12px"><div style="font-size:13px;font-weight:800">Body composition scan &middot; ${yr(bdate)}</div>
      <div style="display:grid;grid-template-columns:1fr auto;gap:4px 8px;font-size:12px;margin-top:8px">
      ${body.filter(r=>r.date===bdate).map(r=>`<div>${esc(r.marker)}</div><div style="text-align:right">${labVal(r)} <span style="color:var(--ink3);font-size:10px">${esc(r.unit||'')}</span></div>`).join('')}</div>
      <div class="fd-note" style="margin:8px 0 0">${esc(body[0].lab||'')}. A bioimpedance scale reads differently from DEXA; compare like with like.</div></div>`:''}
    <div class="card"><div class="fd-sub">Add at the next test &middot; ${todo.length} to go</div>
      ${['high','medium','low'].map(p=>{const L=todo.filter(w=>w.priority===p);if(!L.length)return '';
        return `<div style="font-size:11px;font-weight:800;color:${p==='high'?'var(--amber)':'var(--ink3)'};text-transform:uppercase;letter-spacing:0.04em;margin:10px 0 4px">${p} priority</div>`+
          L.map(w=>`<div style="padding:5px 0;border-bottom:0.5px solid var(--border)"><div style="font-size:13px;font-weight:700">${esc(w.marker)}</div><div style="font-size:11px;color:var(--ink3)">${esc(w.reason||'')}</div></div>`).join('');}).join('')}
      ${doneW.length?`<div class="fd-note" style="margin:10px 0 0">Done: ${doneW.map(w=>esc(w.marker)).join(', ')}</div>`:''}
    </div>
    <div class="card"><div class="fd-sub">Add a lab report</div>
      <div class="fd-note" style="margin:4px 0 8px">Upload the PDF (or a photo) of a new report. It is read and shown to you to check before anything is saved.</div>
      <input type="file" id="labFile" accept="application/pdf,image/*" class="fd-input"/>
      <button class="fd-btn" onclick="foodLabUpload()">Read report</button></div>`;
}
window.foodLabsToggle=function(p){labsOpen=labsOpen===p?'':p;renderBloods();};
let labDraft=null;
window.foodLabUpload=async function(){
  const f=(document.getElementById('labFile').files||[])[0];if(!f){toast('Choose a file first');return;}
  if(f.size>14000000){toast('File too large (max 14 MB)');return;}
  const data=await new Promise((res,rej)=>{const r=new FileReader();r.onload=()=>res(r.result);r.onerror=rej;r.readAsDataURL(f);});
  toast('Reading the report… this takes about a minute');
  try{
    const r=await fetch(API_BASE+'/api/fitness/labs/extract',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+syncToken()},body:JSON.stringify({file:data})});
    const j=await r.json();if(!r.ok){toast(j.detail||'Could not read it');return;}
    labDraft={taken:j.taken,lab:j.lab,source:f.name,rows:j.rows};
    openSheet('Check the results',`<div class="fd-note" style="margin:0 0 8px">Compare with the report. Untick anything wrong; only ticked rows are saved.</div>
      <div class="form-group"><label class="form-label">Collection date</label><input class="fd-input" id="labTaken" type="date" value="${esc(j.taken)}"/></div>
      <div class="fd-note" style="margin:0 0 8px">${esc(j.lab)}</div>
      ${j.rows.map((x,i)=>`<label style="display:flex;gap:8px;align-items:flex-start;padding:5px 0;border-bottom:0.5px solid var(--border);font-size:12px">
        <input type="checkbox" checked data-i="${i}" class="labRow"/><div style="flex:1"><b>${esc(x[1])}</b> <span style="color:var(--ink3)">${esc(x[0])}</span></div>
        <div style="text-align:right;${x[7]?'color:var(--amber);font-weight:800':''}">${esc(x[2])} ${esc(x[3]||'')}<div style="font-size:10px;color:var(--ink3)">${esc(x[6]||((x[4]!=null?x[4]:'')+'–'+(x[5]!=null?x[5]:'')))}</div></div></label>`).join('')}
      <button class="fd-btn" onclick="foodLabSave()">Save ${j.rows.length} results</button>`);
  }catch(e){toast('Could not reach Cortex');}
};
window.foodLabSave=async function(){
  if(!labDraft)return;
  const keep=[...document.querySelectorAll('.labRow')].filter(c=>c.checked).map(c=>labDraft.rows[+c.dataset.i]);
  const taken=document.getElementById('labTaken').value;
  if(!/^\d{4}-\d{2}-\d{2}$/.test(taken)){toast('Set the collection date');return;}
  try{
    const r=await fetch(API_BASE+'/api/fitness/labs/save',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+syncToken()},body:JSON.stringify({taken,lab:labDraft.lab,source:labDraft.source,rows:keep})});
    const j=await r.json();if(!r.ok){toast(j.detail||'Could not save');return;}
    closeSheet();toast('Saved '+j.stored+' results');labDraft=null;if(typeof syncNow==='function')syncNow(false);
  }catch(e){toast('Could not reach Cortex');}
};

// ---------- creatine (daily dose, default 10 g) ----------
function creatineOn(day){return supplements.filter(x=>x.date===day&&x.name==='creatine');}
function creatineStreak(){
  let n=0,d=localDay(new Date());
  if(!creatineOn(d).length)d=shiftDay(d,-1);           // today not taken yet doesn't break the streak
  while(creatineOn(d).length){n++;d=shiftDay(d,-1);}
  return n;
}
function creatineCard(){
  const taken=creatineOn(foodDay), g=taken.reduce((a,x)=>a+(+x.grams||0),0), dose=+foodTargets.creatine||10;
  const st=creatineStreak();
  if(taken.length)return `<div class="card" style="display:flex;justify-content:space-between;align-items:center;padding:12px 16px">
    <div><div class="fd-sub">Creatine</div><div style="font-size:16px;font-weight:800;color:var(--teal)">&#10003; ${r1(g)} g taken</div>
    <div style="font-size:11px;color:var(--ink3)">${st>1?st+' days in a row':''}</div></div>
    <button class="btn-sm" onclick="foodCreatineUndo()">Undo</button></div>`;
  const late=foodDay<localDay(new Date())||(foodDay===localDay(new Date())&&new Date().getHours()>=20), cc=late?RAG.r:RAG.a;
  return `<div class="card" style="padding:12px 16px;border:1px solid ${cc}">
    <div class="fd-sub" style="margin-bottom:6px;color:${cc}">Creatine not taken${foodDay===localDay(new Date())?' yet today':''}</div>
    <div style="display:flex;gap:8px;align-items:center"><input class="fd-input" type="number" step="0.5" inputmode="decimal" id="fdCreIn" value="${dose}" style="max-width:110px"/>
    <span style="font-size:13px;color:var(--ink3)">g</span>
    <button class="fd-btn" style="width:auto;margin:0 0 0 auto;padding:0 18px" onclick="foodCreatineTake()">Taken</button></div>
    ${st?`<div style="font-size:11px;color:var(--ink3);margin-top:6px">${st}-day streak, keep it going</div>`:''}</div>`;
}
window.foodCreatineTake=function(){
  const g=+document.getElementById('fdCreIn').value;
  if(!(g>0&&g<=50)){toast('Enter the grams');return;}
  supplements.push({id:newId('sup'),date:foodDay,name:'creatine',grams:r1(g)});
  if(g!==+foodTargets.creatine){foodTargets.creatine=r1(g);saveTargets();}   // remember the usual dose
  saveSupplements();renderToday();toast('Creatine logged');
};
window.foodCreatineUndo=function(){
  const t=creatineOn(foodDay);if(!t.length)return;
  t.forEach(x=>markDeleted('supplements',x.id));supplements=supplements.filter(x=>!t.includes(x));saveSupplements();renderToday();
};
function weighCard(){
  const t=localDay(new Date()), w=bodyweightLog.find(b=>b.date===t);
  if(w)return `<div class="card" style="display:flex;justify-content:space-between;align-items:center;padding:12px 16px">
    <div><div class="fd-sub">Weigh-in</div><div style="font-size:18px;font-weight:800;color:var(--teal)">&#10003; ${w.kg} kg${w.notes==='Hume'?'<span style="font-size:11px;font-weight:700;color:var(--ink3)"> &middot; from Hume</span>':''}</div></div>
    <button class="btn-sm" onclick="document.querySelector('.subnav-btn[data-sub=weight]').click()">Trend</button></div>`;
  return `<div class="card" style="padding:12px 16px;border:1px solid var(--amber)"><div class="fd-sub" style="margin-bottom:6px;color:var(--amber)">Morning weigh-in not logged yet</div>
    <div style="display:flex;gap:8px"><input class="fd-input" type="number" step="0.1" inputmode="decimal" id="wtTodayIn" placeholder="kg"/>
    <button class="fd-btn" style="width:auto;margin:0;padding:0 18px" onclick="foodLogWeight(null,'wtTodayIn')">Save</button></div></div>`;
}
function healthCard(h,sess){
  sess=sess.filter(s=>!/steam/i.test(s.title||''));   // owner, 3 Dec 2026: steam room sessions hidden from the Activity list
  const sync=healthData.lastSync?new Date(healthData.lastSync).toLocaleString('en-GB',{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'}):null;
  if(!h&&!sess.length){
    return `<div class="card"><div class="fd-sub" style="margin-bottom:4px">Activity</div>
      <div class="fd-note" style="margin:0">${sync?'No Health Connect data for this day yet. Last sync '+sync+'.':'Not connected yet. Install Cortex Health Bridge on your phone to pull steps, calories and workouts from Samsung Health.'}</div></div>`;
  }
  const cells=[];
  if(!cells.length&&!sess.length)return `<div class="card"><div class="fd-sub">Activity${sync?` &middot; synced ${sync}`:''}</div><div class="fd-note" style="margin:4px 0 0">No workouts logged on the watch this day.</div></div>`;
  return `<div class="card"><div class="fd-sub">Activity${sync?` &middot; synced ${sync}`:''}</div>
    ${cells.length?`<div class="fd-row">${cells.map(([v,l])=>`<div class="fd-cell"><div class="v">${v}</div><div class="l">${l}</div></div>`).join('')}</div>`:''}
    ${sess.map(s=>`<div class="fd-entry" style="cursor:default"><div><div class="n">${esc(sessionName(s))}</div>
      <div class="q">${new Date(s.start).toLocaleTimeString('en-GB',{hour:'2-digit',minute:'2-digit'})} &middot; ${fmtN(s.minutes)} min${s.avgHR!=null?` &middot; avg ${fmtN(s.avgHR)} / max ${fmtN(s.maxHR)} bpm`:''}</div></div>
      <div class="k">${s.kcal!=null?fmtN(s.kcal)+' kcal':''}</div></div>`).join('')}
  </div>`;
}
function entryRow(e){
  return `<div class="fd-entry" onclick="foodEditEntry('${e.id}')">
      <div><div class="n">${esc(e.name)}</div><div class="q">${e.at?tOf(e.at)+' &middot; ':'planned &middot; '}${unitText(e)}${e.protein!=null?(e.qtyG!=null?' &middot; ':'')+r1(e.protein)+' g protein':''}${e.notes==='photo estimate'?' &middot; <span style="color:var(--amber)">photo estimate</span>':''}</div></div>
      <div class="k">${fmtN(e.kcal)}</div></div>`;
}
// One chronological list. Long-press an entry to start selecting; then tap to add/remove more. With a selection the
// bottom buttons become Delete and Save as meal. (Meal slots and the snack list were removed 8 Oct 2026; the stored
// `meal` is still derived from the time for older reports.)
let foodSel=new Set(), foodPressT=null, foodPressFired=false;
function foodCard(list){
  const t=totals(list);
  // earliest first, planned (no time) last; compare as times: server rows carry +04:00, local ones Z
  const tms=e=>e.at?new Date(e.at).getTime():Infinity;
  const sorted=list.slice().sort((a,b)=>tms(a)-tms(b));
  const sel=foodSel.size>0;
  return `<div class="fd-meal">
    <div class="fd-meal-h"><b>${sel?foodSel.size+' selected':'Food'}</b><span>${sel?'<a href="#" onclick="foodSelClear();return false" style="color:var(--ink3)">Cancel</a>':(list.length?fmtN(t.kcal)+' kcal &middot; '+fmtN(t.protein)+' g P':'')}</span></div>
    <div class="fd-actions fd-actions-top">${sel
      ?`<button class="fd-act danger" onclick="foodSelDelete()">Delete ${foodSel.size}</button><button class="fd-act main" onclick="foodSelSaveMeal()">Save as meal</button>`
      :`<button class="fd-act main" onclick="foodOpenAdd('food')">+ Add food</button><button class="fd-act" onclick="foodOpenMeals()">+ Add a meal</button>`}</div>
    ${sorted.map(e=>`<div class="fd-entry${foodSel.has(e.id)?' sel':''}" data-id="${e.id}"
        onpointerdown="foodPressStart('${e.id}')" onpointerup="foodPressEnd()" onpointerleave="foodPressEnd()" onpointercancel="foodPressEnd()" oncontextmenu="return false"
        onclick="foodEntryTap('${e.id}')">
      <div><div class="n">${esc(e.name)}</div><div class="q">${e.at?tOf(e.at)+' &middot; ':'planned &middot; '}${unitText(e)}${e.protein!=null?(e.qtyG!=null?' &middot; ':'')+r1(e.protein)+' g protein':''}${e.notes==='photo estimate'?' &middot; <span style="color:var(--amber)">photo estimate</span>':''}</div></div>
      <div class="k">${fmtN(e.kcal)}</div></div>`).join('')}
    ${!sel&&list.length?`<div class="fd-note" style="margin:6px 0 0;text-align:center">Press and hold an item to select it</div>`:''}
  </div>`;
}
window.foodPressStart=function(id){
  foodPressFired=false;clearTimeout(foodPressT);
  foodPressT=setTimeout(()=>{foodPressFired=true;foodSel.add(id);try{navigator.vibrate&&navigator.vibrate(20);}catch(e){}renderToday();},450);
};
window.foodPressEnd=function(){clearTimeout(foodPressT);};
window.foodEntryTap=function(id){
  if(foodPressFired){foodPressFired=false;return;}            // the long-press already selected it
  if(foodSel.size){foodSel.has(id)?foodSel.delete(id):foodSel.add(id);renderToday();return;}
  foodEditEntry(id);
};
window.foodSelClear=function(){foodSel.clear();renderToday();};
window.foodSelDelete=function(){
  const ids=[...foodSel];if(!ids.length)return;
  // no second confirmation: selecting the items then tapping Delete is the confirmation (owner, 13 Oct 2026)
  ids.forEach(id=>{const i=foodLog.findIndex(x=>x.id===id);if(i>=0){markDeleted('foodLog',id);foodLog.splice(i,1);}});
  foodSel.clear();saveFoodLog();renderToday();toast('Deleted '+ids.length);
};
window.foodSelSaveMeal=function(){
  const items=foodLog.filter(e=>foodSel.has(e.id));if(!items.length)return;
  openModal('Save as meal',`<div class="form-group"><label class="form-label">Meal name</label>
    <input type="text" id="fdMealName" placeholder="e.g. Chicken, mayo and egg baguette" value="${esc(items.length===1?items[0].name:'')}"/></div>
    <div class="fd-note">${items.length} item${items.length===1?'':'s'}: ${items.map(i=>esc(i.name)).join(', ')}</div>`,
  function(){
    const name=document.getElementById('fdMealName').value.trim();
    if(!name){toast('Name the meal');return;}
    savedMeals.push({id:newId('meal'),name,source:'app',favourite:false,
      items:items.map(e=>({foodId:e.foodId||null,name:e.name,qtyG:e.qtyG??null,kcal:e.kcal??null,protein:e.protein??null,carbs:e.carbs??null,fat:e.fat??null,unitLabel:e.unitLabel||null,unitCount:e.unitCount??null}))});
    saveMeals();closeModal();foodSel.clear();renderToday();toast('Meal saved');
  });
};
window.foodOpenMeals=function(){sheetTab='meals';foodOpenAdd('food');};
function mealCard(key,label,list){
  const t=totals(list);
  return `<div class="fd-meal">
    <div class="fd-meal-h"><b>${label}</b><span>${list.length?fmtN(t.kcal)+' kcal &middot; '+fmtN(t.protein)+' g P':''}</span></div>
    ${list.map(e=>`<div class="fd-entry" onclick="foodEditEntry('${e.id}')">
      <div><div class="n">${esc(e.name)}</div><div class="q">${e.at?tOf(e.at)+' &middot; ':''}${unitText(e)}${e.protein!=null?(e.qtyG!=null?' &middot; ':'')+r1(e.protein)+' g protein':''}${e.notes==='photo estimate'?' &middot; <span style="color:var(--amber)">photo estimate</span>':''}</div></div>
      <div class="k">${fmtN(e.kcal)}</div></div>`).join('')}
    <div class="fd-actions"><button class="fd-act main" onclick="foodOpenAdd('${key}')">+ Add ${key==='snacks'?'snack':label.toLowerCase()}</button>${list.length?`<button class="fd-act" onclick="foodSaveAsMeal('${key}')">Save as meal</button>`:''}</div>
  </div>`;
}
window.foodShiftDay=function(n){
  const next=shiftDay(foodDay,n);
  if(next>shiftDay(localDay(new Date()),7))return;     // plan up to a week ahead
  foodDay=next;foodSel.clear();renderToday();
};
window.foodEditTargets=function(){
  openModal('Daily targets',`
    <div class="form-group"><label class="form-label">Calories (kcal)</label><input type="number" id="fdTgtK" value="${foodTargets.kcal||''}"/></div>
    <div class="form-group"><label class="form-label">Protein (g)</label><input type="number" id="fdTgtP" value="${foodTargets.protein||''}"/></div>
    <div class="form-group"><label class="form-label">BMR, resting burn (kcal/day)</label><input type="number" id="fdTgtB" value="${foodTargets.bmr||1873}"/></div>
    <div class="fd-note">Burned = the full day's BMR from midnight + active calories and workouts from your watch. 1,873 comes from your DEXA lean mass of 69.6 kg; update it after a new scan.</div>`,
  function(){
    const k=+document.getElementById('fdTgtK').value, p=+document.getElementById('fdTgtP').value;
    if(k>0)foodTargets.kcal=Math.round(k);
    if(p>0)foodTargets.protein=Math.round(p);
    const b=+document.getElementById('fdTgtB').value;if(b>0)foodTargets.bmr=Math.round(b);
    saveTargets();closeModal();renderToday();toast('Targets saved');
  });
};
// owner, 9 Dec 2026: he plans the next day from the day he is on, so the copy goes FORWARD (this day -> the next),
// asks first (a mis-tap copied 12 items on 9 Dec), keeps each item's time a day later, then opens the next day.
window.foodCopyDay=function(){
  const src=entriesFor(foodDay), next=shiftDay(foodDay,1);
  if(!src.length){toast('Nothing logged on this day');return;}
  const have=entriesFor(next).length, nm=d=>dayLabel(d).toLowerCase();
  if(!confirm('Copy '+src.length+' item'+(src.length===1?'':'s')+' from '+nm(foodDay)+' to '+nm(next)+'?'+
    (have?'\n\n'+nm(next).replace(/^./,c=>c.toUpperCase())+' already has '+have+' item'+(have===1?'':'s')+'; these are added on top.':'')))return;
  src.forEach(e=>{const at=e.at?new Date(new Date(e.at).getTime()+864e5).toISOString():null;
    foodLog.push(Object.assign({},e,{id:newId('fl'),date:next,at,meal:mealFor(at)}));});
  saveFoodLog();foodShiftDay(1);toast(src.length+' items copied to '+nm(next));
};

// ---------- add / edit sheet ----------
let sheet=null, sheetMeal='breakfast', sheetTab='mine', scanStream=null;
function closeSheet(){stopScan();if(sheet){sheet.remove();sheet=null;}}
function openSheet(title,inner){
  closeSheet();
  sheet=document.createElement('div');sheet.className='fd-sheet';
  sheet.innerHTML=`<div class="fd-sheet-h"><b>${title}</b><button onclick="foodCloseSheet()">Close</button></div>${inner}`;
  document.body.appendChild(sheet);
}
window.foodCloseSheet=closeSheet;
window.foodOpenAdd=function(meal){
  sheetMeal=meal||'snacks';
  openSheet('Add food',`
    <div class="fd-tabs">
      ${[['mine','My foods'],['meals','Meals'],['search','Search'],['photo','Photo'],['scan','Barcode'],['quick','Quick']].map(([k,l])=>`<button data-t="${k}" class="${k===sheetTab?'on':''}" onclick="foodSheetTab('${k}')">${l}</button>`).join('')}
    </div>
    <div class="fd-sheet-b" id="fdSheetBody"></div>`);
  window.foodSheetTab(sheetTab);
};
window.foodSheetTab=function(k){
  sheetTab=k;stopScan();
  sheet.querySelectorAll('.fd-tabs button').forEach(b=>b.classList.toggle('on',b.dataset.t===k));
  const b=document.getElementById('fdSheetBody');
  if(k==='meals'){
    b.innerHTML=`<input class="fd-input" id="fdMealQ" placeholder="Filter saved meals" oninput="foodRenderMeals()"/><div id="fdMealList" style="margin-top:10px"></div>`;
    window.foodRenderMeals();
  }else if(k==='mine'){
    b.innerHTML=`<input class="fd-input" id="fdMineQ" placeholder="Filter my foods" oninput="foodRenderMine()"/><div id="fdMineList" style="margin-top:10px"></div>`;
    window.foodRenderMine();
  }else if(k==='photo'){
    b.innerHTML=`<div class="fd-note" style="margin-top:0">Take a photo of the meal. Cortex estimates each item; check and adjust before adding. Entries are tagged "photo estimate".</div>
      <input type="file" accept="image/*" capture="environment" id="fdPhotoIn" style="display:none" onchange="foodPhotoPicked(this)"/>
      <button class="fd-btn" onclick="document.getElementById('fdPhotoIn').click()">Take or choose a photo</button>
      <input class="fd-input" id="fdPhotoNote" placeholder="Optional: e.g. ate half the rice, sauce on the side" style="margin-top:10px"/>
      <div id="fdPhotoOut" style="margin-top:12px"></div>`;
  }else if(k==='search'){
    b.innerHTML=`<div style="display:flex;gap:8px"><input class="fd-input" id="fdSearchQ" placeholder="e.g. chicken breast, greek yogurt" onkeydown="if(event.key==='Enter')foodDoSearch()"/>
      <button class="fd-btn" style="width:auto;margin:0;padding:0 16px" onclick="foodDoSearch()">Search</button></div>
      <div class="fd-note">Plain foods come from USDA, packaged products from Open Food Facts. Values are per 100 g.</div>
      <div id="fdSearchList"></div>`;
    setTimeout(()=>document.getElementById('fdSearchQ')?.focus(),50);
  }else if(k==='scan'){
    const can='BarcodeDetector' in window;
    b.innerHTML=`${can?`<video class="fd-video" id="fdVideo" playsinline muted></video><div class="fd-note" id="fdScanMsg">Point the camera at the barcode.</div>`:`<div class="fd-note">This browser cannot scan barcodes. Type the number under the barcode instead.</div>`}
      <div style="display:flex;gap:8px"><input class="fd-input" id="fdCode" inputmode="numeric" placeholder="Barcode number"/>
      <button class="fd-btn" style="width:auto;margin:0;padding:0 16px" onclick="foodLookupCode(document.getElementById('fdCode').value)">Look up</button></div>`;
    if(can)startScan();
  }else{
    b.innerHTML=`
      <div class="form-group"><label class="form-label">What was it</label><input class="fd-input" id="fdQName" placeholder="e.g. Lunch at the club"/></div>
      <div class="two-col">
        <div class="form-group"><label class="form-label">Calories</label><input class="fd-input" type="number" id="fdQK"/></div>
        <div class="form-group"><label class="form-label">Protein (g)</label><input class="fd-input" type="number" id="fdQP"/></div>
      </div>
      <div class="two-col">
        <div class="form-group"><label class="form-label">Carbs (g)</label><input class="fd-input" type="number" id="fdQC"/></div>
        <div class="form-group"><label class="form-label">Fat (g)</label><input class="fd-input" type="number" id="fdQF"/></div>
      </div>
      <button class="fd-btn" onclick="foodSaveQuick()">Add</button>`;
  }
};
function mealTotals(m){return totals(m.items||[]);}
window.foodRenderMeals=function(){
  const q=(document.getElementById('fdMealQ')?.value||'').toLowerCase();
  const list=savedMeals.filter(m=>!q||m.name.toLowerCase().includes(q))
    .sort((a,b)=>(b.favourite?1:0)-(a.favourite?1:0)||a.name.localeCompare(b.name));
  document.getElementById('fdMealList').innerHTML=list.length?list.map(m=>{const t=mealTotals(m);
    return `<div class="fd-item" onclick="foodLogMeal('${m.id}')"><button class="btn-sm" onclick="event.stopPropagation();foodStarMeal('${m.id}')" aria-label="Star" style="font-size:18px;float:right;margin-left:8px;color:${m.favourite?'var(--amber)':'var(--ink3)'}">${m.favourite?'&#9733;':'&#9734;'}</button>
      <div class="n">${esc(m.name)}</div>
      <div class="m">${fmtN(t.kcal)} kcal &middot; P ${fmtN(t.protein)} &middot; C ${fmtN(t.carbs)} &middot; F ${fmtN(t.fat)} g &middot; ${(m.items||[]).length} item${(m.items||[]).length===1?'':'s'}</div>
      <div class="m" style="margin-top:3px">${(m.items||[]).map(i=>esc(i.name)).join(', ')}</div></div>`;}).join('')
    :`<div class="fd-note">${savedMeals.length?'No match.':'No saved meals yet. Log a meal, then tap "Save as meal" under it.'}</div>`;
};
window.foodLogMeal=function(id){
  const m=savedMeals.find(x=>x.id===id);if(!m)return;
  (m.items||[]).forEach(i=>foodLog.push({id:newId('fl'),date:foodDay,at:defaultAt(),meal:mealFor(defaultAt()),foodId:i.foodId||null,name:i.name,
    qtyG:i.qtyG??null,kcal:i.kcal??null,protein:i.protein??null,carbs:i.carbs??null,fat:i.fat??null,
    unitLabel:i.unitLabel||null,unitCount:i.unitCount??null}));
  saveFoodLog();closeSheet();renderToday();toast(m.name+' added');
};
window.foodSaveAsMeal=function(key){
  const items=entriesFor(foodDay).filter(e=>key==='food'?(e.meal||'snacks')!=='snacks':(e.meal||'snacks')===key);
  if(!items.length)return;
  const label=key==='snacks'?'Snacks':'Food';
  openModal('Save as meal',`<div class="form-group"><label class="form-label">Meal name</label>
    <input type="text" id="fdMealName" placeholder="e.g. Salmon and cottage cheese" value="${esc(items.length===1?items[0].name:'')}"/></div>
    <div class="fd-note">${items.length} item${items.length===1?'':'s'} from ${label.toLowerCase()}: ${items.map(i=>esc(i.name)).join(', ')}</div>`,
  function(){
    const name=document.getElementById('fdMealName').value.trim();
    if(!name){toast('Name the meal');return;}
    savedMeals.push({id:newId('meal'),name,source:'app',favourite:false,
      items:items.map(e=>({foodId:e.foodId||null,name:e.name,qtyG:e.qtyG??null,kcal:e.kcal??null,protein:e.protein??null,carbs:e.carbs??null,fat:e.fat??null,unitLabel:e.unitLabel||null,unitCount:e.unitCount??null}))});
    saveMeals();closeModal();toast('Meal saved');
  });
};
window.foodRenderMine=function(){
  const q=(document.getElementById('fdMineQ')?.value||'').toLowerCase();
  const used=lastUsed();
  const list=foods.filter(f=>!q||(f.name+' '+(f.brand||'')).toLowerCase().includes(q))
    .sort((a,b)=>(b.favourite?1:0)-(a.favourite?1:0)||String(used[b.id]||'').localeCompare(String(used[a.id]||''))||a.name.localeCompare(b.name));
  const el=document.getElementById('fdMineList');
  el.innerHTML=list.length?list.map(f=>`<div class="fd-item" onclick="foodPickSaved('${f.id}')"><button class="btn-sm" onclick="event.stopPropagation();foodStarMine('${f.id}')" aria-label="Star" style="font-size:18px;float:right;margin-left:8px;color:${f.favourite?'var(--amber)':'var(--ink3)'}">${f.favourite?'&#9733;':'&#9734;'}</button>
      <div class="n">${esc(f.name)}${f.brand?` <span class="fd-chip">${esc(f.brand)}</span>`:''}</div>
      <div class="m">${foodLine(f)}${lastQty(f.id)!=null?` &middot; last ${fmtN(lastQty(f.id))} g`:''}</div></div>`).join('')
    :`<div class="fd-note">${foods.length?'No match.':'Nothing saved yet. Foods you add from Search or Barcode are kept here, so your usual meals are one tap.'}</div>`;
};
window.foodDoSearch=async function(){
  const q=(document.getElementById('fdSearchQ').value||'').trim();
  const el=document.getElementById('fdSearchList');
  if(q.length<2){toast('Type at least 2 letters');return;}
  el.innerHTML='<div class="fd-note">Searching&hellip;</div>';
  try{
    const r=await syncApi('/api/fitness/food/search?q='+encodeURIComponent(q));
    if(!r){el.innerHTML='<div class="fd-note">Not signed in.</div>';return;}
    const _it=(r.items||[]).map((f,i)=>({f,i,u:foodUnits(f).length?0:1}));
    _it.sort((a,b)=>a.u-b.u||a.i-b.i);                // foods with real portions first, otherwise USDA/OFF order
    window._fdResults=_it.map(x=>x.f);
    el.innerHTML=_fdResults.length?_fdResults.map((f,i)=>`<div class="fd-item" onclick="foodPickResult(${i})">
        <div class="n">${esc(f.name)}${f.brand?` <span class="fd-chip">${esc(f.brand)}</span>`:''}<span class="fd-chip">${f.source==='usda'?'USDA':'OFF'}</span></div>
        <div class="m">${foodLine(f)}</div></div>`).join('')
      :'<div class="fd-note">No results. Try a simpler name, or use Quick add.</div>';
  }catch(e){el.innerHTML='<div class="fd-note">Search failed. Check your connection.</div>';}
};
window.foodPickResult=function(i){const f=_fdResults[i];if(!f)return;
  const key=x=>((x.name||'')+'|'+(x.brand||'')).toLowerCase().trim();
  const mine=foods.find(x=>!x.deleted&&((f.sourceId&&x.sourceId===f.sourceId&&x.source===f.source)||(f.barcode&&x.barcode===f.barcode)||key(x)===key(f)));
  portionView(mine||Object.assign({},f,{id:null}),null);};
window.foodPickSaved=function(id){const f=foods.find(x=>x.id===id);if(f)portionView(f,null);};
window.foodLookupCode=async function(code){
  code=String(code||'').replace(/\D/g,'');
  if(!code){toast('Enter a barcode');return;}
  const local=foods.find(f=>f.barcode===code);
  if(local){portionView(local,null);return;}
  try{
    const r=await syncApi('/api/fitness/food/barcode/'+code);
    if(r&&r.item){portionView(Object.assign({},r.item,{id:null}),null);return;}
    toast('Not in Open Food Facts');
    foodEditFood(null,{barcode:code});
  }catch(e){toast('Lookup failed');}
};
async function startScan(){
  try{
    const det=new BarcodeDetector({formats:['ean_13','ean_8','upc_a','upc_e','code_128']});
    scanStream=await navigator.mediaDevices.getUserMedia({video:{facingMode:'environment'}});
    const v=document.getElementById('fdVideo');if(!v){stopScan();return;}
    v.srcObject=scanStream;await v.play();
    const tick=async()=>{
      if(!scanStream||!document.getElementById('fdVideo'))return;
      try{const codes=await det.detect(v);if(codes.length){const c=codes[0].rawValue;stopScan();window.foodLookupCode(c);return;}}catch(e){}
      requestAnimationFrame(tick);
    };
    tick();
  }catch(e){const m=document.getElementById('fdScanMsg');if(m)m.textContent='Camera not available. Type the number instead.';}
}
function stopScan(){if(scanStream){scanStream.getTracks().forEach(t=>t.stop());scanStream=null;}}

// Portion screen: pick grams (or servings), see the numbers, add. `entry` = existing log row to edit.
// ---------- household units (7 Oct 2026) ----------
// A food carries units [{label, g}] (USDA portions such as "egg" = 50 g, the pack serving, or his own: "glass" = 152 g).
// Entries remember the unit they were logged in so they read "2 x egg (100 g)". Grams stay the source of truth.
function foodUnits(f){
  const u=(f&&Array.isArray(f.units)?f.units:[]).filter(x=>x&&x.label&&+x.g>0);
  if(!u.length&&f&&+f.servingG>0)u.push({label:f.servingLabel||'serving',g:+f.servingG});
  return u;
}
// One line for a food in a list: per its first household unit when it has one, else per 100 g.
function foodLine(f){
  const u=foodUnits(f)[0];
  if(u){const k=u.g/100;return `1 ${esc(u.label)} (${fmtN(u.g)} g): <b>${fmtN((+f.kcal100||0)*k)} kcal</b> &middot; ${f.protein100!=null?r1(f.protein100*k):'—'} g protein`;}
  return `${fmtN(f.kcal100)} kcal &middot; ${r1(f.protein100)??'—'} g protein per 100 g`;
}
function unitText(e){
  if(!e||!e.unitLabel||e.unitCount==null)return e&&e.qtyG!=null?fmtN(e.qtyG)+' g':'';
  const c=+e.unitCount, n=c===0.5?'½':(c%1?r1(c):c);
  return n+' &times; '+esc(e.unitLabel)+(e.qtyG!=null?' ('+fmtN(e.qtyG)+' g)':'');
}
function portionView(food,entry){
  stopScan();
  const sg=+food.servingG||0;
  // New entry: start from the amount he logged LAST time for this food (he usually repeats it).
  const lastQ=!entry&&food.id?(foodLog.filter(e=>e.foodId===food.id&&e.qtyG!=null).sort((a,b)=>tWhen(b)-tWhen(a))[0]||{}).qtyG:null;
  const lastE=!entry&&food.id?foodLog.filter(e=>e.foodId===food.id&&e.qtyG!=null).sort((a,b)=>tWhen(b)-tWhen(a))[0]:null;
  const units=foodUnits(food);
  // Fallback when no entry is left in the log: the amount remembered on the food itself (owner, 13 Oct 2026:
  // he logged sardines at 120 g, deleted the entry, and the next add opened at 100 g again).
  const mem=(()=>{const g=+food.servingG||0;if(!g)return null;const u=units.find(x=>x.label===food.servingLabel);
    return u?{unitLabel:u.label,unitCount:r1(g/u.g),qtyG:g}:{unitLabel:null,unitCount:null,qtyG:g};})();
  const src=entry||lastE||mem;
  let uLab=src&&src.unitLabel&&units.some(u=>u.label===src.unitLabel)?src.unitLabel:(src&&src.qtyG!=null&&!src.unitLabel?'g':(units[0]?units[0].label:'g'));
  let uCnt=src&&src.unitLabel===uLab&&src.unitCount!=null?+src.unitCount:1;
  const grams=entry&&entry.qtyG!=null?entry.qtyG:(uLab!=='g'?units.find(u=>u.label===uLab).g*uCnt:(lastQ!=null?lastQ:(mem?mem.qtyG:(sg||100))));
  window._fdUnits=units;
  const saved=!!(food.id&&foods.find(f=>f.id===food.id));
  const meal=entry?entry.meal:sheetMeal;
  const inner=`<div class="fd-sheet-b">
    <div class="fd-item" style="cursor:default"><div class="n">${esc(food.name)}${food.brand?` <span class="fd-chip">${esc(food.brand)}</span>`:''}${saved?` <button class="btn-sm" style="float:right" onclick="foodEditFood('${food.id}')">Edit / rename</button>`:''}</div>
      <div class="m">Per 100 g: ${fmtN(food.kcal100)} kcal &middot; P ${r1(food.protein100)??'—'} &middot; C ${r1(food.carbs100)??'—'} &middot; F ${r1(food.fat100)??'—'}</div></div>
    <div style="display:grid;grid-template-columns:90px 1fr;gap:8px;margin-bottom:6px">
      <div><label class="form-label">How many</label><input class="fd-input" type="number" step="0.5" inputmode="decimal" id="fdCnt" value="${uLab==='g'?'':uCnt}" oninput="foodUnitCalc()" ${uLab==='g'?'disabled':''}/></div>
      <div><label class="form-label">Unit</label><select class="fd-input" id="fdUnit" onchange="foodUnitCalc(true)">
        ${units.map(u=>`<option value="${esc(u.label)}" ${u.label===uLab?'selected':''}>${esc(u.label)} (${fmtN(u.g)} g)</option>`).join('')}
        <option value="g" ${uLab==='g'?'selected':''}>grams</option></select></div></div>
    <div class="form-group"><label class="form-label">Amount (g)</label><input class="fd-input" type="number" id="fdG" value="${r1(grams)}" oninput="document.getElementById('fdUnit').value='g';document.getElementById('fdCnt').value='';document.getElementById('fdCnt').disabled=true;foodPortionCalc()"/></div>
    <button class="btn-sm" style="margin-bottom:10px" onclick="foodAddUnit()">+ Add my own unit (e.g. glass)</button>
    <div class="form-group"><label class="form-label">Eaten at</label><div style="display:flex;align-items:center;gap:8px">${timePick('fdAtT',entry&&entry.at?tOf(entry.at):(entry?'':defaultHM()),true)}<button type="button" class="btn-sm" onclick="foodTimeNow('fdAtT')">Now</button><span style="font-size:11px;color:var(--ink3)">${entry?'':(defaultHM()===EAT_DEFAULT?'default '+EAT_DEFAULT:'after 16:00: time logged')}</span></div></div>

    <div class="card" id="fdCalc"></div>
    ${saved?'':`<label style="display:flex;gap:8px;align-items:center;font-size:13px;margin:6px 0"><input type="checkbox" id="fdKeep" checked/> Save to My foods</label>`}
    <button class="fd-btn" id="fdAddBtn">${entry?'Save changes':'Add'}</button>
    ${entry?`<button class="fd-btn ghost" onclick="foodDeleteEntry('${entry.id}')">Remove from log</button>`:''}
  </div>`;
  openSheet(entry?'Edit entry':'Amount',inner);
  window._fdFood=food;
  window.foodPortionCalc();
  document.getElementById('fdAddBtn').onclick=function(){
    const g=+document.getElementById('fdG').value;
    if(!(g>0)){toast('Enter an amount');return;}
    let f=food;
    if(!saved&&document.getElementById('fdKeep')?.checked){
      f=Object.assign({},food,{id:newId('food'),favourite:false,units:window._fdUnits||foodUnits(food)});
      foods.push(f);saveFoods();
    }
    const p=portion(f,g);
    const tv=document.getElementById('fdAtT').value, dd=entry?entry.date:foodDay;
    const ul=document.getElementById('fdUnit').value, uc=+document.getElementById('fdCnt').value;
    if(window._fdUnits&&window._fdUnits!==f.units&&f.id){const sf=foods.find(x=>x.id===f.id);if(sf&&JSON.stringify(sf.units||[])!==JSON.stringify(window._fdUnits)){sf.units=window._fdUnits;saveFoods();}}
    const _at=tv?atTime(dd,tv):null;
    const row={date:dd,at:_at,meal:mealFor(_at),foodId:f.id||null,
      name:f.name+(f.brand?' ('+f.brand+')':''),qtyG:r1(g),kcal:p.kcal,protein:p.protein,carbs:p.carbs,fat:p.fat,
      unitLabel:ul!=='g'&&uc>0?ul:null,unitCount:ul!=='g'&&uc>0?uc:null};
    if(entry)Object.assign(entry,row);else foodLog.push(Object.assign({id:newId('fl')},row));
    const mf=f.id&&foods.find(x=>x.id===f.id);
    if(mf&&(+mf.servingG!==r1(g)||(mf.servingLabel||null)!==row.unitLabel)){mf.servingG=r1(g);mf.servingLabel=row.unitLabel;saveFoods();}
    saveFoodLog();closeSheet();renderToday();toast(entry?'Updated':'Added');
  };
}
window.foodUnitCalc=function(unitChanged){
  const ul=document.getElementById('fdUnit').value, c=document.getElementById('fdCnt');
  if(ul==='g'){c.value='';c.disabled=true;foodPortionCalc();return;}
  c.disabled=false;if(unitChanged&&!(+c.value>0))c.value=1;
  const u=(window._fdUnits||[]).find(x=>x.label===ul);
  if(u&&+c.value>0)document.getElementById('fdG').value=r1(u.g*+c.value);
  foodPortionCalc();
};
window.foodAddUnit=function(){
  const label=(prompt('Unit name, e.g. glass, half glass, slice')||'').trim();if(!label)return;
  const g=+prompt('How many grams (or ml) is one '+label+'?');if(!(g>0)){toast('Enter the grams');return;}
  const units=(window._fdUnits||[]).filter(u=>u.label.toLowerCase()!==label.toLowerCase());
  units.unshift({label:label.slice(0,40),g:r1(g)});window._fdUnits=units;
  const f=window._fdFood;if(f){f.units=units;const sf=f.id&&foods.find(x=>x.id===f.id);if(sf){sf.units=units;saveFoods();}}
  const sel=document.getElementById('fdUnit');
  sel.innerHTML=units.map(u=>`<option value="${esc(u.label)}">${esc(u.label)} (${fmtN(u.g)} g)</option>`).join('')+'<option value="g">grams</option>';
  sel.value=units[0].label;document.getElementById('fdCnt').value=1;foodUnitCalc();toast('Saved: 1 '+label+' = '+r1(g)+' g');
};
window.foodPortionCalc=function(){
  const f=window._fdFood,g=+document.getElementById('fdG').value||0,p=portion(f,g);
  document.getElementById('fdCalc').innerHTML=`<div class="fd-row" style="margin-top:0">
    <div class="fd-cell"><div class="v">${fmtN(p.kcal)}</div><div class="l">kcal</div></div>
    <div class="fd-cell"><div class="v">${r1(p.protein)}</div><div class="l">Protein g</div></div>
    <div class="fd-cell"><div class="v">${r1(p.carbs)}</div><div class="l">Carbs g</div></div></div>`;
};
window.foodSaveQuick=function(){
  const name=(document.getElementById('fdQName').value||'').trim()||'Quick add';
  const k=+document.getElementById('fdQK').value;
  if(!(k>0)){toast('Enter calories');return;}
  const num=id=>{const v=document.getElementById(id).value;return v===''?null:r1(+v);};
  foodLog.push({id:newId('fl'),date:foodDay,at:defaultAt(),meal:mealFor(defaultAt()),foodId:null,name,qtyG:null,kcal:r0(k),
    protein:num('fdQP'),carbs:num('fdQC'),fat:num('fdQF')});
  saveFoodLog();closeSheet();renderToday();toast('Added');
};
window.foodEditEntry=function(id){
  const e=foodLog.find(x=>x.id===id);if(!e)return;
  const f=e.foodId&&foods.find(x=>x.id===e.foodId);
  if(f&&e.qtyG!=null){portionView(f,e);return;}
  // Quick-add rows (no food behind them): edit the numbers directly
  openModal('Edit entry',`
    <div class="form-group"><label class="form-label">Name</label><input type="text" id="fdEN" value="${esc(e.name)}"/></div>
    <div class="two-col"><div class="form-group"><label class="form-label">Calories</label><input type="number" id="fdEK" value="${e.kcal??''}"/></div>
    <div class="form-group"><label class="form-label">Protein (g)</label><input type="number" id="fdEP" value="${e.protein??''}"/></div></div>
    <div class="form-group"><label class="form-label">Eaten at</label>${timePick('fdET',e.at?tOf(e.at):'',true)}</div>
    <button class="fd-btn ghost" onclick="closeModal();foodDeleteEntry('${e.id}')">Remove from log</button>`,
  function(){
    e.name=document.getElementById('fdEN').value.trim()||e.name;
    const k=document.getElementById('fdEK').value,p=document.getElementById('fdEP').value;
    e.kcal=k===''?null:r0(+k);e.protein=p===''?null:r1(+p);
    const tv=document.getElementById('fdET').value;e.at=tv?atTime(e.date,tv):null;e.meal=mealFor(e.at);
    saveFoodLog();closeModal();renderToday();
  });
};
window.foodDeleteEntry=function(id){
  const i=foodLog.findIndex(x=>x.id===id);if(i<0)return;
  markDeleted('foodLog',foodLog[i].id);foodLog.splice(i,1);saveFoodLog();closeSheet();renderToday();toast('Removed');
};

// ---------- History ----------
function renderHistory(){
  const el=document.getElementById('page-food-history');
  const today=localDay(new Date());
  const days=[];for(let i=0;i<30;i++)days.push(shiftDay(today,-i));
  const rows=days.map(d=>{const t=totals(entriesFor(d)),h=healthDay(d);
    return {d,logged:entriesFor(d).length>0,kcal:t.kcal,protein:t.protein,burned:burnedFor(d),steps:h?h.steps:null};});
  const avg=(arr,k)=>{const v=arr.filter(r=>r[k]!=null&&(k==='burned'||k==='steps'||r.logged)).map(r=>r[k]);return v.length?v.reduce((a,b)=>a+b,0)/v.length:null;};
  const wk1=rows.slice(1,8), wk2=rows.slice(8,15);   // the last 7 COMPLETE days, and the 7 before
  const weights=(healthData.weights||[]).slice().sort((a,b)=>tAt(a)-tAt(b));
  const lw=weights.length?weights[weights.length-1]:null;
  el.innerHTML=`
    <div class="section-label">Last 7 complete days</div>
    <div class="card"><div class="fd-row" style="margin-top:0">
      <div class="fd-cell"><div class="v">${fmtN(avg(wk1,'kcal'))}</div><div class="l">Avg eaten</div></div>
      <div class="fd-cell"><div class="v">${fmtN(avg(wk1,'burned'))}</div><div class="l">Avg burned</div></div>
      <div class="fd-cell"><div class="v">${fmtN(avg(wk1,'protein'))}</div><div class="l">Avg protein</div></div>
    </div>
    <div style="font-size:11px;color:var(--ink3);margin-top:8px">Week before: eaten ${fmtN(avg(wk2,'kcal'))} &middot; burned ${fmtN(avg(wk2,'burned'))} &middot; steps ${fmtN(avg(wk1,'steps'))} avg this week${lw?` &middot; last weigh-in ${r1(lw.kg)} kg (${fmtDate(lw.date)})`:''}</div></div>
    <div class="chart-section"><div class="chart-title" style="margin-bottom:8px">Eaten vs burned, 30 days</div>
      <div style="position:relative;width:100%;height:210px"><canvas id="fdHistChart" role="img" aria-label="Calories eaten versus burned over 30 days"></canvas></div></div>
    <div class="card" style="padding:8px 12px">
      <div class="fd-hrow h"><div>Day</div><div>Eaten</div><div>Protein</div><div>Burned</div><div>Steps</div></div>
      ${rows.map(r=>`<div class="fd-hrow"><div>${dayLabel(r.d).replace('Yesterday','Yest.')}${isFree(r.d)?FREE_TAG:''}</div><div>${r.logged?ragSpan(fmtN(r.kcal),ragKcalDay(r.kcal,+foodTargets.kcal||2100)):'—'}</div><div>${r.logged?ragSpan(fmtN(r.protein),ragProteinDay(r.protein,+foodTargets.protein||160)):'—'}</div><div>${fmtN(r.burned)}</div><div>${r.steps!=null?ragSpan(fmtN(r.steps),kpiUp(r.steps,KPI.steps[0],KPI.steps[1],r.d===localDay(new Date())?kpiPace(r.d):1)):'—'}</div></div>`).join('')}
    </div>`;
  const chartRows=rows.slice().reverse();
  const cs=getComputedStyle(document.documentElement);
  const teal=cs.getPropertyValue('--teal').trim()||'#1D9E75', amber=cs.getPropertyValue('--amber').trim()||'#BA7517';
  const txc=cs.getPropertyValue('--ink3').trim()||'#888', gc=cs.getPropertyValue('--border').trim()||'rgba(0,0,0,0.1)';
  if(histChart)histChart.destroy();
  histChart=new Chart(document.getElementById('fdHistChart'),{type:'bar',data:{labels:chartRows.map(r=>fmtDate(r.d)),datasets:[
    {type:'bar',label:'Eaten',data:chartRows.map(r=>r.logged?r.kcal:null),backgroundColor:teal+'99',borderRadius:3},
    {type:'line',label:'Burned',data:chartRows.map(r=>r.burned),borderColor:amber,backgroundColor:amber,borderWidth:2,pointRadius:2,tension:0.3,spanGaps:true},
    {type:'line',label:'Target',data:chartRows.map(()=>foodTargets.kcal||null),borderColor:txc,borderDash:[4,4],borderWidth:1,pointRadius:0}
  ]},options:{responsive:true,maintainAspectRatio:false,plugins:{legend:{labels:{color:txc,boxWidth:10,font:{size:11}}}},
    scales:{x:{ticks:{color:txc,font:{size:9},maxRotation:60},grid:{display:false}},y:{ticks:{color:txc,font:{size:10}},grid:{color:gc}}}}});
}

// ---------- 5-week weight projection (7,700 kcal per kg of body fat) ----------
const KCAL_PER_KG=7700, PROJ_DAYS=35;
function baseWeight(){
  const all=(typeof weighIns==='function')?weighIns():[], t=localDay(new Date());
  const v=all.filter(w=>w.date>shiftDay(t,-7)).map(w=>w.kg);
  if(v.length)return v.reduce((a,b)=>a+b,0)/v.length;
  return all.length?all[all.length-1].kg:null;
}
// A WHOLE day's burn: full BMR (not pro rata) + movement and workouts recorded so far.
function fullDayBurn(day){
  const p=burnedParts(day), bmr=+foodTargets.bmr||1873;
  return p?bmr+p.move+p.work:null;
}
// Week so far, eaten minus burned (owner, 4 Nov 2026), in the slot the glucose reading used. The week runs SUNDAY to
// Saturday, matching his Sunday-morning weigh-ins. Every day, today included, uses the full day's burn (owner, 6 Dec
// 2026: full BMR from midnight, so today shows where the day lands). Green at or past
// WEEK_DEFICIT_GREEN (500, owner 4 Nov 2026) per day, today counted whole; amber in deficit but
// short; red in surplus. Viewing a past day shows that week up to and including that day.
const WEEK_DEFICIT_GREEN=500;
function weekBalance(day){
  const today=localDay(new Date());
  if(day>today)return null;
  const from=shiftDay(day,-new Date(day+'T12:00:00').getDay());   // Sunday on or before the day
  let bal=0,need=0,n=0;
  for(let d=from;d<=day;d=shiftDay(d,1)){
    const e=entriesFor(d), b=fullDayBurn(d);
    if(!e.length||b==null)continue;
    bal+=totals(e).kcal-b;n++;
    need+=WEEK_DEFICIT_GREEN;
  }
  if(!n)return null;
  bal=Math.round(bal);
  return {bal,n,label:'Week kcal',col:bal<=-need?'var(--teal)':bal<0?'var(--amber)':'var(--red)'};
}
function projLine(label,kcalDiffPerDay){
  const b=baseWeight();if(b==null)return '';
  const end=b+kcalDiffPerDay*PROJ_DAYS/KCAL_PER_KG, d=end-b;
  return `<div style="margin-top:10px;padding-top:10px;border-top:0.5px solid var(--border);font-size:13px">${label}
    <b style="color:${ragProj(d)}">${r1(end)} kg</b> <span style="color:${ragProj(d)};font-weight:800">(${d>0?'+':''}${r1(d)} kg)</span></div>`;
}
function projectToday(){
  const t=totals(entriesFor(foodDay));
  if(!t.kcal||foodDay>localDay(new Date()))return '';
  const burn=fullDayBurn(foodDay)??(+foodTargets.bmr||1873);
  return projLine(`If every day were like ${foodDay===localDay(new Date())?'today':'this day'}, in 5 weeks you'd weigh`,t.kcal-burn);
}
function projectWeek(){
  const t=localDay(new Date()), diffs=[];
  for(let i=1;i<=7;i++){const d=shiftDay(t,-i), e=entriesFor(d), b=fullDayBurn(d);if(e.length&&b!=null)diffs.push(totals(e).kcal-b);}
  if(diffs.length<3)return `<div class="fd-note" style="margin:8px 0 0">The 5-week projection appears once 3 of the last 7 days have food and watch data.</div>`;
  return projLine(`At your last ${diffs.length} days' average, in 5 weeks:`,diffs.reduce((a,b)=>a+b,0)/diffs.length);
}

// ---------- Weight (morning weigh-ins) ----------
// Uses the app's existing bodyweight log, the same one that scores pull-ups and dips by the weight
// on each session date, so every weigh-in also keeps those PRs honest. One entry per day.
let wtChart=null, wtRange=90;
function weighIns(){
  const m={};
  (healthData.weights||[]).forEach(w=>{if(w.kg)m[w.date]={date:w.date,kg:r1(w.kg),src:'watch'};});   // Withings etc via Health Connect
  bodyweightLog.forEach(b=>{m[b.date]={date:b.date,kg:+b.kg,id:b.id,src:'log'};});                   // your own entries win
  return Object.values(m).sort((a,b)=>a.date<b.date?-1:1);
}
function avgBetween(list,from,to){const v=list.filter(w=>w.date>=from&&w.date<=to).map(w=>w.kg);return v.length?v.reduce((a,b)=>a+b,0)/v.length:null;}
window.foodLogWeight=function(day,inputId){
  const kg=+document.getElementById(inputId).value;
  if(!(kg>30&&kg<250)){toast('Enter your weight in kg');return;}
  const d=day||localDay(new Date());
  const i=bodyweightLog.findIndex(b=>b.date===d);
  const row={id:'bw_'+d,date:d,kg:Math.round(kg*10)/10,notes:null};
  if(i>=0)bodyweightLog[i]=row;else bodyweightLog.push(row);
  saveBodyweight();
  if(typeof renderBodyweightCard==='function')renderBodyweightCard();
  toast('Weight saved');
  if(currentSubpage.food==='weight')renderWeight();else renderToday();
  try{renderMission();}catch(e){}            // the strip's NOW + checkpoints move with every weigh-in (12 Oct 2026: it didn't)
};
// Tap a weigh-in to correct it (owner, 17 Oct 2026: the date box would not let him fix the day before).
window.foodEditWeight=function(d,kg){
  const v=prompt('Weight for '+fmtDate(d)+' (kg)',kg);if(v==null)return;
  const n=+String(v).replace(',','.');if(!(n>30&&n<250)){toast('Enter your weight in kg');return;}
  const i=bodyweightLog.findIndex(b=>b.date===d), row={id:'bw_'+d,date:d,kg:Math.round(n*10)/10,notes:null};
  if(i>=0)bodyweightLog[i]=row;else bodyweightLog.push(row);
  saveBodyweight();renderWeight();try{renderMission();}catch(e){}toast(fmtDate(d)+' updated to '+row.kg+' kg');
};
window.foodDelWeight=function(d){
  const i=bodyweightLog.findIndex(b=>b.date===d);if(i<0)return;
  if(!confirm('Delete the weigh-in for '+fmtDate(d)+'?'))return;
  bodyweightLog.splice(i,1);saveBodyweight();renderWeight();try{renderMission();}catch(e){}
};
window.foodWtRange=function(n){wtRange=n;renderWeight();};
// Goal weigh-ins (owner, 10 Dec 2026): saved straight to Cortex, a star on the chart, never in an average.
async function saveMilestone(body){
  const list=await syncApi('/api/fitness/milestones',{method:'POST',body:JSON.stringify(body)});
  healthData.milestones=list||[];try{saveHealth();}catch(e){}renderWeight();
}
window.foodAddMilestone=function(){
  const t=localDay(new Date());
  openModal('Goal weigh-in',`
    <div class="form-group"><label class="form-label">Weight (kg)</label><input type="number" step="0.1" inputmode="decimal" id="msWkg"/></div>
    <div class="form-group"><label class="form-label">Date</label><input type="date" id="msWd" value="${t}" max="${t}"/></div>
    <div class="form-group"><label class="form-label">What it was</label><input type="text" id="msWl" placeholder="e.g. 79 kg, first time in 20 years"/></div>
    <div class="form-group"><label class="form-label">Notes</label><input type="text" id="msWn" placeholder="e.g. after sauna and workout"/></div>
    <div class="fd-note">Marked with a star on the weight chart. It is not a weigh-in: it never touches your 7-day average or the mission pace.</div>`,
  async function(){
    const kg=+String(document.getElementById('msWkg').value).replace(',','.');
    if(!(kg>30&&kg<250)){toast('Enter the weight in kg');return;}
    try{await saveMilestone({date:document.getElementById('msWd').value||t,kg:Math.round(kg*10)/10,
      label:document.getElementById('msWl').value,notes:document.getElementById('msWn').value});closeModal();toast('Goal weigh-in marked');}
    catch(e){toast('Could not save: check your connection');}
  });
};
window.foodDelMilestone=async function(id){
  const x=weightMilestones().find(m=>m.id===id);if(!x||!confirm('Remove the goal weigh-in of '+x.kg+' kg on '+fmtDate(x.date)+'?'))return;
  try{await saveMilestone({id:x.id,date:x.date,kg:x.kg,label:x.label,notes:x.notes,deleted:true});toast('Removed');}catch(e){toast('Could not remove: check your connection');}
};
// ---------- reminders: tab badges + Fitness-branded push (owner, 10 Oct 2026) ----------
// Today badge = weigh-in + creatine still to do today; Weight badge = waist + progress photo when a week has passed.
// Pushes come from cortex/fitness_remind.py at 05:30 (and 19:00 for creatine) to THIS app's subscription only.
const PHOTO_LAST_KEY='fitness_photo_last', PUSH_KEY='fitness_push_ok';
function photoLast(){try{return localStorage.getItem(PHOTO_LAST_KEY)||'';}catch(e){return '';}}
function setPhotoLast(d){try{if(d&&d>photoLast())localStorage.setItem(PHOTO_LAST_KEY,d);}catch(e){}}
window.fitnessBadges=function(){
  const t=localDay(new Date()), week=shiftDay(t,-6);
  const today=(bodyweightLog.some(b=>b.date===t)?0:1)+(creatineOn(t).length?0:1);
  const lastW=waists().map(x=>localDay(new Date(x.at))).pop()||'';
  const weight=(lastW>=week?0:1)+(photoLast()>=week?0:1);
  return {today,weight};
};
function refreshBadges(){try{if(typeof currentSection!=='undefined'&&currentSection==='food'&&typeof renderSubnav==='function')renderSubnav('food');}catch(e){}}
async function photoLastFetch(){try{const l=await syncApi('/api/fitness/photos');if(l&&l.length)setPhotoLast(l[l.length-1].date);refreshBadges();}catch(e){}}
function b64ToU8(b){const p='='.repeat((4-b.length%4)%4),r=atob((b+p).replace(/-/g,'+').replace(/_/g,'/'));return Uint8Array.from([...r].map(c=>c.charCodeAt(0)));}
async function pushSubscribe(){
  if(!('serviceWorker' in navigator)||!('PushManager' in window))return false;
  const reg=await navigator.serviceWorker.ready;
  let sub=await reg.pushManager.getSubscription();
  if(!sub){const k=await syncApi('/api/push/vapid');if(!k||!k.public_key)return false;
    sub=await reg.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:b64ToU8(k.public_key)});}
  const r=await fetch(API_BASE+'/api/fitness/push/subscribe',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+syncToken()},body:JSON.stringify({subscription:sub.toJSON()})});
  if(r.ok){try{localStorage.setItem(PUSH_KEY,localDay(new Date()));}catch(e){}}
  return r.ok;
}
window.foodRemindersOn=async function(){
  try{
    const perm=await Notification.requestPermission();
    if(perm!=='granted'){toast('Notifications are blocked: allow them for this app in Android settings');return;}
    toast((await pushSubscribe())?'Reminders on: 05:30 each morning':'Could not turn reminders on');renderToday();
  }catch(e){toast('Could not turn reminders on');}
};
window.foodRemindersHide=function(){try{localStorage.setItem('fitness_push_hide','1');}catch(e){}renderToday();};
function remindersCard(){
  if(!('Notification' in window)||!('PushManager' in window))return '';
  if(Notification.permission==='granted')return '';
  try{if(localStorage.getItem('fitness_push_hide'))return '';}catch(e){}
  return `<div class="card" style="padding:12px 16px;display:flex;gap:10px;align-items:center">
    <div style="flex:1"><div class="fd-sub">Morning reminders</div><div class="fd-note" style="margin:2px 0 0">05:30 nudge for weigh-in and creatine; Sundays add waist, photo and grip test. Creatine again at 19:00 if missed.</div></div>
    <button class="fd-btn" style="width:auto;margin:0;padding:10px 14px" onclick="foodRemindersOn()">Turn on</button>
    <button class="btn-sm" onclick="foodRemindersHide()" aria-label="Hide">&times;</button></div>`;
}
// No opt-in card (owner, 11 Oct 2026: "should just be enabled"). Browsers only allow the permission prompt from a
// user gesture, so the first tap anywhere in the app asks once; Android shows its own Allow / Don't allow prompt.
document.addEventListener('click',function askOnce(){
  try{
    if(!('Notification' in window)||!('PushManager' in window))return;
    if(Notification.permission==='default')Notification.requestPermission().then(p=>{if(p==='granted')pushSubscribe();});
    else if(Notification.permission==='granted'&&localStorage.getItem(PUSH_KEY)!==localDay(new Date()))pushSubscribe();
  }catch(e){}
  document.removeEventListener('click',askOnce,true);
},true);
// keep the subscription registered (once a day) when permission is already granted
setTimeout(()=>{try{if('Notification' in window&&Notification.permission==='granted'&&localStorage.getItem(PUSH_KEY)!==localDay(new Date()))pushSubscribe();}catch(e){}},4000);
setTimeout(photoLastFetch,3000);

// ---------- progress photos (weekly, Sundays with the waist; owner 10 Oct 2026) ----------
// Private: stored on the Cortex box, fetched with the device token and shown as blob URLs. Never in the sync document.
const _photoBlobs={};
async function photoBlob(id){
  if(_photoBlobs[id])return _photoBlobs[id];
  const r=await fetch(API_BASE+'/api/fitness/photos/'+encodeURIComponent(id),{headers:{'Authorization':'Bearer '+syncToken()}});
  if(!r.ok)throw new Error('HTTP '+r.status);
  return (_photoBlobs[id]=URL.createObjectURL(await r.blob()));
}
async function photoCard(){
  const el=document.getElementById('fdPhotoCard');if(!el)return;
  let list=[];try{list=await syncApi('/api/fitness/photos')||[];}catch(e){el.innerHTML='<div class="fd-sub">Progress photos</div><div class="fd-note" style="margin:4px 0 0">Could not reach Cortex.</div>';return;}
  const today=localDay(new Date()), last=list[list.length-1], due=!last||last.date<=shiftDay(today,-7);
  if(last){setPhotoLast(last.date);refreshBadges();}
  _phList=list.slice().sort((a,b)=>a.date<b.date?-1:a.date>b.date?1:0);
  el.innerHTML=`<div style="display:flex;justify-content:space-between;align-items:baseline"><div class="fd-sub">Progress photos &middot; weekly</div>
      ${last?`<div style="font-size:11px;color:${due?'var(--amber)':'var(--ink3)'};font-weight:700">${due?'Due':'Next '+fmtDate(shiftDay(last.date,7))}</div>`:''}</div>
    <div style="display:flex;gap:8px;margin-top:10px;align-items:center">
      <input type="date" id="fdPhotoDay" value="${today}" max="${today}" class="fd-input" style="width:auto;font-size:14px"/>
      <label class="fd-btn" style="width:auto;margin:0;padding:12px 16px;display:inline-block;text-align:center;cursor:pointer">+ Add photo<input type="file" accept="image/*" multiple style="display:none" onchange="foodPhotoUpload(this)"/></label></div>
    <div class="fd-note" style="margin:6px 0 0">Same place, light and pose each week. Private: stored only on your Cortex server.</div>
    ${_phList.length?`<div id="fdPhStrip" style="display:flex;gap:8px;overflow-x:auto;scroll-snap-type:x mandatory;-webkit-overflow-scrolling:touch;margin-top:12px;padding-bottom:4px">${_phList.map(p=>`<div style="flex:0 0 42%;scroll-snap-align:start">
        <img data-ph="${p.id}" onclick="foodPhotoView('${p.id}','${p.date}')" alt="Progress photo ${fmtDate(p.date)}" style="width:100%;aspect-ratio:3/4;object-fit:cover;border-radius:8px;background:var(--border);cursor:pointer;display:block"/>
        <div style="font-size:11px;font-weight:800;color:var(--ink3);margin-top:4px">${fmtDate(p.date)}</div></div>`).join('')}</div>`
      :'<div class="fd-note" style="margin:10px 0 0">No photos yet.</div>'}`;
  // One row you swipe through (owner, 2 Nov 2026): oldest on the left, opened at the newest end.
  const strip=document.getElementById('fdPhStrip');if(strip)strip.scrollLeft=strip.scrollWidth;
  el.querySelectorAll('img[data-ph]').forEach(async img=>{try{img.src=await photoBlob(img.dataset.ph);}catch(e){}});
}
window.foodPhotoUpload=async function(inp){
  const files=[...(inp.files||[])];if(!files.length)return;
  const day=document.getElementById('fdPhotoDay').value||localDay(new Date());
  toast('Uploading '+files.length+' photo'+(files.length>1?'s':'')+'…');
  let ok=0;
  for(const f of files){
    try{
      const img=await shrinkImage(f,1600);
      const r=await fetch(API_BASE+'/api/fitness/photos',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+syncToken()},body:JSON.stringify({image:img,date:day})});
      if(r.ok)ok++;
    }catch(e){}
  }
  toast(ok===files.length?'Saved':'Saved '+ok+' of '+files.length);photoCard();
};
// Viewer flicks through every photo in date order (owner, 27 Oct 2026): arrows, swipe or keyboard;
// left = older, right = newer. Tapping the dark background closes it.
let _phList=[];
function phClose(){const o=document.getElementById('phOverlay');if(o)o.remove();document.removeEventListener('keydown',phKey);}
function phKey(e){if(e.key==='ArrowLeft')phStep(-1);else if(e.key==='ArrowRight')phStep(1);else if(e.key==='Escape')phClose();}
function phStep(d){const o=document.getElementById('phOverlay');if(!o)return;const i=+o.dataset.i+d;if(i>=0&&i<_phList.length)phShow(i);}
async function phShow(i){
  const o=document.getElementById('phOverlay'), p=_phList[i];if(!o||!p)return;
  o.dataset.i=i;
  const n=_phList.length, arrow=(dir,on)=>`<button aria-label="${dir<0?'Older':'Newer'} photo" onclick="event.stopPropagation();phStep(${dir})" ${on?'':'disabled'}
    style="position:absolute;top:50%;${dir<0?'left':'right'}:8px;transform:translateY(-50%);width:44px;height:44px;border-radius:50%;border:0;background:rgba(255,255,255,${on?0.18:0.05});color:#fff;font-size:22px;cursor:${on?'pointer':'default'}">${dir<0?'&#8249;':'&#8250;'}</button>`;
  o.innerHTML=`<div style="position:relative;width:100%;display:flex;justify-content:center">
      <img id="phImg" alt="Progress photo ${fmtDate(p.date)}" style="max-width:100%;max-height:78vh;border-radius:10px;object-fit:contain;background:#111;min-height:200px"/>
      ${arrow(-1,i>0)}${arrow(1,i<n-1)}</div>
    <div style="display:flex;gap:10px;margin-top:14px;align-items:center"><span style="color:#fff;font-weight:700">${fmtDate(p.date)}</span>
      <span style="color:#aaa;font-size:12px">${i+1} of ${n}</span>
      <button class="btn-sm" onclick="event.stopPropagation();foodPhotoDelete('${p.id}')">Delete</button>
      <button class="btn-sm" onclick="event.stopPropagation();phClose()">Close</button></div>`;
  const img=o.querySelector('#phImg');img.onclick=e=>e.stopPropagation();
  try{const src=await photoBlob(p.id);if(+o.dataset.i===i)img.src=src;}catch(e){toast('Could not load the photo');}
  [i-1,i+1].forEach(j=>{if(_phList[j])photoBlob(_phList[j].id).catch(()=>{});});
}
window.phStep=phStep;window.phClose=phClose;
window.foodPhotoView=function(id){
  let i=_phList.findIndex(p=>p.id===id);if(i<0)return;
  phClose();
  const ov=document.createElement('div');ov.id='phOverlay';
  ov.style.cssText='position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,0.92);display:flex;flex-direction:column;align-items:center;justify-content:center;padding:16px;box-sizing:border-box';
  ov.onclick=e=>{if(e.target===ov)phClose();};
  let x0=null,y0=null;
  ov.addEventListener('touchstart',e=>{const t=e.touches[0];x0=t.clientX;y0=t.clientY;},{passive:true});
  ov.addEventListener('touchend',e=>{if(x0==null)return;const t=e.changedTouches[0],dx=t.clientX-x0,dy=t.clientY-y0;x0=null;
    if(Math.abs(dx)>50&&Math.abs(dx)>Math.abs(dy))phStep(dx<0?1:-1);});
  document.addEventListener('keydown',phKey);
  document.body.appendChild(ov);phShow(i);
};
window.foodPhotoDelete=async function(id){
  if(!confirm('Remove this photo?'))return;
  try{await fetch(API_BASE+'/api/fitness/photos/'+encodeURIComponent(id),{method:'DELETE',headers:{'Authorization':'Bearer '+syncToken()}});}catch(e){}
  phClose();delete _photoBlobs[id];photoCard();toast('Removed');
};

// ---------- waist (weekly, at the navel; owner 8 Oct 2026) ----------
// Stored as a reading of kind 'waist' (value in cm, at 08:00 on the day), so it syncs with the other readings.
function waists(){return readings.filter(x=>x.kind==='waist').sort((a,b)=>tAt(a)-tAt(b));}
function waistCard(){
  const L=waists(), today=localDay(new Date()), last=L[L.length-1], first=L[0];
  const lastDay=last?localDay(new Date(last.at)):null, due=!last||lastDay<=shiftDay(today,-7);
  const d=(a,b)=>{const v=r1(a-b);return `<span style="color:${ragWaist(v)};font-weight:800">${v>0?'+':''}${v} cm</span>`;};
  return `<div class="card">
    <div style="display:flex;justify-content:space-between;align-items:baseline"><div class="fd-sub">Waist at the navel &middot; weekly</div>
      ${last?`<div style="font-size:11px;color:${due?'var(--amber)':'var(--ink3)'};font-weight:700">${due?'Due':'Next '+fmtDate(shiftDay(lastDay,7))}</div>`:''}</div>
    ${last?`<div style="display:flex;align-items:baseline;gap:12px;margin-top:4px"><div class="fd-big" style="font-size:28px">${r1(last.value)} <span style="font-size:13px;font-weight:700;color:var(--ink3)">cm</span></div>
      <div style="font-size:12px;color:var(--ink3)">${L.length>1?d(last.value,L[L.length-2].value)+' vs last &middot; '+d(last.value,first.value)+' since '+fmtDate(localDay(new Date(first.at))):fmtDate(lastDay)}</div></div>`:''}
    <div style="display:flex;gap:8px;margin-top:10px">
      <input class="fd-input" type="number" step="0.1" inputmode="decimal" id="fdWaistIn" placeholder="${last?r1(last.value):'cm'}"/>
      <input type="date" id="fdWaistDay" value="${today}" max="${today}" class="fd-input" style="width:auto;font-size:14px"/>
      <button class="fd-btn" style="width:auto;margin:0;padding:0 16px" onclick="foodSaveWaist()">Save</button></div>
    <div class="fd-note" style="margin:6px 0 0">Same conditions each week: morning, after the toilet, tape level at the navel, relaxed breath out.</div>
    ${L.length>1?`<div style="margin-top:8px">${L.slice().reverse().slice(0,7).map(x=>`<div class="fd-entry" style="cursor:default;padding:5px 0"><div><div class="n" style="font-size:13px">${r1(x.value)} cm</div><div class="q">${fmtDate(localDay(new Date(x.at)))}</div></div><button class="hist-del" onclick="foodDelWaist('${x.id}')">&times;</button></div>`).join('')}</div>`:''}
  </div>`;
}
window.foodSaveWaist=function(){
  const v=+document.getElementById('fdWaistIn').value, day=document.getElementById('fdWaistDay').value;
  if(!(v>40&&v<200)){toast('Enter your waist in cm');return;}
  const at=atTime(day,'08:00');
  const same=readings.find(x=>x.kind==='waist'&&localDay(new Date(x.at))===day);
  if(same){same.value=r1(v);same.at=at;}else readings.push({id:newId('rd'),at,kind:'waist',value:r1(v),context:'navel',notes:null});
  saveReadings();renderWeight();toast('Waist saved');
};
window.foodDelWaist=function(id){if(!confirm('Delete this waist measurement?'))return;const i=readings.findIndex(x=>x.id===id);if(i<0)return;markDeleted('readings',id);readings.splice(i,1);saveReadings();renderWeight();};
function renderWeight(){
  const el=document.getElementById('page-food-weight');
  const today=localDay(new Date());
  const all=weighIns();
  const last=all.length?all[all.length-1]:null;
  const todays=all.find(w=>w.date===today);
  const a7=avgBetween(all,shiftDay(today,-6),today), p7=avgBetween(all,shiftDay(today,-13),shiftDay(today,-7));
  const a30=avgBetween(all,shiftDay(today,-36),shiftDay(today,-30));
  const diff=(x,y)=>x!=null&&y!=null?r1(x-y):null;
  const chip=v=>v==null?'—':`<span style="color:${ragWeekChange(v)};font-weight:800">${v>0?'+':''}${v} kg</span>`;
  // The day being entered survives the page redrawing (owner, 17 Oct 2026: a refresh snapped the date back to today).
  const pick=window._wtPick&&window._wtPick<=today?window._wtPick:today, picked=all.find(w=>w.date===pick);
  const draft=window._wtDraft&&window._wtDraft.day===pick?window._wtDraft.kg:(picked?picked.kg:'');
  // Order (owner, 2 Nov 2026): today's weigh-in, chart, last 7 weigh-ins, averages, photo strip, waist.
  el.innerHTML=`
    <div class="card">
      <div class="fd-sub">${pick===today?(todays?'Today':'Morning weigh-in'):'Weigh-in for '+fmtDate(pick)}</div>
      ${picked?`<div class="fd-big">${picked.kg} <span style="font-size:14px;font-weight:700;color:var(--ink3)">kg</span></div>`:''}
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:10px">
        <div><label class="form-label">Date</label><input type="date" id="fdWtDay" value="${pick}" max="${today}" class="fd-input" style="font-size:15px" onchange="window._wtPick=this.value||null;window._wtDraft=null;renderWeight()"/></div>
        <div><label class="form-label">Weight (kg)</label><input class="fd-input" type="number" step="0.1" inputmode="decimal" id="fdWtIn" placeholder="${last?last.kg:'kg'}" value="${draft}" oninput="window._wtDraft={day:'${pick}',kg:this.value}"/></div>
      </div>
      <button class="fd-btn" style="margin-top:8px" onclick="foodLogWeight(document.getElementById('fdWtDay').value,'fdWtIn');window._wtPick=null;window._wtDraft=null">${picked?'Update':'Save'}${pick===today?'':' '+fmtDate(pick)}</button>
    </div>
    <div class="chart-section">
      <div class="chart-toggle" style="margin-bottom:8px">${[[30,'30d'],[90,'90d'],[365,'1y'],[1826,'5y'],[99999,'All']].map(([n,l])=>`<button class="${wtRange===n?'active':''}" onclick="foodWtRange(${n})">${l}</button>`).join('')}</div>
      <div style="position:relative;width:100%;height:210px"><canvas id="fdWtChart" role="img" aria-label="Weight trend"></canvas></div>
    </div>
    <div class="card" style="padding:8px 12px">
      ${all.slice().reverse().slice(0,7).map(w=>`<div class="fd-entry" style="cursor:pointer" onclick="foodEditWeight('${w.date}',${w.kg})"><div><div class="n">${w.kg} kg</div><div class="q">${fmtDateFull(w.date)}${isFree(shiftDay(w.date,-1))?' &middot; after a free day':''}${w.src==='watch'?' &middot; from Health Connect':''}${w.src==='log'&&(bodyweightLog.find(b=>b.date===w.date)||{}).notes==='Hume'?' &middot; from Hume':''}</div></div>
        ${w.src==='log'?`<button class="hist-del" onclick="event.stopPropagation();foodDelWeight('${w.date}')">&times;</button>`:''}</div>`).join('')||'<div class="fd-note">No weigh-ins yet.</div>'}
    </div>
    <div class="card"><div class="fd-row" style="margin-top:0">
      <div class="fd-cell"><div class="v">${a7!=null?ragSpan(r1(a7),(()=>{const m=foodTargets.mission;if(!m||!m.startDate)return '';const cw=missionWeeks(m).find(w=>w.current);if(!cw)return '';const v=r1(a7);return v<=cw.target?RAG.g:v-cw.target<=AMBER_KG?RAG.a:RAG.r;})()):'—'}</div><div class="l">7-day avg</div></div>
      <div class="fd-cell"><div class="v">${chip(diff(a7,p7))}</div><div class="l">vs last week</div></div>
      <div class="fd-cell"><div class="v">${chip(diff(a7,a30))}</div><div class="l">vs 30 days ago</div></div>
    </div><div class="fd-note" style="margin:8px 0 0">Daily weight swings with water and food, so judge progress by the 7-day average.</div>${projectWeek()}</div>
    ${(()=>{const h=humeFat(), p=humeFat(shiftDay(today,-7)), lt=humeLatest();if(!h&&!lt)return '';
      const d=h&&p?Math.round((h.avg-p.avg)*10)/10:null;
      return `<div class="card"><div class="fd-row" style="margin-top:0">
        <div class="fd-cell"><div class="v">${h?r1(h.avg)+'%':'—'}</div><div class="l">Body fat, 7-day avg</div></div>
        <div class="fd-cell"><div class="v">${d==null?'—':`<span style="color:${d<0?RAG.g:d<=0.3?RAG.a:RAG.r};font-weight:800">${d>0?'+':''}${d}%</span>`}</div><div class="l">vs last week</div></div>
        <div class="fd-cell"><div class="v">${lt?r1(lt.bodyFatPct)+'%':'—'}</div><div class="l">${lt?'Latest, '+fmtDate(lt.date):'Latest'}</div></div>
      </div><div class="fd-note" style="margin:8px 0 0">Hume, morning readings only. Use it as a trend: it reads higher when you are dehydrated. Your DEXA (6 Apr 2026) read 16.3%.</div></div>`;})()}
    <div class="card" style="padding:8px 12px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px"><div class="fd-sub" style="margin:0">Goal weigh-ins</div>
        <button class="btn-sm" onclick="foodAddMilestone()">+ Mark one</button></div>
      ${weightMilestones().slice().reverse().map(x=>`<div class="fd-entry"><div><div class="n" style="color:var(--amber)">${x.kg} kg${x.label?' &middot; '+esc(x.label):''}</div><div class="q">${fmtDateFull(x.date)}${x.notes?' &middot; '+esc(x.notes):''} &middot; not in any average</div></div>
        <button class="hist-del" onclick="foodDelMilestone('${x.id}')">&times;</button></div>`).join('')||'<div class="fd-note" style="margin:6px 0 2px">A one-off weigh-in worth remembering (say after a sauna). It gets a star on the chart and stays out of every average.</div>'}
    </div>
    <div class="card" id="fdPhotoCard"><div class="fd-sub">Progress photos</div><div class="fd-note" style="margin:4px 0 0">Loading&hellip;</div></div>
    ${waistCard()}`;
  try{photoCard();}catch(e){}
  refreshBadges();
  const from=shiftDay(today,-wtRange), pts=all.filter(w=>w.date>=from);
  const roll=pts.map(w=>{const v=all.filter(x=>x.date<=w.date&&x.date>=shiftDay(w.date,-6)).map(x=>x.kg);return r1(v.reduce((a,b)=>a+b,0)/v.length);});
  const cs=getComputedStyle(document.documentElement);
  const teal=cs.getPropertyValue('--teal').trim()||'#1D9E75', txc=cs.getPropertyValue('--ink3').trim()||'#888', gc=cs.getPropertyValue('--border').trim()||'rgba(0,0,0,0.1)';
  if(wtChart)wtChart.destroy();
  // owner, 9 Dec 2026: the x axis is TIME, to scale. A gap with no weigh-ins takes its real width, and the
  // window is the whole range asked for (90 days reads as 90 days even when it holds 20 entries).
  const dn=d=>Math.round(Date.parse(d+'T12:00:00Z')/864e5), dd=n=>new Date(n*864e5);
  const xMax=dn(today), xMin=wtRange>=99999?(pts.length?dn(pts[0].date):xMax-30):dn(from), span=xMax-xMin;
  const tickFmt=n=>dd(n).toLocaleDateString('en-GB',span<=120?{day:'numeric',month:'short',timeZone:'UTC'}:span<=800?{month:'short',year:'2-digit',timeZone:'UTC'}:{year:'numeric',timeZone:'UTC'});
  wtChart=new Chart(document.getElementById('fdWtChart'),{type:'line',data:{datasets:[
    {label:'Weigh-in',data:pts.map(w=>({x:dn(w.date),y:w.kg})),borderColor:txc,backgroundColor:txc,pointRadius:pts.length>120?1:2.5,borderWidth:1,showLine:false},
    {label:'7-day average',data:pts.map((w,k)=>({x:dn(w.date),y:roll[k]})),borderColor:teal,backgroundColor:teal,pointRadius:0,borderWidth:2.5,tension:0.3,spanGaps:true},
    ...(weightMilestones().filter(x=>x.date>=from).length?[{label:'Goal weigh-in',data:weightMilestones().filter(x=>x.date>=from).map(x=>({x:dn(x.date),y:x.kg})),borderColor:cs.getPropertyValue('--amber').trim()||'#f0b44c',backgroundColor:cs.getPropertyValue('--amber').trim()||'#f0b44c',pointStyle:'star',pointRadius:10,pointHoverRadius:12,borderWidth:2,showLine:false}]:[])
  ]},options:{responsive:true,maintainAspectRatio:false,parsing:true,plugins:{legend:{labels:{color:txc,boxWidth:10,font:{size:11}}},
      tooltip:{callbacks:{title:it=>it.length?dd(it[0].parsed.x).toLocaleDateString('en-GB',{day:'numeric',month:'short',year:'numeric',timeZone:'UTC'}):''}}},
    scales:{x:{type:'linear',min:xMin,max:xMax,ticks:{color:txc,font:{size:9},maxRotation:0,autoSkip:true,maxTicksLimit:6,callback:v=>tickFmt(v)},grid:{display:false}},y:{ticks:{color:txc,font:{size:10}},grid:{color:gc}}}}});
}

// ---------- meal photo estimate ----------
function shrinkImage(file,max){return new Promise((res,rej)=>{const img=new Image();img.onload=()=>{
  const k=Math.min(1,max/Math.max(img.width,img.height)),c=document.createElement('canvas');
  c.width=Math.round(img.width*k);c.height=Math.round(img.height*k);c.getContext('2d').drawImage(img,0,0,c.width,c.height);
  res(c.toDataURL('image/jpeg',0.85));};img.onerror=rej;img.src=URL.createObjectURL(file);});}
window.foodPhotoPicked=async function(inp){
  const f=inp.files&&inp.files[0];if(!f)return;
  const out=document.getElementById('fdPhotoOut');
  out.innerHTML='<div class="fd-note">Analysing the photo&hellip; (about 20-40 seconds)</div>';
  try{
    const img=await shrinkImage(f,1600);
    const r=await syncApi('/api/fitness/food/photo',{method:'POST',timeoutMs:90000,body:JSON.stringify({image:img,note:document.getElementById('fdPhotoNote').value||''})});
    if(!r||!r.items||!r.items.length){out.innerHTML='<div class="fd-note">Could not read any food in that photo. Try another angle, or use Quick add.</div>';return;}
    window._fdPhoto=r.items;
    out.innerHTML=`<img src="${img}" style="width:100%;border-radius:var(--radius);margin-bottom:10px"/>
      ${r.summary?`<div class="fd-note" style="margin-top:0">${esc(r.summary)}</div>`:''}
      ${r.items.map((it,i)=>`<div class="fd-item" style="cursor:default">
        <div style="display:flex;justify-content:space-between;gap:8px"><div class="n">${esc(it.name)}</div>
        <label style="font-size:11px;color:var(--ink3)"><input type="checkbox" id="fpK${i}" checked/> add</label></div>
        <div class="m">${it.confidence} confidence${it.note?' &middot; '+esc(it.note):''}</div>
        <div style="display:grid;grid-template-columns:repeat(5,1fr);gap:4px;margin-top:6px">
          ${[['grams','g'],['kcal','kcal'],['protein','P'],['carbs','C'],['fat','F']].map(([k,l])=>`<div><div style="font-size:9px;color:var(--ink3);font-weight:700">${l}</div>
          <input type="number" step="any" id="fp_${k}_${i}" value="${it[k]??''}" style="width:100%;font-size:13px;padding:4px"/></div>`).join('')}
        </div></div>`).join('')}
      <button class="fd-btn" onclick="foodPhotoAdd()">Add to log</button>`;
  }catch(e){out.innerHTML='<div class="fd-note">Photo analysis failed. Check your connection and try again.</div>';}
};
// Photo items logged before 15 Oct 2026 had no saved food: give each name one (from its newest entry) and link them.
function photoFoodsBackfill(){
  const byName={};
  foodLog.forEach(e=>{if(e.notes==='photo estimate'&&!e.foodId&&e.qtyG>0&&e.kcal!=null){const k=(e.name||'').trim().toLowerCase();if(!byName[k]||tWhen(e)>tWhen(byName[k]))byName[k]=e;}});
  let nf=0,nl=0;
  Object.keys(byName).forEach(k=>{
    const e=byName[k];let f=foods.find(x=>!x.deleted&&(x.name||'').trim().toLowerCase()===k);
    if(!f){const per=x=>x==null?null:Math.round(x/e.qtyG*1000)/10;
      f={id:newId('food'),name:e.name,brand:null,barcode:null,kcal100:per(e.kcal),protein100:per(e.protein),carbs100:per(e.carbs),fat100:per(e.fat),
        fibre100:null,servingLabel:'portion',servingG:r1(e.qtyG),units:[{label:'portion',g:r1(e.qtyG)}],source:'photo',favourite:false};
      foods.push(f);nf++;}
    foodLog.forEach(x=>{if(x.notes==='photo estimate'&&!x.foodId&&(x.name||'').trim().toLowerCase()===k){x.foodId=f.id;nl++;}});
  });
  if(nf)saveFoods();if(nl)saveFoodLog();
}
setTimeout(()=>{try{photoFoodsBackfill();}catch(e){}},5000);
window.foodPhotoAdd=function(){
  const items=window._fdPhoto||[];let n=0,newFoods=0;
  const v=(k,i)=>{const x=document.getElementById(`fp_${k}_${i}`).value;return x===''?null:+x;};
  items.forEach((it,i)=>{
    if(!document.getElementById('fpK'+i).checked)return;
    const g=v('grams',i), kc=v('kcal',i);
    // Every photo item is also kept in My foods (owner, 15 Oct 2026), so typing its name finds it and it opens at the
    // portion in the photo. Per-100 g values are worked out from the estimate; a name already in My foods is reused.
    let f=foods.find(x=>!x.deleted&&(x.name||'').trim().toLowerCase()===String(it.name||'').trim().toLowerCase());
    if(!f&&g>0&&kc!=null){
      const per=x=>x==null?null:Math.round(x/g*1000)/10;
      f={id:newId('food'),name:it.name,brand:null,barcode:null,kcal100:per(kc),protein100:per(v('protein',i)),carbs100:per(v('carbs',i)),
        fat100:per(v('fat',i)),fibre100:null,servingLabel:'portion',servingG:r1(g),units:[{label:'portion',g:r1(g)}],
        source:'photo',favourite:false};
      foods.push(f);newFoods++;
    }
    const un=f&&(f.units||[]).find(u=>u.label==='portion'&&Math.abs(u.g-g)<0.5);
    foodLog.push({id:newId('fl'),date:foodDay,at:defaultAt(),meal:mealFor(defaultAt()),foodId:f?f.id:null,name:it.name,qtyG:g,
      kcal:r0(kc),protein:r1(v('protein',i)),carbs:r1(v('carbs',i)),fat:r1(v('fat',i)),notes:'photo estimate',
      unitLabel:un?'portion':null,unitCount:un?1:null});
    n++;
  });
  if(!n){toast('Nothing ticked');return;}
  if(newFoods)saveFoods();
  saveFoodLog();closeSheet();renderToday();toast(n+' item'+(n===1?'':'s')+' added (photo estimate)');
};

// ---------- watch-created cardio entries: check / edit settings ----------
// The server creates cardio entries from Samsung watch workouts. New ones are pre-filled from the
// last session on that preset and wait here for the owner to confirm; history ones carry no settings.
window.editWatchCardio=function(id){
  const r=cardioSessions.find(s=>s.id===id);if(!r)return;
  // A session's own preset is ALWAYS an option (19 Oct 2026: "Treadmill - from watch" was not in the list, so the
  // select fell to its first entry, a Fly High 4x4, and saving re-filed a JGE warm-up there).
  const own=cardioExercises.find(e=>e.id===r.exerciseId);
  const opts=(own&&!own.deleted?'':`<option value="${esc(r.exerciseId)}" selected>${esc(r.exerciseName||'Choose a session')}</option>`)
    +cardioExercises.filter(e=>!e.deleted).map(e=>`<option value="${e.id}" ${e.id===r.exerciseId?'selected':''}>${esc(e.name)}</option>`).join('');
  const fieldsFor=exId=>{
    const ex=getCardioExDef(exId), f=(ex&&ex.manualFields)||[];
    return f.map((x,i)=>/distance/i.test(x.label)?'':`<div class="form-group"><label class="form-label">${esc(x.label)}</label>
      <input type="number" step="any" id="wcF${i}" value="${esc((r.extra||{})[i]??'')}"/></div>`).join('')||'<div class="fd-note">This preset has no settings to fill.</div>';
  };
  // The machine at the location (owner, 16 Nov 2026), defaulting to the one used last on that preset.
  const machFor=exId=>machineSelectHtml('wcMach',exId,exId===r.exerciseId?(r.machineTag||lastMachineFor(exId)):lastMachineFor(exId));
  openModal(r.watch&&!r.watch.confirmed?'Check session':'Edit session',`
    <div class="fd-note" style="margin-top:0">${fmtDate(r.date)} &middot; ${r.duration||''} &middot; avg ${r.avgHR??'—'} / max ${r.maxHR??'—'} bpm${r.calories?' &middot; '+r.calories+' kcal':''}${r.watch?' (from your watch)':''}</div>
    <div class="form-group"><label class="form-label">Session</label><select id="wcPreset" onchange="document.getElementById('wcFields').innerHTML=window._wcFields(this.value);document.getElementById('wcMachBox').innerHTML=window._wcMach(this.value)">${opts}</select></div>
    <div id="wcMachBox">${machFor(r.exerciseId)}</div>
    <div id="wcFields">${fieldsFor(r.exerciseId)}</div>
    <label class="form-group" style="display:flex;gap:8px;align-items:center;font-size:13px"><input type="checkbox" id="wcNoPR" ${r.noPR?'checked':''} style="width:auto"/> Not comparable: keep it, but never count it as a PR</label>
    <div class="form-group"><label class="form-label">Notes</label><textarea id="wcNotes" style="height:60px;resize:none" placeholder="Machine, how it felt, anything to remember">${esc(/^From watch/.test(r.notes||'')?'':(r.notes||''))}</textarea></div>`,
  function(){
    const exId=document.getElementById('wcPreset').value, ex=getCardioExDef(exId);
    const extra={};
    ((ex&&ex.manualFields)||[]).forEach((x,i)=>{const el=document.getElementById('wcF'+i);if(el&&el.value!=='')extra[i]=el.value;});
    const keep=Object.assign({},r.extra||{});   // distance is not on this form: keep what the entry already had
    ((ex&&ex.manualFields)||[]).forEach((x,i)=>{if(/distance/i.test(x.label)&&keep[i]!==undefined&&extra[i]===undefined)extra[i]=keep[i];});
    if(r.exerciseId!==exId)Object.keys(extra).forEach(k=>{if(!((ex&&ex.manualFields)||[])[k])delete extra[k];});
    r.exerciseId=exId;r.exerciseName=ex?ex.name:r.exerciseName;r.extra=extra;
    const mt=machineSelValue('wcMach');if(mt!==undefined)r.machineTag=mt;   // "" = not tagged, sent so the server clears it
    r.noPR=!!(document.getElementById('wcNoPR')||{}).checked;
    if(r.watch)r.watch=Object.assign({},r.watch,{confirmed:true,settings:Object.keys(extra).length?'manual':r.watch.settings||'not recorded'});
    const nt=(document.getElementById('wcNotes').value||'').trim();
    r.notes=nt||(r.watch?'From watch':'');
    saveCardio();closeModal();
    if(typeof renderCardioHistory==='function')renderCardioHistory();
    toast('Session saved');
  });
  window._wcFields=fieldsFor;window._wcMach=machFor;
};

// ---------- My foods ----------
function renderFoodsPage(){
  const el=document.getElementById('page-food-foods');
  const used=lastUsed();
  const list=foods.slice().sort((a,b)=>(b.favourite?1:0)-(a.favourite?1:0)||a.name.localeCompare(b.name));
  el.innerHTML=`<div class="section-label">My foods (${foods.length})</div>
    <div class="fd-note" style="margin-top:0">Starred foods sit at the top of the add list. Values are per 100 g.</div>
    ${list.map(f=>`<div class="fd-item" style="display:flex;justify-content:space-between;align-items:center;gap:10px">
      <div onclick="foodEditFood('${f.id}')" style="flex:1"><div class="n">${esc(f.name)}${f.brand?` <span class="fd-chip">${esc(f.brand)}</span>`:''}</div>
      <div class="m">${f.source==='photo'?'<span style="color:var(--amber)">photo estimate</span> &middot; ':''}${fmtN(f.kcal100)} kcal &middot; ${r1(f.protein100)??'—'} g P${used[f.id]?' &middot; last eaten '+fmtDate(used[f.id]):''}</div></div>
      <button class="btn-sm" onclick="foodToggleFav('${f.id}')" aria-label="Favourite" style="font-size:16px;color:${f.favourite?'var(--amber)':'var(--ink3)'}">${f.favourite?'&#9733;':'&#9734;'}</button></div>`).join('')}
    <button class="btn-add" onclick="foodEditFood(null)">+ New food</button>
    <div class="section-label" style="margin-top:18px">Saved meals (${savedMeals.length})</div>
    ${savedMeals.slice().sort((a,b)=>a.name.localeCompare(b.name)).map(m=>{const t=mealTotals(m);
      return `<div class="fd-item" style="display:flex;justify-content:space-between;align-items:center;gap:10px">
      <div style="flex:1"><div class="n">${esc(m.name)}</div><div class="m">${fmtN(t.kcal)} kcal &middot; P ${fmtN(t.protein)} g &middot; ${(m.items||[]).map(i=>esc(i.name)).join(', ')}</div></div>
      <button class="btn-sm" onclick="foodToggleMealFav('${m.id}')" style="font-size:16px;color:${m.favourite?'var(--amber)':'var(--ink3)'}">${m.favourite?'&#9733;':'&#9734;'}</button>
      <button class="btn-sm" onclick="foodDeleteMeal('${m.id}')">Delete</button></div>`;}).join('')}`;
}
window.foodToggleMealFav=function(id){const m=savedMeals.find(x=>x.id===id);if(!m)return;m.favourite=!m.favourite;saveMeals();renderFoodsPage();};
window.foodDeleteMeal=function(id){
  const m=savedMeals.find(x=>x.id===id);if(!m)return;
  if(!confirm('Delete the saved meal "'+m.name+'"? Past log entries are kept.'))return;
  markDeleted('meals',m.id);savedMeals.splice(savedMeals.indexOf(m),1);saveMeals();renderFoodsPage();toast('Meal deleted');
};
// Star buttons in the add lists (owner, 7 Dec 2026): starred = his choice only, nothing is starred for him.
window.foodStarMine=function(id){const f=foods.find(x=>x.id===id);if(!f)return;f.favourite=!f.favourite;saveFoods();foodRenderMine();};
window.foodStarMeal=function(id){const m=savedMeals.find(x=>x.id===id);if(!m)return;m.favourite=!m.favourite;saveMeals();foodRenderMeals();};
window.foodToggleFav=function(id){const f=foods.find(x=>x.id===id);if(!f)return;f.favourite=!f.favourite;saveFoods();renderFoodsPage();};
window.foodEditFood=function(id,preset){
  const f=id?foods.find(x=>x.id===id):Object.assign({name:'',brand:'',barcode:'',servingLabel:'',servingG:null,kcal100:null,protein100:null,carbs100:null,fat100:null},preset||{});
  if(!f)return;
  closeSheet();
  const v=x=>x==null?'':x;
  openModal(id?'Edit food':'New food',`
    <div class="form-group"><label class="form-label">Name</label><input type="text" id="ffN" value="${esc(v(f.name))}"/></div>
    <div class="two-col"><div class="form-group"><label class="form-label">Brand</label><input type="text" id="ffB" value="${esc(v(f.brand))}"/></div>
    <div class="form-group"><label class="form-label">Barcode</label><input type="text" id="ffC" value="${esc(v(f.barcode))}"/></div></div>
    <div class="fd-note" style="margin-top:0">Per 100 g, from the label</div>
    <div class="two-col"><div class="form-group"><label class="form-label">Calories</label><input type="number" id="ffK" value="${v(f.kcal100)}"/></div>
    <div class="form-group"><label class="form-label">Protein g</label><input type="number" id="ffP" value="${v(f.protein100)}"/></div></div>
    <div class="two-col"><div class="form-group"><label class="form-label">Carbs g</label><input type="number" id="ffCa" value="${v(f.carbs100)}"/></div>
    <div class="form-group"><label class="form-label">Fat g</label><input type="number" id="ffF" value="${v(f.fat100)}"/></div></div>
    <div class="two-col"><div class="form-group"><label class="form-label">Usual unit</label><input type="text" id="ffSL" value="${esc(v(f.servingLabel))}" placeholder="e.g. 1 scoop"/></div>
    <div class="form-group"><label class="form-label">Usual amount (g)</label><input type="number" id="ffSG" value="${v(f.servingG)}"/></div></div>
    ${id?`<button class="fd-btn ghost" onclick="foodDeleteFood('${id}')">Delete food</button>`:''}`,
  function(){
    const g=x=>{const s=document.getElementById(x).value;return s===''?null:+s;};
    const name=document.getElementById('ffN').value.trim();
    if(!name){toast('Name it');return;}
    if(g('ffK')==null){toast('Calories per 100 g needed');return;}
    const row={name,brand:document.getElementById('ffB').value.trim()||null,barcode:document.getElementById('ffC').value.trim()||null,
      kcal100:g('ffK'),protein100:g('ffP'),carbs100:g('ffCa'),fat100:g('ffF'),
      servingLabel:document.getElementById('ffSL').value.trim()||null,servingG:g('ffSG'),source:f.source||'manual'};
    if(id)Object.assign(f,row);else foods.push(Object.assign({id:newId('food'),favourite:false},row));
    saveFoods();closeModal();toast('Saved');
    if(currentSubpage.food==='foods')renderFoodsPage();
  });
};
window.foodDeleteFood=function(id){
  const i=foods.findIndex(x=>x.id===id);if(i<0)return;
  markDeleted('foods',foods[i].id);foods.splice(i,1);saveFoods();closeModal();renderFoodsPage();toast('Deleted (past log entries kept)');
};

// Food is the home screen: init() ran before this file loaded, so draw it now.
try{if(typeof currentSection!=='undefined'&&currentSection==='food')window.renderFood(currentSubpage.food);}catch(e){}
try{renderMission();}catch(e){}
})();
