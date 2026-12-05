/* 0.5.0: карточка абонента, готовность к запуску, настройки (реквизиты, группы, резервные копии). */
(function () {
  const post = (u, b, m) => api(u, {method: m || 'POST', body: JSON.stringify(b || {})});
  const origModal = window.modal;
  window.modal = function () { const c = $('modal').querySelector('.modal-card'); if (c) c.classList.remove('wide'); return origModal.apply(this, arguments); };
  const canEdit = () => currentUser && ['admin', 'operator'].includes(currentUser.role);
  const sizeFmt = (n) => (n / 1048576).toFixed(1) + ' МБ';

  /* ---------- карточка абонента ---------- */
  async function openCard(id) {
    let d;
    try { d = await api('/api/ext/subscribers/' + id + '/card'); } catch (e) { return notify(e.message, true); }
    const s = d.subscriber, st = d.settings, sv = d.service, nm = d.numbers;
    const neg = Number(d.balance) < 0;
    const kpi = (l, v, cls) => `<div class="mini-kpi"><span>${l}</span><b class="${cls || ''}">${v}</b></div>`;
    const head = `<div class="card-head"><div><div class="card-name">${esc(s.full_name)}</div><div class="muted">л/с ${esc(s.account_no)} · договор ${esc(s.contract_no || '—')} · ${esc(s.phone || 'нет телефона')}</div><div class="muted">${esc(s.address || '')}</div></div><span class="badge ${s.status === 'active' ? 'green' : s.status === 'suspended' ? 'red' : 'gray'}">${esc(s.status)}</span></div>
      <div class="mini-kpis">${kpi('Баланс', money(d.balance), neg ? 'negative' : 'positive')}${kpi('Тариф', sv ? esc(sv.tariff) : '—')}${kpi('Абонплата за период', nm ? money(nm.cycle_amount) : '—')}${kpi('Хватит до', nm && nm.enough_until ? esc(nm.enough_until) : '—')}${kpi('Рекомендуемый платёж', nm ? money(nm.recommended) : '—', nm && Number(nm.recommended) > 0 ? 'negative' : '')}${kpi('Сессия', d.session ? '<span class="positive">ОНЛАЙН</span><small> с ' + new Date(d.session.started_at).toLocaleString('ru-RU') + '</small>' : '<span class="negative">офлайн</span>')}${kpi('Логин / IP', sv ? esc(sv.pppoe_username || '—') + '<small> ' + esc(sv.ip || '') + '</small>' : '—')}</div>`;
    const dis = canEdit() ? '' : 'disabled';
    const form = `<form id="card-form"><h4>Настройки учётной записи</h4><div class="form-grid">
      <div class="field"><label>Порог предупреждения, UZS (долг)</label><input name="warn_threshold" type="number" min="0" step="1" value="${esc(st.warn_threshold)}" ${dis}></div>
      <div class="field"><label>Порог отключения, UZS (пусто = общий)</label><input name="disconnect_threshold" type="number" min="0" step="1" value="${esc(st.disconnect_threshold)}" ${dis}></div>
      <div class="field"><label>Безлимит (не отключать) до даты</label><input name="unlimited_until" type="date" value="${esc(st.unlimited_until)}" ${dis}></div>
      <div class="field"><label>Скидка на абонплату, %</label><input name="discount_percent" type="number" min="0" max="100" step="0.5" value="${esc(st.discount_percent)}" ${dis}></div>
      <div class="field"><label>Группа</label><select name="group_id" ${dis}><option value="">—</option>${d.groups.map(g => `<option value="${g.id}" ${st.group_id === g.id ? 'selected' : ''}>${esc(g.name)}</option>`).join('')}</select></div>
      <div class="field"><label>&nbsp;</label><label class="check"><input type="checkbox" name="never_disconnect" ${st.never_disconnect ? 'checked' : ''} ${dis}> Никогда не отключать за долг</label></div>
      <div class="field full-row"><label>Заметка</label><textarea name="note" ${dis}>${esc(st.note)}</textarea></div></div>
      ${canEdit() ? '<div class="form-actions"><button class="btn primary" type="submit">Сохранить настройки</button></div>' : ''}</form>`;
    const eq = `<h4>Оборудование абонента</h4>${d.equipment.length ? table(d.equipment.map(e => [esc(e.kind), esc(e.model), esc(e.serial), esc(e.mac), esc(e.status), canEdit() ? `<button class="link-btn" data-eq-del="${e.id}">Удалить</button>` : '']), ['Тип', 'Модель', 'Серийный №', 'MAC', 'Статус', '']) : '<div class="empty-state">Оборудование не записано</div>'}${canEdit() ? '<div class="form-actions"><button class="btn" id="eq-add">＋ Добавить оборудование</button></div>' : ''}`;
    const month = new Date().toISOString().slice(0, 7);
    const docs = `<h4>Документы и операции</h4><div class="doc-links"><a class="btn" target="_blank" href="/api/ext/documents/contract/${id}">Договор</a><a class="btn" target="_blank" href="/api/ext/documents/act/${id}?month=${month}">Акт за месяц</a><a class="btn" target="_blank" href="/api/ext/documents/invoice/${id}">Счёт на оплату</a><button class="btn" id="card-ops">История операций</button>${canEdit() ? '<button class="btn" id="card-pay">Принять оплату</button>' : ''}</div>`;
    modal('Карточка абонента', head + form + eq + docs);
    $('modal').querySelector('.modal-card').classList.add('wide');
    const f = $('card-form');
    f.onsubmit = async (ev) => {
      ev.preventDefault();
      const g = (k) => f.elements[k].value;
      try {
        await post('/api/ext/subscribers/' + id + '/settings', {warn_threshold: g('warn_threshold'), disconnect_threshold: g('disconnect_threshold'), unlimited_until: g('unlimited_until'),
          discount_percent: g('discount_percent') || 0, group_id: g('group_id'), never_disconnect: f.elements.never_disconnect.checked, note: g('note')}, 'PUT');
        notify('Настройки абонента сохранены'); window.openCard(id);
      } catch (e) { notify(e.message, true); }
    };
    document.querySelectorAll('[data-eq-del]').forEach(b => b.onclick = async () => { if (confirm('Удалить запись об оборудовании?')) { await api('/api/ext/equipment/' + b.dataset.eqDel, {method: 'DELETE'}); window.openCard(id); } });
    const add = $('eq-add');
    if (add) add.onclick = () => {
      modal('Оборудование', `<form><div class="form-grid">${field('Тип (ONU, роутер, STB…)', 'kind', 'text', true)}${field('Модель', 'model')}${field('Серийный номер', 'serial')}${field('MAC', 'mac')}${field('Статус', 'status', 'text', false, 'placeholder="выдано"')}${field('Комментарий', 'comment')}</div>${formButtons()}</form>`,
        async (fd) => { await post('/api/ext/subscribers/' + id + '/equipment', Object.fromEntries(fd.entries())); notify('Оборудование добавлено'); setTimeout(() => window.openCard(id), 0); });
    };
    if ($('card-ops')) $('card-ops').onclick = () => subscriberDetails(id);
    if ($('card-pay')) $('card-pay').onclick = () => { closeModal(); $('add-payment').click(); };
  }
  window.openCard = openCard;
  document.addEventListener('click', (e) => { const b = e.target.closest('[data-card]'); if (b) window.openCard(b.dataset.card); });

  /* ---------- готовность к запуску (панель обзора) ---------- */
  const GO = {tariffs: 'tariffs', pools: 'pools', routers: 'routers', radius: 'radius', billing: 'billing', paygw: 'paygw', settings: 'settings', subscribers: 'subscribers'};
  async function loadReadiness() {
    const box = $('setup-check'); if (!box) return;
    try {
      const d = await api('/api/ext/readiness');
      const pct = Math.round(100 * d.done / d.total);
      box.innerHTML = `<div class="panel-head"><div><h3>Готовность к подключению абонентов</h3><p class="muted">Выполнено ${d.done} из ${d.total}</p></div><div class="progress"><i style="width:${pct}%"></i></div></div>
        <div class="check-grid">${d.items.map(i => `<div class="check-item ${i.ok ? 'ok' : 'todo'}"><span class="dot">${i.ok ? '✓' : '!'}</span><div><b>${esc(i.title)}</b>${i.ok ? '' : `<div class="secondary-cell">${esc(i.hint)} <button class="link-btn" data-go="${GO[i.where] || 'dashboard'}">Перейти</button></div>`}</div></div>`).join('')}</div>`;
      box.querySelectorAll('[data-go]').forEach(b => b.onclick = () => openView(b.dataset.go));
    } catch (e) { box.innerHTML = ''; }
  }
  const origDash = window.loadDashboard;
  window.loadDashboard = async function () { const r = await origDash.apply(this, arguments); loadReadiness(); return r; };


  /* ---------- настройки NAS (как в Carbon) ---------- */
  async function editNas(id) {
    let list;
    try { list = await api('/api/ext/nas'); } catch (e) { return notify(e.message, true); }
    const n = list.items.find(x => String(x.id) === String(id)); if (!n) return;
    const chk = (name, label, v) => `<div class="field"><label class="check"><input type="checkbox" name="${name}" ${v ? 'checked' : ''}> ${label}</label></div>`;
    modal('Настройки NAS: ' + n.name, `<form id="nas-form"><div class="form-grid">
      ${field('Название', 'name', 'text', true, 'value="' + esc(n.name) + '"')}
      ${field('IP-адрес управления (API)', 'host', 'text', true, 'value="' + esc(n.host) + '"')}
      ${field('NAS IP (адрес, с которого роутер шлёт RADIUS)', 'nas_ip', 'text', true, 'value="' + esc(n.nas_ip) + '"')}
      ${field('Порт API', 'api_port', 'number', true, 'value="' + n.api_port + '"')}
      <div class="field full-row"><label>RADIUS secret ${n.secret_len ? '(задан, ' + n.secret_len + ' симв.)' : '(не задан)'}</label>
        <div class="inline-row"><input name="radius_secret" id="nas-secret" type="text" autocomplete="off" placeholder="оставьте пустым, чтобы не менять">
        <button type="button" class="btn" id="nas-show">Показать текущий</button><button type="button" class="btn" id="nas-gen">Сгенерировать новый</button></div>
        <small class="muted">8–128 символов: латиница, цифры и . _ ~ ! @ % ^ * + = : / - (без пробелов, кавычек и $). После смены тот же секрет нужно указать на MikroTik.</small></div>
      <div class="field full-row"><pre id="nas-cmd" class="cmd hidden"></pre></div>
      ${field('CoA порт (отключение/смена скорости)', 'coa_port', 'number', true, 'min="1" max="65535" value="' + n.coa_port + '"')}
      ${field('Интерфейсы PPPoE (справочно)', 'ppp_interfaces', 'text', false, 'value="' + esc(n.ppp_interfaces) + '"')}
      ${chk('enabled', 'В эксплуатации', n.enabled)}
      ${chk('radius_sync', 'Синхронизировать пользователей на этом NAS', n.radius_sync)}
      <div class="field full-row"><label>Заметка</label><input name="note" value="${esc(n.note)}"></div></div>
      <div class="payment-note">IP RADIUS-сервера (для роутера): <b>${esc(list.radius_server_ip || 'не задан')}</b> · услуг на этом NAS: ${n.services}</div>
      <div class="form-actions"><button type="button" class="btn" onclick="document.getElementById('modal').classList.add('hidden')">Отмена</button><button class="btn primary" type="submit">Сохранить</button></div></form>`);
    const f = $('nas-form'); let generate = false;
    const showCmd = async () => {
      try {
        const d = await api('/api/ext/nas/' + id + '/secret');
        $('nas-secret').value = d.secret;
        if (d.mikrotik_command) { const pre = $('nas-cmd'); pre.textContent = d.mikrotik_command; pre.classList.remove('hidden'); }
      } catch (e) { notify(e.message, true); }
    };
    $('nas-show').onclick = showCmd;
    $('nas-gen').onclick = () => { if (confirm('Будет создан новый случайный секрет. Роутер перестанет получать ответы, пока вы не пропишете такой же секрет на MikroTik. Продолжить?')) { generate = true; $('nas-secret').value = ''; $('nas-secret').placeholder = 'будет сгенерирован при сохранении'; } };
    f.onsubmit = async (ev) => {
      ev.preventDefault();
      const g = (k) => f.elements[k].value;
      const body = {name: g('name'), host: g('host'), nas_ip: g('nas_ip'), api_port: Number(g('api_port')), coa_port: Number(g('coa_port')), ppp_interfaces: g('ppp_interfaces'), note: g('note'),
        enabled: f.elements.enabled.checked, radius_sync: f.elements.radius_sync.checked};
      if (generate) body.generate_secret = true; else if (g('radius_secret')) body.radius_secret = g('radius_secret');
      try {
        const r = await post('/api/ext/nas/' + id, body, 'PUT');
        closeModal();
        notify('Сохранено' + (r.secret_changed ? '. Секрет изменён: FreeRADIUS перечитает клиентов' + (r.reload_requested ? ' (перезапуск запрошен)' : ' — перезапустите службу вручную') : ''));
        if (r.secret_changed) { loadRouters(); setTimeout(() => editNas(id).then(() => showCmd()), 50); } else loadRouters();
      } catch (e) { notify(e.message, true); }
    };
  }
  document.addEventListener('click', (e) => { const b = e.target.closest('[data-nas-edit]'); if (b) editNas(b.dataset.nasEdit); });

  /* ---------- настройки ---------- */
  const nav = document.querySelector('[data-view="settings"]');
  async function loadSettings() {
    try {
      const [c, g, b] = await Promise.all([api('/api/ext/company'), api('/api/ext/groups'), api('/api/ext/backups')]);
      const F = (label, name, full) => `<div class="field ${full ? 'full-row' : ''}"><label>${label}</label><input name="${name}" value="${esc(c[name])}"></div>`;
      $('settings-company').innerHTML = `<form id="company-form"><div class="form-grid">${F('Название компании', 'company_name')}${F('Юридическое название', 'legal_name')}${F('ИНН', 'tax_id')}${F('Телефон', 'phone')}${F('Адрес', 'address', 1)}${F('Руководитель (для договоров)', 'director')}${F('Подпись на квитанции', 'receipt_footer')}
        <div class="field full-row"><label>Банковские реквизиты</label><textarea name="bank_details">${esc(c.bank_details)}</textarea></div>
        <div class="field full-row"><label>Шаблон договора (пусто = стандартный). Подстановки: {full_name} {address} {phone} {contract_no} {account_no} {tariff} {price} {download} {upload} {date} {legal_name} {director} {tax_id} {company_address} {company_phone} {bank_details}</label><textarea name="contract_template" style="min-height:160px">${esc(c.contract_template)}</textarea></div></div>
        <div class="form-actions"><button type="button" class="btn" id="tpl-default">Подставить стандартный шаблон</button><button class="btn primary" type="submit">Сохранить</button></div></form>`;
      $('tpl-default').onclick = () => { document.querySelector('#company-form [name=contract_template]').value = c.contract_template_default; };
      $('company-form').onsubmit = async (e) => { e.preventDefault(); try { await post('/api/ext/company', Object.fromEntries(new FormData(e.target).entries()), 'PUT'); notify('Реквизиты сохранены'); } catch (er) { notify(er.message, true); } };
      $('settings-groups').innerHTML = table(g.map(x => [esc(x.name), x.members, `<button class="link-btn" data-gdel="${x.id}">Удалить</button>`]), ['Группа', 'Абонентов', '']) + '<div class="form-actions"><button class="btn" id="group-add">＋ Новая группа</button></div>';
      $('group-add').onclick = () => modal('Новая группа', `<form>${field('Название', 'name', 'text', true)}${field('Комментарий', 'comment')}${formButtons()}</form>`, async (fd) => { await post('/api/ext/groups', Object.fromEntries(fd.entries())); notify('Группа создана'); loadSettings(); });
      document.querySelectorAll('[data-gdel]').forEach(x => x.onclick = async () => { if (confirm('Удалить группу? Абоненты останутся без группы.')) { await api('/api/ext/groups/' + x.dataset.gdel, {method: 'DELETE'}); loadSettings(); } });
      $('settings-backups').innerHTML = `<div class="payment-note">Копии хранятся на сервере в <b>${esc(b.dir)}</b> (последние 30). Скачайте свежую копию на другой компьютер.</div>` +
        table(b.items.map(x => [esc(x.name), sizeFmt(x.size), new Date(x.created_at).toLocaleString('ru-RU'), `<a class="link-btn" href="/api/ext/backups/${encodeURIComponent(x.name)}">Скачать</a>`]), ['Файл', 'Размер', 'Создана', '']) +
        '<div class="form-actions"><button class="btn primary" id="backup-now">Создать копию базы сейчас</button></div>';
      $('backup-now').onclick = async () => { $('backup-now').disabled = true; try { const r = await post('/api/ext/backups'); notify('Копия создана: ' + r.name); } catch (e) { notify(e.message, true); } loadSettings(); };
    } catch (e) { notify(e.message, true); }
  }
  if (nav) nav.addEventListener('click', () => setTimeout(() => { $('view-title').textContent = 'Настройки'; loadSettings(); }, 0));
})();
