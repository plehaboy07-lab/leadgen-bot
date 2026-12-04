"""Проверки бизнес-сценариев с подменённой сессией БД (без сети и сторонних пакетов).

Исполняются функции из текущих исходников, а не их копии. Эти тесты не заменяют
интеграционную проверку PostgreSQL/Telegram; её нужно выполнить после деплоя.
"""
import ast
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import enum
from html import escape
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]


def load_definitions(filename, names, namespace):
    tree = ast.parse((ROOT / filename).read_text(encoding="utf-8"))
    nodes = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in names]
    assert {node.name for node in nodes} == set(names)
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node.decorator_list = []
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[]))
    exec(compile(module, str(ROOT / filename), "exec"), namespace)
    return namespace


class Field:
    def __init__(self, name): self.name = name
    def __eq__(self, value): return (self.name, value)


class Query:
    def where(self, *conditions): self.conditions = conditions; return self


class Record(SimpleNamespace):
    external_payment_id = Field("external_payment_id")


class FakeSession:
    def __init__(self, records):
        self.records = records
        self.transactions = []
        self.locks = []
    async def get(self, model, ident, **kwargs):
        if kwargs.get("with_for_update"): self.locks.append((model, ident))
        return self.records.get((model, ident))
    async def execute(self, query):
        key = query.conditions[0][1]
        found = next((t for t in self.transactions if getattr(t, "external_payment_id", None) == key), None)
        return SimpleNamespace(scalar_one_or_none=lambda: found)
    def add(self, transaction): self.transactions.append(transaction)
    async def commit(self): pass
    async def refresh(self, item): pass


class CoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ns = {"enum": enum}
        load_definitions("database/models.py", ["DealStatus", "UserRole", "BuyerPlanCode", "TransactionType", "PaymentType"], ns)
        self.ns = ns
        self.User, self.Deal = type("User", (), {}), type("Deal", (), {})
        self.buyer = Record(id=1, role=ns["UserRole"].BUYER, buyer_credits=2, subscription_until=None,
                            package_expires_at=None, buyer_total_purchases=0, used_trial=False)
        self.scout = Record(id=2, scout_rate=175, balance_hold=0, balance_available=0,
                            referrer_id=None, grandparent_id=None)
        self.deal = Record(id=3, scout_id=2, buyer_id=None, status=ns["DealStatus"].IN_FEED)
        self.session = FakeSession({(self.User, 1): self.buyer, (self.User, 2): self.scout, (self.Deal, 3): self.deal})
        @asynccontextmanager
        async def get_session(): yield self.session
        ns.update(User=self.User, Deal=self.Deal, Transaction=Record, get_session=get_session,
                  select=lambda model: Query(), utcnow=lambda: datetime.now(timezone.utc),
                  BUYER_PLANS={"trial": {"price": 250, "credits": 1, "ttl_days": None, "title": "Пробный"},
                               "package": {"price": 500, "credits": 1, "ttl_days": 90, "title": "Пакет"}},
                  timedelta=timedelta)
        load_definitions("database/crud.py", ["BusinessError", "DealUnavailable", "NotEnoughCredits", "_locked_users",
                         "buy_deal_contact", "mark_deal_success", "resolve_dispute_refund_buyer",
                         "apply_buyer_plan", "mark_payout_done"], ns)

    async def test_purchase_cannot_be_charged_twice(self):
        buy = self.ns["buy_deal_contact"]
        await buy(3, 1)
        with self.assertRaises(self.ns["DealUnavailable"]): await buy(3, 1)
        self.assertEqual(self.buyer.buyer_credits, 1)
        self.assertEqual(self.scout.balance_hold, 175)
        self.assertEqual(self.deal.buyer_id, 1)

    async def test_purchase_locks_deal_and_users(self):
        await self.ns["buy_deal_contact"](3, 1)
        self.assertEqual(self.session.locks, [(self.Deal, 3), (self.User, 1), (self.User, 2)])

    async def test_no_credits_cannot_purchase(self):
        self.buyer.buyer_credits = 0
        with self.assertRaises(self.ns["NotEnoughCredits"]): await self.ns["buy_deal_contact"](3, 1)
        self.assertEqual(self.deal.status, self.ns["DealStatus"].IN_FEED)
        self.assertEqual(self.scout.balance_hold, 0)

    async def test_expired_package_cannot_purchase(self):
        self.buyer.package_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        with self.assertRaises(self.ns["NotEnoughCredits"]): await self.ns["buy_deal_contact"](3, 1)

    async def test_vip_does_not_spend_credits(self):
        self.buyer.subscription_until = datetime.now(timezone.utc) + timedelta(days=1)
        await self.ns["buy_deal_contact"](3, 1)
        self.assertEqual(self.buyer.buyer_credits, 2)

    async def test_own_deal_cannot_be_purchased(self):
        self.deal.scout_id = 1
        with self.assertRaises(self.ns["BusinessError"]): await self.ns["buy_deal_contact"](3, 1)

    async def test_wrong_role_cannot_purchase(self):
        self.buyer.role = self.ns["UserRole"].SCOUT
        with self.assertRaises(self.ns["BusinessError"]): await self.ns["buy_deal_contact"](3, 1)

    async def test_repeat_success_does_not_reward_twice(self):
        self.deal.status = self.ns["DealStatus"].SOLD
        self.deal.buyer_id = 1
        async def release(session, deal, scout): deal.status = self.ns["DealStatus"].SUCCESS
        release_mock = AsyncMock(side_effect=release)
        self.ns["_release_hold_and_reward"] = release_mock
        await self.ns["mark_deal_success"](3, buyer_id=1)
        with self.assertRaises(self.ns["DealUnavailable"]): await self.ns["mark_deal_success"](3, buyer_id=1)
        release_mock.assert_awaited_once()

    async def test_other_buyer_cannot_confirm(self):
        self.deal.status = self.ns["DealStatus"].SOLD
        self.deal.buyer_id = 99
        with self.assertRaises(self.ns["BusinessError"]): await self.ns["mark_deal_success"](3, buyer_id=1)

    async def test_refund_is_applied_only_once(self):
        self.deal.status = self.ns["DealStatus"].DISPUTE
        self.deal.buyer_id = 1
        self.scout.balance_hold, self.scout.warnings_count = 175, 0
        await self.ns["resolve_dispute_refund_buyer"](3)
        with self.assertRaises(self.ns["DealUnavailable"]): await self.ns["resolve_dispute_refund_buyer"](3)
        self.assertEqual((self.buyer.buyer_credits, self.scout.warnings_count), (3, 1))

    async def test_payment_retry_does_not_credit_twice(self):
        apply = self.ns["apply_buyer_plan"]
        plan = self.ns["BuyerPlanCode"].PACKAGE
        await apply(1, plan, external_payment_id="payment-1")
        await apply(1, plan, external_payment_id="payment-1")
        self.assertEqual(self.buyer.buyer_credits, 3)
        self.assertEqual(len(self.session.transactions), 1)

    async def test_trial_can_only_be_used_once(self):
        apply = self.ns["apply_buyer_plan"]
        await apply(1, self.ns["BuyerPlanCode"].TRIAL)
        with self.assertRaises(self.ns["BusinessError"]): await apply(1, self.ns["BuyerPlanCode"].TRIAL)
        self.assertEqual(self.buyer.buyer_credits, 3)

    async def test_payout_preserves_later_income(self):
        self.scout.balance_available = 500
        await self.ns["mark_payout_done"](2, amount=300, external_payment_id="payout-1")
        await self.ns["mark_payout_done"](2, amount=300, external_payment_id="payout-1")
        self.assertEqual(self.scout.balance_available, 200)
        self.assertEqual(len(self.session.transactions), 1)

    async def test_channel_contact_is_sent_privately(self):
        self.deal.seller_contact = "private-contact"
        crud = SimpleNamespace(get_user_by_tg_id=AsyncMock(return_value=self.buyer), buy_deal_contact=AsyncMock(return_value=self.deal))
        ns = {"crud": crud, "NotEnoughCredits": self.ns["NotEnoughCredits"]}
        load_definitions("handlers/buyer.py", ["buy_contact"], ns)
        query = SimpleNamespace(data="buy:3", answer=AsyncMock(), edit_message_reply_markup=AsyncMock(),
                                edit_message_text=AsyncMock())
        bot = SimpleNamespace(send_message=AsyncMock(), send_chat_action=AsyncMock())
        await ns["buy_contact"](SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=123)), SimpleNamespace(bot=bot))
        self.assertEqual(bot.send_message.await_args.kwargs["chat_id"], 123)
        self.assertIn("private-contact", bot.send_message.await_args.kwargs["text"])
        query.edit_message_text.assert_not_awaited()

    async def test_missing_payout_provider_never_reports_success(self):
        ns = {"dataclass": __import__("dataclasses").dataclass, "NDFL_RATE": .13,
              "JUMP_FINANCE_API_KEY": "", "JUMP_FINANCE_PARTNER_ID": "", "PAYMENTS_TEST_MODE": False, "uuid": __import__("uuid")}
        load_definitions("payments_jump.py", ["PayoutResult", "calc_payout", "build_jump_payload", "request_payout"], ns)
        result = await ns["request_payout"](123, "test", "123", None, 100, False)
        self.assertFalse(result.success)
        self.assertEqual(result.amount_sent, 0)

    async def test_test_mode_never_calls_payout_http(self):
        from unittest.mock import Mock, patch
        import sys
        client = Mock(side_effect=AssertionError("Network must not be used"))
        ns = {"dataclass": __import__("dataclasses").dataclass, "NDFL_RATE": .13,
              "JUMP_FINANCE_API_KEY": "configured-key", "JUMP_FINANCE_PARTNER_ID": "test",
              "PAYMENTS_TEST_MODE": True, "uuid": __import__("uuid")}
        load_definitions("payments_jump.py", ["PayoutResult", "calc_payout", "build_jump_payload", "request_payout"], ns)
        with patch.dict(sys.modules, {"httpx": SimpleNamespace(AsyncClient=client)}):
            result = await ns["request_payout"](123, "test", "123", None, 100, False)
        self.assertFalse(result.success)
        client.assert_not_called()

    async def test_test_plan_is_free_even_with_provider_settings(self):
        payment = SimpleNamespace(PAYMENTS_ENABLED=True, create_payment=AsyncMock())
        crud = SimpleNamespace(get_user_by_tg_id=AsyncMock(return_value=self.buyer), apply_buyer_plan=AsyncMock())
        ns = {"crud": crud, "payments": payment, "PAYMENTS_TEST_MODE": True, "JUMP_PAYMENT_URL": "https://example.com/pay",
              "BUYER_PLANS": self.ns["BUYER_PLANS"], "BuyerPlanCode": self.ns["BuyerPlanCode"]}
        load_definitions("handlers/buyer.py", ["buy_plan"], ns)
        query = SimpleNamespace(data="plan:package", answer=AsyncMock(), edit_message_text=AsyncMock())
        await ns["buy_plan"](SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=123)), SimpleNamespace())
        crud.apply_buyer_plan.assert_awaited_once_with(self.buyer.id, self.ns["BuyerPlanCode"].PACKAGE)
        payment.create_payment.assert_not_awaited()
        self.assertIn("без реальных денег", query.edit_message_text.await_args.args[0])

    async def test_admin_button_is_rejected_outside_admin_chat(self):
        ns = {"wraps": __import__("functools").wraps, "ADMIN_CHAT_ID": -100123}
        load_definitions("handlers/access.py", ["admin_only"], ns)
        callback = AsyncMock()
        query = SimpleNamespace(answer=AsyncMock())
        update = SimpleNamespace(effective_chat=SimpleNamespace(id=777), callback_query=query)
        await ns["admin_only"](callback)(update, SimpleNamespace())
        callback.assert_not_awaited()
        query.answer.assert_awaited_once()

    async def test_admin_button_works_in_configured_admin_chat(self):
        ns = {"wraps": __import__("functools").wraps, "ADMIN_CHAT_ID": -100123}
        load_definitions("handlers/access.py", ["admin_only"], ns)
        callback = AsyncMock()
        update = SimpleNamespace(effective_chat=SimpleNamespace(id=-100123), callback_query=SimpleNamespace(answer=AsyncMock()))
        context = SimpleNamespace()
        await ns["admin_only"](callback)(update, context)
        callback.assert_awaited_once_with(update, context)

    def test_user_html_does_not_break_card(self):
        ns = {"escape": escape}
        load_definitions("handlers/buyer.py", ["_card_caption"], ns)
        deal = Record(model_name="<test>", defects_description="A & B", district="<metro>",
                      meeting_time="<time>", battery_percent=90, price=100)
        card = ns["_card_caption"](deal)
        self.assertNotIn("<test>", card)
        self.assertIn("&lt;test&gt;", card)


if __name__ == "__main__":
    unittest.main()
