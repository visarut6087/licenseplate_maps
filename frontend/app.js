let API = 'http://127.0.0.1:8000';
try { API = localStorage.getItem('plate_api_url') || API; } catch {}
if (document.querySelector('meta[name="plate-api-origin"]')) API = '';
const videoMode = location.pathname.endsWith('/video.html');
const $ = id => document.getElementById(id);
let sources = [], events = [], selected = null, busy = false, pinned = false, clearedThrough = 0;
let selectedEvent = null, recentOwnerCells = [];
const owners = new VehicleOwners();
const cards = new Map();
let savedCameras = [], savedSignature = '', savedRetryAt = 0;
const startingCameras = new Map();
const statuses = {starting:'กำลังเปิด',running:'กำลังทำงาน',seeking:'กำลังเลื่อนวิดีโอ',reconnecting:'กำลังเชื่อมต่อใหม่',finished:'เล่นจบแล้ว',stopped:'หยุดแล้ว',error:'เกิดข้อผิดพลาด'};
const text = (tag, value, className) => {const el=document.createElement(tag);el.textContent=value;if(className)el.className=className;return el;};
const formatTime = value => {const seconds=Math.max(0,Math.floor(Number(value)||0));const h=Math.floor(seconds/3600);const m=Math.floor(seconds%3600/60);const s=seconds%60;return h?`${h}:${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}`:`${m}:${String(s).padStart(2,'0')}`;};
async function api(path, options={}) {
  const response=await fetch(API+path,{...options,signal:AbortSignal.timeout(path==='/api/models/load'?600000:30000)});
  if(!response.ok){let error;try{error=(await response.json()).detail;}catch{error=response.statusText;}throw new Error(typeof error==='string'?error:JSON.stringify(error));}
  return response.json();
}
function notice(message=''){$('notice').textContent=message;$('notice').hidden=!message;}
const liveGrid = videoMode ? null : new LiveGrid({
  apiBase: API,
  owners,
  startCamera: connectSavedCamera,
  changeSource: async (id, operation) => {
    await api('/api/sources/' + id + (operation === 'remove' ? '/remove' : ''), { method: 'DELETE' });
    await refresh();
  },
  openEvent: (event) => { pinned = true; showEvent(event); },
  reportError: notice,
});
owners.changed = () => {
  renderRecentOwners();
  liveGrid?.renderOwners();
};
if(videoMode){$('page-title').textContent='ทดสอบอ่านทะเบียนจาก MP4';$('source-heading').textContent='วิดีโอทดสอบ';$('add-source').textContent='เลือกไฟล์ MP4';$('empty-title').textContent='เลือกวิดีโอเพื่อเริ่มทดสอบ';$('empty-description').textContent='ดูภาพวิดีโอ พร้อมภาพหลักฐานและผลอ่านทะเบียน';$('source-format').textContent='MP4';}
$('export-link').href=API+'/api/export.csv';
$('export-xlsx-link').href=API+'/api/export.xlsx';
if(videoMode){
$('add-source').onclick=()=>$('video-file').click();
$('video-file').onchange=async()=>{const file=$('video-file').files[0];if(!file)return;const form=new FormData();form.append('file',file);$('add-source').disabled=true;notice('กำลังอัปโหลดวิดีโอ…');try{await api('/api/videos',{method:'POST',body:form});notice();await refresh();}catch(err){notice(err.message);}finally{$('add-source').disabled=false;$('video-file').value='';}};
}
$('load-models').onclick=async()=>{$('load-models').disabled=true;$('model-status').textContent='กำลังโหลดโมเดล อาจใช้เวลาหลายนาที';try{await api('/api/models/load',{method:'POST'});notice();}catch(err){notice(err.message);}finally{$('load-models').disabled=false;await refresh();}};
$('source-filter').onchange=()=>{selected=null;pinned=false;renderEvents();};
$('event-search').oninput=()=>{selected=null;pinned=false;renderEvents();};
$('clear-events').onclick=()=>{clearedThrough=Math.max(clearedThrough,...events.map(event=>Number(event.order)||0));selected=null;pinned=false;renderEvents();};
function renderSources(){
  const visible=sources.filter(s=>s.kind===(videoMode?'video':'camera'));
  $('source-count').textContent=visible.length+' แหล่งภาพ';
  $('source-summary').textContent=visible.filter(s=>s.status==='running').length+' แหล่งภาพกำลังทำงาน';
  if(videoMode){
  $('empty-sources').hidden=visible.length>0;
  for(const [id,card] of cards)if(!visible.some(s=>s.id===id)){card.remove();cards.delete(id);}
  for(const s of visible){
    let card=cards.get(s.id);
    if(!card){card=text('article','','source-card');const meta=text('div','','source-meta');const label=text('div');label.append(text('strong',s.name),text('small','','state'));const stop=text('button','หยุด','secondary');stop.onclick=async()=>{try{await api('/api/sources/'+s.id,{method:'DELETE'});await refresh();}catch(err){notice(err.message);}};const remove=text('button','ลบ','secondary danger');remove.title='ลบแหล่งภาพนี้จากรายการ';remove.onclick=async()=>{if(!confirm('ลบ'+(videoMode?'วิดีโอ':'กล้อง')+'“'+s.name+'”จากรายการ?'))return;remove.disabled=true;try{await api('/api/sources/'+s.id+'/remove',{method:'DELETE'});notice('ลบ'+(videoMode?'วิดีโอ':'กล้อง')+'“'+s.name+'”แล้ว');setTimeout(()=>notice(''),4000);}catch(err){notice(err.message);}finally{remove.disabled=false;await refresh();}};meta.append(label,stop,remove);const img=document.createElement('img');img.alt='ภาพสด '+s.name;img.hidden=true;const wait=text('div','กำลังรอภาพ…','source-wait');const error=text('p','','error');card.append(meta,img,wait);if(videoMode){const timeline=text('div','','video-timeline');const range=document.createElement('input');range.type='range';range.className='video-seek';range.min='0';range.max='0';range.step='.1';range.value='0';range.setAttribute('aria-label','เลื่อนตำแหน่งวิดีโอ');const clock=text('span','0:00 / 0:00','video-time');range.oninput=()=>{range.dataset.dragging='1';clock.textContent=formatTime(range.value)+' / '+formatTime(range.max);};range.onchange=async()=>{range.disabled=true;try{await api('/api/sources/'+s.id+'/seek',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({seconds:Number(range.value)})});notice();}catch(err){notice(err.message);}finally{delete range.dataset.dragging;range.disabled=false;await refresh();}};timeline.append(range,clock);card.append(timeline);}card.append(error);cards.set(s.id,card);$('source-list').append(card);}
    card.querySelector('.state').textContent=(statuses[s.status]||s.status)+(s.tracking?' · tracking '+s.tracking:'')+(s.ocr_queue?' · รอ OCR '+s.ocr_queue:'');
    card.querySelector('button').disabled=['stopped','finished'].includes(s.status);
    card.querySelectorAll('button').forEach(button=>{if(button.classList.contains('danger'))button.disabled=false;});
    card.querySelector('.error').textContent=s.error||'';
    if(videoMode){const range=card.querySelector('.video-seek'),clock=card.querySelector('.video-time');const duration=Math.max(0,Number(s.duration_seconds)||0);range.max=String(duration);range.disabled=!duration||s.status==='stopped';if(!range.dataset.dragging)range.value=String(Math.min(duration,Number(s.media_seconds)||0));clock.textContent=formatTime(range.value)+' / '+formatTime(duration);}
    if(s.frames>0)loadFrame(card,s);
  }
  }
  const filter=$('source-filter'), old=filter.value;
  if(filter.dataset.ids!==visible.map(s=>s.id).join(',')){filter.replaceChildren(new Option('ทั้งหมด',''),...visible.map(s=>new Option(s.name,s.id)));filter.value=old;filter.dataset.ids=visible.map(s=>s.id).join(',');}
  if(liveGrid){
    liveGrid.update(sources,savedCameras,events);
    renderSavedCameras();
  }
}
async function loadSavedCameras(){
  if(videoMode||Date.now()<savedRetryAt)return;
  savedRetryAt=Date.now()+15000;
  try{
    savedCameras=await api('/api/camera-registry/configured');
    liveGrid.update(sources,savedCameras,events);
    renderSavedCameras();
  }catch{}
}
function connectSavedCamera(cameraId) {
  if (startingCameras.has(cameraId)) return startingCameras.get(cameraId);
  const request = (async () => {
    try {
      const updated = await api('/api/camera-registry/' + cameraId + '/start', {method:'POST'});
      savedCameras = savedCameras.map(camera => camera.id === updated.id ? updated : camera);
      await refresh();
    } catch (error) {
      notice(error.message);
    } finally {
      startingCameras.delete(cameraId);
    }
  })();
  startingCameras.set(cameraId, request);
  return request;
}
function renderSavedCameras(){
  const inactive=savedCameras.filter(camera=>!sources.some(source=>source.id===camera.source_id&&!['stopped','error'].includes(source.status)));
  const signature=JSON.stringify(inactive);
  if(signature===savedSignature)return;
  savedSignature=signature;
  $('saved-cameras').hidden=!inactive.length;
  $('saved-camera-list').replaceChildren(...inactive.map(camera=>{
    const card=text('div','','source-card');
    const row=text('div','','source-meta');
    const label=text('div');
    label.append(text('strong',camera.name),text('small',camera.location_label));
    const button=text('button','เชื่อมต่อ','secondary');
    button.onclick=async()=>{
      button.disabled=true;
      try{await connectSavedCamera(camera.id);}
      finally{button.disabled=false;}
    };
    row.append(label,button);
    card.append(row);
    return card;
  }));
}
async function loadFrame(card,source){
  if(card.loading)return;card.loading=true;
  try{const response=await fetch(API+'/api/sources/'+source.id+'/frame?t='+Date.now(),{signal:AbortSignal.timeout(5000)});if(!response.ok)return;const url=URL.createObjectURL(await response.blob());const img=card.querySelector('img');const old=img.src;img.onload=()=>{if(old.startsWith('blob:'))URL.revokeObjectURL(old);};img.src=url;img.hidden=false;card.querySelector('.source-wait').hidden=true;}catch{}finally{card.loading=false;}
}
function showEvent(event){
  selected=event.id;
  selectedEvent=event;
  for (const kind of ['full', 'crop']) {
    const image = $(kind + '-image');
    const path = event[kind + '_image_url'];
    const url = path && API + path;
    if (url && image.getAttribute('src') !== url) image.src = url;
    if (!url) image.removeAttribute('src');
    image.hidden = !url;
    $(kind + '-empty').hidden = Boolean(url);
  }
  $('event-id').textContent='#'+event.order;
  const classifierScore = event.classifier_confidence ?? event.classification_confidence
    ?? (event.classifier_confidence === undefined && event.vehicle_probability > 0 ? event.vehicle_probability : null);
  const vehicleLabel = VehicleOwners.vehicleDisplay(event) +
    (Number.isFinite(classifierScore) ? ' · ' + (classifierScore * 100).toFixed(1) + '%' : '');
  const details=[text('strong',VehicleOwners.plateDisplay(event),'plate plate-display'),text('span',vehicleLabel),text('span',new Date(event.detected_at).toLocaleString('th-TH',{timeZone:'Asia/Bangkok',hour12:false}),'muted')];
  const registryStatus = text('span', owners.status(event), 'muted');
  registryStatus.id = 'selected-registry-status';
  registryStatus.setAttribute('role', 'status');
  details.push(registryStatus);
  if(Number.isFinite(event.media_seconds))details.push(text('span','วินาทีที่ '+event.media_seconds.toFixed(2),'muted'));
  for (const [kind, label] of [['full', 'ภาพเต็ม'], ['crop', 'ภาพป้ายทะเบียน']]) {
    const status = VehicleOwners.uploadStatus(event[kind + '_upload_status']);
    if (status) details.push(text('span', label + ' · ' + status, 'muted'));
  }
  if (event.registration_status !== 'PENDING') {
    const link=text('a','เปิด JSON','muted');link.href=API+'/api/detection-logs/'+encodeURIComponent(event.id);link.target='_blank';link.rel='noopener';details.push(link);
  }
  $('event-detail').replaceChildren(...details);
  for(const row of $('log-body').children)row.classList.toggle('selected',row.dataset.id===selected);
}
function renderRecentOwners() {
  for (const [event, cell] of recentOwnerCells) owners.renderRegistrant(cell, event);
  const registryStatus = $('selected-registry-status');
  if (registryStatus && selectedEvent) {
    const status = owners.status(selectedEvent);
    if (registryStatus.textContent !== status) registryStatus.textContent = status;
  }
}
function renderEvents(){
  const kind=videoMode?'video':'camera';const allowed=new Set(sources.filter(s=>s.kind===kind).map(s=>s.id));
  const query=$('event-search').value.trim().toLocaleLowerCase('th');
  // Saved events remain available after backend restart; filtering applies only to known sources.
  const visible=events.filter(e=>(Number(e.order)||0)>clearedThrough&&(e.source_kind?e.source_kind===kind:(!sources.some(s=>s.id===e.source_id)||allowed.has(e.source_id)))&&(!$('source-filter').value||e.source_id===$('source-filter').value)&&(!query||[e.plate_number,e.province,e.vehicle_type,VehicleOwners.vehicleDisplay(e),e.source_name,e.order].join(' ').toLocaleLowerCase('th').includes(query)));
  $('log-count').textContent=visible.length+' รายการ';$('empty-logs').hidden=visible.length>0;
  const existing = new Map(recentOwnerCells.map(([event, cell]) => [event.id, cell]));
  recentOwnerCells = visible.map(event => {
    const cell = existing.get(event.id);
    if (cell) {
      cell.parentNode.classList.toggle('selected', event.id === selected);
      return [event, cell];
    }
    const row = document.createElement('tr');
    row.dataset.id = event.id;
    const order = text('td', '#' + event.order);
    order.append(text('small', new Date(event.detected_at).toLocaleTimeString('th-TH', {
      timeZone: 'Asia/Bangkok', hour12: false,
    })));
    const plate = text('td');
    const button = text('button', event.plate_number || 'เปิดเหตุการณ์');
    button.onclick = () => { pinned = true; showEvent(events.find(item => item.id === event.id) || event); };
    plate.append(button, text('small', VehicleOwners.provinceDisplay(event) + '\n' + VehicleOwners.vehicleDisplay(event), 'plate-display'));
    const registrant = text('td', '', 'recent-registrant');
    row.append(order, plate, registrant, text('td', event.source_name));
    row.classList.toggle('selected', event.id === selected);
    return [event, registrant];
  });
  VehicleOwners.updateRows($('log-body'), recentOwnerCells.map(([, cell]) => cell.parentNode));
  owners.watch('recent', visible);
  renderRecentOwners();
  const current=(pinned&&(events.find(e=>e.id===selected)||(selectedEvent?.id===selected&&selectedEvent)))||visible[0];
  if (current) {
    if (selectedEvent?.id !== current.id || selectedEvent.registration_status !== current.registration_status
        || selectedEvent.full_upload_status !== current.full_upload_status
        || selectedEvent.crop_upload_status !== current.crop_upload_status) showEvent(current);
  }
  else{selectedEvent=null;$('full-image').hidden=$('crop-image').hidden=true;$('full-empty').hidden=$('crop-empty').hidden=false;$('event-id').textContent='ยังไม่มีรายการ';$('event-detail').replaceChildren(text('span','เลือกทะเบียนในรายการเพื่อดูภาพคู่กัน','muted'));}
}
async function refresh() {
  if (busy) return;
  busy = true;
  try {
    const [health, newSources, newEvents] = await Promise.all([
      api('/api/health').catch(() => null), api('/api/sources'), api('/api/events?limit=100').catch(() => events),
    ]);
    sources = newSources;
    events = newEvents;
    document.dispatchEvent(new CustomEvent('plate:connection', {detail:true}));
    const models = health?.models;
    $('model-status').textContent = !models ? 'ตรวจสถานะโมเดลไม่ได้'
      : models.ready ? 'โมเดลพร้อมใช้งาน' : models.loading ? 'กำลังโหลดโมเดล' : models.error || 'โมเดลยังไม่ถูกโหลด';
    renderSources();
    renderEvents();
    void loadSavedCameras();
  } catch {
    document.dispatchEvent(new CustomEvent('plate:connection', {detail:false}));
    liveGrid?.update(sources, savedCameras, events, false);
  } finally {
    busy = false;
  }
}
refresh();setInterval(refresh,1000);
if(videoMode)setInterval(()=>{for(const source of sources){const card=cards.get(source.id);if(card&&source.frames>0&&source.status==='running')loadFrame(card,source);}},200);
