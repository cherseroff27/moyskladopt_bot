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

function showAccount(profile) {
  const admin = profile.role === 'administrator';
  $('identity').textContent = 'Сотрудник ' + profile.actor;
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
}

function showLogin(message) {
  $('login-message').textContent = message;
  $('login').hidden = false;
  $('account').hidden = true;
  $('workspace').hidden = true;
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

window.onTelegramAuth = data => signIn('/api/login-widget', data);

function addWidget(username) {
  if (!username || $('telegram-login').childElementCount) return;
  const script = document.createElement('script');
  script.src = 'https://telegram.org/js/telegram-widget.js?22';
  script.async = true;
  script.dataset.telegramLogin = username;
  script.dataset.size = 'large';
  script.dataset.onauth = 'onTelegramAuth(user)';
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
      showLogin('Войдите через Telegram с аккаунтом назначенного сотрудника.');
      addWidget(config.widget_username);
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
