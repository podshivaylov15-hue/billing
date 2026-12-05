/* Платёжные системы (0.4.0): настройки Payme / Paynet, способы ручной оплаты, транзакции. */
(function () {
  const nav = document.querySelector('[data-view="paygw"]');
  if (!nav) return;
  const NAMES = {payme: 'Payme (Merchant API)', paynet: 'Paynet (UWS)'};
  const ST = {1: 'Создана', 2: 'Проведена', '-1': 'Отменена', '-2': 'Отменена после проведения'};
  const yn = (v) => v ? '<span class="badge green">Вкл</span>' : '<span class="badge gray">Выкл</span>';

  async function load() {
    try {
      const d = await api('/api/payment-settings');
      $('paygw-gateways').innerHTML = '<div class="payment-note warning"><b>Важно:</b> Payme и Paynet обращаются к вам по HTTPS и доменному имени. Пока на сервере нет HTTPS, включать их нельзя. Адрес, который нужно указать в кабинете, показан ниже.</div>' +
        d.gateways.map(g => `<div class="status-row"><span><b>${NAMES[g.provider]}</b><div class="secondary-cell">Адрес (path): ${esc(g.endpoint_path)} · логин: ${esc(g.login || '—')} · ключ: ${g.has_secret ? 'задан' : '<b>не задан</b>'} · поле: ${esc(g.account_field)} → ${esc(g.account_lookup)}${g.sandbox ? ' · песочница' : ''} · сумма ${money(g.min_amount)} — ${money(g.max_amount)}${g.allowed_ips ? ' · IP: ' + esc(g.allowed_ips) : ''}</div></span><span>${yn(g.enabled)} <button class="btn" data-gw="${g.provider}">Настроить</button></span></div>`).join('');
      document.querySelectorAll('[data-gw]').forEach(b => b.onclick = () => edit(d.gateways.find(x => x.provider === b.dataset.gw)));
      $('paygw-methods').innerHTML = table(d.methods.map(m => [esc(m.title), esc(m.code), yn(m.enabled), `<button class="link-btn" data-m="${m.code}" data-e="${m.enabled ? 0 : 1}">${m.enabled ? 'Выключить' : 'Включить'}</button>`]), ['Название', 'Код', 'Статус', '']);
      document.querySelectorAll('[data-m]').forEach(b => b.onclick = async () => {
        try { await api('/api/payment-settings/methods/' + b.dataset.m, {method: 'PUT', body: JSON.stringify({enabled: b.dataset.e === '1'})}); load(); } catch (e) { notify(e.message, true); }
      });
      const tx = await api('/api/payment-settings/transactions');
      $('paygw-tx').innerHTML = table(tx.map(t => [esc(t.provider), esc(t.external_id), esc(t.full_name) + '<div class="secondary-cell">' + esc(t.account_no) + '</div>', money(t.amount), esc(ST[t.state] || t.state), new Date(Number(t.create_time)).toLocaleString('ru-RU')]), ['Система', 'ID транзакции', 'Абонент', 'Сумма', 'Состояние', 'Время']);
    } catch (e) { notify(e.message, true); }
  }

  function edit(g) {
    const isPayme = g.provider === 'payme';
    modal(NAMES[g.provider], `<form><div class="form-grid">
      <div class="field full-row"><label><input type="checkbox" name="enabled" ${g.enabled ? 'checked' : ''}> Принимать запросы платёжной системы</label></div>
      ${field(isPayme ? 'Merchant ID (для справки)' : 'Service ID', isPayme ? 'merchant_id' : 'service_id', 'text', false, 'value="' + esc(isPayme ? g.merchant_id : g.service_id) + '"')}
      ${field('Логин Basic-авторизации', 'login', 'text', true, 'value="' + esc(g.login || (isPayme ? 'Paycom' : '')) + '"')}
      ${field(isPayme ? 'Ключ (пароль) Payme' : 'Пароль Paynet', 'secret', 'password', false, 'placeholder="' + (g.has_secret ? 'оставьте пустым, чтобы не менять' : 'обязательно') + '" autocomplete="new-password"')}
      <div class="field"><label>По какому полю искать абонента</label><select name="account_lookup">${[['pppoe_username','Логин PPPoE'],['account_no','Лицевой счёт'],['contract_no','Номер договора'],['phone','Телефон']].map(o => `<option value="${o[0]}" ${g.account_lookup === o[0] ? 'selected' : ''}>${o[1]}</option>`).join('')}</select></div>
      <div class="field"><label><input type="checkbox" name="sandbox" ${g.sandbox ? 'checked' : ''}> Песочница (тестовый режим, только пометка)</label></div>
      ${field('Имя поля счёта в запросе платёжной системы (напр. login)', 'account_field', 'text', true, 'value="' + esc(g.account_field) + '"')}
      ${field('Мин. сумма, UZS', 'min_amount', 'number', true, 'min="0" value="' + Math.round(g.min_amount) + '"')}
      ${field('Макс. сумма, UZS', 'max_amount', 'number', true, 'min="0" value="' + Math.round(g.max_amount) + '"')}
      <div class="field full-row"><label>Разрешённые IP/подсети (через запятую; пусто = любые)</label><textarea name="allowed_ips">${esc(g.allowed_ips)}</textarea></div>
    </div>${formButtons()}</form>`, async (f) => {
      const d = {enabled: f.get('enabled') === 'on'};
      ['login', 'account_field', 'allowed_ips', 'account_lookup'].forEach(k => d[k] = f.get(k));
      d.sandbox = f.get('sandbox') === 'on';
      d[isPayme ? 'merchant_id' : 'service_id'] = f.get(isPayme ? 'merchant_id' : 'service_id');
      ['min_amount', 'max_amount'].forEach(k => d[k] = Number(f.get(k)));
      if (f.get('secret')) d.secret = f.get('secret');
      if (d.enabled && !g.enabled && !confirm('Включить приём платежей ' + NAMES[g.provider] + '? Деньги будут зачисляться на лицевые счета автоматически.')) throw new Error('Отменено');
      await api('/api/payment-settings/gateway/' + g.provider, {method: 'PUT', body: JSON.stringify(d)});
      notify('Сохранено'); load();
    });
  }
  nav.addEventListener('click', () => setTimeout(() => { $('view-title').textContent = 'Платёжные системы'; load(); }, 0));
  $('paygw-refresh').onclick = load;
})();
