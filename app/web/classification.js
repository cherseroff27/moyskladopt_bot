/* Общий кабинет управляет входом и навигацией, этот модуль — только разметкой. */
'use strict';
window.EClassification = (() => {
  const $ = id => document.getElementById(id);
  const state = {
    status: 'new', query: '', offset: 0, limit: 12, hasNext: false,
    rows: [], current: null, selected: new Set(), businesses: [],
    started: false, busy: false, writing: false,
  };
  let searchTimer;
  const labels = {new:'Новый', classified:'Размечен', none:'Без категории', deferred:'Отложен'};
  const icons = {restaurant:'🍽️', cafe:'☕', coffee_shop:'🥤', fastfood:'🍔',
    confectionery_production:'🏭', confectioners:'🧁', bakery:'🥖', grocery:'🛒',
    production:'🏭', pizzeria:'🍕', supermarket:'🏬', sushi_asian:'🍣'};
  const number = new Intl.NumberFormat('ru-RU');
  const date = new Intl.DateTimeFormat('ru-RU', {timeZone:'Europe/Moscow', dateStyle:'short', timeStyle:'short'});
  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  }
  function message(text, error = false) {
    $('message').textContent = text;
    $('message').className = error ? 'error' : 'ok';
  }
  async function api(url, body) {
    const response = await fetch(url, {credentials:'same-origin', cache:'no-store',
      ...(body === undefined ? {} : {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)})});
    let data;
    try { data = await response.json(); } catch { throw new Error('Сервер недоступен. Повторите попытку.'); }
    if (!response.ok) {
      const error = new Error(data.error || 'Ошибка запроса');
      error.conflict = response.status === 409; throw error;
    }
    return data;
  }
  function picture(id, large = false) {
    const image = document.createElement('img');
    image.src = '/api/items/' + encodeURIComponent(id) + '/photo';
    image.alt = ''; image.loading = large ? 'eager' : 'lazy'; image.draggable = false;
    image.onerror = () => image.replaceWith(node('div','Фото нет','placeholder'));
    return image;
  }
  function dirty() {
    const item = state.current;
    return Boolean(item && ([...item.business_codes].sort().join(',') !== [...state.selected].sort().join(',') ||
      $('note').value !== (item.note || '')));
  }
  function mayLeave() {
    if (state.writing) { message('Дождитесь сохранения.', true); return false; }
    return !dirty() || window.confirm('Корзины и заметка не сохранены. Перейти без сохранения?');
  }
  function discard() { state.current = null; state.selected.clear(); }
  function controls() {
    const root = $('classification-section'), busy = state.busy, hasItem = Boolean(state.current);
    root.setAttribute('aria-busy', String(busy));
    for (const control of root.querySelectorAll('.toolbar input,.toolbar select,.toolbar button,.classification-metric,#class-refresh,#reset-all,.card')) control.disabled = busy;
    for (const control of root.querySelectorAll('.actions button,.basket,#note')) control.disabled = busy || !hasItem;
    $('prev').disabled = busy || state.offset === 0;
    $('next').disabled = busy || !state.hasNext;
    $('product').draggable = !busy && hasItem;
  }
  async function run(task, writing = false) {
    if (state.busy) return;
    clearTimeout(searchTimer);
    state.busy = true; state.writing = writing; controls();
    try { await task(); } catch(error) { message(error.message, true); }
    finally { state.writing = false; state.busy = false; controls(); }
  }
  function renderBaskets() {
    const area = $('baskets'); area.replaceChildren();
    for (const business of state.businesses.filter(row => row.assignable)) {
      const selected = state.selected.has(business.code);
      const button = node('button','','basket' + (selected ? ' selected' : ''));
      button.type = 'button'; button.dataset.code = business.code;
      button.setAttribute('aria-pressed',String(selected));
      button.append(node('span',icons[business.code] || '📦'));
      const label = node('span',''); label.append(node('strong',business.name),
        node('small',selected ? 'Товар в корзине' : 'Нажмите или перетащите'));
      button.append(label);
      button.addEventListener('click', () => {
        if (!state.current || state.busy) return;
        if (state.selected.has(business.code)) state.selected.delete(business.code);
        else state.selected.add(business.code);
        renderBaskets(); controls();
      });
      button.addEventListener('dragover', event => {
        if (!state.busy && state.current && event.dataTransfer.types.includes('text/plain')) {
          event.preventDefault(); button.classList.add('drag-over');
        }
      });
      button.addEventListener('dragleave', () => button.classList.remove('drag-over'));
      button.addEventListener('drop', event => {
        event.preventDefault(); button.classList.remove('drag-over');
        const id = event.dataTransfer.getData('text/plain');
        if (state.busy || !state.rows.some(row => row.item_id === id)) return;
        if (state.current?.item_id !== id && !mayLeave()) return;
        run(async () => {
          if (state.current?.item_id !== id) await open(id);
          if (state.current?.item_id === id) { state.selected.add(business.code); renderBaskets(); }
        });
      });
      area.append(button);
    }
    controls();
  }
  function renderQueue() {
    const area = $('queue'); area.replaceChildren();
    if (!state.rows.length) area.append(node('p','В этой очереди больше нет товаров.','muted'));
    for (const item of state.rows) {
      const card = node('button','','card' + (state.current?.item_id === item.item_id ? ' active' : ''));
      card.type = 'button'; card.draggable = true;
      card.setAttribute('aria-pressed',String(state.current?.item_id === item.item_id));
      card.addEventListener('dragstart', event => {
        if (state.busy) event.preventDefault();
        else event.dataTransfer.setData('text/plain',item.item_id);
      });
      card.append(picture(item.item_id),node('strong',item.name));
      card.title = (item.group_path || 'Без группы') + ' · ' + labels[item.status];
      card.addEventListener('click', () => {
        if (state.busy || state.current?.item_id === item.item_id || !mayLeave()) return;
        run(() => open(item.item_id));
      });
      area.append(card);
    }
    $('page').textContent = 'Страница ' + (Math.floor(state.offset/state.limit)+1);
    controls();
  }
  function renderItem(item, history) {
    state.current = item; state.selected = new Set(item.business_codes);
    $('note').value = item.note || '';
    const area = $('product'); area.replaceChildren();
    area.ondragstart = event => {
      if (state.busy) event.preventDefault();
      else event.dataTransfer.setData('text/plain',item.item_id);
    };
    const info = node('div','');
    info.append(node('h2',item.name),node('p',
      (item.group_path || 'Без группы') + (item.article ? ' · ' + item.article : '') +
      ' · ' + labels[item.status] + ' · версия ' + item.version,'meta'));
    area.append(picture(item.item_id,true),info);
    const log = $('history'); log.replaceChildren();
    if (!history.length) log.append(node('p','Правок ещё нет.','muted'));
    for (const entry of history) {
      const names = (entry.after.business_codes || []).map(code => state.businesses.find(row => row.code === code)?.name || code).join(', ');
      log.append(node('p','Версия ' + entry.version + ': сотрудник ' + entry.actor_telegram_id +
        ' · ' + date.format(new Date(entry.created_at)) + ' МСК · ' +
        (names || labels[entry.after.status]) + (entry.after.note ? ' · ' + entry.after.note : ''),'history-row'));
    }
    renderBaskets(); renderQueue();
  }
  function clearItem(text) {
    discard(); $('note').value = ''; $('history').replaceChildren();
    $('product').replaceChildren(node('p',text,'muted')); $('product').ondragstart = null;
    renderBaskets(); renderQueue();
  }
  async function readItem(id) {
    const path = '/api/items/' + encodeURIComponent(id);
    return Promise.all([api(path),api(path+'/history')]);
  }
  async function open(id) {
    const [item,history] = await readItem(id);
    renderItem(item,history); message('');
  }
  function appliedFilters() {
    $('filter').value=state.status; $('search').value=state.query;
    for (const button of $('classification-section').querySelectorAll('.classification-metric')) {
      button.setAttribute('aria-pressed',String(button.dataset.status === state.status));
    }
  }
  async function loadQueue(status=state.status, query=state.query, offset=state.offset, preferred=null) {
    let rows;
    while (true) {
      const params = new URLSearchParams({status,q:query,limit:String(state.limit+1),offset:String(offset)});
      rows = await api('/api/queue?' + params);
      if (rows.length || !offset) break;
      offset = Math.max(0,offset-state.limit);
    }
    const visible = rows.slice(0,state.limit);
    const candidate = visible.find(item => item.item_id === preferred) || visible[0];
    const details = candidate ? await readItem(candidate.item_id) : null;
    // Состояние очереди и карточки меняется совместно только после успешного чтения.
    state.status=status; state.query=query; state.offset=offset; state.rows=visible;
    state.hasNext=rows.length>state.limit; appliedFilters();
    if (details) renderItem(...details);
    else clearItem('Очередь закончилась. Выберите другой статус.');
  }
  async function refreshSummary() {
    try {
      const result = await api('/api/classification/summary');
      $('metric-all').textContent = number.format(result.total);
      for (const key of Object.keys(labels)) $('metric-'+key).textContent = number.format(result.counts[key]);
      const completed = result.counts.classified + result.counts.none;
      $('class-progress').max = result.total || 1; $('class-progress').value = completed;
      $('class-progress-text').textContent = 'Обработано ' + number.format(completed) + ' из ' +
        number.format(result.total) + ' (' + (result.total ? Math.round(completed/result.total*100) : 0) +
        '%). Отложенные товары не считаются завершёнными.';
    } catch (error) {
      for (const key of ['all',...Object.keys(labels)]) $('metric-'+key).textContent = '—';
      $('class-progress').value = 0;
      $('class-progress-text').textContent = 'Не удалось получить прогресс. Обновите страницу или нажмите «Обновить».';
    }
  }
  function filter(status, query) {
    clearTimeout(searchTimer);
    if (state.busy) return;
    if (!mayLeave()) { appliedFilters(); return; }
    run(async () => {
      try { await loadQueue(status,query.trim(),0); message(''); }
      catch(error) { appliedFilters(); throw error; }
    });
  }
  function page(delta) {
    if (state.busy || !mayLeave()) return;
    run(async () => { await loadQueue(state.status,state.query,Math.max(0,state.offset+delta*state.limit)); message(''); });
  }
  function save(status) {
    const item = state.current;
    if (!item || state.busy) return;
    if (status === 'classified' && !state.selected.size) {
      message('Выберите хотя бы одну корзину или нажмите «Нет подходящей корзины».',true); return;
    }
    run(async () => {
      const index = state.rows.findIndex(row => row.item_id === item.item_id);
      const preferred = (state.rows[index+1] || state.rows[index-1])?.item_id;
      let saved;
      try {
        saved = await api('/api/items/'+encodeURIComponent(item.item_id),{
          status,version:item.version,business_codes:status==='classified'?[...state.selected]:[],note:$('note').value});
      } catch(error) {
        if (!error.conflict) throw error;
        clearItem('Карточка устарела. Обновите очередь.');
        try { await loadQueue(state.status,state.query,state.offset,item.item_id); }
        catch { message('Товар изменён другим сотрудником. Обновите очередь.',true); return; }
        message('Товар изменён другим сотрудником. Карточка обновлена; проверьте корзины заново.',true);
        await refreshSummary(); return;
      }
      clearItem('Сохранено. Загружаем следующий товар…');
      await refreshSummary();
      try {
        await loadQueue(state.status,state.query,state.offset,preferred);
        message('Сохранено: '+labels[saved.status]+', версия '+saved.version+'.');
      } catch {
        message('Решение сохранено, но следующая карточка не загрузилась. Нажмите «Обновить».',true);
      }
    },true);
  }
  function resetAll() {
    if (state.busy || !mayLeave()) return;
    run(async () => {
      const preview = await api('/api/reset-preview');
      if (!preview.changed) { message('Все товары уже в исходном состоянии.'); return; }
      const entered = window.prompt('Сбросить классификацию '+preview.changed+' товаров из '+preview.products+
        '? История сохранится. Для подтверждения введите СБРОСИТЬ ВСЁ:');
      if (entered !== 'СБРОСИТЬ ВСЁ') return;
      const result = await api('/api/reset-all',{confirmation:'СБРОСИТЬ ВСЁ',expected_changed:preview.changed});
      state.rows=[]; state.status='new'; state.query=''; state.offset=0; state.hasNext=false; appliedFilters();
      clearItem('Классификация сброшена. Загружаем очередь…');
      await refreshSummary();
      try { await loadQueue('new','',0); message('Сброшено товаров: '+result.reset+'. История сохранена.'); }
      catch { message('Классификация сброшена. Нажмите «Обновить», чтобы загрузить очередь.',true); }
    },true);
  }
  function refresh() {
    if (state.busy || !mayLeave()) return;
    run(async () => {
      // Повторная загрузка справочника позволяет восстановиться после сетевой ошибки.
      state.businesses = await api('/api/businesses'); renderBaskets();
      await refreshSummary(); await loadQueue(state.status,state.query,state.offset,state.current?.item_id); message('');
    });
  }
  function start(profile) {
    if (state.started) return;
    state.started=true;
    $('admin-reset').hidden=!profile.can_reset;
    $('class-filters').addEventListener('submit',event => {event.preventDefault();filter($('filter').value,$('search').value);});
    $('filter').addEventListener('change',()=>filter($('filter').value,$('search').value));
    $('search').addEventListener('input',()=>{
      clearTimeout(searchTimer);
      searchTimer=setTimeout(()=>filter($('filter').value,$('search').value),400);
    });
    for (const button of $('classification-section').querySelectorAll('.classification-metric')) {
      button.addEventListener('click',()=>filter(button.dataset.status,$('search').value));
    }
    $('save').addEventListener('click',()=>save('classified'));
    $('none').addEventListener('click',()=>save('none'));
    $('defer').addEventListener('click',()=>save('deferred'));
    $('prev').addEventListener('click',()=>page(-1));
    $('next').addEventListener('click',()=>page(1));
    $('class-refresh').addEventListener('click',refresh);
    $('reset-all').addEventListener('click',resetAll);
    window.addEventListener('beforeunload',event=>{
      if(dirty()||state.writing){event.preventDefault();event.returnValue='';}
    });
    appliedFilters(); refresh();
  }
  return {start,mayLeave,discard};
})();
