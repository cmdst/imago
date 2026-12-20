/* IMAGO·FUSION Studio: handoff view templates, production AstrBot Page API. */
function getBridge(){return window.AstrBotPluginPage||null}
async function waitBridge(){for(let i=0;i<30;i++){const b=getBridge();if(b&&typeof b.ready==='function'){await b.ready();return}await new Promise(r=>setTimeout(r,100))}throw new Error('AstrBot Plugin Page Bridge 未就绪')}
async function requestBusiness(method,endpoint,data){
  const bridge=getBridge();
  if(!bridge||typeof bridge[method]!=='function')throw new Error('Bridge 未就绪');
  const result=await bridge[method](endpoint,data);
  if(!result||typeof result!=='object'||Array.isArray(result)||typeof result.success!=='boolean'){
    throw new Error('管理台收到无效的接口响应，请刷新后重试。');
  }
  if(result.success===false||result.ok===false){
    return {...result,success:false,message:result.message||result.error?.message||'操作被服务端拒绝。'};
  }
  return result;
}
const apiGet=(endpoint,params={})=>requestBusiness('apiGet',endpoint,params);
const apiPost=(endpoint,body={})=>requestBusiness('apiPost',endpoint,body);
const $=s=>document.querySelector(s);

const state={
  personas:[],personaSources:{},current:'',personaCreating:false,personaDeleting:false,
  tasks:[],tasksLoaded:false,providers:[],primary:'',storedPrimary:'',storedPrimaryNode:'',providerSaving:false,providerRenaming:false,
  primaryChosen:false,originalIds:new Set(),originalPrimary:'',
  catalog:{version:1,api_types:[],groups:[],thinking_values:[],thinking_labels:{}},
  chatProviders:[], settingsChatProviders:[], decisionProviders:[], config:{}, settingsBaseline:{},settingsEdits:new Map(),settingsLoaded:false,settingsSub:'optimizer',
  view:'playground', personaSourceFilter:'all', personaReferences:new Map(),taskFilter:'all', taskThumbs:new WeakMap(), quotasLoaded:false,
  pg:{scene:null,mode:'t2i',prompt:'',nodeId:'auto',styleOverride:'',ratio:'',size:'',thinking:'',mainPersona:'',companions:[],i2iFiles:[],useOptimizer:true,useBaidu:false,busy:false,result:null,inspection:null,error:'',status:'就绪',restoreNotice:''},
  prompts:[],promptEdits:new Map(),promptSaving:false,promptLoading:false,promptError:'',modelTests:new Map(),
  finished:[],finishedWrites:new Map(),finishedThumbs:new Map(),finishedLoading:false,
  presets:[],presetId:'',presetLoading:false,presetLoaded:false,presetError:'',
  dirty:false,quotaDirty:false,quotaSaving:false,quotas:[],quotaPolicy:{},deletedQuotaIds:new Set(),quotaSort:{key:'user_id',direction:'asc'},
  rebuilding:false,selectedReferences:new Set(),expanded:new Set(),warnings:[],bindings:null,providersLoaded:false,
  personaDetail:null,galleryPersona:'',gallerySeq:0,galleryRefs:new Map(),
  providerConfirming:false,providerBaselines:new Map(),pendingToggles:new Map()
};
const providerProbes=new WeakMap();
const NODE_TOGGLE_FIELDS=new Set(['enabled','enable_proxy','stream']);

/* ---------------------------------------------------------------- 基础工具 */
function escapeHtml(value){return String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
const esc=escapeHtml;
function attr(value){return escapeHtml(value).replace(/"/g,'&quot;')}
function lineList(value){const values=Array.isArray(value)?value:String(value||'').split(/\r?\n/);return values.map(item=>String(item).trim()).filter(Boolean)}
function enteredKeys(value){return lineList(value).filter(key=>key!==MASKED_SECRET)}
function hasApiKeys(item){return enteredKeys(item.api_keys).length>0||Boolean(item.api_keys_configured)}
function providerWriteBusy(){return state.providerSaving||state.providerRenaming||state.providerConfirming}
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
  if(enteredKeys(item.api_keys).length||item.clear_api_keys)return false;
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
// 同一角色的元数据回执包含整张图的状态；串行写，避免旧标签覆盖新开关，反之亦然。
const referenceWrites=new Map();
function isLocalPersona(id){return Object.hasOwn(state.personaSources,id)&&state.personaSources[id]==='local'}
function syncPersonaActions(){
  const button=$('#delete-persona');
  const send=$('#btn-send-persona-pg');
  if(send)send.disabled=!personaRequestCurrent(state.personaDetail);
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
  state.galleryRefs.clear();
  state.selectedReferences.clear();
  $('#ref-tag-status').textContent='';
  $('#ref-tag-all').disabled=true;
  $('#ref-limit-warning').hidden=true;
  closeLightbox();
  $('#persona-title').textContent='请选择角色';
  $('#p-detail-source').hidden=true;
  $('#p-ref-count').textContent='0 张';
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
  if(!Array.isArray(result.personas))throw new Error('角色列表回执无效。');
  state.personas=result.personas.map(item=>item?.id).filter(id=>typeof id==='string');
  updateSidebarStatus();
  state.personaSources=record(result.sources)?result.sources:{};
  personasLoaded=true;$('#btn-open-create-persona').disabled=false;
  if(!state.personas.includes(state.pg.mainPersona))state.pg.mainPersona='';
  state.pg.companions=state.pg.companions.filter(id=>state.personas.includes(id));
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
  if(state.galleryPersona!==personaId||state.gallerySeq!==state.personaDetail.seq){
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
  const editor=$('#persona-summary');editor.setAttribute('aria-busy','true');
  $('#ref-tag-all').disabled=true;
  $('#ref-tag-status').textContent='';
  $('#ref-limit-warning').hidden=true;
  let result;
  try{
    // A → B → A 时旧代次不能直接写回；等 A 的操作完成，再读最新详情。
    const pending=referenceWrites.get(personaId);
    if(pending){await pending.catch(()=>{});if(!personaRequestCurrent(request))return}
    result=await apiGet('detail',{persona_id:personaId});
  }finally{if(personaRequestCurrent(request))editor.setAttribute('aria-busy','false')}
  if(!personaRequestCurrent(request))return;
  if(!result.success)throw new Error(result.message||'读取失败');
  $('#persona-title').textContent=personaId;
  $('#persona-prompt').textContent=result.prompt||'空 prompt';
  // 同角色刷新素材时保留未保存的摘要；仅在提交后草稿仍未变时应用新摘要。
  const previous=state.personaDetail;
  if(previous?.personaId!==personaId||editor.value===(options?.submittedSummary??previous.summary))editor.value=result.summary||'';
  updateSummaryCount();
  const summaryMode=$('#summary-mode');
  summaryMode.textContent=result.summary?result.summary_manual?'手工覆写':'自动摘要':'未设置';
  summaryMode.className=`pill ${result.summary?result.summary_manual?'warn':'good':''}`;
  $('#rebuild').disabled=state.rebuilding;
  $('#upload').disabled=!$('#reference-files').files?.length;
  $('#persona-summary').setAttribute('aria-busy','false');
  $('#save-summary').disabled=false;
  state.personaDetail={personaId,seq:request.seq,source:result.source||state.personaSources[personaId],
    summary:result.summary||'',limit:result.primary_reference_limit};
  $('#p-detail-source').textContent=state.personaDetail.source==='local'?'本地角色':'AstrBot 人设';
  $('#p-detail-source').hidden=false;
  syncPersonaActions();
  await renderGallery(result.references||[],request);
  if(!personaRequestCurrent(request))return;
}
function referenceTags(tags){
  if(!Array.isArray(tags)||!tags.length)return '';
  return `<div class="ref-tags">${tags.map(tag=>`<span class="pill">${esc(tag)}</span>`).join('')}</div>`;
}
function needsTags(ref){return !ref.tags?.length&&!ref.note}
function referenceCaption(ref){
  if(needsTags(ref))return '<span class="card-sub">未标注</span>';
  return referenceTags(ref.tags)+(ref.note?`<p class="ref-note">${esc(ref.note)}</p>`:'');
}
function assetTitle(name){
  return name.replace(/^([\da-f]{6})[\da-f]{18,}([\da-f]{4})(?=\.|$)/i,'素材 $1…$2');
}
function referenceCard(ref,image,label,checked){
  const name=attr(ref.name);
  return `<div class="ref-card ${checked?'selected':''}" data-ref-card="${name}">
    <div class="ref-media">${image}<span class="ref-badge" ${ref.pinned?'':'hidden'}>核心必传</span></div>
    <div class="ref-foot">${label}<span title="${name}">${esc(assetTitle(ref.name))}</span><button type="button" class="btn btn-sm btn-ghost" data-delete="${name}" aria-label="移除 ${name}">移除</button></div>
    <div class="ref-caption">${referenceCaption(ref)}</div>
    <div class="ref-pin"><span>核心必传</span><label class="switch"><input type="checkbox" data-ref-pin="${name}" aria-label="核心必传：${name}" ${ref.pinned?'checked':''}><span class="switch-track"></span><span class="switch-thumb"></span></label></div>
    <div class="ref-actions">
      <button type="button" class="btn btn-sm" data-ref-edit="${name}" aria-label="编辑标签和备注：${name}">编辑标注</button>
      <button type="button" class="btn btn-sm" data-ref-tag="${name}" aria-describedby="ref-tag-hint" aria-label="AI 一键视觉打标：${name}" ${needsTags(ref)?'':'disabled'}>AI 视觉打标</button>
    </div>
  </div>`;
}
function syncReferenceControls({busy=false,filename,patch,tagging=false}={}){
  const refs=[...state.galleryRefs.values()];
  const limit=state.personaDetail?.limit, pinned=refs.filter(ref=>ref.pinned).length;
  const warning=$('#ref-limit-warning');
  warning.hidden=!(Number.isSafeInteger(limit)&&limit>0&&pinned>limit);
  warning.textContent=warning.hidden?'':`已固定 ${pinned} 张，超出主节点上限 ${limit} 张。超出的图片可能被截断，请减少核心必传图或调整节点上限。`;
  const batch=$('#ref-tag-all');
  batch.disabled=busy||!refs.some(needsTags);
  batch.textContent=tagging&&!filename?'正在打标…':'AI 批量打标';
  batch.setAttribute('aria-busy',String(tagging&&!filename));
  for(const card of $('#gallery').querySelectorAll('[data-ref-card]')){
    const ref=state.galleryRefs.get(card.dataset.refCard);
    const pin=card.querySelector('[data-ref-pin]'), tag=card.querySelector('[data-ref-tag]');
    const pendingPin=ref.name===filename&&patch?.pinned!==undefined;
    syncSwitch(pin,pendingPin?patch.pinned:ref.pinned,pendingPin);
    pin.disabled=busy;pin.setAttribute('aria-disabled',String(busy));
    card.querySelector('[data-ref-edit]').disabled=busy;
    card.querySelector('[data-delete]').disabled=busy;
    const pendingTag=tagging&&ref.name===filename;
    tag.disabled=busy||!needsTags(ref);
    tag.textContent=pendingTag?'打标中…':'AI 视觉打标';
    tag.setAttribute('aria-busy',String(pendingTag));
  }
}
// 仅替换命中的标注文本，不重载详情、缩略图、选集或编辑器；模态框关闭后仍可回焦原按钮。
async function writeReference(detail,filename,patch){
  const personaId=detail.personaId, tagging=!patch;
  const stale='图库已更新，请重新选择参考图。';
  if(!personaRequestCurrent(detail)||detail.seq!==state.gallerySeq||state.galleryPersona!==personaId)throw new Error(stale);
  if(referenceWrites.has(personaId))throw new Error('正在保存参考图，请稍后重试。');
  const ref=state.galleryRefs.get(filename);
  if(filename&&!ref)throw new Error(stale);
  if(tagging&&!(filename?needsTags(ref):[...state.galleryRefs.values()].some(needsTags)))throw new Error('已有标注，不会重复打标。');
  const status=$('#ref-tag-status');
  if(tagging)status.textContent='视觉模型正在打标…';
  syncReferenceControls({busy:true,filename,patch,tagging});
  const body={persona_id:personaId,...(filename?{filename}:{}),...patch};
  const pending=apiPost(tagging?'references/auto-tag':'references/update',body);
  referenceWrites.set(personaId,pending);
  try{
    const result=await pending;
    if(!result.success)throw new Error(result.message||'参考图保存失败，请重试。');
    const updates=tagging?result.updated:[result.reference];
    if(!Array.isArray(updates)||updates.some(item=>typeof item?.name!=='string'||(filename&&item.name!==filename)||
      typeof item.pinned!=='boolean'||typeof item.note!=='string'||!Array.isArray(item.tags)||item.tags.some(tag=>typeof tag!=='string'))||
      (tagging&&!['failed','skipped','remaining'].every(key=>Number.isSafeInteger(result[key])&&result[key]>=0)))throw new Error('参考图回执无效，请刷新核对。');
    if(updates.length&&state.pg.mode==='persona'&&[state.pg.mainPersona,...state.pg.companions].includes(personaId))invalidatePlayground();
    if(!personaRequestCurrent(detail))return;
    const changed=new Map(updates.map(item=>[item.name,item]));
    for(const [name,item] of changed){
      if(state.galleryRefs.has(name))state.galleryRefs.set(name,item);
    }
    for(const card of $('#gallery').querySelectorAll('[data-ref-card]')){
      const item=changed.get(card.dataset.refCard);if(!item)continue;
      card.querySelector('.ref-badge').hidden=!item.pinned;
      card.querySelector('.ref-caption').innerHTML=referenceCaption(item);
    }
    if(tagging){
      const {skipped,failed,remaining}=result;
      status.textContent=`已打标 ${updates.length} 张，跳过 ${skipped} 张，失败 ${failed} 张，剩余 ${remaining} 张。${remaining?'可继续批量打标。':''}${failed?'请检查识图模型后重试。':''}`;
      notify(status.textContent,failed>0);
    }else{
      status.textContent='';
      notify(patch.pinned===undefined?'标签和备注已保存。':result.reference.pinned?'已设为核心必传。':'已取消核心必传。');
    }
  }catch(error){
    if(!personaRequestCurrent(detail))return;
    if(tagging)status.textContent=error.message||'打标失败，请重试。';
    throw error;
  }finally{
    referenceWrites.delete(personaId);
    if(personaRequestCurrent(detail))syncReferenceControls();
  }
}
function autoTagReferences(filename){
  if(renderedGalleryTarget('AI 打标'))return writeReference(state.personaDetail,filename);
}
function annotationFields(prefix){
  const tags=[...new Set($('#'+prefix+'-tags').value.split(/[,，、\n]/).map(tag=>tag.trim()).filter(Boolean))];
  const note=$('#'+prefix+'-note').value.trim();
  if(tags.length>12||tags.some(tag=>[...tag].length>24))throw new Error('最多 12 个标签，每个不超过 24 字。');
  if([...note].length>160)throw new Error('备注不能超过 160 字。');
  return {tags,note};
}
function editReference(filename){
  if(!renderedGalleryTarget('编辑标注'))return;
  const detail=state.personaDetail, ref=state.galleryRefs.get(filename);
  if(!ref)return;
  return openModal({title:'编辑标签和备注',desc:`${detail.personaId} · ${assetTitle(filename)}`,confirmText:'保存标注',
    content:`<div class="stack">
      <label class="field"><span class="field-label">标签</span><input class="input" id="ref-tags" aria-describedby="ref-tags-help" autocomplete="off">
        <span class="card-sub" id="ref-tags-help">用逗号分隔，最多 12 个，每个不超过 24 字。</span></label>
      <label class="field"><span class="field-label">备注（最多 160 字）</span><textarea class="textarea" id="ref-note" rows="3"></textarea></label>
    </div>`,
    setup:()=>{$('#ref-tags').value=(ref.tags||[]).join('，');$('#ref-note').value=ref.note||''},
    onConfirm:()=>{
      const {tags,note}=annotationFields('ref');
      return writeReference(detail,filename,{tags,note});
    }});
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
      preview={success:false,message:error.message||'预览请求失败'};
    }
    const src=imageDataUrl(preview);
    const checked=state.galleryPersona===generation.personaId&&state.selectedReferences.has(ref.name);
    const label=`<label class="ref-select-btn"><input type="checkbox" data-reference="${attr(ref.name)}" ${checked?'checked':''}><svg aria-hidden="true" viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2"><path d="m3 8 3 3 7-7"/></svg>用于识图</label>`;
    const image=src
      ? `<button type="button" class="image-preview" data-preview-reference="${attr(ref.name)}" aria-label="查看参考图 ${attr(ref.name)}"><img class="ref-thumb" src="${attr(src)}" alt=""></button>`
      : `<div class="ref-thumb preview-error">${esc(preview?.message||'预览图片无效')}</div>`;
    return {src,card:referenceCard(ref,image,label,checked)};
  }));
  if(!personaRequestCurrent(generation))return;
  state.selectedReferences=new Set(state.galleryPersona===generation.personaId?refs.map(ref=>ref.name).filter(name=>state.selectedReferences.has(name)):[]);
  state.personaReferences.set(generation.personaId,{count:refs.length,avatar:cards.find(card=>card.src)?.src||''});
  $('#p-ref-count').textContent=`${refs.length} 张`;
  gallery.innerHTML=cards.length?cards.map(card=>card.card).join(''):'<p class="empty">尚无参考图</p>';
  renderPersonaOptions();
  if(state.view==='playground')renderPlayground();
  // 卡片与选集同时生效的那一刻才登记图库归属（包括空库）。
  state.galleryPersona=generation.personaId;
  state.gallerySeq=generation.seq;
  state.galleryRefs=new Map(refs.map(ref=>[ref.name,ref]));
  syncReferenceControls();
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
async function uploadReferences(selection){
  const personaId=state.current;
  if(!personaId){notify('请先选择 Persona',true);return}
  const input=$('#reference-files');
  const files=[...(selection||input.files||[])];
  if(!files.length){notify('请先选择图片',true);return}
  if(files.length>20||files.reduce((sum,file)=>sum+file.size,0)>32*1024*1024)throw new Error('单次最多上传 20 张参考图，合计不得超过 32 MB。');
  const images=[];
  for(const file of files){const data=await readImageFile(file);images.push({mime_type:data.mime_type,data:data.data});}
  const r=await apiPost('upload',{persona_id:personaId,images});
  if(!r.success){notify(r.message||'上传失败',true);return}
  const stale=state.current!==personaId;
  if(!stale&&sameFiles(input.files,files)){input.value='';$('#upload').disabled=true}
  notify(stale?`${r.message}（已绑定 Persona：${personaId}）`:r.message,false);
  if(!stale)await loadPersonaDetail();
}
function updateSummaryCount(){const area=$('#persona-summary');$('#summary-count').textContent=`${area.value.length} 字符`}
function setRebuildLoading(active){state.rebuilding=active;const button=$('#rebuild');button.disabled=active||!state.current;button.classList.toggle('is-loading',active);button.setAttribute('aria-busy',active?'true':'false');button.textContent=active?'正在重建…':'用已勾选参考图重建摘要'}
/* ---------------------------------------------------------------- 任务与大图预览 */
const TASK_STATE_LABELS={created:'已创建',queued:'排队中',preparing:'准备中',running:'生成中',succeeded:'成功',partial_success:'部分成功',failed:'失败',delivery_failed:'交付失败',no_output:'无可用输出',timed_out:'超时',cancelled:'已取消'};
let taskRequestSeq=0;
let lightboxRequestSeq=0;
function imageDataUrl(result){
  if(result?.success!==true)return '';
  return safeImageUrl(result.data_url||`data:${result.mime_type};base64,${result.base64_data||''}`);
}
function taskImageParams(item){return {task_id:item.task_id,name:item.output_name}}
function taskLabel(item){return `任务 ${String(item.task_id).slice(0,8)} 的结果图`}
/* ---------------------------------------------------------------- 节点渲染 */
function chevron(){return '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="m6 9 6 6 6-6"/></svg>'}
const NODE_PARAMETER_DEFAULTS={default_size:'1024x1024',reference_image_limit:0,timeout:180};
const NODE_INTEGER_MIN={reference_image_limit:0,timeout:10};
function nodeParameter(field,value){
  if(field==='default_size'){
    if(typeof value!=='string'||/[\x00-\x1f\x7f-\x9f]/.test(value))throw new Error('默认尺寸必须是单行文本，可留空或填写协议支持的值。');
    return value.trim();
  }
  const min=NODE_INTEGER_MIN[field];
  const digits=typeof value==='string'?value.trim():typeof value==='number'?String(value):'';
  const number=Number(digits);
  if(/^\d+$/.test(digits)&&Number.isSafeInteger(number)&&number>=min)return number;
  throw new Error(field==='timeout'?'单次超时必须是至少 10 秒的整数。':'参考图上限必须是大于或等于 0 的整数。');
}
function nodeParameterError(field,value){
  try{nodeParameter(field,value);return ''}catch(error){return error.message}
}
function paintNodeParameter(target,error){
  target.setAttribute?.('aria-invalid',String(Boolean(error)));
  const hint=target.closest('.field')?.querySelector?.('[data-node-param-error]');
  if(hint){hint.textContent=error;hint.hidden=!error}
}
function checkProviderParameters(){
  for(const [index,item] of state.providers.entries()){
    for(const field of Object.keys(NODE_PARAMETER_DEFAULTS)){
      const error=nodeParameterError(field,item[field]);
      if(!error)continue;
      notifyProvider(`节点「${item.id}」：${error}`,true);
      if(state.view==='providers'){
        const node=providerNode(item), input=node?.querySelector(`[data-field="${field}"]`);
        if(input){
          state.expanded.add(index);node.classList.add('expanded');
          const expand=node.querySelector('[data-expand]');
          if(expand){expand.setAttribute('aria-expanded','true');expand.textContent='收起'}
          const fold=input.closest('details');if(fold)fold.open=true;
          paintNodeParameter(input,error);input.focus();
        }
      }
      return false;
    }
  }
  return true;
}
function normalizeProvider(item){
  return {
    ...NODE_PARAMETER_DEFAULTS,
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
  if(item.enabled!==false)badges.push('<span class="pill good">已启用</span>');
  if(item.primary_disabled)badges.push('<span class="pill warn">主节点已停用</span>');
  if(item.enabled===false)badges.push('<span class="pill">已停用</span>');
  if(item.complete===false)badges.push('<span class="pill warn">配置不完整</span>');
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
function nodeToggleAttrs(item,field){
  const pending=item.isNew?null:state.pendingToggles.get(nodeToggleKey(item,field));
  return switchAttrs(pending?.value??item[field],Boolean(pending));
}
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
      <button type="button" class="btn btn-sm" data-probe-use="${attr(model)}">设为主模型</button>
      <button type="button" class="btn btn-sm" data-probe-add="${attr(model)}" ${existing.has(model)?'aria-disabled="true"':''}>${existing.has(model)?'已在备用模型':'加入备用模型'}</button>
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
  return `<div class="probe-box" data-provider-probe>
    <div class="probe-head row" style="justify-content:space-between">
      <div><h4>连接与模型</h4><p class="hint" data-probe-help>${supported?'使用当前接口设置查询可用模型，不出图、不保存。':'当前接口不提供模型查询，可手动填写模型名称。'}</p></div>
      <button type="button" class="btn btn-sm" data-provider-test aria-controls="probe-result-${index}" aria-busy="${busy}" aria-disabled="${busy||proxyBusy}">${busy?'正在测试…':probeButtonLabel(item)}</button>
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
  const keys=enteredKeys(item.api_keys);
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
    if(!result.success&&!Array.isArray(outcome.models))throw new Error(result.message||'测试连接失败，请重试。');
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
  const providers=state.chatProviders.some(p=>p.id===item.astrbot_provider_id)||!item.astrbot_provider_id?state.chatProviders:[...state.chatProviders,{id:item.astrbot_provider_id}];
  const options=providers.map(p=>`<option value="${attr(p.id)}" ${p.id===item.astrbot_provider_id?'selected':''}>${escapeHtml(p.id)}${p.model?` · ${escapeHtml(p.model)}`:''}</option>`).join('');
  return `<label class="field">原生 Provider<select class="input" data-field="astrbot_provider_id"><option value="">未选择</option>${options}</select><span class="hint">由 AstrBot 托管鉴权与地址，Base URL / API Key 可留空。</span></label>
   <div class="toggle-row"><span>流式输出（仅原生）</span><label class="switch"><input type="checkbox" aria-label="流式输出" data-field="stream" ${nodeToggleAttrs(item,'stream')} ${canPersist?'':'disabled title="请先保存接口类型"'}><span class="switch-track"></span><span class="switch-thumb"></span></label></div>`;
}
function defaultSizeHint(apiType){
  return apiType==='openai_image'
    ?'优先用请求尺寸，其次用请求比例，最后用此默认值。比例按横竖方向换算为预设像素。'
    :'按接口协议填写，如 1024x1024、16:9 或 auto。';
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
    : `<label class="field"><span class="field-label">接口地址（Base URL）</span><input class="input input-mono" data-field="base_url" value="${attr(item.base_url||'')}" placeholder="${attr(urlDefault||'https://…')}"><span class="hint">${escapeHtml(urlHint)}</span></label>`;
  const reentry=keysNeedReentry(item)
    ? `<p class="hint warn-line" data-key-reentry>目标主机已从「${escapeHtml(item.base_url_saved||'（未填）')}」改到「${escapeHtml(item.base_url||'')}」：请重新填写 API Key（或勾选清空）。服务端同样会拒绝把既有密钥发往新域。</p>`
    : '<p class="hint warn-line" data-key-reentry hidden></p>';
  return `${urlField}${reentry}${renderNativeFields(item,index)}`;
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
      if(input)input.value=item.apiKeyInput??enteredKeys(item.api_keys).join('\n');
      hydrateProviderSelects(root,item,index);
    });
  }
  renderProviderSummary();
  renderWarnings();
  updateSidebarStatus();
  if(state.view==='playground')renderPlayground();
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

function refreshProviderHeader(node,item,index){
  const title=node?.querySelector('.provider-title-line');
  if(title)title.innerHTML=`<strong class="node-name">${escapeHtml(item.id||'（未命名）')}</strong>${providerBadges(item,index)}`;
  const meta=node?.querySelector('.node-meta');
  if(meta)meta.innerHTML=providerMeta(item,index);
  const toggle=node?.querySelector('[data-primary]');
  node?.classList.toggle('is-primary',Boolean(item.primary));
  if(toggle){
    toggle.className=`primary-btn ${item.primary?'active':''}`;
    toggle.textContent=item.primary?'★ 主节点':'☆ 设为主节点';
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
  updateSidebarStatus();
  if(state.view==='playground')renderPlayground();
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
    if(receipt.success!==true||receipt.ok===false)throw new Error(receipt.message||'开关保存失败，请重试。');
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
  if(!item||target.disabled||state.configSaving)return;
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
  else if(field==='fallback_order')value=target.value===''?0:Number(target.value);
  if(Object.hasOwn(NODE_PARAMETER_DEFAULTS,field))paintNodeParameter(target,nodeParameterError(field,value));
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
    const sizeHint=node.querySelector(`#provider-param-${index}-default_size-help`);
    if(sizeHint)sizeHint.textContent=defaultSizeHint(item.api_type);
  }
  const reentry=node.querySelector('[data-key-reentry]');
  if(reentry){
    reentry.hidden=!keysNeedReentry(item);
    reentry.textContent=reentry.hidden?'':`目标主机已从「${item.base_url_saved}」改到「${item.base_url}」：请重新填写 API Key（或勾选清空）。`;
  }
  if(['api_type','enabled','astrbot_provider_id','thinking','base_url','api_keys','clear_api_keys','model'].includes(field))refreshProviderHeader(node,item,index);
  if(field==='available_models')syncProbeAddButtons(node,item);
}
function buildProviderPayload(){
  const payload={
    providers:state.providers.map(item=>{
      const entry={
        id:item.id,
        api_type:item.api_type,
        enabled:item.enabled!==false,
        base_url:item.base_url||'',
        api_keys:enteredKeys(item.api_keys),
        model:item.model||'',
        available_models:lineList(item.available_models),
        reference_image_limit:nodeParameter('reference_image_limit',item.reference_image_limit),
        default_size:nodeParameter('default_size',item.default_size),
        timeout:nodeParameter('timeout',item.timeout),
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
async function saveProviderConfig(){
  if(providerWriteBusy()||state.pendingToggles.size||!checkProviderParameters())return;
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
  const reentry=state.providers.filter(item=>keysNeedReentry(item)&&!enteredKeys(item.api_keys).length&&!item.clear_api_keys);
  if(reentry.length){
    notifyProvider(`节点「${reentry.map(item=>item.id).join('、')}」的目标主机已变更：请重新填写 API Key（或勾选清空）后再保存；不会把既有密钥发往新主机`,true);
    return;
  }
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
    return true;
  }finally{
    state.providerSaving=false;
    if(editable)editable.inert=false;
    setDirty(state.dirty);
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
  const panel=$('#view-providers');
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
function applySnapshot(result){
  state.providers=Array.isArray(result.providers)?result.providers.map(normalizeProvider):[];
  state.providerBaselines=new Map(state.providers.map(item=>[item.id,{
    api_type:item.api_type,model:item.model,enabled:item.enabled,enable_proxy:Boolean(item.enable_proxy),stream:Boolean(item.stream),
    complete:item.complete,fallback_order:item.fallback_order
  }]));
  state.primary=result.primary_provider_id||'';
  state.storedPrimary=result.stored_primary_provider_id||'';
  state.storedPrimaryNode=result.stored_primary_node_id||state.storedPrimary;
  state.originalPrimary=state.storedPrimary;
  state.originalIds=new Set(state.providers.map(item=>item.id));
  state.primaryChosen=false;
  state.catalog=result.catalog||{version:1,api_types:[],groups:[],thinking_values:[],thinking_labels:{}};
  state.chatProviders=Array.isArray(result.chat_providers)?result.chat_providers.filter(item=>typeof item?.id==='string'):[];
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
      updateSidebarStatus();
      if(state.view==='playground')renderPlayground();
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

function quotaStatusText(item){return item.blocked?'黑名单':item.unlimited?'无限额度':'普通用户'}
function quotaStatus(item){const label=quotaStatusText(item);const kind=item.blocked?'blocked':item.unlimited?'unlimited':'';return `<span class="${kind}">${label}</span>`}
function quotaSortValue(item,key){if(key==='status')return quotaStatusText(item);if(key==='quota')return Math.max(0,Number(item.quota)||0);return String(item[key]||'')}
function sortedQuotaEntries(){const {key,direction}=state.quotaSort;const factor=direction==='desc'?-1:1;return state.quotas.map((item,index)=>({item,index})).sort((left,right)=>{const a=quotaSortValue(left.item,key);const b=quotaSortValue(right.item,key);let result=typeof a==='number'&&typeof b==='number'?a-b:String(a).localeCompare(String(b),'zh-CN',{numeric:true,sensitivity:'base'});if(!result)result=String(left.item.user_id||'').localeCompare(String(right.item.user_id||''),'zh-CN',{numeric:true,sensitivity:'base'});return result?result*factor:left.index-right.index})}
function renderQuotaSortHeaders(){document.querySelectorAll('[data-quota-sort]').forEach(button=>{const active=button.dataset.quotaSort===state.quotaSort.key;button.classList.toggle('active',active);button.setAttribute('aria-label',`按${button.firstChild.textContent.trim()}${active&&state.quotaSort.direction==='asc'?'降序':'升序'}排列`);const indicator=button.querySelector('.sort-indicator');if(indicator)indicator.textContent=active?(state.quotaSort.direction==='asc'?'▲':'▼'):'↕'})}
function syncQuotaField(target){const row=target.closest('[data-quota-index]');if(!row)return;const item=state.quotas[Number(row.dataset.quotaIndex)];if(target.dataset.quotaField==='quota'){item.quota=Math.max(0,Math.trunc(Number(target.value)||0));target.value=item.quota}else item.user_id=target.value.trim();setQuotaDirty(true)}
async function removeQuota(index){
  const item=state.quotas[index];
  if(!item||state.quotaSaving)return;
  const protectedRow=()=>{const {blocked,unlimited}=quotaFlags(item);return blocked||unlimited};
  if(protectedRow())return;
  if(!item.isNew){
    if(!await confirmAction(`将用户「${item.user_id}」的额度记录标记为删除？点击“保存全部配置”后才会删除。`))return;
    if(state.quotaSaving||state.quotas[index]!==item||protectedRow())return;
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
  const panel=$('#view-quotas');
  state.quotaSaving=true;
  if(panel)panel.inert=true;
  setQuotaDirty(state.quotaDirty);
  try{
    const result=await apiPost('quotas/save',payload);
    notify(result.message,!result.success);
    if(result.success){
      if(Array.isArray(result.quotas))applyQuotas(result.quotas);
      else await loadQuotas();
      return true;
    }
  }finally{
    state.quotaSaving=false;
    if(panel)panel.inert=false;
    setQuotaDirty(state.quotaDirty);
  }
}

/* Studio presentation helpers (from the handoff prototype) */
  const STYLE_OPTS = [
    { value:"None(无)", label:"None（无风格干预）" },
    { value:"default(通用)", label:"default（通用均衡）" },
    { value:"realistic(真人实拍)", label:"realistic（真人实拍）" },
    { value:"real3d(照片级三维渲染)", label:"real3d（照片级三维渲染）" },
    { value:"cg3d(风格化三维渲染)", label:"cg3d（风格化三维渲染）" },
    { value:"illustration(手绘插画)", label:"illustration（手绘插画）" },
    { value:"pixel(像素阵列)", label:"pixel（像素阵列）" },
    { value:"logo(LOGO 设计)", label:"logo（LOGO 设计）" },
    { value:"auto(自动)", label:"auto（由副脑自动判断）" }
  ];
  /* Custom Dropdown Component */
  function renderCustomSelect(container, options, currentVal, onChange, label=''){
    const current = options.find(o => o.value === currentVal) || options[0] || { value:"", label:"请选择" };
    container.innerHTML = `
      <div class="cselect">
        <button type="button" class="cselect-trigger" aria-expanded="false" ${label?`aria-label="${esc(label)}：${esc(current.label)}"`:''} ${options.length?'':'disabled'}>
          <span class="cselect-label">${esc(current.label)}</span>
          <svg class="cselect-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="6 9 12 15 18 9"/></svg>
        </button>
        <div class="cselect-menu">
          ${options.map(o => `
            <button type="button" class="cselect-opt ${o.value === current.value ? 'selected' : ''}" data-val="${esc(o.value)}">
              <span>${esc(o.label)}</span>
              ${o.value === current.value ? '<span class="cselect-check">✓</span>' : ''}
            </button>
          `).join("")}
        </div>
      </div>
    `;
    const root = container.querySelector(".cselect");
    const trig = root.querySelector(".cselect-trigger");
    trig.addEventListener("click", e => {
      e.stopPropagation();
      document.querySelectorAll('.cselect.open').forEach(el=>{if(el!==root)closeCustomSelect(el)});
      trig.setAttribute('aria-expanded',String(root.classList.toggle('open')));
    });
    root.querySelectorAll(".cselect-opt").forEach(btn => {
      btn.addEventListener("click", e => {
        e.stopPropagation();
        const val = btn.dataset.val;
        closeCustomSelect(root);
        onChange(val);
        renderCustomSelect(container, options, val, onChange, label);
        container.querySelector('.cselect-trigger')?.focus();
      });
    });
  }
  function closeCustomSelect(root){
    root.classList.remove('open');
    const trigger=root.querySelector('.cselect-trigger');
    trigger.setAttribute('aria-expanded','false');
    return trigger;
  }
  document.addEventListener('click',()=>document.querySelectorAll('.cselect.open').forEach(closeCustomSelect));
  const VIEW_META = {
    playground: ["创作测试台", "组织场景与角色，核对送往绘图节点的图文。"],
    personas: ["人设与素材库", "卡片式角色管理、外观摘要编辑与拖拽式参考图素材库"],
    tasks: ["任务画廊", "查看交付结果与生成时间线，收录成图或回到测试台。"],
    finished: ["成图素材库", "管理从画廊收录的成图，按当次角色与场景标注复用。"],
    prompts: ["提示词设置", "分组编辑管线模板。这里的草稿与其他配置分开保存。"],
    providers: ["绘图节点", "管理生图渠道、主节点优先级、即点即存开关与只读模型探测"],
    review: ["成图审查", "在交付前检查图像，设置重绘次数与未通过时的处理方式。"],
    quotas: ["额度与名单", "统一管理每日额度、签到区间、黑白名单与用户余额明细"],
    settings: ["系统与管线设置", "配置副脑、后台任务、参考图管线、百度增强与出站代理"]
  };
  function toggleHtml(id, label, desc, checked, badge=""){
    return `
      <div class="toggle-row">
        <div class="toggle-info">
          <div class="toggle-label">${esc(label)} ${badge}</div>
          <div class="toggle-desc">${esc(desc)}</div>
        </div>
        <label class="switch"><input type="checkbox" data-cfg-bool="${id}" data-setting="${id}" aria-label="${esc(label)}" ${checked ? 'checked' : ''}><span class="switch-track"></span><span class="switch-thumb"></span></label>
      </div>
    `;
  }

// 模板与其他设置共用同一份已保存快照，但不共用草稿和提交范围。
function isPromptField(path){
  return path==='optimizer_config.optimizer_prompt'||path==='reference_fallback_config.caption_prompt'||
    /^prompt_config\.[a-z][a-z0-9_]*$/.test(path);
}
function validPrompt(item){
  return ['title','group','help','default','field'].every(k=>typeof item?.[k]==='string')&&isPromptField(item.field)&&
    typeof settingAt(state.settingsBaseline,item.field)==='string'&&Array.isArray(item.tokens)&&
    item.tokens.every(t=>typeof t?.label==='string'&&typeof t.token==='string'&&t.token);
}
function promptValue(path){return state.promptEdits.get(path)??settingAt(state.settingsBaseline,path)}
function updatePromptBar(){
  const count=state.promptEdits.size, status=$('#prompts-status');
  const busy=state.promptSaving||state.promptLoading;
  $('#prompts-list').inert=state.promptSaving;
  $('#prompts-save').disabled=!count||busy||Boolean(state.configSaving);
  $('#prompts-discard').disabled=!count||busy;
  $('#prompts-retry').hidden=busy||state.prompts.length>0;
  $('#badge-prompts').hidden=!count;$('#badge-prompts').textContent=`草稿 ${count}`;
  status.classList.toggle('summary-error',Boolean(state.promptError));
  status.textContent=state.promptError||(state.promptLoading?'正在读取提示词…':state.promptSaving?'正在保存提示词…':
    count?`有 ${count} 项草稿。保存提示词不会提交其他配置。`:'留空跟随内置默认。点击每个模板右上角的 ? 查看上下文并插入占位符。');
}
function renderPrompts(){
  const groups=[...new Set(state.prompts.map(item=>item.group))];
  $('#prompt-index').innerHTML=groups.map((name,i)=>`<button type="button" class="btn btn-sm" data-prompt-group="${i}">${esc(name)}</button>`).join('');
  $('#prompts-list').innerHTML=groups.map((name,i)=>`<section class="card prompt-group" aria-labelledby="prompt-group-${i}">
    <h2 class="card-title" tabindex="-1" id="prompt-group-${i}">${esc(name)}</h2>
    ${state.prompts.filter(item=>item.group===name).map(({field,title})=>`<div class="prompt-field" data-prompt-field="${attr(field)}">
      <div class="row prompt-row"><label class="field-label" for="prompt-${field}">${esc(title)}</label>
        <button class="btn btn-sm prompt-help" type="button" data-prompt-help aria-haspopup="dialog" aria-label="${attr(title)}：说明与占位符">?</button></div>
      <textarea id="prompt-${field}" class="textarea" rows="5" spellcheck="false" placeholder="使用内置默认提示词"></textarea>
      <div class="row prompt-row"><span class="hint" data-prompt-status></span>
        <div class="row"><button type="button" class="btn btn-sm" data-prompt-fill>填入默认</button>
        <button type="button" class="btn btn-sm btn-ghost" data-prompt-reset>恢复默认</button></div></div>
    </div>`).join('')}
  </section>`).join('');
  for(const field of $('#prompts-list').querySelectorAll('[data-prompt-field]')){
    field.querySelector('textarea').value=promptValue(field.dataset.promptField);
    paintPromptField(field);
  }
  updatePromptBar();
}
function paintPromptField(field){
  const path=field.dataset.promptField, edited=state.promptEdits.has(path);
  const label=field.querySelector('[data-prompt-status]');
  label.classList.toggle('modified',edited);
  label.textContent=(edited?'草稿 · ':'')+(promptValue(path)?.trim()?'自定义':'跟随内置默认');
}
function editPrompt(textarea){
  const field=textarea.closest('[data-prompt-field]'),path=field.dataset.promptField;
  if(state.promptSaving||!state.prompts.some(item=>item.field===path))return;
  if(textarea.value===settingAt(state.settingsBaseline,path))state.promptEdits.delete(path);
  else state.promptEdits.set(path,textarea.value);
  state.promptError='';paintPromptField(field);updatePromptBar();
}
async function loadPrompts(){
  if(state.promptLoading||state.promptSaving||state.prompts.length)return;
  state.promptLoading=true;state.promptError='';updatePromptBar();
  try{
    if(!state.settingsLoaded)await loadSettings();
    const result=await apiGet('prompts'), items=result.prompts;
    if(!result.success)throw new Error(result.message);
    if(!Array.isArray(items)||!items.length||!items.every(validPrompt)||new Set(items.map(item=>item.field)).size!==items.length)
      throw new Error('提示词目录与当前配置不一致，请重新读取。');
    state.prompts=items;renderPrompts();
  }catch(error){state.promptError=error.message||'提示词读取失败，请重试。'}
  finally{state.promptLoading=false;updatePromptBar()}
}

function promptAction(button){
  const field=button.closest('[data-prompt-field]');
  const item=state.prompts.find(p=>p.field===field.dataset.promptField);
  if(!item||state.promptSaving)return;
  const textarea=field.querySelector('textarea');
  if(button.dataset.promptHelp===undefined){
    textarea.value=button.dataset.promptFill!==undefined?item.default:'';
    editPrompt(textarea);textarea.focus();return;
  }
  const start=textarea.selectionStart, end=textarea.selectionEnd;
  return openModal({title:item.title,desc:item.help,readOnly:true,
    content:`<div class="field"><strong>动态上下文</strong>
      <p class="card-sub">下列占位符在运行时替换。点击可插入光标处，或替换已选文字。</p>
      <div class="row prompt-tokens">${item.tokens.map(t=>`<button type="button" class="btn" data-prompt-token="${attr(t.token)}">${esc(t.label)} <code>${esc(t.token)}</code></button>`).join('')||'此模板没有可插入的占位符。'}</div></div>
      <div><strong>内置默认提示词</strong><pre class="pi-final">${esc(item.default)}</pre>
        <p class="card-sub">「填入默认」复制当前版本的模板，便于修改。「恢复默认」清空自定义内容，以后跟随插件更新。保存后生效。</p></div>`,
    setup:()=>{
      for(const option of $('#modal-content').querySelectorAll('[data-prompt-token]')){
        option.addEventListener('click',()=>{
          finishModal(false);textarea.focus();
          textarea.setRangeText(option.dataset.promptToken,start,end,'end');editPrompt(textarea);
        });
      }
    }});
}
async function savePrompts(){
  if(!state.promptEdits.size||state.promptSaving||state.configSaving)return;
  const settings={};
  for(const [path,value] of state.promptEdits)putSetting(settings,path,value);
  state.promptSaving=true;state.promptError='';updateSaveBar();
  try{
    const result=await apiPost('settings/save',{settings}),receipt=result.data??result;
    if(!result.success||receipt.success!==true||receipt.ok===false)throw new Error(result.message||receipt.message||'保存提示词失败。');
    // 只合并已确认的几个字段，保留其他配置草稿和并发开关的最新值。
    for(const [path,value] of state.promptEdits){
      if(settingAt(receipt.settings||{},path)!==value)throw new Error('提示词未按预期保存，请核对后重试。');
    }
    for(const [path,value] of state.promptEdits){
      putSetting(state.settingsBaseline,path,value);putSetting(state.config,path,value);
    }
    state.promptEdits.clear();invalidatePlayground();
    for(const field of $('#prompts-list').querySelectorAll('[data-prompt-field]'))paintPromptField(field);
    notify('提示词已保存。');
  }catch(error){state.promptError=`${error.message||'保存提示词失败。'} 草稿已保留。`;notify(state.promptError,true)}
  finally{state.promptSaving=false;updateSaveBar()}
}
async function discardPrompts(){
  if(state.promptSaving||!state.promptEdits.size||!await confirmAction('放弃本页所有提示词草稿？其他配置不受影响。','放弃草稿'))return;
  state.promptEdits.clear();state.promptError='';renderPrompts();
}

// 模型测试只取当前草稿里和本用途有关系的选择，不提交系统设置。
function modelRequest(purpose){
  const {optimizer_config:o,reference_decision_config:d,image_review_config:r}=state.config;
  if(purpose==='optimizer')return {purpose,provider_id:o.optimizer_provider_id||''};
  if(purpose==='vision')return {purpose,provider_id:o.vision_provider_id||''};
  if(purpose==='decision')return {purpose,provider_id:d.provider_id,mode:d.mode};
  if(purpose==='review')return {purpose,provider_id:r.provider_id,decision_provider_id:d?.provider_id||''};
}
function modelControl(purpose,label,id){
  return `<div class="field model-field"><span class="field-label">${label}</span>
    <div class="model-line"><div id="${id}"></div>
    <button type="button" class="btn" data-model-test="${purpose}" aria-label="测试模型：${label}">测试模型</button></div>
    <span role="status" class="card-sub" data-model-result="${purpose}"></span></div>`;
}
function paintModelTest(purpose){
  const probe=state.modelTests.get(purpose);
  if(!probe)return;
  if(probe.key!==JSON.stringify(modelRequest(purpose)))state.modelTests.delete(purpose);
  const active=state.modelTests.get(purpose);
  const button=$(`[data-model-test="${purpose}"]`),result=$(`[data-model-result="${purpose}"]`);
  if(!button||!result)return;
  button.disabled=Boolean(active?.pending);button.setAttribute('aria-busy',String(button.disabled));
  button.textContent=button.disabled?'测试中…':'测试模型';
  result.classList.toggle('summary-error',Boolean(active?.failed));
  result.classList.toggle('model-passed',Boolean(active&&!active.failed&&!active.pending));
  result.textContent=active?.message||'';
}
async function testModel(purpose){
  const body=modelRequest(purpose);
  if(!body||state.modelTests.get(purpose)?.pending)return;
  const probe={pending:true,key:JSON.stringify(body),message:'正在测试当前选择…'};
  state.modelTests.set(purpose,probe);paintModelTest(purpose);
  try{
    const result=await apiPost('models/test',body);
    const {online,elapsed_ms:ms,vision,message}=result;
    probe.failed=!result.success||online!==true||vision===false;
    const pieces=[online===true?'在线':online===false?'离线':'未确认在线状态'];
    if(Number.isFinite(ms)&&ms>=0)pieces.push(`${ms} ms`);
    pieces.push(vision===true?'视觉验证通过':vision===false?'视觉验证失败':'未验证视觉');
    if(message)pieces.push(message);
    probe.message=pieces.join(' · ');
  }catch(error){probe.failed=true;probe.message=`测试失败：${error.message||'未收到有效回执。'}`}
  finally{probe.pending=false;if(state.modelTests.get(purpose)===probe)paintModelTest(purpose)}
}

const COMPRESSION_PRESETS={
  fast:{label:'极速省流',max_edge:1024,jpeg_quality:75,target_mb:0.0625,min_mb:0.015625},
  balanced:{label:'均衡推荐',max_edge:1536,jpeg_quality:85,target_mb:0.125,min_mb:0.03125},
  quality:{label:'高清保真',max_edge:2560,jpeg_quality:95,target_mb:0.5,min_mb:0.125}
};
const COMPRESSION_KEYS=['max_edge','jpeg_quality','target_mb','min_mb'];
function compressionSize(mb){
  if(!Number.isFinite(mb))return '—';
  return mb>=1?`${mb} MB`:`${Number((mb*1024).toFixed(3))} KB`;
}
function compressionName(config){
  return Object.keys(COMPRESSION_PRESETS).find(key=>COMPRESSION_KEYS.every(k=>COMPRESSION_PRESETS[key][k]===config[k]));
}
function syncCompression(){
  const config=state.config.reference_compress_config;
  const name=compressionName(config);
  for(const option of $('#settings-panel').querySelectorAll('[data-compression]'))setActive(option,option.dataset.compression===name);
  $('#compression-summary').textContent=`${COMPRESSION_PRESETS[name]?.label||'自定义'} · ${config.max_edge===0?'不缩放':`最长边 ${config.max_edge??'—'} px`} · 质量 ${config.jpeg_quality??'—'}% · 目标 ${compressionSize(config.target_mb)} · 起点 ${compressionSize(config.min_mb)}`;
  $('#rv-target-mb').textContent=compressionSize(config.target_mb);
  $('#rv-min-mb').textContent=compressionSize(config.min_mb);
  $('#rv-max-edge').textContent=config.max_edge===0?'不缩放':`${config.max_edge??'—'}px`;
  $('#rv-jpeg-q').textContent=`${config.jpeg_quality??'—'}%`;
}
function applyCompression(name){
  if(!Object.hasOwn(COMPRESSION_PRESETS,name)||state.configSaving)return;
  for(const key of COMPRESSION_KEYS){
    const path=`reference_compress_config.${key}`,value=COMPRESSION_PRESETS[name][key];
    editSetting(path,value);
    const control=$(`[data-cfg-range="${path}"],[data-cfg-num="${path}"]`);
    control.value=value;control.removeAttribute('aria-invalid');
  }
  syncCompression();
}

  function renderSettings(){
    document.querySelectorAll("#settings-sub-seg .seg-btn").forEach(b => b.classList.toggle("active", b.dataset.sub === state.settingsSub));
    const c = state.config;
    const panel = $("#settings-panel");
    if(!state.settingsLoaded){if(!panel.textContent)panel.textContent='正在读取系统设置…';return}

    if (state.settingsSub === "optimizer"){
      const o = c.optimizer_config;
      panel.innerHTML = `
        <div class="card stack">
          <div class="card-head" style="margin-bottom:0"><div><h2 class="card-title">副脑提示词优化与识图配置</h2><p class="card-sub">模型测试使用当前选择，可能产生调用费用，不会保存草稿。</p></div></div>
          <div class="grid-3">
            ${toggleHtml("optimizer_config.enable_optimizer","启用副脑优化","在出图前由副脑整理并补全画面描述",o.enable_optimizer)}
            ${toggleHtml("optimizer_config.optimize_plain_draw","普通绘图也走副脑","关闭时仅人设/复杂场景调用副脑",o.optimize_plain_draw)}
            ${toggleHtml("optimizer_config.fallback_style_injection","降级注入风格后缀","副脑失败时自动附加默认风格描述",o.fallback_style_injection)}
          </div>
          <div class="grid-3">
            ${modelControl('optimizer','副脑与文字摘要模型','set-opt-prov')}
            ${modelControl('vision','视觉打标与视觉摘要模型','set-vis-prov')}
            <div class="field"><span class="field-label">副脑成像基准风格</span><div id="set-opt-style"></div></div>
          </div>
          <p class="card-sub">视觉打标与视觉摘要需单独指定识图模型。测试视觉能力时会发送一张验证图。</p>
          ${toggleHtml('optimizer_config.smart_parameters','副脑自动决策参数','即时保存。调用副脑时可建议尺寸与思考强度，手动指定的参数优先。',o.smart_parameters)}
          <div><button class="btn" type="button" data-open-prompts>编辑副脑等提示词</button></div>
        </div>
      `;
      renderCustomSelect($("#set-opt-prov"), chatOptions(o.optimizer_provider_id), o.optimizer_provider_id, v=>editSetting('optimizer_config.optimizer_provider_id',v));
      renderCustomSelect($("#set-vis-prov"), providerOptions(o.vision_provider_id,state.settingsChatProviders,'未指定识图模型'), o.vision_provider_id, v=>editSetting('optimizer_config.vision_provider_id',v),'视觉打标与视觉摘要模型');
      renderCustomSelect($("#set-opt-style"), STYLE_OPTS, o.optimizer_style, v=>editSetting('optimizer_config.optimizer_style',v));
    }

    if (state.settingsSub === "task"){
      const t = c.task_config;
      panel.innerHTML = `
        <div class="card stack">
          <div class="card-head" style="margin-bottom:0"><div><h2 class="card-title">后台任务、并发与群聊配文</h2><p class="card-sub">控制绘图并发、提示词注入和群聊结果交付</p></div></div>
          <div class="grid-4">
            <div class="field"><span class="field-label">单任务总超时（秒）</span><input type="number" class="input" data-cfg-num="task_config.generation_timeout" value="${esc(t.generation_timeout)}"></div>
            <div class="field"><span class="field-label">最大并发任务数</span><input type="number" class="input" data-cfg-num="task_config.max_concurrent_tasks" value="${esc(t.max_concurrent_tasks)}"></div>
            <div class="field"><span class="field-label">LLM 调用重试次数</span><input type="number" class="input" data-cfg-num="task_config.llm_retry" value="${esc(t.llm_retry)}"></div>
            <label class="field"><span class="field-label">合照同行上限（1–5 人）</span>
              <input type="number" class="input" min="1" max="5" step="1" required data-cfg-num="persona_config.max_companions" value="${esc(c.persona_config.max_companions)}">
              <span class="card-sub">${c.persona_config.max_companions===0?'旧设置已关闭合照，填写人数可启用。':'不含主角，还受节点参考图上限约束。'}</span></label>
          </div>
          <div class="grid-2">
            ${toggleHtml("task_config.debug_mode","调试模式 (debug_mode)","开启后群内展示脱敏报错并记录完整出站提示词；关闭则优雅圆场",t.debug_mode,'<span class="pill warn">排障</span>')}
            ${toggleHtml("task_config.llm_caption","主动 LLM 配文","出图成功时附带角色口吻配文",t.llm_caption)}
            ${toggleHtml("task_config.llm_caption_pregen","预生成成功版配文","并行预生成配文降低交付延迟",t.llm_caption_pregen)}
            ${toggleHtml("task_config.at_trigger_user","结果 @ 触发者","群聊交付结果图时自动 @ 发起用户",t.at_trigger_user)}
            ${toggleHtml("task_config.inject_identity_summary","注入人设外观摘要","换装时可关闭。预览和出图仍使用角色参考图，不改已保存的摘要。",t.inject_identity_summary!==false)}
            ${toggleHtml("task_config.inject_reference_note","注入参考图关系声明","按实发编号说明外部图、身份、服装和场景图的分工",t.inject_reference_note)}
          </div>
        </div>
      `;
    }

    if (state.settingsSub === "reference"){
      const rc = c.reference_compress_config;
      const rf = c.reference_fallback_config;
      const rd = c.reference_decision_config;
      panel.innerHTML = `
        <div class="stack">
          ${rd?`<div class="card stack decision-settings">
            <div>
              <h2 class="card-title">服装与场景决策</h2>
              <p class="card-sub">优先保留核心必传图。一次决策可选服装和一个候选场景，没有匹配就不补选。关闭时沿用原有角色采样。</p>
            </div>
            ${toggleHtml('reference_decision_config.enable','启用参考图决策','开关即时保存。预览和出图都可能调用决策模型并产生费用。',rd.enable)}
            ${toggleHtml('reference_decision_config.skip_with_external','有外部图时跳过决策','避免覆盖仿拍需求。不影响核心必传图和手动载入的场景。',rd.skip_with_external!==false)}
            <div class="grid-3">
              ${modelControl('decision','决策 Provider','set-decision-provider')}
              <div class="field"><span class="field-label">决策方式</span><div id="set-decision-mode"></div></div>
              <label class="field"><span class="field-label">服装上限（1–8 张）</span>
                <input class="input" type="number" min="1" max="8" step="1" required data-cfg-num="reference_decision_config.max_dynamic" value="${esc(rd.max_dynamic)}">
              </label>
            </div>
            <p class="card-sub">测试使用当前模型和决策方式，可能计费。标签模式读取标注和场景简介。视觉直选需选择支持图片的聊天模型，会发送候选缩略图；不支持或调用失败时回退到标签决策。</p>
          </div>`:''}
          <div class="card stack">
            <div class="card-head" style="margin-bottom:0"><div><h2 class="card-title">参考图压缩管线 <span class="pill good">强烈建议开启</span></h2><p class="card-sub">避免多张原图走代理上行时触碰 180s 节点超时</p></div></div>
            <div class="grid-2">
              ${toggleHtml("reference_compress_config.enable","启用参考图压缩","按最长边与目标体积自动压缩上行参考图",rc.enable)}
              ${toggleHtml("reference_compress_config.keep_alpha","保留透明通道","开启后 PNG 透明图不转为 JPEG",rc.keep_alpha)}
            </div>
            <div class="compression-choices" role="group" aria-label="参考图压缩档位">
              ${Object.entries(COMPRESSION_PRESETS).map(([name,preset])=>`<button type="button" class="btn" data-compression="${name}">
                <strong>${preset.label}</strong><span>${preset.max_edge} px · ${compressionSize(preset.target_mb)}</span></button>`).join('')}
            </div>
            <p class="card-sub" id="compression-summary" role="status"></p>
            <details id="compression-advanced">
            <summary>高级参数</summary>
            <div class="grid-2">
              <div class="field">
                <span class="field-label">最长边上限（像素）</span>
                <div class="range-row"><input type="range" aria-label="最长边上限（像素）" min="0" max="4096" step="1" data-cfg-range="reference_compress_config.max_edge" value="${esc(rc.max_edge)}"><span class="range-val" id="rv-max-edge">${esc(rc.max_edge)}px</span></div>
              </div>
              <div class="field">
                <span class="field-label">JPEG 起始质量</span>
                <div class="range-row"><input type="range" aria-label="JPEG 起始质量" min="40" max="95" step="1" data-cfg-range="reference_compress_config.jpeg_quality" value="${esc(rc.jpeg_quality)}"><span class="range-val" id="rv-jpeg-q">${esc(rc.jpeg_quality)}%</span></div>
              </div>
              <label class="field"><span class="field-label">目标体积（MB）<span id="rv-target-mb"></span></span><input type="number" min="0.03125" max="2" step="any" required class="input" data-cfg-num="reference_compress_config.target_mb" value="${esc(rc.target_mb)}"></label>
              <label class="field"><span class="field-label">触发压缩起点（MB）<span id="rv-min-mb"></span></span><input type="number" min="0" max="1" step="any" required class="input" data-cfg-num="reference_compress_config.min_mb" value="${esc(rc.min_mb)}"></label>
            </div>
            <p class="card-sub">最长边设为 0 时不缩放。低于起点的图片跳过压缩。1 MB = 1024 KB。选择档位会替换以上四项。</p>
            </details>
          </div>

          <div class="card stack">
            <div class="card-head" style="margin-bottom:0"><div><h2 class="card-title">参考图文字降级</h2><p class="card-sub">当上游节点拒收参考图时，自动由识图模型转译为文字描述后重试</p></div></div>
            <div class="grid-2">
              ${toggleHtml("reference_fallback_config.enable","启用参考图文字降级","节点不支持传图时自动走纯文字回退",rf.enable)}
              ${toggleHtml("reference_fallback_config.notify_user","告知用户已降级","发生文字降级时在群内轻提示",rf.notify_user)}
            </div>
            <div class="grid-3">
              <div class="field"><span class="field-label">每节点纯文字重试次数</span><input type="number" class="input" data-cfg-num="reference_fallback_config.max_retries_per_node" value="${esc(rf.max_retries_per_node)}"></div>
              <div class="field"><span class="field-label">降级说明字数上限</span><input type="number" class="input" data-cfg-num="reference_fallback_config.caption_max_chars" value="${esc(rf.caption_max_chars)}"></div>
              <div class="field"><span class="field-label">降级阶段超时（秒）</span><input type="number" class="input" data-cfg-num="reference_fallback_config.timeout_seconds" value="${esc(rf.timeout_seconds)}"></div>
            </div>
            <div><button class="btn" type="button" data-open-prompts>编辑降级识图等提示词</button></div>
          </div>
        </div>
      `;
      syncCompression();
      if(rd){
        const modes=[{value:'tags',label:'标签极速决策'},{value:'vision',label:'视觉直选'}];
        const options=providerOptions(rd.provider_id,state.decisionProviders,'宿主默认决策');
        renderCustomSelect($('#set-decision-provider'),options,rd.provider_id,v=>editSetting('reference_decision_config.provider_id',v),'决策 Provider');
        renderCustomSelect($('#set-decision-mode'),modes,rd.mode,v=>editSetting('reference_decision_config.mode',v),'决策方式');
      }
    }

    if (state.settingsSub === "baidu"){
      const b = c.baidu_config;
      panel.innerHTML = `
        <div class="card stack">
          <div class="card-head" style="margin-bottom:0"><div><h2 class="card-title">百度图像增强（共享凭据）</h2><p class="card-sub">支持出图后自动清晰度增强与无损放大</p></div></div>
          <div class="grid-3">
            ${toggleHtml("baidu_config.enable_enhance","启用清晰度增强","调用百度清晰度增强接口优化细节",b.enable_enhance)}
            ${toggleHtml("baidu_config.enable_upscale","启用无损放大","提升低分辨率结果图的输出像素",b.enable_upscale)}
            ${toggleHtml("baidu_config.enable_proxy","百度请求走出站代理","开启后使用全局 proxy_url 代理",b.enable_proxy)}
          </div>
          <div class="grid-3">
            ${toggleHtml("baidu_config.enable_color_enhance","启用色彩增强","改善成品的色彩表现",b.enable_color_enhance)}
            ${toggleHtml("baidu_config.enable_contrast_enhance","启用对比度增强","改善成品的明暗对比",b.enable_contrast_enhance)}
            ${toggleHtml("baidu_config.enable_dehaze","启用图像去雾","减少雾霾或灰蒙感",b.enable_dehaze)}
          </div>
          <div class="grid-2">
            <div class="field"><span class="field-label">百度 API Key</span>${baiduSecretField('api_key',b.api_key)}</div>
            <div class="field"><span class="field-label">百度 Secret Key</span>${baiduSecretField('secret_key',b.secret_key)}</div>
            <div class="field"><span class="field-label">单张处理超时（秒）</span><input type="number" class="input" data-cfg-num="baidu_config.timeout_seconds" value="${esc(b.timeout_seconds)}"></div>
            <div class="field"><span class="field-label">共享单张上限（MB）</span><input type="number" class="input" data-cfg-num="baidu_config.max_image_mb" value="${esc(b.max_image_mb)}"></div>
          </div>
        </div>
      `;
    }

    if (state.settingsSub === "network"){
      const s = c.storage_config;
      panel.innerHTML = `
        <div class="card stack">
          <div class="card-head" style="margin-bottom:0"><div><h2 class="card-title">网络代理、存储与全局开关</h2><p class="card-sub">集中管理出站代理和临时图片存储</p></div></div>
          <div class="field">
            <span class="field-label">出站代理地址 (proxy_url)</span>
            <input type="text" class="input input-mono" data-cfg-top="proxy_url" placeholder="${state.settingsBaseline.proxy_url===MASKED_SECRET?MASKED_SECRET+'（留空保留）':'http://127.0.0.1:7890'}" autocomplete="off">
            ${state.settingsBaseline.proxy_url===MASKED_SECRET?'<button type="button" class="btn btn-sm btn-danger" data-clear-proxy>清空已保存的代理</button>':''}
          </div>
          <div class="grid-2">
            <div class="field"><span class="field-label">单张参考图上传上限（MB）</span><input type="number" class="input" data-cfg-num="storage_config.max_upload_mb" value="${esc(s.max_upload_mb)}"></div>
            <div class="field"><span class="field-label">临时图片缓存上限（MB）</span><input type="number" class="input" data-cfg-num="storage_config.temp_cache_mb" value="${esc(s.temp_cache_mb)}"></div>
          </div>
          <div class="grid-3">
            ${toggleHtml("storage_config.block_private_networks","阻止访问私网 (SSRF 保护)","禁止图片下载与节点探测访问内网 IP",s.block_private_networks)}
            ${toggleHtml("log_with_bot_id","日志区分机器人实例","多实例部署时在日志中标注 Bot ID",c.log_with_bot_id)}
            ${toggleHtml("template_override","允许模板名覆写主节点模型","兼容旧版模板/模型写法（通常不建议开启）",c.template_override,'<span class="pill warn">慎开</span>')}
          </div>
        </div>
      `;
    }
    for(const purpose of state.modelTests.keys())paintModelTest(purpose);
    for(const input of panel.querySelectorAll('[data-cfg-str],[data-cfg-top]')){
      const key=input.dataset.cfgStr||input.dataset.cfgTop;
      if(SECRET_SETTING.has(key)||key==='proxy_url'){
        const value=settingAt(c,key);input.value=value===MASKED_SECRET?'':value||'';
      }
    }
    refreshSettingDependencies();
  }

function switchMarkup(field,label,item){
  return `<label class="switch" title="${esc(label)}"><input type="checkbox" aria-label="${esc(label)}" data-field="${field}" ${nodeToggleAttrs(item,field)}><span class="switch-track"></span><span class="switch-thumb"></span></label>`;
}
function renderProvider(item,index){
  const expanded=state.expanded.has(index);
  const optionMount=field=>`<div data-node-select="${field}"></div>`;
  const input=(field,label,type='text',constraints='')=>`<label class="field"><span class="field-label">${label}</span><input type="${type}" class="input input-mono" data-field="${field}" value="${esc(item[field])}" ${constraints}></label>`;
  const parameter=(field,label,help='')=>{
    const error=nodeParameterError(field,item[field]), key=`provider-param-${index}-${field}`;
    return `<div class="field"><label class="field-label" for="${key}">${label}</label>
      <input id="${key}" class="input input-mono" type="text" ${field==='default_size'?'spellcheck="false"':'inputmode="numeric"'}
        data-field="${field}" value="${esc(item[field])}" aria-invalid="${Boolean(error)}" aria-describedby="${key}-error${help?' '+key+'-help':''}">
      ${help?`<span class="hint" id="${key}-help">${help}</span>`:''}
      <span class="hint field-error" id="${key}-error" data-node-param-error ${error?'':'hidden'}>${esc(error)}</span></div>`;
  };
  const clear=item.api_keys_configured?`<label class="warn-line"><input type="checkbox" data-field="clear_api_keys" ${item.clear_api_keys?'checked':''}> 清空已保存的 API Key（保存前确认）</label>`:'';
  return `<article class="node-card provider-node ${item.primary?'is-primary':''} ${expanded?'expanded':''}" data-index="${index}" data-api-type="${esc(item.api_type)}">
    <div class="node-head">
      <div class="node-left"><button type="button" class="primary-btn ${item.primary?'active':''}" data-primary="${index}" aria-label="${item.primary?'主节点':'设置为主节点'}">${item.primary?'★ 主节点':'☆ 设为主节点'}</button>
        <div class="node-info"><div class="row provider-title-line"><strong class="node-name">${esc(item.id||'（未命名）')}</strong>${providerBadges(item,index)}</div><div class="node-sub node-meta">${providerMeta(item,index)}</div></div></div>
      <div class="node-actions"><div class="row" style="gap:6px">
        <button type="button" class="btn btn-icon sm" title="上移优先级" data-move="-1" ${index===0?'disabled':''}>↑</button>
        <button type="button" class="btn btn-icon sm" title="下移优先级" data-move="1" ${index===state.providers.length-1?'disabled':''}>↓</button>
      </div><div class="row" style="gap:8px">${switchMarkup('enabled','启用 / 停用该节点',item)}
        <button type="button" class="btn btn-sm" data-expand="${index}" aria-expanded="${expanded}" aria-controls="node-fields-${index}">${expanded?'收起':'配置详情'}</button></div></div>
    </div>
    <div class="node-body" id="node-fields-${index}">
      <div class="grid-2">
        <div class="field"><span class="field-label">接口协议类型</span>${optionMount('api_type')}</div>
        ${input('model','默认出图模型')}
        <div class="protocol-fields stack">${renderProtocolFields(item,index)}</div>
        <div class="field"><span class="field-label">思考深度控制</span>${optionMount('thinking')}<span class="hint" data-thinking-hint>${thinkingHint(item)}</span></div>
      </div>
      <div class="grid-2">
        <div class="field"><label class="field-label" for="provider-key-${index}">API 密钥（每行一个轮询） ${item.api_keys_configured?'· 已配置':''}</label>
          <textarea id="provider-key-${index}" class="textarea input-mono" rows="2" data-field="api_keys" placeholder="${item.api_keys_configured?MASKED_SECRET+'（留空保留）':'输入密钥'}" spellcheck="false" autocomplete="off"></textarea>${clear}</div>
        <div class="toggle-row"><span>走出站代理</span>${switchMarkup('enable_proxy','走出站代理',item)}</div>
      </div>
      ${renderProbe(item,index)}
      <details class="fold"><summary>回退与请求参数</summary><div class="fold-body grid-2">
        ${input('id','节点 ID','text',item.isNew?'maxlength="128"':'readonly aria-readonly="true"')}
        <label class="field"><span class="field-label">备用模型（每行一个）</span><textarea class="textarea input-mono" rows="2" data-field="available_models">${esc(lineList(item.available_models).join('\n'))}</textarea></label>
        ${input('fallback_order','回退顺序（小者先试）','number','step="1"')}
        ${parameter('timeout','单次超时（秒）','至少 10 秒，须为整数。')}
        ${parameter('reference_image_limit','单次绘图参考图总上限（0 = 不限，非单人张数）')}
        ${parameter('default_size','默认尺寸（可留空）',defaultSizeHint(item.api_type))}
      </div></details>
      <div class="row" style="justify-content:space-between;padding-top:6px;border-top:1px solid var(--border)">
        ${item.isNew?'<span class="hint">新节点需保存后才参与调用</span>':`<button type="button" class="btn btn-sm" data-provider-rename="${index}">重命名节点</button>`}
        <button type="button" class="btn btn-sm btn-danger" data-provider-delete="${index}">删除该节点</button>
      </div>
    </div></article>`;
}
function hydrateProviderSelects(root,item,index){
  const node=root.querySelector?.(`[data-index="${index}"]`);
  if(!node)return;
  const options={
    api_type:(state.catalog.api_types||[]).map(entry=>({value:entry.value,label:entry.label||entry.value})),
    thinking:thinkingValues().map(value=>({value,label:thinkingLabel(value)}))
  };
  for(const [field,values] of Object.entries(options)){
    if(!values.some(option=>option.value===item[field]))values.push({value:item[field]||'',label:item[field]||'跟随默认'});
    renderCustomSelect(node.querySelector(`[data-node-select="${field}"]`),values,item[field],value=>syncProviderField({value,type:'select',dataset:{field},closest:()=>node}));
  }
}
function addProvider(id){
  if(providerWriteBusy()||!state.providersLoaded)return;
  if(state.originalIds.has(id)||state.providers.some(item=>item.id===id)){notify('节点 ID 已存在或待删除，请使用其他 ID。',true);return}
  if(!validNodeId(id)){notify('节点 ID 需为 1–128 字符，不能含斜线、反斜线或控制字符。',true);return}
  const api_type=state.catalog.api_types?.find(entry=>entry.value==='openai_image')?.value||state.catalog.api_types?.[0]?.value;
  if(!api_type){notify('未读取可用接口协议，请刷新后重试。',true);return}
  const added=normalizeProvider({isNew:true,id,api_type,enabled:true,model:'',reference_image_limit:0,available_models:[],base_url:defaultBaseUrl(api_type),api_keys_configured:false,default_size:'1024x1024',timeout:180,astrbot_provider_id:'',stream:false,enable_proxy:false,fallback_order:Math.max(0,...state.providers.map(item=>Number(item.fallback_order)||0))+1,complete:false,thinking:''});
  state.providers.push(added);
  state.expanded.add(state.providers.length-1);
  setDirty();renderProviders();
}
function validNodeId(id){return Boolean(id)&&[...id].length<=128&&!/[\\/\x00-\x1f\x7f-\x9f]/.test(id)}
function moveProvider(index,direction){
  if(providerWriteBusy())return;
  const next=index+direction;
  if(!state.providers[index]||!state.providers[next])return;
  const expanded=new Set(state.expanded);
  [state.providers[index],state.providers[next]]=[state.providers[next],state.providers[index]];
  state.expanded=new Set([...expanded].map(i=>i===index?next:i===next?index:i));
  state.providers.forEach((item,i)=>{item.fallback_order=i});
  setDirty();renderProviders();
}
function setProviderPrimary(index){
  const item=state.providers[index];
  if(!item||providerWriteBusy())return;
  state.primary=item.id;
  state.primaryChosen=true;
  state.providers.forEach((row,i)=>{row.primary=row===item;refreshProviderHeader(providerNode(row),row,i)});
  setDirty();renderProviderSummary();
  if(!item.enabled)notify('该节点已停用：启用后才会参与调用。');
}

/* Settings use field-level drafts; immediate switches never submit or replace them. */
const SETTINGS_GROUPS=['optimizer_config','task_config','persona_config','storage_config','reference_compress_config','reference_fallback_config','baidu_config','quota_config'];
const SETTINGS_TOGGLE_ROUTES=new Map(Object.entries({
  'reference_compress_config.enable':'reference_compress','reference_compress_config.keep_alpha':'reference_compress',
  'reference_fallback_config.enable':'reference_fallback','reference_fallback_config.notify_user':'reference_fallback',
  'baidu_config.enable_enhance':'baidu','baidu_config.enable_upscale':'baidu','baidu_config.enable_proxy':'baidu',
  'baidu_config.enable_color_enhance':'baidu','baidu_config.enable_contrast_enhance':'baidu','baidu_config.enable_dehaze':'baidu',
  'task_config.debug_mode':'task'
}));
const SECRET_SETTING=new Set(['baidu_config.api_key','baidu_config.secret_key']);
const QUOTA_CONTROLS={'q-enable':'enable_quota','q-daily-refresh':'enable_daily_refresh','q-checkin':'enable_checkin','q-daily-target':'daily_quota_target','q-checkin-min':'daily_checkin_quota_min','q-checkin-max':'daily_checkin_quota_max'};
function record(value){return value&&typeof value==='object'&&!Array.isArray(value)}
function clone(value){return JSON.parse(JSON.stringify(value))}
function settingAt(source,path){const [group,field]=path.split('.');return field?source[group]?.[field]:source[group]}
function putSetting(target,path,value){const [group,field]=path.split('.');if(field)(target[group]??={})[field]=value;else target[group]=value}
const REVIEW_DIMENSIONS={
  safety:['内容安全','检查不宜发送的内容。开启后，安全审查未通过或不可用都不发送。'],
  defects:['画面质量','检查肢体畸形、画面破损等明显缺陷。'],
  semantics:['语义一致性','只对照最终场景，检查主体缺失、人数错误或明显跑题。']
};
const REVIEW_LEVELS={lenient:'宽松 ≥ 3',standard:'标准 ≥ 2',strict:'严格 ≥ 1'};
const REVIEW_POLICIES={block:'不发送',warn:'警告后发送'};
const REVIEW_LIMITS={max_redraws:['最多重绘',0,2],timeout_seconds:['单次审查超时',3,60],network_retries:['审查网络重试次数',0,2]};
function reviewConfigError(c){
  if(!record(c)||typeof c.enable!=='boolean'||typeof c.provider_id!=='string'||typeof c.final_policy!=='string'||!Object.hasOwn(REVIEW_POLICIES,c.final_policy)||
    !Object.keys(REVIEW_DIMENSIONS).every(key=>typeof c[key]==='boolean'&&typeof c[key+'_level']==='string'&&Object.hasOwn(REVIEW_LEVELS,c[key+'_level'])))return '成图审查设置无效，请刷新核对。';
  for(const [key,[label,min,max]] of Object.entries(REVIEW_LIMITS)){
    if(!Number.isInteger(c[key])||c[key]<min||c[key]>max)return `${label}请填写 ${min} 到 ${max} 之间的整数。`;
  }
}
function renderReview(){
  const panel=$('#review-panel'), c=state.config.image_review_config;
  if(!c){panel.textContent='当前插件版本不支持成图审查。';return}
  const choice=(key,label,choices)=>`<div class="segmented" role="group" aria-label="${label}">${Object.entries(choices).map(([v,text])=>
    `<button type="button" class="seg-btn${c[key]===v?' active':''}" data-review-choice="${key}" data-val="${v}" aria-pressed="${c[key]===v}">${text}</button>`).join('')}</div>`;
  const number=(key,unit)=>{
    const [label,min,max]=REVIEW_LIMITS[key];
    return `<label class="field"><span class="field-label">${label}（${min}–${max} ${unit}）</span>
      <input class="input" type="number" min="${min}" max="${max}" step="1" required data-cfg-num="image_review_config.${key}" value="${esc(c[key])}"></label>`;
  };
  panel.innerHTML=`<div class="card stack review-settings">
      ${toggleHtml('image_review_config.enable','启用成图审查','发送前将成图交给审查模型。审查与重绘可能产生额外费用。',c.enable)}
      ${modelControl('review','审查模型','set-review-provider')}
      <p class="card-sub">选择支持识图的模型。留空时复用参考图决策模型。测试使用当前选择并发送验证图，可能计费。</p>
      <div class="grid-2">
        ${number('timeout_seconds','秒')}
        ${number('network_retries','次')}
      </div>
      <p class="card-sub">超时、断连或限流时重试审查同一张图，不重绘。设为 0 可关闭网络重试。</p>
      <p class="card-sub">开关即时保存。其他更改请点击「保存全部配置」。</p>
    </div>
    <div class="card review-settings">
      <h2 class="card-title">审查项目</h2>
      <p class="card-sub">严重度从 0 到 3，达到所选阈值即不通过。0 表示未发现问题。</p>
      ${Object.entries(REVIEW_DIMENSIONS).map(([key,[label,desc]])=>`<div class="review-rule">
        ${toggleHtml('image_review_config.'+key,label,desc,c[key])}
        ${choice(key+'_level',label+'阈值',REVIEW_LEVELS)}
      </div>`).join('')}
    </div>
    <div class="card stack review-settings">
      <div><h2 class="card-title">重绘与交付</h2>
        <p class="card-sub">重绘次数设为 0 时直接执行以下策略。策略只适用于质量和语义。启用安全审查后，检查失败或不可用都不发送。</p></div>
      <div class="review-fields">
        <div class="field"><span class="field-label">质量或语义仍未通过</span>${choice('final_policy','最终处理方式',REVIEW_POLICIES)}</div>
        ${number('max_redraws','次')}
      </div>
    </div>`;
  paintModelTest('review');
  // 目录同时支持专用决策和视觉聊天模型，重复的 ID 只呈现一次。
  const providers=new Map([...state.settingsChatProviders,...state.decisionProviders].map(item=>[item.id,item]));
  renderCustomSelect($('#set-review-provider'),providerOptions(c.provider_id,[...providers.values()],'复用参考图决策模型'),c.provider_id,v=>editSetting('image_review_config.provider_id',v),'审查模型');
}
function refreshSettingsViews(){
  updateSidebarStatus();
  renderSettings();renderQuotaPolicy();renderReview();renderFinishedPolicy();
  if(state.view==='playground')renderPlayground();
}
function applySettings(result){
  const data=result.data??result;
  if(result.success!==true||data.success!==true||data.ok===false)throw new Error(result.message||data.message||'读取系统设置失败。');
  if(!record(data.settings)||!SETTINGS_GROUPS.every(group=>record(data.settings[group]))||!Array.isArray(data.chat_providers))throw new Error('系统设置回执缺少配置组或 Provider 列表。');
  // 旧版回执没有决策组：不显示不可保存的控件；新版则校验这个组和独立 Provider 目录。
  const decision=data.settings.reference_decision_config;
  if(decision!==undefined||state.settingsBaseline.reference_decision_config!==undefined){
    if(!record(decision)||typeof decision.enable!=='boolean'||(decision.skip_with_external!==undefined&&typeof decision.skip_with_external!=='boolean')||typeof decision.provider_id!=='string'||
      !['tags','vision'].includes(decision.mode)||!validDynamicLimit(decision.max_dynamic)||!Array.isArray(data.decision_providers)){
      throw new Error('系统设置回执缺少有效的参考图决策配置或模型列表。');
    }
  }
  const policy=data.settings.finished_library_config;
  if((policy!==undefined||state.settingsBaseline.finished_library_config!==undefined)&&
    (typeof policy?.enable!=='boolean'||!validCooldown(policy.cooldown_seconds)))throw new Error('系统设置回执缺少有效的成图素材库配置。');
  const review=data.settings.image_review_config;
  if(review!==undefined||state.settingsBaseline.image_review_config!==undefined){
    const problem=reviewConfigError(review);if(problem)throw new Error(problem);
  }
  state.settingsBaseline=clone(data.settings);
  state.config=clone(data.settings);
  state.settingsChatProviders=data.chat_providers.filter(item=>typeof item?.id==='string');
  state.decisionProviders=decision?data.decision_providers.filter(item=>typeof item?.id==='string'&&item.id):[];
  state.settingsLoaded=true;
}
let settingsLoad;
function loadSettings(){
  if(settingsLoad)return settingsLoad;
  settingsLoad=(async()=>{
    try{applySettings(await apiGet('settings'));refreshSettingsViews()}
    catch(error){$('#review-panel').textContent=$('#settings-panel').textContent=error.message||'读取系统设置失败。';throw error}
    finally{settingsLoad=null}
  })();
  return settingsLoad;
}
function editSetting(path,value){
  if(!state.settingsLoaded||state.configSaving||isPromptField(path))return;
  putSetting(state.config,path,value);
  if(path.endsWith('provider_id')||path==='reference_decision_config.mode')for(const purpose of state.modelTests.keys())paintModelTest(purpose);
  const original=settingAt(state.settingsBaseline,path);
  const same=JSON.stringify(value)===JSON.stringify(original)||(SECRET_SETTING.has(path)&&(!value||value===MASKED_SECRET))||(path.startsWith('baidu_config.clear_')&&!value);
  if(same)state.settingsEdits.delete(path);else state.settingsEdits.set(path,value);
  updateSaveBar();
}
function toggleSettingsField(target,path){
  if(!state.settingsLoaded||state.configSaving)return;
  const group=SETTINGS_TOGGLE_ROUTES.get(path);
  if(!group){
    if(!path.startsWith('baidu_config.clear_'))return commitSettingSwitch(path,target);
    if(target.checked){
      const key=path.replace('clear_','');
      editSetting(key,'');
      const input=$(`#settings-panel [data-cfg-str="${key}"]`);if(input)input.value='';
    }
    editSetting(path,Boolean(target.checked));return;
  }
  const field=path.split('.')[1];
  const baseline=state.settingsBaseline[path.split('.')[0]];
  if(!baseline)return;
  const key=toggleKey(['group',group],field);
  return commitToggle({key,body:{group,field,value:Boolean(target.checked)},baseline,
    readTarget:()=>[...$('#settings-panel').querySelectorAll('[data-cfg-bool]')].find(el=>el.dataset.cfgBool===path)||target,
    onPending:()=>{
      const node=$('#settings-panel').querySelector(`[data-cfg-bool="${path}"]`);
      if(node)node.disabled=settingsToggleBlocked(path);
    },
    apply:value=>{putSetting(state.config,path,value);updateSidebarStatus();invalidatePlayground()}
  }).then(()=>refreshSettingDependencies());
}
function settingSwitchTarget(path){
  if(path==='finished_library_config.enable')return $('#finished-enable');
  if(path.startsWith('quota_config.')){
    const id=Object.keys(QUOTA_CONTROLS).find(id=>'quota_config.'+QUOTA_CONTROLS[id]===path);
    return id?$('#'+id):null;
  }
  const panel=path.startsWith('image_review_config.')?'review-panel':'settings-panel';
  return $(`#${panel} [data-cfg-bool="${path}"]`);
}
async function commitSettingSwitch(path,target){
  const key=toggleKey(['settings'],path);
  const active=state.pendingToggles.get(key);
  const previous=Boolean(settingAt(state.settingsBaseline,path));
  const value=Boolean(target.checked);
  if(active||previous===value){syncSwitch(settingSwitchTarget(path)||target,active?.value??previous,Boolean(active));return}
  state.pendingToggles.set(key,{value});
  const paint=(checked,busy)=>{const el=settingSwitchTarget(path)||target;syncSwitch(el,checked,busy);el.disabled=busy};
  paint(value,true);updateSaveBar();
  let committed=previous;
  try{
    const settings={};putSetting(settings,path,value);
    const result=await apiPost('settings/save',{settings});
    if(!result.success)throw new Error(result.message||'开关保存失败，请重试。');
    const receipt=result.data??result;
    const stored=settingAt(receipt.settings||{},path);
    if(receipt.success!==true||receipt.ok===false||typeof stored!=='boolean')throw new Error('开关回执无效，请刷新核对。');
    if(stored!==value)throw new Error('开关未按预期保存，请刷新核对。');
    committed=stored;
    // A full reply can predate another switch or a local draft. Apply only this field.
    putSetting(state.settingsBaseline,path,committed);
    putSetting(state.config,path,committed);
    if(path.startsWith('optimizer_config.')||path.startsWith('task_config.')||path.startsWith('reference_decision_config.'))invalidatePlayground();
    notify('开关已保存。');
  }catch(error){notify(error.message||'开关保存失败，请重试。',true)}
  finally{state.pendingToggles.delete(key);paint(committed,false);updateSaveBar()}
}
function settingsToggleBlocked(path){
  if(!['baidu_config.enable_enhance','baidu_config.enable_upscale'].includes(path))return false;
  const saved=state.settingsBaseline.baidu_config;
  return !saved?.api_key||!saved?.secret_key;
}
function refreshSettingDependencies(){
  for(const el of $('#settings-panel').querySelectorAll('[data-cfg-bool]')){
    const group=SETTINGS_TOGGLE_ROUTES.get(el.dataset.cfgBool);
    const field=el.dataset.cfgBool.split('.')[1];
    const pending=state.pendingToggles.get(group?toggleKey(['group',group],field):toggleKey(['settings'],el.dataset.cfgBool));
    syncSwitch(el,pending?.value??Boolean(settingAt(state.config,el.dataset.cfgBool)),Boolean(pending));
    el.disabled=Boolean(pending)||(settingsToggleBlocked(el.dataset.cfgBool)&&!el.checked);
    el.setAttribute('aria-disabled',String(el.disabled));
  }
  updateSidebarStatus();
}
function validDynamicLimit(value){return Number.isInteger(value)&&value>=1&&value<=8}
function chatOptions(current){return providerOptions(current,state.settingsChatProviders,'跟随当前会话默认 LLM')}
function providerOptions(current,providers,defaultLabel){
  const options=[{value:'',label:defaultLabel},...providers.map(item=>({value:item.id,label:item.label||[item.id,item.model].filter(Boolean).join(' · ')}))];
  if(current&&!options.some(item=>item.value===current))options.push({value:current,label:`${current}（当前不可用）`});
  return options;
}
async function saveSettings(){
  if(!state.settingsEdits.size)return true;
  const payload={};
  if([...state.settingsEdits.keys()].some(path=>path.startsWith('image_review_config.'))){
    const problem=reviewConfigError(state.config.image_review_config);
    if(problem){notify(problem,true);$('#review-panel .input[aria-invalid="true"]')?.focus();return false}
  }
  const clearing=[];
  for(const [key,value] of state.settingsEdits){
    if(key==='persona_config.max_companions'&&(!Number.isInteger(value)||value<1||value>5)){
      notify('合照同行上限请填写 1 到 5 之间的整数。',true);
      $(`[data-cfg-num="${key}"]`)?.focus();return false;
    }
    if(key==='finished_library_config.cooldown_seconds'&&!validCooldown(value)){
      notify('同会话冷却请填写 0 到 604800 之间的整数秒。',true);$('#finished-cooldown').focus();return false;
    }
    if(key==='reference_decision_config.max_dynamic'&&!validDynamicLimit(value)){
      notify('请将参考图决策的动态补选上限设为 1 到 8 之间的整数。',true);
      $(`[data-cfg-num="${key}"]`)?.focus();return false;
    }
    if(typeof value==='number'&&!Number.isFinite(value)||value===null){notify(`请填写有效数值：${key}`,true);return false}
    if(key.startsWith('baidu_config.clear_')&&value===true)clearing.push(key.endsWith('secret_key')?'Secret Key':'API Key');
    if(!SECRET_SETTING.has(key)||value&&value!==MASKED_SECRET)putSetting(payload,key,value);
  }
  if(clearing.length&&!await confirmAction(`确认清空已保存的百度 ${clearing.join('、')}？清空后不可恢复。`,'确认清空'))return false;
  const result=await apiPost('settings/save',{settings:payload});
  if(!result.success)throw new Error(result.message||'保存系统设置失败。');
  const settings=(result.data??result).settings;
  if(payload.persona_config&&settings?.persona_config?.max_companions!==payload.persona_config.max_companions)throw new Error('合照上限未按预期保存，请核对后重试。');
  if(payload.finished_library_config&&settings?.finished_library_config?.cooldown_seconds!==payload.finished_library_config.cooldown_seconds)
    throw new Error('同会话冷却未按预期保存，请核对后重试。');
  const saved=settings?.image_review_config;
  if(Object.entries(payload.image_review_config||{}).some(([k,v])=>saved?.[k]!==v))throw new Error('审查设置未按预期保存，请核对后重试。');
  applySettings(result);
  state.settingsEdits.clear();invalidatePlayground();refreshSettingsViews();updateSaveBar();
  return true;
}
async function saveAll(){
  if(state.configSaving||state.promptSaving||providerWriteBusy()||state.pendingToggles.size||state.quotaSaving)return;
  if(!(state.dirty||state.settingsEdits.size||state.quotaDirty))return;
  if(state.dirty&&!checkProviderParameters())return;
  const views=[$('#view-providers'),$('#view-settings'),$('#view-review'),$('#view-quotas'),$('#finished-policy')];
  state.configSaving=true;views.forEach(el=>{el.inert=true});updateSaveBar();
  try{
    // Policy before balances ensures removals are evaluated against the new lists.
    const settingsOnly=!state.dirty&&!state.quotaDirty;
    if(state.settingsEdits.size&&!await saveSettings())return;
    if(state.dirty&&!await saveProviderConfig())return;
    if(state.quotaDirty&&!await saveQuotas())return;
    // Keep the specific save receipt (including any warnings) instead of replacing it.
    if(settingsOnly)notify('配置已保存。');
  }catch(error){notify(error.message||'保存失败，请重试。',true)}
  finally{state.configSaving=false;views.forEach(el=>{el.inert=false});updateSaveBar()}
}
async function discardAll(){
  if(state.configSaving||state.promptSaving||providerWriteBusy()||state.pendingToggles.size||state.quotaSaving)return;
  if(!await confirmAction('放弃尚未保存的更改？已即时保存的开关不受影响。','放弃更改'))return;
  const views=[$('#view-providers'),$('#view-settings'),$('#view-review'),$('#view-quotas'),$('#finished-policy')];
  state.configSaving=true;views.forEach(el=>{el.inert=true});updateSaveBar();
  try{
    if(state.dirty)await loadProviders();
    if(state.quotaDirty)await loadQuotas();
    if(state.settingsEdits.size){state.settingsEdits.clear();state.config=clone(state.settingsBaseline);refreshSettingsViews()}
    notify('已放弃未保存的更改。');
  }catch(error){notify(error.message||'恢复已保存配置失败。',true)}
  finally{state.configSaving=false;views.forEach(el=>{el.inert=false});updateSaveBar()}
}
function baiduSecretField(name,value){
  const path=`baidu_config.${name}`;
  const saved=Boolean(state.settingsBaseline.baidu_config?.[name]);
  return `<input type="password" class="input input-mono" data-cfg-str="${path}" placeholder="${saved?MASKED_SECRET+'（留空保留）':'输入凭据'}" autocomplete="off">${saved?`<label class="warn-line"><input type="checkbox" data-cfg-bool="baidu_config.clear_${name}" ${state.config.baidu_config[`clear_${name}`]?'checked':''}> 清空已保存的凭据</label>`:''}`;
}
function updateSaveBar(){
  const count=Number(state.dirty)+Number(state.quotaDirty)+state.settingsEdits.size;
  const disabled=!count||state.configSaving||state.promptSaving||providerWriteBusy()||state.pendingToggles.size>0||state.quotaSaving;
  const bar=$('#save-bar');
  const visible=Boolean(count)&&state.view!=='prompts';
  bar.classList.toggle('show',visible);bar.inert=!visible;
  updatePromptBar();
  $('#save-bar-text').textContent=count?`有 ${count} 处配置修改待保存`:'没有未保存的配置';
  const save=$('#btn-save-all');save.disabled=disabled;save.textContent=state.configSaving?'正在保存…':'保存全部配置';
  $('#btn-discard-all').disabled=disabled;
}
function setDirty(value=true){state.dirty=value;updateSaveBar()}
function setQuotaDirty(value=true){state.quotaDirty=value;updateSaveBar()}
function updateSidebarStatus(){
  $('#badge-personas').textContent=state.personas.length;
  $('#badge-tasks').textContent=state.tasksLoaded?state.tasks.length:'—';
  const nodes=committedNodes();
  $('#badge-providers').textContent=nodes.length;
  $('#sidebar-primary-text').textContent='主节点：'+(state.providersLoaded?committedPrimary()||'无可用节点':'未载入');
  const compression=state.settingsBaseline.reference_compress_config?.enable;
  $('#sidebar-compress-text').textContent='参考图压缩：'+(typeof compression==='boolean'?compression?'已开启':'已关闭':'未载入');
  $('#sidebar-compress-dot').className=`dot ${compression?'':compression===false?'warn':'off'}`;
}

const UPLOAD_IMAGE_TYPES=new Set(['image/png','image/jpeg','image/webp','image/gif']);
const SAFE_IMAGE_DATA=/^data:image\/(?:png|jpeg|webp|gif|bmp|avif);base64,([a-z0-9+/]+={0,2})$/i;
function safeImageUrl(src){
  if(typeof src!=='string'||src.length>46*1024*1024)return '';
  const data=src.match(SAFE_IMAGE_DATA);
  return data&&data[1].length%4===0?src:'';
}
function uploadLimit(){return (Number(state.settingsBaseline.storage_config?.max_upload_mb)||20)*1024*1024}
async function readImageFile(file){
  if(!UPLOAD_IMAGE_TYPES.has(file.type))throw new Error(`「${file.name}」格式不受支持（仅 PNG / JPEG / WebP / GIF）。`);
  if(file.size>uploadLimit())throw new Error(`「${file.name}」超过单张上传上限。`);
  const data=await readFile(file);
  const url=`data:${file.type};base64,${data}`;
  if(!safeImageUrl(url))throw new Error(`无法读取「${file.name}」为有效的图片。`);
  return {name:file.name,data,mime_type:file.type,url,size:file.size};
}
function committedNodes(){return [...state.providerBaselines].map(([id,item])=>({id,...item}))}
function committedPrimary(){
  const eligible=committedNodes().filter(item=>item.enabled&&item.complete);
  return eligible.find(item=>item.id===state.storedPrimaryNode)?.id||eligible.sort((a,b)=>Number(a.fallback_order)-Number(b.fallback_order))[0]?.id||'';
}
function playgroundCompanionLimit(){
  const max=state.settingsBaseline.persona_config?.max_companions;
  if(!Number.isInteger(max))return;
  const id=state.pg.nodeId==='auto'?committedPrimary():state.pg.nodeId;
  const slots=Number(state.providerBaselines.get(id)?.reference_image_limit);
  return slots>0?Math.min(max,slots-1):max;
}
function updateCompanionLimit(){
  const max=playgroundCompanionLimit();
  $('#pg-companion-limit').textContent=Number.isInteger(max)?`已选 ${state.pg.companions.length} / 上限 ${max} 名`:'读取角色上限…';
}
function renderPlayground(){
  const pg=state.pg;
  $('#pg-prompt').value=pg.prompt;
  $('#pg-scene-active').hidden=!pg.scene;
  $('#pg-scene-name').textContent=pg.scene?`已锁定${pg.scene.image?'场景图':'文字场景'} · ${pg.scene.name}`:'';
  $('#pg-use-opt').checked=pg.useOptimizer;
  $('#pg-use-baidu').checked=pg.useBaidu;
  for(const btn of document.querySelectorAll('[data-mode]'))setActive(btn,btn.dataset.mode===pg.mode);
  $('#pg-size').value=pg.size;$('#pg-thinking').value=pg.thinking;
  const customRatio=$('#pg-ratio-extra');
  customRatio.hidden=COMMON_RATIOS.includes(pg.ratio);
  customRatio.dataset.ratio=pg.ratio;customRatio.textContent=pg.ratio||'跟随节点';
  for(const btn of document.querySelectorAll('[data-ratio]'))setActive(btn,!btn.hidden&&btn.dataset.ratio===pg.ratio);
  const candidates=committedNodes().filter(item=>item.enabled&&item.complete&&item.id!=='auto');
  let nodeOpts=[{value:'auto',label:`自动${committedPrimary()?`（主节点：${committedPrimary()}）`:''}`}].concat(candidates.map(item=>({value:item.id,label:`${item.id} · ${item.model||catalogLabel(item.api_type)}`})));
  if(!nodeOpts.some(item=>item.value===pg.nodeId))nodeOpts.push({value:pg.nodeId,label:`${pg.nodeId}（当前不可用）`});
  renderCustomSelect($('#pg-node-select'),nodeOpts,pg.nodeId,value=>{pg.nodeId=value;updateCompanionLimit();invalidatePlayground()});
  const style=state.settingsBaseline.optimizer_config?.optimizer_style;
  renderCustomSelect($('#pg-style-select'),sceneStyleOptions(style),pg.styleOverride,value=>{pg.styleOverride=value;invalidatePlayground()});
  $('#pg-persona-block').style.display=pg.mode==='persona'?'flex':'none';
  $('#pg-i2i-block').style.display=pg.mode!=='t2i'?'flex':'none';
  $('#pg-reference-label').textContent=pg.mode==='persona'?'外部参考图（可选，与角色素材一并提交）':'输入参考图（至少一张）';
  updateCompanionLimit();
  $('#pg-main-persona-chips').innerHTML=state.personas.map(id=>{
    const avatar=safeImageUrl(state.personaReferences.get(id)?.avatar);
    return `<button type="button" class="pick-chip ${pg.mainPersona===id?'active':''}" aria-pressed="${pg.mainPersona===id}" data-main-p="${esc(id)}">${avatar?`<img src="${esc(avatar)}" alt="">`:''}${esc(id)}</button>`;
  }).join('')||'<span class="empty">暂无角色，请先前往人设与素材库。</span>';
  $('#pg-companion-chips').innerHTML=state.personas.filter(id=>id!==pg.mainPersona).map(id=>`<button type="button" class="pick-chip ${pg.companions.includes(id)?'active':''}" aria-pressed="${pg.companions.includes(id)}" data-comp-p="${esc(id)}">${esc(id)}</button>`).join('');
  $('#pg-i2i-thumbs').innerHTML=pg.i2iFiles.map((file,index)=>`<span class="pick-chip active"><img src="${esc(file.url)}" alt="">${esc(assetTitle(file.name))} (${Math.ceil(file.size/1024)} KB) <button type="button" data-rm-i2i="${index}" class="btn btn-sm btn-ghost" aria-label="移除 ${esc(file.name)}">×</button></span>`).join('');
  renderPlaygroundOutput();
}
// 测试台和任务历史都只展示本次回执，不从当前设置或角色库推断旧任务的选图结果。
const roleTitles={external:'外部参考',identity:'角色素材 · 身份',outfit:'服装参考',scene:'场景参考',persona:'角色素材'};
function collageHtml(collage){
  const modes={structured:'副脑已按角色拆解',plain:'副脑仅优化整体场景',disabled:'未启用副脑',fallback:'副脑不可用，沿用原始描述'};
  if(!Array.isArray(collage?.roles)||!Object.hasOwn(modes,collage.optimizer))return '';
  const roles=collage.roles.slice(0,6).filter(role=>typeof role?.name==='string'&&Number.isSafeInteger(role.count)&&role.count>=0);
  if(!roles.length)return '';
  return `<section class="assignment" data-collage><h3>人设合照 · ${modes[collage.optimizer]}</h3>
    <ol>${roles.map(role=>`<li><b>${esc(role.name)}</b><span>${role.count?`参考图 ${role.count} 张`:'未分配参考图'}</span>
      ${typeof role.outfit_changed==='boolean'?`<span>${role.outfit_changed?'指定换装':'保留常服'}</span>`:''}</li>`).join('')}</ol></section>`;
}
function assignmentHtml(receipt,detail=false){
  const collage=collageHtml(receipt?.collage);
  const rows=receipt?.reference_buckets;
  if(!Array.isArray(rows)||!rows.length)return collage;
  const labels=rows.filter(row=>row&&Object.hasOwn(roleTitles,row.kind)&&Number.isSafeInteger(row.first)&&
    Number.isSafeInteger(row.last)&&row.first>0&&row.last>=row.first).map(row=>{
    const span=row.first===row.last?row.first:`${row.first}–${row.last}`;
    const uses=row.kind==='external'&&Array.isArray(row.uses)&&row.uses.length===row.last-row.first+1&&
      row.uses.every(note=>typeof note==='string'&&note.trim())?row.uses:[];
    if(uses.length)return uses.map((note,i)=>`<li data-bucket="external"><b>图 ${row.first+i}</b><span>外部参考 · 副脑用途</span><div class="external-use">${esc(note)}</div></li>`).join('');
    return `<li data-bucket="${row.kind}"><b>图 ${span}</b><span>${roleTitles[row.kind]}</span>${row.character?`<span>${esc(row.character)}</span>`:''}</li>`;
  });
  if(!labels.length)return collage;
  return collage+`<section class="assignment"><h3>参考图分工</h3><ol>${labels.join('')}</ol>
    ${receipt.reference_relation?detail?`<h3>参考图声明</h3><pre class="pi-final">${esc(receipt.reference_relation)}</pre>`:''
      :'<p class="hint">本次未注入关系声明。</p>'}</section>`;
}
function referenceDecisionHtml(decision){
  if(!record(decision)||!decision.status)return '';
  const modes={off:'动态决策已关闭',tags:'标签极速决策',vision:'视觉直选'};
  const statuses={external:'有外部图，本次跳过决策',disabled:'核心必传优先，其余沿用原有采样',capacity:'节点名额已满，未补选',
    no_candidates:'没有可补选的参考图',selected:'已匹配候选',no_match:'没有匹配的参考图，未补选',
    unavailable:'决策模型不可用，未补选',text_only:'本次仅发送文字，未附带参考图'};
  const mode=Object.hasOwn(modes,decision.mode)?modes[decision.mode]:'未知模式';
  const status=Object.hasOwn(statuses,decision.status)?statuses[decision.status]:'未记录决策结果';
  const count=value=>Number.isSafeInteger(value)&&value>=0?value:'—';
  const group=(key,title)=>{
    const rows=Array.isArray(decision[key])?decision[key].filter(item=>typeof item?.name==='string'):[];
    if(!rows.length)return '';
    return `<div class="decision-group" data-decision="${key}">
      <strong>${title} · ${rows.length} 张</strong>
      <ul>${rows.map(item=>`<li><span>${esc(assetTitle(item.name))}</span>${referenceTags(item.tags)}<span class="decision-reason">${esc(item.reason||'未记录原因')}</span></li>`).join('')}</ul>
    </div>`;
  };
  return `<section class="reference-decision" aria-label="参考图决策透视">
    <div class="row"><h3>参考图决策透视</h3><span class="pill">${mode}</span></div>
    <p>${status}</p>
    ${decision.fallback===true?'<p class="ref-warning">视觉直选不可用，已回退到标签模式。</p>':''}
    ${group('pinned','核心必传（Pinned）')}${group('selected','决策模型动态选中')}
    ${decision.scene?`<p data-decision="scene">${decision.scene.manual?'手动场景':'决策场景'} · ${esc(decision.scene.name)} · ${decision.scene.applied?decision.scene.has_image?'已附图':'仅文字':'名额不足，未附图'}</p>`:''}
    <p class="decision-counts">跳过候选 ${count(decision.skipped)} 项 · 必传图截断 ${count(decision.truncated)} 张</p>
  </section>`;
}
function renderPlaygroundOutput(){
  const pg=state.pg, result=pg.result;
  const restore=$('#pg-restore-notice');
  restore.textContent=pg.restoreNotice;restore.hidden=!pg.restoreNotice;
  const identity=$('#pg-identity-status');
  identity.hidden=!state.settingsLoaded;
  identity.textContent=state.settingsBaseline.task_config?.inject_identity_summary===false?'外观摘要已关闭':'外观摘要已开启';
  const img=$('#pg-result-img');
  img.hidden=!result;$('#pg-result-zoom').hidden=!result;
  $('#pg-stage-empty').hidden=Boolean(result);
  if(result){if(img.getAttribute('src')!==result.image)img.src=result.image}
  else img.removeAttribute('src');
  const status=$('#pg-status-pill');
  status.textContent=pg.status;status.className=`pill ${pg.error?'danger':pg.busy?'accent':'good'}`;
  $('#pg-overlay').classList.toggle('show',pg.busy==='generate');
  // 只有同一次试跑的回执才能同时代表成图与下方参数；重新预览也可能改变决策。
  const previous=result&&result!==pg.inspection?'<span class="pill warn">上次出图，不对应当前预览</span>':'';
  $('#pg-stage-meta').innerHTML=previous+(pg.error?`<p class="task-err" role="alert">${esc(pg.error)}</p>`:result?`
    <span class="pill accent">模式：${MODE_LABELS[result.mode]}</span><span class="pill">节点：${esc(result.node_id||'—')}</span>
    <span class="pill">模型：${esc(result.model||'—')}</span><span class="pill good">耗时：${formatElapsed(result.elapsed_ms)}</span>
    <span class="pill">任务：${esc(result.task_id)}</span>`:'');
  const data=pg.inspection;
  $('#pg-final-prompt').textContent=data?.final_prompt??'运行预览或试跑后，这里将显示服务端返回的最终提示词。';
  $('#pg-prompt-layers').innerHTML=(data?.layers||[]).map(layer=>{
    const relation=layer.kind==='reference_relation'||layer.tag==='reference_relation';
    return `<div class="pi-layer"${relation?' data-layer="reference_relation"':''}><span class="pi-tag">${esc(layer.tag)}</span><span>${esc(layer.text)}</span></div>`;
  }).join('');
  $('#pg-parameter-decision').innerHTML=parameterDecisionHtml(data?.parameter_decision);
  $('#pg-reference-decision').innerHTML=assignmentHtml(data)+referenceDecisionHtml(data?.reference_decision);
  const stats=data?.reference_stats;
  $('#pg-payload-stats').innerHTML=stats?`<span>附带参考图：<strong>${stats.count} 张</strong> · 原始 ${stats.raw_kb} KB</span><span class="pill ${stats.count&&!stats.compress_enabled?'warn':'good'}">预估 ${stats.estimated_kb} KB（压缩${stats.compress_enabled?'已开启':'已关闭'}）</span>`:'';
  for(const id of ['pg-dry-run','pg-run-btn'])$('#'+id).disabled=Boolean(pg.busy||pg.reading||!state.bridgeReady);
  $('#pg-copy-prompt').disabled=!data?.final_prompt;
}
const MODE_LABELS={t2i:'文生图',i2i:'图生图',persona:'人设合照'};
const PG_SIZE=/^(?:auto|[1-9][0-9]{0,5}\s*[x*×]\s*[1-9][0-9]{0,5})$/i;
const PG_THINKING=['','off','low','medium','high','max'];
const COMMON_RATIOS=['','1:1','3:4','4:3','16:9','9:16'];
const SCENE_RATIO=/^[1-9]\d?:[1-9]\d?$/;
function sceneStyleOptions(follow){
  return [{value:'',label:follow?`跟随全局（${follow}）`:'跟随全局'},
    ...STYLE_OPTS.map(option=>({value:option.value.split('(')[0].toLowerCase(),label:option.label}))];
}
function sceneStyle(value){
  if(typeof value!=='string')return '';
  const key=value.split('(')[0].toLowerCase();
  return sceneStyleOptions().some(option=>option.value===key)?key:'';
}
function setActive(el,active){el.classList.toggle('active',active);el.setAttribute('aria-pressed',String(active))}
function formatElapsed(ms){return typeof ms==='number'&&Number.isFinite(ms)&&ms>=0?`${(ms/1000).toFixed(2)}s`:'—'}
function invalidatePlayground(){
  const pg=state.pg;
  pg.revision=(pg.revision||0)+1;pg.inspection=null;pg.error='';
  if(!pg.busy)pg.status='就绪';
  renderPlaygroundOutput();
}
function playgroundPayload(generate){
  const pg=state.pg;
  if(!pg.prompt.trim())throw new Error('请先填写画面需求。');
  if(pg.mode==='i2i'&&!pg.i2iFiles.length)throw new Error('图生图至少需要一张参考图。');
  if(pg.mode==='persona'&&!state.personas.includes(pg.mainPersona))throw new Error('请选择主角色。');
  if(pg.mode==='persona'&&pg.companions.length){
    const max=playgroundCompanionLimit();
    if(!Number.isInteger(max))throw new Error('还未读取客串角色上限。');
    if(pg.companions.length>max)throw new Error(`当前最多可选 ${max} 名客串角色，请减少人数或更换节点。`);
  }
  if(pg.mode==='persona'&&pg.companions.some(id=>!state.personas.includes(id)))throw new Error('部分客串角色已不可用，请重新选择。');
  if(pg.nodeId!=='auto'&&!committedNodes().some(item=>item.enabled&&item.complete&&item.id===pg.nodeId))throw new Error('所选绘图节点不可用，请选择其他节点或自动回退。');
  const size=pg.size.trim().toLowerCase();
  if(size&&(size.length>64||!PG_SIZE.test(size)||pg.ratio))throw new Error('请指定尺寸（例如 1024x1536 或 auto）或画面比例，不要同时填写。');
  if(!PG_THINKING.includes(pg.thinking))throw new Error('请选择有效的思考强度。');
  const payload={mode:pg.mode,prompt:pg.prompt,node_id:pg.nodeId,style_override:pg.styleOverride,ratio:pg.ratio,size,thinking:pg.thinking,
    main_persona_id:pg.mode==='persona'?pg.mainPersona:'',companion_ids:pg.mode==='persona'?[...pg.companions]:[],
    use_optimizer:pg.useOptimizer,reference_images:pg.mode!=='t2i'?pg.i2iFiles.map(({name,data,mime_type})=>({name,data,mime_type})):[]};
  if(pg.scene){payload.scene_preset_id=pg.scene.id;payload.scene_revision=pg.scene.image||''}
  if(generate)payload.use_baidu=pg.useBaidu;
  return payload;
}
function playgroundReply(result,generate){
  if(!result.success)throw new Error(result.message||'测试台请求失败。');
  if(typeof result.final_prompt!=='string'||!Array.isArray(result.layers)||result.layers.some(layer=>typeof layer?.tag!=='string'||typeof layer?.text!=='string'))throw new Error('服务端未返回有效的提示词及分层。');
  const stats=result.reference_stats;
  if((!generate||stats!==undefined)&&(!record(stats)||!['count','raw_kb','estimated_kb'].every(key=>typeof stats[key]==='number'&&Number.isFinite(stats[key])&&stats[key]>=0)||typeof stats.compress_enabled!=='boolean'))throw new Error('服务端未返回有效的参考图统计。');
  if(!generate)return {final_prompt:result.final_prompt,layers:result.layers,reference_stats:stats,reference_decision:result.reference_decision,
    parameter_decision:result.parameter_decision,collage:result.collage,reference_buckets:result.reference_buckets,reference_relation:result.reference_relation};
  const image=safeImageUrl(result.image?.data_url);
  if(!image)throw new Error('测试任务返回的结果不是安全可显示的图片，请查看任务画廊。');
  if(typeof result.task_id!=='string'||!result.task_id||typeof result.node_id!=='string'||typeof result.model!=='string'||!Number.isFinite(result.elapsed_ms))throw new Error('测试任务回执缺少有效元数据，请查看任务画廊。');
  return {...result,image};
}
async function runPlayground(generate){
  const pg=state.pg;
  if(pg.busy||pg.reading||!state.bridgeReady)return;
  const revision=pg.revision;
  let payload;
  pg.error='';
  try{payload=playgroundPayload(generate)}catch(error){pg.error=error.message;pg.status='请检查输入';renderPlaygroundOutput();return}
  pg.busy=generate?'generate':'preview';pg.status=generate?'生成中…':'组装提示词…';
  if(generate){pg.restoreNotice='';pg.result=null;$('#pg-overlay-text').textContent='正在运行绘图管线…'}
  renderPlaygroundOutput();
  try{
    const response=await apiPost(generate?'playground/generate':'playground/preview-prompt',payload);
    const data=playgroundReply(response,generate);
    if(generate)pg.result={...data,mode:payload.mode};
    if(revision===pg.revision){
      pg.inspection=generate?pg.result:data;pg.status=generate?'出图完成':'提示词已预览';
      if(!generate)notify('提示词预览完成，未调用生图节点。');
    }else{
      pg.status=generate?'上次试跑已完成':'预览输入已更改';notify('输入已更改，请重新预览以查看当前提示词。');
    }
  }catch(error){pg.error=error.message||'测试台请求失败。';pg.status='请求失败'}
  finally{
    pg.busy=false;renderPlaygroundOutput();
    if(generate&&state.view==='tasks')await loadTasks();
  }
}
async function addPlaygroundFiles(files){
  const pg=state.pg;
  if(!files.length||pg.reading||pg.mode==='t2i')return;
  if(pg.i2iFiles.length+files.length>20){notify('最多可添加 20 张外部参考图。',true);return}
  const bytes=[...pg.i2iFiles,...files].reduce((sum,file)=>sum+file.size,0);
  if(bytes>32*1024*1024){notify('参考图合计不能超过 32 MB。',true);return}
  pg.reading=true;renderPlaygroundOutput();
  const selectedFiles=pg.i2iFiles;
  try{
    const result=await Promise.allSettled(files.map(readImageFile));
    if(selectedFiles!==pg.i2iFiles)return; // preset/replay replaced the draft while files were being read
    for(const item of result){
      if(item.status==='fulfilled'){selectedFiles.push(item.value);pg.restoreNotice=''}
      else notify(item.reason?.message||'读取参考图失败。',true);
    }
    invalidatePlayground();renderPlayground();
  }finally{pg.reading=false;renderPlaygroundOutput()}
}
function copyPrompt(){return copyOutbound(state.pg.inspection?.final_prompt,$('#pg-final-prompt'))}
async function copyOutbound(text,element){
  if(!text)return;
  try{
    if(!navigator.clipboard?.writeText)throw new Error('clipboard unavailable');
    await navigator.clipboard.writeText(text);
    notify('已复制最终出站提示词。');
  }catch{
    const selection=window.getSelection?.();
    if(selection){
      const range=document.createRange();range.selectNodeContents(element);
      selection.removeAllRanges();selection.addRange(range);
      // The AstroBot iframe may deny Clipboard API even during a user gesture.
      // Keep the selected text when the user needs to copy it manually.
      try{if(document.execCommand?.('copy')){notify('已复制最终出站提示词。');return}}catch{}
    }
    notify('无法访问剪贴板，已尝试选中全文，请手动复制。',true);
  }
}

/* The active scene is a snapshot, not the item being browsed in the library. */
function currentScene(){
  const pg=state.pg, persona=pg.mode==='persona';
  return {mode:pg.mode,prompt:pg.prompt,ratio:pg.ratio,style_override:sceneStyle(pg.styleOverride),
    main_persona_id:persona?pg.mainPersona:'',companion_ids:persona?[...pg.companions]:[]};
}
function restoreScene(scene){
  const pg=state.pg, missing=[];
  pg.mode=Object.hasOwn(MODE_LABELS,scene.mode)?scene.mode:'t2i';
  pg.prompt=typeof scene.prompt==='string'?scene.prompt:'';
  pg.size=typeof scene.size==='string'&&scene.size.length<=64&&PG_SIZE.test(scene.size)?scene.size:'';
  pg.thinking=PG_THINKING.includes(scene.thinking)?scene.thinking:'';
  pg.ratio=!pg.size&&typeof scene.ratio==='string'&&SCENE_RATIO.test(scene.ratio)?scene.ratio:'';
  if((scene.size&&!pg.size)||(scene.thinking&&!pg.thinking)||(scene.ratio&&!pg.ratio))missing.push('部分画幅或思考参数无效，已忽略，请重新选择。');
  pg.styleOverride=sceneStyle(scene.style_override);
  pg.mainPersona='';pg.companions=[];
  if(pg.mode==='persona'){
    if(state.personas.includes(scene.main_persona_id))pg.mainPersona=scene.main_persona_id;
    else if(scene.main_persona_id)missing.push('原主角色不可用，请重新选择。');
    const ids=Array.isArray(scene.companion_ids)?scene.companion_ids:[];
    const companions=[...new Set(ids)].filter(id=>id!==pg.mainPersona&&state.personas.includes(id));
    const max=state.settingsBaseline.persona_config?.max_companions;
    pg.companions=Number.isInteger(max)?companions.slice(0,max):companions;
    if(pg.companions.length<ids.length)missing.push('部分客串角色不可用或超出当前上限，请核对。');
  }
  pg.i2iFiles=[];pg.result=null;pg.scene=null;
  return missing;
}
function presetRecord(item){
  return record(item)&&['id','name','prompt','ratio','style_override','main_persona_id'].every(key=>typeof item[key]==='string')
    &&Boolean(item.id&&item.name)&&Object.hasOwn(MODE_LABELS,item.mode)
    &&(item.ratio===''||SCENE_RATIO.test(item.ratio))&&Array.isArray(item.companion_ids)&&item.companion_ids.every(id=>typeof id==='string');
}
const sceneThumbs=new Map();
async function showSceneThumb(img,preset){
  if(!preset.image)return;
  const revision=preset.image;
  if(!sceneThumbs.has(revision)){
    sceneThumbs.set(revision,apiGet('playground/presets/thumbnail',{id:preset.id})
      .then(result=>result.success&&safeImageUrl(result.data_url)).catch(()=>''));
  }
  const url=await sceneThumbs.get(revision);
  if(!url){sceneThumbs.delete(revision);return}
  if(!img.isConnected||img.dataset.revision!==revision)return;
  img.src=url;img.hidden=false;
}
function renderPresetControls(){
  const selected=selectedPreset(), busy=state.presetLoading||state.presetTagging;
  for(const id of ['load','edit','delete'])$('#pg-preset-'+id).disabled=!selected||Boolean(busy);
  $('#pg-preset-save').disabled=!state.presetLoaded||Boolean(busy);
  $('#pg-preset-retry').hidden=!state.presetError||state.presetLoading;
  $('#pg-scene-tools').hidden=!state.presets.length;
  $('#pg-scene-actions').hidden=!selected;
  $('#pg-preset-apply').hidden=!selected?.image;
  const tag=$('#pg-preset-tag');
  tag.hidden=!selected?.image||!needsTags(selected);
  tag.disabled=Boolean(busy);tag.textContent=state.presetTagging===selected?.id&&selected?'打标中…':'AI 视觉打标';
  const info=$('#pg-scene-info');
  info.hidden=!selected;
  info.innerHTML=selected?`<div class="scene-summary"><strong>${selected.candidate?'参与自动决策':'仅手动使用'}</strong>${referenceTags(selected.tags)}
    <span>${esc(selected.note||selected.prompt||'仅场景图')}</span></div>`:'';
  const status=$('#pg-preset-status');
  status.classList.toggle('field-error',Boolean(state.presetError));
  status.textContent=state.presetError||(state.presetLoading?'正在读取场景预设…':state.presets.length
    ?`共 ${state.presets.length} 项 · 点缩略图载入，载入会替换当前输入。${!tag.hidden?' AI 打标可能计费。':''}`
    :state.presetLoaded?'还没有预设。可保存提示词、比例、风格和角色，另配一张场景图。预设不保存指定尺寸和思考强度。':'等待连接后读取场景预设…');
}
function renderPresetLibrary(){
  const options=state.presets.length?[{value:'',label:'管理全部场景'},...state.presets.map(item=>({value:item.id,label:item.name}))]:[];
  renderCustomSelect($('#pg-preset-select'),options,state.presetId,id=>{state.presetId=id;renderPresetLibrary()},'场景预设');
  const strip=$('#pg-scene-strip');
  strip.hidden=!state.presets.length;
  const rows=[selectedPreset(),...state.presets.filter(item=>item.id!==state.presetId)].filter(Boolean).slice(0,4);
  strip.innerHTML=rows.map(item=>`<button type="button" class="scene-tile" data-load-scene="${attr(item.id)}" aria-label="载入场景：${attr(item.name)}">
    <span class="scene-art">${item.image?'图':'文'}<img alt="" hidden data-revision="${attr(item.image)}"></span>
    <span><strong>${esc(item.name)}</strong><small>${item.image?item.prompt?'图文':'场景图':'文字'} · ${item.candidate?'候选':'手动'}</small></span></button>`).join('');
  strip.querySelectorAll('img').forEach((img,i)=>showSceneThumb(img,rows[i]));
  renderPresetControls();
}
async function tagSelectedScene(){
  const preset=selectedPreset();
  if(!preset?.image||!needsTags(preset)||state.presetTagging)return;
  state.presetTagging=preset.id;renderPresetControls();
  try{
    const result=await apiPost('playground/presets/auto-tag',{id:preset.id});
    if(!result.success||!presetRecord(result.preset)||result.preset.id!==preset.id)throw new Error(result.message||'打标失败，请重新读取场景。');
    state.presets=state.presets.map(item=>item===preset?result.preset:item);
    invalidatePlayground();notify(`已标注「${preset.name}」。`);
  }finally{state.presetTagging='';renderPresetControls()}
}
function releaseScene(){state.pg.scene=null;invalidatePlayground();renderPlayground()}
async function loadPresets(){
  if(state.presetLoading)return;
  state.presetLoading=true;state.presetError='';renderPresetControls();
  try{
    const result=await apiGet('playground/presets');
    if(!result.success)throw new Error(result.message||'读取场景预设失败。');
    if(!Array.isArray(result.presets)||!result.presets.every(presetRecord))throw new Error('场景预设列表格式无效。');
    state.presets=result.presets;state.presetLoaded=true;
    if(!state.presets.some(item=>item.id===state.presetId))state.presetId='';
  }catch(error){state.presetError=error.message||'读取场景预设失败，请重试。'}
  finally{state.presetLoading=false;renderPresetLibrary()}
}
function selectedPreset(){return state.presets.find(item=>item.id===state.presetId)}
function loadSelectedPreset(){
  const preset=selectedPreset();if(!preset)return;
  const hadFiles=state.pg.i2iFiles.length>0;
  const notice=restoreScene(preset);
  state.pg.scene=preset;
  if(!preset.prompt)notice.push('已载入场景图，请补充画面需求。');
  if(preset.mode==='i2i')notice.unshift('预设不保存外部参考图，请补图后再运行。');
  else if(hadFiles)notice.unshift('已清除上一场景的外部参考图；可按需重新添加。');
  state.pg.restoreNotice=notice.join(' ');
  invalidatePlayground();renderPlayground();$('#pg-prompt').focus();notify(`已载入场景「${preset.name}」。`);
}
function renderPresetRoles(draft){
  const block=$('#preset-roles');block.hidden=draft.mode!=='persona';
  if(block.hidden)return;
  const roleOption=id=>({value:id,label:state.personas.includes(id)?id:`${id}（当前不可用）`});
  const mainOptions=[{value:'',label:'不指定主角色'},...[...new Set([...state.personas,...(draft.main_persona_id?[draft.main_persona_id]:[])])].map(roleOption)];
  renderCustomSelect($('#preset-main'),mainOptions,draft.main_persona_id,id=>{
    draft.main_persona_id=id;draft.companion_ids=draft.companion_ids.filter(value=>value!==id);renderPresetCompanions(draft);
  },'主角色');
  renderPresetCompanions(draft);
}
function renderPresetCompanions(draft){
  const ids=[...new Set([...state.personas,...draft.companion_ids])].filter(id=>id!==draft.main_persona_id);
  $('#preset-companions').innerHTML=ids.map(id=>{
    const selected=draft.companion_ids.includes(id), label=state.personas.includes(id)?id:`${id}（当前不可用）`;
    return `<button type="button" class="pick-chip ${selected?'active':''}" aria-pressed="${selected}" data-preset-companion="${esc(id)}">${esc(label)}</button>`;
  }).join('')||'<span class="hint">暂无可选客串角色。</span>';
}
function presetBody(scene,name){
  if(!name||[...name].length>80)throw new Error('请填写 1–80 字符的场景名称。');
  if([...scene.prompt].length>16000)throw new Error('提示词最多 16000 字。');
  if(scene.ratio&&!SCENE_RATIO.test(scene.ratio))throw new Error('比例请填写如 1:1 或 16:9，或留空跟随节点。');
  const {mode,prompt,ratio,style_override,main_persona_id,companion_ids}=scene;
  return {name,mode,prompt,ratio,style_override,main_persona_id:mode==='persona'?main_persona_id:'',companion_ids:mode==='persona'?companion_ids:[]};
}
function openPresetEditor(preset){
  const draft=preset?{...preset,style_override:sceneStyle(preset.style_override)}:currentScene();
  let change,reading=false;
  const content=`
    <div class="scene-editor">
      <img id="preset-preview" hidden alt="场景预览" data-revision="${attr(draft.image)}">
      <div class="field">
        <div class="row"><button type="button" class="btn" id="preset-choose">${draft.image?'更换':'添加'}场景图</button>
        <button type="button" class="btn btn-ghost" id="preset-remove" ${draft.image?'':'hidden'}>移除图片</button></div>
        <input type="file" id="preset-file" accept="image/png,image/jpeg,image/webp,image/gif" hidden>
        <span class="hint" id="preset-file-status" role="status">${draft.image?'已保存场景图':'可选，最多一张。不会保存测试台的外部图。'}</span>
      </div>
    </div>
    <label class="field"><span class="field-label">场景提示词</span><textarea class="textarea" id="preset-prompt" rows="4">${esc(draft.prompt)}</textarea></label>
    <div class="grid-2">
      <label class="field"><span class="field-label">标签（逗号分隔）</span><input class="input" id="preset-tags" value="${attr((draft.tags||[]).join('，'))}" placeholder="夜景，雨天，街道"></label>
      <label class="field"><span class="field-label">备注</span><input class="input" id="preset-note" value="${attr(draft.note)}" placeholder="适用场合或光线特点"></label>
    </div>
    <div class="toggle-row"><div class="toggle-info"><div class="toggle-label">加入场景候选</div>
      <div class="toggle-desc">允许其他绘图请求使用此场景。决策模型会收到标注和简介，视觉模式还会收到缩略图。</div></div>
      <label class="switch"><input type="checkbox" id="preset-candidate" aria-label="加入场景候选" ${draft.candidate?'checked':''}><span class="switch-track"></span><span class="switch-thumb"></span></label>
    </div>
    <div class="grid-2">
      <div class="field"><span class="field-label">模式</span><div id="preset-mode"></div></div>
      <label class="field"><span class="field-label">画面比例</span><input class="input input-mono" id="preset-ratio" value="${esc(draft.ratio)}" placeholder="留空跟随节点" spellcheck="false"></label>
      <div class="field"><span class="field-label">基准风格</span><div id="preset-style"></div></div>
    </div>
    <div class="stack" id="preset-roles">
      <div class="field"><span class="field-label">主角色（可选）</span><div id="preset-main"></div></div>
      <div class="field"><span class="field-label">客串角色（可选）</span><div class="chip-list" id="preset-companions"></div></div>
    </div>`;
  return openModal({title:preset?'编辑场景预设':'新建场景预设',desc:'提示词和场景图至少保留一项。预设不保存指定尺寸和思考强度，载入时会清空这两项。保存后可为未标注的图片进行 AI 打标。',
    confirmText:'保存预设',inputPlaceholder:'场景名称',defaultValue:preset?.name||'',content,
    setup:()=>{
      const preview=$('#preset-preview'), file=$('#preset-file'), status=$('#preset-file-status');
      const remove=$('#preset-remove'), choose=$('#preset-choose');
      if(preset?.image)showSceneThumb(preview,preset);
      on('#preset-choose','click',()=>file.click());
      on('#preset-remove','click',()=>{
        change=null;preview.dataset.revision='';preview.hidden=true;preview.removeAttribute('src');
        remove.hidden=true;choose.textContent='添加场景图';status.textContent='未设置场景图';
      });
      on('#preset-file','change',async()=>{
        const selected=file.files[0];file.value='';if(!selected||reading)return;
        reading=choose.disabled=remove.disabled=true;status.textContent='读取中…';
        try{
          const {url,data,mime_type}=await readImageFile(selected);
          change={data,mime_type};preview.dataset.revision='';preview.src=url;preview.hidden=false;
          remove.hidden=false;choose.textContent='更换场景图';status.textContent='新图片将在保存后生效';
        }catch(error){status.textContent=error.message||'无法读取图片，请重试。'}
        finally{reading=choose.disabled=remove.disabled=false}
      });
      renderCustomSelect($('#preset-mode'),Object.entries(MODE_LABELS).map(([value,label])=>({value,label})),draft.mode,value=>{draft.mode=value;renderPresetRoles(draft)},'生成模式');
      renderCustomSelect($('#preset-style'),sceneStyleOptions(),draft.style_override,value=>{draft.style_override=value},'成像基准风格');
      renderPresetRoles(draft);
      delegate('#preset-roles','click','[data-preset-companion]',button=>{
        const id=button.dataset.presetCompanion, selected=draft.companion_ids.includes(id), max=state.settingsBaseline.persona_config?.max_companions;
        if(!selected&&Number.isInteger(max)&&draft.companion_ids.length>=max){showModalError(`最多可选择 ${max} 名客串角色。`);return}
        draft.companion_ids=selected?draft.companion_ids.filter(value=>value!==id):[...draft.companion_ids,id];
        setActive(button,!selected);showModalError('');
      });
    },
    onConfirm:async(name)=>{
      const body=presetBody({...draft,prompt:$('#preset-prompt').value.trim(),ratio:$('#preset-ratio').value.trim()},name);
      if(reading)throw new Error('图片还在读取，请稍后保存。');
      if(!body.prompt&&!(change===undefined?draft.image:change))throw new Error('请填写提示词或添加场景图。');
      Object.assign(body,annotationFields('preset'),{candidate:$('#preset-candidate').checked});
      if(change!==undefined)body.scene_image=change;
      if(preset){body.id=preset.id;body.image=preset.image||''}
      const result=await apiPost('playground/presets/save',body);
      if(!result.success)throw new Error(result.message||'保存场景预设失败。');
      if(!presetRecord(result.preset))throw new Error('服务端返回的预设格式无效，请重新读取。');
      const saved=result.preset;
      state.presets=[saved,...state.presets.filter(item=>item.id!==saved.id)];
      if(preset?.image&&preset.image!==saved.image)sceneThumbs.delete(preset.image);
      if(state.pg.scene?.id===saved.id){state.pg.scene=saved;renderPlayground()}
      state.presetId=saved.id;invalidatePlayground();renderPresetLibrary();notify(`已保存场景「${saved.name}」。`);
    }});
}
function deleteSelectedPreset(){
  const preset=selectedPreset();if(!preset)return;
  return openModal({title:'删除场景预设',desc:`确认删除场景「${preset.name}」？保留当前输入，已载入的场景将解除锁定。`,confirmText:'删除预设',danger:true,
    onConfirm:async()=>{
      const result=await apiPost('playground/presets/delete',{id:preset.id});
      if(!result.success)throw new Error(result.message||'删除场景预设失败。');
      sceneThumbs.delete(preset.image);
      if(state.pg.scene?.id===preset.id)releaseScene();else invalidatePlayground();
      state.presets=state.presets.filter(item=>item.id!==preset.id);state.presetId='';renderPresetLibrary();notify('已删除场景预设。');
    }});
}

// 成图素材按服务端 ID 写入，不从画廊顺序或当前角色列表推断归属。
function validCooldown(seconds){return Number.isInteger(seconds)&&seconds>=0&&seconds<=604800}
function renderFinishedPolicy(){
  const config=state.config.finished_library_config;
  const toggle=$('#finished-enable'),cooldown=$('#finished-cooldown');
  const pending=state.pendingToggles.get(toggleKey(['settings'],'finished_library_config.enable'));
  syncSwitch(toggle,pending?.value??Boolean(config?.enable),Boolean(pending));
  toggle.disabled=!config||Boolean(pending);cooldown.disabled=!config;
  cooldown.value=config?.cooldown_seconds??'';
  cooldown.setAttribute('aria-invalid',String(Boolean(config)&&!validCooldown(config.cooldown_seconds)));
}
function validFinished(item){
  return typeof item?.id==='string'&&item.id&&typeof item.enabled==='boolean'&&typeof item.note==='string'&&
    (item.cast_known===undefined||typeof item.cast_known==='boolean')&&
    ['cast','tags'].every(k=>Array.isArray(item[k])&&item[k].every(v=>typeof v==='string'));
}
function finishedCast(item){return item.cast_known===false?'角色未记录 · 仅归档':item.cast.join('、')||'无角色'}
function finishedCard(item){
  const id=attr(item.id),op=state.finishedWrites.get(item.id),disabled=op?'disabled':'';
  const date=Number.isFinite(item.created_at)?new Date(item.created_at*1000).toLocaleDateString('zh-CN'):'';
  const label=finishedCast(item);
  return `<article class="task-card" data-finished-id="${id}">
    <div class="task-media"><span class="hint">读取缩略图…</span><img hidden alt="${attr(label)} 的成图缩略图"></div>
    <div class="task-body"><div class="row finished-heading"><strong>${esc(label)}</strong>
      <label class="row finished-switch">${item.enabled?'已启用':'已停用'}<span class="switch">
        <input type="checkbox" data-finished-toggle="${id}" aria-label="启用成图：${attr(label)}" ${item.enabled?'checked':''} ${op||item.cast_known===false?'disabled':''}>
        <span class="switch-track"></span><span class="switch-thumb"></span></span></label></div>
      <span class="hint">${esc(date)}${item.cast_known===false?' · 无法确认角色，不能启用':needsTags(item)?' · 标注后才可匹配':''}</span>
      ${referenceCaption(item)}
      <div class="row finished-actions">
        <button type="button" class="btn btn-sm" data-finished-edit="${id}" ${disabled}>编辑标注</button>
        <button type="button" class="btn btn-sm" data-finished-tag="${id}" aria-describedby="finished-ai-hint" ${op||!needsTags(item)?'disabled':''}>${op==='auto-tag'?'打标中…':'AI 视觉打标'}</button>
        <button type="button" class="btn btn-sm btn-ghost" data-finished-delete="${id}" ${disabled}>删除</button>
      </div></div></article>`;
}
async function showFinishedThumb(card){
  const id=card.dataset.finishedId, cache=state.finishedThumbs;
  if(!cache.has(id))cache.set(id,apiGet('finished/thumbnail',{id}).then(imageDataUrl).catch(()=>''));
  const src=await cache.get(id);
  if(!card.isConnected||card.dataset.finishedId!==id)return;
  if(!src){card.querySelector('.hint').textContent='缩略图不可用';return}
  card.querySelector('.hint').hidden=true;
  const img=card.querySelector('img');img.src=src;img.hidden=false;
}
let finishedObserver,reloadFinishedAfterRead=false;
function renderFinished(){
  const root=$('#finished-list'),query=$('#finished-search').value.trim().toLowerCase();
  const rows=state.finished.filter(item=>!query||[finishedCast(item),...item.tags,item.note].some(text=>text.toLowerCase().includes(query)));
  $('#finished-count').textContent=query?`${rows.length} / ${state.finished.length}`:String(rows.length);
  const focused=document.activeElement?.closest?.('[data-finished-id]');
  const focusKey=focused&&['toggle','edit','tag','delete'].find(k=>document.activeElement.hasAttribute(`data-finished-${k}`));
  finishedObserver?.disconnect();
  root.innerHTML=rows.map(finishedCard).join('')||`<p class="empty">${query?'没有匹配的成图。':'还没有成图素材。打开任务画廊，在成功的作品下点击「收入成图素材库」。'}</p>`;
  if(typeof IntersectionObserver!=='undefined'&&!finishedObserver){
    finishedObserver=new IntersectionObserver(entries=>{
      for(const {target,isIntersecting} of entries)if(isIntersecting&&target.isConnected){finishedObserver.unobserve(target);showFinishedThumb(target)}
    },{rootMargin:'320px'});
  }
  for(const card of root.querySelectorAll('[data-finished-id]')){
    if(focusKey&&card.dataset.finishedId===focused.dataset.finishedId)card.querySelector(`[data-finished-${focusKey}]`).focus({preventScroll:true});
    if(finishedObserver)finishedObserver.observe(card);else showFinishedThumb(card);
  }
}
async function loadFinished(){
  if(!state.settingsLoaded)action(loadSettings)();
  if(state.finishedWrites.size||state.finishedLoading)return;
  const status=$('#finished-status');status.textContent='正在读取成图素材…';
  state.finishedLoading=true;$('#finished-refresh').disabled=true;$('#finished-list').inert=true;
  try{
    const result=await apiGet('finished');
    if(!result.success)throw new Error(result.message);
    if(!Array.isArray(result.items)||!result.items.every(validFinished)||new Set(result.items.map(item=>item.id)).size!==result.items.length)
      throw new Error('成图素材列表回执无效。');
    state.finished=result.items;state.finishedThumbs.clear();renderFinished();status.textContent='';
  }catch(error){status.textContent=error.message||'读取成图素材失败，请重试。';notify(status.textContent,true)}
  finally{
    state.finishedLoading=false;$('#finished-refresh').disabled=false;$('#finished-list').inert=false;
    if(reloadFinishedAfterRead){reloadFinishedAfterRead=false;if(state.view==='finished')loadFinished()}
  }
}
async function writeFinished(item,operation,patch={}){
  const {id}=item;
  if(state.finishedWrites.has(id)||state.finishedLoading||!state.finished.includes(item))throw new Error('素材已变更或正在处理，请稍后重试。');
  state.finishedWrites.set(id,operation);$('#finished-refresh').disabled=true;renderFinished();
  try{
    const result=await apiPost('finished/'+operation,{id,...patch});
    if(!result.success)throw new Error(result.message);
    if(operation==='delete'){
      state.finished=state.finished.filter(entry=>entry.id!==id);state.finishedThumbs.delete(id);
    }else{
      if(!validFinished(result.item)||result.item.id!==id||('enabled' in patch&&result.item.enabled!==patch.enabled))throw new Error('成图素材回执无效，请刷新列表核对。');
      state.finished=state.finished.map(entry=>entry.id===id?result.item:entry);
    }
    const message=operation==='delete'?'已从素材库删除。':operation==='auto-tag'?'已完成 AI 视觉打标。':'enabled' in patch?patch.enabled?'成图已启用。':'成图已停用。':'标签和备注已保存。';
    $('#finished-status').textContent=message;notify(message);
  }finally{
    state.finishedWrites.delete(id);$('#finished-refresh').disabled=Boolean(state.finishedWrites.size);renderFinished();
  }
}
function finishedAction(button){
  const id=button.closest('[data-finished-id]').dataset.finishedId, item=state.finished.find(entry=>entry.id===id);
  if(!item||state.finishedWrites.has(id)||state.finishedLoading)return;
  const d=button.dataset;
  if(d.finishedTag!==undefined){if(needsTags(item))return writeFinished(item,'auto-tag');return}
  if(d.finishedToggle!==undefined){if(item.cast_known!==false)return writeFinished(item,'update',{enabled:button.checked});return}
  if(d.finishedDelete!==undefined)return openModal({title:'删除成图素材？',desc:`${finishedCast(item)} · 只删除素材库中的副本，任务画廊不受影响。`,danger:true,confirmText:'删除素材',onConfirm:()=>writeFinished(item,'delete')});
  return openModal({title:'编辑成图标注',desc:finishedCast(item),confirmText:'保存标注',
    content:`<label class="field"><span class="field-label">标签</span><input class="input" id="finished-tags" autocomplete="off">
      <span class="hint">用逗号分隔，最多 12 个，每个不超过 24 字。</span></label>
      <label class="field"><span class="field-label">备注（最多 160 字）</span><textarea class="textarea" id="finished-note" rows="3"></textarea>
      <span class="hint">清空标签和备注并保存后，可重新使用 AI 视觉打标。</span></label>`,
    setup:()=>{$('#finished-tags').value=item.tags.join('，');$('#finished-note').value=item.note},
    onConfirm:()=>writeFinished(item,'update',annotationFields('finished'))});
}

const TASK_STAGES={
  queued:'排队中',preparing_references:'准备参考图',building_persona:'构建人设',deciding_references:'选择参考图',
  optimizing_prompt:'优化提示词',requesting_provider:'请求绘图节点',retrying_text:'改用文生图重试',rewriting:'改写提示词',
  processing_result:'处理成图',reviewing:'审查成图',redrawing:'重新绘制',decorating:'添加配文',sending:'发送中',finished:'已结束'
};
function taskElapsed(item){
  return Number.isFinite(item.elapsed_seconds)&&item.elapsed_seconds>=0?`${item.elapsed_seconds.toFixed(1)} 秒`:item.elapsed_ms!=null?formatElapsed(item.elapsed_ms):'';
}
function stageName(item){return Object.hasOwn(TASK_STAGES,item.stage)?TASK_STAGES[item.stage]:item.stage||'进行中'}
function taskStateLabel(item){return Object.hasOwn(TASK_STATE_LABELS,item.state)?TASK_STATE_LABELS[item.state]:item.state||'未知'}
function taskState(item){
  if(item.live===true)return 'running';
  if(item.state==='succeeded'||item.state==='partial_success')return 'succeeded';
  if(['created','queued','preparing','running'].includes(item.state))return 'running';
  return 'failed';
}
const addingFinished=new Set();
function canReuseTask(item){return taskState(item)==='succeeded'&&Boolean(item.task_id&&item.output_name)}
function finishedHit(hit){return hit===true?'<span class="pill good finished-hit" data-finished-hit>命中成图素材库</span>':''}
function outputPager(item){
  const names=item.output_names;
  if(!Array.isArray(names)||names.length<2||!names.includes(item.output_name))return '';
  return `<div class="row task-output-pager">
    <button type="button" class="btn btn-sm btn-ghost" data-task-step="-1">上一张</button>
    <span data-task-position aria-live="polite">${names.indexOf(item.output_name)+1} / ${names.length}</span>
    <button type="button" class="btn btn-sm btn-ghost" data-task-step="1">下一张</button>
  </div>`;
}
function stepTaskOutput(id,step){
  const index=state.tasks.findIndex(item=>item.task_id===id),item=state.tasks[index];
  const names=item?.output_names;
  if(!Array.isArray(names)||names.length<2||![-1,1].includes(step))return;
  const position=(names.indexOf(item.output_name)+step+names.length)%names.length;
  // Keep in-flight reads, full-size previews and writes bound to their original selection.
  const selected=state.tasks[index]={...item,output_name:names[position]};
  const preview=$(`#task-list [data-task-preview="${index}"]`);
  if(preview){
    preview.textContent='读取缩略图…';
    const counter=preview.closest('[data-task-id]')?.querySelector('[data-task-position]');
    if(counter)counter.textContent=`${position+1} / ${names.length}`;
  }
  return loadTaskThumb(selected,index);
}
function taskActions(item){
  if(!canReuseTask(item))return '';
  const id=attr(item.task_id);
  return `<div class="task-actions">
    <button type="button" class="btn btn-sm" data-finished-add="${id}" ${addingFinished.has(item.task_id)?'disabled':''}>收入成图素材库</button>
    <button type="button" class="btn btn-sm btn-accent-soft" data-remix="${id}">回炉 Remix</button>
    <button type="button" class="btn btn-sm" data-remix-image="${id}">带原图回炉</button>
  </div>`;
}
async function addFinished(item,button){
  const id=item.task_id;
  if(!canReuseTask(item)||addingFinished.has(id))return;
  addingFinished.add(id);button.disabled=true;
  try{
    const result=await apiPost('finished/add',{task_id:id,filename:item.output_name});
    if(!result.success)throw new Error(result.message);
    if(!validFinished(result.item))throw new Error('收录回执无效，请到成图素材库核对。');
    notify(`已收入成图素材库 · ${finishedCast(result.item)}`);
    if(state.view==='finished'){
      // 收录耗时期间用户可能已切到素材库。不要让早于收录结果的列表覆盖新项目。
      if(state.finishedLoading)reloadFinishedAfterRead=true;
      else if(!state.finished.some(row=>row.id===result.item.id)){state.finished.unshift(result.item);renderFinished()}
    }
  }finally{
    addingFinished.delete(id);button.disabled=false;
    // 搜索或切换筛选条件后，画廊可能已创建新按钮。
    for(const current of $('#task-list').querySelectorAll('[data-finished-add]')){
      if(current.dataset.finishedAdd===id)current.disabled=false;
    }
  }
}
function renderTask(item,index){
  const id=String(item.task_id||'');
  const label=taskStateLabel(item);
  const kind=item.kind==='playground'?(MODE_LABELS[item.mode]||'测试台'):item.kind==='persona'?'人设图':'通用绘图';
  const timestamp=item.live&&item.created_at||item.updated_at;
  const when=timestamp?new Date(timestamp*1000).toLocaleString('zh-CN'):'';
  const meta=[item.node_id,item.model];
  if(item.live!==true)meta.push(taskElapsed(item));
  else if(item.output_name)meta.push(stageName(item),taskElapsed(item));
  const errors=Array.isArray(item.errors)?item.errors.join(' / '):'';
  const allocation=Object.entries(item.allocation||{}).map(([name,count])=>`${name} ${Number(count)||0}`).join('、');
  const thumb=state.taskThumbs.get(item);
  const placeholder=item.live===true?`<div class="task-progress"><strong>${esc(stageName(item))}</strong><span>${esc(taskElapsed(item))}</span></div>`:'<span class="empty">无交付图像</span>';
  const picture=item.output_name?`<button type="button" class="image-preview task-thumb" data-task-preview="${index}" aria-label="查看${esc(taskLabel(item))}">${thumb?.src?`<img src="${esc(thumb.src)}" alt="">`:`<span>${esc(thumb?.error||'读取缩略图…')}</span>`}</button>`:placeholder;
  return `<article class="task-card" data-task-id="${esc(id)}"><div class="task-media">${picture}<span class="pill ${taskState(item)==='succeeded'?'good':taskState(item)==='running'?'accent':'danger'} task-badge" data-task-state="${esc(item.state)}">${esc(label)}</span><span class="pill task-kind">${esc(kind)}</span></div>
    <div class="task-body"><div class="row task-detail" style="justify-content:space-between"><code title="${esc(id)}">${esc(id.slice(0,8))}</code><span>${esc(when)}</span></div>
    ${outputPager(item)}${finishedHit(item.finished_hit)}
    ${item.review_warning===true?'<span class="summary-warn">审查警告 · 请查看详情</span>':''}
    ${item.final_prompt?`<div class="task-prompt">${esc(item.final_prompt)}</div>`:''}${errors?`<div class="task-err">${esc(errors)}</div>`:''}
    <div class="row task-detail">输入 ${Number(item.input_count)||0} 张 · 输出 ${Number(item.output_count)||0} 张${allocation?` · 分配：${esc(allocation)}`:''}</div>
    <div class="row task-detail"><span>引用 ${Number.isSafeInteger(item.reference_count)?item.reference_count:'未记录'} 张</span>${item.error_code?`<code class="task-err">${esc(item.error_code)}</code>`:''}</div>
    <div class="row task-detail" style="justify-content:space-between"><span>${esc(meta.filter(Boolean).join(' · '))}</span>
    ${id?`<button type="button" class="btn btn-sm btn-ghost" data-task-detail="${index}">查看详情</button>`:''}</div>
    ${taskActions(item)}</div></article>`;
}
// 只替换实际改变的内容。保留图片、焦点、提示词选区和展开状态，详情刷新不重开弹窗。
function syncTaskParts(parent,source){
  const previous=[...parent.childNodes], next=[...source.childNodes];
  next.forEach((part,i)=>{
    const node=previous[i];
    if(!node){parent.append(part);return}
    if(node.nodeName==='DETAILS'&&part.nodeName==='DETAILS')part.open=node.open;
    if(node.isEqualNode(part))return;
    if(node.nodeType===1&&node.cloneNode(false).isEqualNode(part.cloneNode(false)))syncTaskParts(node,part);
    else node.replaceWith(part);
  });
  previous.slice(next.length).forEach(node=>node.remove());
}
function renderTaskCards(cards,previous){
  const root=$('#task-list');
  const old=new Map([...root.querySelectorAll('[data-task-id]')].map(node=>[node.dataset.taskId,node]));
  if(!cards.length||!old.size){
    root.innerHTML=cards.map(({item,index})=>renderTask(item,index)).join('')||'<p class="empty">当前筛选条件下没有任务记录。</p>';
    return;
  }
  const template=document.createElement('template');
  cards.forEach(({item,index},position)=>{
    let node=old.get(item.task_id);
    if(node){
      old.delete(item.task_id);
      // 新任务插队时只改索引，不重新解码历史缩略图。
      const preview=node.querySelector('[data-task-preview]');
      const detail=node.querySelector('[data-task-detail]');
      if(detail.dataset.taskDetail!==String(index)){
        detail.dataset.taskDetail=index;
        if(preview)preview.dataset.taskPreview=index;
      }
    }
    if(!node||item!==previous?.get(item.task_id)){
      template.innerHTML=renderTask(item,index);
      const fresh=template.content.firstElementChild;
      if(node)syncTaskParts(node,fresh);else node=fresh;
    }
    if(root.children[position]!==node)root.insertBefore(node,root.children[position]||null);
  });
  old.forEach(node=>node.remove());
}
function renderTasks(previous){
  const list=state.tasks;
  const count=kind=>list.filter(item=>taskState(item)===kind).length;
  const kpis=$('#task-kpis');
  const stats=[['近期总任务',list.length],['已交付成功',count('succeeded'),'good'],['队列进行中',count('running'),'accent-2'],['失败 / 超时',count('failed'),'danger']];
  const values=kpis.querySelectorAll('.kpi-val');
  if(!values.length)kpis.innerHTML=stats.map(([label,n,color])=>`<div class="kpi-card"><div class="kpi-label">${label}</div><div class="kpi-val" ${color?`style="color:var(--${color})"`:''}>${n}</div></div>`).join('');
  else values.forEach((el,i)=>{if(el.textContent!==String(stats[i][1]))el.textContent=stats[i][1]});
  const q=$('#task-search').value.trim().toLowerCase();
  const cards=list.map((item,index)=>({item,index})).filter(({item})=>{
    if(state.taskFilter!=='all'&&taskState(item)!==state.taskFilter)return false;
    return !q||[item.task_id,item.final_prompt,item.node_id,item.model,item.kind,item.error_code,item.live&&stageName(item)]
      .some(value=>String(value||'').toLowerCase().includes(q));
  });
  renderTaskCards(cards,previous);
}
const GALLERY_LIMIT=30;
let taskPoll,activeCount=0;
function galleryVisible(){return state.view==='tasks'&&!document.hidden}
function stopTaskPolling(){
  ++taskRequestSeq;
  if(taskPoll!=null)clearTimeout(taskPoll);
  taskPoll=null;
}
function taskStatus(){return state.tasks.length?`共 ${state.tasks.length} 条任务${activeCount?` · ${activeCount} 条进行中，自动刷新`:''}`:'还没有任务记录。'}
function taskRows(result){
  if(!result.success)throw new Error(result.message||'读取任务失败，请重试。');
  if(!Array.isArray(result.tasks))throw new Error('任务列表回执无效。');
  const rows=new Map();
  for(const item of result.tasks){
    if(record(item)&&typeof item.task_id==='string'&&item.task_id)rows.set(item.task_id,item);
  }
  return rows;
}
async function loadTaskThumb(item,index,seq=taskRequestSeq){
  if(!item.output_name||state.taskThumbs.has(item))return;
  let src='',error='';
  try{const response=await apiGet('task-image',{...taskImageParams(item),size:'thumb'});src=imageDataUrl(response);if(!src)error=response.message!=='ok'&&response.message||'缩略图无效，点击查看原图';}
  catch(reason){error=reason.message||'缩略图读取失败，点击查看原图'}
  if(seq!==taskRequestSeq||state.tasks[index]!==item)return;
  state.taskThumbs.set(item,{src,error});
  const button=$(`#task-list [data-task-preview="${index}"]`);
  if(button)button.innerHTML=src?`<img src="${esc(src)}" alt="">`:`<span>${esc(error)}</span>`;
}
async function loadTasks(liveOnly=false){
  stopTaskPolling();
  if(!galleryVisible())return;
  const seq=taskRequestSeq,status=$('#task-status');
  if(!liveOnly)status.textContent='正在读取任务……';
  try{
    let result=await apiGet('tasks',liveOnly?{live:1}:{limit:GALLERY_LIMIT});
    if(seq!==taskRequestSeq)return;
    let rows=taskRows(result);
    const previous=new Map(state.tasks.map(item=>[item.task_id,item]));
    if(liveOnly){
      // 轻量回执没有终态。一次补取整个列表，同时收齐这次消失的所有活动 ID。
      if(state.tasks.some(item=>item.live===true&&!rows.has(item.task_id))){
        result=await apiGet('tasks',{limit:GALLERY_LIMIT});
        if(seq!==taskRequestSeq)return;
        rows=taskRows(result);
      }else{
        const merged=new Map([...rows].filter(([id])=>!previous.has(id)));
        for(const [id,item] of previous)merged.set(id,rows.get(id)||item);
        rows=merged;
      }
    }
    // 30 是近期历史上限，不能截掉其他进行中的 ID，否则无法发现其结束。
    const all=[...rows.values()];
    const liveCount=all.filter(item=>item.live===true).length;
    state.tasks=all.slice(0,Math.max(GALLERY_LIMIT,liveCount));
    state.tasksLoaded=true;
    for(const item of state.tasks){
      const prior=previous.get(item.task_id), thumb=state.taskThumbs.get(prior);
      if(prior&&Array.isArray(item.output_names)&&item.output_names.includes(prior.output_name))item.output_name=prior.output_name;
      if(thumb&&prior.output_name===item.output_name&&(thumb.src||liveOnly))state.taskThumbs.set(item,thumb);
    }
    // 旧历史中的 running 不代表进程仍存活，不能据此启动轮询。
    activeCount=Number.isSafeInteger(result.active_count)&&result.active_count>=0?result.active_count:liveCount;
    updateSidebarStatus();renderTasks(previous);
    const summary=taskStatus();if(status.textContent!==summary)status.textContent=summary;
    await Promise.all([refreshTaskDetail(seq),...state.tasks.map((item,index)=>loadTaskThumb(item,index,seq))]);
  }catch(error){
    if(seq!==taskRequestSeq)return;
    status.textContent=error.message||'读取任务失败，请重试。';
    if(!liveOnly)notify(status.textContent,true);
  }finally{
    if(seq===taskRequestSeq&&activeCount>0&&galleryVisible())taskPoll=setTimeout(()=>loadTasks(true),2500);
  }
}

function taskReferences(task){
  if(!Array.isArray(task.reference_thumbnails))return [];
  return task.reference_thumbnails.filter(ref=>record(ref)&&Object.hasOwn(roleTitles,ref.source)
    &&safeImageUrl(ref.data_url)&&ref.data_url.startsWith(`data:${ref.mime_type};base64,`));
}
function taskScene(task,item){
  const replay=record(task.replay)?task.replay:{};
  // 旧人设任务无法解析角色时，详情可能只有通用的 t2i / i2i 模式；仍需用户明确选择主角色。
  const mode=item.kind==='persona'?'persona':Object.hasOwn(MODE_LABELS,replay.mode)?replay.mode:Object.hasOwn(MODE_LABELS,item.mode)?item.mode:'t2i';
  const prompt=[replay.prompt,task.outbound_prompt,item.final_prompt].find(value=>typeof value==='string'&&value.trim())||'';
  return {...replay,mode,prompt,ratio:replay.ratio??(replay.size?'':item.ratio)??''};
}
function originalAsReference(result,item){
  const url=imageDataUrl(result);
  if(!url)throw new Error(result.message&&result.message!=='ok'?result.message:'读取成图原图失败，测试台输入未更改。');
  const [header,data]=url.split(','),mime_type=header.slice(5,-7).toLowerCase();
  const size=data.length*3/4-(data.endsWith('==')?2:data.endsWith('=')?1:0);
  if(!UPLOAD_IMAGE_TYPES.has(mime_type)||size>Math.min(uploadLimit(),32*1024*1024))throw new Error('成图原图格式或体积不符合外部参考要求，测试台输入未更改。');
  return {data,mime_type,size,url,name:item.output_name};
}
async function remixTask(item,includeImage){
  if(modal||openingTask||!canReuseTask(item))return;
  if(state.pg.busy||state.pg.reading)throw new Error('测试台正在处理请求，请完成后再回炉。');
  const ticket=openingTask={item},status=$('#task-status');
  const current=()=>openingTask===ticket&&galleryVisible()&&!modal;
  status.textContent=includeImage?'正在读取参数和成图原图…':'正在读取回炉参数…';
  try{
    const task=await readTaskDetail(item.task_id);
    if(!current())return;
    if(!taskScene(task,item).prompt)throw new Error('任务未记录可复用的提示词，测试台输入未更改。');
    const original=includeImage?originalAsReference(await apiGet('task-image',{...taskImageParams(item),size:'full'}),item):null;
    if(current())replayTask(task,item,taskReferences(task),{remix:true,original});
  }catch(error){if(current())throw error}
  finally{if(openingTask===ticket){openingTask=null;status.textContent=taskStatus()}}
}
function replayTask(task,item,refs,{remix=false,original=null}={}){
  const scene=taskScene(task,item), pg=state.pg;
  if(!scene.prompt||pg.busy){notify(pg.busy?'测试台正在处理请求，请完成后再复填。':'这条任务没有可复用的提示词。',true);return}
  const notice=restoreScene(scene);
  if(scene.prompt!==task.replay?.prompt||scene.partial&&!scene.main_persona_id&&!Object.hasOwn(scene,'use_optimizer'))notice.push('原始描述不完整，已使用历史提示词，请核对。');
  if(pg.mode==='persona'&&!scene.main_persona_id)notice.push('未记录主角色，请重新选择。');
  if(scene.style_override&&!pg.styleOverride)notice.push('原风格不可用，请重新选择。');
  pg.nodeId='auto';
  if(typeof scene.node_id==='string'&&scene.node_id&&scene.node_id!=='auto'){
    if(committedNodes().some(node=>node.id===scene.node_id&&node.enabled&&node.complete))pg.nodeId=scene.node_id;
    else notice.push('原节点不可用，已改为自动选择。');
  }
  pg.useOptimizer=scene.use_optimizer===true;
  pg.useBaidu=scene.use_baidu===true;
  if(original){
    if(pg.mode==='t2i')pg.mode='i2i';
    pg.i2iFiles=[original];notice.push('已将本次成图原图作为唯一外部参考。');
  }else if(remix){
    if(refs.some(ref=>ref.source==='external'))notice.push('未带入旧任务的外部参考图，请按需补图。');
  }else if(pg.mode!=='t2i')pg.i2iFiles=refs.filter(ref=>ref.source==='external'&&UPLOAD_IMAGE_TYPES.has(ref.mime_type)).slice(0,20).map((ref,index)=>{
    const data=ref.data_url.split(',')[1],size=data.length*3/4-(data.endsWith('==')?2:data.endsWith('=')?1:0);
    return {url:ref.data_url,mime_type:ref.mime_type,data,size,name:`任务参考缩略图 ${index+1}`};
  });
  if(!original&&pg.i2iFiles.length)notice.push('只复填了低分辨率外部参考缩略图，不是原图；运行前请核对或替换。');
  if(task.reference_decision?.scene||refs.some(ref=>ref.source==='scene'))notice.push('场景未自动复用，按需重新载入。');
  if(refs.some(ref=>['identity','outfit','persona'].includes(ref.source)))notice.push('角色缩略图仅供查看，不会当作外部图复填。');
  if(!task.replay||scene.partial||!Object.hasOwn(scene,'thinking')||!Object.hasOwn(scene,'size')||pg.mode==='i2i'&&!pg.i2iFiles.length||Number(task.reference_count)>refs.length)notice.push('任务历史可能不完整，请核对参数并按需补图。');
  pg.restoreNotice=['已送入测试台，未发起生成请求。',...notice].join(' ');
  invalidatePlayground();selectView('playground');$('#pg-prompt').focus();
}
// 同一份服务端参数回执用于预览、试跑和逐轮历史。不要用当前节点或开关补全历史。
function parameterDecisionHtml(decision){
  if(!record(decision)||(!decision.size_source&&!decision.thinking_source))return '';
  const sources={user:'手动指定',extra:'调用附加参数',optimizer:'副脑决策',default:'节点默认',unsupported:'不支持',recovery:'尺寸自愈'};
  const canvas=[decision.size,decision.aspect_ratio,decision.resolution].filter(Boolean).join(' · ');
  const wire=decision.thinking_field&&decision.thinking_value!=null&&decision.thinking_value!==''?`${decision.thinking_field}=${decision.thinking_value}`:'';
  const thinking=[decision.thinking,wire].filter(Boolean).join(' · ');
  const field=(label,value,source)=>source?`<div><span>${label} · ${knownLabel(sources,source)}</span><b>${esc(value||'未发送')}</b></div>`:'';
  return `<section class="parameters" data-parameters aria-label="绘图参数">
    <strong>绘图参数${typeof decision.smart==='boolean'?decision.smart?' · 自动决策已开启':' · 自动决策已关闭':''}</strong>
    ${field('尺寸',canvas,decision.size_source)}${field('思考强度',thinking,decision.thinking_source)}
    ${decision.note?`<p class="hint">${esc(decision.note)}</p>`:''}</section>`;
}
const ROUND_TRIGGERS={finished_reuse:'命中成图素材库',size_recovery:'尺寸 400 自愈',initial:'首次绘制',fallback:'节点回退',safety_rewrite:'安全改写',text_fallback:'转为文生图',review_redraw:'审查重绘'};
const ROUND_STATES={running:'进行中',succeeded:'成功',failed:'失败',timed_out:'超时',cancelled:'已取消',rejected:'未通过'};
const REVIEW_STATES={passed:'通过',rejected:'未通过',unavailable:'不可用',disabled:'未启用'};
const REVIEW_ACTIONS={pass:'放行',block:'拦截',redraw:'重绘',warn:'警告后发送'};
function knownLabel(labels,key){return Object.hasOwn(labels,key)?labels[key]:'未记录'}
function renderReviewResult(review,i){
  const retries=Array.isArray(review.network_retries)?review.network_retries.slice(0,2).filter(reason=>typeof reason==='string'):[];
  const lines=Object.entries(REVIEW_DIMENSIONS).map(([key,[label]])=>{
    const entry=review.dimensions?.[key];if(!record(entry))return '';
    const {severity,threshold}=entry;
    const measured=Number.isInteger(severity)&&severity>=0&&severity<=3;
    const limited=Number.isInteger(threshold)&&threshold>=1&&threshold<=3;
    const hit=measured&&limited&&severity>=threshold;
    return `<li><div class="row"><span>${label}</span><span class="${hit?'summary-warn':''}">严重度 ${measured?severity:'—'} · 阈值 ${limited?threshold:'—'}${hit?' · 未通过':''}</span></div>
      ${entry.reason?`<p>${esc(entry.reason)}</p>`:''}</li>`;
  }).join('');
  return `<div class="round-review"><strong>审查 ${Number.isSafeInteger(review.index)?review.index:i+1} · ${knownLabel(REVIEW_STATES,review.status)}</strong>
    <span class="${review.action==='block'?'summary-error':review.action==='pass'?'summary-ok':'summary-warn'}">${knownLabel(REVIEW_ACTIONS,review.action)}</span>
    ${retries.length?`<p>审查网络重试 ${retries.length} 次：${retries.map(esc).join('、')}</p>`:''}
    ${review.reason?`<p>${esc(review.reason)}</p>`:''}${lines?`<ul>${lines}</ul>`:''}</div>`;
}
function timelineHtml(task){
  const rounds=Array.isArray(task.timeline)?task.timeline.filter(record):[];
  if(!rounds.length)return '';
  return `<section class="task-timeline"><h3>生成时间线</h3><ol>${rounds.map((round,i)=>{
    const n=Number.isSafeInteger(round.round)?round.round:i+1;
    const refs=Number.isSafeInteger(round.reference_count)?`引用 ${round.reference_count} 张`:'引用数未记录';
    const info=[round.node,round.model,refs].filter(Boolean).join(' · ');
    const elapsed=taskElapsed(round);
    const error=[round.error_code,round.error].filter(Boolean).join(' · ');
    const reviews=Array.isArray(round.reviews)?round.reviews.filter(record):[];
    return `<li data-round="${n}"><div class="row"><strong>第 ${n} 轮 · ${knownLabel(ROUND_TRIGGERS,round.trigger)}</strong>
      <span class="round-status" data-status="${esc(round.status)}">${knownLabel(ROUND_STATES,round.status)}</span></div>
      <p class="round-meta">${esc(info)}${elapsed?`<span> · ${esc(elapsed)}</span>`:''}</p>
      ${parameterDecisionHtml(round.parameter_decision)}
      <p ${round.feedback?'':'hidden'}>${round.trigger==='review_redraw'?'重绘反馈':'本轮说明'}：${esc(round.feedback)}</p>
      ${round.prompt?`<details><summary>本轮提示词</summary><pre class="pi-final">${esc(round.prompt)}</pre></details>`:''}
      ${error?`<p class="task-err">${esc(error)}</p>`:''}
      ${reviews.map(renderReviewResult).join('')}</li>`;
  }).join('')}</ol></section>`;
}
function taskDetailHtml(task,item,refs){
  const count=Number.isSafeInteger(task.reference_count)?task.reference_count:'未记录';
  const prompt=typeof task.outbound_prompt==='string'?task.outbound_prompt:'';
  const status=[taskStateLabel(item),item.live===true&&stageName(item),taskElapsed(item)].filter(Boolean).join(' · ');
  const thumbs=refs.map((ref,index)=>{
    const label=`${roleTitles[ref.source]} ${Number.isSafeInteger(ref.position)?ref.position:index+1}`;
    return `<button type="button" class="image-preview task-reference" data-task-reference="${index}" aria-label="放大${label}"><img src="${esc(ref.data_url)}" alt=""><span>${label}</span></button>`;
  }).join('');
  return `<div class="task-detail-heading"><strong data-detail-state>${esc(status)}</strong>
      ${finishedHit(task.finished_hit??item.finished_hit)}
      ${item.review_warning||task.review_warning?'<span class="summary-warn">审查警告</span>':''}</div>
    <div class="task-detail-status" ${task.fallback_reason?'':'hidden'}>回退原因：${esc(task.fallback_reason)}</div>
    ${timelineHtml(task)}
    <dl class="task-diagnostic" ${task.error_code||item.error_code||task.error_message||!task.timeline?.length?'':'hidden'}>
      <dt class="field-label">报错码</dt><dd><code>${esc(task.error_code||item.error_code||'—')}</code></dd>
      <dt class="field-label">原因</dt><dd>${esc(task.error_message||'未记录')}</dd>
    </dl>
    <div class="field"><div class="row task-prompt-head"><span class="field-label">出站提示词</span>
      ${prompt?'<button type="button" class="btn btn-sm btn-ghost" id="task-copy-prompt">复制出站提示词</button>':''}</div>
      <pre class="pi-final" id="task-outbound-prompt">${esc(prompt||'未记录')}</pre></div>
    ${assignmentHtml(task,true)}
    ${referenceDecisionHtml(task.reference_decision)}
    <div class="field"><span class="field-label">引用参考图 · ${count}${count==='未记录'?'':' 张'}</span>
      ${thumbs?`<div class="task-reference-list" id="task-reference-list">${thumbs}</div>`:'<p class="hint task-detail-status">没有可查看的引用缩略图。</p>'}
      <p class="hint task-detail-status">复填只能使用外部参考缩略图，角色和场景素材仅供查看；运行前请核对参数与图像。</p>
    </div>`;
}
function showTaskDetail(detail){
  const {task,item,refs}=detail;
  return openModal({title:'任务详情',desc:`任务 ${item.task_id}`,content:taskDetailHtml(task,item,refs),
    confirmText:'把参数送入测试台',readOnly:!taskScene(task,item).prompt,
    setup:()=>{modal.taskDetail=detail}
  }).then(confirmed=>{if(confirmed)replayTask(detail.task,detail.item,detail.refs)});
}
function taskDetailClick(button){
  const detail=modal?.taskDetail;if(!detail)return;
  if(button.id==='task-copy-prompt')return copyOutbound(detail.task.outbound_prompt,$('#task-outbound-prompt'));
  const index=Number(button.dataset.taskReference), thumb=detail.refs[index];if(!thumb)return;
  const name=`${roleTitles[thumb.source]} ${Number.isSafeInteger(thumb.position)?thumb.position:index+1} · 缩略图`;
  return openLightbox(name,()=>({success:true,data_url:thumb.data_url}),{inModal:true,alt:name,loading:'正在打开缩略图…'});
}
let openingTask;
async function readTaskDetail(id){
  const result=await apiGet('tasks/detail',{task_id:id});
  if(!result.success)throw new Error(result.message||'读取任务详情失败，请重试。');
  if(!record(result.task)||(result.task.task_id&&result.task.task_id!==id))throw new Error('任务详情回执无效。');
  return result.task;
}
async function refreshTaskDetail(seq){
  const detail=modal?.taskDetail;
  if(!detail||detail.item.live!==true)return;
  const id=detail.item.task_id;
  const current=()=>seq===taskRequestSeq&&detail===modal?.taskDetail;
  try{
    const task=await readTaskDetail(id);
    if(!current())return;
    const item=state.tasks.find(row=>row.task_id===id)||{...detail.item,...task,live:false};
    const refs=taskReferences(task);
    const template=document.createElement('template');template.innerHTML=taskDetailHtml(task,item,refs);
    syncTaskParts($('#modal-content'),template.content);
    Object.assign(detail,{task,item,refs});
    modal.readOnly=!taskScene(task,item).prompt;
    $('#modal-confirm').hidden=modal.readOnly;$('#modal-cancel').textContent=modal.readOnly?'关闭':'取消';
    showModalError('');
  }catch(error){if(current())showModalError('详情更新失败，保留上次结果。请重新打开详情核对。')}
}
async function openTaskDetail(item){
  if(modal||openingTask)return;
  const detail=openingTask={item};
  $('#task-status').textContent='正在读取任务详情…';
  try{
    const task=await readTaskDetail(item.task_id);
    if(openingTask!==detail||!galleryVisible()||modal)return;
    $('#task-status').textContent=taskStatus();
    Object.assign(detail,{task,refs:taskReferences(task)});
    const opened=showTaskDetail(detail);
    // 详情请求可能跨越一次轮询，特别是最后一次终态刷新。
    if(item.live===true&&!state.tasks.includes(item))refreshTaskDetail(taskRequestSeq);
    return opened;
  }catch(error){
    if(openingTask!==detail)return;
    $('#task-status').textContent=error.message||'读取任务详情失败，请重试。';notify($('#task-status').textContent,true);
  }finally{if(openingTask===detail)openingTask=null}
}

function notify(message, error=false){
  if(!message)return;
  const toast=document.createElement('div');
  toast.className=`toast ${error?'danger':'good'}`;
  toast.textContent=String(message);
  const region=$('#toast-wrap');
  region.textContent='';
  region.append(toast);
  setTimeout(()=>toast.remove(),error?6500:3500);
}
function notifyProvider(message,error=false){notify(message,error)}
let modal;
function showModalError(message){
  const error=$('#modal-error');error.textContent=message;error.hidden=!message;
}
function openModal({title,desc,confirmText='确认',danger=false,inputPlaceholder,defaultValue='',content='',setup,onConfirm,readOnly=false}){
  if(modal)return Promise.resolve(null);
  if($('#lightbox-backdrop').classList.contains('open'))closeLightbox();
  const backdrop=$('#modal-backdrop'), input=$('#modal-input'), button=$('#modal-confirm'), cancel=$('#modal-cancel');
  const body=$('#modal-content'), hasInput=typeof inputPlaceholder==='string';
  const trigger=document.activeElement;
  $('#modal-title').textContent=title;
  $('#modal-desc').textContent=desc;
  $('#modal-input-wrap').style.display=hasInput?'block':'none';
  input.placeholder=inputPlaceholder||'';input.value=defaultValue;
  input.setAttribute('aria-label',inputPlaceholder||'输入值');
  button.textContent=confirmText;button.className=`btn ${danger?'btn-danger':'btn-primary'}`;
  button.hidden=readOnly;button.disabled=false;cancel.textContent=readOnly?'关闭':'取消';cancel.disabled=false;
  body.hidden=!content;body.innerHTML=content;
  $('#modal-box').classList.toggle('is-wide',Boolean(content));showModalError('');
  return new Promise(resolve=>{
    modal={hasInput,resolve,trigger,onConfirm,confirmText,readOnly};
    setup?.();backdrop.classList.add('open');$('#modal-box').scrollTop=0;
    (hasInput?input:cancel).focus({preventScroll:true});
  });
}
async function finishModal(confirmed){
  const active=modal;
  if(!active||active.busy||(confirmed&&active.readOnly))return;
  const {hasInput,resolve,trigger,onConfirm,confirmText}=active;
  const input=$('#modal-input'), button=$('#modal-confirm'), cancel=$('#modal-cancel');
  const value=confirmed?(hasInput?input.value.trim():true):null;
  if(confirmed&&hasInput&&!value){if(onConfirm)showModalError('请填写名称。');input.focus();return}
  if(confirmed&&onConfirm){
    active.busy=true;showModalError('');
    button.disabled=true;cancel.disabled=true;input.disabled=true;$('#modal-content').inert=true;
    button.textContent='正在提交…';
    try{await onConfirm(value)}catch(error){showModalError(error.message||'操作失败，请重试。');return}
    finally{
      active.busy=false;button.disabled=false;cancel.disabled=false;input.disabled=false;$('#modal-content').inert=false;
      button.textContent=confirmText;button.focus();
    }
  }
  modal=null;$('#modal-backdrop').classList.remove('open');input.value='';$('#modal-content').innerHTML='';
  trigger?.focus();resolve(value);
}
function confirmAction(desc,confirmText='确认操作'){
  return openModal({title:'确认操作',desc,confirmText,danger:true});
}
let lightboxTrigger;
function closeLightbox(){
  lightboxRequestSeq++;
  const backdrop=$('#lightbox-backdrop');
  const wasOpen=backdrop.classList.contains('open');
  backdrop.classList.remove('open');
  const image=$('#lightbox-image');image.hidden=true;image.removeAttribute('src');
  $('#lightbox-status').textContent='';
  if(wasOpen)lightboxTrigger?.focus();
  lightboxTrigger=null;
}
async function openLightbox(title,fetchImage,{inModal=false,loading='正在读取原图…',alt='原图预览'}={}){
  if(modal&&!inModal)return;
  const seq=++lightboxRequestSeq;
  const status=$('#lightbox-status'), image=$('#lightbox-image');
  lightboxTrigger=document.activeElement;
  $('#lightbox-title').textContent=title;
  status.textContent=loading;image.alt=alt;image.hidden=true;image.removeAttribute('src');
  $('#lightbox-backdrop').classList.add('open');$('#lightbox-close').focus();
  try{
    const result=await fetchImage(), src=imageDataUrl(result);
    if(seq!==lightboxRequestSeq)return;
    if(!src)throw new Error(!result.success&&result.message||'服务端未返回有效原图。');
    image.src=src;image.hidden=false;status.textContent='';
  }catch(error){if(seq===lightboxRequestSeq)status.textContent=error.message||'读取原图失败。'}
}
function renderPersonaOptions(){
  const query=$('#persona-search').value.trim().toLowerCase();
  for(const button of document.querySelectorAll('#persona-filter-seg [data-src]'))setActive(button,button.dataset.src===state.personaSourceFilter);
  $('#persona-cards').innerHTML=state.personas.filter(id=>(state.personaSourceFilter==='all'||state.personaSourceFilter===(isLocalPersona(id)?'local':'persona'))&&(!query||id.toLowerCase().includes(query))).map(id=>{
    const {avatar,count}=state.personaReferences.get(id)||{};
    const src=safeImageUrl(avatar);
    return `<button type="button" class="p-card ${id===state.current?'active':''}" data-pid="${esc(id)}" aria-pressed="${id===state.current}">
      <div class="p-avatar">${src?`<img src="${esc(src)}" alt="">`:esc([...id][0]||'')}</div>
      <div class="p-meta"><div class="p-name">${esc(id)}</div><div class="p-sub">${isLocalPersona(id)?'本地角色':'AstrBot'}${count===undefined?'':` · ${count} 张参考图`}</div></div></button>`;
  }).join('')||'<p class="empty">没有匹配的角色。</p>';
  if(state.view==='playground')renderPlayground();
}
async function actOnSummary(rebuild){
  if(state.rebuilding||state.savingSummary)return;
  const label=rebuild?'重建外观摘要':'保存外观摘要';
  const personaId=rebuild?renderedGalleryTarget(label):renderedPersonaTarget(label);
  if(!personaId)return;
  const detail=state.personaDetail;
  const submittedSummary=$('#persona-summary').value;
  const summary=submittedSummary.trim();
  if(!rebuild&&!summary){notify('外观摘要不能为空。',true);return}
  const body=rebuild?{persona_id:personaId,reference_names:[...state.selectedReferences]}:{persona_id:personaId,summary};
  state.savingSummary=!rebuild;
  if(rebuild)setRebuildLoading(true);
  $('#save-summary').disabled=true;
  try{
    const result=await apiPost(rebuild?'rebuild':'summary',body);
    if(!result.success)throw new Error(result.message||`${label}失败。`);
    notify(result.message||`${label}成功。`);
    if(personaRequestCurrent(detail))await loadPersonaDetail({submittedSummary});
  }finally{state.savingSummary=false;setRebuildLoading(false);$('#save-summary').disabled=!personaRequestCurrent(state.personaDetail)}
}
async function removeReference(filename){
  const personaId=renderedGalleryTarget('移除参考图');
  if(!personaId||!await confirmAction(`移除「${personaId}」的参考图「${assetTitle(filename)}」？`,'移除图片'))return;
  if(renderedGalleryTarget('移除参考图')!==personaId)return;
  const result=await apiPost('delete',{persona_id:personaId,filename});
  if(!result.success)throw new Error(result.message||'移除参考图失败。');
  notify(result.message||'已移除图片。');
  if(state.current===personaId)await loadPersonaDetail();
}
function renderQuotaTags(field,id,kind){
  const panel=$('#'+id);
  const tags=lineList(state.config.quota_config?.[field]);
  panel.innerHTML=tags.map(value=>`<span class="tag-item ${kind}">${esc(value)}<button type="button" data-remove-tag="${esc(value)}" data-quota-tag="${field}" aria-label="移除 ${esc(value)}">×</button></span>`).join('')+
    `<input type="text" data-quota-tag="${field}" aria-label="${kind==='good'?'无限额度白名单':'黑名单'}用户 ID" placeholder="输入用户 ID，按 Enter 添加" ${state.settingsLoaded?'':'disabled'}>`;
}
function renderQuotaPolicy(){
  const config=state.config.quota_config||{};
  for(const [id,key] of Object.entries(QUOTA_CONTROLS)){
    const input=$('#'+id);input.disabled=!state.settingsLoaded;
    if(input.type==='checkbox'){
      const pending=state.pendingToggles.get(toggleKey(['settings'],'quota_config.'+key));
      syncSwitch(input,pending?.value??Boolean(config[key]),Boolean(pending));
      input.disabled=input.disabled||Boolean(pending);
    }
    else input.value=config[key]??'';
    input.closest('.stepper')?.querySelectorAll('button').forEach(button=>button.disabled=input.disabled);
  }
  renderQuotaTags('unlimited_whitelist_ids','whitelist-tags','good');
  renderQuotaTags('blacklist_ids','blacklist-tags','danger');
  renderQuotas();
}
function editTags(field,value,remove=false){
  const userId=value.trim();
  const config=state.config.quota_config;
  if(!userId||!config)return;
  const tags=config[field]||[];
  const other=field==='blacklist_ids'?'unlimited_whitelist_ids':'blacklist_ids';
  if(!remove&&(config[other]||[]).includes(userId)){notify('同一用户不能同时位于黑白名单。',true);return}
  editSetting('quota_config.'+field,remove?tags.filter(id=>id!==userId):[...new Set([...tags,userId])]);
  renderQuotaPolicy();
  $(`input[data-quota-tag="${field}"]`)?.focus();
}
function quotaFlags(item){
  const config=state.config.quota_config;
  return config?{blocked:lineList(config.blacklist_ids).includes(item.user_id),unlimited:lineList(config.unlimited_whitelist_ids).includes(item.user_id)}:{blocked:item.blocked,unlimited:item.unlimited};
}
function renderQuotas(){
  const q=$('#quota-search').value.trim().toLowerCase();
  const rows=sortedQuotaEntries().filter(({item})=>String(item.user_id).toLowerCase().includes(q));
  for(const button of document.querySelectorAll('[data-qsort]')){
    const key=button.dataset.qsort, active=key===state.quotaSort.key;
    button.closest('th').setAttribute('aria-sort',active?(state.quotaSort.direction==='asc'?'ascending':'descending'):'none');
    button.textContent=`${key==='user_id'?'用户 ID':'当前额度'} ${active?(state.quotaSort.direction==='asc'?'↑':'↓'):'↕'}`;
  }
  $('#quota-list').innerHTML=rows.map(({item,index})=>{
    const {blocked,unlimited}=quotaFlags(item);
    return `<tr data-quota-index="${index}"><td><code>${esc(item.user_id)}</code></td><td>${blocked?'<span class="pill danger">黑名单</span>':unlimited?'<span class="pill good">无限白名单</span>':'<span class="pill">普通用户</span>'}</td>
      <td><div class="stepper"><button type="button" data-qstep="-1">−</button><input type="number" min="0" data-quota-field="quota" data-qval="${esc(item.user_id)}" aria-label="${esc(item.user_id)} 的额度" value="${Number(item.quota)||0}"><button type="button" data-qstep="1">+</button></div></td>
      <td>${esc(item.last_refresh_date||'—')}</td><td>${esc(item.last_checkin_date||'—')}</td><td><button type="button" class="btn btn-sm btn-danger" data-qdel="${esc(item.user_id)}" ${(blocked||unlimited)?'disabled title="请先从黑白名单移出"':''}>删除</button></td></tr>`;
  }).join('')||'<tr><td colspan="6" class="empty">没有匹配的用户额度记录。</td></tr>';
}
function applyQuotas(items){
  if(!Array.isArray(items))throw new Error('额度列表回执无效。');
  state.quotas=items.filter(item=>typeof item?.user_id==='string');
  state.deletedQuotaIds.clear();state.quotasLoaded=true;
  $('#btn-add-quota-user').disabled=false;
  renderQuotas();setQuotaDirty(false);
}
let quotaLoad;
function loadQuotas(){
  if(quotaLoad)return quotaLoad;
  quotaLoad=(async()=>{
    const status=$('#quota-status');
    try{
      status.textContent='正在读取额度记录…';
      const result=await apiGet('quotas');
      if(!result.success)throw new Error(result.message||'读取额度失败。');
      applyQuotas(result.quotas);status.textContent='';
    }catch(error){status.textContent=error.message||'读取额度失败。';throw error}
    finally{quotaLoad=null}
  })();
  return quotaLoad;
}
async function addQuota(){
  if(!state.quotasLoaded)return;
  const userId=await openModal({title:'新增用户额度记录',desc:'输入 QQ 号或平台用户 ID。',confirmText:'添加',inputPlaceholder:'用户 ID'});
  if(!userId)return;
  if(state.deletedQuotaIds.has(userId)||state.quotas.some(item=>item.user_id===userId)){notify('该用户已经存在或已标记删除。',true);return}
  state.quotas.push({user_id:userId,quota:state.config.quota_config?.daily_quota_target||0,isNew:true});
  $('#quota-search').value='';setQuotaDirty();renderQuotas();
}

function setSidebar(open){
  $('#sidebar').classList.toggle('open',open);
  $('#sidebar-backdrop').classList.toggle('open',open);
  $('#menu-btn').setAttribute('aria-expanded',String(open));
  $('#menu-btn').setAttribute('aria-label',open?'关闭导航菜单':'打开导航菜单');
}
let personasLoaded=false;
function selectView(view){
  if(!Object.hasOwn(VIEW_META,view))return;
  setSidebar(false);
  if(state.view==='tasks'&&view!=='tasks'){stopTaskPolling();openingTask=null}
  state.view=view;
  document.querySelectorAll('.view').forEach(el=>el.classList.toggle('active',el.id===`view-${view}`));
  if(view==='quotas'&&state.settingsLoaded)renderQuotaPolicy();
  document.querySelectorAll('.nav-item[data-view]').forEach(el=>{
    const active=el.dataset.view===view;
    el.classList.toggle('active',active);
    if(active)el.setAttribute('aria-current','page');else el.removeAttribute('aria-current');
  });
  $('#topbar-title').textContent=VIEW_META[view][0];$('#topbar-desc').textContent=VIEW_META[view][1];
  if(view==='playground')renderPlayground();
  updateSaveBar();
  if(!state.bridgeReady)return;
  if((view==='settings'||view==='review')&&!state.settingsLoaded)return loadSettings();
  if(view==='providers'&&!state.providersLoaded)return loadProviders();
  if(view==='quotas'&&(!state.quotasLoaded||!state.settingsLoaded)){
    const needs=[];
    if(!state.quotasLoaded)needs.push(action(loadQuotas)());
    if(!state.settingsLoaded)needs.push(action(loadSettings)());
    return Promise.all(needs);
  }
  if(view==='tasks')return loadTasks();
  if(view==='prompts')return loadPrompts();
  if(view==='finished')return loadFinished();
  if(view==='personas'&&!personasLoaded)return loadPersonas();
}
function setTheme(theme){
  document.documentElement.dataset.theme=theme;
  try{window.localStorage.setItem('imago-studio-theme',theme)}catch{/* iframe storage may be disabled */}
}
function activatePlaygroundPersona(id){
  if(!state.personas.includes(id))return;
  state.pg.mode='persona';state.pg.mainPersona=id;state.pg.companions=state.pg.companions.filter(value=>value!==id);
  invalidatePlayground();selectView('playground');
}
function action(callback){return (...args)=>{
  const fail=error=>notify(error.message||'操作失败，请重试。',true);
  try{return Promise.resolve(callback(...args)).catch(fail)}catch(error){return Promise.resolve(fail(error))}
}}
function on(selector,event,callback){$(selector).addEventListener(event,action(callback))}
function delegate(selector,event,target,callback){on(selector,event,e=>{
  const match=e.target.closest(target);
  if(match)return callback(match,e);
})}
function activateDropzone(zone,input,handler){
  const target=$(zone), field=$(input);
  target.addEventListener('keydown',e=>{if(e.target===target&&['Enter',' '].includes(e.key)){e.preventDefault();field.click()}});
  for(const event of ['dragover','dragenter'])target.addEventListener(event,e=>{e.preventDefault();target.classList.add('dragover')});
  for(const event of ['dragleave','drop'])target.addEventListener(event,e=>{e.preventDefault();target.classList.remove('dragover')});
  on(zone,'drop',e=>handler([...(e.dataTransfer?.files||[])]));
}
function bindControls(){
  delegate('#nav-list','click','[data-view]',button=>selectView(button.dataset.view));
  on('#theme-toggle','click',()=>setTheme(document.documentElement.dataset.theme==='dark'?'light':'dark'));
  on('#menu-btn','click',()=>setSidebar(!$('#sidebar').classList.contains('open')));
  on('#sidebar-backdrop','click',()=>setSidebar(false));
  delegate('#modal-content','click','#task-copy-prompt,[data-task-reference]',taskDetailClick);
  on('#modal-confirm','click',()=>finishModal(true));
  on('#modal-cancel','click',()=>finishModal(false));
  on('#modal-backdrop','click',event=>{if(event.target===$('#modal-backdrop'))finishModal(false)});
  on('#lightbox-close','click',closeLightbox);
  on('#lightbox-backdrop','click',event=>{if(event.target===$('#lightbox-backdrop'))closeLightbox()});
  document.addEventListener('keydown',event=>{
    if(event.key==='Escape'){
      if($('#lightbox-backdrop').classList.contains('open'))closeLightbox();
      else if(modal&&document.querySelector('.cselect.open')?.closest('#modal-box')){/* close the select below, not its dialog */}
      else if(modal)finishModal(false);
      else if($('#sidebar').classList.contains('open')){setSidebar(false);$('#menu-btn').focus()}
      document.querySelectorAll('.cselect.open').forEach(el=>{
        const wasFocused=el.contains(document.activeElement);
        const trigger=closeCustomSelect(el);
        if(wasFocused)trigger.focus();
      });
    }
    if(event.key==='Enter'&&modal?.hasInput&&event.target===$('#modal-input')){event.preventDefault();finishModal(true)}
    if(event.key==='Tab'){
      const dialog=$('#lightbox-backdrop').classList.contains('open')?$('#lightbox-backdrop'):modal?$('#modal-box'):null;
      if(!dialog)return;
      const controls=[...dialog.querySelectorAll('button:not([disabled]),input:not([disabled]),textarea:not([disabled]),summary')].filter(el=>el.getClientRects().length);
      const first=controls[0], last=controls.at(-1);
      if(event.shiftKey&&document.activeElement===first){event.preventDefault();last?.focus()}
      else if(!event.shiftKey&&document.activeElement===last){event.preventDefault();first?.focus()}
    }
  });
  on('#btn-save-all','click',saveAll);
  on('#btn-discard-all','click',discardAll);
  on('#prompts-save','click',savePrompts);
  on('#prompts-retry','click',loadPrompts);
  on('#prompts-discard','click',discardPrompts);
  delegate('#prompts-list','input','textarea',editPrompt);
  delegate('#prompts-list','click','[data-prompt-help],[data-prompt-fill],[data-prompt-reset]',promptAction);
  delegate('#prompt-index','click','[data-prompt-group]',button=>$('#prompt-group-'+button.dataset.promptGroup).focus());

  const pg=state.pg;
  delegate('#pg-scene-strip','click','[data-load-scene]',button=>{
    state.presetId=button.dataset.loadScene;renderPresetLibrary();loadSelectedPreset();
  });
  on('#pg-preset-tag','click',tagSelectedScene);
  on('#pg-scene-release','click',releaseScene);
  on('#pg-preset-apply','click',()=>{
    const preset=selectedPreset();if(!preset?.image)return;
    state.pg.scene=preset;invalidatePlayground();renderPlayground();$('#pg-prompt').focus();
  });
  on('#pg-preset-save','click',()=>openPresetEditor());
  on('#pg-preset-load','click',loadSelectedPreset);
  on('#pg-preset-edit','click',()=>{const item=selectedPreset();if(item)return openPresetEditor(item)});
  on('#pg-preset-delete','click',deleteSelectedPreset);
  on('#pg-preset-retry','click',loadPresets);
  on('#pg-prompt','input',e=>{pg.prompt=e.target.value;invalidatePlayground()});
  delegate('#view-playground','click','.pg-preset',button=>{pg.prompt=button.dataset.text;invalidatePlayground();renderPlayground();$('#pg-prompt').focus()});
  delegate('#pg-mode-seg','click','[data-mode]',button=>{pg.mode=button.dataset.mode;invalidatePlayground();renderPlayground()});
  delegate('#pg-ratio-seg','click','[data-ratio]',button=>{
    pg.ratio=button.dataset.ratio;if(pg.ratio)pg.size='';invalidatePlayground();renderPlayground();
  });
  on('#pg-size','input',e=>{
    pg.size=e.target.value;
    if(pg.size.trim()&&pg.ratio){pg.ratio='';$('#pg-ratio-extra').hidden=true;
      for(const btn of document.querySelectorAll('[data-ratio]'))setActive(btn,!btn.hidden&&btn.dataset.ratio==='');
    }
    invalidatePlayground();
  });
  on('#pg-thinking','change',e=>{pg.thinking=e.target.value;invalidatePlayground()});
  delegate('#pg-main-persona-chips','click','[data-main-p]',button=>activatePlaygroundPersona(button.dataset.mainP));
  delegate('#pg-companion-chips','click','[data-comp-p]',button=>{
    const id=button.dataset.compP;
    const max=playgroundCompanionLimit();
    if(pg.companions.includes(id))pg.companions=pg.companions.filter(value=>value!==id);
    else if(!Number.isInteger(max)||pg.companions.length>=max){notify(Number.isInteger(max)?`最多可选择 ${max} 名客串角色。`:'还未读取客串角色上限。',true);return}
    else pg.companions.push(id);
    invalidatePlayground();renderPlayground();
  });
  delegate('#pg-i2i-thumbs','click','[data-rm-i2i]',button=>{pg.i2iFiles.splice(Number(button.dataset.rmI2i),1);pg.restoreNotice='';invalidatePlayground();renderPlayground()});
  on('#pg-file-input','change',event=>{const files=[...(event.target.files||[])];event.target.value='';return addPlaygroundFiles(files)});
  activateDropzone('#pg-dropzone','#pg-file-input',addPlaygroundFiles);
  on('#pg-use-opt','change',event=>{pg.useOptimizer=event.target.checked;invalidatePlayground()});
  on('#pg-use-baidu','change',event=>{pg.useBaidu=event.target.checked;invalidatePlayground()});
  on('#pg-dry-run','click',()=>runPlayground(false));on('#pg-run-btn','click',()=>runPlayground(true));
  on('#pg-copy-prompt','click',copyPrompt);
  on('#pg-result-zoom','click',()=>{if(pg.result)return openLightbox('试跑结果图',()=>({success:true,data_url:pg.result.image}))});
  on('#pg-result-img','error',()=>{if(pg.result){pg.result=null;pg.error='浏览器无法显示返回的图片，请检查任务历史。';pg.status='图片无法显示';renderPlaygroundOutput()}});

  on('#persona-search','input',renderPersonaOptions);
  delegate('#persona-filter-seg','click','[data-src]',button=>{state.personaSourceFilter=button.dataset.src;renderPersonaOptions()});
  delegate('#persona-cards','click','[data-pid]',async button=>{
    const id=button.dataset.pid;
    if(!state.personas.includes(id))return;
    state.current=id;renderPersonaOptions();await loadPersonaDetail();
  });
  on('#btn-open-create-persona','click',async()=>{
    if(!personasLoaded)return;
    const id=await openModal({title:'新建本地角色',desc:'本地角色可在网页内维护外观摘要和参考图。',confirmText:'创建',inputPlaceholder:'角色名称'});
    if(id)await createLocalPersona({value:id},$('#btn-open-create-persona'));
  });
  on('#delete-persona','click',deleteLocalPersona);
  on('#btn-send-persona-pg','click',()=>{const id=renderedPersonaTarget('送入测试台');if(id)activatePlaygroundPersona(id)});
  on('#persona-summary','input',updateSummaryCount);
  on('#save-summary','click',()=>actOnSummary(false));on('#rebuild','click',()=>actOnSummary(true));
  on('#reference-files','change',e=>{$('#upload').disabled=!state.current||!e.target.files?.length});
  on('#upload','click',()=>uploadReferences());
  activateDropzone('#p-dropzone','#reference-files',files=>{if(files.length)return uploadReferences(files)});
  on('#ref-tag-all','click',()=>autoTagReferences());
  delegate('#gallery','change','[data-reference],[data-ref-pin]',input=>{
    if(input.dataset.refPin!==undefined){
      if(!renderedGalleryTarget('设置核心必传')){input.checked=!input.checked;return}
      return writeReference(state.personaDetail,input.dataset.refPin,{pinned:input.checked});
    }
    if(!renderedGalleryTarget('选择参考图')){input.checked=!input.checked;return}
    const name=input.dataset.reference;
    if(input.checked)state.selectedReferences.add(name);else state.selectedReferences.delete(name);
    input.closest('.ref-card')?.classList.toggle('selected',input.checked);
  });
  delegate('#gallery','click','[data-delete],[data-preview-reference],[data-ref-tag],[data-ref-edit]',button=>{
    if(button.dataset.refEdit!==undefined)return editReference(button.dataset.refEdit);
    if(button.dataset.refTag!==undefined)return autoTagReferences(button.dataset.refTag);
    if(button.dataset.delete!==undefined)return removeReference(button.dataset.delete);
    const personaId=renderedGalleryTarget('查看参考图');if(!personaId)return;
    const filename=button.dataset.previewReference;
    return openLightbox(filename,()=>apiGet('preview',{persona_id:personaId,filename,size:'full'}));
  });

  document.addEventListener('visibilitychange',()=>{
    if(state.view!=='tasks'||!state.bridgeReady)return;
    if(document.hidden){stopTaskPolling();openingTask=null}else loadTasks();
  });
  on('#task-search','input',()=>renderTasks());
  delegate('#task-filter-seg','click','[data-state]',button=>{
    state.taskFilter=button.dataset.state;
    document.querySelectorAll('#task-filter-seg [data-state]').forEach(el=>setActive(el,el===button));renderTasks();
  });
  on('#finished-refresh','click',loadFinished);
  on('#finished-search','input',renderFinished);
  on('#finished-enable','change',event=>toggleSettingsField(event.target,'finished_library_config.enable'));
  on('#finished-cooldown','input',event=>{
    const input=event.target,value=input.value===''?null:Number(input.value);
    input.setAttribute('aria-invalid',String(!validCooldown(value)));editSetting('finished_library_config.cooldown_seconds',value);
  });
  delegate('#finished-list','click','[data-finished-edit],[data-finished-tag],[data-finished-delete]',finishedAction);
  delegate('#finished-list','change','[data-finished-toggle]',finishedAction);
  on('#btn-refresh-tasks','click',()=>{if(state.bridgeReady)return loadTasks()});
  delegate('#task-list','click','[data-task-step]',button=>stepTaskOutput(button.closest('[data-task-id]').dataset.taskId, Number(button.dataset.taskStep)));
  delegate('#task-list','click','[data-task-preview],[data-task-detail],[data-finished-add],[data-remix],[data-remix-image]',button=>{
    const {finishedAdd,remix,remixImage}=button.dataset;
    const id=finishedAdd??remix??remixImage;
    if(id){
      const selected=state.tasks.find(row=>row.task_id===id);
      if(!selected||!canReuseTask(selected))return;
      if(finishedAdd)return addFinished(selected,button);
      return remixTask(selected,Boolean(remixImage));
    }
    const item=state.tasks[Number(button.dataset.taskPreview??button.dataset.taskDetail)];
    if(!item)return;
    if(button.dataset.taskPreview!==undefined)return openLightbox(taskLabel(item),()=>apiGet('task-image',{...taskImageParams(item),size:'full'}));
    return openTaskDetail(item);
  });

  on('#add-provider','click',async()=>{
    const id=await openModal({title:'新建绘图节点',desc:'输入唯一节点 ID，将作为原样标识保存。',confirmText:'新建',inputPlaceholder:'节点 ID'});
    if(id)addProvider(id);
  });
  delegate('#provider-list','click','[data-move],[data-primary],[data-expand],[data-provider-test],[data-probe-use],[data-probe-add],[data-provider-delete],[data-provider-rename]',async button=>{
    const node=button.closest('.provider-node'), index=Number(node?.dataset.index), item=state.providers[index];
    if(!item||state.configSaving||providerWriteBusy())return;
    const d=button.dataset;
    if(d.move!==undefined)return moveProvider(index,Number(d.move));
    if(d.primary!==undefined)return setProviderPrimary(index);
    if(d.expand!==undefined){
      if(state.expanded.has(index))state.expanded.delete(index);else state.expanded.add(index);
      const shown=state.expanded.has(index);node.classList.toggle('expanded',shown);button.setAttribute('aria-expanded',String(shown));button.textContent=shown?'收起':'配置详情';return;
    }
    if(d.providerTest!==undefined)return testProvider(node,item);
    if(d.probeUse!==undefined)return applyProbeModel(node,item,button,'model');
    if(d.probeAdd!==undefined)return applyProbeModel(node,item,button,'available_models');
    if(d.providerDelete!==undefined)return removeProvider(index);
    if(d.providerRename!==undefined){
      const id=await openModal({title:'重命名节点',desc:`修改「${item.id}」的节点 ID，保留已保存的凭据与绑定。`,confirmText:'重命名',inputPlaceholder:'新节点 ID',defaultValue:item.id});
      if(id&&id!==item.id&&state.providers[index]===item)return renameProvider(index,id);
    }
  });
  delegate('#provider-list','input','[data-probe-filter]',target=>{
    const node=target.closest('.provider-node'), item=state.providers[Number(node?.dataset.index)];
    const probe=item&&providerProbes.get(item);
    if(probe?.kind==='success'){probe.filter=target.value;updateProbeRows(node,item)}
  });
  delegate('#provider-list','input','[data-field]',target=>{
    if(target.tagName!=='SELECT'&&target.type!=='checkbox')syncProviderField(target);
  });
  delegate('#provider-list','change','[data-field]',target=>{
    if(target.type==='checkbox'&&NODE_TOGGLE_FIELDS.has(target.dataset.field))return toggleProviderField(target);
    if(target.tagName==='SELECT'||target.type==='checkbox')syncProviderField(target);
  });

  delegate('#settings-sub-seg','click','[data-sub]',button=>{state.settingsSub=button.dataset.sub;renderSettings()});
  delegate('#settings-panel','input','[data-cfg-str],[data-cfg-num],[data-cfg-range],[data-cfg-top]',input=>{
    const d=input.dataset, path=d.cfgStr||d.cfgNum||d.cfgRange||d.cfgTop;
    const numeric=Boolean(d.cfgRange||d.cfgNum);
    if(path==='persona_config.max_companions')input.setAttribute('aria-invalid',String(!input.validity.valid));
    editSetting(path,numeric?input.value===''?null:Number(input.value):input.value);
    if(SECRET_SETTING.has(path)&&input.value){
      const clearPath=path.replace('.', '.clear_');
      editSetting(clearPath,false);const clear=$(`#settings-panel [data-cfg-bool="${clearPath}"]`);if(clear)clear.checked=false;
    }
    if(path==='proxy_url'&&!input.value&&state.settingsBaseline.proxy_url===MASKED_SECRET)editSetting(path,MASKED_SECRET);
    if(path.startsWith('reference_compress_config.'))syncCompression();
  });
  for(const panel of ['#settings-panel','#review-panel'])delegate(panel,'change','[data-cfg-bool]',input=>toggleSettingsField(input,input.dataset.cfgBool));
  delegate('#review-panel','input','[data-cfg-num]',input=>{
    input.setAttribute('aria-invalid',String(!input.validity.valid));
    editSetting(input.dataset.cfgNum,input.value===''?null:Number(input.value));
  });
  delegate('#review-panel','click','[data-review-choice],[data-model-test]',button=>{
    if(button.dataset.modelTest)return testModel(button.dataset.modelTest);
    editSetting('image_review_config.'+button.dataset.reviewChoice,button.dataset.val);
    for(const option of button.parentElement.querySelectorAll('[data-review-choice]'))setActive(option,option===button);
  });
  delegate('#settings-panel','click','[data-clear-proxy],[data-model-test],[data-compression],[data-open-prompts]',button=>{
    if(button.dataset.openPrompts!==undefined)return selectView('prompts');
    if(button.dataset.compression)return applyCompression(button.dataset.compression);
    if(button.dataset.modelTest)return testModel(button.dataset.modelTest);
    editSetting('proxy_url','');const input=$('[data-cfg-top="proxy_url"]');input.value='';input.placeholder='待清空代理（保存后生效）';
  });

  for(const [id,key] of Object.entries(QUOTA_CONTROLS))on('#'+id,id==='q-enable'||id==='q-daily-refresh'||id==='q-checkin'?'change':'input',event=>{
    const input=event.target, path='quota_config.'+key;
    if(input.type==='checkbox')return toggleSettingsField(input,path);
    editSetting(path,input.value===''?null:Number(input.value));
  });
  delegate('#view-quotas','click','[data-stepper] [data-step]',button=>{
    const row=button.closest('[data-stepper]'), input=row.querySelector('input');
    const min=Number(row.dataset.min||0), max=row.dataset.max?Number(row.dataset.max):Number.MAX_SAFE_INTEGER;
    input.value=Math.min(max,Math.max(min,Math.trunc(Number(input.value)||0)+Number(button.dataset.step)));
    editSetting(row.dataset.stepper,Number(input.value));
  });
  delegate('#view-quotas','keydown','input[data-quota-tag]',(input,e)=>{if(e.key==='Enter'){e.preventDefault();editTags(input.dataset.quotaTag,input.value)}});
  delegate('#view-quotas','click','[data-remove-tag]',button=>editTags(button.dataset.quotaTag,button.dataset.removeTag,true));
  delegate('#view-quotas','click','[data-qsort]',button=>{
    const key=button.dataset.qsort;
    state.quotaSort={key,direction:state.quotaSort.key===key&&state.quotaSort.direction==='asc'?'desc':'asc'};renderQuotas();
  });
  on('#quota-search','input',renderQuotas);
  on('#btn-add-quota-user','click',addQuota);
  delegate('#quota-list','input','[data-quota-field]',syncQuotaField);
  delegate('#quota-list','click','[data-qstep],[data-qdel]',button=>{
    const row=button.closest('[data-quota-index]');
    if(button.dataset.qdel!==undefined)return removeQuota(Number(row.dataset.quotaIndex));
    const input=row.querySelector('[data-quota-field]');input.value=Math.max(0,Math.trunc(Number(input.value)||0)+Number(button.dataset.qstep));syncQuotaField(input);
  });
}
async function initialize(){
  bindControls();
  let theme;
  try{theme=window.localStorage.getItem('imago-studio-theme')}catch{/* sandboxed iframe */}
  if(theme==='light'||theme==='dark')setTheme(theme);
  updateSaveBar();renderPlayground();renderQuotaPolicy();renderTasks();renderPersonaOptions();
  try{
    await waitBridge();state.bridgeReady=true;
    const pill=$('#bridge-status-pill');pill.textContent='已连接 AstrBot';pill.className='pill bridge-pill good';
    renderPlaygroundOutput();
  }catch(error){const pill=$('#bridge-status-pill');pill.textContent=error.message;pill.className='pill bridge-pill danger';notify(error.message,true);return}
  renderPresetLibrary();
  if(galleryVisible())loadTasks();
  if(state.view==='prompts')loadPrompts();
  if(state.view==='finished')action(loadFinished)();
  await Promise.allSettled([action(loadProviders)(),action(loadSettings)(),action(loadPersonas)(),action(loadPresets)()]);
}
window.__imagoWebui={state,applySnapshot,applySettings,buildProviderPayload,syncProviderField,toggleProviderField,toggleSettingsField,testProvider,providerProbes,applyProbeModel,loadProviders,loadSettings,loadQuotas,loadPersonas,loadPersonaDetail,loadTasks,renderGallery,renderProviders,renderQuotas,saveSettings,saveProviderConfig,saveQuotas,saveAll,uploadReferences,renderedPersonaTarget,renderedGalleryTarget,playgroundPayload,runPlayground};
window.addEventListener('DOMContentLoaded',action(initialize));
