'use strict';

window.ESupply = (() => {
  const $ = id => document.getElementById(id);
  const fmtDate = value => new Intl.DateTimeFormat('ru-RU', {timeZone:'Europe/Moscow', dateStyle:'short', timeStyle:'short'}).format(new Date(value)) + ' МСК';
  // Decimal из БД передаётся строкой; не переводим количество в float.
  const quantity = (value, unit) => String(value).replace(/(\.\d*?[1-9])0+$|\.0+$/, '$1').replace('.', ',') + ' ' + unit;
  let mode = 'list', page = 1, total = 0, pageSize = 30, generation = 0, detailGeneration = 0, active = null, started = false;
  const statuses = {new:'Новая', reviewing:'На рассмотрении', planned:'В плане закупки', ordered:'Заказано поставщику', fulfilled:'Поставка подтверждена', declined:'Не сможем заказать', cancelled:'Отменена клиентом'};

  function element(tag, value, className) {
    const node = document.createElement(tag);
    if (value !== undefined) node.textContent = value;
    if (className) node.className = className;
    return node;
  }
  function block(title, subtitle) {
    const div = element('div');
    div.append(element('strong', title));
    if (subtitle) div.append(element('small', subtitle));
    return div;
  }
  function message(id, text, error = false) {
    $(id).textContent = text;
    $(id).classList.toggle('error', error);
  }
  async function request(url, body) {
    const response = await fetch(url, {
      method: body === undefined ? 'GET' : 'POST',
      credentials: 'same-origin', cache: 'no-store',
      ...(body === undefined ? {} : {headers: {'Content-Type':'application/json'}, body: JSON.stringify(body)})
    });
    let data;
    try { data = await response.json(); } catch { throw new Error('Сервер недоступен. Повторите попытку.'); }
    if (!response.ok) {
      if (response.status === 403) location.replace('/');
      const error = new Error(data.error || 'Ошибка запроса');
      error.status = response.status;
      throw error;
    }
    return data;
  }
  function renderRows(items) {
    const area = $(mode === 'list' ? 'supply-items' : 'demand-items');
    area.replaceChildren();
    for (const item of items) {
      const row = element('article', undefined, 'request-row');
      if (mode === 'list') {
        row.append(block(item.product_name, '№' + item.id + ' · ' + fmtDate(item.created_at)),
          block(item.organization || item.client_name || 'Клиент', item.organization ? item.client_name : null),
          block(quantity(item.quantity, item.unit), item.warehouse_name));
        const actions = element('div');
        const status = element('small', item.status_label, 'request-status');
        status.dataset.status = item.status;
        actions.append(status);
        const button = element('button', 'Открыть');
        button.type = 'button'; button.addEventListener('click', () => open(item.id));
        actions.append(button); row.append(actions);
      } else {
        row.append(block(item.product_name, item.catalog_item ? 'Из каталога' : 'Свободный текст'),
          block(quantity(item.quantity, item.unit), item.warehouse_name),
          block('Заявок: ' + item.request_count, 'Клиентов: ' + item.client_count));
      }
      area.append(row);
    }
    if (!items.length) area.append(element('p', 'Ничего не найдено.', 'muted'));
    if (items.length) window.EVisual?.listEntrance(area);
  }
  function pager() {
    $('supply-page').textContent = 'Страница ' + page;
    $('supply-prev').disabled = page <= 1;
    $('supply-next').disabled = page * pageSize >= total || page >= 10000;
  }
  async function load() {
    const seq = ++generation;
    const params = mode === 'list' ? new URLSearchParams(new FormData($('supply-filters'))) : new URLSearchParams();
    params.set('page', String(page));
    const endpoint = mode === 'list' ? '/api/supply-requests?' : '/api/supply-requests/demand?';
    message('supply-message', 'Загрузка…');
    try {
      const data = await request(endpoint + params);
      if (seq !== generation) return;
      total = data.total; pageSize = data.page_size;
      if (!data.items.length && page > 1) { page = Math.max(1, Math.ceil(total / pageSize)); return load(); }
      $(mode === 'list' ? 'supply-count' : 'demand-count').textContent = (mode === 'list' ? 'Заявок: ' : 'Позиций: ') + total;
      renderRows(data.items); pager();
      message('supply-message', '');
    } catch (error) {
      if (seq === generation) {
        $(mode === 'list' ? 'supply-items' : 'demand-items').replaceChildren();
        $(mode === 'list' ? 'supply-count' : 'demand-count').textContent = '';
        total = 0; pager(); message('supply-message', error.message, true);
      }
    }
  }
  function switchMode(next) {
    if (next === mode) return;
    mode = next; page = 1;
    $('supply-list-view').hidden = mode !== 'list';
    $('supply-demand-view').hidden = mode !== 'demand';
    $('supply-list-tab').setAttribute('aria-pressed', String(mode === 'list'));
    $('supply-demand-tab').setAttribute('aria-pressed', String(mode === 'demand'));
    load();
  }
  function renderDetail(item) {
    active = item;
    $('detail-title').textContent = 'Заявка №' + item.id;
    const fields = element('dl', undefined, 'detail-fields');
    for (const [label, value] of [
      ['Товар',item.product_name],['Количество',quantity(item.quantity,item.unit)],
      ['Торговая точка',item.warehouse_name],['Статус',item.status_label],
      ['Клиент',item.client_name],['Организация',item.organization],['Телефон',item.phone],
      ['Комментарий клиента',item.comment],['Комментарий сотрудника',item.staff_comment],
      ['Создана',fmtDate(item.created_at)],['Обновлена',fmtDate(item.updated_at)]
    ]) fields.append(element('dt',label),element('dd',value || '—'));
    const history = element('ol', undefined, 'detail-history');
    for (const h of item.history) history.append(element('li',
      fmtDate(h.created_at) + ' · ' + (h.from ? statuses[h.from] + ' → ' : '') + statuses[h.to] +
      ' · ID ' + h.actor + (h.comment ? ' · ' + h.comment : '')));
    $('detail-body').replaceChildren(fields,element('h2','История изменений'),history);
    if (!item.history.length) history.append(element('li','Записей пока нет.'));
    $('detail-form').hidden = !item.transitions.length;
    $('detail-status').replaceChildren(element('option','Выберите статус'));
    $('detail-status').firstChild.value = '';
    for (const next of item.transitions) {
      const option = element('option',next.label); option.value = next.value; $('detail-status').append(option);
    }
    $('detail-reason').value = ''; updateReason();
  }
  function updateReason() {
    const required = $('detail-status').value === 'declined';
    $('detail-reason').required = required;
    $('detail-reason').minLength = required ? 10 : 0;
    $('detail-hint').textContent = required ? 'Укажите причину отказа — минимум 10 символов.' : 'Комментарий необязателен; он доступен клиенту.';
  }
  async function open(id, keepMessage = '') {
    const seq = ++detailGeneration;
    active = null; $('detail-form').hidden = true; $('detail-body').replaceChildren();
    $('detail-title').textContent = 'Заявка №' + id;
    message('detail-message','Загрузка…');
    if (!$('supply-detail').open) $('supply-detail').showModal();
    try {
      const item = await request('/api/supply-requests/' + encodeURIComponent(id));
      if (seq !== detailGeneration) return;
      renderDetail(item); message('detail-message',keepMessage);
    } catch (error) {
      if (seq === detailGeneration) message('detail-message',error.message,true);
    }
  }
  async function save(event) {
    event.preventDefault();
    if (!active || $('detail-submit').disabled) return;
    const id = active.id, expected = active.status, status = $('detail-status').value;
    if (!status || !window.confirm('Изменить статус заявки №' + id + ' на «' + statuses[status] + '»?')) return;
    $('detail-submit').disabled = true;
    try {
      const result = await request('/api/supply-requests/' + encodeURIComponent(id) + '/status',
        {status, expected_status:expected, reason:$('detail-reason').value});
      const notificationText = {disabled:' В локальном режиме Telegram не отправляется.', sent:' Клиент уведомлён.', failed:' Telegram не доставил уведомление.', not_sent:' Нет получателя Telegram.'};
      await open(id, 'Статус сохранён.' + (notificationText[result.notification] || ''));
      await load();
    } catch (error) {
      if (error.status === 409) { await open(id, 'Статус изменился другим сотрудником. Проверьте карточку.'); await load(); }
      else message('detail-message',error.message,true);
    } finally { $('detail-submit').disabled = false; }
  }
  function start() {
    if (started) return;
    started = true;
    $('supply-filters').addEventListener('submit', event => {event.preventDefault(); page = 1; load();});
    $('supply-filters').addEventListener('reset', () => {setTimeout(() => {page = 1; load();}, 0);});
    $('supply-list-tab').addEventListener('click', () => switchMode('list'));
    $('supply-demand-tab').addEventListener('click', () => switchMode('demand'));
    $('supply-refresh').addEventListener('click',load); $('demand-refresh').addEventListener('click',load);
    $('supply-prev').addEventListener('click',() => {if (page > 1) {page--; load();}});
    $('supply-next').addEventListener('click',() => {if (page * pageSize < total) {page++; load();}});
    $('detail-close').addEventListener('click',() => {if (!$('detail-submit').disabled) $('supply-detail').close();});
    $('supply-detail').addEventListener('cancel',event => {if ($('detail-submit').disabled) event.preventDefault();});
    $('supply-detail').addEventListener('close',() => {detailGeneration++; active = null;});
    $('detail-status').addEventListener('change',updateReason);
    $('detail-form').addEventListener('submit',save);
    load();
  }
  return {start};
})();
