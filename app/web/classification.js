/* Общий кабинет управляет входом и навигацией, этот модуль — только разметкой. */
'use strict';
window.EClassification = (() => {
  const $ = id => document.getElementById(id);
  const state = {
    status: 'new', query: '', offset: 0, limit: 12, hasNext: false,
    rows: [], current: null, selected: new Set(), businesses: [],
    started: false, busy: false, writing: false,
    batch: false, batchItems: new Map(), batchCodes: new Set(), anchor: null,
  };
  let searchTimer, marquee = null, suppressClick = false, groupDragging = false;
  const BATCH_LIMIT = 100;
  const keys=['Digit1','Digit2','Digit3','Digit4','Digit5','Digit6','Digit7','Digit8','Digit9','Digit0','Minus','Equal'];
  const keyLabels=['1','2','3','4','5','6','7','8','9','0','−','='];
  let changes=0, combo=0, best=0, lastPresentedId=null;
  function renderSession() {
    const next=combo<3?3:combo<5?5:combo<10?10:(Math.floor(combo/5)+1)*5;
    $('class-session').textContent=number.format(changes);
    $('class-combo').textContent='×'+number.format(combo);
    $('class-best').textContent=number.format(best);
    $('class-combo-next').textContent=combo?'До ×'+next+': '+(next-combo):'Первое решение';
    $('class-combo-progress').max=next;
    $('class-combo-progress').value=combo;
    $('class-combo-panel').dataset.level=combo>=10?'max':combo>=3?'hot':'base';
  }
  function breakSeries() { combo=0; renderSession(); }
  function recordDecision(count, complete) {
    changes+=count;
    combo=count>0&&complete?combo+1:0;
    best=Math.max(best,combo);
    renderSession();
    if(count>0&&complete) visual('stationCombo',$('class-combo-panel'),combo,combo===3||combo===5||combo%5===0);
  }
  const labels = {new:'Новый', classified:'Размечен', none:'Без категории', deferred:'Отложен'};
  const icons = {restaurant:'Utensils', cafe:'Coffee', coffee_shop:'CupSoda', fastfood:'Sandwich',
    confectionery_production:'Factory', confectioners:'CakeSlice', bakery:'Croissant', grocery:'ShoppingBasket',
    production:'Factory', pizzeria:'Pizza', supermarket:'ShoppingCart', sushi_asian:'Fish'};
  // All effects are optional decoration: a missing library cannot prevent a write or change a decision.
  function visual(method,...args) {
    try { return window.EVisual?.[method]?.(...args); } catch { return undefined; }
  }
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
  function picture(id, large = false, digest = null, message = 'Фото недоступно') {
    const image = document.createElement('img');
    image.src = '/api/items/' + encodeURIComponent(id) + (digest ? '/photos/' + digest : '/photo');
    image.alt = ''; image.loading = large ? 'eager' : 'lazy'; image.draggable = false;
    image.onerror = () => {
      const placeholder=node('div',undefined,'placeholder');
      const glyph=visual('icon','ImageOff'); if(glyph) placeholder.append(glyph);
      placeholder.append(node('span',message));
      image.replaceWith(placeholder);
    };
    return image;
  }
  function dirty() {
    const item = state.current;
    return Boolean(item && ([...item.business_codes].sort().join(',') !== [...state.selected].sort().join(',') ||
      $('note').value !== (item.note || '')));
  }
  function mayLeave() {
    if (state.writing) { message('Дождитесь сохранения.', true); return false; }
    if (state.batch && state.batchItems.size) return window.confirm('Группа не сохранена. Снять выделение и выйти?');
    return !dirty() || window.confirm('Корзины и заметка не сохранены. Перейти без сохранения?');
  }
  function clearSingle() { state.current = null; state.selected.clear(); }
  function clearBatch() { state.batchItems.clear(); state.batchCodes.clear(); state.anchor = null; groupDragging=false; }
  function discard() { clearSingle(); clearBatch(); changes=combo=best=0; renderSession(); setFocus(false); }
  function controls() {
    const root = $('classification-section'), busy = state.busy, hasItem = Boolean(state.current);
    root.setAttribute('aria-busy', String(busy));
    for (const control of root.querySelectorAll('.toolbar input,.toolbar select,.toolbar button,.classification-metric,#class-refresh,#reset-all,.card')) control.disabled = busy;
    for (const control of root.querySelectorAll('.actions button,.basket,#note')) control.disabled = busy || !hasItem;
    $('prev').disabled = busy || state.offset === 0;
    $('next').disabled = busy || !state.hasNext;
    $('product').draggable = !busy && hasItem && !state.batch;
    $('class-batch-mode').disabled = busy;
    $('reset-all').disabled = busy || state.batch;
    const count = state.batchItems.size;
    $('batch-drag').draggable=state.batch && !busy && count>0;
    $('batch-drag').setAttribute('aria-disabled',String(!$('batch-drag').draggable));
    for (const control of root.querySelectorAll('#batch-baskets button,#batch-selected-list button')) control.disabled = busy;
    $('batch-size').disabled=busy;
    $('batch-page-all').disabled = busy || !state.rows.length || state.rows.every(row=>state.batchItems.has(row.item_id));
    $('batch-clear').disabled = busy || (!count && !state.batchCodes.size);
    $('batch-add').disabled = busy || !count || !state.batchCodes.size;
    const hasAssignments = [...state.batchItems.values()].some(row=>row.status==='classified'||row.business_codes.length);
    $('batch-none').disabled = $('batch-defer').disabled = busy || !count || hasAssignments;
  }
  async function run(task, writing = false) {
    if (state.busy) return;
    clearTimeout(searchTimer);
    state.busy = true; state.writing = writing; controls();
    try { await task(); } catch(error) { message(error.message, true); }
    finally { state.writing = false; state.busy = false; controls(); }
  }
  function basketButton(business, single) {
    const button=node('button','','basket');
    button.type='button'; button.dataset.code=business.code;
    const index=state.businesses.filter(row=>row.assignable).findIndex(row=>row.code===business.code);
    const top=node('span',undefined,'basket-top');
    if(index<keys.length) {
      top.append(node('kbd',keyLabels[index]));
      button.setAttribute('aria-keyshortcuts',keyLabels[index]==='−'?'-':keyLabels[index]);
    }
    const check=node('span',undefined,'basket-check'), tick=visual('icon','Check');
    check.setAttribute('aria-hidden','true');
    if(tick) check.append(tick); else check.textContent='✓';
    top.append(check);
    const mouth=node('span',undefined,'crate-mouth'),load=node('span',undefined,'crate-load');
    load.hidden=true;load.setAttribute('aria-hidden','true');
    const packageIcon=visual('icon','Package'); if(packageIcon)load.append(packageIcon);
    load.append(node('span','','crate-load-text'));mouth.append(load);
    const front=node('span',undefined,'crate-front');
    const badge=node('span',undefined,'basket-icon'), glyph=visual('icon',icons[business.code]||'Package');
    badge.setAttribute('aria-hidden','true');
    if(glyph) badge.append(glyph); else badge.textContent='▣';
    const label=node('span',undefined,'basket-label');
    label.append(node('strong',business.name),node('small',single?'Нажмите или перетащите':'Выберите для группы'));
    front.append(badge,label);
    button.append(top,mouth,front);
    return button;
  }
  function fillCrate(button,chosen,text) {
    const load=button.querySelector('.crate-load');
    load.hidden=!chosen;
    load.querySelector('.crate-load-text').textContent=chosen?text:'';
  }
  function updateSingleBaskets() {
    $('single-count').textContent='Выбрано: '+state.selected.size;
    for(const button of $('baskets').querySelectorAll('button')) {
      const chosen=state.selected.has(button.dataset.code);
      button.classList.toggle('selected',chosen);
      button.setAttribute('aria-pressed',String(chosen));
      fillCrate(button,chosen,state.current?.name||'');
      button.querySelector('small').textContent=chosen?'На сохранение':'Нажмите или перетащите';
      if(chosen && state.current?.business_codes.includes(button.dataset.code)) button.querySelector('small').textContent='Товар в корзине';
    }
    controls();
  }
  function renderBaskets() {
    const area = $('baskets'); area.replaceChildren();
    for (const business of state.businesses.filter(row => row.assignable)) {
      const button=basketButton(business,true);
      button.addEventListener('click', () => {
        if (!state.current || state.busy) return;
        const chosen=!state.selected.has(business.code);
        if(chosen) state.selected.add(business.code); else state.selected.delete(business.code);
        updateSingleBaskets(); visual('basketPulse',button,chosen,$('product').querySelector('img')||$('product'));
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
          if (state.current?.item_id === id) {
            const chosen=!state.selected.has(business.code);
            state.selected.add(business.code); updateSingleBaskets();
            if(chosen) {
              const target=[...area.querySelectorAll('button')].find(el=>el.dataset.code===business.code);
              visual('basketPulse',target,true,$('product').querySelector('img')||$('product'));
            }
          }
        });
      });
      area.append(button);
    }
    updateSingleBaskets();
  }
  function renderQueue() {
    const area = $('queue'); area.replaceChildren();
    if (!state.rows.length) area.append(node('p','В этой очереди больше нет товаров.','muted'));
    for (const item of state.rows) {
      const chosen = state.batch ? state.batchItems.has(item.item_id) : state.current?.item_id === item.item_id;
      const card = node('button','','card' + (chosen ? ' active' : ''));
      card.type = 'button'; card.draggable = !state.batch; card.dataset.itemId = item.item_id;
      card.setAttribute('aria-pressed',String(chosen));
      card.addEventListener('dragstart', event => {
        if (state.busy || state.batch) event.preventDefault();
        else event.dataTransfer.setData('text/plain',item.item_id);
      });
      const statusBadge=node('span',labels[item.status]||'—','queue-state');
      statusBadge.dataset.status=item.status;
      card.append(picture(item.item_id),node('strong',item.name),statusBadge);
      card.title = (item.group_path || 'Без группы') + ' · ' + labels[item.status];
      card.addEventListener('click', event => {
        if (state.batch) {
          if (!state.busy && !suppressClick) batchClick(item,event.shiftKey);
          return;
        }
        if (state.busy || state.current?.item_id === item.item_id || !mayLeave()) return;
        run(() => open(item.item_id));
      });
      area.append(card);
    }
    $('page').textContent = 'Страница ' + (Math.floor(state.offset/state.limit)+1);
    $('queue-count').textContent='На странице: '+number.format(state.rows.length);
    area.classList.toggle('batch-selection',state.batch);
    if (state.batch) updateBatch();
    else visual('alignQueue',area,[...area.children].find(card=>card.dataset.itemId===state.current?.item_id));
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
    const info=node('div',undefined,'product-details'), status=node('span',labels[item.status]||'—','product-state');
    status.dataset.status=item.status;
    const meta=node('div',undefined,'product-meta');
    meta.append(status,node('span','Версия '+item.version,'muted'));
    info.append(meta,node('h2',item.name),node('p',
      (item.group_path || 'Без группы') + (item.article ? ' · Артикул '+item.article : ''),'meta'));
    const gallery = item.photo_gallery;
    const photos = Array.isArray(gallery?.photos) ? gallery.photos.filter(x => /^[0-9a-f]{64}$/.test(x)) : [];
    const emptyText = gallery?.state === 'empty' ? 'Фото нет' :
      gallery?.state === 'pending' ? 'Фото ещё не загружено' : 'Фото недоступно';
    area.append(picture(item.item_id,true,photos[0] || null,emptyText),info);
    if (photos.length > 1) {
      let index = 0;
      const controls = node('div',undefined,'product-meta');
      const prev = node('button','← Предыдущее'), next = node('button','Следующее →');
      const count = node('span',undefined,'muted');
      prev.type = next.type = 'button';
      function show() {
        area.firstChild.replaceWith(picture(item.item_id,true,photos[index]));
        count.textContent = 'Фото ' + (index + 1) + ' из ' + photos.length;
        prev.disabled = index === 0;
        next.disabled = index === photos.length - 1;
      }
      prev.onclick = () => { if (index > 0) { index--; show(); } };
      next.onclick = () => { if (index < photos.length - 1) { index++; show(); } };
      controls.append(prev,count,next); info.append(controls); show();
    }
    const log = $('history'); log.replaceChildren();
    if (!history.length) log.append(node('p','Правок ещё нет.','muted'));
    for (const entry of history) {
      const names = (entry.after.business_codes || []).map(code => state.businesses.find(row => row.code === code)?.name || code).join(', ');
      log.append(node('p','Версия ' + entry.version + ': сотрудник ' + entry.actor_telegram_id +
        ' · ' + date.format(new Date(entry.created_at)) + ' МСК · ' +
        (names || labels[entry.after.status]) + (entry.after.note ? ' · ' + entry.after.note : ''),'history-row'));
    }
    renderBaskets(); renderQueue();
    if(lastPresentedId!==item.item_id) {
      const follow=lastPresentedId!==null;
      lastPresentedId=item.item_id;
      visual('conveyor',area,area.parentElement?.querySelector('.belt-track'),follow);
    }
  }
  function clearItem(text) {
    clearSingle(); $('note').value = ''; $('history').replaceChildren();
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
    const details = candidate && !state.batch ? await readItem(candidate.item_id) : null;
    // Состояние очереди и карточки меняется совместно только после успешного чтения.
    state.status=status; state.query=query; state.offset=offset; state.rows=visible;
    state.hasNext=rows.length>state.limit; appliedFilters();
    state.anchor=null;
    if (state.batch) renderQueue();
    else if (details) renderItem(...details);
    else clearItem('Очередь закончилась. Выберите другой статус.');
  }
  async function refreshSummary() {
    try {
      const result = await api('/api/classification/summary');
      $('metric-all').textContent = number.format(result.total);
      for (const key of Object.keys(labels)) $('metric-'+key).textContent = number.format(result.counts[key]);
      const completed = result.counts.classified + result.counts.none;
      $('class-progress').max = result.total || 1; $('class-progress').value = completed;
      const ratio=result.total ? completed/result.total : 0;
      $('class-percent').textContent=Math.round(ratio*100)+'%';
      visual('ring',$('class-ring'),ratio);
      $('class-progress-text').textContent = 'Обработано ' + number.format(completed) + ' из ' +
        number.format(result.total) + ' (' + (result.total ? Math.round(completed/result.total*100) : 0) +
        '%). Отложенные товары не считаются завершёнными.';
    } catch (error) {
      for (const key of ['all',...Object.keys(labels)]) $('metric-'+key).textContent = '—';
      $('class-progress').value = 0;
      $('class-percent').textContent='—'; visual('ring',$('class-ring'),0);
      $('class-progress-text').textContent = 'Не удалось получить прогресс. Обновите страницу или нажмите «Обновить».';
    }
  }
  function filter(status, query) {
    clearTimeout(searchTimer);
    if (state.busy) return;
    if (!state.batch && !mayLeave()) { appliedFilters(); return; }
    run(async () => {
      try { await loadQueue(status,query.trim(),0); message(''); }
      catch(error) { appliedFilters(); throw error; }
    });
  }
  function page(delta) {
    if (state.busy || (!state.batch && !mayLeave())) return;
    run(async () => { await loadQueue(state.status,state.query,Math.max(0,state.offset+delta*state.limit)); message(''); });
  }
  function save(status) {
    const item = state.current;
    if (!item || state.busy || state.batch) return;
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
        breakSeries();
        if (!error.conflict) throw error;
        clearItem('Карточка устарела. Обновите очередь.');
        try { await loadQueue(state.status,state.query,state.offset,item.item_id); }
        catch { message('Товар изменён другим сотрудником. Обновите очередь.',true); return; }
        message('Товар изменён другим сотрудником. Карточка обновлена; проверьте корзины заново.',true);
        await refreshSummary(); return;
      }
      // A fulfilled POST means the transaction has committed. A failed or conflicting write never celebrates.
      const changed=Number.isSafeInteger(saved.version)&&saved.version>item.version?1:0;
      const complete=saved.status==='classified'||saved.status==='none';
      recordDecision(changed,complete);
      visual('confirmed','Сохранено: '+labels[saved.status],changed>0&&complete);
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
    if (state.busy || state.batch || !mayLeave()) return;
    run(async () => {
      const preview = await api('/api/reset-preview');
      if (!preview.changed) { message('Все товары уже в исходном состоянии.'); return; }
      const entered = window.prompt('Сбросить классификацию '+preview.changed+' товаров из '+preview.products+
        '? История сохранится. Для подтверждения введите СБРОСИТЬ ВСЁ:');
      if (entered !== 'СБРОСИТЬ ВСЁ') return;
      const result = await api('/api/reset-all',{confirmation:'СБРОСИТЬ ВСЁ',expected_changed:preview.changed});
      changes=combo=best=0; renderSession();
      state.rows=[]; state.status='new'; state.query=''; state.offset=0; state.hasNext=false; appliedFilters();
      clearItem('Классификация сброшена. Загружаем очередь…');
      await refreshSummary();
      try { await loadQueue('new','',0); message('Сброшено товаров: '+result.reset+'. История сохранена.'); }
      catch { message('Классификация сброшена. Нажмите «Обновить», чтобы загрузить очередь.',true); }
    },true);
  }
  function refresh() {
    if (state.busy || (!state.batch && !mayLeave())) return;
    run(async () => {
      // Повторная загрузка справочника позволяет восстановиться после сетевой ошибки.
      state.businesses = await api('/api/businesses'); renderBaskets(); renderBatchBaskets();
      await refreshSummary(); await loadQueue(state.status,state.query,state.offset,state.current?.item_id); message('');
    });
  }
  function batchMessage(text, error=false) {
    $('batch-message').textContent=text;
    $('batch-message').className=error?'error':'ok';
  }
  function updateBatch() {
    const count=state.batchItems.size;
    $('batch-count').textContent='Выбрано: '+count+' из '+BATCH_LIMIT;
    $('batch-basket-count').textContent='Корзин: '+state.batchCodes.size;
    for(const card of $('queue').querySelectorAll('.card')) {
      const chosen=state.batchItems.has(card.dataset.itemId);
      card.classList.toggle('active',chosen);
      card.setAttribute('aria-pressed',String(chosen));
    }
    const list=$('batch-selected-list'); list.replaceChildren();
    for(const row of state.batchItems.values()) {
      const li=node('li'); li.append(node('span',row.name+' · '+labels[row.status]));
      const remove=node('button','Убрать'); remove.type='button';
      remove.addEventListener('click',()=>{if(!state.busy){state.batchItems.delete(row.item_id);updateBatch();}});
      li.append(remove); list.append(li);
    }
    if(!count) list.append(node('li','Товары не выбраны.'));
    for(const button of $('batch-baskets').querySelectorAll('button')) {
      const chosen=state.batchCodes.has(button.dataset.code);
      button.classList.toggle('selected',chosen);
      button.setAttribute('aria-pressed',String(chosen));
      fillCrate(button,chosen&&count>0,'Группа: '+number.format(count));
      button.querySelector('small').textContent=chosen?'К назначению':'Выберите для группы';
    }
    controls();
  }
  function renderBatchBaskets() {
    const area=$('batch-baskets'); area.replaceChildren();
    for(const business of state.businesses.filter(row=>row.assignable)) {
      const button=basketButton(business,false);
      button.addEventListener('click',()=>{
        if(state.busy||!state.batch) return;
        const chosen=!state.batchCodes.has(business.code);
        if(chosen) state.batchCodes.add(business.code); else state.batchCodes.delete(business.code);
        updateBatch(); visual('basketPulse',button,chosen,state.batchItems.size?$('batch-drag'):null);
      });
      button.addEventListener('dragover',event=>{
        if(state.batch && !state.busy && groupDragging && state.batchItems.size &&
          event.dataTransfer.types.includes('application/x-ecz-classification-group')) {
          event.preventDefault(); button.classList.add('drag-over');
        }
      });
      button.addEventListener('dragleave',()=>button.classList.remove('drag-over'));
      button.addEventListener('drop',event=>{
        button.classList.remove('drag-over');
        if(!state.batch||state.busy||!groupDragging||!state.batchItems.size||
          event.dataTransfer.getData('application/x-ecz-classification-group')!=='selected') return;
        event.preventDefault(); groupDragging=false;
        const chosen=!state.batchCodes.has(business.code);
        state.batchCodes.add(business.code);updateBatch();
        if(chosen) visual('basketPulse',button,true,$('batch-drag'));
      });
      area.append(button);
    }
    updateBatch();
  }
  function addBatchRows(rows) {
    const extra=rows.filter(row=>!state.batchItems.has(row.item_id));
    if(state.batchItems.size+extra.length>BATCH_LIMIT) {
      batchMessage('Можно выбрать не более '+BATCH_LIMIT+' товаров. Снимите часть выделения.',true); return false;
    }
    // Фиксируем версию в момент выбора; повторное открытие страницы её не обновляет.
    for(const row of extra) state.batchItems.set(row.item_id,{...row,business_codes:[...row.business_codes]});
    batchMessage(''); updateBatch(); return true;
  }
  function batchClick(item, shift) {
    if(shift && state.anchor!==null) {
      const a=state.rows.findIndex(row=>row.item_id===state.anchor);
      const b=state.rows.findIndex(row=>row.item_id===item.item_id);
      if(a>=0&&b>=0) {addBatchRows(state.rows.slice(Math.min(a,b),Math.max(a,b)+1));return;}
    }
    if(state.batchItems.has(item.item_id)) {state.batchItems.delete(item.item_id);updateBatch();}
    else if(!addBatchRows([item])) return;
    state.anchor=item.item_id;
  }
  function batchMode() {
    if(state.busy||!mayLeave()) return;
    clearTimeout(searchTimer);
    state.batch=!state.batch;
    clearBatch(); clearSingle(); $('note').value='';
    $('class-batch-mode').setAttribute('aria-pressed',String(state.batch));
    $('class-batch-mode').querySelector('.mode-label').textContent=state.batch?'Одиночная разметка':'Групповая разметка';
    $('class-workbench').classList.toggle('batch-mode',state.batch);
    $('class-single-workspace').hidden=state.batch;
    for(const id of ['batch-hint','batch-toolbar','batch-panel']) $(id).hidden=!state.batch;
    message(''); batchMessage('');
    if(state.batch) {renderBatchBaskets();renderQueue();}
    else {
      state.offset=Math.floor(state.offset/12)*12; state.limit=12; $('batch-size').value='12';
      clearItem('Загружаем товар…');
      run(()=>loadQueue());
    }
  }
  function batchSave(action) {
    if(!state.batch||state.busy||!state.batchItems.size) return;
    const rows=[...state.batchItems.values()];
    if(action==='add'&&!state.batchCodes.size) return;
    if(action!=='add'&&rows.some(row=>row.status==='classified'||row.business_codes.length)) return;
    const actionText=action==='add'?'Добавить выбранные корзины':action==='none'?'Отметить без категории':'Отложить';
    const names=action==='add'?' ('+[...state.batchCodes].map(code=>state.businesses.find(b=>b.code===code)?.name||code).join(', ')+')':'';
    if(!window.confirm(actionText+names+' для '+rows.length+' товаров, включая выделенные на других страницах? Заметки и ранее назначенные корзины сохранятся.')) return;
    run(async()=>{
      let result;
      try {
        result=await api('/api/classification/batch',{
          items:rows.map(row=>({item_id:row.item_id,version:row.version})),
          action,business_codes:action==='add'?[...state.batchCodes]:[],
        });
      } catch(error) {
        breakSeries();
        if(error.conflict) {
          clearBatch(); updateBatch();
          try { await loadQueue(); } catch {}
          await refreshSummary();
          batchMessage('Один из товаров изменился. Группа не сохранена. Выберите товары заново.',true);
        } else batchMessage(error.message,true);
        return;
      }
      clearBatch(); updateBatch();
      const saved='Изменено: '+result.changed+'; уже соответствовали: '+result.unchanged+'.';
      recordDecision(Number.isSafeInteger(result.changed)&&result.changed>=0?result.changed:0,action!=='deferred');
      visual('confirmed',result.changed>0?'Группа сохранена · изменено '+result.changed:'Группа уже соответствует выбору',result.changed>0 && action!=='deferred');
      await refreshSummary();
      try { await loadQueue(); batchMessage(saved); message(saved); }
      catch { batchMessage(saved+' Не удалось обновить очередь. Нажмите «Обновить».',true); }
    },true);
  }
  function selectionPointerStart(event) {
    if(!state.batch||state.busy||event.pointerType!=='mouse'||event.button!==0) return;
    marquee={id:event.pointerId,x:event.clientX,y:event.clientY,box:null};
  }
  function rectangle(event) {
    const r=$('queue').getBoundingClientRect();
    const bound=(value,min,max)=>Math.max(min,Math.min(max,value));
    const x=bound(event.clientX,r.left,r.right),y=bound(event.clientY,r.top,r.bottom);
    return {left:Math.min(marquee.x,x),top:Math.min(marquee.y,y),
      right:Math.max(marquee.x,x),bottom:Math.max(marquee.y,y),origin:r};
  }
  function selectionPointerMove(event) {
    if(!marquee||event.pointerId!==marquee.id) return;
    if(!marquee.box && Math.hypot(event.clientX-marquee.x,event.clientY-marquee.y)<6) return;
    if(!marquee.box) {
      marquee.box=node('div',undefined,'selection-rectangle');
      marquee.box.setAttribute('aria-hidden','true');
      $('queue').append(marquee.box);
      $('queue').setPointerCapture(event.pointerId);
    }
    event.preventDefault();
    const r=rectangle(event),box=marquee.box;
    Object.assign(box.style,{left:(r.left-r.origin.left)+'px',top:(r.top-r.origin.top)+'px',
      width:(r.right-r.left)+'px',height:(r.bottom-r.top)+'px'});
  }
  function selectionPointerEnd(event,cancelled=false) {
    if(!marquee||event.pointerId!==marquee.id) return;
    if(marquee.box) {
      if(!cancelled&&!state.busy&&state.batch) {
        const r=rectangle(event);
        const ids=[...$('queue').querySelectorAll('.card')].filter(card=>{
          const c=card.getBoundingClientRect();
          return c.left<r.right&&c.right>r.left&&c.top<r.bottom&&c.bottom>r.top;
        }).map(card=>card.dataset.itemId);
        addBatchRows(state.rows.filter(row=>ids.includes(row.item_id)));
        state.anchor=null;
      }
      marquee.box.remove();
      suppressClick=true;setTimeout(()=>{suppressClick=false;},0);
    }
    marquee=null;
  }
  function setFocus(active) {
    $('workspace')?.classList.toggle('station-focus',active);
    $('class-focus').setAttribute('aria-pressed',String(active));
    $('class-focus').querySelector('.focus-label').textContent=active?'Вернуть навигацию':'Развернуть станцию';
  }
  function keyboard(event) {
    if($('classification-section').hidden||event.repeat||event.isComposing||event.altKey||event.metaKey) return;
    if(event.target?.closest?.('input,textarea,select,[contenteditable],a,summary')) return;
    if(event.code==='Escape'&&$('class-focus').getAttribute('aria-pressed')==='true'){
      event.preventDefault();setFocus(false);return;
    }
    if(state.busy) return;
    if(event.ctrlKey) {
      if(event.code==='Enter'||event.code==='NumpadEnter') {
        event.preventDefault();
        if(state.batch) batchSave('add');
        else if(state.selected.size) save('classified');
      }
      return;
    }
    if(event.shiftKey) return;
    const code=event.code?.replace(/^Numpad([0-9])$/,'Digit$1'), index=keys.indexOf(code);
    if(index>=0) {
      const button=$(state.batch?'batch-baskets':'baskets').querySelectorAll('button')[index];
      if(button&&!button.disabled){event.preventDefault();button.click();}
      return;
    }
    if(code==='KeyG') {event.preventDefault();batchMode();return;}
    if(code==='KeyN'||code==='KeyD') {
      const action=code==='KeyN'?'none':'deferred';
      const button=$(state.batch?(action==='none'?'batch-none':'batch-defer'):(action==='none'?'none':'defer'));
      if(!button.disabled) {event.preventDefault();button.click();}
      return;
    }
    if(!state.batch&&(code==='ArrowLeft'||code==='ArrowRight')) {
      const index=state.rows.findIndex(row=>row.item_id===state.current?.item_id);
      const item=index<0?null:state.rows[index+(code==='ArrowLeft'?-1:1)];
      if(item){event.preventDefault();if(mayLeave())run(()=>open(item.item_id));}
    }
  }
  function start(profile) {
    if (state.started) return;
    state.started=true;
    $('admin-reset').hidden=!profile.can_reset;
    $('class-batch-mode').addEventListener('click',batchMode);
    $('class-focus').addEventListener('click',()=>setFocus($('class-focus').getAttribute('aria-pressed')!=='true'));
    document.addEventListener('keydown',keyboard);
    renderSession();
    $('batch-size').addEventListener('change',()=>{
      if(state.busy||!state.batch) return;
      const previous=state.limit, value=Number($('batch-size').value);
      if(![12,24,48].includes(value)) return;
      run(async()=>{
        state.limit=value;
        try {await loadQueue(state.status,state.query,0);}
        catch(error){state.limit=previous;$('batch-size').value=String(previous);throw error;}
      });
    });
    $('batch-drag').addEventListener('dragstart',event=>{
      if(!state.batch||state.busy||!state.batchItems.size){event.preventDefault();return;}
      groupDragging=true;
      event.dataTransfer.setData('application/x-ecz-classification-group','selected');
      event.dataTransfer.effectAllowed='copy';
    });
    $('batch-drag').addEventListener('dragend',()=>{
      groupDragging=false;
      for(const button of $('batch-baskets').querySelectorAll('button'))button.classList.remove('drag-over');
    });
    $('batch-page-all').addEventListener('click',()=>{if(!state.busy)addBatchRows(state.rows);});
    $('batch-clear').addEventListener('click',()=>{if(!state.busy){clearBatch();batchMessage('');updateBatch();}});
    $('batch-add').addEventListener('click',()=>batchSave('add'));
    $('batch-none').addEventListener('click',()=>batchSave('none'));
    $('batch-defer').addEventListener('click',()=>batchSave('deferred'));
    $('queue').addEventListener('pointerdown',selectionPointerStart);
    document.addEventListener('pointermove',selectionPointerMove);
    document.addEventListener('pointerup',event=>selectionPointerEnd(event));
    document.addEventListener('pointercancel',event=>selectionPointerEnd(event,true));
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
      if(dirty()||state.writing||(state.batch&&state.batchItems.size)){event.preventDefault();event.returnValue='';}
    });
    appliedFilters(); refresh();
  }
  return {start,mayLeave,discard};
})();
