"""AutoInstaling service.

Usluga HTTP (Flask) przyjmujaca zlecenia z serwera Node (socialtool.onrender.com),
kolejkujaca je i rozwiazujaca sesje instaling.pl w przegladarce (Selenium, headless).

Uruchamiane na Render / w Dockerze. Logika rozwiazywania sesji jest przeniesiona
z deskopowej aplikacji app2.py i dostosowana do pracy serwerowej (headless, kolejka).
"""

import base64
import json
import logging
import os
import queue
import random
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timezone

from flask import Flask, jsonify, request

# ------------------------- KONFIGURACJA -------------------------

AUTOINSTALING_API_KEY = os.environ.get("AUTOINSTALING_API_KEY", "")
INSTALING_WORKERS = max(1, int(os.environ.get("AUTOINSTALING_WORKERS", "1")))
HEADLESS = os.environ.get("INSTALING_HEADLESS", "1") not in {"0", "false", "False"}
DATA_DIR = os.environ.get(
    "DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
)
PORT = int(os.environ.get("PORT", "5000"))

INSTALING_LOGIN_URL = "https://instaling.pl/teacher.php?page=login"
INSTALING_SESSION_HREF_PART = "app/session/app.php"

# --- Synchronizacja wspolnej listy slow z GitHubem ---
INSTALING_GH_OWNER = os.environ.get("INSTALING_GH_OWNER", "SocialTool-dos")
INSTALING_GH_REPO = os.environ.get("INSTALING_GH_REPO", "SocialTool")
INSTALING_GH_BRANCH = os.environ.get("INSTALING_GH_BRANCH", "main")
INSTALING_GH_PATH = os.environ.get("INSTALING_GH_PATH", "instaling_answers.txt")
# Token wylacznie ze zmiennej srodowiskowej - brak wartosci domyslnej.
INSTALING_GH_TOKEN = os.environ.get("INSTALING_GH_TOKEN", "")
INSTALING_GH_RAW_URL = (
    f"https://raw.githubusercontent.com/{INSTALING_GH_OWNER}/{INSTALING_GH_REPO}/"
    f"{INSTALING_GH_BRANCH}/{INSTALING_GH_PATH}"
)
INSTALING_GH_API_URL = (
    f"https://api.github.com/repos/{INSTALING_GH_OWNER}/{INSTALING_GH_REPO}/"
    f"contents/{INSTALING_GH_PATH}"
)
INSTALING_ANSWERS_HEADER = (
    "# AutoInstaling - zapisane pary slow (pytanie=odpowiedz). Mozesz edytowac recznie.\n"
)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger("autoinstaling")


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def get_instaling_answers_file():
    """Plik z zapamietanymi parami (pytanie=odpowiedz)."""
    os.makedirs(DATA_DIR, exist_ok=True)
    return os.path.join(DATA_DIR, "instaling_answers.txt")


# ------------------------- LISTA SLOW -------------------------


def _inst_parse_answers_text(text):
    """Parsuje tekst listy slow (format pytanie=odpowiedz) do slownika."""
    answers = {}
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().lower()
        value = value.strip()
        if key and value:
            answers[key] = value
    return answers


def _inst_serialize_answers(answers):
    """Zamienia slownik odpowiedzi na tekst pliku (posortowany, z naglowkiem)."""
    lines = [INSTALING_ANSWERS_HEADER]
    for key in sorted(answers):
        lines.append(f"{key}={answers[key]}\n")
    return "".join(lines)


def instaling_load_answers():
    """Wczytuje lokalny slownik odpowiedzi {pytanie_lower: odpowiedz}."""
    path = get_instaling_answers_file()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return _inst_parse_answers_text(handle.read())
    except Exception:
        return {}


def instaling_save_answers(answers):
    """Zapisuje slownik odpowiedzi do pliku txt (czytelny, edytowalny recznie)."""
    path = get_instaling_answers_file()
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(_inst_serialize_answers(answers))
        return True
    except Exception:
        return False


def instaling_fetch_remote_answers(timeout=10):
    """Pobiera wspolna liste slow z GitHuba. Zwraca dict (pusty przy bledzie)."""
    try:
        req = urllib.request.Request(
            INSTALING_GH_RAW_URL, headers={"User-Agent": "SocialTool"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return _inst_parse_answers_text(response.read().decode("utf-8", errors="replace"))
    except Exception:
        return {}


def instaling_load_all_answers(timeout=10):
    """Scala liste lokalna z lista z GitHuba (zdalna ma priorytet)."""
    merged = instaling_load_answers()
    merged.update(instaling_fetch_remote_answers(timeout))
    return merged


def _inst_github_get_file(token=None):
    """Pobiera aktualny plik z GitHuba. Zwraca (tekst, sha) lub (None, None)."""
    req = urllib.request.Request(
        INSTALING_GH_API_URL + f"?ref={INSTALING_GH_BRANCH}",
        headers={
            "Authorization": f"Bearer {token or INSTALING_GH_TOKEN}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "SocialTool",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as response:
        data = json.loads(response.read().decode("utf-8"))
    content_b64 = (data or {}).get("content", "")
    text = base64.b64decode(content_b64).decode("utf-8", errors="replace") if content_b64 else ""
    return text, (data or {}).get("sha")


def instaling_push_new_answers(answers, log=None, token=None):
    """Dopisuje brakujace pary slow do pliku na GitHubie. Zwraca liczbe dodanych."""

    def note(message):
        if callable(log):
            log(message)

    effective_token = token or INSTALING_GH_TOKEN
    if not effective_token:
        note("GitHub: brak tokenu (gitsocialtooltoken / INSTALING_GH_TOKEN) - pomijam zapis wspolnej listy.")
        return 0
    try:
        remote_text, sha = _inst_github_get_file(effective_token)
    except Exception as error:
        note(f"GitHub: nie udalo sie pobrac listy ({error}).")
        return 0
    remote = _inst_parse_answers_text(remote_text)
    new_keys = [key for key in answers if key not in remote]
    if not new_keys:
        return 0
    merged = dict(remote)
    merged.update(answers)
    payload = {
        "message": f"AutoInstaling: dodano {len(new_keys)} nowych slow",
        "content": base64.b64encode(_inst_serialize_answers(merged).encode("utf-8")).decode("ascii"),
        "branch": INSTALING_GH_BRANCH,
    }
    if sha:
        payload["sha"] = sha
    req = urllib.request.Request(
        INSTALING_GH_API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {INSTALING_GH_TOKEN}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "SocialTool",
        },
        method="PUT",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            response.read()
    except Exception as error:
        note(f"GitHub: nie udalo sie zapisac ({error}).")
        return 0
    note(f"GitHub: dodano {len(new_keys)} nowych slow do wspolnej listy.")
    return len(new_keys)


# ------------------------- SELENIUM / AUTOMATYZACJA -------------------------


def _inst_pick_wrong_answer(answers, correct, prompt):
    """Wybierze celowo bledna odpowiedz (inna niz poprawna)."""
    pool = [value for value in answers.values() if value and value != correct]
    if pool:
        return random.choice(pool)
    if prompt:
        return prompt
    return "?"


def _inst_sleep(stop_event, low, high):
    """Losowa pauza imitujaca czlowieka. Zwraca False gdy przerwano."""
    deadline = time.time() + random.uniform(low, high)
    while time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            return False
        time.sleep(min(0.1, max(0.0, deadline - time.time())))
    return True


def _inst_find(driver, by, value, timeout=0.0, visible=True):
    """Znajduje element (domyslnie WIDOCZNY) lub zwraca None."""
    from selenium.common.exceptions import NoSuchElementException

    def _locate(d):
        elements = d.find_elements(by, value)
        for element in elements:
            if not visible:
                return element
            try:
                if element.is_displayed():
                    return element
            except Exception:
                continue
        raise NoSuchElementException(f"Brak widocznego elementu: {value}")

    if timeout and timeout > 0:
        from selenium.webdriver.support.ui import WebDriverWait

        try:
            return WebDriverWait(driver, timeout, poll_frequency=0.3).until(_locate)
        except Exception:
            return None
    try:
        return _locate(driver)
    except Exception:
        return None


def _inst_find_by_text(driver, tag, text, timeout=0.0, exact=True):
    """Znajduje element po widocznym tekscie (XPath)."""
    from selenium.webdriver.common.by import By

    if exact:
        xpath = f"//{tag}[normalize-space(.)='{text}']"
    else:
        xpath = f"//{tag}[contains(normalize-space(.), '{text}')]"
    return _inst_find(driver, By.XPATH, xpath, timeout)


def _inst_text(driver, by, value):
    element = _inst_find(driver, by, value)
    if element is None:
        return ""
    try:
        return (element.text or "").strip()
    except Exception:
        return ""


def _inst_type_human(element, text, stop_event):
    """Pisze znak po znaku z losowymi odstepami (jak czlowiek)."""
    for char in text:
        if stop_event is not None and stop_event.is_set():
            return False
        element.send_keys(char)
        time.sleep(random.uniform(0.06, 0.17))
        if random.random() < 0.07:
            if not _inst_sleep(stop_event, 0.25, 0.85):
                return False
    return True


def _inst_click_human(driver, element, stop_event=None):
    """Klika jak czlowiek - najpierw ruch kursora na element, potem klik."""
    from selenium.webdriver.common.action_chains import ActionChains

    try:
        ActionChains(driver).move_to_element(element).pause(
            random.uniform(0.15, 0.45)
        ).click(element).perform()
        return True
    except Exception:
        try:
            element.click()
            return True
        except Exception:
            return False


def _inst_handle_alert(driver, log=None, accept=True):
    """Zamyka natywne okno JS (alert/confirm/prompt) - blokuje ono Selenium."""
    try:
        alert = driver.switch_to.alert
    except Exception:
        return False
    try:
        text = alert.text
    except Exception:
        text = ""
    try:
        if accept:
            alert.accept()
        else:
            alert.dismiss()
    except Exception:
        return False
    if callable(log):
        log(f"Zamknieto okno dialogowe: {text or 'dialog'}")
    return True


def _inst_switch_to_new_window(driver, log=None):
    """Jesli klikniecie otworzylo nowa karte/okno, przelacza sie na nie."""
    try:
        handles = driver.window_handles
    except Exception:
        return False
    if len(handles) <= 1:
        return False
    try:
        if driver.current_window_handle != handles[-1]:
            driver.switch_to.window(handles[-1])
            if callable(log):
                log("Przelaczam na nowa karte przegladarki.")
            return True
    except Exception:
        pass
    return False


def _inst_accept_cookies(driver):
    """Zamyka ewentualny baner cookies (jesli jest)."""
    from selenium.webdriver.common.by import By

    for label in ("Akceptuj", "Akceptuję", "Zgadzam", "Zgadzam się", "OK", "Rozumiem"):
        button = _inst_find_by_text(driver, "button", label, timeout=0)
        if button is None:
            button = _inst_find(driver, By.XPATH, f"//a[normalize-space(.)='{label}']", timeout=0)
        if button is not None:
            try:
                button.click()
                time.sleep(random.uniform(0.3, 0.8))
                return
            except Exception:
                pass


def instaling_open_browser():
    """Uruchamia przegladarke Chrome (headless na serwerze)."""
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service

    options = Options()
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--disable-infobars")
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    options.add_argument("--disable-notifications")
    options.add_argument("--disable-popup-blocking")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-gpu")
    options.add_argument("--lang=pl-PL")
    options.add_experimental_option("excludeSwitches", ["enable-automation", "enable-logging"])
    options.add_experimental_option("useAutomationExtension", False)
    try:
        options.page_load_strategy = "eager"
    except Exception:
        pass

    if HEADLESS:
        options.add_argument("--headless=new")
        options.add_argument("--window-size=1440,900")

    chrome_bin = os.environ.get("CHROME_BIN")
    if chrome_bin:
        options.binary_location = chrome_bin

    if not HEADLESS:
        # Trwaly profil tylko w trybie z oknem (lokalnie).
        try:
            profile_dir = os.path.join(DATA_DIR, "instaling_profile")
            os.makedirs(profile_dir, exist_ok=True)
            options.add_argument(f"--user-data-dir={profile_dir}")
        except Exception:
            pass

    driver_path = os.environ.get("CHROMEDRIVER_PATH")
    if driver_path:
        driver = webdriver.Chrome(service=Service(executable_path=driver_path), options=options)
    else:
        driver = webdriver.Chrome(options=options)

    try:
        driver.set_page_load_timeout(30)
        driver.set_script_timeout(30)
    except Exception:
        pass
    return driver


def instaling_do_login(driver, login, password, log, stop_event):
    """Loguje sie na instaling.pl. Zwraca (ok, opis)."""
    from selenium.webdriver.common.by import By

    log("Otwieram strone logowania instaling.pl...")
    driver.get(INSTALING_LOGIN_URL)
    email_box = _inst_find(driver, By.ID, "log_email", timeout=30)
    if email_box is None:
        return False, "Nie udalo sie wczytac strony logowania instaling.pl"
    _inst_accept_cookies(driver)
    _inst_sleep(stop_event, 0.8, 1.6)

    try:
        email_box.click()
    except Exception:
        pass
    _inst_type_human(email_box, login, stop_event)
    _inst_sleep(stop_event, 0.6, 1.4)

    pass_box = _inst_find(driver, By.ID, "log_password", timeout=10)
    if pass_box is None:
        return False, "Nie znaleziono pola hasla (#log_password)"
    try:
        pass_box.click()
    except Exception:
        pass
    _inst_type_human(pass_box, password, stop_event)
    _inst_sleep(stop_event, 0.6, 1.4)

    submit = _inst_find(driver, By.CSS_SELECTOR, "button[type='submit']", timeout=10)
    if submit is None:
        submit = _inst_find_by_text(driver, "button", "ZALOGUJ", timeout=3)
    if submit is None:
        return False, "Nie znaleziono przycisku ZALOGUJ"
    log("Klikam ZALOGUJ...")
    _inst_click_human(driver, submit, stop_event)
    _inst_switch_to_new_window(driver, log)
    _inst_handle_alert(driver, log, accept=True)

    for _ in range(45):
        if stop_event is not None and stop_event.is_set():
            return False, "Przerwano logowanie"
        _inst_handle_alert(driver, log, accept=True)
        if _inst_find(driver, By.XPATH, f"//a[contains(@href,'{INSTALING_SESSION_HREF_PART}')]"):
            return True, login
        error_box = _inst_find(driver, By.CSS_SELECTOR, "#log_email_error, #log_password_error")
        if error_box is not None:
            error_text = (error_box.text or "").strip()
            if error_text:
                return False, error_text
        time.sleep(0.7)
    return False, "Nie udalo sie zalogowac (przekroczono czas oczekiwania)"


def _inst_read_prompt(driver):
    """Odczytuje widoczne slowo/pytanie z arkusza."""
    from selenium.webdriver.common.by import By

    for element_id in ("question_word", "question_translation"):
        text = _inst_text(driver, By.ID, element_id)
        if text:
            return text
    return ""


def instaling_return_to_main(driver, log, stop_event):
    """Klika 'Powrot na strone glowna' (id #return_mainpage), jesli jest widoczny."""
    from selenium.webdriver.common.by import By

    button = _inst_find(driver, By.ID, "return_mainpage", timeout=2)
    if button is None:
        button = _inst_find_by_text(driver, "button", "Powrót na stronę główną", timeout=0)
    if button is None:
        return False
    log("Klikam 'Powrót na stronę główną'...")
    _inst_click_human(driver, button, stop_event)
    _inst_switch_to_new_window(driver, log)
    _inst_handle_alert(driver, log, accept=True)
    _inst_sleep(stop_event, 1.5, 3.0)
    return True


def instaling_start_session(driver, log, stop_event):
    """Rozpoczyna lub kontynuuje sesje."""
    from selenium.webdriver.common.by import By

    def session_active():
        return (
            _inst_find_by_text(driver, "button", "Sprawdź", timeout=0) is not None
            or _inst_find(driver, By.ID, "answer", timeout=0) is not None
            or _inst_find(driver, By.ID, "question_translation", timeout=0) is not None
            or _inst_find(driver, By.ID, "question_word", timeout=0) is not None
        )

    _inst_handle_alert(driver, log, accept=True)

    if session_active():
        log("Sesja jest juz aktywna.")
        return True

    instaling_return_to_main(driver, log, stop_event)
    _inst_handle_alert(driver, log, accept=True)

    link = _inst_find(
        driver, By.XPATH, f"//a[contains(@href,'{INSTALING_SESSION_HREF_PART}')]", timeout=8
    )
    if link is not None:
        log("Klikam link sesji (Rozpocznij / Dokoncz sesje)...")
        _inst_click_human(driver, link, stop_event)
        _inst_switch_to_new_window(driver, log)
        _inst_handle_alert(driver, log, accept=True)
        _inst_sleep(stop_event, 1.5, 3.0)
        _inst_handle_alert(driver, log, accept=True)
        if session_active():
            log("Sesja wystartowala po kliknieciu linku.")
            return True
    else:
        log("Brak linku sesji - szukam przycisku na biezacej stronie.")

    button_xpath = (
        "//div[@id='continue_session_button']//button"
        " | //div[@id='continue_session_page']//button"
        " | //div[@id='start_session_button']//button"
        " | //button[contains(@class,'btn-start-session') and contains(normalize-space(.), 'sesj')]"
        " | //button[normalize-space(.)='Rozpocznij sesję']"
        " | //button[normalize-space(.)='Kontynuuj sesję']"
    )

    for attempt in range(1, 4):
        if stop_event is not None and stop_event.is_set():
            return False
        start_btn = _inst_find(driver, By.XPATH, button_xpath, timeout=10)
        if start_btn is None:
            log("Nie znaleziono przycisku 'Rozpocznij/Kontynuuj sesje'.")
            return False
        log(f"Klikam przycisk sesji (proba {attempt}/3)...")
        _inst_click_human(driver, start_btn, stop_event)
        _inst_switch_to_new_window(driver, log)
        _inst_handle_alert(driver, log, accept=True)
        _inst_sleep(stop_event, 1.8, 3.2)
        _inst_handle_alert(driver, log, accept=True)
        if session_active():
            log("Sesja wystartowala.")
            return True
    return session_active()


def instaling_solve_session(driver, answers, log, stop_event, wrong_chance=0):
    """Rozwiazuje jedna sesje. Zwraca (liczba_pytan, liczba_nowych_slow)."""
    from selenium.webdriver.common.by import By

    solved = 0
    learned = 0
    idle_streak = 0
    for _ in range(400):
        if stop_event is not None and stop_event.is_set():
            break
        check_btn = _inst_find_by_text(driver, "button", "Sprawdź", timeout=0)
        if check_btn is None:
            check_btn = _inst_find_by_text(driver, "button", "Sprawd", timeout=0, exact=False)
        if check_btn is None:
            idle_streak += 1
            if idle_streak > 25:
                break
            time.sleep(0.7)
            continue
        idle_streak = 0

        prompt = _inst_read_prompt(driver)
        known_answer = answers.get(prompt.lower()) if prompt else None
        answer_box = _inst_find(driver, By.ID, "answer")
        if known_answer and answer_box is not None:
            typed_answer = known_answer
            if wrong_chance and random.randint(1, 100) <= wrong_chance:
                typed_answer = _inst_pick_wrong_answer(answers, known_answer, prompt)
                log(f"Celowo bledna odpowiedz (test): {typed_answer}")
            try:
                answer_box.clear()
            except Exception:
                pass
            try:
                answer_box.click()
            except Exception:
                pass
            _inst_type_human(answer_box, typed_answer, stop_event)
            _inst_sleep(stop_event, 0.4, 1.0)

        _inst_click_human(driver, check_btn, stop_event)
        _inst_handle_alert(driver, log, accept=True)
        _inst_sleep(stop_event, 1.2, 2.5)

        revealed_word = _inst_text(driver, By.ID, "word")
        revealed_translation = _inst_text(driver, By.ID, "answer_translations")
        if revealed_word and revealed_translation:
            answers[revealed_translation.lower()] = revealed_word
            answers[revealed_word.lower()] = revealed_translation
            if not known_answer:
                learned += 1
            instaling_save_answers(answers)

        solved += 1
        next_btn = _inst_find(driver, By.ID, "next_word", timeout=8)
        if next_btn is None:
            break
        _inst_click_human(driver, next_btn, stop_event)
        _inst_handle_alert(driver, log, accept=True)
        _inst_sleep(stop_event, 1.0, 2.2)

    instaling_return_to_main(driver, log, stop_event)
    return solved, learned


def run_instaling_automation(login, password, sessions, log, stop_event, wrong_chance=0, gh_token=""):
    """Pelny przebieg: logowanie + N sesji. Zwraca (ok, opis, wynik)."""
    driver = None
    total_solved = 0
    total_learned = 0
    try:
        driver = instaling_open_browser()
        logged_ok, info = instaling_do_login(driver, login, password, log, stop_event)
        if not logged_ok:
            return False, info, {"solved": 0, "learned": 0}
        log("Zalogowano pomyslnie.")
        answers = instaling_load_all_answers()
        for session_index in range(1, sessions + 1):
            if stop_event is not None and stop_event.is_set():
                break
            log(f"--- Sesja {session_index}/{sessions} ---")
            if not instaling_start_session(driver, log, stop_event):
                log(f"Sesja {session_index}: nie udalo sie wystartowac.")
                break
            solved, learned = instaling_solve_session(
                driver, answers, log, stop_event, wrong_chance
            )
            total_solved += solved
            total_learned += learned
            log(f"Sesja {session_index} zakonczona: {solved} pytan, nowych slow: {learned}")
            instaling_push_new_answers(answers, log, gh_token)
            _inst_sleep(stop_event, 2.0, 4.0)
        instaling_push_new_answers(answers, log, gh_token)
        log("AutoInstaling zakonczony.")
        return True, "", {"solved": total_solved, "learned": total_learned}
    except Exception as error:
        logger.exception("Blad AutoInstaling")
        log(f"Blad AutoInstaling: {error}")
        return False, str(error), {"solved": total_solved, "learned": total_learned}
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass


# ------------------------- KOLEJKA ZADAN -------------------------


class JobManager:
    """Kolejka zadan z workerami - zadania sa przetwarzane po kolei, bez lagow."""

    def __init__(self, workers=1):
        self._queue = queue.Queue()
        self._jobs = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._seq = 0
        self._workers = []
        for index in range(workers):
            thread = threading.Thread(
                target=self._worker_loop, name=f"instaling-worker-{index}", daemon=True
            )
            thread.start()
            self._workers.append(thread)

    def submit(self, login, password, sessions, wrong_chance, requested_by, gh_token=""):
        with self._lock:
            self._seq += 1
            seq = self._seq
            job_id = uuid.uuid4().hex[:12]
            job = {
                "job_id": job_id,
                "seq": seq,
                "status": "queued",
                "login": login,
                "password": password,
                "gh_token": gh_token,
                "sessions": sessions,
                "wrong_chance": wrong_chance,
                "requested_by": requested_by,
                "position": None,
                "message": "Zadanie w kolejce",
                "logs": [],
                "created_at": now_iso(),
                "started_at": None,
                "finished_at": None,
                "result": None,
            }
            self._jobs[job_id] = job
        self._queue.put(job_id)
        self._update_positions()
        return self.get(job_id)

    @staticmethod
    def _sanitize(job):
        """Kopia zadania bez sekretow (haslo, token) - bezpieczna do wyslania w API."""
        return {
            key: value
            for key, value in job.items()
            if key not in ("password", "gh_token")
        }

    def get(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            return self._sanitize(job) if job else None

    def _raw(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def list(self):
        with self._lock:
            return [self._sanitize(job) for job in self._jobs.values()]

    def summary(self):
        with self._lock:
            jobs = list(self._jobs.values())
        counts = {"queued": 0, "running": 0, "done": 0, "error": 0}
        for job in jobs:
            counts[job["status"]] = counts.get(job["status"], 0) + 1
        active = next((job for job in jobs if job["status"] == "running"), None)
        return {
            "queue_length": counts.get("queued", 0),
            "running": counts.get("running", 0),
            "done": counts.get("done", 0),
            "error": counts.get("error", 0),
            "total": len(jobs),
            "active_job": {
                "job_id": active["job_id"],
                "requested_by": active.get("requested_by"),
                "message": active.get("message"),
            } if active else None,
        }

    def _log_to(self, job_id):
        def _logger(message):
            with self._lock:
                job = self._jobs.get(job_id)
                if job is not None:
                    job["logs"].append(f"[{datetime.now().strftime('%H:%M:%S')}] {message}")
                    if len(job["logs"]) > 500:
                        del job["logs"][:100]
        return _logger

    def _update_positions(self):
        with self._lock:
            queued = [job for job in self._jobs.values() if job["status"] == "queued"]
            queued.sort(key=lambda job: job["seq"])
            for index, job in enumerate(queued, start=1):
                job["position"] = index

    def _worker_loop(self):
        while not self._stop.is_set():
            try:
                job_id = self._queue.get(timeout=1)
            except queue.Empty:
                continue
            job = self._raw(job_id)
            if job is None:
                self._queue.task_done()
                continue

            log = self._log_to(job_id)
            with self._lock:
                stored = self._jobs[job_id]
                stored["status"] = "running"
                stored["started_at"] = now_iso()
                stored["position"] = None
                stored["message"] = "Rozwiazywanie sesji instaling.pl..."
            self._update_positions()

            stop_event = threading.Event()
            try:
                ok, message, result = run_instaling_automation(
                    job["login"],
                    job["password"],
                    job["sessions"],
                    log,
                    stop_event,
                    job["wrong_chance"],
                    job.get("gh_token", ""),
                )
                with self._lock:
                    stored = self._jobs[job_id]
                    stored["status"] = "done" if ok else "error"
                    stored["message"] = message or ("Zakonczono" if ok else "Zadanie zakonczone bledem")
                    stored["result"] = result
                    stored["finished_at"] = now_iso()
            except Exception as error:
                logger.exception("Blad przetwarzania zadania %s", job_id)
                with self._lock:
                    stored = self._jobs[job_id]
                    stored["status"] = "error"
                    stored["message"] = f"Blad: {error}"
                    stored["finished_at"] = now_iso()
            finally:
                self._queue.task_done()


# ------------------------- FLASK -------------------------

app = Flask(__name__)
job_manager = JobManager(workers=INSTALING_WORKERS)


def _check_api_key():
    if not AUTOINSTALING_API_KEY:
        return True
    provided = request.headers.get("X-Api-Key", "")
    return provided == AUTOINSTALING_API_KEY


def _unauthorized():
    return jsonify({"success": False, "message": "Nieautoryzowany dostep"}), 401


@app.get("/health")
def health():
    return jsonify(
        {
            "success": True,
            "status": "ok",
            "workers": INSTALING_WORKERS,
            "headless": HEADLESS,
            "timestamp": now_iso(),
            "queue": job_manager.summary(),
        }
    )


@app.get("/")
def root():
    return jsonify(
        {
            "service": "AutoInstaling",
            "status": "online",
            "endpoints": {
                "GET /health": "Health check",
                "POST /jobs": "Dodaj zadanie AutoInstaling do kolejki",
                "GET /jobs/<job_id>": "Status zadania",
                "GET /jobs": "Lista zadan",
                "GET /queue": "Status kolejki",
            },
        }
    )


@app.post("/jobs")
def create_job():
    if not _check_api_key():
        return _unauthorized()

    payload = request.get_json(silent=True) or {}
    login = str(payload.get("login", "")).strip()
    password = str(payload.get("password", ""))
    requested_by = str(payload.get("requested_by", "")).strip()

    try:
        sessions = int(payload.get("sessions", 1))
    except (TypeError, ValueError):
        sessions = 0
    try:
        wrong_chance = int(payload.get("wrong_chance", 0))
    except (TypeError, ValueError):
        wrong_chance = -1

    if not login or not password:
        return jsonify({"success": False, "message": "Brak loginu lub hasla instaling.pl"}), 400
    if sessions < 1 or sessions > 50:
        return jsonify({"success": False, "message": "Liczba sesji musi byc w zakresie 1-50"}), 400
    if wrong_chance < 0 or wrong_chance > 100:
        return jsonify({"success": False, "message": "Procent blednych odpowiedzi musi byc w zakresie 0-100"}), 400

    gh_token = request.headers.get("X-GitHub-Token", "").strip()

    job = job_manager.submit(login, password, sessions, wrong_chance, requested_by, gh_token)
    logger.info(
        "Przyjeto zadanie %s od %s (sesje=%s, wrong=%s)",
        job["job_id"],
        requested_by or "?",
        sessions,
        wrong_chance,
    )
    return jsonify({"success": True, "job_id": job["job_id"], "position": job.get("position"), "job": job}), 202


@app.get("/jobs/<job_id>")
def get_job(job_id):
    if not _check_api_key():
        return _unauthorized()
    job = job_manager.get(job_id)
    if job is None:
        return jsonify({"success": False, "message": "Zadanie nie znalezione"}), 404
    return jsonify({"success": True, "job": job})


@app.get("/jobs")
def list_jobs():
    if not _check_api_key():
        return _unauthorized()
    return jsonify({"success": True, "jobs": job_manager.list()})


@app.get("/queue")
def queue_status():
    if not _check_api_key():
        return _unauthorized()
    return jsonify({"success": True, **job_manager.summary()})


if __name__ == "__main__":
    logger.info("Start AutoInstaling (workers=%s, headless=%s)", INSTALING_WORKERS, HEADLESS)
    app.run(host="0.0.0.0", port=PORT)
