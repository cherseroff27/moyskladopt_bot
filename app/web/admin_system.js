'use strict';

window.ESystem = (() => {
  const byId = id => document.getElementById(id);
  const number = value => Number.isSafeInteger(value) ? value.toLocaleString('ru-RU') : '—';
  const date = value => {
    if (!value) return 'Нет данных';
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? 'Нет данных' :
      new Intl.DateTimeFormat('ru-RU', {timeZone: 'Europe/Moscow', dateStyle: 'short',
        timeStyle: 'short'}).format(parsed) + ' МСК';
  };
  const labels = {ok: 'В норме', warning: 'Требует внимания', error: 'Ошибка', unknown: 'Нет данных'};
  const serviceNames = {bot: 'Telegram-бот', stock: 'Остатки и уведомления', images: 'Фото товаров',
    web: 'Веб-кабинет', thumbnails: 'Локальные миниатюры'};
  const sourceNames = {running: 'Управляющий процесс доступен', bootstrap: 'Подготовка системы',
    stopped: 'Службы остановлены', stale: 'Состояние управляющего процесса устарело',
    missing: 'Нет данных управляющего процесса', not_connected: 'Мониторинг процессов не подключён к этому развёртыванию'};
  const cycleLabels = {ok: 'Успешно', partial: 'С ошибками отдельных товаров', error: 'Ошибка цикла'};
  const cycleCounters = {catalog_count: 'Товаров в каталоге', selected_count: 'Выбрано в этом цикле',
    downloaded: 'Обновлено записей фото', empty: 'Товаров без фото (за цикл)', unchanged: 'Без изменений',
    uploaded: 'Загружено в Telegram', published: 'Миниатюр опубликовано', errors: 'Ошибок всего',
    publish_errors: 'Ошибок публикации'};
  let timer = null, active = false, inFlight = false, controller = null, presented = false;
  function node(tag, value, css) {
    const el = document.createElement(tag);
    if (css) el.className = css;
    if (value !== undefined) el.textContent = value;
    return el;
  }
  function card(name, status, lines) {
    const el = node('article', undefined, 'system-card');
    const head = node('div', undefined, 'system-card-head');
    const state = Object.hasOwn(labels, status) ? status : 'unknown';
    el.dataset.health=state;
    const title=node('h3'), badge=node('span',undefined,'system-card-icon');
    const icons={'PostgreSQL':'Database','Управляющий процесс':'Server','Telegram-бот':'Bot',
      'Остатки и уведомления':'Warehouse','Фото товаров':'Image','Веб-кабинет':'PanelTop',
      'Очередь доставки':'Bell','8 Марта, 8':'Warehouse','Образцовый рынок':'Warehouse'};
    const glyph=window.EVisual?.icon(icons[name]||'Activity');
    if(glyph) {badge.setAttribute('aria-hidden','true');badge.append(glyph);title.append(badge);}
    title.append(document.createTextNode(name));
    head.append(title, node('span', labels[state], 'system-pill ' + state));
    el.append(head);
    for (const line of lines) el.append(node('p', line));
    return el;
  }
  function metrics(container, entries) {
    const grid = node('div', undefined, 'system-metrics');
    for (const [label, value] of entries) {
      const row = node('div');
      row.append(node('strong', number(value)), node('small', label));
      grid.append(row);
    }
    container.append(grid);
  }
  function render(data) {
    const runtime = data.runtime;
    const db = data.database;
    byId('system-summary').replaceChildren(
      card('PostgreSQL', db.status, [db.status === 'ok' ? 'База доступна для чтения' : 'Не удалось прочитать данные',
        'Схема: ' + (db.revisions.join(', ') || 'Нет данных')]),
      card('Управляющий процесс', runtime.status, [sourceNames[runtime.source] || 'Нет данных',
        'Последний сигнал: ' + date(runtime.updated_at)]));
    const warehouses = byId('system-warehouses');
    warehouses.replaceChildren();
    for (const row of data.warehouses) {
      warehouses.append(card(row.name, row.status, ['Успешный снимок: ' + date(row.last_completed_at),
        'Позиций в снимке: ' + number(row.item_count)]));
    }
    if (!data.warehouses.length) warehouses.append(node('p', 'Нет данных по складам.', 'muted'));
    byId('system-runtime').textContent = sourceNames[runtime.source] || 'Нет данных';
    const services = byId('system-services');
    services.replaceChildren();
    for (const row of runtime.services) {
      const lines = [row.running === true ? 'Процесс запущен' : row.running === false ? 'Процесс не запущен' : 'Состояние неизвестно',
        'Перезапуски: ' + number(row.restarts)];
      const cycle = row.cycle;
      if (cycle) {
        lines.push(cycle.phase === 'running' ? 'Цикл выполняется с ' + date(cycle.started_at) : 'Ожидание следующего цикла');
        lines.push('Последний результат: ' + (cycleLabels[cycle.result] || 'Нет данных'));
        lines.push('Последнее завершение: ' + date(cycle.last_finished_at));
        lines.push('Последний успешный цикл: ' + date(cycle.last_success_at));
        if (cycle.stale) lines.push('Данные цикла устарели');
        for (const [key, label] of Object.entries(cycleCounters)) {
          if (cycle.counts[key] !== null && cycle.counts[key] !== undefined) lines.push(label + ': ' + number(cycle.counts[key]));
        }
      } else if (row.name === 'stock' || row.name === 'images') lines.push('Результат цикла ещё не получен');
      services.append(card(serviceNames[row.name] || 'Служба', row.status, lines));
    }
    const images = byId('system-images');
    if (images) {
      const photo = data.production_images;
      byId('system-images-panel').hidden = !photo;
      images.replaceChildren();
      if (photo) {
        const c = photo.counts;
        images.append(card('Фото товаров', photo.status, [
          'Последний завершённый цикл: ' + date(photo.finished_at),
          photo.stale ? 'Состояние устарело' : 'Данные из сохранённого отчёта image-worker',
          'Состояние процесса не проверяется.'
        ]));
        if (c) {
          metrics(images, [['Каталог',c.catalog],['Проверено',c.known],['С фото',c.with_photos],
            ['Без фото',c.empty],['Ещё не проверено',c.waiting],['Опубликовано',c.published],
            ['Ожидают публикации',c.pending],['Отсутствуют файлы',c.missing_files]]);
          images.append(node('p','Объём: ' + (c.bytes / 1048576).toFixed(1) + ' МиБ из ' +
            (c.quota / 1048576).toFixed(0) + ' МиБ','muted'));
        }
      }
    }
    const jobs = byId('system-jobs');
    jobs.replaceChildren();
    for (const row of runtime.jobs) jobs.append(card(row.name === 'backup' ? 'Резервная копия и проверка восстановления' : 'Обновление каталога',
      row.status, [row.running ? 'Выполняется' : 'Плановая задача',
        'Последнее успешное выполнение: ' + date(row.last_success_at)]));
    if (!runtime.jobs.length) jobs.append(node('p', 'Нет данных о плановых задачах.', 'muted'));
    const notifications = byId('system-notifications');
    notifications.replaceChildren();
    if (data.notifications) {
      const n = data.notifications, c = n.counts;
      notifications.append(card('Очередь доставки', n.status, ['Последняя успешная отправка: ' + date(n.last_sent_at)]));
      metrics(notifications, [['Ожидают', c.pending], ['Отправляются', c.sending], ['С ошибкой', c.failed],
        ['Отправлено (всего)', c.sent], ['Пропущено (всего)', c.skipped], ['Просрочено', n.overdue]]);
      notifications.append(node('p', 'Просроченные: ожидают попытки более 30 минут после срока отправки или истекла блокировка доставки.', 'muted'));
    } else notifications.append(node('p', 'Не удалось прочитать очередь.', 'muted'));
    const catalog = byId('system-catalog');
    catalog.replaceChildren();
    if (data.catalog && data.work) {
      const c = data.catalog;
      metrics(catalog, [['Рабочих товаров', c.total], ['Размечено', c.counts.classified],
        ['Без категории', c.counts.none], ['Новые', c.counts.new], ['Отложено', c.counts.deferred]]);
      catalog.append(node('p', 'Последнее наблюдение каталога: ' + date(c.last_seen_at), 'muted'));
      const links = node('div', undefined, 'system-work');
      for (const [href, label, value] of [['/registrations', 'Регистрации на проверке', data.work.registrations],
        ['/supply-requests', 'Открытые заявки', data.work.supply_requests]]) {
        const link = node('a', label + ': ' + number(value));
        link.href = href; links.append(link);
      }
      catalog.append(links);
    } else catalog.append(node('p', 'Нет данных каталога и заявок.', 'muted'));
    byId('system-content').hidden = false;
    if(!presented) {
      presented=true;
      window.EVisual?.listEntrance(byId('system-summary'));
      window.EVisual?.listEntrance(byId('system-warehouses'));
      window.EVisual?.listEntrance(byId('system-services'));
    }
    byId('system-message').textContent = 'Проверено: ' + date(data.checked_at) + ' · автообновление каждые 30 с';
  }
  async function refresh() {
    if (!active || inFlight || document.hidden) return;
    inFlight = true;
    byId('system-refresh').disabled = true;
    controller = new AbortController();
    const timeout = setTimeout(() => controller?.abort(), 12000);
    try {
      const response = await fetch('/api/system/status', {credentials: 'same-origin', cache: 'no-store', signal: controller.signal});
      if (!active) return;
      if (response.status === 403) { stop(); location.replace('/'); return; }
      if (!response.ok) throw new Error('status');
      const data = await response.json();
      if (active) render(data);
    } catch {
      if (active) {
        byId('system-content').hidden = true;
        byId('system-message').textContent = 'Не удалось обновить состояние. Повторите попытку.';
      }
    } finally {
      clearTimeout(timeout);
      inFlight = false;
      controller = null;
      byId('system-refresh').disabled = false;
    }
  }
  function start() {
    if (active) return;
    active = true;
    byId('system-refresh').addEventListener('click', refresh);
    document.addEventListener('visibilitychange', refresh);
    refresh();
    timer = setInterval(refresh, 30000);
  }
  function stop() {
    active = false;
    if (timer !== null) clearInterval(timer);
    timer = null;
    controller?.abort();
    byId('system-refresh').removeEventListener('click', refresh);
    document.removeEventListener('visibilitychange', refresh);
    byId('system-content').hidden = true;
  }
  window.addEventListener('pagehide', stop);
  return {start, stop};
})();
