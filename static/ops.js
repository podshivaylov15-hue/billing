/* 0.8.0: услуги в карточке, смена тарифа, заморозка, режимы начислений, импорт и параллельная работа с Carbon. */
(function () {
  const post = (u, b, m) => api(u, {method: m || 'POST', body: JSON.stringify(b || {})});
  const canEdit = () => currentUser && ['admin', 'operator'].includes(currentUser.role);
  const isAdmin = () => currentUser && currentUser.role === 'admin';
  const fmtBytes = (n) => n > 1073741824 ? (n / 1073741824).toFixed(2) + ' ГБ' : n > 1048576 ? (n / 1048576).toFixed(1) + ' МБ' : (n / 1024).toFixed(0) + ' КБ';
  const fmtDur = (s) => { s = Number(s || 0); const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60); return (d ? d + 'д ' : '') + h + 'ч ' + m + 'м'; };
  const dt = (v) => v ? new Date(v).toLocaleString('ru-RU') : '—';
  const STATUS = {active: ['green', 'АКТИВНА'], frozen: ['gray', 'ЗАМОРОЖЕНА'], suspended: ['red', 'ПРИОСТАНОВЛЕНА'], closed: ['gray', 'ЗАКРЫТА']};

  /* ================= карточка: вкладки ================= */
  const baseCard = window.openCard;
  window.openCard = async function (id) {
    await baseCard(id);
    const body = $('modal-body'), kp = body.querySelector('.mini-kpis');
    if (!kp) return;
    const rest = []; for (let n = kp.nextSibling; n; n = n.nextSibling) rest.push(n);
    const bar = document.createElement('div'); bar.className = 'tabbar';
    const names = [['prof', 'Профиль и паспорт'], ['main', 'Настройки и документы'], ['svc', 'Услуги и тариф'], ['pay', 'Оплата и калькулятор'], ['cyc', 'Начисления'], ['ses', 'Сессии'], ['diag', 'Диагностика']];
    const panes = {};
    names.forEach(([k, t]) => { const b = document.createElement('button'); b.type = 'button'; b.className = 'tab'; b.dataset.tab = k; b.textContent = t; bar.appendChild(b);
      const p = document.createElement('div'); p.className = 'pane hidden'; p.dataset.pane = k; panes[k] = p; });
    rest.forEach(n => panes.main.appendChild(n));
    kp.after(bar); let prev = bar; names.forEach(([k]) => { prev.after(panes[k]); prev = panes[k]; });
    const loaded = {};
    const show = async (k) => {
      bar.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === k));
      Object.keys(panes).forEach(x => panes[x].classList.toggle('hidden', x !== k));
      if (loaded[k] || k === 'main') return; loaded[k] = true;
      try { if (k === 'pay') await renderPay(id, panes.pay); if (k === 'prof') await renderProfile(id, panes.prof); if (k === 'diag') await renderDiag(id, panes.diag); if (k === 'svc') await renderServices(id, panes.svc); if (k === 'cyc') await renderCycles(id, panes.cyc); if (k === 'ses') await renderSessions(id, panes.ses); }
      catch (e) { panes[k].innerHTML = '<div class="empty-state">' + esc(e.message) + '</div>'; }
    };
    bar.onclick = (e) => { const b = e.target.closest('.tab'); if (b) show(b.dataset.tab); };
    show(sessionStorageTab(id));
  };
  function sessionStorageTab(id) { try { const t = sessionStorage.getItem('cardtab'); sessionStorage.removeItem('cardtab'); return t || 'prof'; } catch (e) { return 'prof'; } }
  const reopen = (id, tab) => { try { sessionStorage.setItem('cardtab', tab); } catch (e) {} setTimeout(() => window.openCard(id), 0); };

  async function renderProfile(id, pane) {
    const p = await api('/api/ops/subscribers/' + id + '/profile');
    const dis = canEdit() ? '' : 'disabled';
    const F = (label, name, type, extra, full) => `<div class="field ${full ? 'full-row' : ''}"><label>${label}</label><input name="${name}" type="${type || 'text'}" value="${esc(p[name])}" ${extra || ''} ${dis}></div>`;
    pane.innerHTML = `<form id="prof-form"><h4>Основное</h4><div class="form-grid">${F('ФИО / название', 'full_name', 'text', 'required', true)}
      <div class="field"><label>Тип</label><select name="subscriber_type" ${dis}><option value="individual" ${p.subscriber_type === 'business' ? '' : 'selected'}>Физическое лицо</option><option value="business" ${p.subscriber_type === 'business' ? 'selected' : ''}>Юридическое лицо</option></select></div>
      ${F('Договор №', 'contract_no')}${F('Телефон', 'phone')}${F('Телефон 2', 'phone2')}${F('Email', 'email')}${F('Дата рождения', 'birth_date', 'date')}
      ${F('Адрес подключения', 'address', 'text', '', true)}${F('Адрес прописки', 'registration_address', 'text', '', true)}</div>
      <h4>Паспорт</h4><div class="form-grid">${F('Серия и номер паспорта', 'passport', 'text', 'placeholder="AA1234567"')}${F('ПИНФЛ (14 цифр)', 'pinfl', 'text', 'maxlength="14" inputmode="numeric"')}
      ${F('Кем выдан', 'passport_issued_by', 'text', '', true)}${F('Дата выдачи', 'passport_issued_on', 'date')}${F('Код подразделения', 'passport_dept_code')}</div>
      <div class="field full-row"><label>Комментарий</label><textarea name="comment" ${dis}>${esc(p.comment)}</textarea></div>
      <div class="payment-note">Номер паспорта и ПИНФЛ хранятся в базе зашифрованными; их просмотр записывается в журнал аудита. Данные подставляются в договор: {passport} {passport_issued_by} {passport_issued_on} {pinfl} {birth_date}.</div>
      ${canEdit() ? '<div class="form-actions"><button class="btn primary" type="submit">Сохранить профиль</button></div>' : ''}</form>`;
    $('prof-form').onsubmit = async (e) => { e.preventDefault(); try { await post('/api/ops/subscribers/' + id + '/profile', Object.fromEntries(new FormData(e.target).entries()), 'PUT'); notify('Профиль сохранён'); } catch (er) { notify(er.message, true); } };
  }

  async function renderDiag(id, pane) {
    const d = await api('/api/ops/subscribers/' + id + '/diag');
    const ico = {ok: '✓', warn: '!', bad: '✗', info: 'i'}, cls = {ok: 'ok', warn: 'todo', bad: 'todo', info: 'ok'};
    pane.innerHTML = d.items.map(it => `<div class="svc-card"><div class="svc-top"><div class="svc-title">${esc(it.login || 'без логина')} <span class="muted">· состояние: ${({active: 'доступ открыт', blocked: 'заблокирован за долг', rejected: 'отказ (не активна)'})[it.state] || esc(it.state)}</span></div></div>
      <div class="check-grid" style="margin-top:10px">${it.checks.map(c => `<div class="check-item ${cls[c.level]}"><span class="dot">${ico[c.level]}</span><div><b>${esc(c.title)}</b>${c.hint ? `<div class="secondary-cell">${esc(c.hint)}</div>` : ''}</div></div>`).join('')}</div>
      ${it.can_start_period && canEdit() ? `<div class="form-actions"><button class="btn primary" data-start="${it.service_id}">Начать период сегодня</button></div>` : ''}
      ${it.suggest_allow_list && isAdmin() ? `<div class="form-actions"><button class="btn primary" data-allow="${esc(it.suggest_allow_list)}">Задать address-list «${esc(it.suggest_allow_list)}» и применить</button></div>` : ''}
      ${it.radreply ? `<h5>Что отправляем роутеру (radreply)</h5>${table(it.radreply.map(r => [esc(r.attribute), esc(r.op), esc(r.value)]), ['Атрибут', 'Оп.', 'Значение'])}` : ''}
      ${it.postauth && it.postauth.length ? `<h5>Последние авторизации</h5>${table(it.postauth.map(r => [dt(r.at), esc(r.reply), esc(r.mac)]), ['Время', 'Ответ', 'MAC'])}` : ''}
      ${it.accounting && it.accounting.length ? `<h5>Accounting (всего записей в базе: ${it.accounting_total})</h5>${table(it.accounting.map(r => [dt(r.start), r.stop ? dt(r.stop) : '<span class="badge green">ОНЛАЙН</span>', esc(r.ip), esc(r.nas), fmtBytes(r.in) + ' / ' + fmtBytes(r.out), esc(r.cause)]), ['Начало', 'Конец', 'IP', 'NAS', 'Трафик', 'Причина'])}` : ''}
      ${it.commands ? `<h5>Проверка на MikroTik (скопируйте в терминал)</h5><pre class="cmd">${esc(it.commands.join('\n'))}</pre>` : ''}</div>`).join('') || '<div class="empty-state">У абонента нет услуг</div>';
    pane.querySelectorAll('[data-start]').forEach(b => b.onclick = async () => { try { const r = await post('/api/ops/services/' + b.dataset.start + '/start-period'); notify(r.message, r.awaiting > 0); reopen(id, 'diag'); } catch (e) { notify(e.message, true); } });
    pane.querySelectorAll('[data-allow]').forEach(b => b.onclick = async () => { try { await post('/api/ops/diag/allow-list', {name: b.dataset.allow}); notify('Список задан, синхронизация выполнена. Переподключите абонента.'); loadedReset(id); } catch (e) { notify(e.message, true); } });
  }
  const loadedReset = (id) => reopen(id, 'diag');

  async function renderPay(id, pane) {
    let methods = []; try { methods = await api('/api/payments/methods'); } catch (e) {}
    let c; try { c = await api('/api/ops/subscribers/' + id + '/calc?days=30'); } catch (e) { pane.innerHTML = '<div class="empty-state">' + esc(e.message) + '</div>'; return; }
    pane.innerHTML = `<div class="mini-kpis"><div class="mini-kpi"><span>Абонплата (30 дней)</span><b>${money(c.price)}</b></div><div class="mini-kpi"><span>В день</span><b>${money(c.per_day)}</b></div><div class="mini-kpi"><span>Баланс</span><b class="${Number(c.balance) < 0 ? 'negative' : 'positive'}">${money(c.balance)}</b></div></div>
      <h4>Калькулятор: сколько заплатить за N дней, считая с момента оплаты</h4>
      <div class="svc-actions">${[7, 10, 15, 30, 60, 90].map(n => `<button class="btn ${n === 30 ? 'primary' : ''}" data-days="${n}">${n} дн.</button>`).join('')}
        <input id="calc-days" type="number" min="1" max="366" placeholder="свои дни" style="width:110px"><button class="btn" id="calc-go">Рассчитать</button></div>
      <div id="calc-out" class="step-box"></div>
      <h4>На сколько дней хватит суммы</h4>
      <div class="svc-actions"><input id="calc-amount" type="number" min="1" step="1" placeholder="сумма, UZS" style="width:160px"><button class="btn" id="calc-amount-go">Узнать срок</button></div><div id="calc-out2" class="muted" style="margin:6px 0 16px"></div>
      ${canEdit() ? `<h4>Принять оплату</h4><form id="pay-form"><div class="form-grid">${field('Сумма, UZS', 'amount', 'number', true, 'min="1" step="1"')}
        <div class="field"><label>Способ оплаты</label><select name="method">${methods.map(m => `<option value="${esc(m.code)}">${esc(m.title)}</option>`).join('')}</select></div>${field('Дата оплаты (пусто = сегодня)', 'paid_on', 'date', false, 'max="' + new Date().toISOString().slice(0, 10) + '"')}${field('Комментарий', 'description')}</div>
        <div class="form-actions"><button class="btn primary" type="submit">Принять оплату</button></div></form>
      <h4>Ручная корректировка баланса</h4><form id="adj-form"><div class="form-grid"><div class="field"><label>Действие</label><select name="mode"><option value="add">Пополнить на сумму</option><option value="sub">Списать сумму</option><option value="set">Установить баланс равным</option></select></div>
        ${field('Сумма, UZS', 'amount', 'number', true, 'step="1"')}<div class="field full-row"><label>Основание (обязательно, пишется в журнал)</label><input name="reason" required minlength="3" placeholder="например: перерасчёт за простой / перенос остатка из Carbon"></div></div>
        <div class="form-actions"><button class="btn" type="submit">Применить корректировку</button></div></form>` : ''}`;
    const show = (d) => { $('calc-out').innerHTML = `<b>${d.days} дн.</b> до <b>${esc(d.until)}</b><br>Стоимость периода: <b>${money(d.cost)}</b> · учтён баланс ${money(d.balance)}<br>К оплате: <b class="${Number(d.to_pay) > 0 ? 'negative' : 'positive'}">${money(d.to_pay)}</b>${Number(d.to_pay) > 0 ? ` <span class="muted">(с округлением до 1000: ${money(d.to_pay_rounded)})</span> <button class="btn" id="calc-use">Подставить в оплату</button>` : ' — доплата не нужна'}`;
      const u = $('calc-use'); if (u) u.onclick = () => { const f = $('pay-form'); if (f) f.elements.amount.value = Math.round(Number(d.to_pay_rounded)); }; };
    const run = async (n) => { try { show(await api('/api/ops/subscribers/' + id + '/calc?days=' + n)); } catch (e) { $('calc-out').textContent = e.message; } };
    pane.querySelectorAll('[data-days]').forEach(b => b.onclick = () => run(b.dataset.days));
    $('calc-go').onclick = () => run($('calc-days').value || 30);
    $('calc-amount-go').onclick = async () => { try { const d = await api('/api/ops/subscribers/' + id + '/calc?amount=' + encodeURIComponent($('calc-amount').value || 0)); $('calc-out2').innerHTML = `С учётом баланса хватит на <b>${d.covers_days} дн.</b>, до <b>${esc(d.covers_until)}</b>`; } catch (e) { $('calc-out2').textContent = e.message; } };
    show(c);
    const af = $('adj-form');
    if (af) af.onsubmit = async (e) => { e.preventDefault(); const f = e.target; const word = {add: 'пополнить на', sub: 'списать', set: 'установить баланс'}[f.elements.mode.value];
      if (!confirm('Подтвердите: ' + word + ' ' + f.elements.amount.value + ' UZS?')) return;
      try { const r = await post('/api/ops/subscribers/' + id + '/balance', {mode: f.elements.mode.value, amount: f.elements.amount.value, reason: f.elements.reason.value}); notify('Баланс: ' + money(r.before) + ' → ' + money(r.balance)); reopen(id, 'pay'); } catch (er) { notify(er.message, true); } };
    const pf = $('pay-form');
    if (pf) pf.onsubmit = async (e) => { e.preventDefault(); const f = e.target; try { const r = await post('/api/payments/manual', {subscriber_id: id, amount: f.elements.amount.value, method: f.elements.method.value, description: f.elements.description.value, paid_on: f.elements.paid_on.value || undefined});
      notify('Оплата принята, чек ' + r.receipt_no + '. Баланс: ' + money(r.balance)); reopen(id, 'pay'); } catch (er) { notify(er.message, true); } };
  }

  async function renderCycles(id, pane) {
    const d = await api('/api/ops/subscribers/' + id + '/cycles');
    pane.innerHTML = d.items.length ? table(d.items.map(x => [esc(x.login), esc(x.start) + ' → ' + esc(x.end), money(x.amount),
      `<span class="badge ${x.status === 'charged' ? 'green' : 'gray'}">${x.status === 'charged' ? 'СПИСАНО' : esc(x.status)}</span>`, dt(x.charged_at)]), ['Логин', 'Период', 'Сумма', 'Статус', 'Списано']) : '<div class="empty-state">Начислений пока нет</div>';
  }
  async function renderSessions(id, pane) {
    const d = await api('/api/ops/subscribers/' + id + '/sessions');
    pane.innerHTML = d.items.length ? table(d.items.map(x => [esc(x.username), esc(x.ip), dt(x.start), x.stop ? dt(x.stop) : '<span class="badge green">ОНЛАЙН</span>', fmtDur(x.seconds),
      x.source === 'router' ? '—' : fmtBytes(x.in_bytes) + ' / ' + fmtBytes(x.out_bytes), esc(x.cause), esc(x.mac), x.source === 'router' ? 'роутер' : 'RADIUS']), ['Логин', 'IP', 'Начало', 'Конец', 'Длит.', 'Принято / отдано', 'Причина', 'MAC', 'Источник']) :
      '<div class="empty-state">Сессий пока нет. История пишется по данным роутера (нужен сохранённый API-доступ) и по accounting RADIUS.</div>';
  }

  const ipField = (pools, ip) => `<div class="field full-row"><label>Статический IP</label><div class="inline-row"><input name="ipv4_address" value="${esc(ip || '')}" placeholder="пусто = взять свободный из пула автоматически">
    <select id="ip-pool">${(pools || []).map(p => `<option value="${p.id}">${esc(p.name)}</option>`).join('')}</select><button type="button" class="btn" id="ip-free">Выдать свободный из пула</button></div></div>`;
  function bindIp() {
    const b = $('ip-free'); if (!b) return;
    b.onclick = async () => { try { const r = await api('/api/ops/pools/' + $('ip-pool').value + '/next-free'); document.querySelector('#modal-body [name=ipv4_address]').value = r.ip; } catch (e) { notify(e.message, true); } };
  }

  async function renderServices(sid, pane) {
    const d = await api('/api/ops/subscribers/' + sid + '/services');
    const cards = d.items.map(s => {
      const st = STATUS[s.status] || ['gray', s.status.toUpperCase()];
      const acts = canEdit() ? `<div class="svc-actions">
        <button class="btn" data-a="edit" data-id="${s.id}">Изменить</button>
        <button class="btn" data-a="tariff" data-id="${s.id}">Сменить тариф</button>
        <button class="btn" data-a="dates" data-id="${s.id}">Даты оплаты / отключения</button>
        <button class="btn" data-a="showpw" data-id="${s.id}">Показать пароль</button>
        <button class="btn" data-a="newpw" data-id="${s.id}">Новый пароль</button>
        ${s.status === 'frozen' ? `<button class="btn" data-a="unfreeze" data-id="${s.id}">Разморозить</button>` : s.status === 'active' ? `<button class="btn" data-a="freeze" data-id="${s.id}">Заморозить</button>` : ''}
        ${s.status === 'active' ? `<button class="btn" data-a="start" data-id="${s.id}">Начать период сегодня</button>` : ''}
        <button class="btn" data-a="kick" data-id="${s.id}">Отключить сессию</button></div>` : '';
      return `<div class="svc-card"><div class="svc-top"><div><div class="svc-title">${esc(s.pppoe_username || 'без логина')} <span class="muted">· ${esc(s.tariff || 'тариф не назначен')}</span></div></div><span class="badge ${st[0]}">${st[1]}</span></div>
        <div class="svc-meta"><div><span>Абонплата</span>${money(s.price)}</div><div><span>IP</span>${esc(s.ip || 'динамический')}</div><div><span>MAC</span>${esc(s.mac || '—')}</div>
        <div><span>NAS</span>${esc(s.router || '—')}</div><div><span>Следующее списание</span>${esc(s.next_charge_on || '—')}</div><div><span>Подключена</span>${esc(s.started_on || '—')}</div>
        <div><span>Оплатить до</span>${esc(s.pay_due_on || '—')}</div><div><span>Отключить с</span>${s.disconnect_on ? '<b class="negative">' + esc(s.disconnect_on) + '</b>' : '—'}</div>
        ${s.status === 'frozen' ? `<div><span>Заморожена</span>${esc(s.frozen_from)} → ${esc(s.frozen_until || 'вручную')}</div>` : ''}</div>${acts}</div>`;
    }).join('');
    pane.innerHTML = (cards || '<div class="empty-state">У абонента нет услуг</div>') + (canEdit() ? '<div class="form-actions"><button class="btn primary" id="svc-add">＋ Добавить услугу</button></div>' : '');
    const byId = {}; d.items.forEach(s => byId[s.id] = s);
    const tariffOpts = (sel) => d.tariffs.map(t => `<option value="${t.id}" ${String(t.id) === String(sel) ? 'selected' : ''}>${esc(t.name)} — ${money(t.price)} (${t.down}/${t.up} Мбит/с)</option>`).join('');
    const routerOpts = (sel) => '<option value="">—</option>' + d.routers.map(r => `<option value="${r.id}" ${String(r.id) === String(sel) ? 'selected' : ''}>${esc(r.name)}</option>`).join('');
    const sel = (label, name, opts) => `<div class="field"><label>${label}</label><select name="${name}">${opts}</select></div>`;
    const add = $('svc-add');
    if (add) add.onclick = () => modal('Новая услуга', `<form><div class="form-grid">${sel('Тариф', 'tariff_id', tariffOpts())}${field('PPPoE логин', 'pppoe_username', 'text', true)}${field('Пароль (пусто = создать)', 'password')}${ipField(d.pools)}${field('MAC', 'mac_address')}${sel('NAS', 'router_id', routerOpts())}${field('Дата подключения', 'started_on', 'date', false, 'value="' + new Date().toISOString().slice(0, 10) + '"')}</div>${formButtons()}</form>`,
      async (fd) => { const r = await post('/api/ops/subscribers/' + sid + '/services', Object.fromEntries(fd.entries())); notify('Услуга добавлена. Пароль PPPoE: ' + r.password + (r.ip ? '. IP: ' + r.ip + (r.ip_auto ? ' (из пула автоматически)' : '') : '') + (Number(r.charged) ? '. Сразу списано ' + money(r.charged) : '')); reopen(sid, 'svc'); });
    if (add) add.addEventListener('click', () => setTimeout(bindIp, 0));
    pane.querySelectorAll('[data-a]').forEach(b => b.onclick = async () => {
      const s = byId[b.dataset.id], a = b.dataset.a;
      try {
        if (a === 'edit') modal('Услуга: ' + s.pppoe_username, `<form><div class="form-grid">${field('PPPoE логин', 'pppoe_username', 'text', true, 'value="' + esc(s.pppoe_username) + '"')}${ipField(d.pools, s.ip)}${field('MAC', 'mac_address', 'text', false, 'value="' + esc(s.mac) + '"')}${sel('NAS', 'router_id', routerOpts(s.router_id))}${field('Следующее списание', 'next_charge_on', 'date', false, 'value="' + esc(s.next_charge_on) + '"')}${field('Длина периода (дней, для режима «по периодам»)', 'cycle_days', 'number', false, 'min="1" max="366" value="' + esc(s.cycle_days || 30) + '"')}</div><div class="payment-note warning">Смена логина удалит старую запись RADIUS; на оборудовании абонента нужно указать новый логин.</div>${formButtons()}</form>`,
          async (fd) => { await post('/api/ops/services/' + s.id, Object.fromEntries(fd.entries()), 'PUT'); notify('Услуга сохранена'); reopen(sid, 'svc'); });
        if (a === 'edit') bindIp();
        if (a === 'tariff') modal('Смена тарифа', `<form><div class="form-grid">${sel('Новый тариф', 'tariff_id', tariffOpts(s.tariff_id ? '' : ''))}</div>
          <div class="mode-grid"><label class="mode-opt"><input type="radio" name="mode" value="next"><b>Со следующего периода</b><small>Текущий оплаченный период остаётся по старому тарифу.</small></label>
          <label class="mode-opt sel"><input type="radio" name="mode" value="now" checked><b>С сегодняшнего дня</b><small>Неиспользованная часть периода пересчитывается: возврат по старому и списание по новому тарифу.</small></label></div>${formButtons()}</form>`,
          async (fd) => { const r = await post('/api/ops/services/' + s.id + '/tariff', Object.fromEntries(fd.entries())); notify(r.message); reopen(sid, 'svc'); });
        if (a === 'dates') modal('Даты оплаты и отключения: ' + s.pppoe_username, `<form><div class="form-grid">${field('Оплатить до', 'pay_due_on', 'date', false, 'value="' + esc(s.pay_due_on) + '"')}${field('Отключить с даты', 'disconnect_on', 'date', false, 'value="' + esc(s.disconnect_on) + '"')}</div>
          <div class="payment-note"><b>Оплатить до</b> — отсрочка: до этой даты включительно долг не блокирует доступ, со следующего дня действует обычная блокировка за долг.<br><b>Отключить с даты</b> — с этого дня доступ закрыт независимо от баланса (сессия сбрасывается). Очистите поле, чтобы снять дату.</div>${formButtons()}</form>`,
          async (fd) => { await post('/api/ops/services/' + s.id + '/dates', Object.fromEntries(fd.entries()), 'PUT'); notify('Даты сохранены'); reopen(sid, 'svc'); });
        if (a === 'showpw') { const r = await api('/api/ops/services/' + s.id + '/password'); modal('Пароль PPPoE', `<p>Логин: <b>${esc(s.pppoe_username)}</b></p><p class="pw-box">${esc(r.password)}</p><p class="muted">Просмотр записан в журнал аудита.</p>`); }
        if (a === 'newpw') modal('Новый пароль PPPoE', `<form>${field('Пароль (пусто = создать случайный)', 'password')}<div class="payment-note warning">Новый пароль нужно вписать в роутер/ONU абонента, иначе он не подключится.</div>${formButtons()}</form>`,
          async (fd) => { const r = await post('/api/ops/services/' + s.id + '/password', {password: fd.get('password')}); notify('Новый пароль: ' + r.password); reopen(sid, 'svc'); });
        if (a === 'freeze') modal('Заморозка услуги', `<form>${field('Заморозить до (пусто = до ручной разморозки)', 'until', 'date')}<div class="payment-note">Во время заморозки абонплата не списывается, доступ в интернет закрыт. В режиме «по периодам» дата следующего списания сдвигается на срок заморозки.</div>${formButtons()}</form>`,
          async (fd) => { await post('/api/ops/services/' + s.id + '/freeze', {until: fd.get('until')}); notify('Услуга заморожена'); reopen(sid, 'svc'); });
        if (a === 'unfreeze') { await post('/api/ops/services/' + s.id + '/unfreeze'); notify('Услуга разморожена'); reopen(sid, 'svc'); }
        if (a === 'start') { if (!confirm('Начать оплачиваемый период с сегодняшнего дня? Будет списана абонплата за период.')) return; const r = await post('/api/ops/services/' + s.id + '/start-period'); notify(r.message, r.awaiting > 0); reopen(sid, 'svc'); }
        if (a === 'kick') { if (!confirm('Отключить текущую сессию? Абонент переподключится автоматически.')) return; const r = await post('/api/ops/services/' + s.id + '/disconnect'); notify(r.message || ('Отправлено: ' + r.sent + ' из ' + r.sessions), !r.sent); }
      } catch (e) { notify(e.message, true); }
    });
  }
  document.addEventListener('change', (e) => { if (e.target.name === 'mode' && e.target.closest('.mode-grid')) e.target.closest('.mode-grid').querySelectorAll('.mode-opt').forEach(o => o.classList.toggle('sel', o.querySelector('input').checked)); });

  /* ================= начисления: режимы ================= */
  const baseBilling = window.loadBilling;
  async function mountBillingSettings() {
    let box = $('billing-settings'); const host = $('view-billing'); if (!host) return;
    if (!box) { box = document.createElement('div'); box.id = 'billing-settings'; box.className = 'panel'; host.querySelector('.toolbar').after(box); }
    let s; try { s = await api('/api/ops/billing/settings'); } catch (e) { box.innerHTML = ''; return; }
    const dis = isAdmin() ? '' : 'disabled';
    const hint = {cycle: 'Каждая услуга списывается по своему кругу: N дней от даты подключения (30 по умолчанию). Подходит, если оплата «со дня подключения».',
      month: 'Абонплата списывается 1-го числа за календарный месяц. Первый неполный месяц списывается пропорционально дням.',
      daily: 'Каждый день списывается 1/30 абонплаты (по числу дней месяца). Баланс «тает» постепенно.',
      prepaid: 'Абонплата списывается только когда на счёте хватает на весь период, и период начинается с момента оплаты (30 дней). Пока не оплачено — доступ закрыт, абонент видит страницу-заглушку.'};
    box.innerHTML = `<h4>Режим начисления абонплаты</h4><form id="bs-form"><div class="mode-grid">${s.modes.map(m => `<label class="mode-opt ${m.id === s.charge_mode ? 'sel' : ''}"><input type="radio" name="charge_mode" value="${m.id}" ${m.id === s.charge_mode ? 'checked' : ''} ${dis}><b>${esc(m.title)}</b><small>${esc(hint[m.id] || '')}</small></label>`).join('')}</div>
      <div class="form-grid"><div class="field"><label class="check"><input type="checkbox" name="prorate_first" ${s.prorate_first ? 'checked' : ''} ${dis}> Первый неполный месяц — пропорционально дням</label></div>
      <div class="field"><label class="check"><input type="checkbox" name="auto_charge_enabled" ${s.auto_charge_enabled ? 'checked' : ''} ${dis}> Начислять автоматически каждый день</label></div>
      <div class="field"><label class="check"><input type="checkbox" name="auto_ip" ${s.auto_ip ? 'checked' : ''} ${dis}> Автоматически выдавать свободный IP из пула (новый абонент, смена тарифа без IP)</label></div>
      <div class="field"><label>Час запуска автоначисления (0–23)</label><input name="auto_charge_hour" type="number" min="0" max="23" value="${s.auto_charge_hour}" ${dis}></div>
      <div class="field"><label class="check"><input type="checkbox" name="debt_block_enabled" ${s.debt_block_enabled ? 'checked' : ''} ${dis}> Отключать абонентов при нехватке средств (баланс ниже порога)</label></div>
      <div class="field"><label>Порог, UZS (блокировка при балансе ниже −порога; 0 = при любом минусе)</label><input name="debt_block_threshold" type="number" min="0" step="1" value="${Math.round(Number(s.debt_block_threshold))}" ${dis}></div></div>
      ${isAdmin() ? '<div class="payment-note warning">Смена режима не пересчитывает уже начисленное: новый режим применяется к следующим периодам. Сначала сделайте «Предварительный расчёт».</div><div class="form-actions"><button class="btn primary" type="submit">Сохранить режим</button></div>' : ''}</form>`;
    $('bs-form').onsubmit = async (e) => {
      e.preventDefault(); const f = e.target;
      try { await post('/api/ops/billing/settings', {charge_mode: f.elements.charge_mode.value, prorate_first: f.elements.prorate_first.checked, auto_charge_enabled: f.elements.auto_charge_enabled.checked,
        auto_charge_hour: f.elements.auto_charge_hour.value, silent_unknown: s.silent_unknown, auto_ip: f.elements.auto_ip.checked, debt_block_enabled: f.elements.debt_block_enabled.checked, debt_block_threshold: f.elements.debt_block_threshold.value}, 'PUT'); notify('Режим начислений сохранён'); mountBillingSettings(); } catch (er) { notify(er.message, true); }
    };
  }
  window.loadBilling = async function () { const r = baseBilling ? await baseBilling.apply(this, arguments) : null; mountBillingSettings(); return r; };

  /* ================= миграция / параллельная работа ================= */
  let csvText = '', csvName = '';
  async function decodeFile(file) {
    const buf = await file.arrayBuffer();
    try { return new TextDecoder('utf-8', {fatal: true}).decode(buf); } catch (e) { return new TextDecoder('windows-1251').decode(buf); }
  }
  async function loadMigration() {
    const host = $('migration-body'); if (!host) return;
    let st, fields, batches; try { [st, fields, batches] = await Promise.all([api('/api/ops/parallel/status'), api('/api/ops/import/fields'), api('/api/ops/import/batches')]); } catch (e) { host.innerHTML = '<div class="empty-state">' + esc(e.message) + '</div>'; return; }
    const ok = (v, t, f) => `<span class="badge ${v ? 'green' : 'red'}">${v ? t : f}</span>`;
    host.innerHTML = `<div class="panel"><h4>Параллельная работа с Carbon</h4>
      <div class="mini-kpis"><div class="mini-kpi"><span>Абонентов у нас</span><b>${st.subscribers}</b></div><div class="mini-kpi"><span>Из них импортировано</span><b>${st.imported}</b></div>
      <div class="mini-kpi"><span>Онлайн у нас</span><b>${st.own_sessions ?? '—'}</b></div><div class="mini-kpi"><span>Чужих в accounting</span><b>${st.foreign_sessions ?? '—'}</b><small> логины, которых нет у нас</small></div></div>
      <div class="payment-note"><b>Схема.</b> На роутере RADIUS-сервером №1 указан наш биллинг, №2 — Carbon. Если логина нет у нас, наш сервер молчит (не отвечает), и роутер через секунду спрашивает Carbon. Перенесённые абоненты обслуживаются нами. Абонента нужно отключить в Carbon сразу после переноса, иначе будут два списания.</div>
      <form id="par-form"><div class="form-grid"><div class="field"><label class="check"><input type="checkbox" name="silent_unknown" ${st.silent_unknown ? 'checked' : ''} ${isAdmin() ? '' : 'disabled'}> Молчать на неизвестные логины (рекомендуется при параллельной работе)</label></div></div>
      <p>Режим на сервере FreeRADIUS: ${st.site_has_silent_mode === null ? '<span class="badge gray">не удалось проверить</span>' : ok(st.site_has_silent_mode, 'установлен', 'не установлен — выполните upgrade-0.8.0.sh')}</p>
      ${isAdmin() ? '<div class="form-actions"><button class="btn primary" type="submit">Сохранить</button></div>' : ''}</form></div>
      <div class="panel"><h4>Импорт абонентов из CSV (пачками)</h4>
      <p class="muted">Выгрузите из Carbon список абонентов (CSV/Excel → «Сохранить как CSV»): логин, пароль, ФИО, тариф, баланс, телефон, адрес, IP. Тарифы должны уже быть созданы у нас с теми же названиями. Переносите небольшими группами, проверяйте, затем отключайте перенесённых в Carbon.</p>
      <div class="step-box"><div class="field"><label>Файл CSV (разделитель определяется автоматически)</label><input type="file" id="imp-file" accept=".csv,.txt,text/csv"></div><div id="imp-preview"></div></div></div>
      <div class="panel table-panel"><h4>Пакеты импорта</h4>${batches.items.length ? table(batches.items.map(b => [b.id, esc(b.filename), dt(b.created_at), b.created + ' из ' + b.total, b.rolled_back ? '<span class="badge gray">ОТКАТАН</span>' : '<span class="badge green">ВЫПОЛНЕН</span>',
        !b.rolled_back && isAdmin() ? `<button class="link-btn" data-rb="${b.id}">Откатить</button>` : '']), ['№', 'Файл', 'Дата', 'Создано', 'Статус', '']) : '<div class="empty-state">Импортов ещё не было</div>'}</div>`;
    $('par-form').onsubmit = async (e) => { e.preventDefault(); try { const cur = await api('/api/ops/billing/settings');
      await post('/api/ops/billing/settings', {charge_mode: cur.charge_mode, prorate_first: cur.prorate_first, auto_charge_enabled: cur.auto_charge_enabled, auto_charge_hour: cur.auto_charge_hour, silent_unknown: e.target.elements.silent_unknown.checked}, 'PUT'); notify('Сохранено'); loadMigration(); } catch (er) { notify(er.message, true); } };
    host.querySelectorAll('[data-rb]').forEach(b => b.onclick = async () => { if (!confirm('Откатить пакет №' + b.dataset.rb + '? Абоненты пакета будут удалены (только если по ним не было платежей и начислений).')) return;
      try { const r = await post('/api/ops/import/' + b.dataset.rb + '/rollback'); notify('Удалено абонентов: ' + r.deleted); loadMigration(); } catch (e) { notify(e.message, true); } });
    $('imp-file').onchange = async (e) => { const f = e.target.files[0]; if (!f) return; if (f.size > 8 * 1048576) return notify('Файл больше 8 МБ', true); csvText = await decodeFile(f); csvName = f.name; previewImport(fields, null); };
  }
  async function previewImport(fields, mapping) {
    const box = $('imp-preview'); box.innerHTML = '<div class="muted">Проверка файла…</div>';
    let p; try { p = await post('/api/ops/import/preview', {csv_text: csvText, mapping}); } catch (e) { box.innerHTML = ''; return notify(e.message, true); }
    const mp = p.mapping;
    const mapUI = fields.fields.map(f => `<div class="field"><label>${esc(f.label)}${f.required ? ' *' : ''}</label><select data-map="${f.id}"><option value="">— нет —</option>${p.headers.map((h, i) => `<option value="${i}" ${mp[f.id] === i ? 'selected' : ''}>${esc(h)}</option>`).join('')}</select></div>`).join('');
    const rows = p.sample.map(r => [r.row, esc(r.login), esc(r.full_name), esc(r.tariff), esc(r.balance), r.status === 'new' ? '<span class="badge green">будет создан</span>' : r.status === 'exists' ? '<span class="badge gray">уже есть</span>' : '<span class="badge red">' + esc(r.error) + '</span>']);
    box.innerHTML = `<h5>Соответствие колонок</h5><div class="form-grid">${mapUI}</div><div class="form-actions"><button class="btn" id="imp-remap">Применить соответствие</button></div>
      <div class="mini-kpis"><div class="mini-kpi"><span>Строк в файле</span><b>${p.total}</b></div><div class="mini-kpi"><span>Будет создано</span><b class="positive">${p.counts.new}</b></div><div class="mini-kpi"><span>Уже есть</span><b>${p.counts.exists}</b></div><div class="mini-kpi"><span>С ошибками</span><b class="${p.counts.error ? 'negative' : ''}">${p.counts.error}</b></div></div>
      <div class="table-wrap" style="max-height:260px;overflow:auto">${table(rows, ['Строка', 'Логин', 'ФИО', 'Тариф', 'Баланс', 'Результат'])}</div>
      <h5>Параметры импорта</h5><div class="form-grid"><div class="field"><label>Пароль по умолчанию (если в файле нет колонки/значения)</label><input id="imp-defpw"></div>
      <div class="field"><label>Дата первого списания</label><input id="imp-first" type="date" value="${esc(p.first_charge_default)}"></div>
      <div class="field"><label>Примечание к пакету</label><input id="imp-note"></div></div>
      <div class="payment-note warning">Баланс из файла записывается как «перенос остатка». Режим начислений сейчас: <b>${esc(p.mode)}</b>. Строки с ошибками пропускаются, остальные создаются одной транзакцией.</div>
      <div class="form-actions"><button class="btn primary" id="imp-run" ${p.counts.new ? '' : 'disabled'}>Импортировать ${p.counts.new} абонентов</button></div>`;
    $('imp-remap').onclick = () => { const m = {}; box.querySelectorAll('[data-map]').forEach(s => m[s.dataset.map] = s.value === '' ? null : Number(s.value)); previewImport(fields, m); };
    $('imp-run').onclick = async () => {
      if (!confirm('Создать ' + p.counts.new + ' абонентов? Проверьте режим начислений и дату первого списания.')) return;
      try { const r = await post('/api/ops/import/run', {csv_text: csvText, mapping: mp, filename: csvName, default_password: $('imp-defpw').value, first_charge_on: $('imp-first').value, note: $('imp-note').value});
        notify('Импорт завершён: создано ' + r.created + ', пропущено ' + r.skipped + '. Пакет №' + r.batch_id); csvText = ''; loadMigration(); } catch (e) { notify(e.message, true); }
    };
  }

  /* ================= пулы IP: редактирование ================= */
  window.loadPools = async function () {
    try {
      const d = await api('/api/ops/pools');
      $('pools-table').innerHTML = table(d.items.map(p => [`<span class="primary-cell">${esc(p.name)}</span>`, esc(p.network_cidr), esc(p.start_ip || '—') + ' – ' + esc(p.end_ip || '—'), esc(p.gateway || '—'), esc(p.dns1 || '—') + ' / ' + esc(p.dns2 || '—'),
        `<b>${p.used}</b> из ${p.total} <small class="muted">(свободно ${p.free})</small>`, p.enabled ? '<span class="badge green">Включён</span>' : '<span class="badge gray">Отключён</span>',
        isAdmin() ? `<button class="link-btn" data-pe="${p.id}">Изменить</button> · <button class="link-btn" data-pd="${p.id}">Удалить</button>` : '']),
        ['Пул', 'CIDR', 'Диапазон выдачи', 'Шлюз', 'DNS', 'Занято', 'Статус', '']);
      const byId = {}; d.items.forEach(p => byId[p.id] = p);
      document.querySelectorAll('[data-pe]').forEach(b => b.onclick = () => { const p = byId[b.dataset.pe];
        modal('Пул: ' + p.name, `<form><div class="form-grid">${field('Название', 'name', 'text', true, 'value="' + esc(p.name) + '"')}${field('Сеть CIDR', 'network_cidr', 'text', true, 'value="' + esc(p.network_cidr) + '"')}${field('Начальный IP выдачи', 'start_ip', 'text', false, 'value="' + esc(p.start_ip || '') + '"')}${field('Конечный IP выдачи', 'end_ip', 'text', false, 'value="' + esc(p.end_ip || '') + '"')}${field('Шлюз', 'gateway', 'text', false, 'value="' + esc(p.gateway || '') + '"')}${field('DNS 1', 'dns1', 'text', false, 'value="' + esc(p.dns1 || '') + '"')}${field('DNS 2', 'dns2', 'text', false, 'value="' + esc(p.dns2 || '') + '"')}
          <div class="field"><label class="check"><input type="checkbox" name="enabled" ${p.enabled ? 'checked' : ''}> Пул включён</label></div></div>${formButtons()}</form>`,
          async (fd) => { const o = Object.fromEntries(fd.entries()); o.enabled = fd.has('enabled'); await post('/api/ops/pools/' + p.id, o, 'PUT'); notify('Пул сохранён'); window.loadPools(); }); });
      document.querySelectorAll('[data-pd]').forEach(b => b.onclick = async () => { if (!confirm('Удалить пул?')) return; try { await api('/api/ops/pools/' + b.dataset.pd, {method: 'DELETE'}); notify('Пул удалён'); window.loadPools(); } catch (e) { notify(e.message, true); } });
    } catch (e) { notify(e.message, true); }
  };


  /* ================= предпросмотр начислений (с «ожидают оплаты») ================= */
  const pv = $('billing-preview');
  if (pv) pv.onclick = async () => {
    try {
      const d = await api('/api/billing/preview', {method: 'POST', body: '{}'});
      $('billing-result').innerHTML = `<div class="welcome-row"><div><b>К начислению: ${d.due_count} услуг</b><div class="muted">Сумма: ${money(d.total)} · режим: ${esc(d.billing_mode_title || d.billing_mode)}</div></div><span class="badge">Проверка без списания</span></div>` +
        table(d.items.map(x => [x.service_id, esc(x.username || '—'), esc(x.period_start) + ' → ' + esc(x.period_end), money(x.amount)]), ['Услуга', 'PPPoE', 'Период', 'Сумма']) +
        (d.awaiting_count ? `<h4>Ожидают оплаты (${d.awaiting_count}) — не хватает на период, доступ закрыт</h4>` + table(d.awaiting.map(x => [x.service_id, esc(x.username || '—'), esc(x.tariff), money(x.balance), money(x.need)]), ['Услуга', 'PPPoE', 'Тариф', 'Баланс', 'Нужно']) : '');
    } catch (e) { notify(e.message, true); }
  };

  /* ================= отчёт «Должники» ================= */
  window.loadReports = async function () {
    try {
      const d = await api('/api/ops/debtors');
      window._debtors = d.items.map(x => ({account_no: x.account_no, full_name: x.full_name, phone: x.phone, balance: x.balance}));
      $('debtors-table').innerHTML = (d.debt_block_enabled ? '' : '<div class="payment-note warning">Блокировка за долг выключена («Начисления»): должники не отключаются.</div>') +
        `<div class="muted" style="margin-bottom:8px">Общий долг: <b>${money(d.total_debt)}</b> · абонентов: ${d.items.length}</div>` +
        table(d.items.map(x => [`<span class="primary-cell">${esc(x.full_name)}</span><div class="secondary-cell">${esc(x.account_no)} · ${esc(x.login)}</div>`, esc(x.phone), esc(x.tariff) + ' · ' + money(x.price),
          `<span class="amount ${Number(x.balance) < 0 ? 'negative' : ''}">${money(x.balance)}</span>`, x.blocked ? '<span class="badge red">ЗАБЛОКИРОВАН</span>' : '<span class="badge gray">доступ открыт</span>',
          `<button class="link-btn" data-card="${x.subscriber_id}">Карточка</button>`]), ['Абонент', 'Телефон', 'Тариф', 'Баланс', 'Доступ', '']);
    } catch (e) { notify(e.message, true); }
  };

  /* ================= передача на MikroTik и заглушка (экран «Миграция / Carbon») ================= */
  async function loadPushPanels() {
    const host = $('push-body'); if (!host) return;
    let p, st; try { [p, st] = await Promise.all([api('/api/ops/push/status'), api('/api/ops/stub/status')]); } catch (e) { host.innerHTML = '<div class="empty-state">' + esc(e.message) + '</div>'; return; }
    const ok = (v, t, f) => `<span class="badge ${v ? 'green' : 'red'}">${v ? t : f}</span>`;
    host.innerHTML = `<div class="panel"><h4>Передача на MikroTik (API)</h4>
      <p class="muted">Биллинг сам кладёт IP абонента в address-list: оплаченные — в «${esc(p.allow_list || 'не задан')}», заблокированные — в «${esc(p.block_list)}» (с перенаправлением на страницу-заглушку), и сбрасывает сессию при смене состояния. Срабатывает при создании абонента, оплате, смене тарифа, блокировке и раз в минуту по расписанию.</p>
      <table><thead><tr><th>Роутер</th><th>Адрес</th><th>API-доступ</th></tr></thead><tbody>${p.routers.map(r => `<tr><td>${esc(r.name)}</td><td>${esc(r.host)}</td><td>${ok(r.api, 'сохранён', 'не сохранён')}</td></tr>`).join('')}</tbody></table>
      ${p.routers.some(r => r.api) ? '' : `<div class="payment-note warning"><b>API-доступ не настроен.</b> Выполните на роутере (подставьте свой пароль), затем сохраните логин и пароль в «Оборудование / NAS» → «API доступ». Разрешён только адрес биллинга.<pre class="cmd">${esc(p.user_cmd)}</pre></div>`}
      ${p.allow_list ? '' : '<div class="payment-note warning">Не задан рабочий address-list. Для схемы Carbon укажите <b>crb_auth_list</b> в «RADIUS / Автоматика» → Настройки → «Address-list для АКТИВНЫХ».</div>'}
      <form id="push-form"><div class="form-grid"><div class="field"><label class="check"><input type="checkbox" name="push_enabled" ${p.push_enabled ? 'checked' : ''} ${isAdmin() ? '' : 'disabled'}> Передавать состояние на MikroTik автоматически</label></div>
      <div class="field"><label class="check"><input type="checkbox" name="push_kick" ${p.push_kick ? 'checked' : ''} ${isAdmin() ? '' : 'disabled'}> Сбрасывать PPPoE-сессию при смене состояния (мгновенное применение)</label></div></div>
      <p class="muted">Последняя передача: ${p.last_push ? dt(p.last_push) : '—'} · ошибок по абонентам: ${p.errors}</p>
      ${isAdmin() ? '<div class="form-actions"><button class="btn" type="submit">Сохранить</button><button class="btn primary" type="button" id="push-run">Синхронизировать всех сейчас</button></div>' : ''}</form></div>
      <div class="panel"><h4>Страница-заглушка для неплательщиков</h4>
      <p>Сервис страницы: ${ok(st.reachable, 'работает', 'не отвечает')} · адрес <a href="${esc(st.url)}" target="_blank">${esc(st.url)}</a> · режим блокировки: <b>${esc(st.block_mode)}</b>
      ${st.block_mode === 'address_list' ? '' : '<span class="badge red">нужен режим «address_list» (RADIUS / Автоматика → Настройки)</span>'}</p>
      <p class="muted">Заголовок и текст страницы меняются в «RADIUS / Автоматика» → Настройки. Заблокированный абонент при открытии любого http-сайта видит эту страницу. Правила на роутере: ${st.rules.filter === null ? '<span class="badge gray">не проверено (нет API)</span>' : ok(st.rules.filter === st.expected[0] && st.rules.nat === st.expected[1], 'созданы (' + st.expected[0] + '+' + st.expected[1] + ')', 'не совпадают с ожидаемыми (' + st.expected[0] + '+' + st.expected[1] + '): filter ' + st.rules.filter + ', nat ' + st.rules.nat)}</p>
      <p>DNS для должников: ${ok(st.dns_reachable, 'работает', 'не отвечает')} <span class="muted">(UDP 5353 на сервере биллинга; все имена кроме белого списка указывают на страницу-заглушку, поэтому телефоны и компьютеры сами показывают окно «Войти в сеть»)</span></p>
      <form id="stub-form"><div class="field"><label class="check"><input type="checkbox" name="dns_hijack" ${st.dns_hijack ? 'checked' : ''} ${isAdmin() ? '' : 'disabled'}> Подменять DNS у должников (рекомендуется)</label></div>
      <div class="field full-row"><label>Белый список доменов: доступны должникам по-настоящему (оплата Payme/Paynet, ваш сайт). По одному в строке, поддомены включаются автоматически</label><textarea name="whitelist" rows="5" ${isAdmin() ? '' : 'disabled'}>${esc(st.whitelist)}</textarea></div>
      ${isAdmin() ? '<div class="form-actions"><button class="btn" type="submit">Сохранить DNS и белый список</button></div>' : ''}</form>
      ${isAdmin() ? `<div class="form-actions">${st.api ? '<button class="btn primary" id="stub-apply">Создать правила для должников на MikroTik</button>' : ''}</div>` : ''}
      <details><summary>Те же правила командами (если создаёте вручную)</summary><pre class="cmd">${esc(st.commands)}</pre></details>
      <div class="payment-note">Создаются только правила для списка «${esc(st.block_list)}» с комментарием ISPBILLING и ставятся первыми. Остальные правила (Carbon) не изменяются.</div></div>`;
    const sf = $('stub-form');
    if (sf) sf.onsubmit = async (e) => { e.preventDefault(); try { const r = await post('/api/ops/stub/settings', {dns_hijack: sf.elements.dns_hijack.checked, whitelist: sf.elements.whitelist.value}, 'PUT'); notify('Сохранено (' + r.count + ' доменов). ' + r.note); loadPushPanels(); } catch (er) { notify(er.message, true); } };
    const f = $('push-form');
    if (f) f.onsubmit = async (e) => { e.preventDefault(); try { await post('/api/ops/push/settings', {push_enabled: f.elements.push_enabled.checked, push_kick: f.elements.push_kick.checked}, 'PUT'); notify('Сохранено'); loadPushPanels(); } catch (er) { notify(er.message, true); } };
    const run = $('push-run'); if (run) run.onclick = async () => { run.disabled = true; try { const r = await post('/api/ops/push/run'); const x = r.push || {}; notify(x.skipped ? 'Пропущено: ' + x.skipped : 'Готово: изменено ' + (x.changed || 0) + ', сброшено сессий ' + (x.kicked || 0) + ((x.errors || []).length ? '. Ошибки: ' + x.errors.join('; ') : ''), !!(x.errors || []).length); } catch (e) { notify(e.message, true); } run.disabled = false; loadPushPanels(); };
    const ap = $('stub-apply'); if (ap) ap.onclick = async () => { if (!confirm('Создать правила для списка должников на MikroTik? Они ставятся первыми, но действуют только на адреса из этого списка.')) return; try { const r = await post('/api/ops/stub/apply-rules'); notify(r.message); loadPushPanels(); } catch (e) { notify(e.message, true); } };
  }

  const nav = document.querySelector('[data-view="migration"]');
  if (nav) nav.addEventListener('click', () => setTimeout(() => { $('view-title').textContent = 'Миграция / Carbon'; loadMigration(); loadPushPanels(); }, 0));

  /* ================= платежи: статистика по способам ================= */
  const basePayments = window.loadPayments;
  const iso = (d) => d.toISOString().slice(0, 10);
  async function mountPayStats() {
    const host = $('view-payments'); if (!host) return;
    let box = $('pay-stats'); if (!box) { box = document.createElement('div'); box.id = 'pay-stats'; box.className = 'panel'; host.querySelector('.toolbar').after(box); }
    const now = new Date(); const from = box.dataset.from || iso(new Date(now.getFullYear(), now.getMonth(), 1)), to = box.dataset.to || iso(now);
    let d; try { d = await api('/api/ops/payments/stats?frm=' + from + '&to=' + to); } catch (e) { box.innerHTML = '<div class="empty-state">' + esc(e.message) + '</div>'; return; }
    const quick = (label, a, b) => `<button class="btn" data-q="${iso(a)}|${iso(b)}">${label}</button>`;
    const t = new Date(), m0 = new Date(t.getFullYear(), t.getMonth(), 1), pm0 = new Date(t.getFullYear(), t.getMonth() - 1, 1), pm1 = new Date(t.getFullYear(), t.getMonth(), 0);
    box.innerHTML = `<h4>Статистика оплат</h4><div class="svc-actions">${quick('Сегодня', t, t)}${quick('Этот месяц', m0, t)}${quick('Прошлый месяц', pm0, pm1)}
      <input type="date" id="ps-from" value="${esc(d.from)}"><input type="date" id="ps-to" value="${esc(d.to)}"><button class="btn" id="ps-go">Показать</button></div>
      <div class="mini-kpis"><div class="mini-kpi"><span>Всего за период</span><b>${money(d.total)}</b></div><div class="mini-kpi"><span>Платежей</span><b>${d.count}</b></div>
      <div class="mini-kpi"><span>Онлайн (Payme/Paynet)</span><b>${money(d.online)}</b></div><div class="mini-kpi"><span>Вручную (касса, ручной ввод)</span><b>${money(d.manual)}</b></div></div>
      ${table(d.channels.map(c => [esc(c.title), c.count, money(c.total)]), ['Способ', 'Платежей', 'Сумма'])}
      ${d.days.length ? '<h5>По дням</h5>' + table(d.days.map(x => [esc(x.date), x.count, money(x.total), Object.keys(x.by).map(k => esc((d.channels.find(c => c.code === k) || {title: k}).title) + ': ' + money(x.by[k])).join('<br>')]), ['Дата', 'Платежей', 'Сумма', 'По способам']) : ''}`;
    box.querySelectorAll('[data-q]').forEach(b => b.onclick = () => { const [a, c] = b.dataset.q.split('|'); box.dataset.from = a; box.dataset.to = c; mountPayStats(); });
    $('ps-go').onclick = () => { box.dataset.from = $('ps-from').value; box.dataset.to = $('ps-to').value; mountPayStats(); };
  }
  window.loadPayments = async function () { const r = basePayments ? await basePayments.apply(this, arguments) : null; mountPayStats(); return r; };
})();
