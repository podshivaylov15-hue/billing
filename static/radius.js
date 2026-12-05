/* RADIUS / Автоматика (0.3.0): настройки, синхронизация, мастер MikroTik, импорт и перенос абонентов. */
(function () {
  const nav = document.querySelector('[data-view="radius"]');
  if (!nav) return;
  const STATE = {active: 'Активен', blocked: 'Должник', rejected: 'Отключён (статус)'};
  const PROB = {invalid_username: 'Недопустимый логин', no_password: 'Нет пароля PPPoE', bad_password: 'Плохой пароль', no_tariff: 'Нет тарифа', bad_tariff: 'Ошибка скорости/Burst'};
  const yn = (v) => v ? '<span class="badge green">Вкл</span>' : '<span class="badge gray">Выкл</span>';
  const bytes = (n) => { n = Number(n || 0); const u = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ']; let i = 0; while (n >= 1024 && i < 4) { n /= 1024; i++; } return n.toFixed(i ? 1 : 0) + ' ' + u[i]; };
  const post = (u, b) => api(u, {method: 'POST', body: JSON.stringify(b || {})});
  let S = null, routers = [];

  async function loadStatus() {
    const d = await api('/api/radius/status'); S = d.settings; const s = S;
    const row = (k, v) => `<div class="status-row"><span><b>${k}</b></span><span>${v}</span></div>`;
    $('radius-status').innerHTML =
      row('Синхронизация с FreeRADIUS', yn(s.radius_enabled)) +
      row('Отключение/CoA активных сессий', yn(s.disconnect_enabled)) +
      row('Блокировка должников', yn(s.debt_block_enabled) + ' · ' + esc(s.block_mode === 'reject' ? 'Access-Reject' : 'address-list «' + s.block_address_list + '»') + ' · порог: ' + money(s.debt_block_threshold)) +
      row('Автоначисление', yn(s.auto_charge_enabled) + ' · после ' + s.auto_charge_hour + ':00 · последнее: ' + esc(s.last_charge_date || '—')) +
      row('Служба FreeRADIUS', esc(d.freeradius_service) + ' · клиентов NAS: ' + d.nas_clients + ' · radclient: ' + (d.radclient_available ? 'есть' : '<b>нет</b>')) +
      row('Фоновый воркер', d.worker_alive ? '<span class="badge green">работает</span>' : '<span class="badge red">не отвечает</span>') +
      row('Услуг с логином / синхронизировано', d.services_with_login + ' / ' + d.synced + ' · ожидают отключения: ' + d.pending_actions) +
      row('Онлайн по accounting', d.online_sessions);
    $('radius-log').innerHTML = table(d.log.map(x => [new Date(x.created_at).toLocaleString('ru-RU'), esc(x.kind), x.level === 'info' ? 'info' : '<b>' + esc(x.level) + '</b>', esc(x.message)]), ['Дата', 'Тип', 'Уровень', 'Сообщение']);
  }

  async function loadRouters() {
    try { routers = await api('/api/routers'); } catch (e) { routers = []; }
    $('radius-routers').innerHTML = routers.length ? routers.map(r => `<button class="btn" data-wizard="${r.id}">Мастер настройки: ${esc(r.name)}</button><button class="btn" data-migr="${r.id}">Импорт / перенос абонентов: ${esc(r.name)}</button>`).join('') : '<span class="muted">Сначала добавьте маршрутизатор в «Оборудование / NAS» и сохраните API-доступ.</span>';
    document.querySelectorAll('[data-wizard]').forEach(b => b.onclick = () => wizard(b.dataset.wizard));
    document.querySelectorAll('[data-migr]').forEach(b => b.onclick = () => migration(b.dataset.migr));
  }

  async function loadSessions() {
    const d = await api('/api/radius/sessions');
    const kick = currentUser && ['admin', 'operator'].includes(currentUser.role);
    $('radius-sessions').innerHTML = table(d.items.map(x => [esc(x.username), esc(x.ip || '—'), esc(x.nas), x.started_at ? new Date(x.started_at).toLocaleString('ru-RU') : '—', bytes(x.download_bytes) + ' ↓ / ' + bytes(x.upload_bytes) + ' ↑',
      kick && x.service_id ? `<button class="link-btn" data-kick="${x.service_id}" data-name="${esc(x.username)}">Отключить</button>` : '']), ['Логин', 'IP', 'NAS', 'Начало', 'Трафик сессии', '']);
    document.querySelectorAll('[data-kick]').forEach(b => b.onclick = async () => {
      if (!confirm('Отключить сессию ' + b.dataset.name + '? Абонент переподключится автоматически.')) return;
      try { const r = await post('/api/radius/services/' + b.dataset.kick + '/disconnect'); notify('Сессий: ' + r.sessions + ', отправлено: ' + r.sent + (r.message ? ' · ' + r.message : ''), r.sessions > 0 && r.sent === 0); } catch (e) { notify(e.message, true); }
    });
  }

  function renderResult(d, title) {
    const s = d.summary || {};
    const states = Object.entries(s.by_state || {}).map(([k, v]) => (STATE[k] || k) + ': ' + v).join(' · ') || '—';
    const probs = Object.entries(s.problems || {}).map(([k, v]) => (PROB[k] || k) + ': ' + v).join(' · ') || 'нет';
    let h = `<h4>${esc(title)}</h4><div class="payment-note"><b>Услуг:</b> ${s.services} · <b>К изменению:</b> ${s.to_change} · <b>Новых блокировок:</b> ${s.new_blocks} · <b>Нужно переподключить:</b> ${s.disconnects_needed}<br><b>Состояния:</b> ${states}<br><b>Проблемы:</b> ${probs} · <b>Без статического IP:</b> ${s.no_ip}` +
      (s.unmanaged_radius_usernames ? `<br><b>Внимание:</b> в radcheck есть ${s.unmanaged_radius_usernames} логинов вне услуг — биллинг их не трогает.` : '') + '</div>';
    if (d.applied) h += `<div class="payment-note"><b>Записано:</b> ${d.applied.applied} · <b>отложено блокировок:</b> ${d.applied.deferred} · <b>удалено устаревших:</b> ${d.applied.orphans_removed} · <b>переподключено:</b> ${d.actions.sent} (ошибок ${d.actions.failed})</div>`;
    if (d.skipped) h += '<div class="payment-note warning">Запись не выполнена: синхронизация выключена в настройках.</div>';
    h += table((d.items || []).map(i => [esc(i.username), esc(STATE[i.state] || i.state || '—'), i.status === 'ok' ? (i.changed ? (i.deferred ? 'отложено' : 'изменить') : 'без изменений') : '<b>' + esc(PROB[i.status] || i.status) + '</b> ' + esc(i.message || ''), esc(i.ip || '—'), esc(i.rate || '—'), esc(i.action || ''), (i.warnings || []).map(w => w === 'no_ip' ? 'нет IP' : w).join(', ')]),
      ['Логин', 'Состояние', 'Результат', 'IP', 'Rate-Limit (up/down)', 'Сессия', 'Предупреждения']);
    $('radius-result').innerHTML = h;
  }

  async function wizard(id) {
    try {
      const p = await api('/api/radius/routers/' + id + '/setup-plan');
      const steps = p.steps.map(s => `<div class="status-row"><span><b>${esc(s.title)}</b><div class="secondary-cell">Сейчас: ${esc(s.current)}</div></span><span>${s.done ? '<span class="badge green">Готово</span>' : '<span class="badge gray">Не настроено</span>'} <button type="button" class="link-btn" data-step="${s.id}">${s.done ? 'Применить заново' : 'Применить'}</button></span></div>`).join('');
      const rem = p.removals.map(s => `<button type="button" class="link-btn" data-step="${s.id}">${esc(s.title)}</button>`).join('<br>');
      modal('Настройка MikroTik: RADIUS', `<div class="payment-note ${p.nas_registered ? '' : 'warning'}"><b>NAS ${esc(p.nas_ip)}:</b> ${p.nas_registered ? 'зарегистрирован (секрет создан, в интерфейсе не показывается)' : 'не зарегистрирован — нужен секрет RADIUS'} · FreeRADIUS: ${esc(p.freeradius_service)} · сервер: ${esc(p.radius_server_ip)}
        <div class="form-actions"><button type="button" class="btn" id="wz-nas">${p.nas_registered ? 'Перечитать клиентов FreeRADIUS' : 'Создать секрет и зарегистрировать NAS'}</button></div></div>
        <div class="payment-note warning">Порядок: 1) NAS 2) RADIUS-клиент 3) приём CoA 4) PPP AAA. Шаг «PPP AAA» включает RADIUS для PPP — делайте его, когда готовы переводить абонентов (локальные secret при этом продолжают работать). Правила должников нужны только для режима address-list.</div>${steps}
        <h4>Откат</h4>${rem}<div class="form-actions"><button type="button" class="btn" onclick="document.getElementById('modal').classList.add('hidden')">Закрыть</button></div>`);
      $('wz-nas').onclick = async () => { try { const r = await post('/api/radius/routers/' + id + '/nas'); notify((r.created ? 'NAS зарегистрирован. ' : '') + (r.reload_requested ? 'FreeRADIUS перечитает клиентов в течение нескольких секунд.' : 'Не удалось запросить перезапуск FreeRADIUS — выполните на сервере: systemctl restart freeradius'), !r.reload_requested); wizard(id); } catch (e) { notify(e.message, true); } };
      document.querySelectorAll('[data-step]').forEach(b => b.onclick = async () => {
        if (!confirm('Выполнить на MikroTik: ' + b.textContent.trim() + '? Рекомендуется предварительно сохранить /system backup.')) return;
        try { const r = await post('/api/radius/routers/' + id + '/setup', {step: b.dataset.step}); notify(r.message); wizard(id); } catch (e) { notify(e.message, true); }
      });
    } catch (e) { notify(e.message, true); }
  }

  async function migration(id) {
    try {
      const d = await api('/api/radius/routers/' + id + '/ppp-secrets');
      const rows = d.items.map(x => [x.in_billing ? '' : `<input type="checkbox" data-imp="${esc(x.name)}">`, esc(x.name), esc(x.profile || ''), esc(x.remote_address || '—'), x.disabled ? 'откл.' : '', x.has_password ? '' : '<b>пароль не прочитан</b>',
        x.in_billing ? (x.on_radius ? '<span class="badge green">на RADIUS</span>' : `<button type="button" class="link-btn" data-mig="${x.service_id}" data-name="${esc(x.name)}">Перевести на RADIUS</button>`) : 'нет в биллинге']);
      modal('Импорт и перенос абонентов (' + d.count + ')', `<div class="payment-note warning">1) Импорт создаёт абонентов в биллинге из локальных PPP secret (роутер не меняется). 2) Назначьте тариф и пароль в карточке абонента. 3) «Перевести на RADIUS» записывает его в FreeRADIUS, затем удаляет его локальный secret и разрывает сессию. Simple Queue не удаляются — после переноса удалите старую очередь вручную, иначе скорость урежется дважды. Переносите по одному и проверяйте.</div>
        <div class="form-actions"><button type="button" class="btn primary" id="imp-go">Импортировать отмеченных</button></div>` + table(rows, ['', 'Логин', 'Профиль', 'Адрес', '', '', 'Состояние']) + '<div class="form-actions"><button type="button" class="btn" onclick="document.getElementById(\'modal\').classList.add(\'hidden\')">Закрыть</button></div>');
      $('imp-go').onclick = async () => {
        const names = [...document.querySelectorAll('[data-imp]:checked')].map(c => c.dataset.imp);
        if (!names.length) return notify('Отметьте абонентов', true);
        try { const r = await post('/api/radius/routers/' + id + '/import-secrets', {names}); notify('Создано: ' + r.created + (r.skipped.length ? ', пропущено: ' + r.skipped.length : '')); migration(id); } catch (e) { notify(e.message, true); }
      };
      document.querySelectorAll('[data-mig]').forEach(b => b.onclick = async () => {
        if (!confirm('Перевести ' + b.dataset.name + ' на RADIUS? Его локальный PPP secret будет удалён, сессия разорвана.')) return;
        try { const r = await post('/api/radius/services/' + b.dataset.mig + '/migrate'); notify('Перенесён. Удалено secret: ' + r.local_secrets_removed + (r.old_queues_to_remove_manually.length ? '. Удалите старые очереди вручную: ' + r.old_queues_to_remove_manually.join(', ') : '')); migration(id); } catch (e) { notify(e.message, true); }
      });
    } catch (e) { notify(e.message, true); }
  }

  async function load() { try { await loadStatus(); await loadRouters(); await loadSessions(); } catch (e) { notify(e.message, true); } }

  nav.addEventListener('click', () => setTimeout(() => { $('view-title').textContent = 'RADIUS / Автоматика'; load(); }, 0));
  $('radius-refresh').onclick = load;
  $('radius-dry').onclick = async () => { try { renderResult(await post('/api/radius/sync', {dry_run: true}), 'Проверка: ничего не записано'); } catch (e) { notify(e.message, true); } };
  $('radius-apply').onclick = async () => {
    if (!confirm('Записать учётные данные и атрибуты в FreeRADIUS по всем услугам? Сначала выполните «Проверку».')) return;
    try { renderResult(await post('/api/radius/sync', {dry_run: false}), 'Синхронизация выполнена'); await loadStatus(); } catch (e) { notify(e.message, true); }
  };
  $('radius-settings').onclick = async () => {
    try { if (!S) await loadStatus(); } catch (e) { return notify(e.message, true); }
    const s = S;
    const chk = (n, label, hint) => `<div class="field full-row"><label><input type="checkbox" name="${n}" ${s[n] ? 'checked' : ''}> ${label}</label>${hint ? `<div class="muted">${hint}</div>` : ''}</div>`;
    const sel = (n, label, o) => `<div class="field"><label>${label}</label><select name="${n}">${o.map(x => `<option value="${x[0]}" ${s[n] === x[0] ? 'selected' : ''}>${x[1]}</option>`).join('')}</select></div>`;
    modal('Настройки RADIUS / автоматики', `<form><div class="form-grid">
      ${chk('radius_enabled', 'Синхронизировать абонентов с FreeRADIUS', 'Записывает radcheck/radreply. Пока выключено — ничего не меняется.')}
      ${chk('disconnect_enabled', 'Разрешить отключение/CoA активных сессий', 'Требует «Приём CoA» в мастере MikroTik.')}
      ${chk('debt_block_enabled', 'Блокировать должников', 'Баланс ниже минус порога.')}
      ${field('Порог долга, UZS', 'debt_block_threshold', 'number', true, 'min="0" step="1" value="' + Math.round(Number(s.debt_block_threshold)) + '"')}
      ${sel('block_mode', 'Способ блокировки', [['address_list', 'address-list + страница-заглушка'], ['reject', 'Access-Reject (полный отказ)']])}
      ${field('Имя address-list', 'block_address_list', 'text', true, 'value="' + esc(s.block_address_list) + '"')}
      ${field('Address-list для АКТИВНЫХ абонентов (напр. crb_auth_list; пусто = не добавлять)', 'allow_address_list', 'text', false, 'value="' + esc(s.allow_address_list || '') + '" maxlength="40"')}
      ${field('IP этого сервера (RADIUS и заглушка)', 'radius_server_ip', 'text', true, 'value="' + esc(s.radius_server_ip) + '"')}
      ${sel('rate_change_mode', 'При смене скорости у онлайн-абонента', [['disconnect', 'Переподключить (Disconnect)'], ['coa', 'Изменить на лету (CoA)'], ['next_login', 'При следующем входе']])}
      ${field('Макс. переподключений за цикл', 'max_disconnects_per_run', 'number', true, 'min="0" value="' + s.max_disconnects_per_run + '"')}
      ${field('Макс. новых блокировок за цикл', 'max_new_blocks_per_run', 'number', true, 'min="0" value="' + s.max_new_blocks_per_run + '"')}
      ${chk('auto_charge_enabled', 'Автоначисление абонплаты раз в сутки', 'Тот же расчёт, что кнопка «Выполнить начисление».')}
      ${field('Час запуска автоначисления (0–23)', 'auto_charge_hour', 'number', true, 'min="0" max="23" value="' + s.auto_charge_hour + '"')}
      ${field('Заголовок страницы для должников', 'notice_title', 'text', true, 'maxlength="120" value="' + esc(s.notice_title) + '"')}
      <div class="field full-row"><label>Текст страницы для должников (контакты, реквизиты)</label><textarea name="notice_text" maxlength="1000" required>${esc(s.notice_text)}</textarea></div>
    </div>${formButtons()}</form>`, async (f) => {
      const d = {};
      const B = ['radius_enabled', 'disconnect_enabled', 'debt_block_enabled', 'auto_charge_enabled'];
      B.forEach(k => d[k] = f.get(k) === 'on');
      ['block_mode', 'block_address_list', 'allow_address_list', 'rate_change_mode', 'radius_server_ip', 'notice_title', 'notice_text'].forEach(k => d[k] = f.get(k));
      ['debt_block_threshold', 'max_disconnects_per_run', 'max_new_blocks_per_run', 'auto_charge_hour'].forEach(k => d[k] = Number(f.get(k)));
      const on = B.filter(k => d[k] && !s[k]);
      if (on.length && !confirm('Включаются: ' + on.join(', ') + '. Продолжить?')) throw new Error('Отменено');
      await api('/api/radius/settings', {method: 'PUT', body: JSON.stringify(d)});
      notify('Настройки сохранены'); S = null; load();
    });
  };
})();
