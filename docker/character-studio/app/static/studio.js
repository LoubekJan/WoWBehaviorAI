const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];
const clone = (value) => structuredClone(value);
const bytes = (value) => new TextEncoder().encode(value || '').length;
const authorKeys = ['role', 'faction', 'age', 'home', 'traits', 'values', 'goals', 'fears', 'relationships', 'notes'];
const appearanceFields = [['skin', 'Odstín kůže', 'skins'], ['face', 'Obličej', 'faces'], ['hair_style', 'Účes', 'hair_styles'], ['hair_color', 'Barva vlasů', 'hair_colors'], ['facial_hair', 'Vousy / doplňky', 'facial_hairs']];
const tabs = ['appearance', 'personality', 'story', 'export'];
const defaults = () => ({card: {agent_id: '', spawn_id: '', map_id: 725, name: '', backstory: '', personality: ''}, appearance: {race: 1, gender: 0, class_id: 1, skin: 0, face: 0, hair_style: 0, hair_color: 0, facial_hair: 0, equipment: []}, authoring: Object.fromEntries(authorKeys.map(key => [key, '']))});
let catalog = {races: [], equipment: [], equipment_slots: [], source_profiles: [], targets: []};
let characters = [];
let current = defaults();
let dirty = false;
let busy = false;
let csrf = '';
let activeTab = 'appearance';
let preview;
let previewKey = '';
let previewTimer;
let toastTimer;
let selectionVersion = 0;
let generationVersion = 0;
let generationModels = {available: false, models: [], default_model: '', reason: ''};
let generationModelsVersion = 0;
let generationModelsLoading = false;
let generationRequest;
let generationValidation;
let generationProposal;
let generationPreferredModel = '';
let deploymentCapabilities = {available: false, appearance_supported: false, reason: 'Zjišťuji možnosti přímého nasazení…'};
let deploymentCharacter = {character_id: '', available: false, loading: false, reason: ''};
let deploymentCapabilitiesVersion = 0;
let deploymentCharacterVersion = 0;
let deploymentCatalogVersion = 0;
let deploymentPreviewVersion = 0;
let deploymentPreviewRequest;
let deploymentPreview;
let deploymentPreviewTimer;
let deploymentCommit;
let deploymentDialogJobId = '';
const deploymentJobs = new Map();
const deploymentLatestByCharacter = new Map();
const deploymentPolls = new Map();
const deploymentPollNotes = new Map();
const deploymentTerminalStates = new Set(['succeeded', 'failed', 'rolled_back']);
const deploymentStates = {queued: 'Čeká ve frontě', validating: 'Ověřování karty', stopping: 'Zastavování světa', installing: 'Instalace postavy', starting: 'Spouštění světa', succeeded: 'Nasazeno', failed: 'Nasazení selhalo', rolled_back: 'Původní stav obnoven'};
const authorLabels = {role: 'Povolání / role', faction: 'Frakce', age: 'Věk / životní období', home: 'Domov a prostředí', traits: 'Povahové rysy', values: 'Hodnoty a zásady', goals: 'Cíle a přání', fears: 'Obavy a slabosti', relationships: 'Vztahy a společné vzpomínky', notes: 'Další podklady a tajemství'};
const equipmentPageSize = 120;
const equipmentNumbers = new Intl.NumberFormat('cs');
let equipmentBySlot = new Map();
let equipmentById = new Map();
let equipmentMatches = new Map();
let equipmentPages = new Map();
let equipmentQuery = null;
let equipmentTotal = 0;
let equipmentRenderVersion = 0;
let equipmentSearchTimer;

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function toast(message, error = false) {
  const node = $('#toast');
  clearTimeout(toastTimer);
  node.textContent = message;
  node.classList.toggle('error', error);
  node.hidden = false;
  toastTimer = setTimeout(() => { node.hidden = true; }, error ? 6500 : 3500);
}

function errorText(data) {
  if (typeof data?.detail === 'string') return data.detail;
  if (Array.isArray(data?.detail)) return data.detail.map(item => `${(item.loc || []).slice(1).join('.')}: ${item.msg}`).join('; ');
  return 'Požadavek se nepodařilo dokončit. Zkontroluj spojení se serverem.';
}

async function api(path, options = {}) {
  const method = options.method || 'GET';
  const headers = {'Accept': 'application/json', ...(options.headers || {})};
  if (method !== 'GET') {
    headers['X-CSRF-Token'] = csrf;
    headers['Content-Type'] = 'application/json';
  }
  let response;
  try { response = await fetch(path, {...options, headers, credentials: 'same-origin', cache: 'no-store'}); }
  catch { throw new Error('Server ateliéru není dostupný. Návrh v otevřeném okně zůstává zachovaný.'); }
  let data;
  try { data = await response.json(); } catch { throw new Error('Server neposlal platnou odpověď.'); }
  if (!response.ok) {
    const saveConflict = response.status === 409 && method === 'PUT' && /^\/api\/characters\/[^/]+$/.test(path);
    const error = new Error(saveConflict ? 'Tuto kartu mezitím změnil někdo jiný. Zálohuj si návrh a obnov stránku před dalším uložením.' : errorText(data));
    error.status = response.status;
    throw error;
  }
  return data;
}

async function task(fn) {
  if (busy) return;
  busy = true;
  updateDeploymentControls();
  $('#save-character').disabled = true;
  $('#character-form').inert = true;
  $('.library').inert = true;
  $('#duplicate-character').disabled = true;
  try { return await fn(); }
  catch (error) { toast(error.message, true); }
  finally {
    busy = false;
    $('#save-character').disabled = false;
    $('#character-form').inert = false;
    $('.library').inert = false;
    $('#duplicate-character').disabled = false;
    updateDeploymentControls();
  }
}

function race() { return catalog.races.find(item => item.id === current.appearance.race); }
function variant() { return race()?.variants.find(item => item.gender === current.appearance.gender); }
function slotId(slot) { return typeof slot === 'string' ? slot : slot.id; }
function slotName(slot) { return typeof slot === 'string' ? slot : slot.name; }

function choices(field) {
  const row = variant();
  if (!row) return [0];
  if (field === 'face') return row.face_options?.find(item => item.skin === current.appearance.skin)?.faces || row.faces || [0];
  if (field === 'hair_color') {
    const hair = row.hair_options?.find(item => item.style === current.appearance.hair_style)?.colors || row.hair_colors || [0];
    const facial = row.facial_options?.find(item => item.style === current.appearance.facial_hair)?.colors || row.hair_colors || [0];
    return hair.filter(color => facial.includes(color));
  }
  const key = appearanceFields.find(row => row[0] === field)?.[2];
  return row[key] || [0];
}

function normalizeAppearance() {
  if (!race() && catalog.races.length) current.appearance.race = catalog.races[0].id;
  for (const field of ['skin', 'face', 'hair_style', 'facial_hair', 'hair_color']) {
    const available = choices(field);
    if (!available.includes(current.appearance[field])) current.appearance[field] = available[0] ?? 0;
  }
}

function renderAppearance() {
  const select = $('#appearance-race');
  select.replaceChildren(...catalog.races.map(item => {
    const option = el('option', item.name);
    option.value = item.id;
    option.selected = current.appearance.race === item.id;
    return option;
  }));
  $$('input[name="gender"]').forEach(input => { input.checked = Number(input.value) === current.appearance.gender; });
  const controls = $('#appearance-controls');
  controls.replaceChildren();
  for (const [field, label] of appearanceFields) {
    const available = choices(field);
    const box = el('div', undefined, 'appearance-control');
    const caption = el('label', label);
    const counter = el('small', `${available.length} variant`);
    caption.append(counter);
    const stepper = el('div', undefined, 'stepper');
    const before = el('button', '−');
    const after = el('button', '+');
    before.type = after.type = 'button';
    before.setAttribute('aria-label', `${label}: předchozí varianta`);
    after.setAttribute('aria-label', `${label}: další varianta`);
    const output = el('output', available.length ? String(current.appearance[field] + 1).padStart(2, '0') : '—');
    output.setAttribute('aria-label', `${label}: ${current.appearance[field] + 1}`);
    caption.htmlFor = `appearance-${field}`;
    output.id = `appearance-${field}`;
    for (const [button, offset] of [[before, -1], [after, 1]]) {
      button.disabled = available.length < 2;
      button.addEventListener('click', () => {
        current.appearance[field] = available[(available.indexOf(current.appearance[field]) + offset + available.length) % available.length];
        normalizeAppearance();
        renderAppearance();
        changed();
      });
    }
    stepper.append(before, output, after);
    box.append(caption, stepper);
    controls.append(box);
  }
}

function indexEquipment() {
  equipmentBySlot = new Map(catalog.equipment_slots.map(slot => [slotId(slot), []]));
  equipmentById = new Map();
  const identities = new Set();
  for (const item of catalog.equipment) {
    const rows = equipmentBySlot.get(item.slot);
    if (!rows) continue;
    rows.push({item, search: `${item.label} ${item.item_id} ${item.display_id}`.toLocaleLowerCase('cs')});
    equipmentById.set(`${item.slot}:${item.item_id}`, item);
    identities.add(item.item_id);
  }
  equipmentTotal = identities.size;
  equipmentQuery = null;
  equipmentMatches.clear();
  equipmentPages.clear();
}

function renderEquipmentSlot(slot, box, owner, version) {
  const id = slotId(slot);
  const matches = equipmentMatches.get(id) || [];
  const visibleCount = Math.min(matches.length, (equipmentPages.get(id) || 1) * equipmentPageSize);
  const visible = matches.slice(0, visibleCount).map(row => row.item);
  const selected = current.appearance.equipment.find(item => item.slot === id);
  const selectedOutsidePage = selected && !visible.some(item => item.item_id === selected.item_id);
  const pinned = selectedOutsidePage ? equipmentById.get(`${id}:${selected.item_id}`) || selected : null;
  const validOwner = () => owner === selectionVersion && version === equipmentRenderVersion && box.isConnected;
  const label = el('label', slotName(slot), 'field');
  const select = el('select');
  select.id = `equipment-${id}`;
  select.setAttribute('aria-label', slotName(slot));
  select.setAttribute('aria-describedby', `equipment-count-${id}`);
  label.htmlFor = select.id;
  const empty = el('option', 'Bez výbavy');
  empty.value = '';
  select.append(empty);
  for (const item of pinned ? [pinned, ...visible] : visible) {
    const option = el('option', `${item.label || `Předmět #${item.item_id}`} · ${item.item_id}`);
    option.value = String(item.item_id);
    option.selected = item.item_id === selected?.item_id;
    select.append(option);
  }
  if (!selected) select.value = '';
  select.addEventListener('change', () => {
    if (!validOwner()) return;
    const chosen = equipmentById.get(`${id}:${select.value}`);
    if (select.value && !chosen) return;
    current.appearance.equipment = current.appearance.equipment.filter(item => item.slot !== id);
    if (chosen) current.appearance.equipment.push({slot: id, item_id: chosen.item_id, display_id: chosen.display_id});
    const focused = document.activeElement === select;
    renderEquipmentSlot(slot, box, owner, version);
    if (focused) box.querySelector('select').focus();
    changed();
  });
  label.append(select);
  const count = el('p', matches.length ? `Zobrazeno ${equipmentNumbers.format(visibleCount)} z ${equipmentNumbers.format(matches.length)}` : 'Žádná odpovídající výbava.', 'equipment-result-count');
  count.id = `equipment-count-${id}`;
  if (selectedOutsidePage) count.append(document.createTextNode(' · vybraný předmět ponechán'));
  box.replaceChildren(label, count);
  if (visibleCount < matches.length) {
    const remaining = Math.min(equipmentPageSize, matches.length - visibleCount);
    const more = el('button', `Zobrazit dalších ${equipmentNumbers.format(remaining)}`, 'text-button equipment-more');
    more.type = 'button';
    more.setAttribute('aria-label', `${slotName(slot)}: zobrazit dalších ${equipmentNumbers.format(remaining)}`);
    more.addEventListener('click', () => {
      if (!validOwner()) return;
      equipmentPages.set(id, (equipmentPages.get(id) || 1) + 1);
      renderEquipmentSlot(slot, box, owner, version);
      (box.querySelector('.equipment-more') || box.querySelector('select')).focus();
    });
    box.append(more);
  }
}

function renderEquipment() {
  clearTimeout(equipmentSearchTimer);
  const query = $('#equipment-search').value.trim().toLocaleLowerCase('cs');
  if (query !== equipmentQuery) {
    equipmentQuery = query;
    equipmentPages.clear();
    equipmentMatches = new Map([...equipmentBySlot].map(([slot, rows]) => [slot, query ? rows.filter(row => row.search.includes(query)) : rows]));
  }
  const matched = new Set();
  for (const rows of equipmentMatches.values()) for (const row of rows) matched.add(row.item.item_id);
  $('#equipment-catalog-status').textContent = query
    ? `Nalezeno ${equipmentNumbers.format(matched.size)} z ${equipmentNumbers.format(equipmentTotal)} předmětů. Hledání prochází celý katalog.`
    : `V katalogu ${equipmentNumbers.format(equipmentTotal)} předmětů. Hledej podle názvu, ID předmětu nebo vzhledu; další nabídku rozbalíš u jednotlivých pozic.`;
  const owner = selectionVersion;
  const version = ++equipmentRenderVersion;
  const controls = $('#equipment-controls');
  controls.replaceChildren(...catalog.equipment_slots.map(slot => {
    const box = el('div', undefined, 'equipment-slot');
    box.dataset.equipmentSlot = slotId(slot);
    renderEquipmentSlot(slot, box, owner, version);
    return box;
  }));
}

function queueEquipmentSearch() {
  clearTimeout(equipmentSearchTimer);
  const owner = selectionVersion;
  equipmentSearchTimer = setTimeout(() => { if (owner === selectionVersion) renderEquipment(); }, 150);
}

function readForm() {
  $$('[data-card]').forEach(input => {
    const key = input.dataset.card;
    current.card[key] = key === 'map_id' ? (input.value === '' ? 725 : Number(input.value)) : input.value;
  });
  current.card.agent_id = current.card.spawn_id;
  $$('[data-author]').forEach(input => { current.authoring[input.dataset.author] = input.value; });
}

function renderForm() {
  $$('[data-card]').forEach(input => { input.value = current.card[input.dataset.card] ?? ''; });
  $$('[data-author]').forEach(input => {
    const value = current.authoring[input.dataset.author] || '';
    if (input.tagName === 'SELECT' && value && ![...input.options].some(option => option.value === value)) {
      const option = el('option', value); option.value = value; input.append(option);
    }
    input.value = value;
  });
  renderAppearance();
  renderEquipment();
  renderSummary();
}

function validId(value) {
  if (!/^[1-9][0-9]{0,19}$/.test(value)) return false;
  try { return BigInt(value) <= 18446744073709551615n; } catch { return false; }
}

function supportsTemplates() {
  return ['full-v8', 'residents-v10', 'residents-v11', 'living-v11', 'living-v12'].includes(catalog.target_registry?.profile);
}

function residentProfile() {
  return ['residents-v10', 'residents-v11', 'living-v11', 'living-v12'].includes(catalog.target_registry?.profile);
}

function appearanceSupported() {
  return typeof catalog.appearance_supported === 'boolean' ? catalog.appearance_supported
    : !residentProfile() || catalog.target_registry?.profile === 'living-v12';
}

function completion() {
  const checks = [!!current.card.name.trim() && current.card.name.length <= 32 && bytes(current.card.name) <= 80,
    !!current.card.personality.trim() && bytes(current.card.personality) <= 2048,
    !!current.card.backstory.trim() && bytes(current.card.backstory) <= 8192,
    targetStatus().eligible];
  if (supportsTemplates()) checks.push(templateStatus().eligible);
  return checks;
}

function targetStatus() {
  const registry = catalog.target_registry;
  if (registry?.available !== true) return {eligible: false, reason: registry?.reason || 'Nabídku řízených NPC se nepodařilo ověřit. Návrh můžeš uložit, herní export zatím není dostupný.'};
  if (!current.card.spawn_id) return {eligible: false, reason: 'Vyber cílové NPC. Nové číslo samo o sobě postavu ve světě nevytvoří ani nezapne její LLM řízení.'};
  if (!validId(current.card.spawn_id) || current.card.agent_id !== current.card.spawn_id) return {eligible: false, reason: 'Agent ID a Spawn ID musí být stejné platné číslo.'};
  const row = (catalog.targets || []).find(row => row.spawn_id === current.card.spawn_id);
  if (!row) return {eligible: false, reason: 'Toto ID není v ověřené populaci světa. Návrh zůstává uložený; před herním exportem zvol existující řízené NPC.'};
  if (row.map_id !== current.card.map_id) return {eligible: false, reason: `Cílové NPC patří na mapu ${row.map_id}. Zvolená mapa s ním nesouhlasí.`};
  if (row.agent_id !== current.card.agent_id || row.eligible !== true) return {eligible: false, reason: row.reason || 'Toto NPC není registrované pro řízení LLM. Samotný import charakterové karty jeho řízení nezapne.'};
  const installed = catalog.source_profiles.find(source => source.card.spawn_id === row.spawn_id && source.card.map_id === row.map_id);
  let reason = row.control_mode === 'NATIVE_CORE' ? row.reason : `Cíl ${row.spawn_id} je ověřený podle aktivního profilu ${registry.profile}.`;
  if (installed && installed.card.name !== current.card.name) reason += ` Používá kartu „${installed.card.name}“. Nasazení tohoto exportu ji nahradí novou identitou.`;
  return {eligible: true, reason};
}

function templateStatus() {
  if (!targetStatus().eligible) return {eligible: false, reason: targetStatus().reason};
  if (!supportsTemplates()) return {eligible: false, reason: 'Aktivní starší profil nabízí kartu a vzhled. Vlastní herní jméno a šablona vyžadují aktivní ověřený profil postav.'};
  const resident = residentProfile();
  const spawn = Number(current.card.spawn_id);
  const row = (catalog.targets || []).find(row => row.spawn_id === current.card.spawn_id);
  const limit = catalog.target_registry?.profile === 'residents-v10' ? 902021 : 902044;
  const validSpawn = resident ? spawn >= 902000 && spawn <= limit : spawn >= 901000 && spawn <= 901099;
  const expectedBase = resident && catalog.target_registry?.profile !== 'residents-v10' && spawn >= 902035 ? 38 : 11328;
  if (!Number.isInteger(spawn) || !validSpawn || !Number.isInteger(row?.entry) || row.entry <= 0 || (resident && row.entry !== expectedBase) || current.card.map_id !== 725) return {eligible: false, reason: 'Herní šablona vyžaduje ověřené NPC vlastní populace.'};
  if (!current.card.name.trim()) return {eligible: false, reason: 'Doplň jméno, které se zobrazí nad postavou ve hře.'};
  const title = (current.authoring.role || '').trim();
  if (bytes(title) > 80 || /[\u0000-\u001f\u007f-\u009f|\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]/u.test(title)) return {eligible: false, reason: 'Povolání se použije jako podtitul ve hře. Zkrať ho na jeden řádek do 80 UTF-8 bajtů; delší popis patří do příběhu.'};
  return {eligible: true, entry: resident ? 9810000 + spawn - 902000 : 9800000 + spawn - 901000, base_entry: row.entry,
    reason: 'Po nasazení bude mít tato postava vlastní herní jméno a šablonu. Ostatní NPC se stejným původním modelem zůstanou beze změny.'};
}

function renderTargets() {
  const select = $('#target-select');
  const options = [];
  const placeholder = el('option', 'Vyber ověřené NPC…');
  placeholder.value = ''; options.push(placeholder);
  const targets = catalog.targets || [];
  const groups = new Map([[true, el('optgroup')], [false, el('optgroup')]]);
  groups.get(true).label = 'Ověřená NPC – lze přiřadit kartu';
  groups.get(false).label = 'Původní AI – zatím nelze exportovat';
  for (const row of targets) {
    const source = catalog.source_profiles.find(source => source.card.spawn_id === row.spawn_id && source.card.map_id === row.map_id);
    const name = source?.card.name || row.name || row.role || 'NPC';
    const option = el('option', `${row.spawn_id} · ${name}${row.eligible ? '' : ' · není řízené LLM'}`);
    option.value = row.spawn_id;
    option.disabled = row.eligible !== true;
    option.selected = row.spawn_id === current.card.spawn_id;
    groups.get(row.eligible === true).append(option);
  }
  if (current.card.spawn_id && !targets.some(row => row.spawn_id === current.card.spawn_id)) {
    const unknown = el('option', `${current.card.spawn_id} · neověřený cíl`);
    unknown.value = current.card.spawn_id; unknown.selected = true; unknown.disabled = true; options.push(unknown);
  }
  for (const group of groups.values()) if (group.children.length) options.push(group);
  select.replaceChildren(...options);
  if (!current.card.spawn_id) select.value = '';
  select.disabled = catalog.target_registry?.available !== true;
  $('#target-registry-source').textContent = catalog.target_registry?.available ? `Zdroj: ověřený populační profil ${catalog.target_registry.profile}.` : 'Ověřený populační profil není dostupný.';
  const status = targetStatus();
  $('#target-status').textContent = status.reason;
  $('#target-status').classList.toggle('invalid', !status.eligible);
  for (const id of ['export-bundle', 'export-profile', 'export-appearance']) {
    $(`#${id}`).disabled = !status.eligible;
    $(`#${id}`).title = status.eligible ? '' : status.reason;
    $(`#${id}`).setAttribute('aria-describedby', 'target-status');
  }
  const resident = residentProfile();
  if (resident && !appearanceSupported()) {
    $('#export-appearance').disabled = true;
    $('#export-appearance').title = 'Obyvatelé používají původní herní vzhled. Návrh vzhledu zůstává uložený v draftu.';
  }
  const template = templateStatus();
  const full = supportsTemplates();
  $('#export-template').disabled = !template.eligible;
  $('#export-template').title = template.eligible ? '' : template.reason;
  $('#export-template').setAttribute('aria-describedby', 'template-status');
  if (full) {
    $('#export-bundle').disabled = !template.eligible;
    $('#export-bundle').title = template.eligible ? '' : template.reason;
    $('#export-bundle').setAttribute('aria-describedby', 'template-status');
  }
  $('#template-name-preview').textContent = current.card.name || 'Doplň jméno postavy';
  $('#template-title-preview').textContent = (current.authoring.role || '').trim() || 'Bez podtitulu';
  $('#template-status').textContent = template.reason;
  $('#template-entry-summary').textContent = template.eligible ? `Vlastní šablona ${template.entry} · výchozí šablona ${template.base_entry} · Spawn ID ${current.card.spawn_id}` : 'Identita se vytvoří z ověřeného cíle; zadávání vlastního čísla není potřeba.';
  $('#bundle-heading').textContent = full ? 'Úplný balíček postavy' : 'Karta a vzhled';
  $('#bundle-description').textContent = resident && !appearanceSupported() ? 'Vlastní herní jméno a šablona, osobnost, životopis a postup nasazení. Návrh vzhledu se uloží v draftu.' : full ? 'Vlastní herní jméno a šablona, vzhled, výbava, osobnost, životopis a postup nasazení.' : 'Starší profil: bez vlastní herní šablony a změny jména nad NPC.';
  $('#export-integration-text').textContent = resident && !appearanceSupported()
    ? 'Balíček předej do řízeného nasazení. Obyvatelé tohoto profilu mají samostatné jméno a šablonu; používají původní herní vzhled. Návrh vzhledu zůstává v uložené kartě.'
    : 'Úplnou uloženou kartu můžeš nasadit tlačítkem Nasadit na server nebo stáhnout jako balíček. Nasazení použije jméno, charakter, vzhled i výbavu. Zapnutí LLM řízení je samostatné nastavení.';
}

function renderSummary() {
  const name = current.card.name.trim() || 'Nová postava';
  const raceName = race()?.name || 'Humanoid';
  const gender = current.appearance.gender === 1 ? 'žena' : 'muž';
  $('#character-title').textContent = $('#preview-name').textContent = name;
  $('#character-emblem').textContent = name[0].toLocaleUpperCase('cs');
  $('#character-subtitle').textContent = `${raceName} · ${current.authoring.role || 'Role čeká na příběh'}`;
  $('#preview-race').textContent = `${raceName} · ${gender}`;
  $('#preview-faction').textContent = current.authoring.faction || 'Bez příslušnosti';
  $('#preview-role').textContent = current.authoring.role || 'Role čeká na příběh';
  const story = current.card.backstory.trim().split(/\n/).find(Boolean);
  $('#preview-quote').textContent = story ? `„${story.slice(0, 165)}${story.length > 165 ? '…' : ''}“` : '„Každý, koho potkáš, má příběh. Tenhle teprve začíná.“';
  const state = $('#save-state');
  state.textContent = dirty ? 'Neuložené změny' : current.id ? 'Uloženo v ateliéru' : 'Neuložený návrh';
  state.classList.toggle('dirty', dirty);
  for (const [field, max] of [['personality', 2048], ['backstory', 8192]]) {
    const size = bytes(current.card[field]);
    const counter = $(`#${field}-counter`);
    counter.textContent = `${size.toLocaleString('cs')} / ${max.toLocaleString('cs')} bajtů`;
    counter.classList.toggle('over-limit', size > max);
  }
  const checklist = completion();
  const labels = ['Jméno postavy v herním limitu', 'Osobnost pro rozhodování a řeč', 'Životopis a vlastní minulost', 'Ověřený řízený cíl NPC a mapa'];
  if (checklist.length > 4) labels.push('Samostatná herní šablona s vlastním jménem');
  $('#export-checklist').replaceChildren(...checklist.map((ready, i) => {
    const row = el('li', undefined, ready ? 'complete' : 'incomplete');
    row.append(el('span', ready ? '✓' : '·', 'check-mark'), el('span', labels[i]));
    return row;
  }));
  const count = checklist.filter(Boolean).length;
  $('#completion-label').textContent = `${count} / ${checklist.length}`;
  $('#completion-bar').style.width = `${count * 100 / checklist.length}%`;
  $('#delete-character').hidden = !current.id;
  renderTargets();
  updateDeploymentControls();
  const key = JSON.stringify(current.appearance);
  if (key !== previewKey) {
    clearTimeout(previewTimer);
    previewTimer = setTimeout(() => {
      if (preview) { previewKey = key; preview.update(clone(current.appearance)); }
    }, 120);
  }
}

function changed() {
  dirty = true;
  invalidateDeploymentPreview('Karta se změnila. Před nasazením ji ulož a připrav nový náhled.');
  renderSummary();
}

function renderLibrary() {
  $('#library-count').textContent = characters.length;
  const query = $('#character-search').value.trim().toLocaleLowerCase('cs');
  const filtered = characters.filter(item => `${item.card.name} ${item.authoring.role} ${item.authoring.faction}`.toLocaleLowerCase('cs').includes(query));
  const list = $('#character-list');
  list.replaceChildren();
  if (!filtered.length) list.append(el('p', query ? 'Tahle postava se v kronice zatím neskrývá.' : 'Začni novou postavou nebo načti Matěje či Bělu z projektu.', 'muted library-empty'));
  for (const item of filtered) {
    const button = el('button', undefined, `character-row${item.id === current.id ? ' selected' : ''}`);
    const name = item.card.name || 'Bezejmenná postava';
    const details = el('span', undefined, 'character-row-text');
    const raceName = catalog.races.find(row => row.id === item.appearance.race)?.name || 'Humanoid';
    details.append(el('strong', name), el('small', `${raceName} · ${item.authoring.role || 'Vlastní postava'}`));
    button.append(el('span', name[0].toLocaleUpperCase('cs'), 'mini-emblem'), details, el('span', '›', 'row-arrow'));
    button.setAttribute('aria-pressed', String(item.id === current.id));
    button.addEventListener('click', () => { if (item.id !== current.id && canLeave()) selectCharacter(item); });
    list.append(button);
  }
}

function canLeave() { return !busy && (!dirty || window.confirm('Opustit neuložené změny této postavy?')); }
function selectCharacter(doc) {
  clearTimeout(equipmentSearchTimer);
  equipmentPages.clear();
  ++selectionVersion;
  invalidateGeneration();
  invalidateDeploymentPreview();
  if ($('#deployment-dialog').open) $('#deployment-dialog').close();
  current = clone(doc);
  current.authoring = {...defaults().authoring, ...current.authoring};
  dirty = false;
  previewKey = '';
  renderForm();
  renderLibrary();
  loadCharacterDeployment();
}

async function save() {
  readForm();
  const payload = {card: current.card, appearance: current.appearance, authoring: current.authoring};
  if (current.id) payload.revision = current.revision;
  const doc = await api(current.id ? `/api/characters/${current.id}` : '/api/characters', {method: current.id ? 'PUT' : 'POST', body: JSON.stringify(payload)});
  const index = characters.findIndex(item => item.id === doc.id);
  if (index >= 0) characters[index] = doc; else characters.unshift(doc);
  selectCharacter(doc);
  toast('Postava je uložená v ateliéru.');
  return doc;
}

function showTab(name) {
  activeTab = name;
  $$('.tab').forEach(button => { const active = button.dataset.tab === name; button.classList.toggle('active', active); button.setAttribute('aria-selected', String(active)); button.tabIndex = active ? 0 : -1; });
  $$('.tab-panel').forEach(panel => { panel.hidden = panel.id !== `panel-${name}`; });
  const next = tabs[tabs.indexOf(name) + 1];
  const labels = {personality: 'Pokračovat na charakter', story: 'Pokračovat na příběh', export: 'Připravit export'};
  $('#next-tab').hidden = !next;
  $('#next-tab').textContent = `${labels[next] || ''} →`;
  renderSummary();
}

async function download(path) {
  const response = await fetch(path, {credentials: 'same-origin', cache: 'no-store'});
  if (!response.ok) {
    const data = await response.json().catch(() => null);
    throw new Error(errorText(data));
  }
  const blob = await response.blob();
  const disposition = response.headers.get('content-disposition') || '';
  const filename = disposition.match(/filename="?([^";]+)"?/)?.[1] || 'postava.zip';
  downloadBlob(blob, filename);
}

function downloadBlob(blob, name) {
  const link = el('a');
  link.href = URL.createObjectURL(blob); link.download = name;
  document.body.append(link); link.click(); link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 1500);
}

async function exportFile(kind) {
  readForm();
  if (!targetStatus().eligible) { showTab('export'); throw new Error(targetStatus().reason); }
  if (kind === 'appearance' && residentProfile() && !appearanceSupported()) throw new Error('Obyvatelé tohoto profilu používají původní herní vzhled. Návrh vzhledu lze uložit v draftu.');
  const completeTemplate = kind === 'template' || (kind === 'bundle.zip' && supportsTemplates());
  if (completeTemplate && !templateStatus().eligible) { showTab('export'); throw new Error(templateStatus().reason); }
  if (completion().slice(0, 4).some(ready => !ready)) { showTab('export'); throw new Error('Před exportem doplň jméno, osobnost, životopis a platnou identitu NPC.'); }
  if (dirty || !current.id) await save();
  await download(`/api/characters/${current.id}/${kind}`);
}

function deploymentTimestamp(value) {
  if (typeof value === 'number' && Number.isFinite(value)) return value < 1e12 ? value * 1000 : value;
  if (typeof value === 'string' && /^\d+$/.test(value)) return deploymentTimestamp(Number(value));
  return typeof value === 'string' ? Date.parse(value) : NaN;
}

function deploymentUuid(value) {
  return typeof value === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value);
}

function deploymentDraftFingerprint() {
  readForm();
  return JSON.stringify({id: current.id || '', revision: current.revision || 0,
    card: current.card, appearance: current.appearance, authoring: current.authoring});
}

function deploymentSourceMatches(source) {
  return source.selection === selectionVersion && current.id === source.character_id
    && current.revision === source.revision && !dirty && deploymentDraftFingerprint() === source.draft;
}

function deploymentReadiness() {
  if (!current.id || !Number.isInteger(current.revision)) return {eligible: false, reason: 'Nejdřív kartu ulož. Přímé nasazení pracuje s konkrétní uloženou revizí.'};
  if (dirty) return {eligible: false, reason: 'Máš neuložené změny. Nejdřív je ulož, potom připrav nasazení.'};
  if (busy) return {eligible: false, reason: 'Probíhá jiná operace s kartou. Počkej na její dokončení.'};
  if (deploymentPreviewRequest) return {eligible: false, reason: 'Připravuji ověřený náhled nasazení…'};
  if (!completion().slice(0, 3).every(Boolean)) return {eligible: false, reason: 'Doplň platné jméno, osobnost a životopis a kartu ulož.'};
  if (!targetStatus().eligible) return {eligible: false, reason: targetStatus().reason};
  if (supportsTemplates() && !templateStatus().eligible) return {eligible: false, reason: templateStatus().reason};
  if (deploymentCommit) return {eligible: false, reason: 'Předávám potvrzené nasazení serveru. Počkej na potvrzení přijetí úlohy.'};
  const activeJob = [...deploymentJobs.values()].find(job => !deploymentTerminalStates.has(job.state));
  if (activeJob) {
    const name = activeJob.requested_name || characters.find(item => item.id === activeJob.character_id)?.card.name;
    return {eligible: false, reason: activeJob.character_id === current.id
      ? 'Na serveru už probíhá nasazení této karty. Jeho stav se průběžně obnovuje níže.'
      : `Na serveru už probíhá nasazení ${name ? `karty „${name}“` : 'jiné karty'}. Jeho stav najdeš po výběru této karty v knihovně.`};
  }
  if (deploymentCapabilities.available !== true) return {eligible: false, reason: deploymentCapabilities.reason || 'Přímé nasazení není na tomto serveru dostupné.'};
  if (deploymentCapabilities.appearance_supported !== true) return {eligible: false, reason: 'Tento server zatím nepodporuje přímé nasazení celé postavy včetně vzhledu a výbavy.'};
  if (deploymentCharacter.character_id !== current.id || deploymentCharacter.loading) return {eligible: false, reason: 'Ověřuji možnosti nasazení této uložené karty…'};
  if (deploymentCharacter.available !== true) return {eligible: false, reason: deploymentCharacter.reason || 'Tuto kartu nyní nelze přímo nasadit.'};
  return {eligible: true, reason: `Uložená revize ${current.revision} je připravená. Před nasazením zkontroluješ cílovou postavu, vzhled i restart světa.`};
}

function invalidateDeploymentPreview(message = '') {
  ++deploymentPreviewVersion;
  clearTimeout(deploymentPreviewTimer);
  deploymentPreviewRequest?.abort(); deploymentPreviewRequest = null;
  deploymentPreview = null;
  $('#confirm-deployment').disabled = true;
  if ($('#deployment-dialog').open && !deploymentDialogJobId && !deploymentCommit) {
    $('#deployment-dialog-status').textContent = message;
    $('#renew-deployment-preview').hidden = false;
  }
}

function updateDeploymentControls() {
  const readiness = deploymentReadiness();
  for (const id of ['deploy-character-header', 'deploy-character-export']) {
    const button = $(`#${id}`);
    button.disabled = !readiness.eligible;
    button.title = readiness.reason;
  }
  $('#deployment-readiness').textContent = readiness.reason;
  $('#deployment-export-readiness').textContent = readiness.reason;
  $('#deployment-readiness').classList.toggle('ready', readiness.eligible);
  const canConfirm = deploymentPreview && !deploymentPreviewRequest && !deploymentCommit
    && readiness.eligible && deploymentSourceMatches(deploymentPreview.source)
    && deploymentPreview.expiresAt > Date.now();
  $('#confirm-deployment').disabled = !canConfirm;
  renderDeploymentStatus();
}

async function loadDeploymentCapabilities() {
  const version = ++deploymentCapabilitiesVersion;
  try {
    const result = await api('/api/deployment');
    if (version !== deploymentCapabilitiesVersion) return;
    deploymentCapabilities = result;
  } catch (error) {
    if (version !== deploymentCapabilitiesVersion) return;
    deploymentCapabilities = {available: false, appearance_supported: false,
      reason: error.status === 404 ? 'Přímé nasazení není na serveru připravené.' : error.message};
  }
  updateDeploymentControls();
}

function checkedDeploymentJob(value, characterId) {
  if (!value || !deploymentUuid(value.id) || typeof value.character_id !== 'string'
      || (characterId && value.character_id !== characterId) || !Object.hasOwn(deploymentStates, value.state)
      || !Number.isInteger(value.revision) || value.revision < 1) throw new Error('Server nevrátil platný stav nasazení. Obnov stav a zkus to znovu.');
  return value;
}

function registerDeploymentJob(value, {latest = false, origin = 'poll'} = {}) {
  const job = checkedDeploymentJob(value);
  const previous = deploymentJobs.get(job.id);
  const previousTime = deploymentTimestamp(previous?.updated_at), incomingTime = deploymentTimestamp(job.updated_at);
  if (previous && (deploymentTerminalStates.has(previous.state) && !deploymentTerminalStates.has(job.state)
      || Number.isFinite(previousTime) && Number.isFinite(incomingTime) && previousTime > incomingTime)) return previous;
  const merged = {...previous, ...job};
  deploymentJobs.set(job.id, merged);
  if (latest || !deploymentLatestByCharacter.has(job.character_id)) deploymentLatestByCharacter.set(job.character_id, job.id);
  deploymentPollNotes.delete(job.id);
  updateDeploymentControls();
  if (deploymentTerminalStates.has(job.state)) {
    const poll = deploymentPolls.get(job.id);
    if (poll) { clearTimeout(poll.timer); poll.controller?.abort(); deploymentPolls.delete(job.id); }
    const justFinished = previous && !deploymentTerminalStates.has(previous.state) || origin === 'commit';
    if (justFinished) {
      if (current.id === job.character_id) toast(job.state === 'succeeded' ? 'Postava je nasazená. Znovu se přihlas do WoW.' : job.state === 'rolled_back' ? 'Nasazení se nezdařilo; server obnovil původní stav.' : 'Nasazení se nezdařilo. Podrobnosti jsou ve stavu nasazení.', job.state !== 'succeeded');
      refreshDeploymentCatalog();
      loadDeploymentCapabilities();
      if (current.id === job.character_id) loadCharacterDeployment();
    }
  } else ensureDeploymentPoll(job);
  return merged;
}

async function loadCharacterDeployment({resume = false} = {}) {
  const characterId = current.id || '';
  const version = ++deploymentCharacterVersion;
  if (!characterId) {
    deploymentCharacter = {character_id: '', available: false, loading: false, reason: ''};
    updateDeploymentControls(); return;
  }
  const beforeLatest = deploymentLatestByCharacter.get(characterId);
  deploymentCharacter = {character_id: characterId, available: false, loading: true, reason: ''};
  updateDeploymentControls();
  try {
    const result = await api(`/api/characters/${encodeURIComponent(characterId)}/deployment`);
    if (result.latest) {
      const job = checkedDeploymentJob(result.latest, characterId);
      const nowLatest = deploymentLatestByCharacter.get(characterId);
      registerDeploymentJob(job, {latest: !nowLatest || nowLatest === beforeLatest || nowLatest === job.id, origin: 'latest'});
      if (resume && !deploymentTerminalStates.has(job.state)) ensureDeploymentPoll(job, true);
    } else if (deploymentLatestByCharacter.get(characterId) === beforeLatest) {
      deploymentLatestByCharacter.delete(characterId);
      if (beforeLatest && result.available === true && !deploymentPolls.has(beforeLatest)) {
        deploymentJobs.delete(beforeLatest); deploymentPollNotes.delete(beforeLatest);
      }
    }
    if (version !== deploymentCharacterVersion || current.id !== characterId) return;
    deploymentCharacter = {character_id: characterId, loading: false, available: result.available === true, reason: result.reason || ''};
  } catch (error) {
    if (version !== deploymentCharacterVersion || current.id !== characterId) return;
    deploymentCharacter = {character_id: characterId, loading: false, available: false,
      reason: error.status === 404 ? 'Přímé nasazení této karty není dostupné.' : error.message};
  }
  updateDeploymentControls();
}

function deploymentJobMessage(job) {
  const fallback = {queued: 'Nasazení čeká ve frontě.', validating: 'Server ověřuje uloženou kartu a její cíl.', stopping: 'Herní svět se zastavuje.', installing: 'Instaluje se karta, vzhled a výbava postavy.', starting: 'Herní svět se znovu spouští.', succeeded: 'Postava je nasazená. Znovu se přihlas do WoW, aby se načetlo jméno a nový vzhled.', failed: 'Nasazení se nezdařilo. Podrobnosti jsou ve zprávě serveru.', rolled_back: 'Nasazení se nezdařilo; server obnovil původní stav.'};
  return typeof job.message === 'string' && job.message ? job.message : fallback[job.state];
}

function renderDeploymentStatus() {
  const latestId = deploymentLatestByCharacter.get(current.id);
  const job = deploymentJobs.get(latestId);
  $('#deployment-status-card').hidden = !job;
  if (job) {
    $('#deployment-status-title').textContent = `Nasazení uložené revize ${job.revision}`;
    $('#deployment-status-state').textContent = deploymentStates[job.state];
    $('#deployment-status-state').dataset.state = job.state;
    $('#deployment-status-message').textContent = deploymentJobMessage(job);
    $('#deployment-status-note').textContent = deploymentPollNotes.get(job.id) || (job.state === 'succeeded'
      ? 'Pro nový vzhled a případnou změnu jména se znovu přihlas do hry.'
      : !deploymentTerminalStates.has(job.state) ? 'Nasazuje se tato uložená revize. Další úpravy návrhu se do této úlohy nepřidají.' : 'Uložený návrh v ateliéru zůstává zachovaný.');
  }
  if ($('#deployment-dialog').open && deploymentDialogJobId) {
    const dialogJob = deploymentJobs.get(deploymentDialogJobId);
    if (dialogJob) {
      $('#deployment-dialog-job-state').textContent = deploymentStates[dialogJob.state];
      $('#deployment-dialog-job-state').dataset.state = dialogJob.state;
      $('#deployment-dialog-job-message').textContent = deploymentJobMessage(dialogJob);
      $('#deployment-dialog-job-note').textContent = deploymentPollNotes.get(dialogJob.id) || (deploymentTerminalStates.has(dialogJob.state)
        ? dialogJob.state === 'succeeded' ? 'Znovu se přihlas do WoW. Karta v ateliéru zůstává uložená.' : 'Podrobnosti případného obnovení jsou ve zprávě serveru.'
        : 'Okno můžeš zavřít; nasazení bude pokračovat na serveru. Stav najdeš u této postavy i po obnovení stránky.');
    }
  }
}

function ensureDeploymentPoll(job, restart = false) {
  if (deploymentTerminalStates.has(job.state)) return;
  if (deploymentPolls.has(job.id) && !restart) return;
  const previous = deploymentPolls.get(job.id);
  if (previous) { clearTimeout(previous.timer); previous.controller?.abort(); }
  const poll = {deadline: Date.now() + 15 * 60 * 1000, timer: null, controller: null};
  deploymentPolls.set(job.id, poll);
  const tick = async () => {
    if (deploymentPolls.get(job.id) !== poll) return;
    if (Date.now() >= poll.deadline) {
      deploymentPolls.delete(job.id);
      deploymentPollNotes.set(job.id, 'Automatická kontrola stavu byla po 15 minutách pozastavena. Úloha může dál běžet na serveru; použij Obnovit stav.');
      renderDeploymentStatus(); return;
    }
    const controller = new AbortController(); poll.controller = controller;
    const timeout = setTimeout(() => controller.abort(), 10000);
    try {
      const result = checkedDeploymentJob(await api(`/api/deployments/${encodeURIComponent(job.id)}`, {signal: controller.signal}), job.character_id);
      if (deploymentPolls.get(job.id) !== poll) return;
      if (result.id !== job.id) throw new Error('Server vrátil jinou úlohu nasazení.');
      registerDeploymentJob(result);
    } catch (error) {
      if (deploymentPolls.get(job.id) !== poll) return;
      if (error.status === 404 || error.status === 410) {
        deploymentPolls.delete(job.id);
        deploymentPollNotes.set(job.id, 'Úloha již není v historii serveru. Obnov aktuální stav této postavy.');
        renderDeploymentStatus(); return;
      }
      deploymentPollNotes.set(job.id, 'Stav se teď nepodařilo načíst. Kontrolu zkusím znovu; nasazení na serveru tím není zrušené.');
      renderDeploymentStatus();
    } finally { clearTimeout(timeout); if (poll.controller === controller) poll.controller = null; }
    if (deploymentPolls.get(job.id) === poll) poll.timer = setTimeout(tick, 2000);
  };
  poll.timer = setTimeout(tick, 1500);
}

async function refreshDeploymentCatalog() {
  const version = ++deploymentCatalogVersion;
  try {
    const next = await api('/api/catalog');
    if (version !== deploymentCatalogVersion) return;
    if (!Array.isArray(next.races) || !Array.isArray(next.equipment)) return;
    readForm();
    catalog = next;
    indexEquipment();
    // Refresh labels/capabilities, never replace current, saved revisions or
    // editable form values while the author may be working on another card.
    renderSummary();
  } catch { /* The completed job remains visible; manual refresh can retry. */ }
}

function renderDeploymentPreview(value) {
  $('#deployment-preview-name').textContent = value.name;
  $('#deployment-preview-title').textContent = value.title || 'Bez podtitulu';
  $('#deployment-preview-revision').textContent = String(value.revision);
  $('#deployment-preview-target').textContent = `${value.spawn_id} · mapa ${value.map_id}`;
  $('#deployment-preview-controller').textContent = value.llm_enabled
    ? 'Pro nasazenou postavu je v konfiguraci serveru zapnuté LLM řízení. Tento náhled neověřuje dostupnost modelu ani jeho odpovědi.'
    : 'LLM řízení je v konfiguraci serveru vypnuté. Po nasazení zůstane postava řízená AI World; nasazení samo toto nastavení nemění. Tento náhled neověřuje dostupnost modelu ani jeho odpovědi.';
  $('#deployment-preview-replaces').textContent = value.replaces_name
    ? value.replaces_name === value.name ? `Aktualizuje existující postavu „${value.replaces_name}“.` : `Nahradí postavu „${value.replaces_name}“.`
    : 'Aktualizuje vybrané existující NPC.';
  const appearance = value.appearance;
  const raceName = catalog.races.find(row => row.id === appearance.race)?.name || `Rasa ${appearance.race}`;
  $('#deployment-preview-appearance').textContent = `${raceName} · ${appearance.gender === 1 ? 'žena' : 'muž'} · odstín kůže ${appearance.skin + 1} · obličej ${appearance.face + 1} · účes ${appearance.hair_style + 1} · barva vlasů ${appearance.hair_color + 1} · vousy / doplňky ${appearance.facial_hair + 1}`;
  const gear = Array.isArray(appearance.equipment) ? appearance.equipment : [];
  $('#deployment-preview-equipment').replaceChildren(...(gear.length ? gear.map(item => {
    const label = equipmentById.get(`${item.slot}:${item.item_id}`)?.label || `Předmět #${item.item_id}`;
    const slot = catalog.equipment_slots.find(row => slotId(row) === item.slot);
    return el('li', `${slot ? slotName(slot) : item.slot}: ${label} · ${item.item_id}`);
  }) : [el('li', 'Bez výbavy.')]));
  $('#deployment-preview-expires').textContent = `Potvrzení platí do ${new Date(deploymentPreview.expiresAt).toLocaleTimeString('cs', {hour: '2-digit', minute: '2-digit'})}.`;
  $('#deployment-preview-content').hidden = false;
  $('#deployment-dialog-job').hidden = true;
  $('#confirm-deployment').hidden = false;
  $('#renew-deployment-preview').hidden = true;
}

async function openDeploymentPreview() {
  readForm();
  const readiness = deploymentReadiness();
  if (!readiness.eligible) { toast(readiness.reason, true); return; }
  invalidateDeploymentPreview();
  deploymentDialogJobId = '';
  const source = {character_id: current.id, revision: current.revision, selection: selectionVersion, draft: deploymentDraftFingerprint()};
  const version = deploymentPreviewVersion;
  const controller = new AbortController(); deploymentPreviewRequest = controller;
  $('#deployment-preview-content').hidden = true;
  $('#deployment-dialog-job').hidden = true;
  $('#confirm-deployment').hidden = false;
  $('#renew-deployment-preview').hidden = true;
  $('#deployment-dialog-status').textContent = 'Připravuji ověřený náhled uložené karty…';
  if (!$('#deployment-dialog').open) $('#deployment-dialog').showModal();
  updateDeploymentControls();
  try {
    const value = await api(`/api/characters/${encodeURIComponent(source.character_id)}/deployment-preview`, {
      method: 'POST', signal: controller.signal, body: JSON.stringify({revision: source.revision})});
    if (deploymentPreviewRequest !== controller || version !== deploymentPreviewVersion || !$('#deployment-dialog').open || !deploymentSourceMatches(source)) return;
    const expiresAt = deploymentTimestamp(value.expires_at);
    if (!deploymentUuid(value.id) || value.character_id !== source.character_id || value.revision !== source.revision
        || !/^[a-f0-9]{64}$/i.test(value.draft_sha256 || '') || typeof value.confirmation !== 'string' || !value.confirmation
        || value.spawn_id !== current.card.spawn_id || value.map_id !== current.card.map_id
        || !value.appearance || !Array.isArray(value.appearance.equipment) || typeof value.name !== 'string'
        || typeof value.llm_enabled !== 'boolean' || !Number.isFinite(expiresAt) || expiresAt <= Date.now() || value.requires_restart !== true) throw new Error('Server nevrátil platný náhled celé uložené karty. Obnov náhled a zkus to znovu.');
    deploymentPreview = {value, source, expiresAt};
    renderDeploymentPreview(value);
    $('#deployment-dialog-status').textContent = 'Zkontroluj uloženou revizi, cílové NPC a vzhled. Nasazení začne až potvrzením tlačítka níže.';
    deploymentPreviewTimer = setTimeout(() => {
      if (deploymentPreview?.value.id === value.id) invalidateDeploymentPreview('Platnost potvrzení vypršela. Připrav nový náhled uložené karty.');
    }, Math.min(expiresAt - Date.now() + 10, 2147483647));
  } catch (error) {
    if (deploymentPreviewRequest === controller && version === deploymentPreviewVersion) {
      $('#deployment-dialog-status').textContent = error.message;
      $('#renew-deployment-preview').hidden = false;
    }
  } finally {
    if (deploymentPreviewRequest === controller) deploymentPreviewRequest = null;
    updateDeploymentControls();
  }
}

async function confirmDeployment() {
  if ($('#confirm-deployment').disabled || !deploymentPreview || deploymentCommit) return;
  const preview = deploymentPreview;
  if (!deploymentReadiness().eligible || !deploymentSourceMatches(preview.source) || preview.expiresAt <= Date.now()) {
    invalidateDeploymentPreview('Karta se změnila nebo platnost potvrzení vypršela. Připrav nový náhled.'); return;
  }
  const submitted = {revision: preview.value.revision, draft_sha256: preview.value.draft_sha256,
    id: preview.value.id, confirmation: preview.value.confirmation};
  const operation = {character_id: preview.source.character_id, revision: preview.source.revision, name: preview.value.name};
  deploymentCommit = operation;
  $('#deployment-dialog-status').textContent = 'Předávám potvrzené nasazení serveru…';
  $('#renew-deployment-preview').hidden = true;
  updateDeploymentControls();
  try {
    // Closing this window does not cancel an authorized durable server job.
    // Always record the response, even if another card has since been selected.
    const job = checkedDeploymentJob(await api(`/api/characters/${encodeURIComponent(operation.character_id)}/deploy`, {
      method: 'POST', body: JSON.stringify(submitted)}), operation.character_id);
    if (job.revision !== operation.revision || typeof job.draft_sha256 === 'string' && job.draft_sha256 !== preview.value.draft_sha256) throw new Error('Server vrátil nasazení jiné revize. Obnov stav této postavy.');
    clearTimeout(deploymentPreviewTimer); deploymentPreview = null;
    const recorded = registerDeploymentJob({...job, draft_sha256: job.draft_sha256 || preview.value.draft_sha256, requested_name: operation.name}, {latest: true, origin: 'commit'});
    if ($('#deployment-dialog').open && current.id === operation.character_id) {
      deploymentDialogJobId = recorded.id;
      $('#deployment-preview-content').hidden = true;
      $('#deployment-dialog-job').hidden = false;
      $('#confirm-deployment').hidden = true;
      $('#deployment-dialog-status').textContent = 'Potvrzené nasazení převzal server.';
      renderDeploymentStatus();
    }
  } catch (error) {
    const message = `Nasazení se nepodařilo potvrdit: ${error.message}`;
    if ($('#deployment-dialog').open && current.id === operation.character_id) $('#deployment-dialog-status').textContent = message;
    else toast(message, true);
    // A lost HTTP response must never cause an automatic second deployment.
    // Reconcile the durable latest job instead, while preserving all draft data.
    try {
      const result = await api(`/api/characters/${encodeURIComponent(operation.character_id)}/deployment`);
      if (result.latest) {
        const job = checkedDeploymentJob(result.latest, operation.character_id);
        registerDeploymentJob(job, {latest: true, origin: 'latest'});
        if (job.revision === operation.revision && job.draft_sha256 === preview.value.draft_sha256
            && $('#deployment-dialog').open && current.id === operation.character_id) {
          deploymentDialogJobId = job.id;
          $('#deployment-preview-content').hidden = true;
          $('#deployment-dialog-job').hidden = false;
          $('#confirm-deployment').hidden = true;
          $('#deployment-dialog-status').textContent = 'Načtený poslední stav nasazení ze serveru:';
          renderDeploymentStatus();
        }
      }
    } catch { /* Keep the original error and offer explicit state refresh. */ }
    clearTimeout(deploymentPreviewTimer); deploymentPreview = null;
    if (!deploymentDialogJobId) $('#renew-deployment-preview').hidden = false;
  } finally {
    if (deploymentCommit === operation) deploymentCommit = null;
    updateDeploymentControls();
  }
}

function generationDraftFingerprint() {
  readForm();
  return JSON.stringify({id: current.id || '', revision: current.revision || 0,
    card: current.card, authoring: current.authoring, appearance: current.appearance});
}

function generationSettings() {
  return {mode: $('#generation-mode').value, model: $('#generation-model').value,
    generate_appearance: $('#generation-appearance').checked, instruction: $('#generation-instruction').value};
}

function generationSourceMatches(source) {
  return $('#generator-dialog').open && source.selection === selectionVersion
    && source.draft === generationDraftFingerprint()
    && source.settings === JSON.stringify(generationSettings());
}

function updateGenerationButtons() {
  const model = $('#generation-model').value;
  const modelAvailable = generationModels.available === true && generationModels.models.some(row => row.id === model);
  const running = !!generationRequest || !!generationValidation;
  $('#generate-story').disabled = !modelAvailable || generationModelsLoading || running;
  // A completed proposal is data, not a new inference request. It remains
  // reviewable/applicable if refreshing the model service temporarily fails.
  $('#accept-generation').disabled = !generationProposal || generationModelsLoading || running;
  $('#refresh-generation-models').disabled = generationModelsLoading;
  $('#generation-model').disabled = generationModelsLoading || generationModels.models.length === 0;
}

function invalidateGeneration(message = '') {
  ++generationVersion;
  generationRequest?.abort(); generationRequest = null;
  generationValidation?.abort(); generationValidation = null;
  generationProposal = null;
  $('#generation-result').hidden = true;
  $('#proposal-edit-fields').disabled = false;
  $('#generation-status').textContent = message;
  updateGenerationButtons();
}

function renderGenerationMode() {
  const creating = $('#generation-mode').value === 'new';
  $('#generation-mode-note').textContent = creating
    ? 'Vznikne nový neuložený návrh z tvého zadání. Současná uložená postava zůstane zachovaná; cílové NPC zvolíš později.'
    : 'Použijí se současné údaje postavy. Návrh může změnit jméno i celý charakter; přiřazení k NPC a uložená revize zůstanou zachované.';
  $('#accept-generation').textContent = creating ? 'Vytvořit návrh nové karty' : 'Převzít celou kartu';
}

async function loadGenerationModels() {
  const ticket = ++generationModelsVersion;
  const previous = $('#generation-model').value || generationPreferredModel;
  generationModelsLoading = true;
  $('#generation-model-status').textContent = 'Načítám modely z AI serveru…';
  updateGenerationButtons();
  try {
    const result = await api('/api/generation-models');
    if (ticket !== generationModelsVersion || !$('#generator-dialog').open) return;
    if (result.available !== true && (generationProposal || generationRequest)) {
      generationModels = {...generationModels, available: false,
        reason: typeof result.reason === 'string' ? result.reason : 'Nabídka modelů není dostupná.'};
      $('#generation-model-status').textContent = generationModels.reason;
      return;
    }
    generationModels = {available: result.available === true, default_model: result.default_model || '',
      reason: typeof result.reason === 'string' ? result.reason : '',
      models: Array.isArray(result.models) ? result.models.filter(row => typeof row.id === 'string' && row.id) : []};
    const select = $('#generation-model');
    const placeholder = el('option', generationModels.models.length ? 'Vyber model pro generování…' : 'Modely nejsou dostupné');
    placeholder.value = '';
    select.replaceChildren(placeholder, ...generationModels.models.map(row => {
      const option = el('option', row.name && row.name !== row.id ? `${row.name} · ${row.id}` : row.id);
      option.value = row.id;
      return option;
    }));
    const advertised = value => generationModels.models.some(row => row.id === value);
    select.value = advertised(previous) ? previous : advertised(generationModels.default_model) ? generationModels.default_model : '';
    if (select.value !== previous) invalidateGeneration(generationProposal || generationRequest
      ? 'Zvolený model se změnil. Vytvoř nový návrh.' : '');
    generationPreferredModel = select.value;
    $('#generation-model-status').textContent = generationModels.available && generationModels.models.length
      ? select.value ? 'Vybraný model se použije pouze pro tento návrh karty.' : 'Vyber dostupný model z nabídky.'
      : generationModels.reason || 'AI server nyní nenabízí dostupný model pro generování.';
  } catch (error) {
    if (ticket !== generationModelsVersion || !$('#generator-dialog').open) return;
    if (generationProposal || generationRequest) {
      generationModels = {...generationModels, available: false, reason: error.message};
      $('#generation-model-status').textContent = error.message;
      return;
    }
    generationModels = {available: false, models: [], default_model: '', reason: error.message};
    const placeholder = el('option', 'Modely nejsou dostupné'); placeholder.value = '';
    $('#generation-model').replaceChildren(placeholder);
    invalidateGeneration();
    $('#generation-model-status').textContent = error.message;
  } finally {
    if (ticket === generationModelsVersion) { generationModelsLoading = false; updateGenerationButtons(); }
  }
}

function openGenerator() {
  if (busy) return;
  readForm();
  invalidateGeneration();
  const hasContent = !!current.id || ['name', 'backstory', 'personality'].some(key => current.card[key]?.trim())
    || authorKeys.some(key => current.authoring[key]?.trim())
    || JSON.stringify(current.appearance) !== JSON.stringify(defaults().appearance);
  $('#generation-mode').value = hasContent ? 'current' : 'new';
  $('#generation-appearance').checked = !hasContent;
  renderGenerationMode();
  $('#generator-dialog').showModal();
  loadGenerationModels();
}

function renderGenerationReview(proposal) {
  $('#proposal-name').value = proposal.profile.name;
  $('#proposal-backstory').value = proposal.profile.backstory;
  $('#proposal-personality').value = proposal.profile.personality;
  $('#proposal-authoring-fields').replaceChildren(...authorKeys.map(key => {
    const label = el('label', authorLabels[key], 'field');
    const input = el(key === 'role' || key === 'faction' || key === 'age' ? 'input' : 'textarea');
    input.id = `proposal-author-${key}`; input.value = proposal.authoring[key] || '';
    input.maxLength = 4096;
    if (input.tagName === 'TEXTAREA') input.rows = key === 'relationships' || key === 'notes' ? 3 : 2;
    label.htmlFor = input.id; label.append(input); return label;
  }));
  const appearance = proposal.appearance;
  const raceName = catalog.races.find(row => row.id === appearance.race)?.name || `Rasa ${appearance.race}`;
  $('#proposal-appearance-summary').textContent = `${raceName} · ${appearance.gender === 1 ? 'žena' : 'muž'} · odstín kůže ${appearance.skin + 1} · obličej ${appearance.face + 1} · účes ${appearance.hair_style + 1} · barva vlasů ${appearance.hair_color + 1} · vousy / doplňky ${appearance.facial_hair + 1}`;
  const gear = Array.isArray(appearance.equipment) ? appearance.equipment : [];
  $('#proposal-equipment').replaceChildren(...(gear.length ? gear.map(item => {
    const label = equipmentById.get(`${item.slot}:${item.item_id}`)?.label || `Předmět #${item.item_id}`;
    const slot = catalog.equipment_slots.find(row => slotId(row) === item.slot);
    return el('li', `${slot ? slotName(slot) : item.slot}: ${label} · ${item.item_id}`);
  }) : [el('li', 'Bez výbavy.')]));
  const selectedModel = generationModels.models.find(row => row.id === proposal.model);
  $('#generation-model-used').textContent = `Model návrhu: ${selectedModel?.name || proposal.model}`;
  $('#generation-suggestions').replaceChildren(...(proposal.suggestions || []).map(item => el('li', item)));
  $('#generation-result').hidden = false;
}

function readGenerationProposal() {
  return {profile: {name: $('#proposal-name').value, backstory: $('#proposal-backstory').value,
    personality: $('#proposal-personality').value},
  authoring: Object.fromEntries(authorKeys.map(key => [key, $(`#proposal-author-${key}`).value])),
  appearance: clone(generationProposal.value.appearance), suggestions: clone(generationProposal.value.suggestions || []),
  model: generationProposal.value.model};
}

async function generateCard() {
  if ($('#generate-story').disabled) return;
  readForm();
  const settings = generationSettings();
  if (settings.mode === 'new' && !settings.instruction.trim()) {
    $('#generation-status').textContent = 'Popiš novou postavu alespoň jednou větou. Jméno může navrhnout model.';
    $('#generation-instruction').focus(); return;
  }
  invalidateGeneration();
  const source = {selection: selectionVersion, draft: generationDraftFingerprint(), settings: JSON.stringify(settings), mode: settings.mode, model: settings.model};
  const version = generationVersion;
  const controller = new AbortController(); generationRequest = controller;
  updateGenerationButtons();
  $('#generation-status').textContent = 'Vybraný model tvoří celou kartu. Generování nebo první spuštění modelu může trvat až tři minuty…';
  const input = settings.mode === 'new' ? defaults() : {card: clone(current.card), authoring: clone(current.authoring), appearance: clone(current.appearance)};
  try {
    const proposal = await api('/api/generate-card', {method: 'POST', signal: controller.signal,
      body: JSON.stringify({...input, instruction: settings.instruction, model: settings.model, generate_appearance: settings.generate_appearance})});
    if (generationRequest !== controller || version !== generationVersion || !generationSourceMatches(source)) return;
    if (proposal?.model !== settings.model || !proposal.profile || !proposal.authoring || !proposal.appearance) throw new Error('Model nevrátil úplný ověřený návrh karty.');
    generationProposal = {source, version, value: proposal};
    renderGenerationReview(proposal);
    $('#generation-status').textContent = 'Celá karta je připravená. Zkontroluj a uprav jednotlivá pole; převzetí ji ještě neuloží.';
  } catch (error) {
    if (generationRequest === controller && version === generationVersion && generationSourceMatches(source)) $('#generation-status').textContent = error.message;
  } finally {
    if (generationRequest === controller) generationRequest = null;
    updateGenerationButtons();
  }
}

async function acceptGeneratedCard() {
  if ($('#accept-generation').disabled || !generationProposal) return;
  const proposalState = generationProposal;
  const source = proposalState.source;
  if (!generationSourceMatches(source) || proposalState.version !== generationVersion) {
    invalidateGeneration('Postava nebo zadání se změnily. Vytvoř nový návrh pro aktuální kartu.'); return;
  }
  const publicProposal = readGenerationProposal();
  const reviewFingerprint = JSON.stringify(publicProposal);
  const controller = new AbortController(); generationValidation = controller;
  $('#proposal-edit-fields').disabled = true;
  updateGenerationButtons();
  $('#generation-status').textContent = 'Ověřuji celou kartu a výbavu…';
  try {
    const verified = await api('/api/validate-generated-card', {method: 'POST', signal: controller.signal, body: JSON.stringify(publicProposal)});
    if (generationValidation !== controller || generationProposal !== proposalState || proposalState.version !== generationVersion || !generationSourceMatches(source)) return;
    if (JSON.stringify(readGenerationProposal()) !== reviewFingerprint) throw new Error('Návrh se během ověřování změnil. Zkontroluj ho a znovu potvrď převzetí.');
    if (verified.model !== source.model || !verified.profile || !verified.authoring || !verified.appearance) throw new Error('Server nevrátil úplnou ověřenou kartu.');
    if (source.mode === 'new' && !canLeave()) return;
    const next = source.mode === 'new' ? defaults() : current;
    next.card.name = verified.profile.name;
    next.card.backstory = verified.profile.backstory;
    next.card.personality = verified.profile.personality;
    next.authoring = Object.fromEntries(authorKeys.map(key => [key, verified.authoring[key] || '']));
    next.appearance = clone(verified.appearance);
    $('#generator-dialog').close();
    if (source.mode === 'new') selectCharacter(next); else renderForm();
    changed();
    toast('Celá karta je převzatá do návrhu. Zkontroluj vzhled a změny ulož tlačítkem Uložit postavu.');
  } catch (error) {
    if (generationValidation === controller && generationProposal === proposalState) $('#generation-status').textContent = error.message;
  } finally {
    if (generationValidation === controller) generationValidation = null;
    $('#proposal-edit-fields').disabled = false;
    updateGenerationButtons();
  }
}

function setupEvents() {
  $('#character-form').addEventListener('submit', event => event.preventDefault());
  $('#character-form').addEventListener('input', event => {
    if (event.target.matches('[data-card],[data-author]')) { readForm(); changed(); }
  });
  $('#character-form').addEventListener('change', event => {
    if (event.target.matches('[data-author]')) { readForm(); changed(); }
  });
  $('#target-select').addEventListener('change', event => {
    const row = (catalog.targets || []).find(row => row.spawn_id === event.target.value && row.eligible === true);
    if (!row) return;
    current.card.spawn_id = row.spawn_id;
    current.card.agent_id = row.agent_id;
    current.card.map_id = row.map_id;
    $('#card-spawn').value = row.spawn_id;
    $('#card-map').value = row.map_id;
    changed();
  });
  $('#appearance-race').addEventListener('change', event => { current.appearance.race = Number(event.target.value); normalizeAppearance(); renderAppearance(); changed(); });
  $$('input[name="gender"]').forEach(input => input.addEventListener('change', () => { current.appearance.gender = Number(input.value); normalizeAppearance(); renderAppearance(); changed(); }));
  $('#randomize-appearance').addEventListener('click', () => {
    for (const field of ['skin', 'face', 'hair_style', 'facial_hair', 'hair_color']) {
      const values = choices(field); current.appearance[field] = values[Math.floor(Math.random() * values.length)] ?? 0;
    }
    normalizeAppearance(); renderAppearance(); changed();
  });
  $('#equipment-search').addEventListener('input', queueEquipmentSearch);
  $('#clear-equipment').addEventListener('click', () => { current.appearance.equipment = []; renderEquipment(); changed(); });
  $('#save-character').addEventListener('click', () => task(save));
  $('#new-character').addEventListener('click', () => { if (canLeave()) { selectCharacter(defaults()); showTab('appearance'); $('#card-name').focus(); } });
  $('#duplicate-character').addEventListener('click', () => {
    if (busy) return;
    readForm(); const copy = clone(current); delete copy.id; delete copy.revision;
    copy.card.name = `${copy.card.name.slice(0, 23)} (kopie)`.trim();
    copy.card.spawn_id = ''; copy.card.agent_id = '';
    selectCharacter(copy); changed(); toast('Kopie je připravená. Před exportem jí přiděl vlastní Spawn ID.');
  });
  $('#character-search').addEventListener('input', renderLibrary);
  $$('.tab').forEach(button => {
    button.addEventListener('click', () => showTab(button.dataset.tab));
    button.addEventListener('keydown', event => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const index = tabs.indexOf(activeTab);
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? 3 : (index + (event.key === 'ArrowLeft' ? -1 : 1) + 4) % 4;
      showTab(tabs[next]); $(`#tab-${tabs[next]}`).focus();
    });
  });
  $('#next-tab').addEventListener('click', () => { const next = tabs[tabs.indexOf(activeTab) + 1]; if (next) showTab(next); });
  for (const [id, path] of [['export-bundle', 'bundle.zip'], ['export-profile', 'profile'], ['export-appearance', 'appearance'], ['export-template', 'template']]) $( `#${id}`).addEventListener('click', () => task(() => exportFile(path)));
  $('#export-draft').addEventListener('click', () => { readForm(); downloadBlob(new Blob([JSON.stringify(current, null, 2) + '\n'], {type: 'application/json'}), 'charakter-navrh.json'); });
  $('#delete-character').addEventListener('click', () => {
    if (!current.id || !window.confirm('Smazat tento uložený návrh z ateliéru? Již exportované soubory ani herní NPC se nezmění.')) return;
    task(async () => {
      await api(`/api/characters/${current.id}?revision=${current.revision}`, {method: 'DELETE'});
      characters = characters.filter(item => item.id !== current.id);
      selectCharacter(characters[0] || defaults()); toast('Návrh byl smazaný.');
    });
  });
  $('#import-profile').addEventListener('click', () => { if (canLeave()) $('#import-file').click(); });
  $('#import-file').addEventListener('change', event => {
    const file = event.target.files[0]; event.target.value = '';
    if (!file) return;
    task(async () => {
      if (file.size > 65536) throw new Error('Importovaný návrh může mít nejvýše 64 KiB.');
      const text = await file.text();
      let draftFile = false;
      try { const value = JSON.parse(text); draftFile = !!(value?.card && value?.appearance); }
      catch { throw new Error('Soubor neobsahuje platný JSON.'); }
      if (!draftFile && file.size > 16384) throw new Error('Nativní karta NPC může mít nejvýše 16 KiB.');
      // Native uint64 IDs must reach Python unchanged; never parse/re-stringify in JS.
      const doc = await api(draftFile ? '/api/import-draft' : '/api/import-profile', {method: 'POST', body: text});
      characters.unshift(doc); selectCharacter(doc); toast('Karta byla importovaná do ateliéru.');
    });
  });
  for (const id of ['open-generator', 'open-generator-header']) $(`#${id}`).addEventListener('click', openGenerator);
  $('#refresh-generation-models').addEventListener('click', loadGenerationModels);
  $('#generation-model').addEventListener('change', () => {
    generationPreferredModel = $('#generation-model').value;
    invalidateGeneration('Zvolený model se změnil. Vytvoř návrh s vybraným modelem.');
  });
  $('#generation-mode').addEventListener('change', () => {
    $('#generation-appearance').checked = $('#generation-mode').value === 'new';
    renderGenerationMode(); invalidateGeneration('Režim návrhu se změnil. Vytvoř nový návrh.');
  });
  $('#generation-appearance').addEventListener('change', () => invalidateGeneration('Volba vzhledu se změnila. Vytvoř nový návrh.'));
  $('#generation-instruction').addEventListener('input', () => invalidateGeneration());
  $('#generate-story').addEventListener('click', generateCard);
  $('#accept-generation').addEventListener('click', acceptGeneratedCard);
  $('#generator-dialog').addEventListener('close', () => {
    ++generationModelsVersion; generationModelsLoading = false; invalidateGeneration();
  });
  for (const id of ['deploy-character-header', 'deploy-character-export']) $(`#${id}`).addEventListener('click', openDeploymentPreview);
  $('#renew-deployment-preview').addEventListener('click', openDeploymentPreview);
  $('#confirm-deployment').addEventListener('click', confirmDeployment);
  for (const id of ['deployment-status-refresh', 'deployment-dialog-refresh']) $(`#${id}`).addEventListener('click', () => {
    loadDeploymentCapabilities(); loadCharacterDeployment({resume: true});
  });
  $('#deployment-dialog').addEventListener('close', () => {
    invalidateDeploymentPreview(); deploymentDialogJobId = '';
  });
  $('#rotate-left').addEventListener('click', () => preview?.rotate?.(-0.3));
  $('#rotate-right').addEventListener('click', () => preview?.rotate?.(0.3));
  window.addEventListener('beforeunload', event => { if (dirty) { event.preventDefault(); event.returnValue = ''; } });
}

function setModelStatus(status) {
  if (typeof status === 'string') status = {state: 'loading', message: status};
  const ready = status.state === 'ready';
  $('#model-fallback').hidden = ready;
  $('#model-status').textContent = status.message || 'Náhled postavy';
  $('#model-status-detail').textContent = status.detail || 'Parametry vzhledu jsou součástí exportované karty.';
  $('#preview-render-note').textContent = ready ? (status.detail || 'Původní model 3.3.5a · statická póza. Výbavu ověř ve hře.') : '';
}

async function init() {
  setupEvents();
  const observer = new URL(location.href); observer.port = '9091'; observer.pathname = '/'; observer.search = ''; observer.hash = '';
  $('#observer-link').href = observer.href;
  try {
    const session = await api('/api/session'); csrf = session.csrf_token;
    const results = await Promise.all([api('/api/catalog'), api('/api/characters')]);
    catalog = results[0]; characters = results[1].characters;
    indexEquipment();
    $('#source-list').replaceChildren(...catalog.source_profiles.map(source => {
      const button = el('button', `＋ ${source.card.name}`, 'text-button');
      button.addEventListener('click', () => {
        if (!canLeave()) return;
        selectCharacter({...defaults(), card: clone(source.card), appearance: clone(source.appearance)}); changed();
        toast('Načtená karta z projektu. Vzhled můžeš upravit ve vlastním návrhu.');
      });
      return button;
    }));
    if (characters.length) selectCharacter(characters[0]);
    else if (catalog.source_profiles.length) {
      const source = catalog.source_profiles[0];
      selectCharacter({...defaults(), card: clone(source.card), appearance: clone(source.appearance)});
    } else { normalizeAppearance(); renderForm(); renderLibrary(); }
    loadDeploymentCapabilities();
    try {
      const module = await import('/static/model-preview.js?v=character-controller-20261128-1');
      preview = await module.createCharacterPreview($('#model-preview'), {onStatus: setModelStatus});
      previewKey = ''; renderSummary();
    } catch {
      setModelStatus({state: 'unavailable', message: '3D náhled není připravený.', detail: 'Vzhled lze upravit a exportovat. Herní data náhledu zatím nejsou dostupná.'});
    }
  } catch (error) {
    $('#global-error').textContent = error.message; $('#global-error').hidden = false;
    renderForm(); renderLibrary(); $('#save-character').disabled = true;
  }
}

init();
