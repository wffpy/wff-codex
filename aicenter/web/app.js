const $ = id => document.getElementById(id);
const API = '/api/v1';
let currentUser = null;
const SIDEBAR_WIDTH_KEY = 'aicenter.sidebarWidth';
const SIDEBAR_DEFAULT_WIDTH = 278;
const SIDEBAR_MIN_WIDTH = 220;
const PROFILE_DESCRIPTIONS = {
  code: 'Workspace read/write access and shell commands.',
  ops: 'Workspace access and registered remote-host operations.',
  survey: 'Read-only workspace access.',
};
const APPROVAL_DESCRIPTIONS = {
  ask: 'Ask you before actions that need approval.',
  approve: 'Codex auto-review evaluates requests and approves eligible actions.',
  full: 'Skip command approval prompts. File access stays within this chat workspace; network policy still applies.',
};
const PROFILE_DESCRIPTION = 'Code: workspace read/write and shell commands. Ops: registered remote hosts. Survey: read-only workspace.';
const APPROVAL_MODE_DEFAULT = 'approve';
if (localStorage.getItem('aicenter.approvalModeVersion') !== 'auto-review-default-v1') {
  if (localStorage.getItem('aicenter.approvalMode') === 'ask') {
    localStorage.setItem('aicenter.approvalMode', APPROVAL_MODE_DEFAULT);
  }
  localStorage.setItem('aicenter.approvalModeVersion', 'auto-review-default-v1');
}

const state = {
  selected: localStorage.getItem('aicenter.thread') || null,
  draftProject: null,
  thread: null,
  threads: [],
  projects: [],
  automations: [],
  automationSelected: null,
  items: new Map(),
  commands: [],
  requests: [],
  cursor: null,
  epoch: 1,
  lastSeq: 0,
  activeTurnId: null,
  submission: null,
  viewGeneration: 0,
  stopRequested: new Set(),
  ws: null,
  runtime: false,
  search: '',
  openProjects: JSON.parse(localStorage.getItem('aicenter.openProjects') || '{}'),
  projectPins: JSON.parse(localStorage.getItem('aicenter.projectPins') || '{}'),
  chatPins: JSON.parse(localStorage.getItem('aicenter.chatPins') || '{}'),
  chatUnread: JSON.parse(localStorage.getItem('aicenter.chatUnread') || '{}'),
  showArchived: false,
  openProcessGroups: new Set(),
  expandedProjects: {},
  scrollPositions: JSON.parse(localStorage.getItem('aicenter.scrollPositions') || '{}'),
  visited: JSON.parse(sessionStorage.getItem('aicenter.visited') || '[]'),
  visitIndex: Number(sessionStorage.getItem('aicenter.visitIndex') || -1),
};

const MAX_COMPOSER_IMAGES = 4;
const MAX_COMPOSER_IMAGE_BYTES = 6 * 1024 * 1024;
const MAX_COMPOSER_IMAGES_BYTES = 16 * 1024 * 1024;
const MAX_COMPOSER_FILES = 20;
const MAX_COMPOSER_FILE_BYTES = 8 * 1024 * 1024;
const MAX_COMPOSER_FILES_BYTES = 16 * 1024 * 1024;
const IMAGE_MIME_TYPES = new Set(['image/png', 'image/jpeg', 'image/webp']);
let draftImages = [];
let draftFiles = [];
let taskMode = null;
let draftPlanMode = false;

async function ensureAuthenticated() {
  try {
    const response = await fetch(`${API}/auth/me`, {credentials: 'same-origin'});
    if (response.ok) { currentUser = (await response.json()).user; return true; }
  } catch (_) {}
  const dialog = $('login-dialog');
  dialog.showModal();
  return await new Promise(resolve => {
    $('login-form').addEventListener('submit', async event => {
      event.preventDefault();
      $('login-error').hidden = true;
      try {
        const response = await fetch(`${API}/auth/login`, {method:'POST', credentials:'same-origin', headers:{'Content-Type':'application/json'}, body: JSON.stringify({username:$('login-username').value, password:$('login-password').value})});
        if (!response.ok) throw new Error('Invalid credentials');
        currentUser = (await response.json()).user;
        dialog.close(); resolve(true);
      } catch (error) { $('login-error').textContent = error.message; $('login-error').hidden = false; }
    }, {once:true});
  });
}

function readImageData(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(new Error(`Could not read ${file.name || 'image'}.`));
    reader.readAsDataURL(file);
  });
}

async function addImageFiles(files) {
  let totalBytes = draftImages.reduce((sum, image) => sum + image.size, 0);
  const remainingCount = MAX_COMPOSER_IMAGES - draftImages.length;
  const accepted = [];
  for (const file of files) {
    if (accepted.length >= remainingCount) {
      showRuntimeNote(`Attach up to ${MAX_COMPOSER_IMAGES} images.`);
      break;
    }
    if (!IMAGE_MIME_TYPES.has(file.type)) {
      showRuntimeNote('Use PNG, JPEG, or WebP images.');
      continue;
    }
    if (!file.size || file.size > MAX_COMPOSER_IMAGE_BYTES || totalBytes + file.size > MAX_COMPOSER_IMAGES_BYTES) {
      showRuntimeNote('Each image must be 6 MiB or smaller; total attachments must be 16 MiB or smaller.');
      continue;
    }
    try {
      const dataURL = await readImageData(file);
      accepted.push({id: crypto.randomUUID(), name: file.name || 'image', mime_type: file.type, size: file.size, dataURL});
      totalBytes += file.size;
    } catch (error) {
      showRuntimeNote(error.message);
    }
  }
  draftImages.push(...accepted);
  renderImageAttachments();
}

function renderImageAttachments() {
  const strip = $('image-attachments');
  strip.replaceChildren();
  strip.hidden = draftImages.length === 0;
  for (const image of draftImages) {
    const item = document.createElement('div');
    item.className = 'image-attachment';
    const preview = document.createElement('img');
    preview.src = image.dataURL;
    preview.alt = image.name;
    preview.title = image.name;
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.title = 'Remove image';
    remove.setAttribute('aria-label', `Remove ${image.name}`);
    remove.append(icon('x'));
    remove.addEventListener('click', () => {
      draftImages = draftImages.filter(value => value.id !== image.id);
      renderImageAttachments();
    });
    item.append(preview, remove);
    strip.append(item);
  }
}

async function addFiles(files, folderUpload = false) {
  const images = files.filter(file => IMAGE_MIME_TYPES.has(file.type));
  const otherFiles = files.filter(file => !IMAGE_MIME_TYPES.has(file.type));
  if (images.length) await addImageFiles(images);
  let totalBytes = draftFiles.reduce((sum, file) => sum + file.size, 0);
  const remainingCount = MAX_COMPOSER_FILES - draftFiles.length;
  const accepted = [];
  for (const file of otherFiles) {
    if (accepted.length >= remainingCount) {
      showRuntimeNote(`Attach up to ${MAX_COMPOSER_FILES} files.`);
      break;
    }
    if (file.type.startsWith('image/')) {
      showRuntimeNote('Use PNG, JPEG, or WebP images.');
      continue;
    }
    if (!file.size || file.size > MAX_COMPOSER_FILE_BYTES || totalBytes + file.size > MAX_COMPOSER_FILES_BYTES) {
      showRuntimeNote('Each file must be 8 MiB or smaller; total files must be 16 MiB or smaller.');
      continue;
    }
    try {
      const dataURL = await readImageData(file);
      const relativePath = folderUpload && file.webkitRelativePath ? file.webkitRelativePath : file.name;
      accepted.push({id:crypto.randomUUID(),name:file.name || 'file',relative_path:relativePath,mime_type:file.type || 'application/octet-stream',size:file.size,dataURL});
      totalBytes += file.size;
    } catch (error) {
      showRuntimeNote(error.message);
    }
  }
  draftFiles.push(...accepted);
  renderFileAttachments();
}

function renderFileAttachments() {
  const strip = $('file-attachments');
  strip.replaceChildren();
  strip.hidden = draftFiles.length === 0;
  for (const file of draftFiles) {
    const item = document.createElement('div');
    item.className = 'file-attachment';
    item.title = file.relative_path;
    item.append(icon('file-text'));
    const name = document.createElement('span');
    name.textContent = file.name;
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.title = 'Remove file';
    remove.setAttribute('aria-label', `Remove ${file.name}`);
    remove.append(icon('x'));
    remove.addEventListener('click', () => {
      draftFiles = draftFiles.filter(value => value.id !== file.id);
      renderFileAttachments();
    });
    item.append(name, remove);
    strip.append(item);
  }
}

async function api(path, options = {}) {
  const response = await fetch(API + path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

function jsonPost(path, value) {
  return api(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(value)});
}

function icon(name) {
  const element = document.createElement('i');
  element.dataset.lucide = name;
  return element;
}

function refreshIcons() {
  if (window.lucide) window.lucide.createIcons();
}

function saveVisit(target) {
  if (state.visited[state.visitIndex] === target) return;
  state.visited = state.visited.slice(0, state.visitIndex + 1);
  state.visited.push(target);
  state.visitIndex = state.visited.length - 1;
  sessionStorage.setItem('aicenter.visited', JSON.stringify(state.visited));
  sessionStorage.setItem('aicenter.visitIndex', String(state.visitIndex));
  updateNavigation();
}

function updateNavigation() {
  $('back').disabled = state.visitIndex <= 0;
  $('forward').disabled = state.visitIndex >= state.visited.length - 1;
}

function navigate(step) {
  const next = state.visitIndex + step;
  if (next < 0 || next >= state.visited.length) return;
  state.visitIndex = next;
  sessionStorage.setItem('aicenter.visitIndex', String(next));
  const destination = state.visited[next];
  if (destination) openThread(destination, false);
  else openDraft(null, false);
  updateNavigation();
}

function rememberScroll() {
  if (!state.selected) return;
  state.scrollPositions[state.selected] = $('conversation').scrollTop;
  localStorage.setItem('aicenter.scrollPositions', JSON.stringify(state.scrollPositions));
}

function restoreScroll(threadId) {
  requestAnimationFrame(() => {
    $('conversation').scrollTop = state.scrollPositions[threadId] ?? $('conversation').scrollHeight;
    updateScrollToBottom();
  });
}

function updateScrollToBottom() {
  const scroll = $('conversation');
  $('scroll-to-bottom').hidden = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight <= 180;
}

function applySidebarWidth(value) {
  const maximum = Math.max(SIDEBAR_MIN_WIDTH, Math.min(520, innerWidth - 58 - 360));
  const width = Math.max(SIDEBAR_MIN_WIDTH, Math.min(maximum, Math.round(value)));
  document.querySelector('.app-shell').style.setProperty('--sidebar-width', `${width}px`);
  $('sidebar-resizer').setAttribute('aria-valuemax', String(maximum));
  $('sidebar-resizer').setAttribute('aria-valuenow', String(width));
  return width;
}

function bindSidebarResize() {
  const resizer = $('sidebar-resizer');
  const stored = Number(localStorage.getItem(SIDEBAR_WIDTH_KEY));
  let preferredWidth = Number.isFinite(stored) && stored >= SIDEBAR_MIN_WIDTH ? stored : SIDEBAR_DEFAULT_WIDTH;
  let pointerId = null;
  let startX = 0;
  let startWidth = 0;
  applySidebarWidth(preferredWidth);

  function saveWidth(value) {
    preferredWidth = applySidebarWidth(value);
    localStorage.setItem(SIDEBAR_WIDTH_KEY, String(preferredWidth));
  }

  resizer.addEventListener('pointerdown', event => {
    if (event.button !== 0 || matchMedia('(max-width: 860px)').matches) return;
    pointerId = event.pointerId;
    startX = event.clientX;
    startWidth = $('sidebar').getBoundingClientRect().width;
    resizer.setPointerCapture(pointerId);
    document.body.classList.add('resizing-sidebar');
    event.preventDefault();
  });
  resizer.addEventListener('pointermove', event => {
    if (event.pointerId === pointerId) applySidebarWidth(startWidth + event.clientX - startX);
  });
  function finishResize(event) {
    if (event.pointerId !== pointerId) return;
    pointerId = null;
    document.body.classList.remove('resizing-sidebar');
    if (event.type === 'pointercancel') applySidebarWidth(preferredWidth);
    else saveWidth($('sidebar').getBoundingClientRect().width);
    if (resizer.hasPointerCapture(event.pointerId)) resizer.releasePointerCapture(event.pointerId);
  }
  resizer.addEventListener('pointerup', finishResize);
  resizer.addEventListener('pointercancel', finishResize);
  resizer.addEventListener('lostpointercapture', finishResize);
  resizer.addEventListener('dblclick', () => saveWidth(SIDEBAR_DEFAULT_WIDTH));
  resizer.addEventListener('keydown', event => {
    const current = $('sidebar').getBoundingClientRect().width;
    const next = {ArrowLeft: current - 16, ArrowRight: current + 16, Home: SIDEBAR_MIN_WIDTH, End: 520}[event.key];
    if (next === undefined) return;
    event.preventDefault();
    saveWidth(next);
  });
  window.addEventListener('resize', () => {
    if (pointerId === null) applySidebarWidth(preferredWidth);
  });
}

function setSidebarVisible(visible) {
  const shell = document.querySelector('.app-shell');
  if (matchMedia('(max-width: 860px)').matches) shell.classList.toggle('sidebar-open', visible);
  else {
    shell.classList.toggle('sidebar-collapsed', !visible);
    localStorage.setItem('aicenter.sidebarCollapsed.v2', String(!visible));
  }
}

function closeMobileSidebar() {
  if (matchMedia('(max-width: 860px)').matches) setSidebarVisible(false);
}

function sidebarVisible() {
  const shell = document.querySelector('.app-shell');
  return matchMedia('(max-width: 860px)').matches ? shell.classList.contains('sidebar-open') : !shell.classList.contains('sidebar-collapsed');
}

function makeChatButton(thread) {
  const row = document.createElement('div');
  row.className = 'chat-row';
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'chat-link' + (thread.id === state.selected ? ' active' : '') + (thread.status === 'running' ? ' running' : '') + (state.chatUnread[thread.id] ? ' unread' : '') + (thread.archived ? ' archived' : '');
  button.title = thread.title || thread.id;
  button.appendChild(document.createElement('span')).className = 'chat-dot';
  const title = document.createElement('span');
  title.className = 'chat-name';
  title.textContent = thread.title || thread.id;
  button.appendChild(title);
  if (state.chatUnread[thread.id]) {
    const unread = document.createElement('span');
    unread.className = 'unread-dot';
    unread.setAttribute('aria-label', 'Unread');
    button.appendChild(unread);
  }
  button.addEventListener('click', () => thread.archived ? unarchiveThread(thread.id) : openThread(thread.id));
  button.addEventListener('contextmenu', event => openThreadMenu(event, thread));
  const more = document.createElement('button');
  more.type = 'button'; more.className = 'icon-button chat-actions'; more.title = 'Chat actions'; more.setAttribute('aria-label', more.title); more.append(icon('ellipsis'));
  more.addEventListener('click', event => openThreadMenu(event, thread));
  row.append(button, more);
  return row;
}

function renderSidebar() {
  const pinnedList = $('pinned-list');
  const pinnedHeading = $('pinned-heading');
  const projects = $('project-list');
  const standalone = $('standalone-list');
  pinnedList.replaceChildren();
  projects.replaceChildren();
  standalone.replaceChildren();
  const pinned = state.showArchived ? [] : state.threads.filter(thread => !thread.archived && !!state.chatPins[thread.id]);
  pinnedHeading.hidden = pinned.length === 0;
  for (const thread of pinned) pinnedList.append(makeChatButton(thread));
  const orderedProjects = [...state.projects].sort((a,b) => Number(!!state.projectPins[b.id])-Number(!!state.projectPins[a.id]));
  for (const project of orderedProjects) {
    const allChildren = state.threads.filter(thread => thread.project_id === project.id);
    const children = allChildren.filter(thread => !!thread.archived === state.showArchived
      && (state.showArchived || !state.chatPins[thread.id]));
    const expanded = state.openProjects[project.id] !== false;
    const row = document.createElement('div');
    row.className = 'project-row';
    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'project-toggle';
    toggle.title = expanded ? 'Collapse project' : 'Expand project';
    toggle.addEventListener('contextmenu', event => openProjectMenu(event, project));
    toggle.append(icon(expanded ? 'chevron-down' : 'chevron-right'));
    const name = document.createElement('span');
    name.textContent = project.title;
    toggle.append(name);
    toggle.addEventListener('click', () => {
      state.openProjects[project.id] = !expanded;
      localStorage.setItem('aicenter.openProjects', JSON.stringify(state.openProjects));
      renderSidebar();
    });
    const create = document.createElement('button');
    create.type = 'button';
    create.className = 'icon-button';
    create.title = `在 ${project.title} 中新建聊天`;
    create.setAttribute('aria-label', create.title);
    create.append(icon('plus'));
    create.addEventListener('click', () => openDraft(project.id));
    const actions = document.createElement('div'); actions.className = 'project-actions';
    const more = document.createElement('button'); more.type='button'; more.className='icon-button'; more.title='Project actions'; more.setAttribute('aria-label',more.title); more.append(icon('ellipsis'));
    more.addEventListener('click', event => openProjectMenu(event, project));
    actions.append(more, create);
    row.append(toggle, actions);
    projects.append(row);
    if (expanded) {
      const list = document.createElement('div');
      list.className = 'project-chat-list';
      const shown = state.expandedProjects[project.id] ? children : children.slice(0, 6);
      if (!children.length && !allChildren.some(thread => !thread.archived && !!state.chatPins[thread.id] && !state.showArchived)) {
        const empty = document.createElement('div');
        empty.className = 'empty-project';
        empty.textContent = state.showArchived ? 'No archived chats' : 'No chats';
        list.append(empty);
      }
      for (const thread of shown) list.append(makeChatButton(thread));
      if (children.length > 6) {
        const more = document.createElement('button');
        more.className = 'show-more';
        more.textContent = state.expandedProjects[project.id] ? 'Show fewer' : 'Show more';
        more.addEventListener('click', () => {state.expandedProjects[project.id] = !state.expandedProjects[project.id]; renderSidebar();});
        list.append(more);
      }
      projects.append(list);
    }
  }
  const allChats = state.threads.filter(thread => !thread.project_id && !!thread.archived === state.showArchived);
  const chats = allChats.filter(thread => state.showArchived || !state.chatPins[thread.id]);
  for (const thread of chats) standalone.append(makeChatButton(thread));
  if (!chats.length && !allChats.some(thread => !!state.chatPins[thread.id] && !state.showArchived)) {
    const empty = document.createElement('div');
    empty.className = 'empty-project';
    empty.textContent = state.showArchived ? 'No archived chats' : 'No chats';
    standalone.append(empty);
  }
  refreshIcons();
}

function closeSidebarMenu() {
  const menu=$('sidebar-menu');menu.hidden=true;menu.replaceChildren();
}

function showSidebarMenu(event,items,position=null) {
  event?.preventDefault();event?.stopPropagation();
  position=position||{x:event?.clientX||8,y:event?.clientY||8};
  const menu=$('sidebar-menu');menu.replaceChildren();
  for(const item of items) {
    if(item.separator){const line=document.createElement('div');line.className='menu-separator';menu.append(line);continue;}
    const button=document.createElement('button');button.type='button';button.setAttribute('role','menuitem');
    if(item.danger)button.classList.add('danger');
    if(item.icon)button.append(icon(item.icon));
    const label=document.createElement('span');label.textContent=item.label;button.append(label);
    if(item.suffix){const suffix=document.createElement('span');suffix.className='menu-suffix';suffix.textContent=item.suffix;button.append(suffix);}
    button.addEventListener('click',async actionEvent=>{
      actionEvent.stopPropagation();
      if(item.children){showSidebarMenu(null,[{label:'Back',icon:'arrow-left',action:()=>showSidebarMenu(null,items,position)},...item.children],position);return;}
      closeSidebarMenu();
      try{await item.action?.();}catch(error){showRuntimeNote(error.message);}
    });
    menu.append(button);
  }
  menu.hidden=false;
  const x=position?.x??event?.clientX??8,y=position?.y??event?.clientY??8,bounds=menu.getBoundingClientRect();
  menu.style.left=`${Math.max(8,Math.min(x,innerWidth-bounds.width-8))}px`;
  menu.style.top=`${Math.max(8,Math.min(y,innerHeight-bounds.height-8))}px`;
  refreshIcons();
}

async function openDirectoryDialog(project) {
  state.directoryProjectId=project.id;
  const result=await api(`/projects/${encodeURIComponent(project.id)}/dirs`);
  const extra=(result.data||[]).filter(item=>item.label!=='default').map(item=>`${item.label}（${item.mode}）`);
  $('directory-existing').textContent=extra.length?`已有目录：${extra.join('、')}`:'这个项目目前只有默认目录。新目录由服务端创建，不需要填写服务器路径。';
  $('directory-label').value='';
  $('directory-mode').value='rw';
  $('directory-dialog').showModal();
  $('directory-label').focus();
}

const MODEL_TIERS=[['tier-planner','tier_planner','规划'],['tier-coder','tier_coder_bulk','批量编码'],['tier-fast','tier_fast_iot','快速'],['tier-review','tier_reviewer','审查']];

let modelCatalog={providers:[],tiers:{}};

function modelOptionLabel(provider,providers) {
  const duplicates=providers.filter(item=>item.model===provider.model).length>1;
  return duplicates?`${provider.model} · ${provider.base_url}`:provider.model;
}

function fillModelSelect(select,providers,selected) {
  select.replaceChildren();
  for (const provider of providers) {
    const option=document.createElement('option');
    option.value=provider.id;
    option.textContent=modelOptionLabel(provider,providers);
    select.append(option);
  }
  if (selected) select.value=selected;
}

function fillTierSelects(providers,tiers) {
  for (const [elementId,tier] of MODEL_TIERS) fillModelSelect($(elementId),providers,tiers?.[tier]?.primary_provider_id);
}

function routeUsesDifferentModels(tiers) {
  const ids=MODEL_TIERS.map(([,tier])=>tiers?.[tier]?.primary_provider_id).filter(Boolean);
  return new Set(ids).size>1;
}

function applyRouteVisibility(enabled) {
  $('model-route-enabled').checked=enabled;
  $('model-route-shared').hidden=enabled;
  $('model-route-tiers').hidden=!enabled;
  $('model-route-hint').textContent=enabled
    ? '每一档选择一个模型。这里配置的是模型名。'
    : '默认全部使用同一个模型。打开后可以为每一档单独选择。';
}

function syncRouteForm() {
  const shared=modelCatalog.tiers?.tier_planner?.primary_provider_id||modelCatalog.providers[0]?.id||'';
  fillModelSelect($('tier-shared'),modelCatalog.providers,shared);
  fillTierSelects(modelCatalog.providers,modelCatalog.tiers);
  applyRouteVisibility(routeUsesDifferentModels(modelCatalog.tiers));
}

function resetModelForm() {
  $('model-form-title').textContent='添加模型';
  $('model-name').value='';
  $('model-base').value='';
  $('model-id').value='';
  $('model-secret').value='';
  $('model-secret').required=true;
  $('model-secret').placeholder='添加时必填';
  delete $('model-form').dataset.providerId;
}

function renderModelList() {
  const list=$('model-list');
  list.replaceChildren();
  if (!modelCatalog.providers.length) {
    const empty=document.createElement('p');
    empty.textContent='还没有模型。在下面添加一个。';
    list.append(empty);
    return;
  }
  for (const provider of modelCatalog.providers) {
    const row=document.createElement('div');
    row.className='model-row';
    const text=document.createElement('div');
    const title=document.createElement('strong');
    title.textContent=provider.model;
    const meta=document.createElement('div');
    meta.className='model-meta';
    meta.textContent=[provider.display_name!==provider.model?provider.display_name:'',provider.base_url].filter(Boolean).join(' · ');
    text.append(title,meta);
    const actions=document.createElement('div');
    actions.className='model-actions';
    const edit=document.createElement('button');
    edit.type='button';
    edit.textContent='编辑';
    edit.addEventListener('click',()=>{
      $('model-form-title').textContent='编辑模型';
      $('model-id').value=provider.model;
      $('model-base').value=provider.base_url;
      $('model-name').value=provider.display_name===provider.model?'':provider.display_name;
      $('model-secret').value='';
      $('model-secret').required=false;
      $('model-secret').placeholder='留空则保持原密钥';
      $('model-form').dataset.providerId=provider.id;
    });
    const remove=document.createElement('button');
    remove.type='button';
    remove.textContent='删除';
    remove.addEventListener('click',async()=>{
      if (!window.confirm(`删除模型 ${provider.model}？正在使用它的层级需要先改到其他模型。`)) return;
      try {
        await api(`/model-providers/${encodeURIComponent(provider.id)}`,{method:'DELETE'});
        if ($('model-form').dataset.providerId===provider.id) resetModelForm();
        await loadModelCatalog();
        showRuntimeNote('模型已删除');
      } catch (error) { showRuntimeNote(error.message); }
    });
    actions.append(edit,remove);
    row.append(text,actions);
    list.append(row);
  }
}

async function loadModelCatalog() {
  modelCatalog=await api('/model-config');
  renderModelList();
  syncRouteForm();
}

const SETTINGS_PAGES = [
  {group:'应用', id:'general', label:'通用', keywords:'profile 审批 新聊天'},
  {group:'应用', id:'model', label:'模型', keywords:'供应商 密钥 规划档 接口 模型'},
  {group:'应用', id:'account', label:'账号', keywords:'登录 退出 用户'},
  {group:'数据', id:'archived', label:'已归档聊天', keywords:'归档 archive'},
];

function renderSettingsMenu(query = '') {
  const menu = $('settings-menu');
  const needle = query.trim().toLowerCase();
  const visible = SETTINGS_PAGES.filter(page => !needle || `${page.label} ${page.keywords}`.toLowerCase().includes(needle));
  menu.replaceChildren();
  let group = '';
  for (const page of visible) {
    if (page.group !== group) {
      group = page.group;
      const heading = document.createElement('div');
      heading.className = 'settings-group';
      heading.textContent = group;
      menu.append(heading);
    }
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'settings-item';
    button.dataset.settingsPage = page.id;
    button.textContent = page.label;
    button.addEventListener('click', () => showSettingsPage(page.id));
    menu.append(button);
  }
  if (!visible.length) {
    const empty = document.createElement('p');
    empty.className = 'settings-hint';
    empty.textContent = '没有匹配的设置';
    menu.append(empty);
  }
  return visible;
}

function showSettingsPage(pageId) {
  const page = SETTINGS_PAGES.some(item => item.id === pageId) ? pageId : 'general';
  for (const section of document.querySelectorAll('.settings-page')) section.hidden = section.id !== `settings-${page}`;
  for (const button of document.querySelectorAll('.settings-item')) button.classList.toggle('active', button.dataset.settingsPage === page);
  if (page === 'general') fillGeneralSettings();
  if (page === 'account') fillAccountSettings();
  if (page === 'archived') renderArchivedSettings();
}

function fillGeneralSettings() {
  $('settings-profile').value = localStorage.getItem('aicenter.profile') || 'code';
  $('settings-approval').value = localStorage.getItem('aicenter.approvalMode') || APPROVAL_MODE_DEFAULT;
  $('settings-profile-hint').textContent = PROFILE_DESCRIPTIONS[$('settings-profile').value];
}

function fillAccountSettings() {
  const user = currentUser;
  $('settings-account-summary').textContent = user ? `${user.display_name || user.username} · ${user.role === 'admin' ? '管理员' : '普通用户'}` : '当前没有登录信息';
}

let archivedSettingsRequest = 0;

async function renderArchivedSettings() {
  const list = $('settings-archived-list');
  const request = ++archivedSettingsRequest;
  list.replaceChildren();
  const pending = document.createElement('p');
  pending.textContent = '正在读取已归档的聊天';
  list.append(pending);
  try {
    const result = await api('/threads?includeArchived=1');
    if (request !== archivedSettingsRequest) return;
    const archived = (result.data || []).filter(thread => thread.archived);
    list.replaceChildren();
    if (!archived.length) {
      const empty = document.createElement('p');
      empty.textContent = '没有已归档的聊天';
      list.append(empty);
      return;
    }
    for (const thread of archived) {
      const row = document.createElement('div');
      row.className = 'settings-archived-row';
      const name = document.createElement('span');
      const project = state.projects.find(item => item.id === thread.project_id);
      name.textContent = project ? `${thread.title || '未命名聊天'} · ${project.title}` : (thread.title || '未命名聊天');
      const restore = document.createElement('button');
      restore.type = 'button';
      restore.textContent = '恢复';
      restore.addEventListener('click', async () => {
        try {
          await jsonPost(`/threads/${encodeURIComponent(thread.id)}/unarchive`, {});
          await loadSidebar();
          renderArchivedSettings();
          showRuntimeNote('已恢复这条聊天');
        } catch (error) { showRuntimeNote(error.message); }
      });
      row.append(name, restore);
      list.append(row);
    }
  } catch (error) {
    if (request !== archivedSettingsRequest) return;
    list.replaceChildren();
    const failed = document.createElement('p');
    failed.textContent = error.message;
    list.append(failed);
  }
}

async function openSettings(page = 'general') {
  resetModelForm();
  await loadModelCatalog();
  $('settings-search').value = '';
  renderSettingsMenu();
  showSettingsPage(page);
  $('model-dialog').showModal();
  refreshIcons();
}

async function saveModelSettings() {
  const providerId=$('model-form').dataset.providerId;
  const secret=$('model-secret').value;
  const model=$('model-id').value.trim();
  const body={display_name:$('model-name').value.trim()||model,base_url:$('model-base').value.trim(),model};
  if (secret) body.secret=secret;
  await jsonPost(providerId?`/model-providers/${encodeURIComponent(providerId)}`:'/model-providers',body);
  resetModelForm();
  await loadModelCatalog();
  showRuntimeNote('模型已保存');
}

async function saveModelTiers() {
  if (!modelCatalog.providers.length) throw new Error('先添加一个模型');
  const enabled=$('model-route-enabled').checked;
  const shared=$('tier-shared').value;
  const tiers={};
  for (const [elementId,tier] of MODEL_TIERS) {
    const selected=enabled?$(elementId).value:shared;
    if (!selected) throw new Error(enabled?'每一档都要选择一个模型':'先选择一个模型');
    tiers[tier]={primary_provider_id:selected};
  }
  await jsonPost('/model-tiers',{tiers});
  await loadModelCatalog();
  showRuntimeNote(enabled?'层级已保存':'已改为全部使用同一个模型');
}

async function confirmDelete(path,message) {
  const preview=await api(path);
  const blocked=preview.blocker||(preview.threads||[]).some(item=>item.blocker);
  const scope=[preview.workspace,...(preview.directories||[]),...((preview.threads||[]).map(item=>item.id))].filter(Boolean);
  if (blocked) {
    const reason={running:'仍在运行',queued:'还在排队',dispatching:'正在派发',unknown:'结果未确认',reconcile:'正在对账',waiting_approval:'有待处理的审批'}[blocked]||blocked;
    showRuntimeNote(`有进行中或未确认的任务（${reason}），不能删除`);
    return false;
  }
  return window.confirm(`${message}\n范围：\n${scope.join('\n')}`);
}

function openRenameDialog(kind,entity) {
  state.renameContext={kind,id:entity.id};
  $('rename-heading').textContent=kind==='project'?'Rename project':'Rename chat';
  $('rename-input').value=entity.title||'';$('rename-dialog').showModal();$('rename-input').focus();$('rename-input').select();
}

function openProjectMenu(event,project) {
  const pinned=!!state.projectPins[project.id];
  showSidebarMenu(event,[
    {label:pinned?'Unpin':'Pin',icon:'pin',action:()=>{state.projectPins[project.id]=!pinned;localStorage.setItem('aicenter.projectPins',JSON.stringify(state.projectPins));renderSidebar();}},
    {label:'Edit',icon:'settings',action:()=>openRenameDialog('project',project)},
    {label:'添加目录',icon:'folder-plus',action:()=>openDirectoryDialog(project)},
    {label:'Archive chats',icon:'archive',action:async()=>{await jsonPost(`/projects/${encodeURIComponent(project.id)}/archive-chats`,{});await loadSidebar();}},
    {separator:true},
    {label:'Remove project',icon:'x',danger:true,action:async()=>{if(!window.confirm(`Remove project “${project.title}”? Its chats will remain as standalone chats.`))return;await api(`/projects/${encodeURIComponent(project.id)}`,{method:'DELETE'});await loadSidebar();}},
    {label:'Delete project and workspace',icon:'trash-2',danger:true,action:async()=>{if(!await confirmDelete(`/projects/${encodeURIComponent(project.id)}/delete-preview`,`Permanently delete project “${project.title}”?`))return;await api(`/projects/${encodeURIComponent(project.id)}?permanent=1`,{method:'DELETE'});if(state.thread?.project_id===project.id)openDraft(null);await loadSidebar();}},
  ]);
}

function openThreadMenu(event,thread) {
  const pinned=!!state.chatPins[thread.id];
  showSidebarMenu(event,[
    {label:'Rename',icon:'pencil',action:()=>openRenameDialog('thread',thread)},
    {label:pinned?'Unpin':'Pin',icon:'pin',action:()=>{state.chatPins[thread.id]=!pinned;localStorage.setItem('aicenter.chatPins',JSON.stringify(state.chatPins));renderSidebar();}},
    {label:state.chatUnread[thread.id]?'Mark as read':'Mark as unread',icon:'eye',action:()=>{state.chatUnread[thread.id]=!state.chatUnread[thread.id];localStorage.setItem('aicenter.chatUnread',JSON.stringify(state.chatUnread));renderSidebar();}},
    ...(thread.project_id?[{label:'脱离项目',icon:'folder',action:async()=>{await api(`/threads/${encodeURIComponent(thread.id)}`,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({project_id:null})});await loadSidebar();}}]:[]),
    {label:'Branch chat',icon:'git-branch',action:async()=>{const result=await jsonPost(`/threads/${encodeURIComponent(thread.id)}/children`,{});await loadSidebar();if(result.thread?.id)openThread(result.thread.id);}},
    {label:'Copy link',icon:'copy',action:()=>navigator.clipboard.writeText(`${location.origin}/?thread=${encodeURIComponent(thread.id)}`)},
    {separator:true},
    {label:thread.archived?'Unarchive':'Archive',icon:'archive',action:async()=>{await jsonPost(`/threads/${encodeURIComponent(thread.id)}/${thread.archived?'unarchive':'archive'}`,{});if(state.selected===thread.id)openDraft(thread.project_id||null);await loadSidebar();}},
    {label:'Permanently delete chat',icon:'trash-2',danger:true,action:async()=>{if(!await confirmDelete(`/threads/${encodeURIComponent(thread.id)}/delete-preview`,`Permanently delete “${thread.title}”?`))return;await api(`/threads/${encodeURIComponent(thread.id)}`,{method:'DELETE'});if(state.selected===thread.id)openDraft(null);await loadSidebar();}},
  ]);
}

function setTitle() {
  $('chat-title').textContent = state.thread?.title || '新聊天';
  $('chat-state').hidden = !state.thread || state.thread.status !== 'running';
  $('chat-state').title = '运行中';
  document.title = `${$('chat-title').textContent} · AICenter`;
  $('profile').value = state.thread?.profile || localStorage.getItem('aicenter.profile') || 'code';
  $('profile').disabled = !!state.thread;
  $('profile').title = PROFILE_DESCRIPTION;
  $('profile').setAttribute('aria-description', PROFILE_DESCRIPTIONS[$('profile').value]);
  $('approval-mode').value = state.thread?.approval_mode || localStorage.getItem('aicenter.approvalMode') || APPROVAL_MODE_DEFAULT;
  $('approval-mode').title = APPROVAL_DESCRIPTIONS[$('approval-mode').value];
  $('approval-mode').setAttribute('aria-description', APPROVAL_DESCRIPTIONS[$('approval-mode').value]);
  $('steer').disabled = !state.runtime || !state.activeTurnId;
  renderComposerModes();
  updateSendButton();
}

function pendingCommand() {
  return [...state.commands].reverse().find(command=>['queued','dispatching'].includes(command.status));
}

function currentSubmission() {
  return state.submission?.generation === state.viewGeneration ? state.submission : null;
}

function hasCurrentWork() {
  return !!(state.activeTurnId || state.thread?.status === 'running' || pendingCommand() || currentSubmission());
}

function updateSendButton() {
  const button=$('send');
  const running=hasCurrentWork();
  const stopping=state.stopRequested.has(state.selected)||!!currentSubmission()?.stopRequested;
  const label=running?(stopping?'Stopping…':'Stop this turn'):'Send';
  button.classList.toggle('is-running',running);
  button.classList.toggle('is-stopping',running&&stopping);
  button.title=label;
  button.setAttribute('aria-label',label);
  button.disabled=!state.runtime || (running&&stopping);
  if(button.dataset.mode !== (running?'stop':'send')) {
    button.dataset.mode=running?'stop':'send';
    button.replaceChildren(running?Object.assign(document.createElement('span'),{className:'stop-square'}):icon('arrow-up'));
    refreshIcons();
  }
}

async function stopCurrentTask() {
  const submission=currentSubmission();
  if(submission){submission.stopRequested=true;updateSendButton();return;}
  const threadId=state.selected;
  if(!threadId||state.stopRequested.has(threadId))return;
  const turnId=state.activeTurnId;
  const command=turnId?state.commands.find(value=>value.native_turn_id===turnId):pendingCommand();
  const payload={};
  if(turnId)payload.expected_turn_id=turnId;
  if(command)payload.command_id=command.id;
  state.stopRequested.add(threadId);
  updateSendButton();
  try {
    const result=await jsonPost(`/threads/${encodeURIComponent(threadId)}/interrupt`,payload);
    if(state.selected!==threadId)return;
    if(result.command)updateCommand(result.command);
    if(result.status==='cancelled') {
      state.stopRequested.delete(threadId);
      renderTimeline();updateSendButton();
    } else if(result.status==='already_finished') {
      state.stopRequested.delete(threadId);
      await openThread(threadId,false);
    } else {
      // Native completion normally arrives over WebSocket. Re-read the state
      // as a fallback when the browser missed the terminal notification.
      setTimeout(()=>refreshStoppedTask(threadId),1000);
    }
  } catch(error) {
    state.stopRequested.delete(threadId);
    if(state.selected===threadId){showRuntimeNote(`停止结果未确认：${error.message}`);updateSendButton();}
  }
}

async function refreshStoppedTask(threadId) {
  if(state.selected!==threadId||!state.stopRequested.has(threadId))return;
  try {
    const detail=await api(`/threads/${encodeURIComponent(threadId)}?includeEvents=0`);
    if(state.selected!==threadId)return;
    const nativeStatus=detail.native?.thread?.status?.type;
    if(nativeStatus==='idle') {
      state.stopRequested.delete(threadId);
      await openThread(threadId,false);
      return;
    }
    state.activeTurnId=detail.activeTurnId||state.activeTurnId;
  } catch(error) {showRuntimeNote(`停止结果未确认：${error.message}`);}
  // Allow another stop attempt if the native turn has not confirmed termination.
  state.stopRequested.delete(threadId);
  updateSendButton();
}

function openDraft(projectId = null, visit = true) {
  setAutomationVisible(false);
  rememberScroll();
  state.viewGeneration++;
  state.selected = null;
  state.thread = null;
  state.draftProject = projectId;
  state.activeTurnId = null;
  state.items.clear();
  state.commands = [];
  draftImages = [];
  draftFiles = [];
  taskMode = null;
  draftPlanMode = false;
  closeAddMenu();
  renderImageAttachments();
  renderFileAttachments();
  renderComposerModes();
  state.lastSeq = 0;
  state.cursor = null;
  localStorage.removeItem('aicenter.thread');
  $('conversation-content').replaceChildren();
  const empty = document.createElement('div');
  empty.className = 'empty-state';
  empty.textContent = '新聊天';
  $('conversation-content').append(empty);
  $('message-input').value = '';
  requestAnimationFrame(updateScrollToBottom);
  setTitle();
  renderSidebar();
  closePopover();
  closeFileViewer();
  if (visit) saveVisit(null);
  closeMobileSidebar();
  $('message-input').focus();
}

async function loadSidebar() {
  try {
    const [projects, threads] = await Promise.all([api('/projects'), api(`/threads${state.showArchived?'?includeArchived=1':''}`)]);
    state.projects = projects.data || [];
    state.threads = threads.data || [];
    if (state.selected) state.thread = state.threads.find(thread => thread.id === state.selected) || state.thread;
    renderComposerModes();
    setTitle();
    renderSidebar();
  } catch (error) {
    showRuntimeNote(error.message);
  }
}

async function renameEntity() {
  const context=state.renameContext;
  const title=$('rename-input').value.trim();
  if(!context||!title)return;
  const path=context.kind==='project'?`/projects/${encodeURIComponent(context.id)}`:`/threads/${encodeURIComponent(context.id)}`;
  await api(path,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({title})});
  $('rename-dialog').close();state.renameContext=null;await loadSidebar();
  if(context.kind==='thread'&&state.selected===context.id)openThread(context.id,false);
}

function historyItem(entry) {
  const item = entry.item || entry;
  const started = entry.startedAtMs || item.startedAtMs || entry.completedAtMs || item.completedAtMs || 0;
  return {...item, turnId: entry.turnId || item.turnId, _time: started};
}

function updateCommand(command) {
  const index = state.commands.findIndex(value => value.id === command.id);
  if (index < 0) {state.commands.push(command); return;}
  const previous = state.commands[index];
  if (previous.updated_at && command.updated_at && previous.updated_at > command.updated_at) return;
  if (['failed','unknown','abandoned','submitted','cancelled'].includes(previous.status) && ['queued','dispatching'].includes(command.status)) return;
  const updated = {...previous, ...command};
  if (command.input_images) delete updated.preview_images;
  if (command.input_files) delete updated.preview_files;
  state.commands[index] = updated;
}

function ingestEvent(event) {
  const message = event.payload || {};
  const params = message.params || {};
  const method = message.method || event.kind;
  if (event.kind === 'command/submitted' && message.command) updateCommand(message.command);
  if (event.kind === 'command/status') updateCommand(message.command || {id:message.commandId,status:message.status,error:message.error});
  if (event.kind === 'command/stopFailed') {
    state.stopRequested.delete(state.selected);
    showRuntimeNote(`停止结果未确认：${message.error}`);
  }
  if (method === 'turn/started') state.activeTurnId = params.turn?.id || null;
  if (['turn/completed','turn/failed','turn/aborted','turn/interrupted'].includes(method)) {
    const turn = params.turn;
    if (state.activeTurnId === turn?.id) {
      state.activeTurnId = null;
      state.stopRequested.delete(state.selected);
      if(state.thread)state.thread.status='idle';
    }
    if(turn?.status==='interrupted'||method==='turn/interrupted'||method==='turn/aborted') {
      const id='interrupted-'+(turn?.id||params.turnId||Date.now());
      state.items.set(id,{id,type:'turnInterrupted',text:'本轮任务已停止',_time:((turn?.completedAt||Date.now()/1000))*1000});
    }
    if (method==='turn/failed'||turn?.status === 'failed') {
      const error = turn?.error?.message || '模型调用失败';
      const id='error-'+(turn?.id||params.turnId||Date.now());
      state.items.set(id, {id, type:'turnError', text:error, _time:((turn?.completedAt || Date.now()/1000))*1000});
    }
    loadSidebar();
  }
  if (method === 'item/started' || method === 'item/completed') {
    const item = params.item;
    if (item?.id) state.items.set(item.id, historyItem({...item, turnId:params.turnId}));
  }
  if (method === 'item/agentMessage/delta') {
    const id = params.itemId;
    const existing = state.items.get(id);
    if (!existing || existing.completedAtMs) return;
    state.items.set(id, {...existing, text:(existing.text || '') + (params.delta || '')});
  }
  if (method === 'thread/status/changed') {
    if (state.thread) state.thread.status = params.status?.type === 'active' ? 'running' : 'idle';
    setTitle();
  }
  if (method === 'serverRequest/resolved') loadRequests();
  setTitle();
}

async function openThread(threadId, visit = true) {
  setAutomationVisible(false);
  state.viewGeneration++;
  if (state.selected !== threadId) rememberScroll();
  if (state.selected !== threadId) closeFileViewer();
  state.selected = threadId;
  state.thread = state.threads.find(thread => thread.id === threadId) || null;
  renderComposerModes();
  localStorage.setItem('aicenter.thread', threadId);
  state.items.clear();
  state.commands = [];
  state.cursor = null;
  state.activeTurnId = null;
  $('conversation-content').replaceChildren();
  const loading = document.createElement('div');
  loading.className = 'empty-state';
  loading.textContent = '加载中';
  $('conversation-content').append(loading);
  closePopover();
  if (visit) saveVisit(threadId);
  closeMobileSidebar();
  try {
    const detail = await api(`/threads/${encodeURIComponent(threadId)}?includeEvents=0`);
    if (state.selected !== threadId) return;
    state.thread = detail.thread;
    state.draftProject = detail.thread.project_id;
    state.commands = detail.commands || [];
    state.lastSeq = detail.eventHead || 0;
    state.epoch = detail.streamEpoch || 1;
    state.activeTurnId = detail.activeTurnId || null;
    if(detail.native?.thread?.status?.type==='idle') {
      state.thread.status='idle';state.stopRequested.delete(threadId);
    }
    if (detail.thread.codex_thread_id) {
      try {
        const history = await api(`/threads/${encodeURIComponent(threadId)}/history?kind=items&limit=100`);
        if (state.selected !== threadId) return;
        for (const entry of history.data || []) {
          const item = historyItem(entry);
          state.items.set(item.id, item);
        }
        state.cursor = history.nextCursor || null;
      } catch (error) {
        showRuntimeNote(error.message);
      }
    }
    setTitle();
    renderSidebar();
    renderTimeline();
    restoreScroll(threadId);
    if (state.ws?.readyState === WebSocket.OPEN) subscribeCurrent();
    await loadRequests();
  } catch (error) {
    $('conversation-content').replaceChildren();
    const message = document.createElement('div');
    message.className = 'runtime-note';
    message.textContent = error.message;
    $('conversation-content').append(message);
  }
}

async function loadOlder() {
  if (!state.cursor || !state.selected) return;
  const threadId = state.selected;
  const cursor = state.cursor;
  const history = await api(`/threads/${encodeURIComponent(threadId)}/history?kind=items&limit=100&cursor=${encodeURIComponent(cursor)}`);
  if (state.selected !== threadId) return;
  for (const entry of history.data || []) {
    const item = historyItem(entry);
    state.items.set(item.id, item);
  }
  state.cursor = history.nextCursor || null;
  renderTimeline();
}

function itemOrder(item) {
  return item._time || item.startedAtMs || item.completedAtMs || 0;
}

function timelineItems() {
  const commandById = new Map(state.commands.map(command => [command.id, command]));
  const items = [...state.items.values()].map(item => {
    if (item.type !== 'userMessage' || !item.clientId) return item;
    const command = commandById.get(item.clientId);
    if (!command || (!command.input_images?.length && !command.input_files?.length)) return item;
    const hasImage = (item.content || []).some(part =>
      ['image','inputimage','input_image','localimage'].includes(String(part?.type || '').toLowerCase())
      || part?.image_url || part?.imageUrl || part?.url || part?.src || part?.path
    );
    const content = [...(item.content || [])];
    if (!hasImage) content.push(...(command.input_images || []).map(image => ({type:'localImage',path:image.path,alt:image.name})));
    const attachments = command.preview_files || (command.input_files || []).map(file => ({name:file.name,path:file.path}));
    return {...item, content, attachments};
  });
  const nativeClientIds = new Set(items.filter(item => item.type === 'userMessage').map(item => item.clientId));
  for (const command of state.commands) {
    if (!nativeClientIds.has(command.id)) {
      const content = command.text ? [{type:'text',text:command.text}] : [];
      const images = command.preview_images || (command.input_images || []).map(image => ({
        name: image.name,
        url: workspaceAssetURL(image.path),
      }));
      const attachments = command.preview_files || (command.input_files || []).map(file => ({name:file.name,path:file.path}));
      for (const image of images) {
        if (image.preview || image.url) content.push({type:'image',url:image.preview || image.url,alt:image.name || 'Attached image'});
      }
      items.push({id:`command-${command.id}`,type:'userMessage',content,attachments,command,_time:command.created_at*1000});
    }
  }
  return items.sort((a,b) => itemOrder(a)-itemOrder(b) || String(a.id).localeCompare(String(b.id)));
}

function textInput(item) {
  return (item.content || []).filter(content => content.type === 'text').map(content => content.text).join('\n');
}

function makeButton(label, onClick, primary = false) {
  const button = document.createElement('button');
  button.type = 'button';
  button.textContent = label;
  if (primary) button.className = 'primary';
  button.addEventListener('click', onClick);
  return button;
}

const TASK_MODE_LABELS = {
  documents: 'Documents',
  pdf: 'PDF',
  spreadsheets: 'Spreadsheets',
};

async function togglePlanMode() {
  const current=state.thread?!!state.thread.plan_mode:draftPlanMode;
  const enabled=!current;
  if(!state.selected){draftPlanMode=enabled;closeAddMenu();renderComposerModes();return;}
  try {
    const thread=await api(`/threads/${encodeURIComponent(state.selected)}`,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({plan_mode:enabled})});
    if(state.thread?.id===thread.id)state.thread.plan_mode=!!thread.plan_mode;
    const summary=state.threads.find(item=>item.id===thread.id);if(summary)summary.plan_mode=!!thread.plan_mode;
    await loadSidebar();
    closeAddMenu();renderComposerModes();
  } catch(error){showRuntimeNote(error.message);}
}

function renderComposerModes() {
  const planMode = state.thread ? !!state.thread.plan_mode : draftPlanMode;
  $('plan-mode-action').setAttribute('aria-pressed', String(planMode));
  $('plan-mode-detail').textContent = planMode ? 'Turn plan mode off' : 'Turn plan mode on';
  $('plan-mode-chip').hidden = !planMode;
  $('message-input').placeholder = planMode ? 'Describe your task to generate a plan...' : 'Work with Codex';
  if (planMode) refreshIcons();
  $('goal-action').disabled = !state.selected;
  $('record-skill-action').disabled = !state.selected;
  const badge = $('task-mode-badge');
  badge.hidden = !taskMode;
  badge.querySelector('span').textContent = taskMode ? `${TASK_MODE_LABELS[taskMode]} task` : '';
}

function closeAddMenu() {
  $('add-menu').hidden = true;
  $('add-menu-button').setAttribute('aria-expanded', 'false');
}

async function openGoalDialog() {
  closeAddMenu();
  if (!state.selected) {
    showRuntimeNote('Start a chat before setting a goal.');
    return;
  }
  try {
    const result = await api(`/threads/${encodeURIComponent(state.selected)}/goal`);
    $('goal-objective').value = result.goal?.objective || '';
    $('goal-clear').hidden = !result.goal;
    $('goal-dialog').showModal();
  } catch (error) { showRuntimeNote(error.message); }
}

function setTaskMode(mode) {
  taskMode = mode;
  closeAddMenu();
  renderComposerModes();
  $('message-input').focus();
}

const SKETCH_COLORS = ['#111111', '#8d8d8d', '#8b5e3c', '#e23d3d', '#f08a24', '#f2c14e', '#3caf4a', '#149a9a', '#2aa7d6', '#2f6fed', '#7a4de0', '#d23b8a', '#e86aa6'];
const sketchState = {items: [], past: [], future: [], tool: 'pen', color: SKETCH_COLORS[0], width: 5, selected: null, draft: null, drawing: false, moved: false, origin: null, before: null};

function openSketch() {
  closeAddMenu();
  sketchState.items = [];
  sketchState.past = [];
  sketchState.future = [];
  sketchState.selected = null;
  sketchState.draft = null;
  sketchState.drawing = false;
  setSketchTool('pen');
  setSketchColor(SKETCH_COLORS[0]);
  $('sketch-size').value = '5';
  sketchState.width = 5;
  $('sketch-text').hidden = true;
  syncSketchHistory();
  $('sketch-dialog').showModal();
  requestAnimationFrame(() => requestAnimationFrame(() => { resizeSketch(); drawSketch(); }));
}

function canvasPoint(canvas, event) {
  const rect = canvas.getBoundingClientRect();
  return [(event.clientX - rect.left) * canvas.width / rect.width, (event.clientY - rect.top) * canvas.height / rect.height];
}

function sketchPoint(event) {
  const rect = $('sketch-canvas').getBoundingClientRect();
  return [event.clientX - rect.left, event.clientY - rect.top];
}

function resizeSketch() {
  const canvas = $('sketch-canvas');
  const rect = canvas.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.max(1, Math.round(rect.width * dpr));
  canvas.height = Math.max(1, Math.round(rect.height * dpr));
  canvas.getContext('2d').setTransform(dpr, 0, 0, dpr, 0, 0);
}

function setSketchTool(tool) {
  sketchState.tool = tool;
  sketchState.selected = null;
  $('sketch-stage').dataset.tool = tool;
  for (const button of document.querySelectorAll('[data-sketch-tool]')) button.setAttribute('aria-pressed', String(button.dataset.sketchTool === tool));
  drawSketch();
}

function setSketchColor(color) {
  sketchState.color = color;
  for (const swatch of document.querySelectorAll('.sketch-swatch')) swatch.classList.toggle('is-selected', swatch.dataset.color === color);
  if (sketchState.selected != null && sketchState.items[sketchState.selected]) {
    rememberSketch();
    sketchState.items[sketchState.selected].color = color;
    drawSketch();
  }
}

function rememberSketch() {
  sketchState.past.push(JSON.stringify(sketchState.items));
  if (sketchState.past.length > 50) sketchState.past.shift();
  sketchState.future = [];
  syncSketchHistory();
}

function syncSketchHistory() {
  $('sketch-undo').disabled = !sketchState.past.length;
  $('sketch-redo').disabled = !sketchState.future.length;
  $('sketch-add').disabled = !sketchState.items.length;
}

function drawSketchItem(context, item) {
  context.lineCap = 'round';
  context.lineJoin = 'round';
  context.strokeStyle = item.color;
  context.fillStyle = item.color;
  context.lineWidth = item.width;
  if (item.type === 'path') {
    const points = item.points;
    if (!points.length) return;
    if (points.length === 1) {
      context.beginPath();
      context.arc(points[0][0], points[0][1], Math.max(1, item.width / 2), 0, Math.PI * 2);
      context.fill();
      return;
    }
    context.beginPath();
    points.forEach(([x, y], index) => index ? context.lineTo(x, y) : context.moveTo(x, y));
    context.stroke();
  } else if (item.type === 'rect') {
    context.strokeRect(item.x, item.y, item.w, item.h);
  } else if (item.type === 'ellipse') {
    context.beginPath();
    context.ellipse(item.x + item.w / 2, item.y + item.h / 2, Math.max(1, Math.abs(item.w / 2)), Math.max(1, Math.abs(item.h / 2)), 0, 0, Math.PI * 2);
    context.stroke();
  } else if (item.type === 'text') {
    context.font = `${Math.max(16, item.width * 3)}px sans-serif`;
    context.fillText(item.text, item.x, item.y);
  }
}

function sketchBounds(item) {
  if (item.type === 'path') {
    const xs = item.points.map(point => point[0]);
    const ys = item.points.map(point => point[1]);
    const pad = item.width;
    return {x: Math.min(...xs) - pad, y: Math.min(...ys) - pad, w: Math.max(...xs) - Math.min(...xs) + pad * 2, h: Math.max(...ys) - Math.min(...ys) + pad * 2};
  }
  if (item.type === 'text') {
    const context = $('sketch-canvas').getContext('2d');
    context.font = `${Math.max(16, item.width * 3)}px sans-serif`;
    return {x: item.x, y: item.y - Math.max(16, item.width * 3), w: Math.max(12, context.measureText(item.text).width), h: Math.max(16, item.width * 3)};
  }
  return {x: Math.min(item.x, item.x + item.w), y: Math.min(item.y, item.y + item.h), w: Math.abs(item.w), h: Math.abs(item.h)};
}

function sketchHit(item, x, y) {
  const box = sketchBounds(item);
  return x >= box.x && x <= box.x + box.w && y >= box.y && y <= box.y + box.h;
}

function moveSketchItem(item, dx, dy) {
  if (item.type === 'path') item.points = item.points.map(([x, y]) => [x + dx, y + dy]);
  else { item.x += dx; item.y += dy; }
}

function drawSketch() {
  const canvas = $('sketch-canvas');
  if (!canvas.width) return;
  const context = canvas.getContext('2d');
  const rect = canvas.getBoundingClientRect();
  context.save();
  context.setTransform(1, 0, 0, 1, 0, 0);
  context.clearRect(0, 0, canvas.width, canvas.height);
  context.restore();
  context.fillStyle = '#ffffff';
  context.fillRect(0, 0, rect.width, rect.height);
  for (const item of sketchState.items) drawSketchItem(context, item);
  if (sketchState.draft) drawSketchItem(context, sketchState.draft);
  if (sketchState.selected != null && sketchState.items[sketchState.selected]) {
    const box = sketchBounds(sketchState.items[sketchState.selected]);
    context.save();
    context.strokeStyle = '#2f6fed';
    context.lineWidth = 1;
    context.setLineDash([4, 3]);
    context.strokeRect(box.x, box.y, box.w, box.h);
    context.restore();
  }
  syncSketchHistory();
}

function finishSketchText() {
  const input = $('sketch-text');
  const text = input.value.trim();
  input.hidden = true;
  input.value = '';
  if (!text || !input.dataset.x) return;
  rememberSketch();
  sketchState.items.push({type: 'text', color: sketchState.color, width: sketchState.width, x: Number(input.dataset.x), y: Number(input.dataset.y), text});
  drawSketch();
}

function installSketch() {
  const canvas = $('sketch-canvas');
  const colors = $('sketch-colors');
  const custom = document.createElement('label');
  custom.className = 'sketch-rainbow';
  custom.title = '自定义颜色';
  custom.innerHTML = '<input id="sketch-custom-color" type="color" value="#111111" aria-label="自定义颜色">';
  colors.append(custom);
  for (const color of SKETCH_COLORS) {
    const swatch = document.createElement('button');
    swatch.type = 'button';
    swatch.className = 'sketch-swatch';
    swatch.dataset.color = color;
    swatch.style.setProperty('--swatch', color);
    swatch.title = color;
    swatch.setAttribute('aria-label', color);
    swatch.addEventListener('click', () => setSketchColor(color));
    colors.append(swatch);
  }
  setSketchColor(SKETCH_COLORS[0]);
  custom.querySelector('input').addEventListener('input', event => setSketchColor(event.target.value));
  for (const button of document.querySelectorAll('[data-sketch-tool]')) button.addEventListener('click', () => setSketchTool(button.dataset.sketchTool));
  $('sketch-close').addEventListener('click', () => $('sketch-dialog').close());
  $('sketch-dialog').addEventListener('cancel', event => {
    if (!$('sketch-text').hidden) { event.preventDefault(); $('sketch-text').hidden = true; }
  });
  $('sketch-undo').addEventListener('click', () => {
    if (!sketchState.past.length) return;
    sketchState.future.push(JSON.stringify(sketchState.items));
    sketchState.items = JSON.parse(sketchState.past.pop());
    sketchState.selected = null;
    drawSketch();
  });
  $('sketch-redo').addEventListener('click', () => {
    if (!sketchState.future.length) return;
    sketchState.past.push(JSON.stringify(sketchState.items));
    sketchState.items = JSON.parse(sketchState.future.pop());
    sketchState.selected = null;
    drawSketch();
  });
  $('sketch-size').addEventListener('input', () => {
    sketchState.width = Number($('sketch-size').value);
    if (sketchState.selected != null && sketchState.items[sketchState.selected] && sketchState.before) {
      const restored = JSON.parse(sketchState.before);
      restored[sketchState.selected].width = sketchState.width;
      sketchState.items = restored;
      drawSketch();
    }
  });
  $('sketch-size').addEventListener('pointerdown', () => { sketchState.before = JSON.stringify(sketchState.items); });
  $('sketch-size').addEventListener('change', () => {
    if (sketchState.selected != null && sketchState.before && sketchState.before !== JSON.stringify(sketchState.items)) {
      sketchState.past.push(sketchState.before);
      sketchState.future = [];
    }
    sketchState.before = null;
    syncSketchHistory();
  });
  $('sketch-text').addEventListener('keydown', event => {
    if (event.key === 'Enter') { event.preventDefault(); finishSketchText(); }
  });
  $('sketch-text').addEventListener('blur', () => { if (!$('sketch-text').hidden) finishSketchText(); });
  canvas.addEventListener('pointerdown', event => {
    if (!$('sketch-text').hidden) finishSketchText();
    const [x, y] = sketchPoint(event);
    try { canvas.setPointerCapture(event.pointerId); } catch { /* 指针已经结束时不打断这一笔 */ }
    sketchState.drawing = true;
    sketchState.moved = false;
    sketchState.origin = [x, y];
    if (sketchState.tool === 'select') {
      sketchState.selected = sketchState.items.findLastIndex(item => sketchHit(item, x, y));
      sketchState.before = sketchState.selected >= 0 ? JSON.stringify(sketchState.items) : null;
      drawSketch();
      return;
    }
    if (sketchState.tool === 'text') {
      const input = $('sketch-text');
      input.hidden = false;
      input.style.left = `${x}px`;
      input.style.top = `${y - Math.max(16, sketchState.width * 3)}px`;
      input.style.color = sketchState.color;
      input.style.fontSize = `${Math.max(16, sketchState.width * 3)}px`;
      input.dataset.x = String(x);
      input.dataset.y = String(y);
      input.value = '';
      input.focus();
      sketchState.drawing = false;
      return;
    }
    if (sketchState.tool === 'pen') sketchState.draft = {type: 'path', color: sketchState.color, width: sketchState.width, points: [[x, y]]};
    else sketchState.draft = {type: sketchState.tool, color: sketchState.color, width: sketchState.width, x, y, w: 0, h: 0};
    drawSketch();
  });
  canvas.addEventListener('pointermove', event => {
    if (!sketchState.drawing) return;
    const [x, y] = sketchPoint(event);
    const [sx, sy] = sketchState.origin;
    if (Math.hypot(x - sx, y - sy) > 2) sketchState.moved = true;
    if (sketchState.tool === 'select' && sketchState.selected >= 0 && sketchState.before) {
      sketchState.items = JSON.parse(sketchState.before);
      moveSketchItem(sketchState.items[sketchState.selected], x - sx, y - sy);
    } else if (sketchState.draft?.type === 'path') sketchState.draft.points.push([x, y]);
    else if (sketchState.draft) { sketchState.draft.w = x - sx; sketchState.draft.h = y - sy; }
    drawSketch();
  });
  const finishStroke = () => {
    if (!sketchState.drawing) return;
    sketchState.drawing = false;
    if (sketchState.tool === 'select') {
      if (sketchState.moved && sketchState.before) {
        sketchState.past.push(sketchState.before);
        sketchState.future = [];
      }
      sketchState.before = null;
      drawSketch();
      return;
    }
    if (!sketchState.draft) return;
    if (sketchState.draft.type !== 'path' && !sketchState.moved) { sketchState.draft = null; drawSketch(); return; }
    rememberSketch();
    sketchState.items.push(sketchState.draft);
    sketchState.draft = null;
    drawSketch();
  };
  canvas.addEventListener('pointerup', finishStroke);
  canvas.addEventListener('pointercancel', finishStroke);
  $('sketch-add').addEventListener('click', () => {
    if (!sketchState.items.length) return;
    canvas.toBlob(blob => {
      if (!blob) return;
      $('sketch-dialog').close();
      addImageFiles([new File([blob], 'sketch.png', {type: 'image/png'})]);
    }, 'image/png');
  });
}

function makeUnknownActions(command) {
  const actions = document.createElement('div');
  actions.className = 'unknown-actions';
  actions.append(makeButton('只读对账', () => disposition(command.id, 'reconcile')));
  actions.append(makeButton('关联新 Command', () => {
    const input = document.createElement('input');
    input.placeholder = '新 Command ID';
    input.setAttribute('aria-label', '新 Command ID');
    actions.append(input, makeButton('关联', () => disposition(command.id, 'link', input.value.trim())));
    input.focus();
  }));
  actions.append(makeButton('放弃', () => disposition(command.id, 'abandon')));
  return actions;
}

function workspaceAssetURL(reference) {
  if (!state.selected || typeof reference !== 'string') return null;
  const source = reference.trim();
  if (!source || source.startsWith('//') || /^[a-z][a-z\d+.-]*:/i.test(source)) return null;
  const workspace = state.thread?.workspace;
  let path = source.split(/[?#]/, 1)[0];
  try { path = decodeURIComponent(path); } catch { return null; }
  path = path.replaceAll('\\', '/');
  const workspaceRoot = workspace?.replace(/\/$/, '');
  if (path.startsWith('/') && workspaceRoot && path.startsWith(`${workspaceRoot}/`)) {
    path = path.slice(workspaceRoot.length + 1);
  }
  const segments = [];
  for (const segment of path.split('/')) {
    if (!segment || segment === '.') continue;
    if (segment === '..') {
      if (!segments.length) return null;
      segments.pop();
    } else {
      segments.push(segment);
    }
  }
  if (!segments.length) return null;
  const encodedPath = segments.map(encodeURIComponent).join('/');
  return `/api/v1/threads/${encodeURIComponent(state.selected)}/assets/${encodedPath}`;
}

function workspaceFilePath(reference) {
  const url = workspaceAssetURL(reference);
  if (!url) return '';
  const relative = url.slice(url.indexOf('/assets/') + '/assets/'.length).split('/').map(segment => decodeURIComponent(segment)).join('/');
  const root = String(state.thread?.workspace || '').replace(/\/$/, '');
  return root ? `${root}/${relative}` : relative;
}

function showFileMenu(event, reference) {
  const path = workspaceFilePath(reference);
  if (!path) return;
  showSidebarMenu(event, [
    {label:'Open file', icon:'file-text', action:() => openWorkspaceFile(reference)},
    {separator:true},
    {label:'Copy path', icon:'copy', action:() => copyText(path, '已复制文件地址')},
    {label:'Copy file contents', icon:'clipboard', action:() => copyWorkspaceFileContents(reference)},
    {label:'Save as...', icon:'download', action:() => downloadWorkspaceFile(reference, path)},
  ]);
}

async function copyText(value, note) {
  try {
    await navigator.clipboard.writeText(value);
    showRuntimeNote(note);
  } catch {
    showRuntimeNote(value);
  }
}

async function copyWorkspaceFileContents(reference) {
  const url = workspaceAssetURL(reference);
  const response = await fetch(url, {credentials:'same-origin'});
  if (!response.ok) throw new Error('无法读取文件');
  const bytes = new Uint8Array(await response.arrayBuffer());
  const extension = (workspaceFilePath(reference).split('.').pop() || '').toLowerCase();
  const type = response.headers.get('Content-Type') || '';
  if (bytes.subarray(0, 8000).includes(0) && !type.startsWith('text/') && !TEXT_EXT.has(extension)) {
    showRuntimeNote('这个文件不能作为文本复制');
    return;
  }
  await copyText(new TextDecoder().decode(bytes), '已复制文件内容');
}

function downloadWorkspaceFile(reference, path) {
  const link = document.createElement('a');
  link.href = workspaceAssetURL(reference);
  link.download = path.split('/').pop() || 'file';
  document.body.append(link);
  link.click();
  link.remove();
}

const WORKSPACE_FILE = /^(?:\.\/)?(?:[^\n/]+\/)*[^\n/]+\.[A-Za-z][A-Za-z0-9]{0,9}$/u;
const FILE_TOKEN = /(?:[\w\u00a1-\uffff.@+-]+\/)*[\w\u00a1-\uffff.@+-]+\.[A-Za-z][A-Za-z0-9]{0,9}/gu;
const IMAGE_EXT = new Set(['png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'bmp', 'ico', 'avif', 'tif', 'tiff', 'heic', 'heif']);
const OFFICE_EXT = new Set(['doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx']);
const TEXT_EXT = new Set(['txt', 'md', 'markdown', 'json', 'csv', 'css', 'js', 'ts', 'tsx', 'jsx', 'py', 'sh', 'yml', 'yaml', 'xml', 'log', 'toml', 'ini', 'sql', 'html', 'htm']);
let fileViewToken = 0;

function fileOpenButton(reference, label) {
  if (!workspaceAssetURL(reference)) return null;
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'file-link';
  button.textContent = label || String(reference).split('/').filter(Boolean).slice(-2).join('/');
  button.title = `打开 ${reference}`;
  button.addEventListener('click', () => openWorkspaceFile(reference));
  button.addEventListener('contextmenu', event => showFileMenu(event, reference));
  return button;
}

function linkWorkspaceMentions(container) {
  for (const code of [...container.querySelectorAll('code')]) {
    if (code.closest('pre')) continue;
    const text = code.textContent.trim();
    if (text.length > 240 || !WORKSPACE_FILE.test(text)) continue;
    const button = fileOpenButton(text, text);
    if (button) code.replaceWith(button);
  }
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  for (const node of nodes) {
    const parent = node.parentElement;
    if (!parent || parent.closest('pre, code, a, button, script, style')) continue;
    const text = node.textContent || '';
    FILE_TOKEN.lastIndex = 0;
    if (!FILE_TOKEN.test(text)) continue;
    FILE_TOKEN.lastIndex = 0;
    const fragment = document.createDocumentFragment();
    let cursor = 0;
    for (const match of text.matchAll(FILE_TOKEN)) {
      const reference = match[0];
      const index = match.index ?? 0;
      if (!workspaceAssetURL(reference)) continue;
      fragment.append(text.slice(cursor, index));
      fragment.append(fileOpenButton(reference, reference));
      cursor = index + reference.length;
    }
    if (!cursor) continue;
    fragment.append(text.slice(cursor));
    node.parentNode.replaceChild(fragment, node);
  }
}

function closeFileViewer() {
  fileViewToken += 1;
  const viewer = $('file-viewer');
  if (!viewer) return;
  viewer.hidden = true;
  $('file-viewer-body')?.replaceChildren();
}

async function openWorkspaceFile(reference) {
  const url = workspaceAssetURL(reference);
  if (!url) {
    showRuntimeNote('这个文件不在当前聊天的目录里');
    return;
  }
  const token = ++fileViewToken;
  const name = decodeURIComponent(url.split('/').pop() || reference);
  const extension = name.split('.').pop().toLowerCase();
  const viewer = $('file-viewer');
  const body = $('file-viewer-body');
  $('file-viewer-title').textContent = name;
  viewer.dataset.reference = reference;
  viewer.hidden = false;
  body.replaceChildren(document.createTextNode('正在打开…'));
  try {
    if (IMAGE_EXT.has(extension)) {
      if (token !== fileViewToken) return;
      const image = document.createElement('img');
      image.src = url;
      image.alt = name;
      image.addEventListener('error', () => { if (token === fileViewToken) body.textContent = '图片已找到，但浏览器不能显示这种格式'; });
      body.replaceChildren(image);
      return;
    }
    if (['html', 'htm', 'pdf'].includes(extension)) {
      if (token !== fileViewToken) return;
      const frame = document.createElement('iframe');
      frame.className = 'html-preview-frame';
      frame.title = name;
      if (extension !== 'pdf') frame.sandbox = 'allow-scripts';
      frame.src = url;
      body.replaceChildren(frame);
      return;
    }
    const response = await fetch(OFFICE_EXT.has(extension) ? `${url}?view=page` : url, {credentials: 'same-origin'});
    if (token !== fileViewToken) return;
    if (!response.ok) throw new Error(response.status === 404 ? '文件不存在' : response.status === 413 ? '文件太大，无法在页面里打开' : response.status === 415 ? '这个文件已找到，但当前环境不能把它转成页面' : '无法打开这个文件');
    const type = response.headers.get('Content-Type') || '';
    if (type.includes('text/html') || OFFICE_EXT.has(extension)) {
      const article = document.createElement('div');
      article.className = 'assistant-body';
      article.innerHTML = window.DOMPurify ? DOMPurify.sanitize(await response.text()) : '';
      if (token !== fileViewToken) return;
      body.replaceChildren(article.childElementCount ? article : document.createTextNode('文件是空的'));
      return;
    }
    const bytes = new Uint8Array(await response.arrayBuffer());
    if (token !== fileViewToken) return;
    const binary = bytes.subarray(0, 8000).includes(0);
    if (!binary && (TEXT_EXT.has(extension) || type.startsWith('text/') || type.includes('json') || type.includes('xml'))) {
      const text = new TextDecoder().decode(bytes);
      if (['md', 'markdown'].includes(extension)) {
        const article = document.createElement('div');
        article.className = 'assistant-body';
        renderMarkdown(article, text, true);
        body.replaceChildren(article);
      } else {
        const pre = document.createElement('pre');
        pre.textContent = text;
        body.replaceChildren(pre);
      }
      return;
    }
    body.textContent = '文件已找到。这个格式没有可显示的页面内容。';
  } catch (error) {
    if (token === fileViewToken) body.textContent = error.message || '无法打开这个文件';
  }
}

async function disposition(id, action, linkedCommandId) {
  try {
    const payload = {action};
    if (action === 'link') payload.linked_command_id = linkedCommandId;
    const result = await jsonPost(`/commands/${encodeURIComponent(id)}/disposition`, payload);
    const index = state.commands.findIndex(command => command.id === id);
    if (index >= 0) state.commands[index] = result;
    renderTimeline();
  } catch (error) {showRuntimeNote(error.message);}
}

function renderMarkdown(container, text, complete) {
  if (!complete || !window.marked || !window.DOMPurify) {
    container.textContent = text;
    return;
  }
  const markdown = normalizeBareLatexBlocks(text || '');
  container.innerHTML = DOMPurify.sanitize(marked.parse(markdown, {gfm:true,breaks:true}));
  for (const link of container.querySelectorAll('a[href]')) {
    const raw = link.getAttribute('href') || '';
    if (workspaceAssetURL(raw)) {
      const reference = raw;
      link.removeAttribute('href');
      link.addEventListener('click', event => { event.preventDefault(); openWorkspaceFile(reference); });
      link.addEventListener('contextmenu', event => showFileMenu(event, reference));
      continue;
    }
    const url = new URL(link.href, location.href);
    if (!['http:', 'https:'].includes(url.protocol)) link.removeAttribute('href');
    else {link.target='_blank'; link.rel='noopener noreferrer';}
  }
  for (const image of container.querySelectorAll('img[src]')) {
    try {
      const source = image.getAttribute('src').trim();
      const localAsset = workspaceAssetURL(source);
      const url = new URL(localAsset || source, location.href);
      if (!['http:', 'https:', 'data:'].includes(url.protocol) || (url.protocol === 'data:' && !/^data:image\/(png|jpeg|gif|webp);/i.test(url.href))) {
        image.removeAttribute('src');
        continue;
      }
      if (localAsset) image.src = localAsset;
      image.loading = 'lazy';
      image.decoding = 'async';
      image.referrerPolicy = 'no-referrer';
    } catch { image.removeAttribute('src'); }
  }
  for (const pre of [...container.querySelectorAll('pre')]) {
    const code = pre.querySelector('code');
    if (!code) continue;
    const text = code.textContent;
    const language = [...code.classList].find(name => name.startsWith('language-'))?.slice(9) || 'text';
    const block = document.createElement('div');
    block.className = 'code-block';
    const bar = document.createElement('div');
    bar.className = 'code-bar';
    const name = document.createElement('span');
    name.textContent = language;
    const actions = document.createElement('div');
    actions.className = 'code-actions';
    for (const [iconName, title, handler] of [
      ['copy','复制代码', () => navigator.clipboard.writeText(text)],
      ['corner-down-left','放入输入区', () => {$('message-input').value=text; $('message-input').focus();}],
    ]) {
      const button = document.createElement('button');
      button.type='button'; button.className='icon-button'; button.title=title; button.setAttribute('aria-label',title);
      button.append(icon(iconName)); button.addEventListener('click',handler); actions.append(button);
    }
    bar.append(name,actions);
    pre.replaceWith(block);
    block.append(bar,pre);
  }
  if (window.renderMathInElement) {
    window.renderMathInElement(container, {
      delimiters: [
        {left:'$$',right:'$$',display:true},
        {left:'\\[',right:'\\]',display:true},
        {left:'\\(',right:'\\)',display:false},
        {left:'$',right:'$',display:false},
      ],
      throwOnError:false,
      ignoredTags:['script','noscript','style','textarea','pre','code'],
    });
  }
  linkWorkspaceMentions(container);
}

function normalizeBareLatexBlocks(text) {
  const latexCommand = /\\(?:sum|prod|int|frac|sqrt|lim|infty|alpha|beta|gamma|delta|theta|xi|pi|cdot|times|left|right|begin|end|mathbf|mathrm|mathbb|partial|nabla|leq|geq|approx|operatorname|text|displaystyle|overline|underline|quad|qquad|pm|cdots)(?![A-Za-z])/;
  return String(text).replace(/(^|\n)[\t ]*\[[\t ]*\n([\s\S]*?)\n[\t ]*\](?=\n|$)/g, (match, prefix, body) => {
    const formula = body.trim();
    if (!latexCommand.test(formula)) return match;
    return `${prefix}<div class="math-display">$$\n${formula}\n$$</div>`;
  });
}

function appendImage(body, source, alt = '') {
  if (typeof source !== 'string') return;
  let url;
  try { url = new URL(source, location.href); } catch { return; }
  if (!['http:', 'https:', 'data:'].includes(url.protocol) || (url.protocol === 'data:' && !/^data:image\/(png|jpeg|gif|webp);/i.test(url.href))) return;
  const image = document.createElement('img');
  image.src = source;
  image.alt = typeof alt === 'string' ? alt : '';
  image.loading = 'lazy';
  image.decoding = 'async';
  image.referrerPolicy = 'no-referrer';
  body.append(image);
}

function appendResultImages(body, value) {
  if (!value || typeof value !== 'object') return;
  const content = Array.isArray(value) ? value : Array.isArray(value.content) ? value.content : [];
  for (const part of content) {
    if (!['image','inputimage','input_image','localimage'].includes(String(part?.type || '').toLowerCase()) && !part?.image_url && !part?.imageUrl && !part?.url && !part?.src) continue;
    const source = part.image_url || part.imageUrl || part.url || part.src || (part.path ? workspaceAssetURL(part.path) : null) || (part.data && (part.mimeType || part.mime_type) ? `data:${part.mimeType || part.mime_type};base64,${part.data}` : null);
    appendImage(body, source, part.alt || 'Generated image');
  }
}

function appendFileAttachments(body, files) {
  if (!Array.isArray(files) || !files.length) return;
  const row = document.createElement('div');
  row.className = 'message-attachments';
  for (const file of files) {
    const url = file.url || workspaceAssetURL(file.path);
    if (!url) continue;
    const link = document.createElement('a');
    link.className = 'message-file';
    link.href = url;
    link.addEventListener('click', event => {
      event.preventDefault();
      openWorkspaceFile(file.path || file.name || '');
    });
    link.append(icon('file-text'));
    const name = document.createElement('span');
    name.textContent = file.name || 'Attached file';
    link.append(name);
    row.append(link);
  }
  if (row.childElementCount) body.append(row);
}

function makePreviewItem(item) {
  const preview=document.createElement('div');preview.className='preview-item';
  const name=document.createElement('strong');name.textContent='File preview';
  const open=makeButton('Open',()=>openPreview(item.id));open.className='preview-link';
  preview.append(name,open);
  loadPreviewItem(item.id,preview);
  return preview;
}

async function loadPreviewItem(itemId, container) {
  if(!state.selected)return;
  try {
    const data=await api(`/threads/${encodeURIComponent(state.selected)}/preview?itemId=${encodeURIComponent(itemId)}`);
    if(!container.isConnected)return;
    if(data.mediaType?.startsWith('image/')) {
      const image=document.createElement('img');image.src=data.url;image.alt='Generated image';image.loading='lazy';image.decoding='async';container.prepend(image);
    } else if(data.mediaType==='text/html'&&data.kind==='file') {
      const frame=document.createElement('iframe');frame.className='html-preview-frame';frame.title='Generated HTML preview';frame.loading='lazy';frame.sandbox='allow-scripts';frame.src=data.url;container.prepend(frame);
    }
  } catch { /* Keep the explicit open action if inline preview is unavailable. */ }
}

async function unarchiveThread(threadId) {
  try {
    await jsonPost(`/threads/${encodeURIComponent(threadId)}/unarchive`,{});
    state.showArchived=false;
    $('toggle-archived').title='Show archived chats';
    await loadSidebar();
    openThread(threadId);
  } catch(error) {showRuntimeNote(error.message);}
}

function toolCard(title, iconName, status) {
  const details = document.createElement('details');
  details.className='tool-card';
  details.open = status === 'inProgress';
  const summary = document.createElement('summary');
  summary.append(icon(iconName));
  const label = document.createElement('span'); label.textContent=title; summary.append(label);
  const badge = document.createElement('span'); badge.className='tool-status'; badge.textContent=status||''; summary.append(badge);
  const body = document.createElement('div'); body.className='tool-body';
  details.append(summary,body);
  return {details,body};
}

function metaList(entries) {
  const list = document.createElement('dl'); list.className='tool-meta';
  for (const [label,value] of entries) {
    if (value === undefined || value === null || value === '') continue;
    const dt=document.createElement('dt'); dt.textContent=label;
    const dd=document.createElement('dd'); dd.textContent=String(value);
    list.append(dt,dd);
  }
  return list;
}

function outputBlock(text) {
  const pre=document.createElement('pre'); pre.textContent=text || ''; return pre;
}

function previewTarget(item) {
  return item.mcpAppUi?.resourceUri || item.mcpAppResourceUri || item.previewUrl || null;
}

function renderItem(item) {
  const row=document.createElement('div');
  row.className='message-row';
  row.dataset.itemId=item.id;
  if (item.type === 'userMessage') {
    row.classList.add('user');
    const messageText=textInput(item);
    if(messageText){const bubble=document.createElement('div'); bubble.className='user-bubble'; bubble.textContent=messageText; row.append(bubble);}
    appendResultImages(row,item.content);
    appendFileAttachments(row,item.attachments);
    const command=item.command;
    if (command && ['queued','dispatching','unknown','abandoned','failed','cancelled'].includes(command.status)) {
      const meta=document.createElement('div'); meta.className='message-meta'; meta.textContent=command.status==='unknown'?'提交结果未确认':command.status==='abandoned'?'已放弃（不表示原生执行已停止）':command.status==='failed'?`提交失败：${command.error||'未知错误'}`:command.status==='queued'?'已排队':'正在提交';
      row.append(meta);
      if(command.status==='cancelled')meta.textContent='已取消，未开始执行';
      if (command.status==='unknown') row.append(makeUnknownActions(command));
    }
  } else if (item.type === 'agentMessage') {
    row.classList.add('assistant');
    const body=document.createElement('div'); body.className='assistant-body'; renderMarkdown(body,item.text||'',!!item.completedAtMs);
    for (const image of item.images || []) appendImage(body, typeof image === 'string' ? image : image.image_url || image.url, image.alt || 'Image');
    row.append(body);
  } else if (item.type === 'reasoning') {
    const details=document.createElement('details'); details.className='reasoning';
    const summary=document.createElement('summary'); summary.textContent='思考摘要'; details.append(summary);
    details.append(outputBlock([...(item.summary||[]),...(item.content||[])].join('\n'))); row.append(details);
  } else if (item.type === 'commandExecution') {
    const {details,body}=toolCard(item.command||'命令','terminal',item.status);
    body.append(metaList([['cwd',item.cwd],['退出码',item.exitCode],['耗时',item.durationMs === null ? null : `${item.durationMs} ms`]]));
    body.append(outputBlock(item.aggregatedOutput || (item.status==='completed'?'无保存输出':'')));
    if(item.status==='completed'&&/\.(?:html?|png|jpe?g|webp)\b/i.test(item.aggregatedOutput||''))body.append(makePreviewItem(item));
    if (item.outputDeferred) {const note=document.createElement('p'); note.className='message-meta'; note.textContent='输出已截断，完整内容需从原生历史读取'; body.append(note);}
    row.append(details);
  } else if (item.type === 'fileChange') {
    const {details,body}=toolCard('文件变更','file-diff',item.status);
    for(const change of item.changes||[]){
      const list=metaList([['文件',change.path],['动作',change.kind?.type||'更新']]);
      const fileValue=[...list.querySelectorAll('dt')].find(item=>item.textContent==='文件')?.nextElementSibling;
      const button=fileOpenButton(change.path,change.path);
      if(fileValue&&button)fileValue.replaceChildren(button);
      body.append(list);
      body.append(outputBlock(change.diff));
      if(item.status==='completed'&&/\.(?:html?|png|jpe?g|webp)$/i.test(change.path||''))body.append(makePreviewItem(item));
    }
    row.append(details);
  } else if (item.type === 'mcpToolCall') {
    const {details,body}=toolCard(`${item.server} / ${item.tool}`,'blocks',item.status);
    body.append(metaList([['服务器',item.server],['环境',item.environmentId],['工具',item.tool]]));
    body.append(outputBlock(JSON.stringify(item.arguments||{},null,2)));
    if(item.result) {
      body.append(outputBlock(JSON.stringify(item.result,null,2)));
      appendResultImages(body,item.result);
    }
    if(item.error)body.append(outputBlock(JSON.stringify(item.error,null,2)));
    row.append(details);
    if(previewTarget(item)) {
      row.append(makePreviewItem(item));
    }
  } else if (item.type === 'turnInterrupted') {
    row.className+=' message-meta';row.textContent=item.text;
  } else if (item.type === 'turnError') {
    row.className+=' error-text'; row.textContent=item.text;
  } else {
    const details=document.createElement('details'); details.className='reasoning';
    const summary=document.createElement('summary'); summary.textContent=item.type||'其他 item';
    details.append(summary,outputBlock(JSON.stringify(item,null,2))); row.append(details);
  }
  return row;
}

async function openPreview(itemId) {
  if (!state.selected) return;
  try {
    const data=await api(`/threads/${encodeURIComponent(state.selected)}/preview?itemId=${encodeURIComponent(itemId)}`);
    window.open(data.url,'_blank','noopener,noreferrer');
  } catch(error) {showRuntimeNote(error.message);}
}

const VISIBLE_ITEM_TYPES = new Set(['userMessage','agentMessage','turnInterrupted','turnError']);

function isProcessItem(item) {
  return !VISIBLE_ITEM_TYPES.has(item.type);
}

function renderProcessGroup(items) {
  const key = items[0].id || items.map(item => item.type).join('-');
  const details = document.createElement('details');
  details.className = 'process-group';
  const pending = state.requests.some(request => request.status === 'pending' && items.some(item => item.id === request.params?.itemId));
  details.open = pending || state.openProcessGroups.has(key);
  details.addEventListener('toggle', () => {
    if (details.open) state.openProcessGroups.add(key);
    else state.openProcessGroups.delete(key);
  });
  const summary = document.createElement('summary');
  const running = items.some(item => item.status === 'inProgress');
  summary.textContent = running ? `过程 · ${items.length} 步 · 正在执行` : `过程 · ${items.length} 步`;
  const body = document.createElement('div');
  body.className = 'process-body';
  for (const item of items) body.append(renderItem(item));
  details.append(summary, body);
  return details;
}

function renderTimeline() {
  const scroll=$('conversation');
  const nearBottom=scroll.scrollHeight-scroll.scrollTop-scroll.clientHeight<100;
  const oldScroll=scroll.scrollTop;
  const content=$('conversation-content');
  content.replaceChildren();
  if (state.cursor) content.append(makeButton('加载更早消息',()=>loadOlder()));
  const items=timelineItems();
  if (!items.length) {
    const empty=document.createElement('div'); empty.className='empty-state'; empty.textContent='新聊天'; content.append(empty);
  }
  let processBatch = [];
  const flushProcess = () => {
    if (!processBatch.length) return;
    content.append(renderProcessGroup(processBatch));
    processBatch = [];
  };
  for (const item of items) {
    if (isProcessItem(item)) processBatch.push(item);
    else { flushProcess(); content.append(renderItem(item)); }
  }
  flushProcess();
  renderApprovals();
  applySearch();
  refreshIcons();
  requestAnimationFrame(()=>{scroll.scrollTop=nearBottom?scroll.scrollHeight:oldScroll;updateScrollToBottom();});
}

function requestDetails(request) {
  const params=request.params||{};
  return [
    ['主机',params.serverName],['类型',params.kind],['命令',params.command],['目录',params.cwd],
    ['原因',params.reason],['授权目录',params.grantRoot],
    ['权限',params.permissions?JSON.stringify(params.permissions):null],
    ['额外权限',params.additionalPermissions?JSON.stringify(params.additionalPermissions):null],
    ['网络目标',params.networkApprovalContext?.host],
    ['请求',params.message],
  ];
}

function renderApprovals() {
  if (!state.selected) return;
  const content=$('conversation-content');
  for(const request of state.requests.filter(item=>item.thread_id===state.selected)) {
    let target=request.params?.itemId?content.querySelector(`[data-item-id="${CSS.escape(request.params.itemId)}"] .tool-card`):null;
    if (target && request.status === 'pending') {
      const group = target.closest('details.process-group');
      if (group) group.open = true;
    }
    if(!target){target=document.createElement('div');target.className='tool-card';content.append(target);}
    const panel=document.createElement('div');panel.className='approval';panel.dataset.requestId=request.id;
    const heading=document.createElement('p');heading.textContent=`待处理请求 · ${request.method}`;panel.append(heading,metaList(requestDetails(request)));
    const actions=document.createElement('div');actions.className='actions';
    if(request.status==='pending') {
      if(request.method==='item/tool/requestUserInput') {
        const fields={};
        for(const question of request.params?.questions||[]) {
          const label=document.createElement('label');label.textContent=question.question;
          const input=document.createElement('input');input.type=question.isSecret?'password':'text';input.setAttribute('aria-label',question.question);
          panel.append(label,input);fields[question.id]=input;
        }
        actions.append(makeButton('提交回答',()=>answerRequest(request,fields),true));
      } else {
        if(request.canAccept) {
          actions.append(makeButton(request.params?.networkApprovalContext?'允许本次网络访问':'同意本次',()=>decideRequest(request,'accept'),true));
          if(request.params?.networkApprovalContext) {
            const note=document.createElement('p');note.className='message-meta';
            note.textContent=`仅允许本次访问 ${request.params.networkApprovalContext.host}；不会保存为后续请求的规则。`;panel.append(note);
          } else if(request.method==='item/commandExecution/requestApproval'&&request.params?.kind!=='humanCommand') {
            const note=document.createElement('p');note.className='message-meta';
            note.textContent='仅同意本次命令，可能在沙箱外执行；不会保存为后续命令的批准规则。';panel.append(note);
          }
        }
        else {const note=document.createElement('p');note.className='message-meta';note.textContent='当前请求不在网页可授予范围内，请调整服务端配置。';panel.append(note);}
        const rejection=request.rejectionAction === undefined ? 'decline' : request.rejectionAction;
        if(rejection)actions.append(makeButton(rejection==='cancel'?'拒绝并停止本轮':'拒绝',()=>decideRequest(request,rejection)));
      }
    } else {
      const status=document.createElement('p');
      const decision = {accept:'同意',decline:'拒绝',cancel:'拒绝并停止本轮',answer:'回答'}[request.decisionAction] || '决定';
      status.textContent = request.status === 'submitted' ? `${decision}已提交，等待原生确认` :
        request.status === 'resolved' ? `${decision}已由原生确认` :
        request.status === 'expired' ? '请求已过期' : '决定未能送达';
      panel.append(status);
    }
    panel.append(actions);target.append(panel);
  }
}

async function decideRequest(request,action,content) {
  try {
    await jsonPost(`/requests/${encodeURIComponent(request.id)}/response`,{action,content});
    await loadRequests();
    renderTimeline();
  } catch(error) {showRuntimeNote(error.message);}
}

function answerRequest(request,fields) {
  const content={};
  for(const [id,input] of Object.entries(fields))content[id]=[input.value];
  decideRequest(request,'answer',content);
}

async function loadRequests() {
  try {
    const data=await api('/requests');
    state.requests=data.data||[];
    const pending=state.requests.filter(request=>request.status==='pending');
    $('request-count').textContent=String(pending.length);
    $('request-count').hidden=!pending.length;
    if(state.selected)renderTimeline();
  } catch(error) {showRuntimeNote(error.message);}
}

function showRuntimeNote(message) {
  $('runtime-note').textContent=message;
  $('runtime-note').hidden=!message;
  $('automation-health').textContent=$('automation-view').hidden?'':message;
}

async function checkRuntime() {
  try {
    const response=await fetch('/healthz');
    const health=await response.json();
    state.runtime=!!health.runtime;
    showRuntimeNote(state.runtime?'':health.runtimeError||'运行时未连接');
  } catch(error) {state.runtime=false;showRuntimeNote('无法连接 Gateway');}
  setTitle();
}

function subscribeCurrent() {
  if(state.selected&&state.ws?.readyState===WebSocket.OPEN)state.ws.send(JSON.stringify({type:'subscribe',threadId:state.selected,after:state.lastSeq,streamEpoch:state.epoch}));
}

function connectEvents() {
  const ws=new WebSocket(`${location.protocol==='https:'?'wss':'ws'}://${location.host}${API}/events/ws`);
  state.ws=ws;
  ws.onopen=()=>{subscribeCurrent();checkRuntime();};
  ws.onmessage=event=>{
    const message=JSON.parse(event.data);
    if(message.kind==='registry/changed') {loadSidebar();return;}
    if(message.kind==='automation/changed') {if(!$('automation-view').hidden)loadAutomations();return;}
    if(message.kind==='request'||message.kind==='request/changed') {loadRequests();return;}
    if(message.kind==='snapshotRequired') {if(message.threadId===state.selected)openThread(state.selected,false);return;}
    if(message.threadId!==state.selected||message.streamEpoch!==state.epoch||message.eventSeq<=state.lastSeq)return;
    state.lastSeq=message.eventSeq;
    ingestEvent(message);
    renderTimeline();
  };
  ws.onclose=()=>{if(state.ws===ws){setTimeout(connectEvents,1500);checkRuntime();}};
}

function closePopover() {$('header-popover').hidden=true;$('header-popover').replaceChildren();}

function showNotifications() {
  const popover=$('header-popover');
  if(!popover.hidden){closePopover();return;}
  popover.replaceChildren();
  const heading=document.createElement('h2');heading.textContent='待处理请求';popover.append(heading);
  const pending=state.requests.filter(request=>request.status==='pending');
  if(!pending.length){const empty=document.createElement('p');empty.textContent='暂无待处理请求';popover.append(empty);}
  for(const request of pending){const button=makeButton(request.method,()=>{closePopover();if(request.thread_id)openThread(request.thread_id);});popover.append(button);}
  popover.hidden=false;
}

function showMore() {
  const popover=$('header-popover');
  if(!popover.hidden){closePopover();return;}
  popover.replaceChildren();
  const heading=document.createElement('h2');heading.textContent='聊天信息';popover.append(heading);
  const list=metaList([
    ['Thread ID',state.thread?.id],['目录',state.thread?.workspace || (state.draftProject?state.projects.find(project=>project.id===state.draftProject)?.workspace:'首次发送后分配')],
    ['目录归属',state.thread?.project_id||state.draftProject?'项目共用':'独立聊天'],
    ['Profile',state.thread?.profile||$('profile').value],['原生 Thread',state.thread?.codex_thread_id],['Command 队列',state.commands.at(-1)?.status],
  ]);
  popover.append(list);popover.hidden=false;
}

function applySearch() {
  const query=state.search.trim().toLowerCase();
  let matches=0;
  let first=null;
  for(const row of $('conversation-content').querySelectorAll('.message-row')) {
    const hit=!!query&&row.textContent.toLowerCase().includes(query);
    row.classList.toggle('search-hit',hit);
    if(hit){matches++;first ||= row; const group=row.closest('details.process-group'); if(group) group.open=true;}
  }
  $('search-count').textContent=query?`${matches} 条结果`:'';
  if(query&&first)first.scrollIntoView({block:'center'});
}

async function submitCommand(mode='start') {
  if(!state.runtime)return;
  if(currentSubmission())return;
  const text=$('message-input').value.trim();
  if(!text&&!draftImages.length&&!draftFiles.length)return;
  if(mode==='steer'&&!state.activeTurnId)return;
  const payload={id:crypto.randomUUID(),text,profile:$('profile').value,approval_mode:$('approval-mode').value,source:'web',mode,plan_mode:state.thread?!!state.thread.plan_mode:draftPlanMode};
  const submittedImages=draftImages;
  if(submittedImages.length)payload.images=submittedImages.map(({name,mime_type,dataURL})=>({name,mime_type,data:dataURL.split(',',2)[1]}));
  const submittedFiles=draftFiles;
  if(submittedFiles.length)payload.files=submittedFiles.map(({name,relative_path,mime_type,dataURL})=>({name,relative_path,mime_type,data:dataURL.split(',',2)[1]}));
  if(taskMode)payload.task_mode=taskMode;
  if(state.selected)payload.thread_id=state.selected;
  else if(state.draftProject)payload.project_id=state.draftProject;
  if(mode==='steer')payload.expected_turn_id=state.activeTurnId;
  const generation=state.viewGeneration;
  const submission={id:payload.id,generation};
  state.submission=submission;
  $('message-input').value='';
  state.commands.push({id:payload.id,text,preview_images:submittedImages.map(image=>({name:image.name,preview:image.dataURL})),preview_files:submittedFiles.map(file=>({name:file.name,relative_path:file.relative_path})),status:'queued',created_at:Date.now()/1000});
  draftImages=[];
  draftFiles=[];
  taskMode=null;
  renderImageAttachments();
  renderFileAttachments();
  renderComposerModes();
  renderTimeline();
  updateSendButton();
  try {
    const command=await jsonPost('/commands',payload);
    if(generation!==state.viewGeneration){await loadSidebar();return;}
    updateCommand(command);
    if(!state.selected&&command.thread_id){state.selected=command.thread_id;localStorage.setItem('aicenter.thread',state.selected);saveVisit(state.selected);}
    await loadSidebar();
    subscribeCurrent();
    renderTimeline();
  } catch(error) {
    if(generation!==state.viewGeneration)return;
    if(!draftImages.length&&!draftFiles.length){$('message-input').value=text;draftImages=submittedImages;draftFiles=submittedFiles;taskMode=payload.task_mode||null;renderImageAttachments();renderFileAttachments();renderComposerModes();}
    showRuntimeNote(error.message);
    state.commands=state.commands.filter(value=>value.id!==payload.id);
    renderTimeline();
  } finally {
    if(state.submission===submission)state.submission=null;
    if(submission.stopRequested&&generation===state.viewGeneration&&state.selected&&hasCurrentWork()) {
      stopCurrentTask();
    }
    updateSendButton();
  }
}

async function createProject(event) {
  event.preventDefault();
  const title=$('project-name').value.trim();
  if(!title)return;
  try {
    const project=await jsonPost('/projects',{title});
    $('project-dialog').close();
    $('project-name').value='';
    await loadSidebar();
    openDraft(project.id);
  } catch(error) {showRuntimeNote(error.message);}
}

async function loadAutomations() {
  try {
    const result = await api('/automations');
    state.automations = result.data || [];
    const list = $('automation-list');
    list.replaceChildren();
    if (!state.automations.length) {
      const empty = document.createElement('p'); empty.className = 'empty-project'; empty.textContent = '暂无 Automation'; list.append(empty);
    }
    for (const automation of state.automations) {
      const button = document.createElement('button');
      button.type='button';button.className='automation-row' + (automation.id===state.automationSelected?' active':'');
      button.dataset.automationId=automation.id;
      const name=document.createElement('strong');name.textContent=automation.name;
      const meta=document.createElement('small');meta.textContent=automation.trigger_kind==='event'?`${automation.event_source} · ${automation.event_pattern}`:`${automation.cron} · ${automation.timezone}`;
      const status=document.createElement('span');status.className='automation-status';status.textContent=automation.enabled?'启用':'停用';
      button.append(name,meta,status);button.addEventListener('click',()=>selectAutomation(automation.id));list.append(button);
    }
    if(state.automationSelected&&!state.automations.some(value=>value.id===state.automationSelected))state.automationSelected=null;
    if(!state.automationSelected&&state.automations[0])state.automationSelected=state.automations[0].id;
    if(state.automationSelected)await selectAutomation(state.automationSelected);
    else $('automation-detail').replaceChildren();
  } catch(error) {showRuntimeNote(error.message);}
}

async function selectAutomation(id) {
  state.automationSelected=id;
  for(const row of $('automation-list').children)row.classList.toggle('active',row.dataset.automationId===id);
  const detail=$('automation-detail');detail.replaceChildren();
  try {
    const response=await api(`/automations/${encodeURIComponent(id)}`);
    if(state.automationSelected!==id)return;
    const automation=response.automation;
    const heading=document.createElement('h2');heading.textContent=automation.name;detail.append(heading);
    detail.append(metaList([['触发',automation.trigger_kind==='event'?`${automation.event_source} · ${automation.event_pattern}`:`${automation.cron} · ${automation.timezone}`],
      ['动作',automation.action],['Profile',automation.profile],['状态',automation.enabled?'启用':'停用'],
      ['事件过滤',automation.event_filter],['脚本',automation.script_id],['仓库',automation.repository],
      ['凭证引用',automation.credential_ref],['允许操作',(automation.allowed_operations||[]).join(', ')],
      ['完成后操作',automation.output_operation]]));
    const actions=document.createElement('div');actions.className='automation-actions';
    actions.append(makeButton('立即运行',async()=>{try{await jsonPost(`/automations/${id}/run`,{});await loadAutomations();}catch(error){showRuntimeNote(error.message);}}));
    actions.append(makeButton(automation.enabled?'停用':'启用',async()=>{try{await jsonPost(`/automations/${id}/enabled`,{enabled:!automation.enabled});await loadAutomations();}catch(error){showRuntimeNote(error.message);}}));
    actions.append(makeButton('归档',async()=>{try{await jsonPost(`/automations/${id}/archive`,{});state.automationSelected=null;await loadAutomations();}catch(error){showRuntimeNote(error.message);}}));
    detail.append(actions);
    const title=document.createElement('h3');title.textContent='最近运行';detail.append(title);
    const runs=document.createElement('div');runs.className='automation-runs';
    for(const run of response.runs||[]) {
      const row=document.createElement('div');row.className='automation-run';
      const label=document.createElement('strong');label.textContent=`${run.trigger_kind} · ${run.status}`;
      const when=document.createElement('span');when.textContent=new Date(run.planned_at_utc*1000).toLocaleString();row.append(label,when);
      if(run.thread_id&&state.threads.some(thread=>thread.id===run.thread_id))row.append(makeButton('打开聊天',()=>openThread(run.thread_id)));
      if(run.error){const error=document.createElement('p');error.textContent=run.error;row.append(error);}
      runs.append(row);
    }
    if(!runs.children.length){const empty=document.createElement('p');empty.className='empty-project';empty.textContent='暂无运行';runs.append(empty);}
    detail.append(runs);
  } catch(error){showRuntimeNote(error.message);}
}

function setAutomationVisible(visible) {
  $('automation-view').hidden=!visible;
  $('automation-nav').classList.toggle('active',visible);
  for(const selector of ['.chat-header','.search-bar','.conversation-region','.composer-area']) {
    document.querySelector(selector).inert=visible;
  }
}

function showAutomation() {
  setAutomationVisible(true);
  closeMobileSidebar();
  loadAutomations();
}

async function createAutomation(event) {
  event.preventDefault();
  const trigger=$('automation-trigger').value;
  const action=$('automation-action').value;
  const payload={name:$('automation-name').value.trim(),trigger_kind:trigger,action,profile:$('automation-profile').value};
  if($('automation-project').value)payload.project_id=$('automation-project').value;
  if($('automation-repository').value.trim())payload.repository=$('automation-repository').value.trim();
  if($('automation-credential').value.trim())payload.credential_ref=$('automation-credential').value.trim();
  payload.allowed_operations=[...document.querySelectorAll('.automation-operation-list input:checked')].map(input=>input.value);
  if(trigger==='schedule'){payload.cron=$('automation-cron').value.trim();payload.timezone=$('automation-timezone').value.trim();}
  else {payload.event_source=$('automation-source').value.trim();payload.event_pattern=$('automation-pattern').value.trim();payload.event_filter=$('automation-filter').value.trim();}
  if(action==='prompt'){payload.prompt=$('automation-prompt').value.trim();if($('automation-output-operation').value)payload.output_operation=$('automation-output-operation').value;}
  else payload.script_id=$('automation-script').value;
  try {
    const result=await jsonPost('/automations',payload);
    $('automation-dialog').close();state.automationSelected=result.id;await loadAutomations();
  } catch(error){showRuntimeNote(error.message);}
}

function bindUI() {
  bindSidebarResize();
  $('add-menu-button').addEventListener('click',()=>{
    const menu=$('add-menu');
    menu.hidden=!menu.hidden;
    $('add-menu-button').setAttribute('aria-expanded',String(!menu.hidden));
    if(!menu.hidden)renderComposerModes();
  });
  $('choose-files').addEventListener('click',()=>{$('file-input').click();closeAddMenu();});
  $('choose-folder').addEventListener('click',()=>{$('folder-input').click();closeAddMenu();});
  $('image-input').addEventListener('change',event=>{
    addImageFiles([...event.target.files]);
    event.target.value='';
  });
  $('file-input').addEventListener('change',event=>{
    addFiles([...event.target.files]);
    event.target.value='';
  });
  $('folder-input').addEventListener('change',event=>{
    addFiles([...event.target.files],true);
    event.target.value='';
  });
  $('message-input').addEventListener('paste',event=>{
    const files=[...event.clipboardData.items].filter(item=>item.kind==='file').map(item=>item.getAsFile()).filter(Boolean);
    if(!files.length)return;
    event.preventDefault();
    addFiles(files);
  });
  $('composer').addEventListener('dragover',event=>{
    if(![...(event.dataTransfer?.items||[])].some(item=>item.kind==='file'))return;
    event.preventDefault();
    $('composer').classList.add('drag-over');
  });
  $('composer').addEventListener('dragleave',event=>{
    if(!event.relatedTarget||!$('composer').contains(event.relatedTarget))$('composer').classList.remove('drag-over');
  });
  $('composer').addEventListener('drop',event=>{
    const files=[...(event.dataTransfer?.files||[])];
    if(!files.length)return;
    event.preventDefault();
    $('composer').classList.remove('drag-over');
    addFiles(files);
  });
  document.addEventListener('click',event=>{if(!event.target.closest('#add-menu')&&!event.target.closest('#add-menu-button'))closeAddMenu();});
  document.addEventListener('keydown',event=>{if(event.key==='Escape')closeAddMenu();});
  $('goal-action').addEventListener('click',openGoalDialog);
  $('goal-cancel').addEventListener('click',()=>$('goal-dialog').close());
  $('goal-form').addEventListener('submit',async event=>{
    event.preventDefault();
    if(!state.selected)return;
    try { await jsonPost(`/threads/${encodeURIComponent(state.selected)}/goal`,{objective:$('goal-objective').value.trim()}); $('goal-dialog').close(); }
    catch(error){showRuntimeNote(error.message);}
  });
  $('goal-clear').addEventListener('click',async()=>{
    if(!state.selected)return;
    try { await api(`/threads/${encodeURIComponent(state.selected)}/goal`,{method:'DELETE'}); $('goal-objective').value=''; $('goal-dialog').close(); }
    catch(error){showRuntimeNote(error.message);}
  });
  $('plan-mode-action').addEventListener('click', () => togglePlanMode());
  $('plan-mode-chip').addEventListener('click', () => togglePlanMode());
  $('record-skill-action').addEventListener('click',()=>{closeAddMenu();$('skill-dialog').showModal();$('skill-name').focus();});
  $('skill-cancel').addEventListener('click',()=>$('skill-dialog').close());
  $('skill-form').addEventListener('submit',async event=>{
    event.preventDefault();
    if(!state.selected){showRuntimeNote('Start a chat before recording a skill.');return;}
    const payload={name:$('skill-name').value.trim(),description:$('skill-description').value.trim(),instructions:$('skill-instructions').value.trim()};
    try {
      const saved=await jsonPost(`/threads/${encodeURIComponent(state.selected)}/skills`,payload);
      $('skill-dialog').close();
      $('skill-name').value='';$('skill-description').value='';$('skill-instructions').value='';
      showRuntimeNote(`Skill saved: ${saved.path}`);
    } catch(error){showRuntimeNote(error.message);}
  });
  $('sketch-action').addEventListener('click',openSketch);
  installSketch();
  document.querySelectorAll('[data-task-mode]').forEach(button=>button.addEventListener('click',()=>setTaskMode(button.dataset.taskMode)));
  $('clear-task-mode').addEventListener('click',()=>{taskMode=null;renderComposerModes();});
  document.addEventListener('click',event=>{if(!event.target.closest('#sidebar-menu'))closeSidebarMenu();});
  document.addEventListener('keydown',event=>{if(event.key==='Escape')closeSidebarMenu();});
  $('toggle-archived').addEventListener('click',()=>{state.showArchived=!state.showArchived;$('toggle-archived').title=state.showArchived?'Show active chats':'Show archived chats';loadSidebar();});
  $('model-settings').addEventListener('click',()=>openSettings().catch(error=>showRuntimeNote(error.message)));
  $('settings-close').addEventListener('click',()=>$('model-dialog').close());
  $('settings-search').addEventListener('input',()=>{
    const visible=renderSettingsMenu($('settings-search').value);
    const current=[...document.querySelectorAll('.settings-page')].find(section=>!section.hidden)?.id.replace('settings-','');
    if(!visible.some(page=>page.id===current))showSettingsPage(visible[0]?.id||'general');
    else showSettingsPage(current);
  });
  $('settings-profile').addEventListener('change',()=>{
    localStorage.setItem('aicenter.profile',$('settings-profile').value);
    if(!state.thread)$('profile').value=$('settings-profile').value;
    fillGeneralSettings();
    setTitle();
  });
  $('settings-approval').addEventListener('change',()=>{
    localStorage.setItem('aicenter.approvalMode',$('settings-approval').value);
    if(!state.thread)$('approval-mode').value=$('settings-approval').value;
    setTitle();
  });
  $('settings-logout').addEventListener('click',async()=>{
    await fetch(`${API}/auth/logout`,{method:'POST',credentials:'same-origin'});
    location.reload();
  });
  $('model-form').addEventListener('submit',event=>{event.preventDefault();saveModelSettings().catch(error=>showRuntimeNote(error.message));});
  $('model-form-reset').addEventListener('click',resetModelForm);
  $('model-route-enabled').addEventListener('change',()=>{
    if ($('model-route-enabled').checked) {
      const shared=$('tier-shared').value;
      for (const [elementId] of MODEL_TIERS) if (shared) $(elementId).value=shared;
    }
    applyRouteVisibility($('model-route-enabled').checked);
  });
  $('model-tiers-save').addEventListener('click',()=>{saveModelTiers().catch(error=>showRuntimeNote(error.message));});
  $('directory-cancel').addEventListener('click',()=>$('directory-dialog').close());
  $('directory-form').addEventListener('submit',async event=>{
    event.preventDefault();
    const projectId=state.directoryProjectId;
    try{
      await jsonPost(`/projects/${encodeURIComponent(projectId)}/dirs`,{label:$('directory-label').value.trim(),mode:$('directory-mode').value});
      $('directory-dialog').close();
      showRuntimeNote('目录已添加');
    }catch(error){showRuntimeNote(error.message);}
  });
  $('rename-cancel').addEventListener('click',()=>$('rename-dialog').close());
  $('rename-form').addEventListener('submit',async event=>{event.preventDefault();try{await renameEntity();}catch(error){showRuntimeNote(error.message);}});
  $('home').addEventListener('click',()=>{setAutomationVisible(false);setSidebarVisible(true);if(state.threads[0])openThread(state.threads[0].id);});
  $('automation-nav').addEventListener('click',showAutomation);
  $('automation-sidebar').addEventListener('click',showAutomation);
  $('automation-close').addEventListener('click',()=>setAutomationVisible(false));
  $('automation-new').addEventListener('click',()=>{
    const selector=$('automation-project');selector.replaceChildren();
    const independent=document.createElement('option');independent.value='';independent.textContent='独立';selector.append(independent);
    for(const project of state.projects){const option=document.createElement('option');option.value=project.id;option.textContent=project.title;selector.append(option);}
    $('automation-dialog').showModal();$('automation-name').focus();
  });
  $('automation-cancel').addEventListener('click',()=>$('automation-dialog').close());
  $('automation-form').addEventListener('submit',createAutomation);
  $('automation-trigger').addEventListener('change',()=>{$('automation-schedule-fields').hidden=$('automation-trigger').value!=='schedule';$('automation-event-fields').hidden=$('automation-trigger').value!=='event';});
  $('automation-action').addEventListener('change',()=>{$('automation-prompt-fields').hidden=$('automation-action').value!=='prompt';$('automation-script-fields').hidden=$('automation-action').value!=='script';});
  $('toggle-sidebar').addEventListener('click',()=>setSidebarVisible(!sidebarVisible()));
  $('new-chat').addEventListener('click',()=>openDraft(null));
  $('new-project').addEventListener('click',()=>{$('project-dialog').showModal();$('project-name').focus();});
  $('cancel-project').addEventListener('click',()=>$('project-dialog').close());
  $('project-form').addEventListener('submit',createProject);
  $('back').addEventListener('click',()=>navigate(-1));
  $('forward').addEventListener('click',()=>navigate(1));
  $('notifications-button').addEventListener('click',showNotifications);
  $('more-button').addEventListener('click',showMore);
  $('file-viewer-close').addEventListener('click', closeFileViewer);
  $('file-viewer')?.querySelector('header')?.addEventListener('contextmenu', event => {
    const reference = $('file-viewer').dataset.reference;
    if (reference) showFileMenu(event, reference);
  });
  $('search-button').addEventListener('click',()=>{$('search-bar').hidden=false;$('search-input').focus();});
  $('close-search').addEventListener('click',()=>{$('search-bar').hidden=true;$('search-input').value='';state.search='';applySearch();});
  $('search-input').addEventListener('input',event=>{state.search=event.target.value;applySearch();});
  $('profile').addEventListener('change',()=>{localStorage.setItem('aicenter.profile',$('profile').value);setTitle();});
  $('approval-mode').addEventListener('change',async event=>{
    const threadId=state.thread?.id;
    const previous=state.thread?.approval_mode||localStorage.getItem('aicenter.approvalMode')||APPROVAL_MODE_DEFAULT;
    if(event.target.value==='full'&&!window.confirm('Full access skips command approval prompts on future turns. File access stays within this chat workspace, and network policy still applies. Continue?')) {
      event.target.value=previous;
      return;
    }
    const approvalMode=event.target.value;
    localStorage.setItem('aicenter.approvalMode',approvalMode);
    event.target.title=APPROVAL_DESCRIPTIONS[approvalMode];
    event.target.setAttribute('aria-description', APPROVAL_DESCRIPTIONS[approvalMode]);
    if(!threadId)return;
    try {
      const updated=await jsonPost(`/threads/${encodeURIComponent(threadId)}/approval-mode`,{approval_mode:approvalMode});
      if(state.thread?.id===threadId)state.thread.approval_mode=updated.approval_mode;
      const item=state.threads.find(thread=>thread.id===threadId);
      if(item)item.approval_mode=updated.approval_mode;
    } catch(error) {
      if(state.thread?.id===threadId)event.target.value=state.thread.approval_mode||previous;
      const saved=state.thread?.approval_mode||previous;
      localStorage.setItem('aicenter.approvalMode',saved);
      event.target.title=APPROVAL_DESCRIPTIONS[saved];
      event.target.setAttribute('aria-description', APPROVAL_DESCRIPTIONS[saved]);
      showRuntimeNote(error.message);
    }
  });
  $('composer').addEventListener('submit',event=>{event.preventDefault();submitCommand();});
  $('send').addEventListener('click',event=>{
    if(hasCurrentWork()){event.preventDefault();stopCurrentTask();}
  });
  $('steer').addEventListener('click',()=>submitCommand('steer'));
  $('message-input').addEventListener('keydown',event=>{if(event.key==='Enter'&&!event.shiftKey&&!event.isComposing){event.preventDefault();$('composer').requestSubmit();}});
  $('conversation').addEventListener('scroll',()=>{rememberScroll();updateScrollToBottom();});
  $('scroll-to-bottom').addEventListener('click',()=>{$('conversation').scrollTo({top:$('conversation').scrollHeight,behavior:'smooth'});});
  if (window.ResizeObserver) {
    const observer = new ResizeObserver(updateScrollToBottom);
    observer.observe($('conversation'));
    observer.observe($('conversation-content'));
  }
}

async function init() {
  if (!await ensureAuthenticated()) return;
  bindUI();
  if(localStorage.getItem('aicenter.sidebarCollapsed.v2')==='true')setSidebarVisible(false);
  await checkRuntime();
  await loadSidebar();
  connectEvents();
  if(state.selected&&state.threads.some(thread=>thread.id===state.selected))await openThread(state.selected,false);
  else openDraft(null,false);
  if(!state.visited.length)saveVisit(state.selected);
  updateNavigation();
  await loadRequests();
  refreshIcons();
  setInterval(checkRuntime,15000);
}

init();
