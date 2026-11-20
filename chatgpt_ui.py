"""Селекторы и действия для веб-интерфейса ChatGPT (по HTML-выгрузкам из debug/)."""
import base64
import json
import logging
import re
import time
from urllib.parse import unquote_to_bytes
from pathlib import Path

from selenium.common import ElementNotInteractableException
from selenium.webdriver import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys

from manual_script_control import ManualScriptControl
from web_elements_handler import WebElementsHandler

from app_config import timing
from runtime_control import check_stop,interruptible_sleep


def _pause(name,fallback):
    interruptible_sleep(timing(name,fallback))


log = logging.getLogger("chatgpt_ui")

HOME_URL = "https://chatgpt.com/"
BASE_DIR = Path(__file__).resolve().parent
STATE_PATH = BASE_DIR / "state.json"          # здесь хранится адрес рабочего чата
DEBUG_DIR = BASE_DIR / "debug"

FORM = "form[data-composer-placement]"
PROMPT_BOX = f"{FORM} div[role='textbox'][contenteditable='true']"
FILE_INPUT = f"{FORM} input[type='file']:not([accept])"   # «Прикрепить файлы», любой тип
ATTACH_CHIP = f"{FORM} div[role='button'][aria-haspopup='dialog']"  # ГОТОВАЯ плитка вложения (файл загружен)
CHIP_ANY = f"{FORM} [class~='group/composer-attachment']"          # любая плитка, в т.ч. загружающаяся или с ошибкой
REMOVE_BTN = f"{CHIP_ANY} button"                                    # кнопка «×» на плитке
SEND_BTN = f"{FORM} button[type='submit']"                # появляется, когда есть что отправлять

# Один «ход» = сообщение пользователя + ответ ассистента. Состояние: in_progress -> complete
TURN = "[data-talvt-turn-state]"
GALLERY = "[data-testid='generated-image-gallery']"
# Если картинок несколько, в галерее показана только первая, а все остальные лежат
# в колонке миниатюр рядом с галереей (div[role=group] с blob-изображениями).
THUMBS = "[role='group'] img[src^='blob:']"
SINGLE_IMG = "img[src^='blob:']"
RESPONSE_BODY = "[data-response-body]"

CHAT_RE = re.compile(r"^(https://chatgpt\.com/(?:[^?#]*/)?c/([0-9A-Za-z-]+))")


# ---------- сохранённый чат ----------
def chat_url_of(url: str):
    m = CHAT_RE.match(url or "")
    return (m.group(1), m.group(2)) if m else (None, None)


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def open_chat(driver) -> bool:
    """Открывает сохранённый чат. Если его нет — просит открыть вручную и запоминает адрес."""
    state = load_state()
    url = state.get("chat_url")
    log.info("Открываю %s", url or HOME_URL)
    driver.get(url or HOME_URL)

    box = WebElementsHandler.wait_for_element_css(PROMPT_BOX, driver=driver, timeout=timing('element_timeout',25), interval=timing('element_poll',1))
    if box is None:
        log.warning("Поле ввода не найдено — нужен ручной вход / проверка Cloudflare")
        ManualScriptControl.wait_for_user_input(
            "Поле ввода не найдено. Пройдите проверку Cloudflare / войдите в аккаунт."
        )
        if url:
            driver.get(url)
            WebElementsHandler.wait_for_element_css(PROMPT_BOX, driver=driver, timeout=timing('element_timeout',25), interval=timing('element_poll',1))

    cur_url, cur_id = chat_url_of(driver.current_url)
    if url and cur_id and cur_id == state.get("chat_id"):
        log.info("Открыт сохранённый чат: %s", cur_url)
        return True

    log.warning("Сохранённый чат не открылся (сейчас: %s)", driver.current_url)
    ManualScriptControl.wait_for_user_input(
        "Откройте вручную нужный чат (в адресе должно быть /c/...)."
    )
    cur_url, cur_id = chat_url_of(driver.current_url)
    if not cur_url:
        log.error("Это не страница чата: %s", driver.current_url)
        return False
    save_state({"chat_url": cur_url, "chat_id": cur_id})
    log.info("Адрес чата сохранён в %s: %s", STATE_PATH, cur_url)
    return True


# ---------- прокрутка ----------
_SCROLL_JS = """
const turns = document.querySelectorAll('[data-talvt-turn-state]');
const last = turns.length ? turns[turns.length - 1] : null;
const scrollable = e => { const s = getComputedStyle(e);
  return /(auto|scroll)/.test(s.overflowY) && e.scrollHeight > e.clientHeight + 1; };
let p = last ? last.parentElement : null;
while (p && !scrollable(p)) p = p.parentElement;
if (p) { p.scrollTop = p.scrollHeight; return 'контейнер чата'; }
window.scrollTo(0, document.documentElement.scrollHeight);
return 'окно';
"""


_last_scroll_where = None


def scroll_chat_to_bottom(driver) -> str:
    """Прокручивает чат в самый низ (прокручиваемый контейнер определяется автоматически)."""
    global _last_scroll_where
    try:
        where = driver.execute_script(_SCROLL_JS)
        if where != _last_scroll_where:          # чтобы не засорять лог одинаковыми строками
            log.debug("Прокрутка вниз: %s", where)
            _last_scroll_where = where
        return where
    except Exception as e:
        log.warning("Не удалось прокрутить чат: %s", e)
        return ""


# ---------- действия ----------
def wait_online(driver, timeout: int = 300) -> None:
    """Если у браузера пропала сеть — ждёт её восстановления."""
    t0, warned = time.time(), False
    while True:
        try:
            online = driver.execute_script("return navigator.onLine;")
        except Exception:
            online = True
        if online:
            if warned:
                log.info("Сеть восстановилась (простой %.0f с)", time.time() - t0)
            return
        if not warned:
            log.warning("Нет сети (navigator.onLine=false), жду восстановления")
            warned = True
        if time.time() - t0 > timeout:
            raise TimeoutError(f"Сеть не восстановилась за {timeout} с")
        _pause('online_poll',3)


def count_attachments(driver):
    """(готовых плиток, всего плиток). Готовая = файл загружен, есть предпросмотр."""
    ready = len(driver.find_elements(By.CSS_SELECTOR, ATTACH_CHIP))
    total = len(driver.find_elements(By.CSS_SELECTOR, CHIP_ANY))
    return ready, total


def verify_attachments(driver, expected: int) -> bool:
    """Проверка перед отправкой: кнопка «Отправить» активна и при незагруженном файле."""
    ready, total = count_attachments(driver)
    ok = ready >= expected
    (log.info if ok else log.error)("Проверка вложений: готово %d из %d, всего плиток %d", ready, expected, total)
    return ok


def clear_attachments(driver, max_clicks: int = 30) -> int:
    """Удаляет все вложения из формы (клик по «×» скриптом, т.к. кнопка видна только при наведении)."""
    removed = 0
    for _ in range(max_clicks):
        btns = driver.find_elements(By.CSS_SELECTOR, REMOVE_BTN)
        if not btns:  # запасной вариант по подписи кнопки (зависит от языка интерфейса)
            btns = driver.find_elements(
                By.XPATH,
                "//form[@data-composer-placement]//button[starts-with(@aria-label,'Удалить') "
                "or starts-with(@aria-label,'Remove') or starts-with(@aria-label,'Delete')]")
        if not btns:
            break
        try:
            driver.execute_script("arguments[0].click();", btns[0])
            removed += 1
        except Exception as e:
            log.debug("Не удалось нажать «×»: %s", e)
        _pause('clear_attachment_delay',0.7)
    log.info("Удалено вложений из формы: %d", removed)
    return removed


def wait_attachments_ready(driver, expected: int, timeout: int, log_every: int = 5) -> bool:
    t0, last = time.time(), 0.0
    while time.time() - t0 < timeout:
        ready, total = count_attachments(driver)
        if ready >= expected:
            log.info("Вложения готовы: %d из %d (%.1f с)", ready, expected, time.time() - t0)
            return True
        if time.time() - last >= log_every:
            last = time.time()
            log.info("Загрузка вложений: готово %d из %d, всего плиток %d (%.0f с)",
                     ready, expected, total, time.time() - t0)
        _pause('upload_poll',1)
    return False


def attach_files(driver, paths, attempts: int = 3, upload_timeout: int = 60) -> None:
    """Прикрепляет файлы одним вызовом. Если не все загрузились (например, сбой сети):
    очищает форму и пробует снова, до `attempts` раз. Если не вышло — исключение."""
    paths = [str(Path(p).resolve()) for p in paths]
    missing = [p for p in paths if not Path(p).is_file()]
    if missing:
        raise FileNotFoundError(f"Нет файлов: {missing}")

    for attempt in range(1, attempts + 1):
        wait_online(driver)
        _, total = count_attachments(driver)
        if total:
            log.info("В форме уже есть вложения (%d) — очищаю перед загрузкой", total)
            clear_attachments(driver)
        log.info("Прикрепляю %d файла(ов), попытка %d из %d: %s",
                 len(paths), attempt, attempts, [Path(p).name for p in paths])

        inp = driver.find_element(By.CSS_SELECTOR, FILE_INPUT)
        payload = "\n".join(paths)
        try:
            inp.send_keys(payload)
        except ElementNotInteractableException:
            log.debug("Поле файла скрыто, показываю его скриптом и повторяю")
            driver.execute_script("arguments[0].style.display='block';", inp)
            inp.send_keys(payload)

        if wait_attachments_ready(driver, len(paths), upload_timeout):
            return

        ready, total = count_attachments(driver)
        log.warning("Не все вложения загрузились: готово %d из %d, плиток %d (попытка %d из %d)",
                    ready, len(paths), total, attempt, attempts)
        try:
            dump_page(driver, f"attach_attempt{attempt}_failed")
        except Exception as e:
            log.debug("Снимок не сделан: %s", e)
        if attempt < attempts:
            pause = timing('upload_retry_delay',5) * attempt
            log.info("Пауза %d с и повтор", pause)
            interruptible_sleep(pause)
    raise TimeoutError(f"Вложения не загрузились за {attempts} попыт(ки/ок)")


def wait_send_ready(driver, timeout: int = 120):
    """Ждёт, пока кнопка отправки появится и станет активной (загрузка файлов завершена)."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        for b in driver.find_elements(By.CSS_SELECTOR, SEND_BTN):
            try:
                if b.is_displayed() and b.is_enabled() and b.get_attribute("aria-disabled") != "true":
                    log.info("Кнопка отправки активна (%.1f с)", time.time() - t0)
                    return b
            except Exception:
                # Форма может перерисоваться после загрузки вложений.
                continue
        _pause('send_poll',1)
    raise TimeoutError("Кнопка отправки не стала активной")


_FOCUS_PROMPT_JS = """
const box = arguments[0];
box.scrollIntoView({block: 'center', inline: 'nearest'});
box.focus({preventScroll: true});
if (document.activeElement !== box) return false;
// Выделяем только содержимое редактора: повторная попытка заменяет черновик.
const range = document.createRange();
range.selectNodeContents(box);
const selection = window.getSelection();
selection.removeAllRanges();
selection.addRange(range);
return true;
"""


def _prompt_text(text: str) -> str:
    # ProseMirror хранит строки в <p>; innerText добавляет межабзацные
    # переносы и может возвращать NBSP. Сравниваем все слова и знаки,
    # допуская только различия в отображении пробельных символов.
    return re.sub(r"\s+", " ", text).strip()


def type_prompt(driver, text: str, attempts: int = 3) -> None:
    """Фокус без клика и ввод через Chrome Input.insertText, без нажатия Enter.

    Вложения меняют геометрию формы и перекрывают центр contenteditable.
    Ввод проверяется полностью; при ошибке отправка не выполняется.
    """
    if not text.strip():
        raise ValueError("Пустой запрос отправлять нельзя")
    if attempts < 1:
        raise ValueError("attempts должен быть положительным")
    expected = _prompt_text(text)
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            box = WebElementsHandler.wait_for_element_css(PROMPT_BOX, driver=driver, timeout=timing('prompt_element_timeout',20), interval=timing('element_poll',1))
            if box is None:
                raise RuntimeError("Поле ввода не найдено")
            if not driver.execute_script(_FOCUS_PROMPT_JS, box):
                raise RuntimeError("Не удалось установить фокус в поле запроса")
            driver.execute_cdp_cmd("Input.insertText", {"text": text})
            deadline = time.monotonic() + timing('prompt_verify_timeout',5)
            while time.monotonic() < deadline:
                actual = driver.execute_script("return arguments[0].innerText;", box)
                if isinstance(actual, str) and _prompt_text(actual) == expected:
                    log.info("Запрос введён и проверен: %d символов (попытка %d)", len(text), attempt)
                    return
                _pause('prompt_poll',0.2)
            raise RuntimeError("Текст в поле не совпал с полным запросом")
        except Exception as exc:
            last_error = exc
            log.warning("Ввод запроса не подтверждён, попытка %d/%d: %s", attempt, attempts, exc)
            if attempt < attempts:
                _pause('prompt_retry_delay',0.5)
    raise RuntimeError(f"Не удалось ввести и проверить запрос за {attempts} попытки; отправка отменена") from last_error


class SendNotConfirmedError(RuntimeError):
    """Нельзя продолжать пакет: отправка не подтверждена сообщением пользователя."""


_SEND_ONCE_JS = r"""
const [expected, wanted, formSelector, boxSelector, chipSelector, readySelector] = arguments;
const norm = text => (text || '').replace(/\s+/gu, ' ').trim();
const visible = el => el && el.isConnected && !el.closest('[inert], [aria-hidden="true"]') &&
  el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden' &&
  getComputedStyle(el).display !== 'none';
// Проверка и единственный клик выполняются вместе: мышь и фокус не выбирают адресата.
if (location.origin !== 'https://chatgpt.com' || location.pathname !== '/')
  return {dispatched: false, reason: 'Открыта другая страница вместо нового чата'};
if (document.querySelector('[data-message-author-role], [data-talvt-turn-state]'))
  return {dispatched: false, reason: 'В чате уже есть сообщения; повторная отправка запрещена'};
if ([...document.querySelectorAll('[role="dialog"][aria-modal="true"]')].some(visible))
  return {dispatched: false, reason: 'Открыто модальное окно; форма недоступна'};
const boxes = [...document.querySelectorAll(boxSelector)].filter(visible);
if (boxes.length !== 1)
  return {dispatched: false, reason: 'Не найдено единственное видимое поле запроса'};
const box = boxes[0], form = box.closest(formSelector);
if (!form || box.getAttribute('aria-disabled') === 'true' || norm(box.innerText) !== expected)
  return {dispatched: false, reason: 'Черновик изменился после проверки текста'};
if (form.querySelectorAll(chipSelector).length !== wanted ||
    form.querySelectorAll(readySelector).length !== wanted)
  return {dispatched: false, reason: 'Состав или готовность вложений изменились'};
const buttons = [...form.querySelectorAll('button[type="submit"]')].filter(visible);
if (buttons.length !== 1 || buttons[0].disabled || buttons[0].getAttribute('aria-disabled') === 'true')
  return {dispatched: false, reason: 'Кнопка отправки недоступна'};
HTMLButtonElement.prototype.click.call(buttons[0]);
return {dispatched: true};
"""


_SEND_STATE_JS = r"""
const [expected, boxSelector] = arguments;
const norm = text => (text || '').replace(/\s+/gu, ' ').trim();
const users = [...document.querySelectorAll('[data-message-author-role="user"]')];
const confirmed = users.some(user => {
  const texts = [user, ...user.querySelectorAll('.whitespace-pre-wrap, [data-message-content]')]
    .map(el => norm(el.innerText || el.textContent));
  // Текст внешнего контейнера может начинаться с названий прикреплённых файлов.
  return texts.some(text => text === expected || text.endsWith(' ' + expected));
});
const boxes = [...document.querySelectorAll(boxSelector)].filter(el =>
  el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden');
const draft = boxes.length === 1 ? norm(boxes[0].innerText) : null;
return {confirmed, user_messages: users.length, draft_matches: draft === expected,
  draft_chars: draft === null ? null : draft.length};
"""


def click_send(driver, prompt: str, expected_attachments: int = 3) -> None:
    """Одна отправка с проверкой черновика и подтверждением в теле чата.

    После клика не повторяем ни клик, ни Enter: при задержке интерфейса
    это могло бы отправить один товар повторно и потратить лимит генерации.
    """
    expected = _prompt_text(prompt)
    if not expected:
        raise ValueError("Пустой запрос отправлять нельзя")
    wait_online(driver)
    wait_send_ready(driver)
    dispatch_error = None
    try:
        sent = driver.execute_script(_SEND_ONCE_JS, expected, expected_attachments,
                                     FORM, PROMPT_BOX, "[class~='group/composer-attachment']",
                                     "div[role='button'][aria-haspopup='dialog']")
    except Exception as exc:
        # Команда могла дойти до страницы до разрыва связи. Сначала ищем сообщение;
        # дополнительный клик даже в этом случае не выполняем.
        dispatch_error = exc
        log.warning("Результат команды отправки неизвестен: %s; проверяю сообщение без повторного клика", exc)
    else:
        if not sent or not sent.get('dispatched'):
            reason = sent.get('reason', 'нет результата проверки формы') if sent else 'нет результата проверки формы'
            raise SendNotConfirmedError(f"Отправка отменена: {reason}. Пакет остановлен.")
    log.info("Проверяю появление полного запроса в чате после команды отправки")
    timeout = timing('send_confirm_timeout',60)
    started = time.monotonic()
    last_log, state = started, None
    while True:
        check_stop()
        try:
            state = driver.execute_script(_SEND_STATE_JS, expected, PROMPT_BOX)
            if state and state.get('confirmed'):
                log.info("Запрос отправлен и подтверждён сообщением пользователя (%.1f с)", time.monotonic() - started)
                return
        except Exception as exc:
            log.debug("Форма перерисовывается при подтверждении отправки: %s", exc)
        now = time.monotonic()
        if now - started >= timeout:
            break
        if now - last_log >= timing('progress_every',15):
            log.info("Ожидание подтверждения отправки: %.0f с; сообщений пользователя: %s; черновик сохранён: %s",
                     now - started, (state or {}).get('user_messages'), (state or {}).get('draft_matches'))
            last_log = now
        interruptible_sleep(min(timing('send_confirm_poll',0.5), timeout - (now - started)))
    detail = ('Полный запрос остался в форме.' if state and state.get('draft_matches')
              else 'В чате не найдено сообщение с полным запросом.')
    raise SendNotConfirmedError(
        f"Отправка не подтверждена за {timeout:g} с. {detail} "
        "Пакет остановлен; повторная отправка автоматически не выполнялась. "
        "Перед следующим запуском проверьте чат: запрос мог быть принят с задержкой."
    ) from dispatch_error


# ---------- ожидание и скачивание результата ----------
def count_turns(driver) -> int:
    """Только для диагностики: ChatGPT выгружает старые ходы из страницы, поэтому по числу ходов
    нельзя определять появление нового ответа."""
    n = len(driver.find_elements(By.CSS_SELECTOR, TURN))
    log.debug("Ходов в DOM сейчас: %d", n)
    return n


_LAST_TURN_KEY_JS = """
const turns = document.querySelectorAll('[data-talvt-turn-state]');
if (!turns.length) return null;
const t = turns[turns.length - 1];
const k = t.closest('[data-turn-key]');
return k ? k.getAttribute('data-turn-key') : ('idx:' + turns.length);
"""


def mark_last_turn(driver):
    """Запоминает уникальный ключ последнего хода. Вызывать прямо перед отправкой запроса."""
    key = driver.execute_script(_LAST_TURN_KEY_JS)
    log.info("Метка последнего хода перед отправкой: %s (ходов в DOM: %d)", key, count_turns(driver))
    return key


def _new_turn_present(driver, marker) -> bool:
    turns = driver.find_elements(By.CSS_SELECTOR, TURN)
    if not turns:
        return False
    key = driver.execute_script(_LAST_TURN_KEY_JS)
    if marker is not None and not str(marker).startswith("idx:"):
        return key != marker
    # запасной вариант, если у ходов нет data-turn-key
    return key != marker or turns[-1].get_attribute("data-talvt-turn-state") == "in_progress"


# ---------- картинки в ходе ----------
_LOADED_JS = """
const img = arguments[0];
// Последовательные картинки могут быть вне экрана и иметь loading=lazy.
if (img.loading === 'lazy') img.loading = 'eager';
return [img.complete, img.naturalWidth, img.naturalHeight];
"""


def find_result_images(turn) -> list:
    """Карусель и обычные изображения Markdown в пределах текущего ответа.

    Вложения пользователя находятся вне data-response-body и не выбираются.
    src может быть blob:, data:image/... или обычной ссылкой.
    """
    # CSS-объединение возвращает элементы в порядке документа, без дублирования
    # одного DOM-узла, даже если он подходит под оба селектора.
    candidates = turn.find_elements(By.CSS_SELECTOR, f"{GALLERY} img, {RESPONSE_BODY} img")
    # В некоторых каруселях миниатюры — соседи галереи вне response-body.
    for gallery in turn.find_elements(By.CSS_SELECTOR, GALLERY):
        parent = gallery.find_element(By.XPATH, "..")
        candidates.extend(parent.find_elements(By.CSS_SELECTOR, THUMBS))

    result, seen = [], set()
    for img in candidates:
        src = img.get_attribute("src") or ""
        if not src.startswith(("blob:", "data:image/png", "data:image/jpeg", "data:image/webp", "https://", "http://")):
            continue
        if src not in seen:
            seen.add(src)
            result.append(img)
    return result


def _turn_image_state(driver, turn):
    """(готовых изображений, заглушек aria-busy, незавершённых <img>)."""
    imgs = find_result_images(turn)
    loaded = pending = 0
    for im in imgs:
        try:
            complete, w, _ = driver.execute_script(_LOADED_JS, im)
        except Exception:
            pending += 1
            continue
        if complete and w > 0:
            loaded += 1
        else:
            pending += 1
    try:
        busy = len(turn.find_elements(By.CSS_SELECTOR, "[aria-busy='true']"))
    except Exception:
        busy = 0
    return loaded, busy, pending


_FIND_MARKED_JS = """
const marker = arguments[0];
const turns = document.querySelectorAll('[data-talvt-turn-state]');
for (const t of turns) {
  const k = t.closest('[data-turn-key]');
  const key = k ? k.getAttribute('data-turn-key') : null;
  if (key === marker) return t;
}
return null;
"""


def _find_marked_turn(driver, marker):
    """Ход, соответствующий marker (тот же ключ data-turn-key, что в _LAST_TURN_KEY_JS)."""
    turns = driver.find_elements(By.CSS_SELECTOR, TURN)
    if not turns:
        return None
    if marker is None or str(marker).startswith("idx:"):
        return turns[-1]
    return driver.execute_script(_FIND_MARKED_JS, str(marker))


def _loaded_images(driver, turn) -> list:
    """Полностью загруженные изображения из хода (complete && naturalWidth > 0)."""
    loaded = []
    for im in find_result_images(turn):
        try:
            complete, w, _ = driver.execute_script(_LOADED_JS, im)
        except Exception:
            continue
        if complete and w > 0:
            loaded.append(im)
    return loaded


class ChatIdentityError(RuntimeError):
    """Новый товар не получил подтверждённый отдельный чат."""


class ResponseTimeoutError(TimeoutError):
    """Ожидание исчерпано; доступные файлы можно сохранить с отметкой timeout."""
    def __init__(self, message, images=None):
        super().__init__(message)
        self.images = list(images) if images is not None else []


class ConversationLimitError(RuntimeError):
    """Интерфейс сообщил об ограничении длины; это не успешный результат."""
    def __init__(self, message, images=None):
        super().__init__(message)
        self.images = list(images) if images is not None else []


def _parse_conversation_limit(text: str) -> str:
    normalized = re.sub(r"\s+", " ", text).casefold().replace("’", "'")
    markers = (
        "вы достигли максимальной длины этого обсуждения",
        "вы достигли максимальной длины этого разговора",
        "you've reached the maximum length for this conversation",
        "you have reached the maximum length for this conversation",
        "this conversation has reached its maximum length",
    )
    if any(marker in normalized for marker in markers):
        return "ChatGPT сообщил о максимальной длине обсуждения. Ответ может быть неполным."
    return ""


def _raise_if_conversation_limited(driver):
    # Проверяем видимый текст интерфейса, а не CSS-классы конкретной версии баннера.
    text = driver.execute_script("return document.body ? document.body.innerText : ''; ")
    message = _parse_conversation_limit(text or "")
    if not message:
        return
    turns = driver.find_elements(By.CSS_SELECTOR, TURN)
    try:
        images = _loaded_images(driver, turns[-1]) if turns else []
    except Exception:
        images = []
    raise ConversationLimitError(message, images)


# Точный селектор из HTML, снятого во время генерации (русский интерфейс).
STOP_BUTTON = f'{FORM} button[type="button"][aria-label="Остановить"]'
STOP_BUTTON_FALLBACK = (
    f'{FORM} button[aria-label="Stop"], '
    f'{FORM} button[aria-label="Stop generating"], '
    f'{FORM} button[data-testid="stop-button"], '
    f'{FORM} button[data-testid="stop-generating-button"]'
)


def _composer_response_state(driver):
    """Квадрат остановки и готовность существующего редактора к вводу."""
    buttons = driver.find_elements(By.CSS_SELECTOR, STOP_BUTTON + ', ' + STOP_BUTTON_FALLBACK)
    stopping = any(button.is_displayed() for button in buttons)
    editors = driver.find_elements(By.CSS_SELECTOR, PROMPT_BOX)
    input_ready = any(editor.is_displayed() and editor.is_enabled()
                      and editor.get_attribute('contenteditable') == 'true'
                      and editor.get_attribute('aria-disabled') != 'true'
                      for editor in editors)
    return stopping, input_ready


_RESPONSE_LOADING_JS = """
const root = arguments[0];
const response = arguments[1], gallery = arguments[2];
const visible = el => !!(el.getClientRects().length) &&
  getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
const excluded = el => el.closest('form, [data-message-author-role="user"], [class~="group/user-message"]');
const indicators = root.querySelectorAll(
  '[aria-busy="true"], [role="progressbar"], [data-state="loading"], ' +
  '[data-loading="true"], [class*="animate-spin"], [class*="spinner"], [class*="Spinner"]');
const activeAnimation = el => /spin|rotat|load|pulse/i.test(getComputedStyle(el).animationName);
const animated = Array.from(root.querySelectorAll('svg, svg *, [class]')).filter(activeAnimation);
const spinners = Array.from(new Set([...indicators, ...animated]))
  .filter(el => !excluded(el) && visible(el)).length;
const all = Array.from(root.querySelectorAll(response + ' img, ' + gallery + ' img'));
const gallerySources = new Set();
for (const gal of root.querySelectorAll(gallery)) {
  for (const img of gal.querySelectorAll('img')) if (img.src) gallerySources.add(img.src);
  for (const img of gal.parentElement.querySelectorAll('[role="group"] img'))
    if (img.src) gallerySources.add(img.src);
}
const sources = new Set(all.map(img => img.getAttribute('src') || '').filter(Boolean));
const inline = Array.from(sources).filter(src => !gallerySources.has(src)).length;
const missing = all.filter(img => !img.getAttribute('src')).length;
return {spinners, missing, gallery: gallerySources.size, inline};
"""


def _response_loading_state(driver, turn):
    return driver.execute_script(_RESPONSE_LOADING_JS, turn, RESPONSE_BODY, GALLERY)


def _response_observation(driver):
    """Состояние всего последнего ответа, включая текст и все изображения."""
    turns = driver.find_elements(By.CSS_SELECTOR, TURN)
    if not turns:
        return None
    turn = turns[-1]
    state = turn.get_attribute("data-talvt-turn-state")
    images = find_result_images(turn)
    ready, pending, image_signature = [], 0, []
    for img in images:
        complete, width, height = driver.execute_script(_LOADED_JS, img)
        src = img.get_attribute("src")
        image_signature.append((src, bool(complete), width, height))
        if complete and width > 0 and height > 0:
            ready.append(img)
        else:
            pending += 1
    busy = len(turn.find_elements(By.CSS_SELECTOR, "[aria-busy='true']"))
    stopping, input_ready = _composer_response_state(driver)
    texts = tuple(body.text for body in turn.find_elements(By.CSS_SELECTOR, RESPONSE_BODY))
    loading = _response_loading_state(driver, turn)
    loading_signature = (loading['spinners'], loading['missing'], loading['gallery'], loading['inline'])
    signature = (state, tuple(image_signature), texts, busy, pending, stopping, loading_signature, input_ready)
    finished = (state == "complete" and not stopping and input_ready and busy == 0 and pending == 0
                and loading['spinners'] == 0 and loading['missing'] == 0)
    return signature, finished, ready


def _reload_current_chat(driver, expected_url=None):
    """Восстанавливаем только уже отправленный чат, без нового запроса."""
    raw_url = expected_url or driver.current_url
    url, chat_id = chat_url_of(raw_url)
    if not url:
        raise ChatIdentityError("Нельзя обновлять страницу: не подтверждён адрес /c/...")
    driver.set_page_load_timeout(timing('navigation_timeout',60))
    current_url, _ = current_chat_url(driver)
    if current_url == url:
        driver.refresh()
    else:
        driver.get(url)
    log.info("Страница чата %s обновлена; продолжаю проверку ответа и прокрутку", chat_id)
    return url


def _wait_response_stable(driver, timeout: int, settle_seconds: int,
                          autoscroll: bool = True, progress_every: int = 15,
                          stall_timeout: int = 180, max_refreshes: int = 2,
                          chat_url=None) -> list:
    """Ждём complete, исчезновения Stop и стабильности ВСЕГО ответа.

    Число изображений не ограничивает ни ожидание, ни результат.
    Любой новый текст, картинка или загрузка обнуляет окно стабильности.
    """
    started = time.monotonic()
    stable_since, previous = None, None
    last_progress = started
    last_change, last_progress_key = started, None
    refreshes, last_ready = 0, []
    while time.monotonic() - started < timeout:
        try:
            if autoscroll:
                scroll_chat_to_bottom(driver)
            _raise_if_conversation_limited(driver)
            observation = _response_observation(driver)
            now = time.monotonic()
            if observation is not None:
                signature, finished, ready = observation
                last_ready = ready
                # Количество спиннеров может меняться в анимации без реального
                # продвижения; для восстановления отслеживаем текст/картинки/статус.
                progress_key = signature[:3] if isinstance(signature, tuple) else signature
                if progress_key != last_progress_key:
                    last_change, last_progress_key = now, progress_key
                # Завершение определяется UI и загрузкой ресурсов, не форматом
                # карусели и не предполагаемым количеством будущих картинок.
                loading = signature[6] if isinstance(signature, tuple) and len(signature) >= 7 else None
                if not finished:
                    stable_since = None
                elif signature != previous or stable_since is None:
                    stable_since = now
                elif now - stable_since >= settle_seconds:
                    log.info("Ответ завершён и стабилен %d с; готово изображений: %d",
                             settle_seconds, len(ready))
                    return ready
                previous = signature
                if now - last_progress >= progress_every:
                    log.info("Ожидание всего ответа: %.0f с, готово изображений %d, complete=%s",
                             now - started, len(ready), finished)
                    if loading:
                        log.info("Загрузка ответа: индикаторов=%d, пустых img=%d, карусель=%d, вне карусели=%d, окно=%d с",
                                 *loading, settle_seconds)
                    if isinstance(signature, tuple) and len(signature) == 8:
                        log.info("Кнопка остановки=%s, поле ввода доступно=%s", signature[5], signature[7])
                    last_progress = now
            else:
                stable_since, previous = None, None
        except ConversationLimitError:
            raise
        except Exception as exc:
            # Перерисовка DOM не является подтверждением завершения ответа.
            stable_since, previous = None, None
            log.debug("Ответ перерисован, повторяю проверку: %s", exc)
        now = time.monotonic()
        if max_refreshes > refreshes and now - last_change >= stall_timeout:
            refreshes += 1
            log.warning("Нет изменений ответа %.0f с: обновление страницы %d/%d. Запрос повторно не отправляется.",
                        now - last_change, refreshes, max_refreshes)
            try:
                chat_url = _reload_current_chat(driver, chat_url)
            except Exception as exc:
                log.warning("Обновление страницы не завершилось штатно: %s; продолжаю проверять текущий чат", exc)
            # Старые WebElement и blob-адреса не используем после обновления.
            stable_since, previous, last_progress_key = None, None, None
            last_ready = []
            last_change = time.monotonic()
        _pause('response_poll',2)
    raise ResponseTimeoutError(f"Ответ не завершился и не стабилизировался за {timeout:.0f} с", last_ready)


def wait_generation_done(driver, marker, timeout: int = 1800,
                         appear_timeout: int = 180, autoscroll: bool = True,
                         progress_every: int = 15,
                         expected_images: int = 0,
                         image_grace: int = 60,
                         settle_seconds: int = 5,
                         stall_timeout: int = 180, max_refreshes: int = 2,
                         chat_url=None) -> None:
    """Ожидаем весь ответ, а не первые expected_images картинок.

    expected_images/image_grace оставлены для совместимости вызовов.
    Преждевременный выход по количеству изображений отключён.
    """
    started = time.monotonic()
    appearance_refreshed = False
    while time.monotonic() - started < min(appear_timeout, timeout):
        _raise_if_conversation_limited(driver)
        if _new_turn_present(driver, marker):
            remaining = timeout - (time.monotonic() - started)
            images = _wait_response_stable(driver, remaining, settle_seconds,
                                           autoscroll, progress_every,
                                           stall_timeout=stall_timeout, max_refreshes=max_refreshes,
                                           chat_url=chat_url)
            if expected_images and len(images) < expected_images:
                log.warning("Ответ завершён: получено %d из запрошенных %d изображений",
                            len(images), expected_images)
            return
        if not appearance_refreshed and time.monotonic() - started >= min(timing('appearance_refresh_after',60), appear_timeout / 2):
            appearance_refreshed = True
            try:
                _reload_current_chat(driver, chat_url)
            except Exception as exc:
                log.warning("Не удалось обновить чат при ожидании первого ответа: %s", exc)
        if autoscroll:
            scroll_chat_to_bottom(driver)
        _pause('appearance_poll',1)
    raise ResponseTimeoutError(f"Новый ответ не появился за {min(appear_timeout, timeout)} с")


def last_response_text(driver) -> str:
    """Текст ответа ассистента из последнего хода (без текста самого запроса)."""
    turns = driver.find_elements(By.CSS_SELECTOR, TURN)
    if not turns:
        return ""
    texts = [e.text.strip() for e in turns[-1].find_elements(By.CSS_SELECTOR, RESPONSE_BODY)]
    texts = [t for t in texts if t]
    texts = [t for t in texts if not any(t != o and t in o for o in texts)]  # убираем вложенные дубли
    return "\n---\n".join(texts) if texts else turns[-1].text


def collect_images(driver, expected: int, marker=None,
                   first_timeout: int = 180, settle_timeout: int = 2,
                   hard_timeout: int = 600) -> list:
    """Повторно проверяем окончание ответа и возвращаем ВСЕ картинки.

    expected — справочное число из запроса, а не лимит скачивания.
    Дополнительное окно стабильности ловит запоздавшие изменения DOM.
    marker/first_timeout сохранены для совместимости старых вызовов.
    """
    images = _wait_response_stable(driver, hard_timeout, settle_timeout, max_refreshes=timing('collect_refreshes',1))
    log.info("Собраны все изображения ответа: %d (запрошено %d)", len(images), expected)
    return images


_FETCH_JS = """
const url = arguments[0], done = arguments[arguments.length - 1];
fetch(url).then(r => r.blob()).then(b => {
  const fr = new FileReader();
  fr.onloadend = () => done({mime: b.type, data: String(fr.result).split(',')[1]});
  fr.readAsDataURL(b);
}).catch(e => done({error: String(e)}));
"""


_CANVAS_IMAGE_JS = """
const img = arguments[0];
try {
  if (!img.complete || !img.naturalWidth || !img.naturalHeight)
    return {error: 'Image is not decoded'};
  const canvas = document.createElement('canvas');
  canvas.width = img.naturalWidth; canvas.height = img.naturalHeight;
  canvas.getContext('2d').drawImage(img, 0, 0);
  return {url: canvas.toDataURL('image/png')};
} catch (e) { return {error: String(e)}; }
"""


def _decode_data_image(src: str):
    header, payload = src.split(',', 1)
    mime = header[5:].split(';', 1)[0].lower()
    if mime not in {'image/png', 'image/jpeg', 'image/webp'}:
        raise ValueError(f"Неподдерживаемый формат data URL: {mime}")
    encoded = unquote_to_bytes(payload)
    data = (base64.b64decode(re.sub(rb"\s+", b"", encoded), validate=True)
            if ';base64' in header.lower() else encoded)
    if not data:
        raise ValueError("Пустое изображение в data URL")
    return data, mime


def fetch_image(driver, img, attempts: int = 3):
    """data:image декодируем в Python; blob/HTTP — fetch с canvas-резервом.

    Canvas берёт декодированные пиксели исходного разрешения, не скриншот.
    """
    driver.set_script_timeout(timing('download_timeout',60))
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            src = img.get_attribute("src") or ''
            if src.startswith('data:image/'):
                data, mime = _decode_data_image(src)
                method = 'data URL без fetch'
            else:
                res = driver.execute_async_script(_FETCH_JS, src)
                if res and not res.get('error') and res.get('data'):
                    data, mime = base64.b64decode(res['data'], validate=True), res['mime']
                    method = 'fetch'
                else:
                    log.warning("fetch не сработал; пробую декодированные пиксели исходного размера")
                    fallback = driver.execute_script(_CANVAS_IMAGE_JS, img)
                    if not fallback or fallback.get('error'):
                        raise RuntimeError(f"fetch: {(res or {}).get('error')}; canvas: {(fallback or {}).get('error')}")
                    data, mime = _decode_data_image(fallback['url'])
                    method = 'canvas PNG'
            if mime not in {'image/png', 'image/jpeg', 'image/webp'} or not data:
                raise ValueError(f"Сервер вернул неподдерживаемый/пустой файл: {mime}")
            log.info("Получено изображение: %s, %s, %.0f КБ", method, mime, len(data) / 1024)
            return data, mime
        except Exception as exc:
            last_error = exc
            log.warning("Получение изображения: попытка %d/%d, %s", attempt, attempts, exc)
            if attempt < attempts:
                _pause('download_retry_delay',1)
    raise RuntimeError(f"Не удалось получить изображение за {attempts} попытки") from last_error


# ---------- диагностика ----------
_BIG_IMAGES_JS = """
return Array.from(document.querySelectorAll('img'))
  .filter(i => !i.closest('form') && i.naturalWidth >= 300)
  .map(i => ({src: i.src.slice(0, 90), alt: i.alt, w: i.naturalWidth, h: i.naturalHeight,
              parent: ((i.parentElement && i.parentElement.className) || '').toString().slice(0, 70)}));
"""


def dump_page(driver, tag: str) -> None:
    DEBUG_DIR.mkdir(exist_ok=True)
    driver.save_screenshot(str(DEBUG_DIR / f"{tag}.png"))
    (DEBUG_DIR / f"{tag}.html").write_text(driver.page_source, encoding="utf-8")
    log.info("=== снимок %s: %s", tag, driver.current_url)
    log.info("поле ввода: %d | input[file]: %d | плитки вложений: %d",
             len(driver.find_elements(By.CSS_SELECTOR, PROMPT_BOX)),
             len(driver.find_elements(By.CSS_SELECTOR, FILE_INPUT)),
             len(driver.find_elements(By.CSS_SELECTOR, ATTACH_CHIP)))
    log.info("кнопки submit: %s", [b.get_attribute("aria-label") for b in driver.find_elements(By.CSS_SELECTOR, SEND_BTN)])
    log.info("кнопки формы: %s", [b.get_attribute("aria-label")
                                  for b in driver.find_elements(By.CSS_SELECTOR, f"{FORM} button[aria-label]")])
    turns = driver.find_elements(By.CSS_SELECTOR, TURN)
    log.info("ходов: %d, состояния: %s, галерей: %d, миниатюр: %d",
             len(turns), [t.get_attribute("data-talvt-turn-state") for t in turns],
             len(driver.find_elements(By.CSS_SELECTOR, GALLERY)),
             len(driver.find_elements(By.CSS_SELECTOR, THUMBS)))
    imgs = driver.execute_script(_BIG_IMAGES_JS)
    log.info("крупные изображения вне формы: %d", len(imgs))
    for im in imgs[-8:]:
        log.info("   %s", im)

def _empty_chat_ready(driver) -> bool:
    """Проверяем URL, отсутствие переписки и доступное поле ввода."""
    if driver.current_url.split("?", 1)[0].rstrip("/") != HOME_URL.rstrip("/"):
        return False
    if driver.find_elements(By.CSS_SELECTOR, TURN + ", [data-message-author-role]"):
        return False
    boxes = driver.find_elements(By.CSS_SELECTOR, PROMPT_BOX)
    return any(box.is_displayed() and box.is_enabled() for box in boxes)


def start_new_chat(driver, timeout: int = 30) -> bool:
    """Новый чат на каждый товар; сохранённый state.json не используется."""
    try:
        driver.get(HOME_URL)
        box = WebElementsHandler.wait_for_element_css(PROMPT_BOX, driver=driver, timeout=timing('element_timeout',25), interval=timing('element_poll',1))
        if box is None:
            ManualScriptControl.wait_for_user_input(
                "Войдите в ChatGPT / завершите проверку, затем продолжите."
            )
            driver.get(HOME_URL)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if _empty_chat_ready(driver):
                log.info("Подтверждён новый пустой чат")
                return True
            _pause('url_poll',0.5)
        log.error("Пустой чат не подтверждён (%s); запрос не отправлен", driver.current_url)
        return False
    except Exception:
        log.exception("Не удалось открыть новый чат")
        return False


def current_chat_url(driver):
    return chat_url_of(driver.current_url)


def wait_chat_url(driver, timeout: int = 120, exclude_urls=(), stable_seconds: int = 2):
    """Ждём новый /c/..., не принимая адреса уже обработанных товаров.

    Адрес должен оставаться новым и стабильным stable_seconds: SPA может
    кратковременно показывать URL предыдущего чата сразу после отправки.
    """
    excluded_ids = {chat_url_of(url)[1] for url in exclude_urls}
    deadline = time.monotonic() + timeout
    candidate, candidate_since = None, None
    while time.monotonic() < deadline:
        url, chat_id = current_chat_url(driver)
        now = time.monotonic()
        if url and chat_id not in excluded_ids:
            if url != candidate:
                candidate, candidate_since = url, now
            elif now - candidate_since >= stable_seconds:
                log.info("Подтверждён отдельный чат товара: %s", url)
                return url, chat_id
        else:
            candidate, candidate_since = None, None
        _pause('url_poll',0.5)
    raise ChatIdentityError("Не появился стабильный адрес нового чата; старые URL исключены. Скачивание не начато.")


def assert_chat_identity(driver, expected_url):
    actual_url, _ = current_chat_url(driver)
    if actual_url != expected_url:
        raise ChatIdentityError(f"Адрес чата изменился: ожидался {expected_url}, получен {actual_url}. Скачивание остановлено.")
