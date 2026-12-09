/* IMAGO·FUSION 管理台（原生 JS，无构建步骤）
   节点级自定义参数（custom_params）已退役：本文件不再有原文框、结构化参数控件，
   也不再向后端提交该字段；协议元信息全部来自后端 catalog（core/provider_defaults.py）。 */
function getBridge(){return window.AstrBotPluginPage||null}
async function waitBridge(){for(let i=0;i<30;i++){const b=getBridge();if(b&&typeof b.ready==='function'){await b.ready();return}await new Promise(r=>setTimeout(r,100))}throw new Error('AstrBot Plugin Page Bridge 未就绪')}
async function requestBusiness(method,endpoint,data){
  const bridge=getBridge();
  if(!bridge||typeof bridge[method]!=='function')throw new Error('Bridge 未就绪');
  const result=await bridge[method](endpoint,data);
  if(!result||typeof result!=='object'||Array.isArray(result)||typeof result.success!=='boolean'){
    throw new Error('管理台收到无效的接口响应，请刷新后重试。');
  }
  if(result.success===false&&!result.message){
    return {...result,message:result.error?.message||'操作被服务端拒绝。'};
  }
  return result;
}
const apiGet=(endpoint,params={})=>requestBusiness('apiGet',endpoint,params);
const apiPost=(endpoint,body={})=>requestBusiness('apiPost',endpoint,body);
const $=s=>document.querySelector(s);

const state={
  personas:[],personaSources:{},current:'',personaCreating:false,personaDeleting:false,
  tasks:[],providers:[],primary:'',storedPrimary:'',storedPrimaryNode:'',providerSaving:false,providerRenaming:false,
  primaryChosen:false,originalIds:new Set(),originalPrimary:'',
  catalog:{version:1,api_types:[],groups:[],thinking_values:[],thinking_labels:{}},
  groupValues:{},chatProviders:[],
  optimizerProviderId:'',visionProviderId:'',
  dirty:false,quotaDirty:false,quotaSaving:false,quotas:[],quotaPolicy:{},deletedQuotaIds:new Set(),quotaSort:{key:'user_id',direction:'asc'},
  rebuilding:false,selectedReferences:new Set(),expanded:new Set(),warnings:[],bindings:null,providersLoaded:false,
  personaDetail:null,galleryPersona:'',
  providerConfirming:false,providerBaselines:new Map(),groupBaselines:new Map(),pendingToggles:new Map()
};
const providerProbes=new WeakMap();
const NODE_TOGGLE_FIELDS=new Set(['enabled','enable_proxy','stream']);

/* ---------------------------------------------------------------- 基础工具 */
let providerToastTimer;
function notify(message,error=false){const el=$('#notice');el.textContent=message||'';el.style.color=error?'var(--danger)':'var(--primary)'}
function notifyProvider(message,error=false){
  notify(message,error);
  const toast=$('#provider-toast');
  if(!toast)return;
  toast.textContent=message;
  toast.dataset.kind=error?'error':'success';
  toast.hidden=false;
  clearTimeout(providerToastTimer);
  providerToastTimer=setTimeout(()=>{toast.hidden=true},error?8000:4500);
}
// HTML dialog is page UI, not a sandbox-restricted browser prompt.
function confirmAction(message,action='确认删除'){
  const dialog=$('#confirm-dialog');
  if(dialog.open)return Promise.resolve(false);
  $('#confirm-message').textContent=message;
  $('#confirm-accept').textContent=action;
  dialog.returnValue='cancel';
  return new Promise(resolve=>{
    dialog.showModal();
    dialog.addEventListener('close',()=>resolve(dialog.returnValue==='accept'),{once:true});
  });
}
function escapeHtml(value){const el=document.createElement('div');el.textContent=String(value);return el.innerHTML}
function attr(value){return escapeHtml(value).replace(/"/g,'&quot;')}
function lineList(value){const values=Array.isArray(value)?value:String(value||'').split(/\r?\n/);return values.map(item=>String(item).trim()).filter(Boolean)}
function hasApiKeys(item){return lineList(item.api_keys).length>0||Boolean(item.api_keys_configured)}
function updateDirtyClass(){document.body.classList.toggle('provider-dirty',state.dirty);document.body.classList.toggle('quota-dirty',state.quotaDirty)}
function providerWriteBusy(){return state.providerSaving||state.providerRenaming||state.providerConfirming}
function setDirty(value=true){
  state.dirty=value;
  const disabled=!value||providerWriteBusy()||state.pendingToggles.size>0;
  const focusableBusy=value&&(state.providerSaving||state.providerConfirming||state.pendingToggles.size>0);
  for(const button of [$('#save-config'),$('[data-provider-save]')]){
    if(!button)continue;
    // Keep an already-focused Save in the tab order while its request runs.
    button.disabled=disabled&&!focusableBusy;
    button.setAttribute('aria-disabled',String(disabled));
    button.setAttribute('aria-busy',String(state.providerSaving));
    button.textContent=state.providerSaving?'正在保存…':'保存配置';
  }
  updateDirtyClass();
}
function setQuotaDirty(value=true){state.quotaDirty=value;$('#save-quotas').disabled=!value||state.quotaSaving;updateDirtyClass()}

/* ---------------------------------------------------------------- 共享目录 catalog */
function catalogEntry(apiType){return (state.catalog.api_types||[]).find(item=>item.value===apiType)||null}
function catalogLabel(apiType){const entry=catalogEntry(apiType);return entry&&entry.label?entry.label:apiType}
const MASKED_SECRET='********';
/* 协议元信息只来自后端 catalog：中文标签、默认地址、必填项与思考载体都在那里；
   前端不维护第二份协议表，避免与适配器请求路径漂移。 */
function protocolOf(apiType){return catalogEntry(apiType)||{}}
function defaultBaseUrl(apiType){const entry=protocolOf(apiType);return typeof entry.default_base_url==='string'?entry.default_base_url:''}
function requiresBaseUrl(apiType){return protocolOf(apiType).requires_base_url!==false}
function requiresApiKeys(apiType){return protocolOf(apiType).requires_api_keys!==false}
function requiresProviderId(apiType){return protocolOf(apiType).requires_provider_id===true}
function thinkingValues(){return Array.isArray(state.catalog.thinking_values)?state.catalog.thinking_values:['']}
function thinkingLabel(value){const labels=state.catalog.thinking_labels||{};return labels[value]||({ '':'跟随模型默认（不发送）',off:'关闭思考',low:'低',medium:'中',high:'高',max:'最高' })[value]||value}
function optionLabel(value){
  const map={auto:'自动',low:'低',medium:'中',high:'高',xhigh:'更高',max:'最高',standard:'标准（已退役）',hd:'高清（已退役）',blur:'模糊',mosaic:'马赛克',solid:'纯色覆盖',json:'JSON（官方）',multipart:'multipart（中转兼容）','1k':'1K','1.5k':'1.5K','2k':'2K','4K':'4K'};
  return map[value]||value;
}
function thinkingCapText(value){return ({complexity:'映射为 complexity',reasoning_effort:'映射为 reasoning_effort',thinking_level:'映射为 thinkingLevel（仅能力声明模型）',none:'不发送思考字段'})[value]||value||'不发送'}
/* 只有 scheme/host/port 三者相同才算同一目标主机：换主机时既有密钥必须重填，
   避免把已保存的 Key 悄悄发给新域名。 */
function urlOrigin(value){
  const text=String(value||'').trim();
  if(!text)return '';
  let parsed;
  try{parsed=new URL(text)}catch(error){return ''}
  if(parsed.protocol!=='http:'&&parsed.protocol!=='https:')return '';
  const port=parsed.port||(parsed.protocol==='https:'?'443':'80');
  return `${parsed.protocol}//${parsed.hostname.toLowerCase()}:${port}`;
}
function keysNeedReentry(item){
  // 「换主机后必须重填 Key」只在**还没重填、也没勾选清空**时成立：一旦用户在
  // 本次会话里输入了新 Key（或决定清空），警告与拦截都应立即消失。
  if(!item||!item.api_keys_configured)return false;
  if(lineList(item.api_keys).length||item.clear_api_keys)return false;
  const saved=urlOrigin(item.base_url_saved);
  const current=urlOrigin(item.base_url);
  if(!saved||!current)return false;
  return saved!==current;
}
function providerComplete(item){
  if(!String(item.id||'').trim())return false;
  if(requiresProviderId(item.api_type))return Boolean(String(item.astrbot_provider_id||'').trim());
  if(requiresBaseUrl(item.api_type)&&!String(item.base_url||'').trim())return false;
  if(requiresApiKeys(item.api_type)&&!hasApiKeys(item))return false;
  if(keysNeedReentry(item))return false;
  return true;
}

/* ---------------------------------------------------------------- Persona */
let personaRequestSeq=0;
let personaListSeq=0;
function isLocalPersona(id){return Object.hasOwn(state.personaSources,id)&&state.personaSources[id]==='local'}
function filteredPersonas(){const q=$('#persona-search').value.trim().toLowerCase();return state.personas.filter(id=>id.toLowerCase().includes(q))}
function renderPersonaOptions(){
  $('#persona-select').innerHTML=filteredPersonas().map(id=>`<option value="${attr(id)}"${id===state.current?' selected':''}>${escapeHtml(id)}${isLocalPersona(id)?'（本地）':''}</option>`).join('');
}
function syncPersonaActions(){
  const button=$('#delete-persona');
  if(!button)return;
  const detail=state.personaDetail;
  const local=personaRequestCurrent(detail)&&detail.source==='local';
  button.hidden=!local;
  button.disabled=!local||state.personaDeleting||state.personaCreating;
}
function clearPersonaDetail(){
  beginPersonaRequest('');
  state.personaDetail=null;
  state.galleryPersona='';
  state.selectedReferences.clear();
  closeLightbox();
  $('#persona-title').textContent='请选择';
  $('#persona-prompt').textContent='尚未选择 Persona';
  $('#persona-summary').value='';
  $('#summary-mode').textContent='';
  $('#gallery').innerHTML='<p class="empty">尚无参考图</p>';
  for(const id of ['rebuild','save-summary','upload'])$('#'+id).disabled=true;
  updateSummaryCount();
  syncPersonaActions();
}
async function loadPersonas({select,refresh=true}={}){
  const seq=++personaListSeq;
  const result=await apiGet('personas');
  if(seq!==personaListSeq)return;
  if(!result.success)throw new Error(result.message||'读取 Persona 列表失败');
  state.personas=(result.personas||[]).map(item=>item.id);
  state.personaSources=result.sources||{};
  const previous=state.current;
  if(state.personas.includes(select))state.current=select;
  else if(!state.personas.includes(previous))state.current=state.personas[0]||'';
  if(state.current&&(state.current!==previous||select===state.current))$('#persona-search').value='';
  renderPersonaOptions();
  if(!state.current){clearPersonaDetail();return}
  if(refresh||previous!==state.current)await loadPersonaDetail();
}
async function createLocalPersona(input,button){
  const name=input.value.trim();
  if(!name){notify('请填写本地角色名称',true);return}
  if(state.personaCreating||state.personaDeleting)return;
  state.personaCreating=true;
  syncPersonaActions();
  button.disabled=true;
  try{
    const r=await apiPost('personas/create',{name});
    if(!r.success){notify(r.message||'创建本地角色失败',true);return}
    if(input.value.trim()===name)input.value='';
    await loadPersonas({select:r.persona_id});
    notify(r.message||'本地角色已创建，可上传参考图');
  }finally{
    state.personaCreating=false;
    button.disabled=false;
    syncPersonaActions();
  }
}
async function deleteLocalPersona(){
  if(state.personaDeleting||state.personaCreating)return;
  const personaId=renderedPersonaTarget('删除本地角色');
  if(!personaId||state.personaDetail.source!=='local')return;
  state.personaDeleting=true;
  syncPersonaActions();
  try{
    if(!await confirmAction(`删除本地角色「${personaId}」及其参考图和外观摘要？删除后不可恢复。`))return;
    const r=await apiPost('personas/delete',{persona_id:personaId});
    if(!r.success){notify(r.message||'删除本地角色失败',true);return}
    state.personas=state.personas.filter(id=>id!==personaId);
    if(state.current===personaId){state.current='';clearPersonaDetail()}
    renderPersonaOptions();
    await loadPersonas({refresh:false});
    notify(r.message||'本地角色已删除');
  }finally{
    state.personaDeleting=false;
    syncPersonaActions();
  }
}
/* 详情/图库刷新的"请求代次"（t11 R1-07）。
   每个刷新自增一次；任何 await 之后、写 DOM 之前都必须回验"我还是最新那一代、
   而且 state.current 仍是我发请求时的那个人格"。旧响应因此只能被丢弃，不能把
   A 的 prompt/摘要/图卡贴到已经切到 B 的界面上；preview 也用同一份目标 ID，
   不会在 await 前后读到两个不同的 state.current。 */
function beginPersonaRequest(personaId){
  personaRequestSeq+=1;
  return {personaId,seq:personaRequestSeq};
}
function personaRequestCurrent(request){
  return Boolean(request)&&request.seq===personaRequestSeq&&state.current===request.personaId;
}

/* 写操作的"已渲染目标"（t11 R2-05）。
   删除图卡 / 保存摘要 / 重建摘要作用的都是**界面上现在显示的内容**，而它来自上一次
   成功渲染的详情；`state.current` 只代表"用户刚选中了谁"。切 A→B 而 B 的详情还没回来
   时，界面仍是 A 的图卡与 A 的摘要——此时按 `state.current` 提交就会把 A 的东西写到 B
   名下（删他人的图、覆盖他人的摘要）。所以目标一律取自 `state.personaDetail`，并要求它
   仍是最新那一代（代次相同、且 state.current 未变）；否则这次写直接拒绝并提示重试：
   宁可少做一次，也不写到"即将变成别人"或"已经不是它"的对象上。
   上传不走这里——它绑定的是点击瞬间的人格，用户明确知道要传给谁（t7 已修）。 */
function renderedPersonaTarget(action){
  const detail=state.personaDetail||null;
  if(personaRequestCurrent(detail))return detail.personaId;
  notify(`正在读取 Persona 详情，本次${action}已取消，请稍后重试`,true);
  return '';
}
/* 作用在**图库内容**上的写操作的"已渲染目标"（v1.4.2 定向收尾）。
   上一条只管到"详情属于谁"：切 A→B 时 B 的 detail 可能先回来（标题/摘要已是 B），
   而 `renderGallery` 还卡在 preview 的 await 上——DOM 里仍是 A 的图卡、选集里仍是 A 的
   文件名。此时按 detail 提交，就会拿 B 当目标删掉 A 的图（同名图尤其危险）、或用 A 的
   选集去重建 B 的摘要：目标对了，内容却是别人的，filename 不能当归属证明。
   所以图库的归属必须单独登记（`state.galleryPersona`，只在 renderGallery 真正提交
   DOM 的那一刻更新），写操作要求"详情代次"与"图库归属"同时对得上本次目标；
   窗口期内的删除/选用/重建一律安全拒绝并提示重试，等 B 的图库落地后自然恢复。 */
function renderedGalleryTarget(action){
  const personaId=renderedPersonaTarget(action);
  if(!personaId)return '';
  if(state.galleryPersona!==personaId){
    notify(`图库还在刷新，本次${action}已取消，请稍后重试`,true);
    return '';
  }
  return personaId;
}
async function loadPersonaDetail(options){
  const personaId=String((options&&options.personaId)||state.current||'');
  if(!personaId)return;
  const request=beginPersonaRequest(personaId);
  closeLightbox();
  syncPersonaActions();
  notify('正在读取 Persona……');
  const result=await apiGet('detail',{persona_id:personaId});
  if(!personaRequestCurrent(request))return;
  if(!result.success)throw new Error(result.message||'读取失败');
  $('#persona-title').textContent=personaId;
  $('#persona-prompt').textContent=result.prompt||'空 prompt';
  $('#persona-summary').value=result.summary||'';
  updateSummaryCount();
  $('#summary-mode').textContent=result.summary?result.summary_manual?'手工覆写':'自动摘要':'';
  $('#rebuild').disabled=state.rebuilding;
  $('#upload').disabled=false;
  $('#save-summary').disabled=false;
  state.personaDetail={personaId,seq:request.seq,source:result.source||state.personaSources[personaId]};
  syncPersonaActions();
  await renderGallery(result.references||[],request);
  if(!personaRequestCurrent(request))return;
  notify('');
}
async function renderGallery(refs,request){
  const gallery=$('#gallery');
  const generation=request||beginPersonaRequest(state.current);
  if(!personaRequestCurrent(generation))return;
  // 并发获取服务端最长边 360px 的缩略图；整批落地前仍不得更换图库归属或选集。
  const cards=await Promise.all(refs.map(async ref=>{
    let preview;
    try{
      preview=await apiGet('preview',{persona_id:generation.personaId,filename:ref.name,size:'thumb'});
    }catch(error){
      preview=null;
    }
    const src=imageDataUrl(preview);
    const label=`<label class="reference-select"><input type="checkbox" data-reference="${attr(ref.name)}"><span>用于本次识图</span></label>`;
    const image=src
      ? `<button type="button" class="image-preview" data-preview-reference="${attr(ref.name)}" aria-label="查看参考图 ${attr(ref.name)}"><img src="${attr(src)}" alt=""></button>`
      : `<div class="preview-error">${escapeHtml((preview&&preview.message)||'预览请求失败')}</div>`;
    return `<div class="image-card">${label}${image}<button type="button" class="quiet-danger delete-reference" data-delete="${attr(ref.name)}">删除这张图</button></div>`;
  }));
  if(!personaRequestCurrent(generation))return;
  state.selectedReferences.clear();
  gallery.innerHTML=cards.length?cards.join(''):'<p class="empty">尚无参考图</p>';
  // 卡片与选集同时生效的那一刻才登记图库归属（包括空库）。
  state.galleryPersona=generation.personaId;
}
function readFile(file){return new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(String(reader.result).split(',')[1]);reader.onerror=reject;reader.readAsDataURL(file)})}
function sameFiles(current,expected){
  const now=[...(current||[])];
  if(now.length!==expected.length)return false;
  return now.every((file,index)=>file===expected[index]);
}
/* 上传参考图：**点击瞬间**锁定绑定目标与文件集。
   FileReader 是异步的（大图可能读几百毫秒），历史实现把 persona_id 留到读完之后才读
   state.current——读取期间切换 Persona 就会把 A 的图写进 B 的图库（v1.4.2 首要缺陷）。
   迟到的完成回调同样不得刷新/清空"已经不是它"的人格界面：只在目标未变时才清空文件
   选择并重载详情，否则只提示图落到了哪个人格下。 */
async function uploadReferences(){
  const personaId=state.current;
  if(!personaId){notify('请先选择 Persona',true);return}
  const input=$('#reference-files');
  const files=[...(input.files||[])];
  if(!files.length){notify('请先选择图片',true);return}
  const images=[];
  for(const file of files)images.push({mime_type:file.type||'',data:await readFile(file)});
  const r=await apiPost('upload',{persona_id:personaId,images});
  if(!r.success){notify(r.message||'上传失败',true);return}
  const stale=state.current!==personaId;
  if(!stale&&sameFiles(input.files,files))input.value='';
  notify(stale?`${r.message}（已绑定 Persona：${personaId}）`:r.message,false);
  if(!stale)await loadPersonaDetail();
}
function updateSummaryCount(){const area=$('#persona-summary');$('#summary-count').textContent=`${area.value.length} 字符`}
function setRebuildLoading(active){state.rebuilding=active;const button=$('#rebuild');button.disabled=active||!state.current;button.classList.toggle('is-loading',active);button.setAttribute('aria-busy',active?'true':'false');button.textContent=active?'正在重建…':'重建外观摘要'}

/* ---------------------------------------------------------------- 任务与大图预览 */
const TASK_STATE_LABELS={created:'已创建',queued:'排队中',preparing:'准备中',running:'生成中',succeeded:'成功',partial_success:'部分成功',failed:'失败',delivery_failed:'交付失败',no_output:'无可用输出',timed_out:'超时',cancelled:'已取消'};
let taskRequestSeq=0;
let lightboxRequestSeq=0;
function imageDataUrl(result){
  if(!result?.success)return '';
  const src=result.data_url||`data:${result.mime_type};base64,${result.base64_data||''}`;
  return /^data:image\/(?:png|jpe?g|webp|gif|bmp|avif);base64,[a-z0-9+/=]+$/i.test(src)?src:'';
}
function clearLightboxImage(){
  const image=$('#lightbox-image');
  image.hidden=true;
  image.removeAttribute('src');
  image.alt='';
}
function closeLightbox(){
  lightboxRequestSeq+=1;
  const dialog=$('#image-lightbox');
  if(!dialog?.open)return;
  dialog.close();
  clearLightboxImage();
}
async function openLightbox(endpoint,params,label,isCurrent=()=>true){
  const dialog=$('#image-lightbox');
  const status=$('#lightbox-status');
  const seq=++lightboxRequestSeq;
  $('#lightbox-title').textContent=label;
  clearLightboxImage();
  status.textContent='正在读取原图……';
  if(!dialog.open)dialog.showModal();
  const active=()=>seq===lightboxRequestSeq&&dialog.open&&isCurrent();
  try{
    const result=await apiGet(endpoint,{...params,size:'full'});
    if(!active())return;
    const src=imageDataUrl(result);
    if(!src){status.textContent=result.message||'原图不可用，请关闭后重试。';return}
    const image=$('#lightbox-image');
    image.alt=label;
    image.src=src;
    image.hidden=false;
    status.textContent='';
  }catch(error){
    if(active())status.textContent='读取原图失败，请关闭后重试。';
  }
}
function taskImageParams(item){return {task_id:item.task_id,name:item.output_name}}
function taskLabel(item){return `任务 ${String(item.task_id).slice(0,8)} 的结果图`}
function renderTask(item,index){
  const id=String(item.task_id||'');
  const stateLabel=Object.hasOwn(TASK_STATE_LABELS,item.state)?TASK_STATE_LABELS[item.state]:item.state||'未知';
  const kind=item.kind==='persona'?'Persona 图片':'通用绘图';
  const when=item.updated_at?new Date(item.updated_at*1000).toLocaleString('zh-CN'):'';
  const allocation=Object.entries(item.allocation||{}).map(([name,count])=>`${name} ${Number(count)||0}`).join('、');
  const errors=Array.isArray(item.errors)?item.errors.join(' / '):'';
  const thumbnail=item.output_name
    ? `<button type="button" class="image-preview task-thumb" data-task-preview="${index}" aria-label="查看${attr(taskLabel(item))}"><span>读取缩略图…</span></button>`
    : `<div class="task-thumb preview-error">无可预览结果</div>`;
  return `<article class="task-item">${thumbnail}<div class="task-info">
    <div class="task-head"><strong title="${attr(id)}">${escapeHtml(id.slice(0,8))}</strong><span class="pill" data-task-state="${attr(item.state||'')}">${escapeHtml(stateLabel)}</span></div>
    <p> ${escapeHtml(kind)} · 输入 ${Number(item.input_count)||0} 张 · 输出 ${Number(item.output_count)||0} 张${allocation?` · 参考图分配：${escapeHtml(allocation)}`:''}</p>
    ${when?`<p>${escapeHtml(when)}</p>`:''}${errors?`<p class="task-error">${escapeHtml(errors)}</p>`:''}
    </div></article>`;
}
async function loadTasks(){
  const seq=++taskRequestSeq;
  closeLightbox();
  const status=$('#task-status');
  const root=$('#task-list');
  root.innerHTML='';
  state.tasks=[];
  status.textContent='正在读取任务……';
  try{
    const result=await apiGet('tasks',{limit:30});
    if(seq!==taskRequestSeq)return;
    if(!result.success)throw new Error(result.message||'读取任务失败，请重试。');
    state.tasks=Array.isArray(result.tasks)?result.tasks.slice(0,30):[];
    status.textContent=state.tasks.length?`共 ${state.tasks.length} 条任务`:'还没有任务记录。';
    root.innerHTML=state.tasks.map(renderTask).join('');
    await Promise.all([...root.querySelectorAll('[data-task-preview]')].map(async button=>{
      const item=state.tasks[Number(button.dataset.taskPreview)];
      let preview;
      try{preview=await apiGet('task-image',{...taskImageParams(item),size:'thumb'})}catch(error){preview=null}
      if(seq!==taskRequestSeq)return;
      const src=imageDataUrl(preview);
      button.innerHTML=src?`<img src="${attr(src)}" alt="">`:'<span>缩略图不可用，查看原图</span>';
    }));
  }catch(error){
    if(seq===taskRequestSeq)status.textContent=error.message||'读取任务失败，请重试。';
  }
}

/* ---------------------------------------------------------------- 节点渲染 */
function chevron(){return '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="m6 9 6 6 6-6"/></svg>'}
function normalizeProvider(item){
  return {
    ...item,
    enabled:item.enabled!==false,
    thinking:String(item.thinking||''),
    thinking_carrier:String(item.thinking_carrier||'none'),
    base_url:String(item.base_url||''),
    // 保存时的地址快照：只有它和当前地址跨主机时，才要求重填密钥。
    base_url_saved:String(item.base_url||''),
    available_models:lineList(item.available_models),
    api_keys:[],
    clear_api_keys:false,
    isNew:item.isNew===true
  };
}
function providerBadges(item,index){
  const badges=[];
  if(item.primary)badges.push('<span class="badge badge-primary">主节点</span>');
  if(item.primary_disabled)badges.push('<span class="badge badge-warn">主节点已停用</span>');
  if(item.enabled===false)badges.push('<span class="badge badge-off">已停用</span>');
  if(item.complete===false)badges.push('<span class="badge badge-idle">配置不完整</span>');
  return badges.join('');
}
function providerMeta(item,index){
  const parts=[`顺序 ${index+1}`,catalogLabel(item.api_type||'')];
  if(item.model)parts.push(item.model);
  if(item.thinking)parts.push(`思考 ${thinkingLabel(item.thinking)}`);
  if(keysNeedReentry(item))parts.push('目标主机已变更');
  return parts.map(part=>escapeHtml(part)).join(' · ');
}
function switchAttrs(value,pending=false){
  return `role="switch" aria-checked="${Boolean(value)}" ${value?'checked':''} ${pending?'aria-disabled="true" aria-busy="true"':''}`;
}
function toggleKey(identity,field){return JSON.stringify([identity,field])}
function nodeToggleKey(item,field){return toggleKey(['provider',item.id],field)}
function groupToggleKey(payload,field){return toggleKey(['group',payload],field)}
function nodeToggleAttrs(item,field){
  const pending=item.isNew?null:state.pendingToggles.get(nodeToggleKey(item,field));
  return switchAttrs(pending?.value??item[field],Boolean(pending));
}
function isGroupToggle(field){return field&&(field.type==='bool'||field.control==='switch')}
function probeButtonLabel(item){return protocolOf(item.api_type).supports_model_probe===false?'测试连接':'测试连接并获取模型'}
function probeKindText(kind){return {idle:'尚未测试',pending:'正在测试…',success:'连接成功',error:'连接失败',unsupported:'不支持模型查询'}[kind]}
function probeResultMarkup(probe){
  const kind=probe?.kind||'idle';
  return `<p class="probe-status" role="status" aria-atomic="true" data-probe-status data-state="${kind}">
    <strong>${probeKindText(kind)}</strong> <span data-probe-elapsed ${Number.isFinite(probe?.elapsed)?'':'hidden'}>${Number.isFinite(probe?.elapsed)?`${probe.elapsed} ms`:''}</span>
    <span class="probe-message" ${probe?.message?'':'hidden'}>${escapeHtml(probe?.message||'')}</span>
  </p>`;
}
function probeRowsMarkup(item,probe){
  const filter=probe.filter.trim().toLowerCase();
  const models=probe.models.filter(model=>!filter||model.toLowerCase().includes(filter));
  const existing=new Set(lineList(item.available_models));
  return `<p class="probe-count" role="status">${filter?`${models.length} / `:''}${probe.models.length} 个模型</p>${models.length?`
    <ul class="probe-models">${models.map(model=>`<li data-probe-model="${attr(model)}"><code>${escapeHtml(model)}</code><div class="probe-model-actions">
      <button type="button" class="quiet-button" data-probe-use="${attr(model)}">设为主模型</button>
      <button type="button" class="quiet-button" data-probe-add="${attr(model)}" ${existing.has(model)?'aria-disabled="true"':''}>${existing.has(model)?'已在备用模型':'加入备用模型'}</button>
    </div></li>`).join('')}</ul>`:'<p class="hint">没有匹配的模型；可修改筛选词。</p>'}`;
}
function probeCandidatesMarkup(item,probe){
  if(probe?.kind!=='success')return '';
  if(!probe.models.length)return '<p class="hint probe-empty">本次未返回模型候选，可手动填写模型名称。</p>';
  return `<label class="probe-filter">筛选模型<input type="search" data-probe-filter value="${attr(probe.filter)}" placeholder="输入模型名称"></label>
    <div data-probe-rows>${probeRowsMarkup(item,probe)}</div>`;
}
function renderProbe(item,index){
  const probe=providerProbes.get(item);
  const busy=probe?.kind==='pending';
  const proxyBusy=state.pendingToggles.has(nodeToggleKey(item,'enable_proxy'));
  const supported=protocolOf(item.api_type).supports_model_probe!==false;
  return `<div class="node-probe" data-provider-probe>
    <div class="probe-head">
      <div><h4>连接与模型</h4><p class="hint" data-probe-help>${supported?'使用当前接口设置查询可用模型，不出图、不保存。':'当前接口不提供模型查询，可手动填写模型名称。'}</p></div>
      <button type="button" class="quiet-button" data-provider-test aria-controls="probe-result-${index}" aria-busy="${busy}" aria-disabled="${busy||proxyBusy}">${busy?'正在测试…':probeButtonLabel(item)}</button>
    </div>
    <div id="probe-result-${index}" data-probe-result>${probeResultMarkup(probe)}<div data-probe-candidates>${probeCandidatesMarkup(item,probe)}</div></div>
  </div>`;
}
function providerNode(item){
  const index=state.providers.indexOf(item);
  return index<0?null:$(`#provider-list [data-index="${index}"]`);
}
function showProbe(node,item){
  const button=node?.querySelector('[data-provider-test]');
  const status=node?.querySelector('[data-probe-status]');
  const candidates=node?.querySelector('[data-probe-candidates]');
  const help=node?.querySelector('[data-probe-help]');
  const probe=providerProbes.get(item);
  const kind=probe?.kind||'idle';
  const busy=kind==='pending';
  if(button){
    button.textContent=busy?'正在测试…':probeButtonLabel(item);
    button.setAttribute('aria-busy',String(busy));
    button.setAttribute('aria-disabled',String(busy||state.pendingToggles.has(nodeToggleKey(item,'enable_proxy'))));
  }
  if(status){
    status.dataset.state=kind;
    // Keep the live region and the test button mounted so focus and announcements survive.
    status.querySelector('strong').textContent=probeKindText(kind);
    const elapsed=status.querySelector('[data-probe-elapsed]');
    elapsed.hidden=!Number.isFinite(probe?.elapsed);
    elapsed.textContent=elapsed.hidden?'':`${probe.elapsed} ms`;
    const message=status.querySelector('.probe-message');
    message.hidden=!probe?.message;
    message.textContent=probe?.message||'';
  }
  if(help)help.textContent=protocolOf(item.api_type).supports_model_probe===false
    ?'当前接口不提供模型查询，可手动填写模型名称。':'使用当前接口设置查询可用模型，不出图、不保存。';
  if(candidates)candidates.innerHTML=probeCandidatesMarkup(item,probe);
}
function invalidateProbe(item,node){
  providerProbes.delete(item);
  showProbe(node,item);
}
function buildProbePayload(item){
  const payload={api_type:item.api_type,base_url:String(item.base_url||'').trim(),enable_proxy:Boolean(item.enable_proxy)};
  if(!item.isNew)payload.id=item.id;
  const keys=lineList(item.api_keys).filter(key=>key!==MASKED_SECRET);
  if(keys.length)payload.api_keys=keys;
  return payload;
}
async function testProvider(node,item){
  if(!item||providerWriteBusy()||state.pendingToggles.has(nodeToggleKey(item,'enable_proxy'))||providerProbes.get(item)?.kind==='pending')return;
  const payload=buildProbePayload(item);
  const supported=protocolOf(item.api_type).supports_model_probe!==false;
  const baseline=state.providerBaselines.get(item.id);
  let validation='';
  if(supported&&!payload.api_keys?.length&&item.api_keys_configured){
    if(item.clear_api_keys)validation='已勾选清空保存的 API Key；请取消清空或填写新 Key 后再测试。';
    else if(keysNeedReentry({...item,api_keys:[]})||(baseline&&baseline.api_type!==item.api_type)){
      validation='目标主机或接口类型已变更，请重新填写 API Key 后再测试。';
    }
  }
  if(validation){
    providerProbes.set(item,{kind:'error',message:validation});
    showProbe(node,item);
    return;
  }
  const pending={kind:'pending'};
  providerProbes.set(item,pending);
  showProbe(node,item);
  try{
    const result=await apiPost('providers/test',payload);
    const outcome=result.data??result;
    if(typeof outcome.success!=='boolean'||!Array.isArray(outcome.models)||!Number.isFinite(outcome.elapsed_ms)||outcome.elapsed_ms<0){
      throw new Error('测试接口响应无效，请重试。');
    }
    if(providerProbes.get(item)!==pending||!state.providers.includes(item))return;
    providerProbes.set(item,{
      kind:outcome.success?'success':outcome.code==='unsupported'?'unsupported':'error',
      message:outcome.message||'',elapsed:outcome.elapsed_ms,filter:'',
      models:outcome.success?[...new Set(lineList(outcome.models.filter(model=>typeof model==='string')))]:[]
    });
  }catch(error){
    if(providerProbes.get(item)!==pending||!state.providers.includes(item))return;
    providerProbes.set(item,{kind:'error',message:error.message||'测试连接失败，请重试。'});
  }
  showProbe(providerNode(item),item);
}
function updateProbeRows(node,item){
  const probe=providerProbes.get(item);
  const rows=node?.querySelector('[data-probe-rows]');
  if(rows&&probe?.kind==='success')rows.innerHTML=probeRowsMarkup(item,probe);
}
function syncProbeAddButtons(node,item){
  const existing=new Set(lineList(item.available_models));
  for(const button of node.querySelectorAll?.('[data-probe-add]')||[]){
    const added=existing.has(button.dataset.probeAdd);
    button.setAttribute('aria-disabled',String(added));
    button.textContent=added?'已在备用模型':'加入备用模型';
  }
}
function applyProbeModel(node,item,button,field){
  if(providerWriteBusy()||!item)return;
  const model=field==='model'?button.dataset.probeUse:button.dataset.probeAdd;
  if(!providerProbes.get(item)?.models?.includes(model))return;
  const target=node.querySelector(`[data-field="${field}"]`);
  if(!target||target.value===model&&field==='model')return;
  if(field==='model'){
    target.value=model;
  }else{
    const existing=lineList(item.available_models);
    if(existing.includes(model))return;
    target.value=[...new Set([...existing,model])].join('\n');
  }
  syncProviderField(target);
  notifyProvider(field==='model'?'已填入主模型，请保存配置。':'已加入备用模型，请保存配置。');
}
function renderNativeFields(item,index){
  if(item.api_type!=='astrbot_native')return '';
  const canPersist=item.isNew||state.providerBaselines.get(item.id)?.api_type==='astrbot_native';
  const options=state.chatProviders.map(p=>`<option value="${attr(p.id)}" ${p.id===item.astrbot_provider_id?'selected':''}>${escapeHtml(p.id)}${p.model?` · ${escapeHtml(p.model)}`:''}</option>`).join('');
  return `<label>原生 Provider<select data-field="astrbot_provider_id"><option value="">未选择</option>${options}</select><span class="hint">由 AstrBot 托管鉴权与地址，Base URL / API Key 可留空。</span></label>
  <label class="check-line"><input type="checkbox" data-field="stream" ${nodeToggleAttrs(item,'stream')} ${canPersist?'':'disabled'}> 流式输出（仅原生）${canPersist?'':'<span class="hint">请先保存接口类型，再切换流式输出。</span>'}</label>`;
}
function thinkingHint(item){
  const carrier=String(protocolOf(item.api_type).thinking||'none');
  return carrier==='none'
    ? '当前接口没有思考字段：此设置只保存、不发送，切换接口后仍保留。'
    : `保存后按 ${escapeHtml(item.api_type)} 协议${escapeHtml(thinkingCapText(carrier))}；留空 = 不发送。`;
}
function renderThinkingField(item){
  const options=thinkingValues().map(value=>`<option value="${attr(value)}" ${value===item.thinking?'selected':''}>${escapeHtml(thinkingLabel(value))}</option>`).join('');
  return `<label>思考控制<select data-field="thinking">${options}</select><span class="hint" data-thinking-hint>${thinkingHint(item)}</span></label>`;
}
function renderProtocolFields(item,index){
  const native=requiresProviderId(item.api_type);
  const urlDefault=defaultBaseUrl(item.api_type);
  const urlHint=native
    ? '原生服务由 AstrBot 托管地址与鉴权：这里不填地址、不需要 Key。'
    : urlDefault
      ? `默认 ${urlDefault}；切换接口只回填空地址或未手改的默认值，手填地址与出站代理保持不变。`
      : requiresBaseUrl(item.api_type)
        ? '该接口没有默认地址：请填完整的 POST 端点（插件不会猜测）。'
        : '该接口不需要地址。';
  const urlField=native
    ? `<p class="hint">原生服务不需要 Base URL（历史地址不会用于任何请求，切回 HTTP 协议时仍保留）。</p>`
    : `<label>接口地址（Base URL）<input data-field="base_url" value="${attr(item.base_url||'')}" placeholder="${attr(urlDefault||'https://…')}"><span class="hint">${escapeHtml(urlHint)}</span></label>`;
  const reentry=keysNeedReentry(item)
    ? `<p class="hint warn-line" data-key-reentry>目标主机已从「${escapeHtml(item.base_url_saved||'（未填）')}」改到「${escapeHtml(item.base_url||'')}」：请重新填写 API Key（或勾选清空）。服务端同样会拒绝把既有密钥发往新域。</p>`
    : '<p class="hint warn-line" data-key-reentry hidden></p>';
  return `${urlField}${reentry}${renderNativeFields(item,index)}`;
}
function renderProvider(item,index){
  const expanded=state.expanded.has(index);
  const primaryTouch=item.primary?'':'title="设置为主节点"';
  const toggleClass=item.primary?'active':item.complete?'complete':'incomplete';
  const keyHint=item.api_keys_configured?' · 已配置（留空 = 保留）':' · 未配置';
  const clearKeys=item.api_keys_configured?`<label class="check-line warn-line"><input type="checkbox" data-field="clear_api_keys" ${item.clear_api_keys?'checked':''}> 清空已保存的 API Key<span class="hint">保存前二次确认；HTTP 节点清空后会被停用，原生节点只清休眠 Key。</span></label>`:'';
  const rename=item.isNew?'':`<form class="node-rename" data-provider-rename="${index}">
    <label>新节点 ID<input name="new_id" required maxlength="128" autocomplete="off"></label>
    <button type="submit" class="quiet-button">仅改名</button>
    <p class="hint">先保存其他更改。此操作立即生效，只改 ID，不改接口地址或 API Key。</p>
  </form>`;
  const idField=item.isNew
    ? `<label>节点 ID<input data-field="id" value="${attr(item.id||'')}"><span class="hint">新增节点可连续键入；ID 需唯一。</span></label>`
    : `<label>节点 ID<input data-field="id" value="${attr(item.id||'')}" readonly aria-readonly="true"><span class="hint">已有节点的 ID 只读；如需改名，请使用下方的独立操作。</span></label>`;
  const apiOptions=(state.catalog.api_types||[]).map(entry=>`<option value="${attr(entry.value)}" ${entry.value===item.api_type?'selected':''}>${escapeHtml(entry.label||entry.value)}</option>`).join('');
  return `<article class="provider-node ${expanded?'expanded':''}" data-index="${index}" data-api-type="${attr(item.api_type||'')}">
    <div class="node-main">
      <button class="primary-toggle ${toggleClass}" data-primary="${index}" ${primaryTouch} aria-label="${item.primary?'主节点':'设置为主节点'}">${item.primary?'★':'●'}</button>
      <div class="node-title">
        <div class="provider-title-line"><strong>${escapeHtml(item.id)}</strong>${providerBadges(item,index)}</div>
        <div class="node-meta">${providerMeta(item,index)}</div>
      </div>
      <div class="node-controls">
        <label class="switch-label" title="停用后不参与任何调用，配置保留"><input type="checkbox" data-field="enabled" ${nodeToggleAttrs(item,'enabled')}> 启用</label>
        <button class="expand-button" data-expand="${index}" aria-expanded="${expanded}" aria-controls="node-fields-${index}" aria-label="${expanded?'收起节点配置':'展开节点配置'}">${chevron()}</button>
      </div>
    </div>
    <div class="node-fields" id="node-fields-${index}">
      <section class="node-section">
        <h4>基础</h4>
        <div class="field-grid">
          ${idField}
          <label>接口类型<select data-field="api_type">${apiOptions}</select><span class="hint">只翻译显示名；选项值仍是稳定的英文协议 ID，存量节点按原值读取与写回。</span></label>
          <div class="protocol-fields">${renderProtocolFields(item,index)}</div>
          <label>API Key（每行一个，节点内轮换）${escapeHtml(keyHint)}<textarea rows="3" data-field="api_keys" placeholder="留空 = 保留已保存的 Key" spellcheck="false"></textarea></label>
          ${clearKeys}
          <label class="check-line"><input type="checkbox" data-field="enable_proxy" ${nodeToggleAttrs(item,'enable_proxy')}> 走插件出站代理</label>
        </div>
        ${rename}
      </section>
      <section class="node-section">
        <h4>模型与调用</h4>
        ${renderProbe(item,index)}
        <div class="field-grid">
          <label>主模型<input data-field="model" value="${attr(item.model||'')}" placeholder="留空 = 服务端默认"></label>
          <label>备用模型（每行一个）<textarea rows="3" data-field="available_models">${escapeHtml((item.available_models||[]).join('\n'))}</textarea></label>
          <label>回退顺序（小者先试）<input type="number" step="1" data-field="fallback_order" value="${Math.trunc(Number(item.fallback_order)||0)}"></label>
          <label>单次超时（秒）<input type="number" min="10" step="1" data-field="timeout" value="${Number(item.timeout)||180}"></label>
          <label>参考图上限（0 = 不限）<input type="number" min="0" step="1" data-field="reference_image_limit" value="${Math.max(0,Number(item.reference_image_limit)||0)}"></label>
          <label>默认尺寸<input data-field="default_size" value="${attr(item.default_size||'')}" placeholder="1024x1024；留空 = 不发送"><span class="hint">仅当调用级参数里没有 size 时兜底；不会被节点级参数覆盖。</span></label>
        </div>
      </section>
      <details class="node-advanced">
        <summary>思考控制（一次性参数请在调用时传）</summary>
        <p class="hint">节点级自定义参数（custom_params）已在 v1.4.3 退役：这里没有原文框、没有结构化控件，也不会写回配置；旧客户端若仍提交，服务端会明确拒绝而不是静默忽略。</p>
        <div class="field-grid">
          ${renderThinkingField(item)}
        </div>
      </details>
      <div class="node-delete"><button type="button" class="quiet-danger" data-provider-delete="${index}">删除节点</button></div>
    </div>
  </article>`;
}
function renderProviders(){
  const root=$('#provider-list');
  if(!state.providers.length){
    root.innerHTML='<p class="empty">尚未添加图片生成节点。</p>';
  }else{
    root.innerHTML=state.providers.map((item,index)=>renderProvider(item,index)).join('');
    // Pending keys stay in input properties, never in interpolated HTML or server snapshots.
    state.providers.forEach((item,index)=>{
      const input=root.querySelector?.(`[data-index="${index}"] [data-field="api_keys"]`);
      if(input)input.value=item.apiKeyInput??lineList(item.api_keys).join('\n');
    });
  }
  renderProviderSummary();
  renderWarnings();
}
function renderProviderSummary(){
  const summary=$('#provider-summary');
  if(!state.providers.length){
    summary.innerHTML='<p class="summary-empty">尚未添加图片生成节点，提交绘图会被拒绝。</p>';
  }else if(!state.primary){
    summary.innerHTML='<p class="summary-error">没有可用的绘图节点（全部停用或配置不完整），提交绘图会被拒绝。</p>';
  }else if(state.storedPrimary&&state.storedPrimaryNode!==state.primary){
    summary.innerHTML=`<p class="summary-warn">存储主节点「${escapeHtml(state.storedPrimary)}」已停用或配置不完整，当前生效：「${escapeHtml(state.primary)}」。</p>`;
  }else{
    summary.innerHTML=`<p class="summary-ok">当前主节点：「${escapeHtml(state.primary)}」；其余启用节点按回退顺序尝试。</p>`;
  }
}
function renderWarnings(){
  const root=$('#provider-warnings');
  const warnings=state.warnings||[];
  const bindings=state.bindings||{};
  const labels={registered:'凭据绑定已登记',forgotten:'凭据绑定已清除',absent:'原无凭据绑定',
    unpersisted:'凭据绑定未落盘',unforgotten:'凭据绑定未清除',unreadable:'凭据绑定不可读取'};
  const lines=Object.entries(labels).flatMap(([key,label])=>
    Array.isArray(bindings[key])&&bindings[key].length?[`${label}：${bindings[key].join('、')}`]:[]);
  if(bindings.state==='renamed')lines.unshift('凭据绑定已随节点改名迁移');
  if(bindings.state==='absent')lines.unshift('原节点无凭据绑定需要迁移');
  const items=warnings.map(item=>`<li>${escapeHtml(item.message||item.code||'')}</li>`).join('');
  const receipt=lines.map(line=>`<li>${escapeHtml(line)}</li>`).join('');
  root.innerHTML=(warnings.length?`<div class="warning-box"><strong>保存成功，但有 ${warnings.length} 条提示</strong><ul>${items}</ul></div>`:'')+
    (receipt?`<div class="binding-receipt"><strong>凭据绑定回执</strong><ul>${receipt}</ul></div>`:'');
}

/* ---------------------------------------------------------------- 配置组（数据驱动，字段来自 catalog.groups） */
// 组值一律按 catalog 的 payload 键存放：新增组不需要改这里，也不需要再写字段表。
function groupState(payload){return state.groupValues[payload]||{}}
function groupControl(payload,field){
  return [...($('#config-groups').querySelectorAll?.('[data-payload]')||[])]
    .find(card=>card.dataset.payload===payload)?.querySelector(`[data-group-field="${attr(field)}"]`);
}
function groupBlocked(group){
  const depends=group.depends_on;
  if(!depends)return false;
  const source=groupState(depends.payload)||{};
  return !Boolean(source[depends.field]);
}
function groupDerived(values){
  // 百度合组的派生提示只读快照给出的派生值：共享上限与两级各自的实际可用 MB，
  // 以及“两把 Key 是否成对”，绝不回显密钥本身。
  if(!values||values.shared_image_mb===undefined)return '';
  const shared=Number(values.shared_image_mb)||0;
  const enhance=Number(values.enhance_image_mb)||0;
  const upscale=Number(values.upscale_image_mb)||0;
  const keys=values.configured?'两把 Key 已配置':'两把 Key 未配置完整（未成对时不会发起任何百度请求）';
  return `<p class="hint group-derived">共享上限 ${shared} MB（1 MB = 1,048,576 B）· 增强最多 ${enhance} MB · 无损放大最多 ${upscale} MB · ${escapeHtml(keys)}。</p>`;
}
function groupCard(group){
  const values=groupState(group.payload)||{};
  const blocked=groupBlocked(group);
  const fields=(group.fields||[]).map(field=>renderGroupField(group,field,values[field.key],blocked)).join('');
  const defaultOff=(group.fields||[]).some(field=>field.key==='enable'&&field.default===false);
  const vision=group.extra_control==='vision_provider_select'?renderFallbackVision():'';
  const dependency=group.depends_on?`<p class="group-dependency" ${blocked?'':'hidden'}>${escapeHtml(group.depends_on.message||'依赖未满足，实验功能不会生效。')}</p>`:'';
  const body=fields||vision?`<div class="field-grid group-fields${blocked?' is-blocked':''}">${fields}${vision}</div>`:'<p class="hint">该组暂不提供控件；后端默认关闭，不会产生任何调用。</p>';
  return `<article class="card config-card${blocked?' is-blocked':''}" data-group="${attr(group.key)}" data-payload="${attr(group.payload)}">
    <div class="card-title"><div><h3>${escapeHtml(group.label)}${defaultOff?' <span class="pill">默认关闭</span>':''}</h3><p>${escapeHtml(group.description||'')}</p></div></div>
    ${dependency}
    ${body}
    ${groupDerived(values)}
  </article>`;
}
function renderGroupField(group,field,value,blocked=false){
  const label=escapeHtml(field.label||field.key);
  const help=field.help?`<span class="hint">${escapeHtml(field.help)}</span>`:'';
  const data=`data-group-field="${attr(field.key)}"`;
  const disabled=blocked?'disabled':'';
  if(isGroupToggle(field)){
    const pending=state.pendingToggles.get(groupToggleKey(group.payload,field.key));
    return `<label class="check-line">${label}<input type="checkbox" ${data} ${switchAttrs(pending?.value??value??field.default,Boolean(pending))} ${disabled}>${help}</label>`;
  }
  if(field.secret){
    // 密钥永不回显：快照只给“是否已配置”，输入框永远从空开始；留空 = 保留，勾选 = 清除。
    const values=groupState(group.payload)||{};
    const configured=Boolean(values[`${field.key}_configured`]);
    const clearKey=`clear_${field.key}`;
    return `<label>${label}<input type="password" autocomplete="new-password" ${data} value="" placeholder="${configured?'已配置：留空 = 保留，输入新值 = 替换':'未配置'}" ${disabled}>${help}<span class="hint">${configured?'已保存的密钥不会出现在页面、快照或日志里。':''}</span></label>
    <label class="check-line warn-line"><input type="checkbox" data-group-clear="${attr(field.key)}" ${values[clearKey]?'checked':''} ${disabled}> 清除已保存的${label}</label>`;
  }
  if(field.control==='textarea'){
    const placeholder=field.default_prompt?'留空 = 使用插件内置默认识图提示词':(field.placeholder||'');
    return `<label class="wide">${label}<textarea rows="4" ${data} ${field.max_length?`maxlength="${attr(field.max_length)}"`:''} ${disabled} placeholder="${attr(placeholder)}">${escapeHtml(value??'')}</textarea>${help}</label>`;
  }
  if(field.control==='select'){
    const options=(field.options||[]).map(option=>`<option value="${attr(option)}" ${String(option)===String(value??'')?'selected':''}>${escapeHtml(optionLabel(option))}</option>`).join('');
    return `<label>${label}<select ${data} ${disabled}>${options}</select>${help}</label>`;
  }
  if(field.type==='int'||field.type==='float'){
    const attrs=[field.min!=null?`min="${attr(field.min)}"`:'',field.max!=null?`max="${attr(field.max)}"`:''].filter(Boolean).join(' ');
    return `<label>${label}<input type="number" step="${field.type==='int'?'1':'any'}" ${attrs} ${data} value="${attr(value??'')}" ${disabled}>${help}</label>`;
  }
  return `<label>${label}<input ${data} value="${attr(value??'')}" ${disabled}>${help}</label>`;
}
function renderFallbackVision(){
  const options=state.chatProviders.map(item=>`<option value="${attr(item.id)}" ${item.id===state.visionProviderId?'selected':''}>${escapeHtml(item.id)}${item.model?` · ${escapeHtml(item.model)}`:''}</option>`).join('');
  return `<label>识图 Provider（降级依赖）<select data-fallback-vision><option value="">未配置</option>${options}</select><span class="hint" data-fallback-vision-hint>${fallbackVisionHint()}</span></label>`;
}
function fallbackVisionHint(){
  const ready=state.chatProviders.some(item=>item.id===state.visionProviderId);
  return ready?'已配置；为空时降级不会发生（只记一条警告）。':'未配置识图 Provider，即使开启降级也不会发生。';
}
function syncVisionProvider(id){
  state.visionProviderId=id;
  $('#vision-provider').value=id;
  const select=$('[data-fallback-vision]');
  const hint=$('[data-fallback-vision-hint]');
  if(select)select.value=id;
  if(hint)hint.textContent=fallbackVisionHint();
  setDirty(true);
}
function renderGroups(){
  const root=$('#config-groups');
  const groups=Array.isArray(state.catalog.groups)?state.catalog.groups:[];
  if(!groups.length){root.innerHTML='';return}
  root.innerHTML=`<div class="groups-head"><h2>插件配置</h2><p>参考图与成品图：压缩、降级与百度增强。压缩只作用于出站副本；文字降级仅在节点明确拒绝参考图时重试。百度先增强，再按配置无损放大；共用凭据，任一级失败都保留上一级产物。</p></div>${groups.map(groupCard).join('')}`;
  for(const input of root.querySelectorAll?.('input[type="password"][data-group-field]')||[]){
    input.value=groupState(input.closest('[data-payload]').dataset.payload)[input.dataset.groupField]||'';
  }
}

function refreshGroupDependencies(){
  const groups=state.catalog.groups||[];
  for(const card of $('#config-groups').querySelectorAll?.('[data-payload]')||[]){
    const group=groups.find(item=>item.payload===card.dataset.payload);
    if(!group?.depends_on)continue;
    const blocked=groupBlocked(group);
    card.classList.toggle('is-blocked',blocked);
    const fields=card.querySelector('.group-fields');
    fields?.classList.toggle('is-blocked',blocked);
    const hint=card.querySelector('.group-dependency');
    if(hint)hint.hidden=!blocked;
    for(const input of fields?.querySelectorAll('[data-group-field], [data-group-clear]')||[])input.disabled=blocked;
  }
}
function refreshProviderHeader(node,item,index){
  const title=node?.querySelector('.provider-title-line');
  if(title)title.innerHTML=`<strong>${escapeHtml(item.id||'（未命名）')}</strong>${providerBadges(item,index)}`;
  const meta=node?.querySelector('.node-meta');
  if(meta)meta.innerHTML=providerMeta(item,index);
  const toggle=node?.querySelector('[data-primary]');
  if(toggle){
    toggle.className=`primary-toggle ${item.primary?'active':item.complete?'complete':'incomplete'}`;
    toggle.textContent=item.primary?'★':'●';
    toggle.setAttribute('aria-label',item.primary?'主节点':'设置为主节点');
    toggle.title=item.primary?'':'设置为主节点';
  }
}
function refreshSavedPrimary(){
  if(state.primaryChosen)return;
  // Provider toggles return one value, not a replacement snapshot. Derive effective
  // primary from the saved rows without letting an unsaved address/model rewrite it.
  const available=state.providers.filter(item=>{
    const stored=state.providerBaselines.get(item.id);
    return !item.isNew&&stored?.enabled&&stored.complete;
  });
  const next=available.find(item=>item.id===state.storedPrimaryNode)||available.sort((left,right)=>
    Number(state.providerBaselines.get(left.id).fallback_order||0)-Number(state.providerBaselines.get(right.id).fallback_order||0))[0];
  state.primary=next?.id||'';
  state.providers.forEach((item,index)=>{
    item.primary=item===next;
    item.primary_disabled=Boolean(state.storedPrimaryNode&&item.id===state.storedPrimaryNode&&item!==next);
    refreshProviderHeader(providerNode(item),item,index);
  });
  renderProviderSummary();
}
function syncSwitch(target,value,pending){
  if(!target)return;
  target.checked=value;
  target.setAttribute('aria-checked',String(value));
  target.setAttribute('aria-disabled',String(pending));
  target.setAttribute('aria-busy',String(pending));
}
async function commitToggle({key,body,baseline,readTarget,apply,onPending}){
  const previous=Boolean(baseline[body.field]);
  const active=state.pendingToggles.get(key);
  if(active||providerWriteBusy()||previous===body.value){
    syncSwitch(readTarget(),active?.value??previous,Boolean(active));
    return;
  }
  state.pendingToggles.set(key,{value:body.value});
  syncSwitch(readTarget(),body.value,true);
  onPending?.();
  setDirty(state.dirty);
  let value=previous;
  try{
    const result=await apiPost('providers/toggle',body);
    const receipt=result.data??result;
    if(receipt.success!==true)throw new Error(receipt.message||'开关保存失败，请重试。');
    if(receipt.field!==body.field||typeof receipt.value!=='boolean')throw new Error('开关回执无效，请刷新核对。');
    value=receipt.value;
    baseline[body.field]=value;
    apply(value);
    notifyProvider(receipt.message&&receipt.message!=='ok'?receipt.message:'开关已保存。');
  }catch(error){
    notifyProvider(error.message||'开关保存失败，请重试。',true);
  }finally{
    state.pendingToggles.delete(key);
    syncSwitch(readTarget(),value,false);
    onPending?.();
    setDirty(state.dirty);
  }
}
function toggleProviderField(target){
  const node=target.closest('.provider-node');
  const item=state.providers[Number(node?.dataset.index)];
  if(!item||target.disabled)return;
  const field=target.dataset.field;
  if(item.isNew){
    syncProviderField(target);
    syncSwitch(target,Boolean(item[field]),false);
    if(field==='enabled')refreshProviderHeader(node,item,Number(node.dataset.index));
    return;
  }
  const baseline=state.providerBaselines.get(item.id);
  if(!baseline){syncSwitch(target,Boolean(item[field]),false);return}
  if(field==='enable_proxy'&&Boolean(target.checked)!==Boolean(item[field]))invalidateProbe(item,node);
  return commitToggle({
    key:nodeToggleKey(item,field),body:{id:item.id,field,value:Boolean(target.checked)},baseline,
    readTarget:()=>providerNode(item)?.querySelector(`[data-field="${field}"]`)||target,
    onPending:field==='enable_proxy'?()=>showProbe(providerNode(item),item):null,
    apply:value=>{
      item[field]=value;
      if(field==='enable_proxy')invalidateProbe(item,providerNode(item));
      if(field==='enabled'){
        if(state.primaryChosen)refreshProviderHeader(providerNode(item),item,state.providers.indexOf(item));
        else refreshSavedPrimary();
      }
    }
  });
}
function toggleGroupField(target){
  const payload=target.closest('[data-payload]')?.dataset.payload;
  const group=(state.catalog.groups||[]).find(item=>item.payload===payload);
  const field=group?.fields?.find(item=>item.key===target.dataset.groupField);
  const baseline=state.groupBaselines.get(payload);
  if(!isGroupToggle(field)||!baseline)return;
  if(groupBlocked(group)){syncSwitch(target,Boolean(baseline[field.key]),false);return}
  return commitToggle({
    key:groupToggleKey(payload,field.key),body:{group:payload,field:field.key,value:Boolean(target.checked)},baseline,
    readTarget:()=>groupControl(payload,field.key)||target,
    apply:value=>{
      groupState(payload)[field.key]=value;
      refreshGroupDependencies();
    }
  });
}

/* ---------------------------------------------------------------- 节点同步与保存 */
function syncProviderField(target){
  if(providerWriteBusy())return;
  const node=target.closest('.provider-node');
  if(!node)return;
  const index=Number(node.dataset.index);
  const item=state.providers[index];
  if(!item)return;
  const field=target.dataset.field;
  const before=item[field];
  const oldId=item.id;
  let value=target.type==='checkbox'?Boolean(target.checked):target.value;
  if(['available_models','api_keys'].includes(field))value=lineList(target.value);
  else if(field==='clear_api_keys')value=Boolean(target.checked);
  else if(field==='id')value=String(target.value).trim();
  else if(['reference_image_limit','timeout','fallback_order'].includes(field))value=target.value===''?0:Number(target.value);
  if(field==='id'&&!item.isNew){notify('已有节点的 ID 只读：如需换名，请新增节点并显式删除旧节点',true);return}
  if(field==='api_type'){
    // 切换协议只回填「空地址」或「未手改的上一协议默认地址」；手填地址、代理地址一律不动，
    // 原生/自定义接口的默认地址为空串（不会猜）。
    const previousDefault=defaultBaseUrl(item.api_type);
    const currentUrl=String(item.base_url||'').trim();
    if(!currentUrl||(previousDefault&&currentUrl===previousDefault))item.base_url=defaultBaseUrl(value);
  }
  item[field]=value;
  if(field==='api_keys')item.apiKeyInput=target.value;
  const changed=Array.isArray(value)?JSON.stringify(value)!==JSON.stringify(before):value!==before;
  if(changed&&['api_type','base_url','api_keys','enable_proxy','clear_api_keys','astrbot_provider_id'].includes(field))invalidateProbe(item,node);
  if(field==='id'){
    if(state.primary===oldId)state.primary=item.id;
    // FF-07：只改标题，不替换正在输入的 input（否则连续键入会丢字符与光标）。
    const title=node.querySelector('.provider-title-line strong');
    if(title)title.textContent=item.id||'（未命名）';
  }
  item.complete=providerComplete(item);
  setDirty(true);
  if(field==='api_type'){
    node.dataset.apiType=item.api_type;
    const fields=node.querySelector('.protocol-fields');
    if(fields)fields.innerHTML=renderProtocolFields(item,index);
    const thinking=node.querySelector('[data-thinking-hint]');
    if(thinking)thinking.innerHTML=thinkingHint(item);
  }
  const reentry=node.querySelector('[data-key-reentry]');
  if(reentry){
    reentry.hidden=!keysNeedReentry(item);
    reentry.textContent=reentry.hidden?'':`目标主机已从「${item.base_url_saved}」改到「${item.base_url}」：请重新填写 API Key（或勾选清空）。`;
  }
  if(['api_type','enabled','astrbot_provider_id','thinking','base_url','api_keys','clear_api_keys','model'].includes(field))refreshProviderHeader(node,item,index);
  if(field==='available_models')syncProbeAddButtons(node,item);
}
function syncGroupField(target){
  if(providerWriteBusy())return;
  const card=target.closest('[data-payload]');
  if(!card)return;
  const payload=card.dataset.payload;
  const values=groupState(payload);
  const clearFlag=target.dataset.groupClear;
  if(clearFlag){
    values[`clear_${clearFlag}`]=Boolean(target.checked);
    if(target.checked)values[clearFlag]='';
    const input=groupControl(payload,clearFlag);
    if(input&&target.checked)input.value='';
    setDirty(true);
    return;
  }
  const fieldKey=target.dataset.groupField;
  const group=(state.catalog.groups||[]).find(item=>item.payload===payload);
  const field=group?(group.fields||[]).find(item=>item.key===fieldKey):null;
  let value=target.type==='checkbox'?Boolean(target.checked):target.value;
  if(field&&field.secret){
    // 密钥只进内存待提交，不进 DOM 回显；非空输入会自动撤销“清除”勾选。
    values[fieldKey]=String(value||'');
    if(String(value||'')){
      values[`clear_${fieldKey}`]=false;
      const clear=card.querySelector?.(`[data-group-clear="${attr(fieldKey)}"]`);
      if(clear)clear.checked=false;
    }
    setDirty(true);
    return;
  }
  if(field&&(field.type==='int'||field.type==='float')){
    // 清空数字框不等于“改成 0”：保留已存值并回填显示，避免把 max_edge=0 这类合法值
    // 与“没填”混为一谈，也避免一次误删把目标体积写成 0。
    if(target.value===''){
      const stored=values[fieldKey];
      const fallbackValue=stored===undefined||stored===null?(field.default??0):stored;
      target.value=String(fallbackValue);
      value=fallbackValue;
    }else{
      value=Number(target.value);
      if(field.type==='int')value=Math.trunc(value);
      if(!Number.isFinite(value))value=field.default??0;
    }
  }
  values[fieldKey]=value;
  if(target.type==='checkbox')target.setAttribute('aria-checked',String(Boolean(target.checked)));
  setDirty(true);
  if(fieldKey==='enable'||(field&&field.control==='provider_select'))refreshGroupDependencies();
}
function buildProviderPayload(){
  const payload={
    optimizer_provider_id:state.optimizerProviderId,
    vision_provider_id:state.visionProviderId,
    providers:state.providers.map(item=>{
      const entry={
        id:item.id,
        api_type:item.api_type,
        enabled:item.enabled!==false,
        base_url:item.base_url||'',
        api_keys:lineList(item.api_keys),
        model:item.model||'',
        available_models:lineList(item.available_models),
        reference_image_limit:Math.max(0,Math.trunc(Number(item.reference_image_limit)||0)),
        default_size:item.default_size||'',
        timeout:Math.max(10,Math.trunc(Number(item.timeout)||180)),
        astrbot_provider_id:item.api_type==='astrbot_native'?String(item.astrbot_provider_id||''):'',
        stream:item.api_type==='astrbot_native'?Boolean(item.stream):false,
        enable_proxy:Boolean(item.enable_proxy),
        fallback_order:Math.trunc(Number(item.fallback_order)||0),
        thinking:String(item.thinking||'')
      };
      if(item.clear_api_keys)entry.clear_api_keys=true;
      return entry;
    })
  };
  // FF-01：只有用户明确点选主节点时才提交 primary_provider_id；
  // 启停、改参数等普通保存省略该项，后端保留存储主节点，避免把“当前生效”误存为“已选”。
  if(state.primaryChosen)payload.primary_provider_id=state.primary;
  // FF-03：删除必须是显式名单；只提交旧快照中存在、当前列表已不存在的 ID。
  const originalIds=state.originalIds instanceof Set?state.originalIds:new Set();
  const currentIds=state.providers.map(item=>String(item.id||'').trim()).filter(Boolean);
  const deletedIds=[...originalIds].filter(id=>!currentIds.includes(id));
  if(deletedIds.length)payload.deleted_provider_ids=deletedIds;
  for(const group of (state.catalog.groups||[])){
    // 只提交 catalog 字段表里声明的键：后端快照附带的只读派生字段
    // （如识图 Provider 及其可用性）不会回流成配置值，新组也不需要改这里。
    const values={};
    const current=groupState(group.payload)||{};
    for(const field of (group.fields||[])){
      if(field.secret){
        // 空串 = 保留已保存值；占位符永不提交；真实新值才会被后端替换。
        const raw=current[field.key];
        values[field.key]=typeof raw==='string'&&raw!==MASKED_SECRET?raw:'';
        values[`clear_${field.key}`]=Boolean(current[`clear_${field.key}`]);
      }else values[field.key]=current[field.key];
    }
    payload[group.payload]=values;
  }
  return payload;
}
function pendingClearNodes(){return state.providers.filter(item=>item.clear_api_keys&&item.api_keys_configured)}
function cancelClearFlags(){
  for(const item of state.providers){
    if(!item.clear_api_keys)continue;
    const node=providerNode(item);
    const control=node?.querySelector('[data-field="clear_api_keys"]');
    if(control){
      control.checked=false;
      syncProviderField(control);
    }else item.clear_api_keys=false;
  }
}
function clearConfirmMessage(nodes){
  // FF-R2-01：确认文案必须区分 HTTP 与 native —— 前者清空后会被强制停用，
  // 后者只清休眠的 HTTP key，原生鉴权、节点启停与流式设置都不变。
  const http=nodes.filter(item=>item.api_type!=='astrbot_native').map(item=>item.id);
  const native=nodes.filter(item=>item.api_type==='astrbot_native').map(item=>item.id);
  const lines=[];
  if(http.length)lines.push(`HTTP 节点（${http.join('、')}）：将清空已保存的 API Key，并由服务端强制停用该节点；停用后无法发起调用。`);
  if(native.length)lines.push(`原生节点（${native.join('、')}）：只清空休眠的 HTTP API Key；原生 Provider 鉴权、节点启停与流式设置保持不变。`);
  return `${lines.join('\n')}\n\n清空后不可恢复，确认继续？`;
}
async function saveProviderConfig(initiator){
  if(providerWriteBusy()||state.pendingToggles.size)return;
  if(state.providers.some(item=>item.isNew&&state.originalIds.has(item.id))){
    notifyProvider('新节点不能使用待删除的 ID，请先保存删除或使用其他 ID',true);return;
  }
  // FF-R2-01：确认后保留 clear_api_keys 到 POST；成功回包前不本地清空/改启停。
  // 取消则复位临时标志并零 POST。
  const clearing=pendingClearNodes();
  if(clearing.length){
    state.providerConfirming=true;
    setDirty(state.dirty);
    let accepted;
    try{accepted=await confirmAction(clearConfirmMessage(clearing),'确认清空')}
    finally{state.providerConfirming=false;setDirty(state.dirty)}
    if(!accepted){
      cancelClearFlags();
      notifyProvider('已取消清空密钥；未发送任何清空请求');
      return;
    }
  }
  const reentry=state.providers.filter(item=>keysNeedReentry(item)&&!lineList(item.api_keys).length&&!item.clear_api_keys);
  if(reentry.length){
    notifyProvider(`节点「${reentry.map(item=>item.id).join('、')}」的目标主机已变更：请重新填写 API Key（或勾选清空）后再保存；不会把既有密钥发往新主机`,true);
    return;
  }
  const wasFocused=initiator&&initiator===document.activeElement;
  const editable=$('#provider-editor');
  state.providerSaving=true;
  if(editable)editable.inert=true;
  setDirty(state.dirty);
  try{
    const result=await apiPost('providers/save',buildProviderPayload());
    if(!result.success){notifyProvider(result.message||'保存失败',true);return}
    applyProviderReceipt(result);
    setDirty(false);
    const warningCount=state.warnings.length;
    notifyProvider(warningCount?`节点配置已保存（${warningCount} 条提示见下方）`:'节点配置已保存');
    renderWarnings();
  }finally{
    state.providerSaving=false;
    if(editable)editable.inert=false;
    setDirty(state.dirty);
    if(wasFocused&&!state.dirty&&(document.activeElement===document.body||document.activeElement===initiator)){
      (initiator.dataset.providerSave!==undefined?$('#provider-save-state'):$('#notice'))?.focus({preventScroll:true});
    }
  }
}
async function removeProvider(index){
  const item=state.providers[index];
  if(!item||providerWriteBusy())return;
  if(!item.isNew&&!await confirmAction(`将节点「${item.id}」标记为删除？点击“保存配置”后才会删除。`))return;
  if(providerWriteBusy()||state.providers[index]!==item)return;
  state.providers.splice(index,1);
  state.expanded=new Set([...state.expanded].filter(i=>i!==index).map(i=>i>index?i-1:i));
  if(state.primary===item.id){
    const available=state.providers.filter(node=>node.enabled&&node.complete);
    const next=available.find(node=>node.id===state.storedPrimaryNode)
      ||available.sort((a,b)=>(Number(a.fallback_order)||0)-(Number(b.fallback_order)||0))[0];
    state.primary=next?.id||'';
    // 只有删除了存储主节点或用户已明确选择的主节点，才提交替代项；
    // 仅删除临时生效的回退节点时，保留停用的存储主节点以便日后恢复。
    state.primaryChosen=state.primaryChosen||state.storedPrimaryNode===item.id;
    for(const node of state.providers)node.primary=node===next;
  }
  setDirty(true);
  renderProviders();
  notify(item.isNew?'已移除尚未保存的节点':'已标记删除，请保存配置');
}
async function renameProvider(index,rawId){
  const item=state.providers[index];
  if(!item||item.isNew||providerWriteBusy())return;
  if(state.pendingToggles.size){notifyProvider('正在保存开关，请稍候再改名。',true);return}
  if(state.dirty){notify('请先保存其他配置更改，再单独改名',true);return}
  const newId=String(rawId||'').trim();
  if(!newId||[...newId].length>128||/[\\/\x00-\x1f\x7f-\x9f]/.test(newId)){
    notify('新节点 ID 需为 1–128 字符，不能含斜线、反斜线或控制字符',true);return;
  }
  if(state.providers.some(entry=>entry.id===newId)){notify('新节点 ID 与已有节点相同',true);return}
  const panel=$('#tab-providers');
  state.providerRenaming=true;
  if(panel)panel.inert=true;
  setDirty(false);
  try{
    // 改名绝不通过 providers/save 或提交 Key/URL：只有服务端能迁移已保存的凭据绑定。
    const r=await apiPost('providers/rename',{id:item.id,new_id:newId});
    if(!r.success){notify(r.message||'节点改名失败',true);return}
    applyProviderReceipt(r);
    notify(r.message||`节点已改名为「${newId}」`);
  }finally{
    if(panel)panel.inert=false;
    state.providerRenaming=false;
    setDirty(state.dirty);
  }
}

/* ---------------------------------------------------------------- 快照应用与加载 */
function renderChatProviderOptions(items){
  const options=['<option value="">留空</option>',...items.map(item=>`<option value="${attr(item.id)}">${escapeHtml(item.id)}${item.model?` · ${escapeHtml(item.model)}`:''}</option>`)].join('');
  $('#optimizer-provider').innerHTML=options;
  $('#vision-provider').innerHTML=options;
  $('#optimizer-provider').value=state.optimizerProviderId;
  $('#vision-provider').value=state.visionProviderId;
}
function applySnapshot(result){
  state.providers=Array.isArray(result.providers)?result.providers.map(normalizeProvider):[];
  state.providerBaselines=new Map(state.providers.map(item=>[item.id,{
    api_type:item.api_type,enabled:item.enabled,enable_proxy:Boolean(item.enable_proxy),stream:Boolean(item.stream),
    complete:item.complete,fallback_order:item.fallback_order
  }]));
  state.primary=result.primary_provider_id||'';
  state.storedPrimary=result.stored_primary_provider_id||'';
  state.storedPrimaryNode=result.stored_primary_node_id||state.storedPrimary;
  state.originalPrimary=state.storedPrimary;
  state.originalIds=new Set(state.providers.map(item=>item.id));
  state.primaryChosen=false;
  state.catalog=result.catalog||{version:1,api_types:[],groups:[],thinking_values:[],thinking_labels:{}};
  state.groupValues={};
  state.groupBaselines=new Map();
  for(const group of (state.catalog.groups||[])){
    const raw=result[group.payload];
    const values=raw&&typeof raw==='object'?{...raw}:{};
    const toggles={};
    for(const field of (group.fields||[])){
      if(isGroupToggle(field)){
        values[field.key]=Boolean(values[field.key]??field.default);
        toggles[field.key]=values[field.key];
      }
      if(!field.secret)continue;
      // 只保留“是否已配置”，把值永远清成空串：页面不持有密钥副本。
      values[`${field.key}_configured`]=Boolean(values[`${field.key}_configured`]);
      values[field.key]='';
      values[`clear_${field.key}`]=false;
    }
    state.groupValues[group.payload]=values;
    state.groupBaselines.set(group.payload,toggles);
  }
  state.optimizerProviderId=result.optimizer_provider_id||'';
  state.visionProviderId=result.vision_provider_id||'';
  state.chatProviders=Array.isArray(result.chat_providers)?result.chat_providers:[];
  renderChatProviderOptions(state.chatProviders);
  renderGroups();
  renderProviders();
}
function providerSnapshot(result){
  // The bridge already unwraps once. Direct/legacy callers may still return {data: snapshot}.
  const snapshot=result.data??result;
  if(!snapshot||!Array.isArray(snapshot.providers)||!Array.isArray(snapshot.chat_providers)||
     !Array.isArray(snapshot.catalog?.api_types))throw new Error('节点配置响应缺少有效的列表或目录，请刷新后核对。');
  return snapshot;
}
function applyProviderReceipt(result){
  const snapshot=providerSnapshot(result);
  state.warnings=Array.isArray(result.warnings)?result.warnings:[];
  state.bindings=result.bindings||null;
  applySnapshot(snapshot);
}
let providersLoad;
function loadProviders(){
  if(providersLoad)return providersLoad;
  const status=$('#provider-load-status');
  providersLoad=(async()=>{
    try{
      const result=await apiGet('providers');
      if(!result.success)throw new Error(result.message||'读取节点配置失败');
      const snapshot=providerSnapshot(result);
      state.expanded.clear();
      applySnapshot(snapshot);
      state.providersLoaded=true;
      $('#add-provider').disabled=false;
      status.textContent='';
      setDirty(false);
    }catch(error){
      status.textContent=error.message||'读取节点配置失败，请重试。';
      if(!state.providersLoaded)$('#provider-list').innerHTML='';
      throw error;
    }finally{providersLoad=null}
  })();
  return providersLoad;
}

/* ---------------------------------------------------------------- 额度（保持 v1.2.0 行为） */
function quotaStatusText(item){return item.blocked?'黑名单':item.unlimited?'无限额度':'普通用户'}
function quotaStatus(item){const label=quotaStatusText(item);const kind=item.blocked?'blocked':item.unlimited?'unlimited':'';return `<span class="${kind}">${label}</span>`}
function quotaSortValue(item,key){if(key==='status')return quotaStatusText(item);if(key==='quota')return Math.max(0,Number(item.quota)||0);return String(item[key]||'')}
function sortedQuotaEntries(){const {key,direction}=state.quotaSort;const factor=direction==='desc'?-1:1;return state.quotas.map((item,index)=>({item,index})).sort((left,right)=>{const a=quotaSortValue(left.item,key);const b=quotaSortValue(right.item,key);let result=typeof a==='number'&&typeof b==='number'?a-b:String(a).localeCompare(String(b),'zh-CN',{numeric:true,sensitivity:'base'});if(!result)result=String(left.item.user_id||'').localeCompare(String(right.item.user_id||''),'zh-CN',{numeric:true,sensitivity:'base'});return result?result*factor:left.index-right.index})}
function renderQuotaSortHeaders(){document.querySelectorAll('[data-quota-sort]').forEach(button=>{const active=button.dataset.quotaSort===state.quotaSort.key;button.classList.toggle('active',active);button.setAttribute('aria-label',`按${button.firstChild.textContent.trim()}${active&&state.quotaSort.direction==='asc'?'降序':'升序'}排列`);const indicator=button.querySelector('.sort-indicator');if(indicator)indicator.textContent=active?(state.quotaSort.direction==='asc'?'▲':'▼'):'↕'})}
function renderQuotaPolicy(){const p=state.quotaPolicy;$('#quota-policy').innerHTML=[`<span>额度限制：${p.quota_enabled?'开启':'关闭'}</span>`,`<span>每日刷新：${p.daily_refresh_enabled?`重置为 ${Number(p.daily_quota_target)||0}`:'关闭'}</span>`,`<span>签到：${p.checkin_enabled?`${Number(p.checkin_quota_min)||0}–${Number(p.checkin_quota_max)||0}`:'关闭'}</span>`].join('')}
function renderQuotas(){const root=$('#quota-list');renderQuotaSortHeaders();if(!state.quotas.length){root.innerHTML='<p class="empty" style="padding:14px">暂无额度记录，可点击“新增 ID”。</p>';$('#quota-count').textContent='0 条记录';return}root.innerHTML=sortedQuotaEntries().map(({item,index})=>`<div class="quota-row" role="row" data-quota-index="${index}"><input data-quota-field="user_id" value="${attr(item.user_id||'')}" placeholder="用户 ID" ${item.isNew?'':'readonly'}><div class="quota-status">${quotaStatus(item)}</div><div class="number-stepper"><input type="number" min="0" step="1" data-quota-field="quota" value="${Math.max(0,Number(item.quota)||0)}"><div class="step-buttons"><button type="button" data-quota-step="1" aria-label="增加额度">▲</button><button type="button" data-quota-step="-1" aria-label="减少额度">▼</button></div></div><span>${escapeHtml(item.last_refresh_date||'—')}</span><span>${escapeHtml(item.last_checkin_date||'—')}</span><div>${item.blocked||item.unlimited?'<span class="quota-policy-note">策略保护</span>':`<button type="button" class="quiet-danger" data-quota-delete="${index}" aria-label="删除 ${attr(item.user_id||'未保存的额度记录')}">删除</button>`}</div></div>`).join('');$('#quota-count').textContent=`${state.quotas.length} 条记录`}
async function loadQuotas(){const result=await apiGet('quotas');if(!result.success)throw new Error(result.message||'读取额度失败');state.quotas=(result.quotas||[]).map(item=>({...item,isNew:false}));state.quotaPolicy=result;state.deletedQuotaIds.clear();renderQuotaPolicy();renderQuotas();setQuotaDirty(false)}
function syncQuotaField(target){const row=target.closest('[data-quota-index]');if(!row)return;const item=state.quotas[Number(row.dataset.quotaIndex)];if(target.dataset.quotaField==='quota'){item.quota=Math.max(0,Math.trunc(Number(target.value)||0));target.value=item.quota}else item.user_id=target.value.trim();setQuotaDirty(true)}
async function removeQuota(index){
  const item=state.quotas[index];
  if(!item||item.blocked||item.unlimited||state.quotaSaving)return;
  if(!item.isNew){
    if(!await confirmAction(`将用户「${item.user_id}」的额度记录标记为删除？点击“保存额度”后才会删除。`))return;
    if(state.quotaSaving||state.quotas[index]!==item)return;
    state.deletedQuotaIds.add(item.user_id);
  }
  state.quotas.splice(index,1);
  renderQuotas();
  setQuotaDirty(true);
  notify(item.isNew?'已移除尚未保存的记录':'已标记删除，请保存额度');
}
async function saveQuotas(){
  if(state.quotaSaving)return;
  const ids=state.quotas.map(item=>String(item.user_id||'').trim());
  if(ids.some(id=>!id)){notify('用户 ID 不能为空',true);return}
  if(new Set(ids).size!==ids.length){notify('用户 ID 不能重复',true);return}
  if(ids.some(id=>state.deletedQuotaIds.has(id))){notify('同一用户 ID 不能同时新增和删除，请分开保存',true);return}
  const payload={quotas:state.quotas.map(item=>({user_id:String(item.user_id).trim(),quota:Math.max(0,Math.trunc(Number(item.quota)||0))}))};
  if(state.deletedQuotaIds.size)payload.deleted_user_ids=[...state.deletedQuotaIds];
  const panel=$('#tab-quotas');
  state.quotaSaving=true;
  if(panel)panel.inert=true;
  setQuotaDirty(state.quotaDirty);
  try{
    const result=await apiPost('quotas/save',payload);
    notify(result.message,!result.success);
    if(result.success)await loadQuotas();
  }finally{
    state.quotaSaving=false;
    if(panel)panel.inert=false;
    setQuotaDirty(state.quotaDirty);
  }
}

/* ---------------------------------------------------------------- 事件绑定 */
document.addEventListener('click',async event=>{
  const tab=event.target.closest('[data-tab]');
  if(tab){
    closeLightbox();
    document.querySelectorAll('.tab').forEach(x=>{x.classList.toggle('active',x===tab);if(x===tab)x.setAttribute('aria-current','true');else x.removeAttribute('aria-current')});
    document.querySelectorAll('.panel').forEach(x=>x.classList.toggle('active',x.id===`tab-${tab.dataset.tab}`));
    $('#save-config').hidden=tab.dataset.tab==='quotas'||tab.dataset.tab==='tasks';
    if(tab.dataset.tab==='tasks')await loadTasks();
    if(tab.dataset.tab==='providers'&&!state.providersLoaded&&!state.dirty&&!state.providerRenaming&&!state.providerSaving)await loadProviders().catch(e=>notify(e.message,true));
    if(tab.dataset.tab==='quotas'&&!state.quotas.length&&!state.quotaDirty&&!state.quotaSaving)await loadQuotas().catch(e=>notify(e.message,true));
    return;
  }
  const quotaDelete=event.target.closest('[data-quota-delete]');
  if(quotaDelete){await removeQuota(Number(quotaDelete.dataset.quotaDelete));return}
  const providerDelete=event.target.closest('[data-provider-delete]');
  if(providerDelete){await removeProvider(Number(providerDelete.dataset.providerDelete));return}
  const taskPreview=event.target.closest('[data-task-preview]');
  if(taskPreview){
    const item=state.tasks[Number(taskPreview.dataset.taskPreview)];
    if(item?.output_name)await openLightbox('task-image',taskImageParams(item),taskLabel(item));
    return;
  }
  const referencePreview=event.target.closest('[data-preview-reference]');
  if(referencePreview){
    const personaId=renderedGalleryTarget('查看参考图');
    if(!personaId)return;
    const request=state.personaDetail;
    const filename=referencePreview.dataset.previewReference;
    await openLightbox('preview',{persona_id:personaId,filename},`参考图 · ${filename}`,()=>personaRequestCurrent(request)&&state.galleryPersona===personaId);
    return;
  }
  const sort=event.target.closest('[data-quota-sort]');
  if(sort){const key=sort.dataset.quotaSort;if(state.quotaSort.key===key)state.quotaSort.direction=state.quotaSort.direction==='asc'?'desc':'asc';else state.quotaSort={key,direction:'asc'};renderQuotas();return}
  const step=event.target.closest('[data-quota-step]');
  if(step){const row=step.closest('[data-quota-index]');const item=state.quotas[Number(row.dataset.quotaIndex)];item.quota=Math.max(0,(Number(item.quota)||0)+Number(step.dataset.quotaStep));row.querySelector('[data-quota-field="quota"]').value=item.quota;setQuotaDirty(true);return}
  const primary=event.target.closest('[data-primary]');
  if(primary){
    if(providerWriteBusy())return;
    const index=Number(primary.dataset.primary);
    const item=state.providers[index];
    if(!item)return;
    state.primary=item.id;
    state.primaryChosen=true;
    setDirty(true);
    if(item.enabled===false)notify('该节点已停用：保存后不会参与调用，启用后才会生效',false);
    renderProviderSummary();
    return;
  }
  const expand=event.target.closest('[data-expand]');
  if(expand){
    const index=Number(expand.dataset.expand);
    const opening=!state.expanded.has(index);
    if(opening)state.expanded.add(index);else state.expanded.delete(index);
    expand.closest('.provider-node').classList.toggle('expanded',opening);
    expand.setAttribute('aria-expanded',String(opening));
    expand.setAttribute('aria-label',opening?'收起节点配置':'展开节点配置');
    return;
  }
  const deleteButton=event.target.closest('[data-delete]');
  if(deleteButton){
    const personaId=renderedGalleryTarget('删除参考图');
    if(!personaId)return;
    deleteButton.disabled=true;
    try{
      const r=await apiPost('delete',{persona_id:personaId,filename:deleteButton.dataset.delete});
      notify(r.message,!r.success);
      if(r.success&&state.current===personaId)await loadPersonaDetail();
    }catch(error){notify(error.message||'删除参考图失败',true)}finally{deleteButton.disabled=false}
  }
});
$('#create-persona')?.addEventListener('submit',event=>{
  event.preventDefault();
  const button=event.target.querySelector('button[type="submit"]');
  createLocalPersona($('#local-persona-name'),button).catch(e=>notify(e.message,true));
});
$('#delete-persona')?.addEventListener('click',()=>deleteLocalPersona().catch(e=>notify(e.message,true)));
$('#refresh-tasks')?.addEventListener('click',loadTasks);
$('#close-lightbox')?.addEventListener('click',closeLightbox);
$('#image-lightbox')?.addEventListener('cancel',event=>{event.preventDefault();closeLightbox()});
$('#provider-list').addEventListener('submit',event=>{
  const form=event.target.closest('[data-provider-rename]');
  if(!form)return;
  event.preventDefault();
  renameProvider(Number(form.dataset.providerRename),form.elements.new_id.value).catch(e=>notify(e.message,true));
});
$('#provider-list').addEventListener('click',event=>{
  const control=event.target.closest('[data-provider-test], [data-probe-use], [data-probe-add], input[aria-disabled="true"]');
  if(!control)return;
  if(control.getAttribute('aria-disabled')==='true'){event.preventDefault();return}
  const node=control.closest('.provider-node');
  const item=state.providers[Number(node?.dataset.index)];
  if(control.dataset.providerTest!==undefined)testProvider(node,item);
  else if(control.dataset.probeUse!==undefined)applyProbeModel(node,item,control,'model');
  else if(control.dataset.probeAdd!==undefined)applyProbeModel(node,item,control,'available_models');
});
$('#provider-list').addEventListener('input',event=>{
  const {target}=event;
  if(target.dataset.probeFilter!==undefined){
    const node=target.closest('.provider-node');
    const item=state.providers[Number(node?.dataset.index)];
    const probe=providerProbes.get(item);
    if(probe?.kind==='success'){
      probe.filter=target.value;
      updateProbeRows(node,item);
    }
    return;
  }
  // A native picker only commits on change; never rebuild it during input.
  if(target.dataset.field&&target.tagName!=='SELECT'&&target.type!=='checkbox')syncProviderField(target);
});
$('#provider-list').addEventListener('change',event=>{
  const {target}=event;
  if(NODE_TOGGLE_FIELDS.has(target.dataset.field))toggleProviderField(target);
  else if(target.dataset.field)syncProviderField(target);
});
$('#config-groups').addEventListener('click',event=>{
  if(event.target.matches('input[aria-disabled="true"]'))event.preventDefault();
});
$('#config-groups').addEventListener('input',event=>{
  const {target}=event;
  if(target.dataset.groupField&&target.tagName!=='SELECT'&&!['number','checkbox'].includes(target.type))syncGroupField(target);
});
$('#config-groups').addEventListener('change',event=>{
  const {target}=event;
  if(target.dataset.groupField&&target.type==='checkbox')toggleGroupField(target);
  else if(target.dataset.groupField||target.dataset.groupClear)syncGroupField(target);
  else if(!providerWriteBusy()&&target.matches('[data-fallback-vision]'))syncVisionProvider(target.value);
});
const onSaveProvider=event=>saveProviderConfig(event?.currentTarget).catch(e=>notifyProvider(e.message||'保存失败',true));
$('#save-config').addEventListener('click',onSaveProvider);
$('[data-provider-save]')?.addEventListener('click',onSaveProvider);
$('#add-provider').addEventListener('click',()=>{
  if(providerWriteBusy())return;
  let number=state.providers.length+1;
  let id=`provider_${number}`;
  const ids=new Set([...state.originalIds,...state.providers.map(item=>item.id)]);
  while(ids.has(id)){number+=1;id=`provider_${number}`}
  // 新建节点从协议默认地址起步（可改）；不填密钥因而不完整，需用户补齐后才参与调用。
  const added=normalizeProvider({isNew:true,id,api_type:'openai_image',enabled:true,model:'',reference_image_limit:0,available_models:[],base_url:defaultBaseUrl('openai_image'),api_keys:[],api_keys_configured:false,default_size:'1024x1024',timeout:180,astrbot_provider_id:'',stream:false,enable_proxy:false,fallback_order:0,complete:false,thinking:''});
  added.complete=providerComplete(added);
  state.providers.push(added);
  if(!state.primary){state.primary=id;state.primaryChosen=true}
  state.expanded.add(state.providers.length-1);
  setDirty(true);
  renderProviders();
  providerNode(added)?.querySelector('[data-field="id"]')?.focus();
});
$('#quota-list').addEventListener('input',event=>{if(event.target.dataset.quotaField)syncQuotaField(event.target)});
$('#quota-list').addEventListener('change',event=>{if(event.target.dataset.quotaField)syncQuotaField(event.target)});
$('#add-quota-row').addEventListener('click',()=>{const index=state.quotas.length;state.quotas.push({user_id:'',quota:0,blocked:false,unlimited:false,last_refresh_date:'',last_checkin_date:'',isNew:true});renderQuotas();setQuotaDirty(true);const input=document.querySelector(`[data-quota-index="${index}"] [data-quota-field="user_id"]`);if(input)input.focus()});
$('#save-quotas').addEventListener('click',()=>saveQuotas().catch(e=>notify(e.message,true)));
$('#gallery').addEventListener('change',event=>{const name=event.target.dataset.reference;if(!name)return;if(!renderedGalleryTarget('选用参考图')){event.target.checked=!event.target.checked;return}if(event.target.checked)state.selectedReferences.add(name);else state.selectedReferences.delete(name)});
$('#optimizer-provider').addEventListener('change',event=>{if(state.providerRenaming||state.providerSaving){event.target.value=state.optimizerProviderId;return}state.optimizerProviderId=event.target.value;setDirty(true)});
$('#vision-provider').addEventListener('change',event=>{if(state.providerRenaming||state.providerSaving){event.target.value=state.visionProviderId;return}syncVisionProvider(event.target.value)});
$('#persona-search').addEventListener('input',renderPersonaOptions);
$('#persona-select').addEventListener('change',async event=>{state.current=event.target.value;if(!state.current){clearPersonaDetail();return}await loadPersonaDetail().catch(e=>notify(e.message,true))});
$('#rebuild').addEventListener('click',async()=>{if(state.rebuilding)return;const personaId=renderedGalleryTarget('重建外观摘要');if(!personaId)return;setRebuildLoading(true);try{const r=await apiPost('rebuild',{persona_id:personaId,reference_names:[...state.selectedReferences]});if(!r.success){notify(r.message||'重建失败',true);return}if(state.current===personaId)await loadPersonaDetail();notify(r.message||'外观摘要已重建')}catch(error){notify(error.message||'重建失败',true)}finally{setRebuildLoading(false)}});
$('#persona-summary').addEventListener('input',updateSummaryCount);
$('#save-summary').addEventListener('click',async()=>{const summary=$('#persona-summary').value.trim();if(!summary){notify('外观摘要不能为空',true);return}const personaId=renderedPersonaTarget('保存外观摘要');if(!personaId)return;try{const r=await apiPost('summary',{persona_id:personaId,summary});notify(r.message,!r.success);if(r.success&&state.current===personaId)await loadPersonaDetail()}catch(error){notify(error.message||'保存外观摘要失败',true)}});
$('#upload').addEventListener('click',()=>{uploadReferences().catch(error=>notify(error&&error.message?error.message:'上传失败',true))});
window.addEventListener('beforeunload',event=>{if(!state.dirty&&!state.quotaDirty)return;event.preventDefault();event.returnValue=''});

/* 测试钩子：Node vm 回归直接调用真实渲染/装配逻辑（对线上无副作用）。 */
window.__imagoWebui={state,catalogEntry,catalogLabel,protocolOf,defaultBaseUrl,requiresBaseUrl,requiresApiKeys,requiresProviderId,urlOrigin,keysNeedReentry,providerComplete,thinkingCapText,thinkingValues,thinkingLabel,normalizeProvider,renderProviders,renderGroups,groupState,buildProviderPayload,applySnapshot,syncProviderField,syncGroupField,clearConfirmMessage,loadPersonaDetail,renderGallery,readFile,uploadReferences,sameFiles,beginPersonaRequest,personaRequestCurrent,personaRequestSeq:()=>personaRequestSeq,renderedPersonaTarget,renderedGalleryTarget,loadPersonas,createLocalPersona,deleteLocalPersona,loadTasks,openLightbox,closeLightbox,removeProvider,renameProvider,removeQuota,saveQuotas,buildProbePayload,testProvider,toggleProviderField,toggleGroupField};

(async()=>{
  try{
    await waitBridge();
    const bridge=getBridge();
    if(bridge&&typeof bridge.onContext==='function')bridge.onContext(context=>{if(typeof context?.isDark==='boolean')document.documentElement.dataset.theme=context.isDark?'dark':'light'});
    await Promise.all([loadPersonas(),loadProviders(),loadQuotas()]);
  }catch(error){
    notify(error.message||'页面初始化失败',true);
  }
})();
