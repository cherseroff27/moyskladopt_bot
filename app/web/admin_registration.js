'use strict';

window.ERegistration = (() => {
  const $ = id => document.getElementById(id);
  const fmtDate = value => new Intl.DateTimeFormat('ru-RU', {timeZone:'Europe/Moscow', dateStyle:'short', timeStyle:'short'}).format(new Date(value)) + ' МСК';
  let started = false, page = 1, total = 0, pageSize = 30, generation = 0, detailGeneration = 0, cpGeneration = 0;
  let active = null, selected = null, saving = false;
  function element(tag,text,className) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  }
  function block(title, subtitle) {
    const div = element('div'); div.append(element('strong',title));
    if (subtitle) div.append(element('small',subtitle));
    return div;
  }
  function message(id,text,error=false) {
    $(id).textContent = text;
    $(id).classList.toggle('error',error);
  }
  async function request(url,body) {
    const response = await fetch(url, {method:body === undefined?'GET':'POST', credentials:'same-origin', cache:'no-store',
      ...(body === undefined ? {} : {headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})});
    let data;
    try { data = await response.json(); } catch { throw new Error('Сервер недоступен. Повторите попытку.'); }
    if (!response.ok) {
      // Самоодобрение тоже возвращает 403, поэтому редирект только при потере сессии.
      if (response.status === 403 && url.includes('/api/registrations')) {
        const profile = await fetch('/api/me',{credentials:'same-origin',cache:'no-store'});
        if (profile.status === 403 || (profile.ok && (await profile.json()).role !== 'administrator')) location.replace('/');
      }
      const error = new Error(data.error || 'Ошибка запроса'); error.status = response.status; throw error;
    }
    return data;
  }
  function pager() {
    $('reg-page').textContent = 'Страница ' + page;
    $('reg-prev').disabled = page <= 1;
    $('reg-next').disabled = page * pageSize >= total || page >= 10000;
  }
  async function load() {
    const seq = ++generation, params = new URLSearchParams(new FormData($('reg-filters')));
    params.set('page',String(page)); message('reg-message','Загрузка…');
    try {
      const data = await request('/api/registrations?' + params);
      if (seq !== generation) return;
      total = data.total; pageSize = data.page_size;
      if (!data.items.length && page > 1) { page = Math.max(1,Math.ceil(total/pageSize)); return load(); }
      $('reg-count').textContent = 'Клиентов: ' + total;
      const area = $('reg-items'); area.replaceChildren();
      for (const item of data.items) {
        const row = element('article',undefined,'request-row');
        row.append(block(item.organization_name || item.full_name || 'Анкета не заполнена','№'+item.id+' · '+fmtDate(item.created_at)),
          block(item.full_name || '—',item.phone),block(item.business_type || 'Вид бизнеса не указан',item.status_label));
        const status = row.children[2].querySelector('small');
        if (status) {status.className = 'request-status'; status.dataset.status = item.status;}
        const button = element('button','Открыть'); button.type = 'button'; button.addEventListener('click',()=>open(item.id));
        row.append(button); area.append(row);
      }
      if (!data.items.length) area.append(element('p','Ничего не найдено.','muted'));
      if (data.items.length) window.EVisual?.listEntrance(area);
      pager(); message('reg-message','');
    } catch (error) {
      if (seq === generation) {
        $('reg-items').replaceChildren(); $('reg-count').textContent=''; total=0; pager();
        message('reg-message',error.message,true);
      }
    }
  }
  function fields(pairs) {
    const dl=element('dl',undefined,'detail-fields');
    for (const [label,value] of pairs) dl.append(element('dt',label),element('dd',value || '—'));
    return dl;
  }
  function option(value,text) { const opt=element('option',text); opt.value=value; return opt; }
  function clearCounterparty() {
    cpGeneration++; selected=null;
    $('reg-cp-results').replaceChildren(); $('reg-cp-preview').replaceChildren();
    $('reg-verified').checked=false; message('reg-cp-message','');
  }
  function render(item) {
    active=item;
    $('reg-detail-title').textContent='Регистрация №'+item.id;
    const history=element('ol',undefined,'detail-history');
    for (const d of item.history) history.append(element('li',
      fmtDate(d.created_at)+' · '+d.decision+' №'+d.id+' · Сотрудник '+d.admin+
      (d.method?' · '+d.method:'')+(d.counterparty_id?' · '+d.counterparty_id:'')+(d.comment?' · '+d.comment:'')));
    if (!item.history.length) history.append(element('li','Решений ещё нет.'));
    $('reg-detail-body').replaceChildren(fields([
      ['Клиент',item.full_name],['Организация',item.organization_name],['Телефон',item.phone],['Telegram ID',item.telegram_id],
      ['Вид бизнеса',item.business_type],['Статус',item.status_label],['Контрагент МойСклад',item.moysklad_id],['Создана',fmtDate(item.created_at)]
    ]),element('h2','Последние решения (до 100)'),history);
    if (item.can_reject && !item.can_approve) $('reg-detail-body').append(element('p','Собственную регистрацию подтверждать запрещено.','muted'));
    const actions=$('reg-action'); actions.replaceChildren(option('','Выберите действие'));
    if (item.can_approve) actions.append(option('approve','Подтвердить регистрацию'));
    if (item.can_reject) actions.append(option('reject','Отклонить регистрацию'));
    if (item.can_revoke) actions.append(option(item.status==='active'?'revoke_approval':'revoke_rejection','Отменить последнее решение'));
    $('reg-actions').hidden=actions.options.length===1;
    const methods=$('reg-method'); methods.replaceChildren(option('','Выберите способ'));
    for (const [value,text] of Object.entries(item.methods)) methods.append(option(value,text));
    $('reg-cp-query').value=item.organization_name||'';
    $('reg-reason').value=''; clearCounterparty(); changeAction();
  }
  async function open(id,notice='') {
    const seq=++detailGeneration; active=null; clearCounterparty();
    $('reg-actions').hidden=true; $('reg-detail-body').replaceChildren();
    $('reg-detail-title').textContent='Регистрация №'+id; message('reg-detail-message','Загрузка…');
    if (!$('reg-detail').open) $('reg-detail').showModal();
    try {
      const item=await request('/api/registrations/'+encodeURIComponent(id));
      if (seq!==detailGeneration) return;
      render(item); message('reg-detail-message',notice);
    } catch (error) { if (seq===detailGeneration) message('reg-detail-message',error.message,true); }
  }
  function changeAction() {
    const action=$('reg-action').value;
    $('reg-approve').hidden=action!=='approve';
    $('reg-decision-form').hidden=!action;
    $('reg-verified').checked=false;
    message('reg-detail-message','');
  }
  async function preview(id) {
    const seq=++cpGeneration; selected=null; $('reg-verified').checked=false; $('reg-cp-preview').replaceChildren();
    message('reg-cp-message','Получаем карточку…');
    try {
      const cp=await request('/api/registrations/counterparties/'+encodeURIComponent(id));
      if (seq!==cpGeneration) return;
      $('reg-cp-preview').replaceChildren(element('h2','Выбранный контрагент'),fields([
        ['Название',cp.name],['Юридическое название',cp.legal_title],['ИНН',cp.inn],['Телефон',cp.phone],
        ['Email',cp.email],['UUID',cp.id],['Состояние',cp.archived===false?'Активный':'Архивный или статус неизвестен']
      ]));
      if (cp.archived!==false) {message('reg-cp-message','Подтверждение с этим контрагентом запрещено.',true); return;}
      selected=cp; message('reg-cp-message','Проверьте реквизиты. Совпадение названия не подтверждает полномочия.');
    } catch (error) { if(seq===cpGeneration) message('reg-cp-message',error.message,true); }
  }
  async function search(event) {
    event.preventDefault(); clearCounterparty(); const seq=cpGeneration;
    $('reg-cp-find').disabled=true; message('reg-cp-message','Поиск в МойСклад…');
    try {
      const data=await request('/api/registrations/counterparties/search',{query:$('reg-cp-query').value});
      if(seq!==cpGeneration) return;
      for(const cp of data.items) {
        const button=element('button',cp.name+' · '+cp.id); button.type='button';
        button.addEventListener('click',()=>preview(cp.id)); $('reg-cp-results').append(button);
      }
      message('reg-cp-message',data.items.length?'Выберите нужного контрагента.':'Совпадений не найдено.');
    } catch(error) {if(seq===cpGeneration) message('reg-cp-message',error.message,true);}
    finally {$('reg-cp-find').disabled=false;}
  }
  async function save(event) {
    event.preventDefault();
    if(!active||saving) return;
    const action=$('reg-action').value, id=active.id;
    const body={action,revision:active.revision,comment:$('reg-reason').value};
    if(action==='approve') {
      if(!selected || !$('reg-method').value || !$('reg-verified').checked) {
        message('reg-detail-message','Выберите действующего контрагента, способ проверки и подтвердите полномочия.',true); return;
      }
      body.counterparty_id=selected.id; body.method=$('reg-method').value;
    }
    const label=$('reg-action').selectedOptions[0].textContent;
    if(!window.confirm(label+' для клиента №'+id+(action==='approve'?' — '+selected.name+'?':'?'))) return;
    saving=true; $('reg-save').disabled=true; $('reg-action').disabled=true;
    try {
      const result=await request('/api/registrations/'+encodeURIComponent(id)+'/decision',body);
      const note={disabled:' В локальном режиме Telegram не отправляется.',sent:' Клиент уведомлён.',failed:' Telegram не доставил уведомление.',not_applicable:''};
      await open(id,'Решение сохранено.'+(note[result.notification]||''));
      await load();
    } catch(error) {
      if(error.status===409) {await open(id,'Заявка была изменена. Проверьте карточку.'); await load();}
      else message('reg-detail-message',error.message,true);
    } finally {saving=false; $('reg-save').disabled=false; $('reg-action').disabled=false;}
  }
  function start() {
    if(started) return; started=true;
    $('reg-filters').addEventListener('submit',event=>{event.preventDefault();page=1;load();});
    $('reg-filters').addEventListener('reset',()=>setTimeout(()=>{page=1;load();},0));
    $('reg-refresh').addEventListener('click',load);
    $('reg-prev').addEventListener('click',()=>{if(page>1){page--;load();}});
    $('reg-next').addEventListener('click',()=>{if(page*pageSize<total){page++;load();}});
    $('reg-detail-close').addEventListener('click',()=>{if(!saving)$('reg-detail').close();});
    $('reg-detail').addEventListener('cancel',event=>{if(saving)event.preventDefault();});
    $('reg-detail').addEventListener('close',()=>{detailGeneration++;active=null;clearCounterparty();});
    $('reg-action').addEventListener('change',changeAction);
    $('reg-cp-search').addEventListener('submit',search);
    $('reg-cp-query').addEventListener('input',clearCounterparty);
    $('reg-decision-form').addEventListener('submit',save);
    load();
  }
  return {start};
})();
