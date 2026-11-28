
/* ---------- Event contract (same for replay and live) ----------
   { t: seconds, video: "id", stage: "feed|captions|asr|ocr|extract|serper|fetch|crawl|analysis|badge|visit",
     state: "queued|running|done|failed|skipped|fallback|na|nobadge", note?: "text",
     label?: "Video A", kind?: "video|carousel", meta?: "text" }
   stage "visit" + state "skipped" = user scrolled away: unfinished, not-running
   stages become skipped; a running stage keeps running (in-flight paid call).
   badge: state "done" with note "Trusted" | "Misinformation detected".          */
const STAGES=['feed','captions','asr','ocr','extract','serper','fetch','crawl','analysis','badge'];
const NONINT=['extract','serper','analysis'];   // paid/in-flight calls are never interrupted by a skip
const GROUPS=[
 {t:'1 · Content acquisition',sub:'local: browser + loopback',c:'var(--cyan)',st:['feed','captions','asr','ocr']},
 {t:'2 · Claim extraction',sub:'Gemini, call 1',c:'var(--pink)',st:['extract']},
 {t:'3 · Evidence retrieval',sub:'Serper web + Scholar · trafilatura · Crawl4AI fallback',c:'var(--vio)',st:['serper','fetch','crawl']},
 {t:'4 · Claim analysis',sub:'Gemini, call 2',c:'var(--pink)',st:['analysis']},
 {t:'5 · Verdict',sub:'three-badge policy',c:'#ffffff',st:['badge']}];
const STAGE_NAMES={feed:['Feed capture','TikTok page'],captions:['Native captions','TikTok track'],asr:['Speech recognition','local Whisper'],ocr:['Text recognition','local OCR'],extract:['Claims extracted','central claims'],serper:['Web search','Serper + Scholar'],fetch:['Page fetch','httpx / curl_cffi'],crawl:['Page text','trafilatura, Crawl4AI fallback'],analysis:['Evidence analysis','per claim'],badge:['Verdict','badge policy']};
const STATE_NAMES={queued:'Queued',running:'In progress',done:'Complete',failed:'Error',skipped:'Skipped',fallback:'Fallback',na:'Not required',nobadge:'Withheld',idle:'–'};
const VIDEOS={A:['Video A','video','has native captions'],B:['Video B','video','no native captions'],C:['Video C','carousel','photo post, 6 slides'],D:['Video D','video','viewer scrolled past'],E:['Video E','video','left during analysis']};
/* [t, video, stage, state, note] */
const RAW=[
[0,'A','feed','done'],[.2,'A','captions','running'],[.9,'A','captions','done','track complete'],[.9,'A','asr','na','captions suffice'],[.9,'A','ocr','na','captions suffice'],
[1,'A','extract','queued'],[1.2,'A','extract','running','Gemini call 1'],[3,'A','extract','done','1 central claim'],
[3.1,'A','serper','running'],[3.9,'A','serper','done','8 results'],[4,'A','fetch','running'],[4.6,'A','fetch','done','5 pages'],[4.7,'A','crawl','running'],[5.2,'A','crawl','done','text extracted'],
[5.3,'A','analysis','queued'],[5.4,'A','analysis','running','Gemini call 2'],[6.6,'A','analysis','done','supported'],[6.7,'A','badge','done','Trusted'],
[.8,'B','feed','done'],[1,'B','captions','running'],[1.4,'B','captions','fallback','absent, using speech'],[1.4,'B','ocr','na','reserve if ASR fails'],[1.5,'B','asr','running','audio to local model'],[5.5,'B','asr','done','Arabic, complete'],
[5.6,'B','extract','queued'],[5.8,'B','extract','running'],[7,'B','extract','done','1 central claim'],
[7.1,'B','serper','running'],[7.8,'B','serper','done','6 results'],[7.9,'B','fetch','running'],[8.3,'B','fetch','done','3 pages'],[8.4,'B','crawl','na','static text sufficient'],
[8.5,'B','analysis','queued'],[8.6,'B','analysis','running'],[9.6,'B','analysis','done','contradicted'],[9.7,'B','badge','done','Misinformation detected'],
[1.5,'C','feed','done'],[1.6,'C','captions','na','photo post'],[1.6,'C','asr','na','no audio track'],[1.7,'C','ocr','running','slides in order'],[4,'C','ocr','done','6 of 6 slides'],
[4.1,'C','extract','queued'],[4.4,'C','extract','running'],[5.8,'C','extract','done','visual claim flagged'],
[5.9,'C','serper','running'],[6.5,'C','serper','done','3 results'],[6.6,'C','fetch','running'],[7,'C','fetch','done','2 pages'],[7.1,'C','crawl','na','not enabled'],
[7.2,'C','analysis','queued'],[7.3,'C','analysis','running'],[8,'C','analysis','done','visual claim unassessed'],[8.1,'C','badge','nobadge','assessment incomplete'],
[2,'D','feed','done'],[2.2,'D','captions','running'],[2.6,'D','visit','skipped','viewer moved on'],
[3,'E','feed','done'],[3.1,'E','captions','running'],[3.5,'E','captions','done','track complete'],[3.5,'E','asr','na','captions suffice'],[3.5,'E','ocr','na','captions suffice'],
[3.6,'E','extract','queued'],[3.8,'E','extract','running'],[4.5,'E','visit','skipped','in-flight call completes'],[8.8,'E','extract','done','stored, not shown'],
[8.9,'E','serper','skipped','not started'],[8.9,'E','fetch','skipped','not started'],[8.9,'E','crawl','skipped','not started'],[8.9,'E','analysis','skipped','not started'],[8.9,'E','badge','skipped','suppressed']];
const SAMPLE=RAW.map(([t,video,stage,state,note])=>({t,video,stage,state,note,...(stage==='feed'?{label:VIDEOS[video][0],kind:VIDEOS[video][1],meta:VIDEOS[video][2]}:{})})).map(e=>e.stage==='badge'&&e.state==='nobadge'?{...e,legacy:'Transcript not assessed'}:e).sort((a,b)=>a.t-b.t);

let strict=true;
let events=SAMPLE.slice(), mode='replay', now=0, playing=false, speed=1, last=0;
let pendingFrame=false, gridDirty=true, paintedCount=-1;
let resetLive=()=>{};
let replay=SAMPLE.slice(), imported=null;
const live=[];
const END=()=>replay.at(-1)?.t ?? 0;
const $=id=>document.getElementById(id);

function compactReplay(source) {
  const lastEvent=new Map(source.map((event,index)=>[event.video,index]));
  const active=new Set();
  let previous=source[0]?.t ?? 0, removed=previous;
  return source.map((event,index)=>{
    const gap=event.t-previous;
    if(!active.size && gap>60) removed+=gap-2;
    if(lastEvent.get(event.video)===index) active.delete(event.video);
    else active.add(event.video);
    previous=event.t;
    return {...event,t:event.t-removed};
  });
}

function formatTime(seconds) {
  if(seconds<60) return seconds.toFixed(1)+' s';
  const total=Math.floor(seconds);
  const hours=Math.floor(total/3600), minutes=Math.floor(total/60)%60;
  return (hours ? hours+'h ' : '')+minutes+'m '+total%60+'s';
}

function compute(T){
  const V=Object.create(null); const order=[]; let calls=0, badges=0, searches=0;
  const log=[];
  for(const e of events){
    if(e.t>T) break;
    let v=V[e.video];
    if(!v){v=V[e.video]={id:e.video,label:e.label||('Video '+(order.length+1)),kind:e.kind||'video',meta:e.meta||'',skipped:false,called:{},stages:{}};order.push(e.video);}
    if(e.label) v.label=e.label; if(e.kind) v.kind=e.kind; if(e.meta && e.stage!=='badge') v.meta=e.meta;
    if(e.stage==='visit'){
      v.skipped=true;
      for(const s of STAGES){const c=v.stages[s]; if(s!=='feed'&&c&&(c.state==='queued'||(c.state==='running'&&!NONINT.includes(s)))) v.stages[s]={state:'skipped',note:'not started'};}
    } else {
      if(v.skipped && e.stage==='badge' && e.state!=='skipped') continue;
      if(e.stage==='analysis' && e.note?.startsWith('Assessment: ')){
        v.assessment=e.note.slice('Assessment: '.length);
      } else {
        // Remember when a stage started so finished cells can show how long it took.
        // A stage can run several times per video (one search or page fetch per claim), so pair each
        // finish with the oldest unfinished start instead of the very first start.
        v.started=v.started||{};
        const open=v.started[e.stage]=v.started[e.stage]||[];
        if(e.state==='running') open.push(e.t);
        const began=['done','failed','fallback'].includes(e.state) ? open.shift() : undefined;
        const dur=began!=null ? e.t-began : null;
        const timing=dur!=null ? (dur<1 ? Math.round(dur*1000)+' ms' : dur.toFixed(1)+' s') : '';
        const detail=e.stage==='badge' ? (e.note||'') : [e.note, timing].filter(Boolean).join(' · ');
        v.stages[e.stage]={state:e.state,note:detail,legacy:e.legacy,assessment:e.stage==='badge'?e.meta:undefined};
      }
      if((e.stage==='extract'||e.stage==='analysis')&&e.state==='running'){calls++;v.called[e.stage]=true;}
      if(e.stage==='serper'&&e.state==='running') searches++;
      if(e.stage==='badge'&&e.state==='done') badges++;
    }
    log.push(e);
  }
  const seen=order.length, skip=order.filter(i=>V[i].skipped).length;
  const avoid=order.reduce((n,i)=>n+(V[i].skipped?(V[i].called.extract?0:1)+(V[i].called.analysis?0:1):0),0);
  return {V,order,calls,searches,badges,seen,skip,avoid,log};
}

function render(){
  const T=now;
  const time=formatTime(T);
  if($('clock').textContent!==time) $('clock').textContent=time;
  if(mode==='replay') $('scrub').value=END() ? Math.min(100,(T/END())*100) : 0;
  let low=0, high=events.length;
  while(low<high){
    const middle=(low+high)>>>1;
    if(events[middle].t<=T) low=middle+1;
    else high=middle;
  }
  if(!gridDirty && paintedCount===low) return;
  gridDirty=false;
  paintedCount=low;
  const r=compute(T);
  $('sSeen').textContent=r.seen;$('sCalls').textContent=r.calls;$('sSearch').textContent=r.searches;$('sAvoid').textContent=r.avoid;$('sSkip').textContent=r.skip;$('sBadge').textContent=r.badges;
  const g=$('grid');
  g.style.gridTemplateColumns='minmax(108px,1fr) '+STAGES.map((_,i)=>'minmax(82px,1fr)'+(i<STAGES.length-1?' 16px':'')).join(' ');
  const gx=new Set(GROUPS.slice(0,-1).map(G=>G.st[G.st.length-1]));
  let h='<div></div>';
  GROUPS.forEach((G,gi)=>{h+='<div class="gh" style="--gc:'+G.c+';grid-column:span '+(G.st.length*2-1)+'">'+G.t+'<small>'+G.sub+'</small></div>';if(gi<GROUPS.length-1)h+='<div></div>';});
  h+='<div class="h">Video</div>';
  STAGES.forEach((s,i)=>{
    const title=s==='analysis' && strict ? 'Assessment' : STAGE_NAMES[s][0];
    h+='<div class="h">'+title+'<small>'+STAGE_NAMES[s][1]+'</small></div>';
    if(i<STAGES.length-1)h+='<div></div>';
  });
  for(const id of r.order){
    const v=r.V[id];
    const act=!v.skipped&&STAGES.some(s=>v.stages[s]&&v.stages[s].state==='running');
    h+='<div class="vid '+(v.skipped?'skipped':act?'active':'')+'"><div class="t" title="'+esc(v.id)+'">'+esc(v.label)+'</div><div class="m">'+esc(v.kind)+(v.meta?' · '+esc(v.meta):'')+'</div></div>';
    STAGES.forEach((s,i)=>{
      let c=v.stages[s]||{state:'idle',note:''};
      let cls='s-'+c.state, name=STATE_NAMES[c.state]||c.state;
      if(s==='analysis'&&strict){
        const badge=v.stages.badge;
        const assessment=v.assessment || badge?.assessment || c.note || badge?.legacy;
        if(assessment){name=assessment;c={...c,note:''};}
      }
      if(s==='badge'&&c.state==='done'){cls=/misinfo/i.test(c.note)?'b-misinfo':/mislead/i.test(c.note)?'b-misleading':'b-trusted';name=c.note;}
      else if(s==='badge'&&c.state==='nobadge'){ if(strict){name='No badge';} else {name=c.legacy||'Assessment inconclusive'; c={...c,note:'neutral status badge'};} }
      else if(s==='badge'&&c.state==='skipped'){name='No badge';}
      h+='<div class="cell '+cls+'"><span class="s">'+esc(name)+'</span>'+(c.note&&!(s==='badge'&&c.state==='done')?'<span class="nt">'+esc(c.note)+'</span>':'')+'</div>';
      if(i<STAGES.length-1){
        const nx=v.stages[STAGES[i+1]]; const lit=nx&&['queued','running','done','fallback','nobadge'].includes(nx.state);
        h+='<div class="ar'+(gx.has(s)?' gx':'')+(lit?' lit':'')+'">&rsaquo;</div>';
      }
    });
  }
  g.innerHTML=h;
  const L=$('log'); L.innerHTML=r.log.slice(-40).reverse().map(e=>'<div><b>'+e.t.toFixed(3)+' s</b> '+esc(e.video)+' · '+esc(e.stage)+' → '+(e.state==='skipped'?'<u>'+esc(STATE_NAMES[e.state])+'</u>':e.state==='failed'?'<i>'+esc(STATE_NAMES[e.state])+'</i>':esc(STATE_NAMES[e.state]||e.state))+(e.note?' ('+esc(e.note)+')':'')+'</div>').join('');
}
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}

function scheduleRender(){
  if(pendingFrame) return;
  pendingFrame=true;
  requestAnimationFrame(ts=>{
    pendingFrame=false;
    if(mode==='replay'&&playing){
      now=Math.min(END(),now+Math.max(0,ts-last)/1000*speed);
      if(now>=END()) playing=false;
      $('play').textContent=playing?'Pause':'Play';
    }
    last=ts;
    render();
    if(mode==='replay'&&playing) scheduleRender();
  });
}

function startReplay(){
  last=performance.now();
  playing=END()>0;
  $('play').textContent=playing?'Pause':'Play';
  scheduleRender();
}

$('play').onclick=()=>{
  if(playing){
    playing=false;
    $('play').textContent='Play';
  } else {
    if(now>=END()) now=0;
    startReplay();
  }
};
$('restart').onclick=()=>{
  if(mode==='live') resetLive();
  else {now=0;startReplay();}
};
$('scrub').oninput=e=>{
  playing=false;
  $('play').textContent='Play';
  now=e.target.value/100*END();
  scheduleRender();
};
$('speed').onclick=()=>{speed=speed===1?2:speed===2?4:1;$('speed').textContent=speed+'x';};

function setMode(m){
  mode=m; $('mReplay').classList.toggle('on',m==='replay'); $('mLive').classList.toggle('on',m==='live');
  $('replayCtl').style.display=m==='replay'?'flex':'none'; $('liveCtl').style.display=m==='live'?'flex':'none';
  $('modeNote').textContent=m==='replay'?(replay[0]===SAMPLE[0]?'Replay of an illustrative session (demo timescale)':'Replay of imported session'):'Live events from the extension and backend';
  $('restart').textContent=m==='live'?'Reset':'Restart';
  playing=false;
  if(m==='live'){events=live;now=live.at(-1)?.t ?? 0;}
  else {events=replay;now=0;$('play').textContent='Play';}
  gridDirty=true;
  scheduleRender();
}
$('mReplay').onclick=()=>setMode('replay');
$('mLive').onclick=()=>setMode('live');
$('sample').onclick=()=>{imported=null;replay=SAMPLE.slice();setMode('replay');$('fileStatus').textContent='';};

const {valid, parseEvents}=globalThis.TrustikDashboardEvents;
let recording;
function receiveEvents(batch, replace=false){
  const incoming=batch.filter(valid);
  const oldTail=replace ? undefined : live.at(-1);
  if(replace){
    live.length=0;
    if(mode==='live') gridDirty=true;
  }
  for(const event of incoming) live.push(event);
  if(oldTail && incoming.some(event=>event.t<oldTail.t)) live.sort((a,b)=>a.t-b.t);
  if(mode==='live' && (replace || incoming.length)){
    now=live.at(-1)?.t ?? 0;
    scheduleRender();
  }
  $('liveState').textContent=recording===false?'Connected · recording is off':
    live.length?'Receiving extension events':'Connected · waiting for events';
}
function push(event){receiveEvents([event]);}
window.TrustikDashboard={push};

$('import').onchange=async ({target})=>{
  try {
    if(!target.files.length) return;
    imported=parseEvents(await target.files[0].text());
    replay=compactReplay(imported);
    setMode('replay');
    now=replay.at(-1)?.t ?? 0;
    const recorded=(imported.at(-1)?.t ?? 0)-(imported[0]?.t ?? 0);
    $('fileStatus').textContent=replay.length===0 ? 'No pipeline events were recorded in this file.' :
      'Loaded '+replay.length+' events. Recorded span: '+formatTime(recorded)+
      (recorded-END()>1 ? '. Replay: '+formatTime(END())+' with inactive gaps shortened.' : '.');
  } catch(error) {
    $('fileStatus').textContent=error instanceof SyntaxError ? 'Invalid JSON.' : error.message;
  } finally {
    target.value='';
  }
};
$('export').onclick=()=>{
  const url=URL.createObjectURL(new Blob([JSON.stringify(mode==='replay' && imported ? imported : events,null,2)],{type:'application/json'}));
  const link=document.createElement('a');
  link.href=url;
  link.download='trustik-session-events.json';
  link.click();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
};
const runtime=globalThis.chrome?.runtime;
if(runtime?.id){
  let port, retry;
  function connect() {
    clearTimeout(retry);
    const previous=port;
    port=null;
    previous?.disconnect();
    $('liveState').textContent='Connecting to extension…';
    let current;
    try {
      current=runtime.connect({name:'trustik-dashboard'});
    } catch {
      retry=setTimeout(connect,1000);
      return;
    }
    port=current;
    let first=true;
    current.onMessage.addListener(batch=>{
      if(port!==current) return;
      if(Array.isArray(batch?.reset)){receiveEvents(batch.reset,true);first=false;return;}
      if(!Array.isArray(batch)) return;
      receiveEvents(batch,first);
      first=false;
    });
    current.onDisconnect.addListener(()=>{
      if(port!==current) return;
      port=null;
      $('liveState').textContent='Reconnecting to extension…';
      retry=setTimeout(connect,1000);
    });
  }
  resetLive=()=>{
    receiveEvents([],true);
    try {
      if(!port) throw new Error('Disconnected');
      port.postMessage({type:'reset'});
    } catch {
      connect();
      $('liveState').textContent='Reset failed: reconnecting. Try again.';
    }
  };
  connect();
  $('recordSetting').hidden=false;
  const flag=$('recordEvents');
  async function setting(patch){
    try {
      const response=await runtime.sendMessage(patch
        ? {type:'SET_SETTINGS',v:1,patch}
        : {type:'GET_SETTINGS',v:1});
      if(!response?.ok) throw new Error('Settings unavailable');
      recording=response.settings.enableDashboardEvents===true;
      flag.checked=recording;
      flag.disabled=false;
      if(port) receiveEvents([]);
    } catch {
      $('liveState').textContent='Dashboard settings unavailable.';
    }
  }
  void setting();
  flag.onchange=()=>{
    flag.disabled=true;
    void setting({enableDashboardEvents:flag.checked});
  };
} else {
  $('liveState').textContent='Open from the extension for live events.';
}
function setStrict(value){
  strict=value;
  $('bStrict').classList.toggle('on',value);
  $('bLegacy').classList.toggle('on',!value);
  gridDirty=true;
  scheduleRender();
}
$('bStrict').onclick=()=>setStrict(true);
$('bLegacy').onclick=()=>setStrict(false);
setMode(runtime?.id?'live':'replay');

/* ---------- Embedded inside the dashboard's Pipeline tab: compact layout, no back link ---------- */
try {
  const embedded=/[?&]embed=1\b/.test(globalThis.location?.search ?? '') || globalThis.top!==globalThis;
  if(embedded){document.body.classList.add('embed');const back=$('backToDashboard');if(back)back.hidden=true;}
} catch {}
