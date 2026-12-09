// Report links (owner, 9 Dec 2026): private, read-only links to coretex.uk/report for a coach. Each link has its own
// sections; switching one off kills it at once. The token is the credential, so it is shown only to the owner here.
(function(){
  let SH=null;
  const ico='<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 12m-3 0a3 3 0 1 0 6 0a3 3 0 1 0 -6 0"/><path d="M18 6m-3 0a3 3 0 1 0 6 0a3 3 0 1 0 -6 0"/><path d="M18 18m-3 0a3 3 0 1 0 6 0a3 3 0 1 0 -6 0"/><path d="M8.7 10.7l6.6 -3.4"/><path d="M8.7 13.3l6.6 3.4"/></svg>';
  function addButton(){
    const ex=document.getElementById('exportBtn');if(!ex||document.getElementById('shareBtn'))return;
    const b=document.createElement('button');b.className='export-btn';b.id='shareBtn';b.title='Share a report';b.setAttribute('aria-label','Share a report');
    b.style.cssText='display:inline-flex;align-items:center;justify-content:center;padding:0 10px';b.innerHTML=ico;b.onclick=()=>window.shareOpen();
    ex.parentNode.insertBefore(b,ex);
  }
  const e=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  // The app may run from another host (API_BASE points it at Cortex); the report only exists on coretex.uk.
  const url=t=>'https://coretex.uk/report/#'+t;
  const when=iso=>iso?new Date(iso).toLocaleDateString('en-GB',{day:'numeric',month:'short'})+' '+new Date(iso).toLocaleTimeString('en-GB',{hour:'2-digit',minute:'2-digit'}):'never';
  window.shareOpen=async function(){
    openModal('Share a report','<div style="font-size:13px;color:var(--ink3)">Loading&hellip;</div>',null);
    try{SH=await syncApi('/api/fitness/shares');}catch(_){SH=null;}
    if(!SH){document.getElementById('modalBody').innerHTML='<div style="font-size:13px">Could not load your links. Check you are signed in.</div>';return;}
    draw();
  };
  function draw(){
    const secName=k=>(SH.sections.find(s=>s.key===k)||{}).label||k;
    const live=SH.links.filter(l=>!l.revoked), off=SH.links.filter(l=>l.revoked);
    const row=l=>`<div style="border:0.5px solid var(--border);border-radius:10px;padding:10px 12px;margin-bottom:8px;${l.revoked?'opacity:.55':''}">
      <div style="display:flex;justify-content:space-between;gap:8px;align-items:baseline"><div style="font-weight:800;font-size:14px">${e(l.label)}</div>
        <div style="font-size:11px;color:var(--ink3)">${l.revoked?'switched off':'opened '+(l.uses||0)+'x, last '+when(l.lastUsed)}</div></div>
      <div style="font-size:11.5px;color:var(--ink3);margin:4px 0 8px;line-height:1.45">${(l.sections||[]).map(secName).join(', ')||'No sections'}</div>
      <div style="display:flex;gap:6px;flex-wrap:wrap">${l.revoked?`<button class="btn-sm" onclick="shareToggle('${l.token}',false)">Switch back on</button>`:
        `<button class="btn-sm" onclick="shareSend('${l.token}','${e(l.label).replace(/'/g,'')}')">Send link</button><button class="btn-sm" onclick="shareCopy('${l.token}')">Copy</button><a class="btn-sm" href="${url(l.token)}" target="_blank" rel="noopener" style="text-decoration:none">Open</a><button class="btn-sm" onclick="shareToggle('${l.token}',true)">Switch off</button>`}</div></div>`;
    document.getElementById('modalBody').innerHTML=`
      <div style="font-size:12px;color:var(--ink3);line-height:1.5;margin-bottom:10px">A private, read-only link to your report. Anyone with the link can view the sections you tick, so send it only to the person it is for. Switch it off and it stops working at once.</div>
      ${live.map(row).join('')||'<div style="font-size:13px;color:var(--ink3);margin-bottom:8px">No links yet.</div>'}
      ${off.length?`<details style="margin-bottom:8px"><summary style="font-size:12px;color:var(--ink3);cursor:pointer">Switched off (${off.length})</summary><div style="margin-top:8px">${off.map(row).join('')}</div></details>`:''}
      <div style="border-top:0.5px solid var(--border);margin-top:6px;padding-top:12px">
        <div style="font-weight:800;font-size:14px;margin-bottom:8px">New link</div>
        <div class="form-group"><label class="form-label">Who is it for</label><input type="text" id="shLabel" placeholder="e.g. Coach" class="fd-input"/></div>
        ${SH.sections.map(s=>`<label style="display:flex;gap:8px;align-items:center;font-size:13px;padding:5px 0"><input type="checkbox" class="shSec" value="${s.key}" ${s.default?'checked':''}/> ${e(s.label)}</label>`).join('')}
        <button class="fd-btn" style="margin-top:10px" onclick="shareCreate()">Create link</button></div>`;
  }
  window.shareCreate=async function(){
    const label=(document.getElementById('shLabel').value||'').trim()||'Coach';
    const sections=[...document.querySelectorAll('.shSec')].filter(c=>c.checked).map(c=>c.value);
    if(!sections.length){toast('Tick at least one section');return;}
    const r=await syncApi('/api/fitness/shares',{method:'POST',body:JSON.stringify({label,sections})});
    if(!r||!r.token){toast('Could not create the link');return;}
    SH=await syncApi('/api/fitness/shares');draw();shareSend(r.token,label);
  };
  window.shareToggle=async function(token,off){
    if(off&&!confirm('Switch this link off? Anyone using it loses access straight away.'))return;
    await syncApi('/api/fitness/shares/'+encodeURIComponent(token),{method:'POST',body:JSON.stringify({revoked:off})});
    SH=await syncApi('/api/fitness/shares');draw();toast(off?'Link switched off':'Link back on');
  };
  window.shareCopy=async function(token){
    try{await navigator.clipboard.writeText(url(token));toast('Link copied');}catch(_){prompt('Copy the link',url(token));}
  };
  window.shareSend=async function(token,label){
    if(navigator.share){try{await navigator.share({title:'Fitness report',text:'My fitness report',url:url(token)});return;}catch(_){return;}}
    shareCopy(token);
  };
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',addButton);else addButton();
})();
