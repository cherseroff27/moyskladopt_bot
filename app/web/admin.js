'use strict';

const $ = id => document.getElementById(id);
let config = null;
let signingIn = false;

async function api(url, data) {
  const options = {credentials: 'same-origin', cache: 'no-store'};
  if (data !== undefined) {
    options.method = 'POST';
    options.headers = {'Content-Type': 'application/json'};
    options.body = JSON.stringify(data);
  }
  const response = await fetch(url, options);
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.error || 'Ошибка сервера');
    error.status = response.status;
    throw error;
  }
  return result;
}

// Theme is a display preference only; no session or customer data in browser storage.
const themeStorageKey = 'ecz-cabinet-theme';
function applyTheme(theme) {
  const dark = theme === 'dark';
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
  $('theme-toggle').setAttribute('aria-pressed', String(dark));
  $('theme-toggle').setAttribute('aria-label', dark ? 'Включить светлую тему' : 'Включить тёмную тему');
  $('theme-icon').textContent = dark ? '☀' : '☾';
  window.EVisual?.iconInto($('theme-icon'),dark?'Sun':'Moon');
  $('theme-label').textContent = dark ? 'Светлая тема' : 'Тёмная тема';
}
let initialTheme = 'light';
try {
  const savedTheme = localStorage.getItem(themeStorageKey);
  initialTheme = savedTheme === 'dark' || savedTheme === 'light' ? savedTheme :
    (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
} catch { /* Storage may be disabled in Telegram's webview. */ }
applyTheme(initialTheme);
$('theme-toggle').addEventListener('click', () => {
  const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
  applyTheme(next);
  try { localStorage.setItem(themeStorageKey, next); } catch { /* Theme still works for this page. */ }
});

const overviewNumbers = ['overview-reg','overview-supply','overview-new','overview-overdue'];
const fmtOverview = v => Number.isSafeInteger(v) && v >= 0 ? v.toLocaleString('ru-RU') : '—';
const fmtOverviewDate = value => {
  if (!value) return 'Нет данных';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? 'Нет данных' :
    new Intl.DateTimeFormat('ru-RU', {timeZone:'Europe/Moscow', dateStyle:'short', timeStyle:'short'}).format(date) + ' МСК';
};
let overviewEnabled = false, overviewController = null, overviewTimer = null, overviewGeneration = 0;
function overviewNode(tag, text, css) {
  const el = document.createElement(tag);
  if (css) el.className = css;
  el.textContent = text;
  return el;
}
function clearOverview() {
  for (const id of overviewNumbers) $(id).textContent = '—';
  $('overview-state').dataset.state = 'unknown';
  $('overview-state').textContent = 'Состояние не проверено';
  $('overview-checked').textContent = '';
  $('overview-progress-value').textContent = '—';
  $('overview-progress-info').textContent = 'Нет данных';
  $('overview-progress').value = 0;
  $('overview-warehouses').replaceChildren(overviewNode('p','Нет данных по складам.','muted'));
}
function renderOverview(data) {
  // All numbers are server-provided aggregates; absence is never replaced with a zero.
  $('overview-reg').textContent = fmtOverview(data.work?.registrations);
  $('overview-supply').textContent = fmtOverview(data.work?.supply_requests);
  $('overview-new').textContent = fmtOverview(data.catalog?.counts?.new);
  $('overview-overdue').textContent = fmtOverview(data.notifications?.overdue);
  const c = data.catalog;
  const done = Number.isSafeInteger(c?.counts?.classified) && Number.isSafeInteger(c?.counts?.none) ?
    c.counts.classified + c.counts.none : null;
  if (Number.isSafeInteger(c?.total) && c.total > 0 && done !== null && done >= 0 && done <= c.total) {
    $('overview-progress').value = done / c.total;
    $('overview-progress-value').textContent = Math.round(done / c.total * 100) + '%';
    $('overview-progress-info').textContent = fmtOverview(done) + ' из ' + fmtOverview(c.total) + ' обработано';
  } else {
    $('overview-progress').value = 0;
    $('overview-progress-value').textContent = '—';
    $('overview-progress-info').textContent = c?.total === 0 ? 'Рабочий каталог пуст' : 'Нет данных';
  }
  const warehouses = Array.isArray(data.warehouses) ? data.warehouses : [];
  const labels = {ok:'В норме', warning:'Устарел', error:'Ошибка', unknown:'Нет данных'};
  const area = $('overview-warehouses');
  area.replaceChildren();
  for (const row of warehouses) {
    const el = overviewNode('div','','overview-warehouse');
    const status = Object.hasOwn(labels,row.status) ? row.status : 'unknown';
    el.append(overviewNode('strong',row.name),overviewNode('span',labels[status],'system-pill '+status),
      overviewNode('small','Снимок: '+fmtOverviewDate(row.last_completed_at)));
    area.append(el);
  }
  if (!warehouses.length) area.append(overviewNode('p','Нет данных по складам.','muted'));
  let health = 'unknown';
  if (data.database?.status === 'error' || data.runtime?.status === 'error') health = 'error';
  else if (data.database?.status === 'ok') {
    health = data.runtime?.status === 'ok' && data.notifications?.status === 'ok' &&
      warehouses.length === 2 && warehouses.every(row => row.status === 'ok') ? 'ok' : 'warning';
  }
  $('overview-state').dataset.state = health;
  $('overview-state').textContent = {ok:'Система в норме',warning:'Требует внимания',error:'Обнаружена ошибка',unknown:'Нет данных'}[health];
  $('overview-checked').textContent = 'Проверено: ' + fmtOverviewDate(data.checked_at);
}
async function refreshOverview() {
  if (!overviewEnabled || document.hidden || overviewController) return;
  const generation = ++overviewGeneration;
  const controller = new AbortController();
  overviewController = controller;
  const timeout = setTimeout(() => controller.abort(),12000);
  $('overview-refresh').disabled = true;
  try {
    const response = await fetch('/api/system/status', {credentials:'same-origin',cache:'no-store',signal:controller.signal});
    if (generation !== overviewGeneration || !overviewEnabled) return;
    if (response.status === 403) { stopOverview(); location.reload(); return; }
    if (!response.ok) throw new Error('status');
    const data = await response.json();
    if (generation !== overviewGeneration || !overviewEnabled) return;
    renderOverview(data);
    $('workspace-message').textContent = '';
  } catch {
    if (generation === overviewGeneration && overviewEnabled) {
      clearOverview();
      $('workspace-message').textContent = 'Не удалось обновить показатели. Повторите попытку.';
    }
  } finally {
    clearTimeout(timeout);
    if (overviewController === controller) overviewController = null;
    $('overview-refresh').disabled = false;
  }
}
function stopOverview() {
  overviewEnabled = false;
  overviewGeneration++;
  overviewController?.abort();
  overviewController = null;
  if (overviewTimer !== null) clearInterval(overviewTimer);
  overviewTimer = null;
  $('overview-admin').hidden = true;
  $('overview-health').hidden = true;
  $('overview-refresh').hidden = true;
  $('workspace-message').textContent = '';
  clearOverview();
}
function startOverview() {
  if (overviewEnabled) return;
  overviewEnabled = true;
  $('overview-admin').hidden = false;
  $('overview-health').hidden = false;
  $('overview-refresh').hidden = false;
  refreshOverview();
  overviewTimer = setInterval(refreshOverview,60000);
}
$('overview-refresh').addEventListener('click',refreshOverview);
document.addEventListener('visibilitychange',refreshOverview);
window.addEventListener('pagehide',stopOverview);

function showAccount(profile) {
  const admin = profile.role === 'administrator';
  $('identity').textContent = 'Сотрудник ' + profile.actor;
  $('overview-description').textContent = admin ? 'Управление каталогом, клиентами и поставками ЕЦЗ.' : 'Разметка каталога для персональных подборок клиентов.';
  $('role').textContent = admin ? 'Администратор' : 'Классификатор';
  $('system-nav').hidden = !admin;
  $('system-module').hidden = !admin;
  $('supply-nav').hidden = !admin;
  $('supply-module').hidden = !admin;
  $('registration-nav').hidden = !admin;
  $('registration-module').hidden = !admin;
  const supply = location.pathname === '/supply-requests';
  const registration = location.pathname === '/registrations';
  const classification = location.pathname === '/classification';
  const system = location.pathname === '/system';
  if ((supply || registration || system) && !admin) { location.replace('/'); return; }
  $('overview').hidden = supply || registration || classification || system;
  $('supply-section').hidden = !supply;
  $('registration-section').hidden = !registration;
  $('system-section').hidden = !system;
  if ($('classification-section')) $('classification-section').hidden = !classification;
  $('workspace').classList.toggle('classification-layout', classification);
  if (supply || registration || classification || system) {
    document.title = (supply ? 'Заявки на поставку' : registration ? 'Регистрация клиентов' : system ? 'Состояние системы' : 'Классификация товаров') + ' · ЕЦЗ';
    const currentLink = document.querySelector('.nav-link.current');
    currentLink.classList.remove('current');
    currentLink.removeAttribute('aria-current');
    const nextLink = $(supply ? 'supply-nav' : registration ? 'registration-nav' : system ? 'system-nav' : 'classification-nav');
    nextLink.classList.add('current');
    nextLink.setAttribute('aria-current', 'page');
    if (supply) window.ESupply.start();
    else if (registration) window.ERegistration.start();
    else if (system) window.ESystem.start();
    else window.EClassification.start(profile);
  }
  $('login').hidden = true;
  $('account').hidden = false;
  $('workspace').hidden = false;
  window.EVisual?.reveal(document.getElementById(supply?'supply-section':registration?'registration-section':system?'system-section':classification?'classification-section':'overview'));
  if (admin && !supply && !registration && !classification && !system) startOverview();
  else stopOverview();
}

function showLogin(message) {
  stopOverview();
  $('login-message').textContent = message;
  $('login').hidden = false;
  $('account').hidden = true;
  $('workspace').hidden = true;
  window.EVisual?.reveal($('login'));
}

async function signIn(url, data) {
  if (signingIn) return false;
  signingIn = true;
  try {
    showAccount(await api(url, data));
    return true;
  } catch (error) {
    showLogin(error.message || 'Не удалось войти.');
    return false;
  } finally {
    signingIn = false;
  }
}

async function addWidget(username) {
  if (!username || $('telegram-login').childElementCount) return;
  const login = await api('/api/login-widget/start', {});
  const script = document.createElement('script');
  script.src = 'https://telegram.org/js/telegram-widget.js?22';
  script.async = true;
  script.dataset.telegramLogin = username;
  script.dataset.size = 'large';
  // Official redirect flow avoids executing the widget's string callback under CSP.
  script.dataset.authUrl = login.auth_url;
  script.onerror = () => {
    $('login-message').textContent = 'Telegram недоступен. Повторите попытку.';
    $('telegram-login').replaceChildren();
    $('retry').hidden = false;
  };
  $('telegram-login').append(script);
}

async function miniAppLogin() {
  // Скрипт нужен только при настроенном Telegram-входе.
  if (!window.Telegram?.WebApp) {
    await new Promise(resolve => {
      const script = document.createElement('script');
      const timer = setTimeout(resolve, 3000);
      script.src = 'https://telegram.org/js/telegram-web-app.js';
      script.onload = script.onerror = () => { clearTimeout(timer); resolve(); };
      document.head.append(script);
    });
  }
  const app = window.Telegram?.WebApp;
  if (!app?.initData) return false;
  app.ready();
  return signIn('/api/login', {init_data: app.initData});
}

async function initialize() {
  $('retry').hidden = true;
  try {
    showAccount(await api('/api/me'));
    return;
  } catch (error) {
    if (error.status !== 403) {
      showLogin('Не удалось проверить сессию. Проверьте подключение.');
      $('retry').hidden = false;
      return;
    }
  }
  try {
    config = await api('/api/login-config');
    if (config.telegram && await miniAppLogin()) return;
    if (config.local) {
      showLogin('Откройте одноразовую ссылку из строки «Локальный вход» в терминале. Если ссылка уже использована, перезапустите веб-сервис.');
    } else if (config.widget_username) {
      const failed = new URLSearchParams(location.search).get('login_error') === '1';
      if (failed) history.replaceState(null, '', location.pathname);
      showLogin(failed ? 'Вход не выполнен. Убедитесь, что используете аккаунт назначенного сотрудника.' : 'Войдите через Telegram с аккаунтом назначенного сотрудника.');
      await addWidget(config.widget_username);
    } else {
      showLogin('Откройте кабинет через Mini App Telegram.');
    }
  } catch {
    showLogin('Не удалось загрузить настройки входа.');
    $('retry').hidden = false;
  }
}

$('logout').addEventListener('click', async () => {
  if (location.pathname === '/classification' && !window.EClassification.mayLeave()) return;
  $('logout').disabled = true;
  try {
    await api('/api/logout', {});
    window.EClassification?.discard();
    window.ESystem?.stop();
    $('telegram-login').replaceChildren();
    if (location.pathname !== '/') { location.replace('/'); return; }
    showLogin('Вы вышли из кабинета.');
    $('retry').hidden = false;
  } catch {
    $(location.pathname === '/supply-requests' ? 'supply-message' : location.pathname === '/registrations' ? 'reg-message' : location.pathname === '/classification' ? 'message' : location.pathname === '/system' ? 'system-message' : 'workspace-message').textContent = 'Не удалось завершить сессию. Повторите выход.';
  } finally {
    $('logout').disabled = false;
  }
});
$('retry').addEventListener('click', initialize);
initialize();

// При возврате через историю браузера заново проверяем живую сессию.
window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });
