"""Shared Futu execution and reconciliation for account-owned orders."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
import json
import math
import secrets
from typing import Literal, TypedDict

from .audit import AuditRecorder
from .retirement_execution import RetirementExecution
from .broker import (
    ACTIVE_ORDER_STATUSES,
    BrokerOrderRejectedError,
    BrokerSnapshot,
    IntentTerminationReason,
    KNOWN_ORDER_STATUSES,
    OrderIntent,
    PaperTradingSafetyError,
    TERMINAL_INTENT_STATUSES,
    TERMINAL_ORDER_STATUSES,
)
from .channel import (
    FUTU_SIMULATE_CN_CHANNEL_ID,
    STRATEGY_ACCOUNT_TYPE,
    ChannelAccountConfig,
    channel_profile,
    require_futu_simulate_cn_broker,
)
from .scoped_broker import ScopedBroker
from .order_reports import apply_order_report
from zoneinfo import ZoneInfo
from .lifecycle import AccountHealth, IntentControlState
from .trading_window import is_submission_window


FUTU_CN_MAX_VARIABLE_FEE_RATE = Decimal("0.005")
FUTU_CN_MAX_FIXED_FEE_PER_ORDER = Decimal("20")
FUTU_CN_FEE_ROUNDING_TOLERANCE = Decimal("1")
CASH_RECONCILIATION_FAILURES = {"UNATTRIBUTED", "OUT_OF_RANGE", "AMBIGUOUS"}


class CashReconciliationView(TypedDict):
    state: Literal["PENDING", "OK", "MISMATCH", "UNAVAILABLE"]
    reason: str | None
    difference: Decimal | None
    checked_at: str | None
    last_ok_at: str | None


@dataclass(frozen=True, slots=True)
class _CashComparison:
    snapshot: BrokerSnapshot
    status: str | None
    difference: Decimal
    checked_at: str


@dataclass(frozen=True, slots=True)
class FeeReconciliationPolicy:
    """Approved bound for attributing isolated cash residuals, not a fee tariff."""
    max_variable_rate: Decimal
    max_fixed_fee_per_order: Decimal
    rounding_tolerance: Decimal

    def __post_init__(self):
        for value in (self.max_variable_rate, self.max_fixed_fee_per_order, self.rounding_tolerance):
            if type(value) is not Decimal or not value.is_finite() or value < 0:
                raise ValueError("fee policy requires nonnegative finite Decimals")
        if self.max_variable_rate >= 1:
            raise ValueError("fee variable bound must be below one")


CN_FEE_POLICY = FeeReconciliationPolicy(FUTU_CN_MAX_VARIABLE_FEE_RATE,
    FUTU_CN_MAX_FIXED_FEE_PER_ORDER, FUTU_CN_FEE_ROUNDING_TOLERANCE)


class ChannelReconciliationError(RuntimeError):
    pass


class OrderSubmissionBatchError(RuntimeError):
    """One or more deterministic order submissions failed in this cycle."""


class _ExecutionConstrainedError(RuntimeError):
    """Confirmed channel capacity prevents this attempt before broker submission."""


class ChannelExecution(RetirementExecution):
    def __init__(
        self, store, broker, *, symbol: str | None = None, today=None, now=None, audit=None,
        config: ChannelAccountConfig | None = None, fee_policy=None,
    ) -> None:
        if config is not None and type(config) is not ChannelAccountConfig:
            raise TypeError("execution requires ChannelAccountConfig")
        self.config = config
        self.profile = config.profile if config else channel_profile(FUTU_SIMULATE_CN_CHANNEL_ID)
        self.channel_id = self.profile.channel_id
        self.zone = ZoneInfo(self.profile.timezone)
        if config is not None and (store.channel_account_id != config.channel_account_id
                                   or store.execution_channel_id != config.channel_id):
            raise PaperTradingSafetyError("execution store differs from channel account binding")
        self.store = store
        if config is not None:
            if isinstance(broker, ScopedBroker):
                if broker.config != config:
                    raise PaperTradingSafetyError("broker scope differs from execution account")
                self.broker = broker
            else:
                self.broker = ScopedBroker(broker, config)
        else:
            self.broker = broker
        if fee_policy is not None and type(fee_policy) is not FeeReconciliationPolicy:
            raise TypeError("fee reconciliation requires an explicit policy")
        self.fee_policy = fee_policy if fee_policy is not None else (CN_FEE_POLICY if self.profile.market == "CN" else None)
        self.symbol = symbol.upper() if symbol else None
        if now is None and today is not None:
            def test_clock():
                return datetime.combine(today(), time(10, 0), self.zone)

            now = test_clock
        self.now = now or (lambda: datetime.now(self.zone))
        self.audit = audit or AuditRecorder(store)
        self._snapshot = None
        self._orders = ()
        self._cash_comparison: _CashComparison | None = None
        self._draining = False

    def _require_broker(self):
        if self.config is None:
            require_futu_simulate_cn_broker(self.broker)
        elif (self.broker.channel_id != self.config.channel_id
                or self.broker.channel_account_id != self.config.channel_account_id):
            raise PaperTradingSafetyError("broker differs from configured execution scope")

    def _execution_interval(self, intent):
        decision = self.store.account_decision(intent['account_id'], intent['decision_id'])['payload']
        value = decision.get('equity_execution_interval')
        if value is None:
            return None
        start, end = (datetime.fromisoformat(value[key]) for key in ('start', 'end'))
        if start.utcoffset() is None or end.utcoffset() is None or start >= end:
            raise PaperTradingSafetyError('decision execution interval must be explicit and aware')
        from .order_windows import planned_bounds
        bounds = planned_bounds(intent['payload'], intent['valid_session'], zone=self.zone)
        if bounds is not None:
            start, end = max(start, bounds[0]), min(end, bounds[1])
            if start >= end:
                raise PaperTradingSafetyError('plan leg does not overlap its execution interval')
        return start, end

    def _submission_window(self, intent, moment):
        interval = self._execution_interval(intent)
        if interval is not None and not interval[0] <= moment < interval[1]:
            return False
        if self.profile.market == 'CN':
            return is_submission_window(moment)
        if interval is None:
            raise PaperTradingSafetyError('US submission requires a prepared trading interval')
        local = moment.astimezone(self.zone)
        clock = local.time().replace(tzinfo=None)
        if self.config.session == 'ETH':
            return local.weekday() < 5 and time(4) <= clock < time(20)
        return local.weekday() < 5 and time(9, 30) <= clock < time(16)

    def _require_inventory(self, intent):
        if self.config is None:
            return
        if intent.side == 'SELL':
            if intent.quantity > self._sellable_remaining.get(intent.symbol, 0):
                raise _ExecutionConstrainedError('order exceeds confirmed channel sellable holdings')
        else:
            stored = self.store.account_intent(intent.intent_id)
            cost = Decimal(str(intent.limit_price)) * intent.quantity * (1 + Decimal(str(stored['payload']['fee_rate'])))
            if cost > self._cash_remaining:
                raise _ExecutionConstrainedError('order exceeds channel cash-only buying capacity')

    def _consume_inventory(self, intent):
        if self.config is None:
            return
        if intent.side == 'SELL':
            self._sellable_remaining[intent.symbol] -= intent.quantity
        else:
            stored = self.store.account_intent(intent.intent_id)
            self._cash_remaining -= Decimal(str(intent.limit_price)) * intent.quantity * (1 + Decimal(str(stored['payload']['fee_rate'])))

    def _apply_report(self, order):
        payload = asdict(order)
        if order.cumulative_notional is not None and order.cumulative_filled_quantity:
            payload['average_fill_price'] = str(order.cumulative_notional / order.cumulative_filled_quantity)
        occurred_at = (order.updated_at if self.config is not None else '') or self.store.get_setting('clock_override') or self.now().isoformat()
        intent = self._owned_intent(order.remark)
        settlement_at = None
        if intent is not None and self.store.is_retirement_decision(intent['account_id'], intent['decision_id']):
            decision = self.store.account_decision(intent['account_id'], intent['decision_id'])['payload']
            settlement_at = decision.get('settlement_at')
        return apply_order_report(self.store, payload, occurred_at=occurred_at, settlement_at=settlement_at)

    def _bind_report(self, intent, order, event):
        with self.store.atomic_decision_update():
            value = asdict(order)
            if order.status in TERMINAL_ORDER_STATUSES:
                value['status'] = 'SUBMITTING'
            self.store.bind_channel_order(intent['intent_id'], order.channel_order_id, value, event)
            self._apply_report(order)

    def begin_shutdown(self) -> None:
        self._draining = True

    def refresh_account(self):
        self._require_broker()
        method = getattr(self.broker, "account_snapshot", None)
        snapshot = method() if method is not None else self.broker.snapshot()
        if snapshot.account.environment != "SIMULATE":
            raise PaperTradingSafetyError("broker environment must be SIMULATE")
        if snapshot.account.market != self.profile.market:
            raise PaperTradingSafetyError("broker market differs from execution account")
        if self.config is not None and (snapshot.account.currency != self.profile.currency
                or snapshot.account.channel_account_id != self.config.channel_account_id):
            raise PaperTradingSafetyError("broker currency or identity differs from execution account")
        pool = self.store.capital_pool_balance()
        if pool.registered_capital <= 0 or pool.unallocated_cash < Decimal("-0.01"):
            raise ChannelReconciliationError("虚拟账户分配资金超过PTE登记的Futu资金池")
        # A fresh observation needs a fresh cash check even if its values repeat.
        self._snapshot = replace(snapshot)
        self.store.mark_reconciled()
        return self.status()

    def _owned_intent(self, remark: str):
        return self.store.account_intent(remark) if remark.startswith("PTE-") else None

    def _block_reconciliation(
        self, reason: str, message: str, *, intent=None, order_id: str | None = None,
        details: dict | None = None,
    ) -> None:
        self.store.set_setting("channel_reconciliation_status", "BLOCKED")
        account_id = None if intent is None else intent["account_id"]
        if account_id:
            self.store.set_virtual_health(account_id, AccountHealth.BLOCKED, message)
        self.audit.record(
            "CHANNEL_RECONCILIATION_FAILED", source="futu_execution",
            outcome="FAILURE", channel=self.channel_id, account_id=account_id,
            decision_id=None if intent is None else intent["decision_id"],
            order_id=order_id,
            details={"reason": reason, **(details or {})},
        )
        raise ChannelReconciliationError(message)

    def _order_snapshot(self):
        by_id = {row.channel_order_id: row for row in self.broker.order_snapshot()}
        unresolved = self.store.unresolved_account_intents()
        active_orders = [
            row for row in self.store.account_orders()
            if row.get("status") not in TERMINAL_ORDER_STATUSES
        ]
        history = getattr(self.broker, "historical_order_snapshot", None)
        if history is not None and (unresolved or active_orders):
            dates = [str(row["valid_session"]) for row in unresolved]
            for row in active_orders:
                intent = self.store.account_intent(str(row["intent_id"]))
                if intent is not None:
                    dates.append(str(intent["valid_session"]))
            start = min(dates) if dates else (
                self.now().astimezone(self.zone).date() - timedelta(days=30)
            ).isoformat()
            end = self.now().astimezone(self.zone).date().isoformat()
            for row in history(start, end):
                by_id.setdefault(row.channel_order_id, row)
        return tuple(by_id.values())

    def _recover_transient_account_health(self, account_id: str) -> None:
        account = self.store.virtual_account(account_id)
        transient_prefixes = (
            "Futu下单结果不确定",
            "Futu已返回订单，但本地绑定失败",
            "Futu已返回订单，但订单回报与意图不一致",
            "Futu订单状态未知",
            "存在未完成订单",
            "计划订单到期但撤单结果不确定",
        )
        if (
            account["health"] == AccountHealth.BLOCKED
            and str(account.get("last_error") or "").startswith(transient_prefixes)
            and not any(
                row["status"] not in TERMINAL_INTENT_STATUSES
                for row in self.store.account_intents(account_id)
            )
            and not self.store.attention_account_intents(account_id)
        ):
            self.store.set_virtual_health(account_id, AccountHealth.OK)
            self.audit.record(
                "ACCOUNT_RECONCILIATION_RECOVERED", source="futu_execution",
                account_id=account_id, strategy_id=account.get("strategy_id"),
                strategy_version=account.get("strategy_version"),
                release_hash=account.get("release_hash"), channel=self.channel_id,
                details={"reason": "transient_order_state_resolved"},
            )

    def _planned_clock(self, intent, field: str) -> time | None:
        value = intent["payload"].get(field)
        if value is None:
            return None
        if "-" in str(value)[:10]:
            return datetime.fromisoformat(str(value)).astimezone(self.zone).time().replace(tzinfo=None)
        return time.fromisoformat(str(value))

    def _expire_planned_intent(self, intent, message: str) -> None:
        self.store.release_account_intent(
            intent["intent_id"], "EXPIRED", attention_reason=message,
            termination_reason=IntentTerminationReason.EXECUTION_EXPIRED,
        )
        self.audit.record(
            "EXECUTION_PLAN_BLOCKED", source="futu_execution", outcome="SKIPPED", severity="WARNING",
            account_id=intent["account_id"], channel=self.channel_id,
            decision_id=intent["decision_id"], correlation_id=intent["decision_id"],
            details={
                "intent_id": intent["intent_id"],
                "role": intent["payload"].get("role"),
                "reason": message,
            },
        )

    def _expire_unsubmitted_intents(self, moment: datetime) -> None:
        """Terminate stale local intents before broker or account health gates run."""
        local = moment.astimezone(self.zone)
        session = local.date().isoformat()
        clock = local.time().replace(tzinfo=None)
        for intent in self.store.pending_account_intents():
            interval = self._execution_interval(intent)
            if interval is not None and moment >= interval[1]:
                self._expire_planned_intent(intent, "订单错过声明的执行区间")
                continue
            if intent["valid_session"] < session:
                message = "订单未在有效交易日内提交，已形成前瞻执行缺口"
                self.store.release_account_intent(
                    intent["intent_id"], "EXPIRED", attention_reason=message,
                    termination_reason=IntentTerminationReason.EXECUTION_EXPIRED,
                )
                self.audit.record(
                    "DECISION_EXPIRED", source="futu_execution", outcome="SKIPPED",
                    account_id=intent["account_id"], channel=self.channel_id,
                    decision_id=intent["decision_id"], correlation_id=intent["decision_id"],
                    details={
                        "intent_id": intent["intent_id"],
                        "valid_session": intent["valid_session"],
                    },
                )
                continue
            if intent["valid_session"] > session:
                continue
            deadline = self._planned_clock(intent, "submit_before")
            if deadline is not None and clock > deadline:
                self._expire_planned_intent(intent, "计划订单错过提交截止时间")

    def _activate_dependency_intents(self, moment: datetime) -> None:
        local = moment.astimezone(self.zone)
        session = local.date().isoformat()
        clock = local.time().replace(tzinfo=None)
        for intent in self.store.waiting_dependency_intents():
            dependency_id = intent["payload"].get("dependency_intent_id")
            dependency = self.store.account_intent(str(dependency_id))
            if dependency is None:
                self._block_reconciliation(
                    "plan_dependency_missing",
                    f"执行计划依赖意图不存在: {dependency_id}", intent=intent,
                )
            if (dependency["status"] in TERMINAL_INTENT_STATUSES
                    and dependency["status"] != intent["payload"].get("dependency_required_status")
                    and dependency["payload"].get("termination_reason") in set(IntentTerminationReason)):
                self.store.release_account_intent(
                    intent["intent_id"], "SKIPPED_DEPENDENCY",
                    audit_event=self.audit.build(
                        "EXECUTION_PLAN_LEG_SKIPPED", source="futu_execution", outcome="SKIPPED",
                        account_id=intent["account_id"], channel=self.channel_id,
                        decision_id=intent["decision_id"], correlation_id=intent["decision_id"],
                        details={"intent_id": intent["intent_id"], "dependency_intent_id": dependency_id,
                                 "reason": IntentTerminationReason.DEPENDENCY_NOT_TRIGGERED},
                    ),
                )
                continue
            # An accepted/uncertain entry must be reconciled before its dependent
            # leg can be classified, including when the report arrives next day.
            if (dependency["status"] not in TERMINAL_INTENT_STATUSES
                    and dependency["status"] not in {"PENDING_SUBMIT", "WAITING_DEPENDENCY"}):
                continue
            if intent["valid_session"] < session:
                self._expire_planned_intent(intent, "依赖订单未在计划交易日完成")
                continue
            if intent["valid_session"] > session:
                continue
            deadline = self._planned_clock(intent, "submit_before")
            if deadline is not None and clock > deadline:
                self._expire_planned_intent(intent, "依赖订单未在计划退出截止前完成")
                continue
            required = intent["payload"].get("dependency_required_status")
            if dependency["status"] == required:
                if self.store.activate_dependency_intent(intent["intent_id"]):
                    self.audit.record(
                        "EXECUTION_PLAN_LEG_READY", source="futu_execution",
                        account_id=intent["account_id"], channel=self.channel_id,
                        decision_id=intent["decision_id"],
                        correlation_id=intent["decision_id"],
                        details={
                            "intent_id": intent["intent_id"],
                            "dependency_intent_id": dependency_id,
                            "role": intent["payload"].get("role"),
                        },
                    )
            elif dependency["status"] in TERMINAL_INTENT_STATUSES:
                self._expire_planned_intent(
                    intent,
                    f"依赖订单未完整成交（{dependency['status']}），计划退出不得执行",
                )

    def _cancel_expired_planned_orders(self, moment: datetime) -> None:
        local = moment.astimezone(self.zone)
        for intent in self.store.cancellable_account_intents():
            interval = self._execution_interval(intent)
            deadline = self._planned_clock(intent, "submit_before")
            if (deadline is None and intent["side"] == "BUY"
                    and intent["payload"].get("order_type", "LIMIT") == "LIMIT"
                    and intent["payload"].get("time_in_force", "DAY") == "DAY"):
                deadline = time(15, 0) if self.profile.market == 'CN' else None
            if deadline is None and interval is None:
                continue
            deadline_at = interval[1] if interval is not None else datetime.fromisoformat(
                f"{intent['valid_session']}T{deadline.isoformat()}"
            ).replace(tzinfo=self.zone)
            if local < deadline_at or (interval is None and local == deadline_at):
                continue
            # Do not reinterpret an operator's cancellation as a scheduled expiry.
            requests = self.store.query_audit_events(
                event_type="CANCEL_REQUESTED", order_id=intent["channel_order_id"], limit=1,
            )
            if requests and requests[0]["actor_type"] == "OPERATOR":
                continue
            # Persist provenance before the network call. This is not confirmation
            # of cancellation: release still requires a terminal broker report.
            self.audit.record(
                "CANCEL_REQUESTED", source="futu_execution", outcome="UNKNOWN",
                account_id=intent["account_id"], channel=self.channel_id,
                **self.store.decision_audit_identity(intent["account_id"], intent["decision_id"]),
                decision_id=intent["decision_id"],
                order_id=intent["channel_order_id"], correlation_id=intent["decision_id"],
                details={"reason": "planned_deadline", "deadline": deadline_at.isoformat()},
            )
            try:
                self.broker.cancel_order(intent["channel_order_id"])
            except Exception as exc:
                if self.store.virtual_account(intent["account_id"])["health"] == AccountHealth.OK:
                    self.store.set_virtual_health(
                        intent["account_id"], AccountHealth.BLOCKED,
                        "计划订单到期但撤单结果不确定，等待渠道对账",
                    )
                self.audit.record(
                    "CANCEL_FAILED", source="futu_execution", outcome="FAILURE",
                    account_id=intent["account_id"], channel=self.channel_id,
                    decision_id=intent["decision_id"],
                    order_id=intent["channel_order_id"],
                    correlation_id=intent["decision_id"],
                    details={"reason": "planned_deadline", "error": str(exc)},
                )
                raise
            self.store.update_account_intent_status(intent["intent_id"], IntentControlState.CANCELLING_ALL)

    def _channel_book_cash(self, accounts):
        return self.store.capital_pool_balance().unallocated_cash + sum(
            (Decimal(row["cash"]) for row in accounts), Decimal("0")
        )

    def _save_cash_checkpoint(self, fill_rowid, broker_cash, observed_at):
        self.store.set_setting("futu_cash_reconciliation_checkpoint", json.dumps({
            "schema": "futu_cash_reconciliation.v1",
            "fill_rowid": fill_rowid,
            "broker_cash": str(broker_cash),
            "reconciled_at": observed_at.isoformat(),
        }))
        self.store.set_setting("futu_cash_reconciliation_status", "OK")

    def _in_cash_window(self, order, checkpoint_at):
        timestamp = order.updated_at or order.created_at
        if checkpoint_at is None or not timestamp:
            return True
        point = datetime.fromisoformat(timestamp)
        if point.utcoffset() is None:
            point = point.replace(tzinfo=self.zone)
        # Broker reports can have whole-second precision.
        return point >= checkpoint_at.replace(microsecond=0)

    def _cash_adjustment_orders_match(self, checkpoint_at, observed_at, fills):
        history = getattr(self.broker, "historical_order_snapshot", None)
        if history is None or checkpoint_at > observed_at:
            return False
        start = checkpoint_at.astimezone(self.zone).date().isoformat()
        end = observed_at.astimezone(self.zone).date().isoformat()
        required = {str(fill["order_id"]) for fill in fills}
        confirmed = set()
        for order in (*self._orders, *history(start, end)):
            if order.status not in TERMINAL_ORDER_STATUSES:
                return False
            if not order.cumulative_filled_quantity and order.status != "FILL_CANCELLED":
                continue
            if order.channel_order_id not in required and not self._in_cash_window(order, checkpoint_at):
                continue
            try:
                recorded = self.store.account_order(order.channel_order_id)
                intent = self.store.account_intent(recorded["intent_id"])
                self._validate_order(intent, order)
            except (KeyError, ValueError):
                return False
            quantity = order.cumulative_filled_quantity
            notional = order.cumulative_notional
            if notional is None:
                notional = Decimal(str(order.average_fill_price)) * quantity
            recorded_notional = Decimal(str(recorded["average_fill_price"])) * quantity
            if (recorded["status"] != order.status or recorded["cumulative_filled_quantity"] != quantity
                    or abs(recorded_notional - notional) > Decimal("0.0001")):
                return False
            confirmed.add(order.channel_order_id)
        return required <= confirmed

    def _reconcile_cash_adjustment(self, *, snapshot, accounts, fills, latest_rowid, raw_checkpoint,
                                   checkpoint, broker_cash, difference, observed_at):
        value = checkpoint.get("reconciled_at")
        if (not value or Decimal(str(snapshot.account.frozen_cash)) != 0
                or any(Decimal(row["receivable"]) != 0 for row in accounts)
                or not self._cash_adjustment_orders_match(datetime.fromisoformat(value), observed_at, fills)):
            self.store.set_setting("futu_cash_reconciliation_status", "UNATTRIBUTED")
            return
        with self.store.atomic_decision_update():
            current = [row for row in self.store.virtual_accounts() if row.get("run_state") != "RETIRED"]
            book_cash = self._channel_book_cash(current)
            book_positions = Counter()
            for row in current:
                if row["quantity"]:
                    book_positions[row["symbol"].upper()] += row["quantity"]
            broker_positions = Counter()
            for position in snapshot.positions:
                if position.quantity:
                    broker_positions[position.symbol.upper()] += position.quantity
            if (self._snapshot is not snapshot
                    or self.store.get_setting("futu_cash_reconciliation_checkpoint") != raw_checkpoint
                    or self.store.unresolved_account_intents()
                    or any(Decimal(row["frozen_cash"]) or Decimal(row["receivable"]) for row in current)
                    or self.store.account_fills_after_rowid(latest_rowid)
                    or self.store.account_invariant_violations()
                    or book_positions != broker_positions
                    or (broker_cash - book_cash).quantize(Decimal("0.0001")) != difference):
                self.store.set_setting("futu_cash_reconciliation_status", "UNATTRIBUTED")
                return
            account = self.store.channel_reconciliation_account(self.channel_id)
            if account is None:
                self.store.set_setting("futu_cash_reconciliation_status", "AMBIGUOUS")
                return
            reference = f"futu-cash:{value}:{checkpoint['fill_rowid']}:{latest_rowid}:{broker_cash}"
            event = self.audit.build(
                "CHANNEL_CASH_ADJUSTMENT_RECONCILED", source="futu_execution",
                account_id=account["account_id"], channel=self.channel_id, correlation_id=reference,
                details={"adjustment": str(difference), "currency": self.profile.currency,
                         "origin": "UNCLASSIFIED", "broker_cash": str(broker_cash),
                         "book_cash_before": str(book_cash),
                         "checkpoint_at": value, "fill_rowid": latest_rowid},
            )
            result = self.store.apply_channel_cash_adjustment(
                adjustment=difference, reference=reference, occurred_at=observed_at.isoformat(), event=event,
            )
            if not result["applied"]:
                raise ChannelReconciliationError("channel cash adjustment already exists for the open checkpoint")
            self._save_cash_checkpoint(latest_rowid, broker_cash, observed_at)

    def _cash_wait_reason(self, accounts, active_order: bool) -> str | None:
        if active_order or self.store.unresolved_account_intents():
            return "ORDERS_IN_FLIGHT"
        if any(Decimal(row["frozen_cash"]) != 0 for row in accounts if row.get("run_state") != "RETIRED"):
            return "CASH_RESERVED"
        return None

    def _reconcile_cash(self) -> None:
        """Reconcile channel cash after the order and position checks."""
        snapshot = self._snapshot
        if snapshot is None:
            return
        accounts = [row for row in self.store.virtual_accounts() if row.get("run_state") != "RETIRED"]
        if self._cash_wait_reason(accounts, any(order.status in ACTIVE_ORDER_STATUSES for order in self._orders)):
            return
        logical_cash = self._channel_book_cash(accounts)
        broker_cash = Decimal(str(snapshot.account.cash)).quantize(Decimal("0.0001"))
        difference = (broker_cash - logical_cash).quantize(Decimal("0.0001"))
        observed_at = self.now().astimezone(timezone.utc)
        self._settle_cash_difference(snapshot, accounts, broker_cash, difference, observed_at)
        status = self.store.get_setting("futu_cash_reconciliation_status")
        # A successful adjustment posts the entire difference to the channel ledger.
        if status == "OK" and abs(difference) > Decimal("0.01"):
            difference = Decimal("0.0000")
        self._cash_comparison = _CashComparison(snapshot, status, difference, observed_at.isoformat())

    def _settle_cash_difference(self, snapshot, accounts, broker_cash, difference, observed_at):
        raw_checkpoint = self.store.get_setting("futu_cash_reconciliation_checkpoint")
        checkpoint = json.loads(raw_checkpoint) if raw_checkpoint else {}
        fill_rowid = int(checkpoint.get("fill_rowid", 0))
        fills = self.store.account_fills_after_rowid(fill_rowid)
        latest_rowid = fills[-1]["fill_rowid"] if fills else fill_rowid
        if abs(difference) <= Decimal("0.01"):
            self._save_cash_checkpoint(latest_rowid, broker_cash, observed_at)
            return
        if difference > 0:
            self._reconcile_cash_adjustment(
                snapshot=snapshot, accounts=accounts, fills=fills, latest_rowid=latest_rowid,
                raw_checkpoint=raw_checkpoint, checkpoint=checkpoint, broker_cash=broker_cash,
                difference=difference, observed_at=observed_at,
            )
            return
        if not fills:
            self.store.set_setting("futu_cash_reconciliation_status", "UNATTRIBUTED")
            return
        if self.fee_policy is None:
            self.store.set_setting("futu_cash_reconciliation_status", "UNATTRIBUTED")
            return
        # Corporate actions and other explicit ledger events are not fee evidence.
        if self.profile.market == 'US':
            checkpoint_time = checkpoint.get('reconciled_at')
            for account in accounts:
                with self.store._lock:
                    events = self.store._connection.execute(
                        "SELECT payload FROM equity_account_events WHERE account_id=?", (account['account_id'],)
                    ).fetchall()
                if events and checkpoint_time is None:
                    self.store.set_setting("futu_cash_reconciliation_status", "UNATTRIBUTED")
                    return
                for event in events:
                    value = json.loads(event[0])
                    point = value.get('occurred_at') or value.get('pay_at') or value.get('definition', {}).get('effective_at')
                    if point is None or datetime.fromisoformat(point) >= datetime.fromisoformat(checkpoint_time):
                        self.store.set_setting("futu_cash_reconciliation_status", "UNATTRIBUTED")
                        return
        turnover = sum(
            (Decimal(str(fill["price"])) * int(fill["quantity"]) for fill in fills),
            Decimal("0"),
        )
        broker_order_count = len({str(fill["order_id"]) for fill in fills})
        modeled_fee = sum((Decimal(fill["fee"]) for fill in fills), Decimal("0"))
        previous_broker_cash = (Decimal(str(checkpoint["broker_cash"])) if "broker_cash" in checkpoint
                                else self.store.capital_pool_balance().registered_capital)
        gross_cash_change = sum(
            (
                Decimal(str(fill["price"])) * int(fill["quantity"])
                * (Decimal("-1") if str(fill["side"]).upper() == "BUY" else Decimal("1"))
                for fill in fills
            ),
            Decimal("0"),
        )
        actual_fee = (gross_cash_change - (broker_cash - previous_broker_cash)).quantize(
            Decimal("0.0001")
        )
        # This is a safety envelope, not a broker fee calculator.  Futu CN fees
        # include per-order fixed/minimum charges, so a turnover-only bound rejects
        # legitimate small orders.  Keep the variable allowance deliberately broad
        # while bounding the fixed allowance by the number of broker orders.
        maximum_fee = (
            turnover * self.fee_policy.max_variable_rate
            + self.fee_policy.max_fixed_fee_per_order * broker_order_count
            + self.fee_policy.rounding_tolerance
        ).quantize(Decimal("0.0001"))
        if actual_fee < Decimal("-0.01") or actual_fee > maximum_fee:
            self.store.set_setting("futu_cash_reconciliation_status", "OUT_OF_RANGE")
            return
        reference = f"futu:{fill_rowid + 1}-{latest_rowid}:{broker_cash}"
        account_ids = {str(fill["account_id"]) for fill in fills}
        # Strategy accounts retain their modeled fee.  Every verified broker
        # variance belongs to the dedicated channel account, including a
        # one-account batch, so comparison metrics never depend on batching.
        reconciliation = self.store.channel_reconciliation_account(self.channel_id)
        if reconciliation is None:
            self.store.set_setting("futu_cash_reconciliation_status", "AMBIGUOUS")
            return
        event = self.audit.build(
            "CHANNEL_FEE_VARIANCE_RECONCILED", source="futu_execution",
            account_id=reconciliation["account_id"], channel=self.channel_id,
            correlation_id=reference,
            details={
                "adjustment": str(difference), "modeled_fee": str(modeled_fee),
                "actual_fee": str(actual_fee), "maximum_fee": str(maximum_fee),
                "fill_count": len(fills), "broker_order_count": broker_order_count,
                "fill_rowid_from": fill_rowid + 1, "fill_rowid_to": latest_rowid,
                "strategy_account_ids": sorted(account_ids),
                "treatment": "CHANNEL_RECONCILIATION_ACCOUNT",
                "fee_source": "INFERRED_CASH", "currency": self.profile.currency,
            },
        )
        try:
            self.store.apply_channel_fee_variance(
                adjustment=difference, reference=reference,
                occurred_at=datetime.now(timezone.utc).isoformat(), event=event,
            )
        except ValueError:
            self.store.set_setting("futu_cash_reconciliation_status", "OUT_OF_RANGE")
            return
        self._save_cash_checkpoint(latest_rowid, broker_cash, observed_at)

    def _require_cash_reconciliation(self) -> None:
        status = self.store.get_setting("futu_cash_reconciliation_status")
        if status in CASH_RECONCILIATION_FAILURES:
            message = f"Futu现金对账未闭合: {status}"
            self._block_reconciliation(
                "cash_reconciliation_failed",
                message,
                details={"cash_reconciliation_status": status},
            )

    @staticmethod
    def _validate_order(intent, order) -> None:
        intent_order_type = str(intent["payload"].get("order_type", "LIMIT")).upper()
        if order.status not in KNOWN_ORDER_STATUSES:
            raise ValueError(f"unknown Futu order status: {order.status}")
        if order.remark != intent["intent_id"]:
            raise ValueError("order remark differs from intent")
        if order.symbol.upper() != intent["symbol"].upper():
            raise ValueError("order symbol differs from intent")
        if order.side.upper() != intent["side"].upper():
            raise ValueError("order side differs from intent")
        if order.quantity != int(intent["quantity"]):
            raise ValueError("order quantity differs from intent")
        if order.order_type != intent_order_type:
            raise ValueError("order type differs from intent")
        if intent_order_type == "LIMIT" and not math.isclose(
            order.limit_price, float(intent["limit_price"]), abs_tol=1e-9,
        ):
            raise ValueError("order limit price differs from intent")
        if order.cumulative_filled_quantity < 0:
            raise ValueError("order cumulative fill cannot be negative")
        if order.cumulative_filled_quantity > int(intent["quantity"]):
            raise ValueError("order cumulative fill exceeds intent quantity")
        if order.cumulative_filled_quantity and (
            not math.isfinite(order.average_fill_price) or order.average_fill_price <= 0
        ):
            raise ValueError("filled order average price must be positive and finite")
        if (
            order.cumulative_filled_quantity
            and intent_order_type == "LIMIT"
            and order.side.upper() == "BUY"
            and order.average_fill_price > order.limit_price + 1e-9
        ):
            raise ValueError("buy average fill price exceeds limit")
        if (
            order.cumulative_filled_quantity
            and intent_order_type == "LIMIT"
            and order.side.upper() == "SELL"
            and order.average_fill_price < order.limit_price - 1e-9
        ):
            raise ValueError("sell average fill price is below limit")

    def refresh_orders(self):
        self._settle_retiring_accounts()
        self._refresh_orders(expire_orders=True)
        self._advance_retirements()
        return self.status()

    def _refresh_orders(self, *, expire_orders: bool):
        self._require_broker()
        moment = self.now()
        if moment.tzinfo is None:
            raise ValueError("reconciliation clock must be timezone-aware")
        if expire_orders:
            self.store.expire_unsubmitted_decisions(moment)
            self._expire_unsubmitted_intents(moment)
        previous_reconciliation = self.store.get_setting("channel_reconciliation_status")
        raw_checkpoint = self.store.get_setting("futu_cash_reconciliation_checkpoint")
        checkpoint_at = json.loads(raw_checkpoint).get("reconciled_at") if raw_checkpoint else None
        checkpoint_at = datetime.fromisoformat(checkpoint_at) if checkpoint_at else None
        orders = self._order_snapshot()
        seen_intents: set[str] = set()
        touched_accounts: set[str] = set()
        for order in orders:
            intent = self._owned_intent(order.remark)
            if intent is None:
                if (order.status not in TERMINAL_ORDER_STATUSES
                        or ((order.cumulative_filled_quantity or order.status == "FILL_CANCELLED")
                            and self._in_cash_window(order, checkpoint_at))):
                    self._block_reconciliation(
                        "unowned_order", f"Futu订单无法归属虚拟账户: {order.channel_order_id}",
                        order_id=order.channel_order_id, details={"remark": order.remark},
                    )
                continue
            try:
                self._validate_order(intent, order)
            except ValueError as exc:
                self._block_reconciliation(
                    "order_mismatch", f"Futu订单与本地意图不一致: {order.channel_order_id}",
                    intent=intent, order_id=order.channel_order_id,
                    details={"error": str(exc)},
                )
            seen_intents.add(intent["intent_id"])
            touched_accounts.add(intent["account_id"])
            previous_status = None
            try:
                previous_status = self.store.account_order(order.channel_order_id).get("status")
            except KeyError:
                recovered = self.audit.build(
                    "ORDER_INTENT_RECOVERED", source="futu_execution",
                    account_id=intent["account_id"], channel=self.channel_id,
                    **self.store.decision_audit_identity(intent["account_id"], intent["decision_id"]),
                    decision_id=intent["decision_id"], order_id=order.channel_order_id,
                    correlation_id=intent["decision_id"],
                    details={"intent_id": intent["intent_id"], "status": order.status},
                )
                self._bind_report(intent, order, recovered)
            if previous_status is not None:
                self._apply_report(order)
            if order.status == "TIMEOUT":
                self.store.set_virtual_health(
                    intent["account_id"], AccountHealth.BLOCKED,
                    "Futu订单状态未知（TIMEOUT），等待后续订单对账确认",
                )
            if order.status in {"CANCELLED_PART", "CANCELLED_ALL"} and (
                previous_status not in TERMINAL_ORDER_STATUSES
            ):
                self.audit.record(
                    "CANCEL_SUCCEEDED", source="futu_execution",
                    account_id=intent["account_id"], channel=self.channel_id,
                    **self.store.decision_audit_identity(intent["account_id"], intent["decision_id"]),
                    decision_id=intent["decision_id"], order_id=order.channel_order_id,
                    correlation_id=intent["decision_id"],
                    details={"status": order.status},
                )
            if (
                order.status in TERMINAL_ORDER_STATUSES
                and order.status != "FILLED_ALL"
                and previous_status not in TERMINAL_ORDER_STATUSES
            ):
                terminated = self.store.account_intent(intent["intent_id"])
                if terminated["attention_required"]:
                    self.store.set_virtual_health(
                        intent["account_id"], AccountHealth.BLOCKED,
                        f"Futu订单未完整执行（{order.status}），需要人工确认该次前瞻执行缺口",
                    )
                self.audit.record(
                    "ORDER_TERMINATED", source="futu_execution",
                    account_id=intent["account_id"], channel=self.channel_id,
                    **self.store.decision_audit_identity(intent["account_id"], intent["decision_id"]),
                    decision_id=intent["decision_id"], order_id=order.channel_order_id,
                    correlation_id=intent["decision_id"],
                    details={
                        "status": order.status,
                        "cumulative_quantity": order.cumulative_filled_quantity,
                        "termination_reason": terminated["payload"].get("termination_reason"),
                    },
                )
        if expire_orders:
            self._activate_dependency_intents(self.now())
            self._cancel_expired_planned_orders(self.now())
        missing = [
            row for row in self.store.account_intents()
            if row["status"] not in TERMINAL_INTENT_STATUSES
            and row["status"] not in {"PENDING_SUBMIT", "WAITING_DEPENDENCY"}
            and row["intent_id"] not in seen_intents
        ]
        if missing:
            intent = missing[0]
            self._block_reconciliation(
                "broker_order_missing",
                f"本地活动订单在Futu当前及历史订单中不存在: {intent['intent_id']}",
                intent=intent, order_id=intent.get("channel_order_id"),
                details={"intent_status": intent["status"]},
            )
        self._orders = orders
        # Positions and cash can change with the order fills processed above.
        self.refresh_account()
        if self._snapshot is not None:
            accounts = [
                account for account in self.store.strategy_virtual_accounts()
                if account.get("run_state") != "RETIRED"
            ]
            owned_symbols = {str(account["symbol"]).upper() for account in accounts}
            foreign_positions = [
                position for position in self._snapshot.positions
                if position.symbol not in owned_symbols and position.quantity != 0
            ]
            if foreign_positions:
                self.store.set_setting("channel_reconciliation_status", "BLOCKED")
                self.audit.record(
                    "CHANNEL_RECONCILIATION_FAILED", source="futu_execution",
                    outcome="FAILURE", channel=self.channel_id,
                    details={
                        "reason": "unowned_position",
                        "positions": [asdict(position) for position in foreign_positions],
                    },
                )
                raise ChannelReconciliationError("Futu账户存在PTE无法归属的持仓")
            for symbol in sorted(owned_symbols):
                broker_quantity = sum(
                    position.quantity for position in self._snapshot.positions
                    if position.symbol == symbol
                )
                logical_quantity = sum(
                    int(account["quantity"]) for account in accounts
                    if account["symbol"] == symbol
                )
                if broker_quantity != logical_quantity:
                    if checkpoint_at is None or not self._cash_adjustment_orders_match(checkpoint_at, moment, ()):
                        self._block_reconciliation('position_order_history_unconfirmed',
                            f'Futu持仓差异需要先确认完整订单记录({symbol})')
                    try:
                        with self.store.atomic_decision_update():
                            changed = self.store.reconcile_equity_positions(symbol,
                                quantity=broker_quantity, at=moment)
                            for change in changed:
                                self.audit.record('CHANNEL_POSITION_RECONCILED', source='futu_execution',
                                    channel=self.channel_id, symbol=symbol, account_id=change['account_id'],
                                    details=change)
                    except ValueError as exc:
                        self._block_reconciliation('position_ownership_unconfirmed',
                            f'Futu持仓差异尚不能归属({symbol}): {exc}',
                            details={'broker_quantity': broker_quantity, 'logical_quantity': logical_quantity})
                    for change in changed:
                        touched_accounts.add(change['account_id'])
        self._reconcile_cash()
        self._require_cash_reconciliation()
        violations = self.store.account_invariant_violations()
        if violations:
            first = violations[0]
            account_id = str(first["account_id"])
            self.store.set_virtual_health(
                account_id, AccountHealth.BLOCKED, f"虚拟账户账本与余额不一致: {account_id}",
            )
            intent = next(
                (row for row in self.store.account_intents(account_id)
                 if row["status"] not in TERMINAL_INTENT_STATUSES),
                None,
            )
            self._block_reconciliation(
                "account_ledger_mismatch",
                f"虚拟账户账本与余额不一致: {account_id}",
                intent=intent, details={"violations": violations},
            )
        self.store.set_setting("channel_reconciliation_status", "OK")
        if previous_reconciliation == "BLOCKED":
            self.audit.record(
                "CHANNEL_RECONCILIATION_RECOVERED", source="futu_execution",
                channel=self.channel_id, details={"reason": "orders_and_positions_reconciled"},
            )
        for account_id in sorted(touched_accounts):
            self._recover_transient_account_health(account_id)
        return self.status()

    def submit_pending(self, *, reconcile: bool = True, retirement_account_id: str | None = None):
        self._require_broker()
        if self._draining:
            return self.status()
        moment = self.now()
        if moment.tzinfo is None:
            raise ValueError("submission clock must be timezone-aware")
        if retirement_account_id is None:
            self.store.expire_unsubmitted_decisions(moment)
            self._expire_unsubmitted_intents(moment)
        if reconcile:
            self.refresh_orders()
        elif self._snapshot is None:
            self.refresh_account()
        if self.store.is_paused():
            return self.status()
        if self.store.get_setting("channel_reconciliation_status") == "BLOCKED":
            raise ChannelReconciliationError("Futu渠道对账已阻塞，禁止提交订单")
        self._require_cash_reconciliation()
        if self.config is not None:
            self._cash_remaining = max(Decimal('0'), Decimal(str(self._snapshot.account.cash)) - Decimal(str(self._snapshot.account.frozen_cash)))
            self._sellable_remaining = {}
            for position in self._snapshot.positions:
                if position.sellable_quantity is None:
                    raise PaperTradingSafetyError('configured broker requires explicit sellable holdings')
                self._sellable_remaining[position.symbol] = position.sellable_quantity
        session = moment.astimezone(self.zone).date().isoformat()
        if retirement_account_id is None:
            self._activate_dependency_intents(moment)
        deterministic_failures: list[tuple[str, Exception]] = []
        for row in self.store.pending_account_intents():
            account = self.store.virtual_account(row["account_id"])
            retirement = self.store.retirement_execution_allowed(row['account_id'], row['decision_id'])
            if retirement_account_id is not None and (row['account_id'] != retirement_account_id or not retirement):
                continue
            local_clock = moment.astimezone(self.zone).time().replace(tzinfo=None)
            submit_after = self._planned_clock(row, "submit_after")
            if row["valid_session"] > session:
                continue
            if (
                (account["run_state"] != "RUNNING" and not retirement)
                or account["health"] != AccountHealth.OK
            ):
                continue
            if (
                (submit_after is not None and local_clock < submit_after)
                or not self._submission_window(row, moment)
            ):
                continue
            submit_moment = self.now()
            if not self.store.claim_account_intent(row["intent_id"], moment=submit_moment):
                continue
            intent = OrderIntent(
                row["intent_id"], row["decision_id"], row["symbol"], row["side"],
                int(row["quantity"]), float(row["limit_price"]),
                order_type=str(row["payload"].get("order_type", "LIMIT")),
                account_id=row["account_id"],
                session="RTH" if self.config is None else self.config.session,
                channel_account_id="" if self.config is None else self.config.channel_account_id,
                full_liquidation=retirement and int(row['quantity']) == account['quantity'],
            )
            try:
                self._require_inventory(intent)
                order = self.broker.place_order(intent)
                self._consume_inventory(intent)
            except BrokerOrderRejectedError as exc:
                self.store.release_account_intent(
                    row["intent_id"], "REJECTED", attention_reason=f"Futu明确拒单：{exc}",
                    termination_reason=IntentTerminationReason.ORDER_REJECTED,
                )
                self.audit.record(
                    "ORDER_REJECTED", source="futu_execution", outcome="REJECTED",
                    account_id=row["account_id"], channel=self.channel_id,
                    decision_id=row["decision_id"], correlation_id=row["decision_id"],
                    details={"side": row["side"], "quantity": row["quantity"], "error": str(exc)},
                )
                continue
            except _ExecutionConstrainedError as exc:
                self.store.release_account_intent(
                    row["intent_id"], "SUBMISSION_FAILED", attention_reason=str(exc),
                    termination_reason=IntentTerminationReason.EXECUTION_CONSTRAINED,
                )
                self.audit.record(
                    "ORDER_SUBMISSION_FAILED", source="futu_execution", outcome="SKIPPED", severity="WARNING",
                    account_id=row["account_id"], channel=self.channel_id,
                    decision_id=row["decision_id"], correlation_id=row["decision_id"],
                    details={"side": row["side"], "quantity": row["quantity"],
                             "reason": IntentTerminationReason.EXECUTION_CONSTRAINED, "error": str(exc)},
                )
                continue
            except PaperTradingSafetyError as exc:
                self.store.release_account_intent(
                    row["intent_id"], "SUBMISSION_FAILED", attention_reason=str(exc),
                )
                self.store.set_virtual_health(row["account_id"], AccountHealth.BLOCKED, str(exc))
                self.audit.record(
                    "ORDER_SUBMISSION_FAILED", source="futu_execution", outcome="FAILURE",
                    account_id=row["account_id"], channel=self.channel_id,
                    decision_id=row["decision_id"], correlation_id=row["decision_id"],
                    details={"side": row["side"], "quantity": row["quantity"], "error": str(exc)},
                )
                deterministic_failures.append((row["intent_id"], exc))
                continue
            except Exception as exc:
                self.store.update_account_intent_status(
                    row["intent_id"], IntentControlState.SUBMISSION_UNCERTAIN
                )
                self.store.set_virtual_health(
                    row["account_id"], AccountHealth.BLOCKED,
                    "Futu下单结果不确定，已保留冻结资金并等待订单对账",
                )
                self.audit.record(
                    "ORDER_SUBMISSION_FAILED", source="futu_execution", outcome="FAILURE",
                    account_id=row["account_id"], channel=self.channel_id,
                    decision_id=row["decision_id"], correlation_id=row["decision_id"],
                    details={"side": row["side"], "quantity": row["quantity"], "error": str(exc)},
                )
                raise
            try:
                self._validate_order(row, order)
            except ValueError as exc:
                self.store.update_account_intent_status(
                    row["intent_id"], IntentControlState.SUBMISSION_UNCERTAIN
                )
                self.store.set_virtual_health(
                    row["account_id"], AccountHealth.BLOCKED,
                    f"Futu已返回订单，但订单回报与意图不一致：{exc}",
                )
                raise
            submitted_event = self.audit.build(
                "ORDER_SUBMITTED", source="futu_execution", account_id=row["account_id"],
                channel=self.channel_id,
                **self.store.decision_audit_identity(row["account_id"], row["decision_id"]),
                decision_id=row["decision_id"], order_id=order.channel_order_id,
                correlation_id=row["decision_id"],
                details={
                    "side": row["side"], "quantity": row["quantity"],
                    "order_type": row["payload"].get("order_type", "LIMIT"),
                    "limit_price": row["limit_price"], "status": order.status,
                },
            )
            try:
                self._bind_report(row, order, submitted_event)
            except Exception:
                self.store.update_account_intent_status(
                    row["intent_id"], IntentControlState.SUBMISSION_UNCERTAIN
                )
                self.store.set_virtual_health(
                    row["account_id"], AccountHealth.BLOCKED,
                    "Futu已返回订单，但本地绑定失败，等待双向对账",
                )
                raise
        if deterministic_failures:
            summary = "; ".join(
                f"{intent_id}: {type(exc).__name__}: {exc}"
                for intent_id, exc in deterministic_failures
            )
            raise OrderSubmissionBatchError(
                f"{len(deterministic_failures)} order submission(s) failed: {summary}"
            )
        return self.status()

    def acknowledge_execution_gap(
        self, account_id: str, intent_id: str, resolution_note: str,
    ):
        """Resolve one reviewed execution gap after a fresh broker reconciliation."""
        self.refresh_orders()
        intent = self.store.account_intent(intent_id)
        if intent is None or intent["account_id"] != account_id:
            raise KeyError(intent_id)
        with self.store.atomic_decision_update():
            resolved = self.store.resolve_account_intent_attention(intent_id, resolution_note)
            account = self.store.virtual_account(account_id)
            reviewed_reasons = set()
            for reviewed in self.store.account_intents(account_id):
                if not reviewed["resolved_at"] or not reviewed["attention_reason"]:
                    continue
                reviewed_reasons.add(reviewed["attention_reason"])
                reviewed_reasons.add(
                    f"Futu订单未完整执行（{reviewed['status']}），需要人工确认该次前瞻执行缺口"
                )
            recovered = (
                account["health"] == AccountHealth.BLOCKED
                and account["last_error"] in reviewed_reasons
                and not self.store.unresolved_account_intents(account_id)
                and not self.store.attention_account_intents(account_id)
            )
            if recovered:
                self.store.set_virtual_health(account_id, AccountHealth.OK)
            scope = {
                "source": "operator.reconciliation", "actor_type": "OPERATOR",
                "account_id": account_id, "strategy_id": account.get("strategy_id"),
                "strategy_version": account.get("strategy_version"),
                "release_hash": account.get("release_hash"), "channel": self.channel_id,
                "decision_id": intent["decision_id"],
            }
            details = {
                "reason": "execution_gap_acknowledged", "intent_id": intent_id,
                "resolution_note": resolution_note,
            }
            self.audit.record("EXECUTION_GAP_ACKNOWLEDGED", **scope, details=details)
            if recovered:
                self.audit.record("ACCOUNT_RECONCILIATION_RECOVERED", **scope, details=details)
        return resolved

    def repair_account_ledger(self, account_id: str, intent_id: str):
        """Repair only a proven missing release after a fresh broker account snapshot."""
        self.refresh_account()
        account = self.store.virtual_account(account_id)
        if account is None:
            raise KeyError(account_id)
        symbol = str(account["symbol"])
        broker_quantity = sum(
            int(row.quantity) for row in self._snapshot.positions if row.symbol == symbol
        )
        logical_quantity = sum(
            int(row["quantity"]) for row in self.store.strategy_virtual_accounts()
            if row["symbol"] == symbol and row.get("run_state") != "RETIRED"
        )
        if broker_quantity != logical_quantity:
            raise ValueError("broker quantity differs from logical quantity; ledger repair blocked")
        intent = self.store.account_intent(intent_id)
        if intent is None or intent["account_id"] != account_id:
            raise KeyError(intent_id)
        event = self.audit.build(
            "ACCOUNT_LEDGER_REPAIRED", source="operator.ledger_repair",
            actor_type="OPERATOR", account_id=account_id,
            strategy_id=account.get("strategy_id"),
            strategy_version=account.get("strategy_version"),
            release_hash=account.get("release_hash"), symbol=symbol, channel=self.channel_id,
            decision_id=intent["decision_id"], correlation_id=intent_id,
            details={
                "intent_id": intent_id,
                "reason": "missing_reservation_generation_release",
                "reservation_generation": intent["reservation_generation"],
            },
        )
        return self.store.repair_released_intent_ledger(account_id, intent_id, event)

    def refresh(self):
        self.refresh_orders()
        self.submit_pending(reconcile=False)
        return self.status()

    def _cash_reconciliation_view(self, status: str | None, accounts, orders) -> CashReconciliationView:
        checkpoint = self.store.get_setting("futu_cash_reconciliation_checkpoint")
        last_ok_at = json.loads(checkpoint).get("reconciled_at") if checkpoint else None
        comparison = self._cash_comparison
        view: CashReconciliationView = {
            "state": "UNAVAILABLE", "reason": None, "difference": None,
            "checked_at": None, "last_ok_at": last_ok_at,
        }
        if status in CASH_RECONCILIATION_FAILURES:
            view.update(state="MISMATCH", reason=status)
            if comparison is not None and comparison.status == status:
                view.update(difference=comparison.difference, checked_at=comparison.checked_at)
        elif self._snapshot is not None:
            active = any(row["status"] in ACTIVE_ORDER_STATUSES for row in orders)
            reason = self._cash_wait_reason(accounts, active)
            if reason:
                view.update(state="PENDING", reason=reason)
            elif comparison is None or comparison.status != "OK" or comparison.snapshot is not self._snapshot:
                view.update(state="PENDING", reason="AWAITING_CASH_CHECK")
            else:
                view.update(state="OK", difference=comparison.difference, checked_at=comparison.checked_at)
        return view

    def status(self):
        account = None if self._snapshot is None else asdict(self._snapshot.account)
        positions = [] if self._snapshot is None else [asdict(row) for row in self._snapshot.positions]
        reconciliation = self.store.get_setting("channel_reconciliation_status")
        accounts = self.store.virtual_accounts()
        symbols = sorted({row["symbol"] for row in accounts
                          if row.get("account_type", STRATEGY_ACCOUNT_TYPE) == STRATEGY_ACCOUNT_TYPE})
        actual_by_symbol = {
            symbol: sum(row["quantity"] for row in positions if row["symbol"] == symbol)
            for symbol in symbols
        }
        cash_reconciliation = self.store.get_setting("futu_cash_reconciliation_status")
        orders = self.store.account_orders()
        cash_view = self._cash_reconciliation_view(cash_reconciliation, accounts, orders)
        alerts = ["CHANNEL_RECONCILIATION_BLOCKED"] if reconciliation == "BLOCKED" else []
        if cash_view["state"] == "MISMATCH":
            alerts.append(f"FUTU_CASH_RECONCILIATION_{cash_view['reason']}")
        return {
            "environment": None if account is None else account["environment"],
            "market": self.profile.market,
            "currency": self.profile.currency,
            "channel_id": self.channel_id,
            "channel_account_id": None if self.config is None else self.config.channel_account_id,
            "symbol": symbols[0] if len(symbols) == 1 else None,
            "symbols": symbols,
            "account": account, "positions": positions,
            "actual_quantity": sum(actual_by_symbol.values()),
            "actual_quantity_by_symbol": actual_by_symbol,
            "orders": orders,
            "paused": self.store.is_paused(),
            "reconciliation_status": reconciliation,
            "cash_reconciliation_status": cash_reconciliation,
            "cash_reconciliation": cash_view,
            "last_reconcile_at": self.store.get_setting("last_reconcile_at"),
            "alerts": alerts,
            "scheduler_failures": self.store.operation_failures(),
        }

    def pause(self):
        self.store.set_paused(True)
        return self.status()

    def resume(self):
        self.refresh_account()
        self.refresh_orders()
        self.store.set_paused(False)
        return self.status()

    def issue_cancel_token(self, account_id: str, channel_order_id: str) -> str:
        order = self.store.account_order(channel_order_id)
        if order["account_id"] != account_id:
            raise ChannelReconciliationError("撤单账户与订单归属不一致")
        token = secrets.token_urlsafe(24)
        expires = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()
        self.store.save_cancel_token(token, channel_order_id, expires)
        return token

    def confirm_cancel(self, account_id: str, channel_order_id: str, token: str):
        order = self.store.account_order(channel_order_id)
        if order["account_id"] != account_id:
            raise ChannelReconciliationError("撤单账户与订单归属不一致")
        now = datetime.now(timezone.utc).isoformat()
        result = self.store.consume_cancel_token(token, channel_order_id, now)
        if result != "ok":
            raise ValueError("cancel token is invalid, expired, used, or belongs to another order")
        identity = self.store.decision_audit_identity(account_id, order["decision_id"])
        self.audit.record(
            "CANCEL_REQUESTED", source="futu_execution", actor_type="OPERATOR",
            account_id=account_id, channel=self.channel_id, decision_id=order["decision_id"],
            **identity,
            order_id=channel_order_id, correlation_id=order["decision_id"], details={},
        )
        try:
            self.broker.cancel_order(channel_order_id)
        except Exception as exc:
            self.audit.record(
                "CANCEL_FAILED", source="futu_execution", outcome="FAILURE",
                actor_type="OPERATOR", account_id=account_id, channel=self.channel_id,
                **identity,
                decision_id=order["decision_id"], order_id=channel_order_id,
                correlation_id=order["decision_id"],
                details={"error_type": type(exc).__name__, "error": str(exc)},
            )
            raise
        return self.status()

    def close(self):
        close = getattr(self.broker, "close", None)
        if close is not None:
            close()
        self.store.close()
