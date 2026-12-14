import argparse
from contextlib import contextmanager
from decimal import Decimal
from getpass import getpass
from hashlib import sha256
from http.client import HTTPSConnection, HTTPException
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import ssl
import sys
import time


TAB = "Расчет закупки"
SCOPE = "https://www.googleapis.com/auth/spreadsheets.readonly"
MAX_HOST = "platform-api2.max.ru"
THRESHOLD = Decimal(5)
WILD = re.compile(r"wild[0-9]+")


class AlertError(Exception):
    pass


def normalized(value):
    if value is None:
        return ""
    return " ".join(str(value).casefold().replace("ё", "е").split())


def cell(row, index):
    return row[index] if index < len(row) else ""


def stock_days(items, days):
    if not items or not days or [
        normalized(cell(items[0], index)) for index in range(4)
    ] != ["wild", "модель", "товарная группа", "предмет"] or (
        "".join(normalized(cell(days[0], 0)).split()) != "остатокнадней"
    ):
        raise AlertError("Проверьте заголовки B2:E2 и AD2 листа «Расчет закупки»")

    stocks = {}
    for index, row in enumerate(items[1:], 1):
        wild, model, group, subject = (normalized(cell(row, col)) for col in range(4))
        if not WILD.fullmatch(wild):
            continue
        if not (
            subject == "орехи" or group == "аромадиффузор"
            or (not group and "аромадиффузор" in model)
        ):
            continue
        value = cell(days[index], 0) if index < len(days) else None
        if not isinstance(value, Decimal) or not value.is_finite():
            continue
        stocks[wild] = min(stocks.get(wild, value), value)
    return stocks


def read_sheet(config):
    from google.auth.exceptions import GoogleAuthError
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.service_account import Credentials
    from requests.exceptions import RequestException

    tab = "'" + TAB + "'!"
    try:
        credentials = Credentials.from_service_account_file(config["google_credentials"], scopes=[SCOPE])
        with AuthorizedSession(credentials) as session:
            response = session.get(
                f"https://sheets.googleapis.com/v4/spreadsheets/{config['spreadsheet_id']}/values:batchGet",
                params={
                    "ranges": [tab + "B2:E", tab + "AD2:AD"],
                    "valueRenderOption": "UNFORMATTED_VALUE",
                },
                timeout=30,
            )
        if response.status_code != 200:
            raise AlertError(f"Google Sheets вернул HTTP {response.status_code}")
        items, days = response.json(parse_float=Decimal, parse_int=Decimal)["valueRanges"]
        return stock_days(items.get("values", []), days.get("values", []))
    except (OSError, ValueError, KeyError, TypeError, GoogleAuthError, RequestException):
        raise AlertError("Не удалось прочитать лист через Google Sheets API") from None


def max_request(token, path, payload=None):
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    connection = HTTPSConnection(MAX_HOST, timeout=30, context=ssl.create_default_context())
    try:
        connection.request(
            "GET" if body is None else "POST",
            path,
            body=body,
            headers={"Authorization": token, "Content-Type": "application/json"},
        )
        response = connection.getresponse()
        if response.status != 200:
            raise AlertError(f"MAX вернул HTTP {response.status}")
        data = json.loads(response.read())
        if not isinstance(data, dict) or data.get("success") is False:
            raise AlertError("MAX отклонил запрос")
        return data
    except ssl.SSLCertVerificationError:
        raise AlertError("Windows не доверяет сертификату MAX. Проверьте сертификаты НУЦ Минцифры") from None
    except (OSError, HTTPException, ValueError):
        raise AlertError("MAX не подтвердил запрос. Проверьте подключение и журнал") from None
    finally:
        connection.close()


def send_message(token, user_id, message):
    result = max_request(token, f"/messages?user_id={user_id}", {"text": message})
    sent = result.get("message")
    if not isinstance(sent, dict) or not isinstance(sent.get("body"), dict) or not sent["body"].get("mid"):
        raise AlertError("MAX не вернул идентификатор отправленного сообщения")


def day_text(days):
    if days != days.to_integral_value():
        number = format(days, "f").rstrip("0").replace(".", ",")
        return f"{number} дня"
    number = int(days)
    last_two = abs(number) % 100
    last = last_two % 10
    if last == 1 and last_two != 11:
        unit = "день"
    elif 2 <= last <= 4 and not 12 <= last_two <= 14:
        unit = "дня"
    else:
        unit = "дней"
    return f"{number} {unit}"


def message_batches(stocks, notified, limit=4000):
    pending = sorted(
        ((days, wild) for wild, days in stocks.items() if days < THRESHOLD and wild not in notified)
    )
    batch = []
    length = 0
    for days, wild in pending:
        line = f"{wild} — {day_text(days)}"
        if len(line) > limit:
            raise AlertError("Строка уведомления превышает лимит MAX")
        if batch and length + 1 + len(line) > limit:
            yield batch
            batch, length = [], 0
        length += len(line) + bool(batch)
        batch.append((wild, line))
    if batch:
        yield batch


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as file:
        json.dump(value, file, ensure_ascii=False)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)


def read_notified(path):
    if not path.exists():
        return set()
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, list) or not all(isinstance(wild, str) and WILD.fullmatch(wild) for wild in value):
        raise AlertError("Повреждён файл истории уведомлений")
    return set(value)


def apply_alerts(stocks, state_path, send, pause=time.sleep):
    notified = read_notified(state_path)
    armed = {wild for wild, days in stocks.items() if days >= THRESHOLD}
    remaining = notified - armed
    if notified != remaining:
        write_json(state_path, sorted(remaining))
    delivered = 0
    for batch in message_batches(stocks, remaining):
        if delivered:
            pause(1)
        send("\n".join(line for _, line in batch))
        remaining.update(wild for wild, _ in batch)
        write_json(state_path, sorted(remaining))
        delivered += len(batch)
    return delivered


@contextmanager
def job_lock(path):
    import msvcrt

    with path.open("a+b") as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise AlertError("Проверка уже запущена") from None
        yield


def configure(config_path, vault):
    sheet_id = input("ID Google Таблицы: ").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", sheet_id):
        raise AlertError("Укажите ID таблицы между /d/ и /edit")
    credentials = Path(input("Путь к файлу сервисного аккаунта Google: ").strip().strip('"')).resolve()
    user_id = input("Числовой user_id коллеги в MAX: ").strip()
    if not re.fullmatch(r"[1-9][0-9]{0,18}", user_id) or int(user_id) > 2**63 - 1:
        raise AlertError("Проверьте user_id коллеги")
    if not sys.stdin.isatty():
        raise AlertError("Откройте PowerShell для скрытого ввода токена")
    token = getpass("Токен бота компании в MAX: ").strip()
    if not token or not token.isascii():
        raise AlertError("Проверьте токен бота")
    config = {"spreadsheet_id": sheet_id, "google_credentials": str(credentials), "user_id": int(user_id)}
    stocks = read_sheet(config)
    bot = max_request(token, "/me")
    if bot.get("is_bot") is not True or type(bot.get("user_id")) is not int:
        raise AlertError("MAX не подтвердил бота")
    config["bot_id"] = bot["user_id"]
    vault.set_password("MAX stock alerts", str(config["bot_id"]), token)
    write_json(config_path, config)
    print(f"Бот @{bot.get('username') or config['bot_id']} и таблица доступны. Товаров в проверке: {len(stocks)}.")


def run(mode, local):
    config_path = local / "config.json"
    if mode != "configure" and not config_path.is_file():
        raise AlertError("Сначала выполните настройку с параметром configure")
    from keyring.backends.Windows import WinVaultKeyring

    vault = WinVaultKeyring()
    with job_lock(local / "run.lock"):
        if mode == "configure":
            configure(config_path, vault)
            return
        config = json.loads(config_path.read_text(encoding="utf-8"))
        token = vault.get_password("MAX stock alerts", str(config["bot_id"]))
        if not token:
            raise AlertError("В Диспетчере учётных данных Windows отсутствует токен бота")
        key = sha256(f"{config['spreadsheet_id']}/{config['bot_id']}/{config['user_id']}".encode()).hexdigest()
        state = local / f"notified-{key}.json"
        stocks = read_sheet(config)
        if mode == "check":
            bot = max_request(token, "/me")
            if bot.get("user_id") != config["bot_id"]:
                raise AlertError("Токен не совпадает с настроенным ботом")
            pending = list(message_batches(stocks, read_notified(state)))
            print("\n".join(line for batch in pending for _, line in batch) or "Новых уведомлений нет.")
            return

        def send(message):
            send_message(token, config["user_id"], message)

        delivered = apply_alerts(stocks, state, send)
        logging.info("Проверено позиций: %d. Отправлено позиций: %d.", len(stocks), delivered)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("configure", "check", "send"))
    args = parser.parse_args()
    local = Path(os.environ["LOCALAPPDATA"]) / "MaxStockAlerts"
    local.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(local / "stock-alert.log", maxBytes=256_000, backupCount=2, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler], format="%(asctime)s %(levelname)s %(message)s")
    try:
        run(args.mode, local)
        return 0
    except Exception as error:
        detail = str(error) if isinstance(error, AlertError) else type(error).__name__
        logging.error("%s", detail)
        if sys.stderr is not None:
            print(detail, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
