"""
Интеграция Jump Finance для выплат скаутам.
Документация: https://jump.finance/docs

Два сценария:
  А) Самозанятый (is_self_employed=True):
     - Выводит 100% баланса
     - Платит налог сам через «Мой налог»
     - Нужен ИНН для идентификации

  Б) Обычный физлицо (is_self_employed=False):
     - Платформа выступает налоговым агентом
     - Удерживает НДФЛ 13% и перечисляет в ФНС
     - Скаут получает сумму за вычетом 13%

Пока Jump Finance не подключён полностью — функции возвращают заглушку
с правильной структурой payload, готовой к реальному API.
"""
import asyncio
import uuid
from dataclasses import dataclass

from config import (
    BOT_USERNAME,
    JUMP_FINANCE_API_KEY,
    JUMP_FINANCE_API_URL,
    JUMP_FINANCE_PARTNER_ID,
    NDFL_RATE,
    PAYMENTS_TEST_MODE,
)


@dataclass
class PayoutResult:
    success: bool
    amount_sent: float        # сумма которую получит скаут
    tax_withheld: float       # удержанный НДФЛ (0 для самозанятых)
    payment_id: str           # ID платежа в Jump Finance
    auth_url: str | None      # ссылка для авторизации в Jump Finance (если нужна)
    error: str | None = None  # текст ошибки если success=False


def calc_payout(gross_amount: float, is_self_employed: bool) -> tuple[float, float]:
    """
    Считает сумму к выплате и удержанный НДФЛ.
    Возвращает (net_amount, tax_withheld).
    """
    if is_self_employed:
        return round(gross_amount, 2), 0.0
    tax = round(gross_amount * NDFL_RATE, 2)
    net = round(gross_amount - tax, 2)
    return net, tax


def build_jump_payload(
    phone: str,
    inn: str | None,
    net_amount: float,
    tax_withheld: float,
    is_self_employed: bool,
    description: str,
    idempotency_key: str,
) -> dict:
    """
    Формирует payload для POST /payouts Jump Finance.
    Структура основана на типовом API российских b2b-платёжных шлюзов.
    Уточняется после получения документации от Jump Finance.
    """
    payload = {
        "idempotency_key": idempotency_key,
        "partner_id": JUMP_FINANCE_PARTNER_ID,
        "recipient": {
            "phone": phone,
            "inn": inn or "",
            "employment_type": "self_employed" if is_self_employed else "individual",
        },
        "amount": net_amount,
        "currency": "RUB",
        "description": description,
    }
    if not is_self_employed and tax_withheld > 0:
        payload["tax"] = {
            "type": "ndfl",
            "amount": tax_withheld,
            "rate": NDFL_RATE,
        }
    return payload


async def request_payout(
    telegram_id: int,
    username: str | None,
    phone: str,
    inn: str | None,
    gross_amount: float,
    is_self_employed: bool,
) -> PayoutResult:
    """
    Основная функция выплаты. Вызывается из хендлера payout_confirmed.

    Если JUMP_FINANCE_API_KEY не задан — работаем в тестовом режиме:
    возвращаем корректный PayoutResult без реального HTTP-запроса.
    """
    net_amount, tax_withheld = calc_payout(gross_amount, is_self_employed)
    idempotency_key = str(uuid.uuid4())

    description = (
        f"Выплата скауту @{username or telegram_id} | AppleHub | "
        f"{'Самозанятый' if is_self_employed else 'Физлицо, НДФЛ удержан'}"
    )

    payload = build_jump_payload(
        phone=phone,
        inn=inn,
        net_amount=net_amount,
        tax_withheld=tax_withheld,
        is_self_employed=is_self_employed,
        description=description,
        idempotency_key=idempotency_key,
    )

    # --- Тестовый режим (API ключ не задан) ---
    if PAYMENTS_TEST_MODE or not JUMP_FINANCE_API_KEY:
        return PayoutResult(
            success=False,
            amount_sent=0,
            tax_withheld=0,
            payment_id="",
            auth_url=None,
            error="Автовыплаты не подключены. Заявка будет отправлена администратору для ручной выплаты.",
        )

    # --- Реальный запрос к Jump Finance ---
    try:
        import httpx
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                f"{JUMP_FINANCE_API_URL}/payouts",
                json=payload,
                headers={
                    "Authorization": f"Bearer {JUMP_FINANCE_API_KEY}",
                    "Content-Type": "application/json",
                    "X-Idempotency-Key": idempotency_key,
                },
            )
            if response.status_code in (200, 201):
                data = response.json()
                return PayoutResult(
                    success=True,
                    amount_sent=net_amount,
                    tax_withheld=tax_withheld,
                    payment_id=data.get("id", idempotency_key),
                    auth_url=data.get("auth_url"),
                )
            else:
                return PayoutResult(
                    success=False,
                    amount_sent=0,
                    tax_withheld=0,
                    payment_id="",
                    auth_url=None,
                    error=f"Jump Finance вернул {response.status_code}: {response.text[:200]}",
                )
    except Exception as e:
        return PayoutResult(
            success=False,
            amount_sent=0,
            tax_withheld=0,
            payment_id="",
            auth_url=None,
            error=str(e),
        )


def get_jump_auth_url(telegram_id: int) -> str:
    """
    Ссылка для авторизации скаута в Jump Finance.
    После авторизации скаут сможет получать выплаты на карту.
    Структура URL уточняется после получения документации.
    """
    if JUMP_FINANCE_PARTNER_ID:
        return (
            f"https://app.jump.finance/auth"
            f"?partner_id={JUMP_FINANCE_PARTNER_ID}"
            f"&user_id={telegram_id}"
            f"&redirect=https://t.me/{BOT_USERNAME}"
        )
    return "https://jump.finance"  # заглушка пока нет реальных данных
