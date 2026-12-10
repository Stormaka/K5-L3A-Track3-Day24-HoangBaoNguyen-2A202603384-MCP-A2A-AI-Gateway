"""L3A multi-agent workflow: coordinator, five specialist agents and a verifier.

Every fact comes from the MCP Evidence Gateway; the customer message is only used to pick
which specialists to ask and to grade the customer's claim. Business rules (refund amounts,
responsibility) follow the text of ``get_policy`` for the matching topic.

Actors and the only tools each may call:

- coordinator    : no tool. Reads the message, assigns tasks, merges results.
- order-agent    : get_order, get_order_items
- payment-agent  : get_payments
- shipment-agent : get_shipment
- refund-agent   : get_refunds
- policy-agent   : get_policy
- verifier       : no tool. Checks the draft output before it is finalized.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .fallback import insufficient_evidence_output
from .resilience import ResilientGateway
from .trace import TraceWriter

# Confidence levels: high when every rule input came from evidence, lower for borderline
# cases (e.g. hand-over on the same calendar day as the shipping limit).
CONF_HIGH = 0.92
CONF_BORDERLINE = 0.72
CONF_INSUFFICIENT = 0.3
CONF_DEGRADED = 0.2

ACTION_STATUS = {
    "canceled_order_paid": "action_required",
    "unavailable_order_paid": "action_required",
    "late_delivery_seller": "action_required",
    "late_delivery_logistics": "action_required",
    "payment_mismatch": "action_required",
    "duplicate_charge": "action_required",
    "refund_failed": "action_required",
    "valid_split_payment": "no_action",
    "refund_pending": "no_action",
    "unsupported_claim": "no_action",
    "insufficient_evidence": "needs_investigation",
}

# Claim topics detected from the customer's message (rules, no LLM).
TOPIC_PATTERNS = {
    "refund": re.compile(r"\brefund\b.*\b(haven't|not|where|still)\b|\bwhere is the refund\b"
                         r"|haven't received my refund", re.I),
    "canceled": re.compile(r"\bcancel", re.I),
    "unavailable": re.compile(r"out of stock|unavailable", re.I),
    "not_received": re.compile(r"never received|not received|didn't receive", re.I),
    "late": re.compile(r"\blate\b|after the promised date|delay", re.I),
    "payment": re.compile(r"charged|charge|payment|amount taken|paid", re.I),
}


def _money(value: float) -> float:
    return round(value + 1e-9, 2)


def _day(timestamp: str | None) -> str | None:
    return timestamp[:10] if timestamp else None


def detect_topics(message: str) -> set[str]:
    topics = {name for name, pattern in TOPIC_PATTERNS.items() if pattern.search(message)}
    if "refund" in topics or "not_received" in topics:
        topics.discard("late")
    return topics


@dataclass
class Evidence:
    """Evidence received in this case, by tool name (and topic for policies)."""

    items: dict[str, dict[str, Any]] = field(default_factory=dict)

    def add(self, key: str, evidence: dict[str, Any]) -> dict[str, Any]:
        self.items[key] = evidence
        return evidence["data"]

    def ref(self, key: str) -> str | None:
        evidence = self.items.get(key)
        return evidence["evidence_ref"] if evidence else None

    def refs(self, *keys: str) -> list[str]:
        return [r for r in (self.ref(k) for k in keys) if r]

    def all_refs(self) -> set[str]:
        return {e["evidence_ref"] for e in self.items.values()}


class CaseRun:
    """Shared context of one case: trace helpers and the evidence each agent received."""

    def __init__(self, case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter):
        self.case = case
        self.cid = case["case_id"]
        self.gateway = gateway
        self.trace = trace
        self.ev = Evidence()

    def assign(self, agent: str, code: str) -> None:
        self.trace.emit(case_id=self.cid, event_type="task_assigned", actor="coordinator",
                        target=agent, decision_code=code)

    def handoff(self, agent: str, code: str, **attributes: Any) -> None:
        self.trace.emit(case_id=self.cid, event_type="handoff", actor=agent,
                        target="coordinator", decision_code=code,
                        attributes=attributes or None)

    async def fetch(self, agent: str, tool: str, key: str | None = None,
                    **arguments: str) -> dict[str, Any]:
        """Call one MCP tool for ``agent`` and record that the agent consumed the result."""
        evidence = await self.gateway.call(tool, case_id=self.cid, **arguments)
        self.trace.emit(case_id=self.cid, event_type="tool_result_consumed", actor=agent,
                        tool_name=tool, evidence_refs=[evidence["evidence_ref"]])
        return self.ev.add(key or tool, evidence)


# --------------------------------------------------------------------------- specialists


async def order_agent(run: CaseRun, order_id: str) -> dict[str, Any]:
    run.assign("order-agent", "LOOKUP_ORDER")
    order = await run.fetch("order-agent", "get_order", order_id=order_id)
    if not order.get("found", True):
        run.handoff("order-agent", "ORDER_NOT_FOUND")
        return {"found": False}
    items_data = await run.fetch("order-agent", "get_order_items", order_id=order_id)
    items = items_data.get("items", []) if items_data.get("found", True) else []
    result = {
        "found": True,
        "order": order,
        "items": items,
        "items_total": _money(sum(i["price"] + i["freight_value"] for i in items)),
        "freight_total": _money(sum(i["freight_value"] for i in items)),
        "latest_shipping_limit": max((i["shipping_limit_date"] for i in items), default=None),
        "seller_ids": sorted({i["seller_id"] for i in items}),
    }
    run.handoff("order-agent", f"ORDER_{str(order.get('order_status', 'unknown')).upper()}",
                items=len(items))
    return result


async def payment_agent(run: CaseRun, order_id: str, items_total: float) -> dict[str, Any]:
    run.assign("payment-agent", "CHECK_PAYMENTS")
    data = await run.fetch("payment-agent", "get_payments", order_id=order_id)
    captures = [p for p in data.get("payments", []) if p.get("status") == "captured"]
    captured = _money(sum(p["payment_value"] for p in captures))

    duplicates: list[dict[str, Any]] = []
    seen: dict[tuple[str, float], dict[str, Any]] = {}
    for payment in sorted(captures, key=lambda p: (p.get("captured_at") or "",
                                                     p.get("payment_sequential", 0))):
        key = (payment["authorization_id"], _money(payment["payment_value"]))
        if key in seen:
            duplicates.append(payment)  # the later capture of the same authorization
        else:
            seen[key] = payment

    if duplicates:
        code = "DUPLICATE_CAPTURE"
    elif items_total and captured > items_total + 0.009:
        code = "OVERCHARGE"
    elif len(captures) > 1 and abs(captured - items_total) < 0.01:
        code = "VALID_SPLIT"
    elif not captures:
        code = "NO_CAPTURE"
    else:
        code = "SINGLE_CAPTURE_OK"
    result = {
        "captures": captures,
        "captured": captured,
        "duplicates": duplicates,
        "overcharge": _money(captured - items_total) if code == "OVERCHARGE" else 0.0,
        "code": code,
    }
    run.handoff("payment-agent", code, captures=len(captures), captured_brl=captured)
    return result


async def shipment_agent(run: CaseRun, order_id: str, order_info: dict[str, Any]
                         ) -> dict[str, Any]:
    run.assign("shipment-agent", "CHECK_SHIPMENT")
    data = await run.fetch("shipment-agent", "get_shipment", order_id=order_id)
    order = order_info["order"]
    found = data.get("found", True) and bool(data.get("shipment_id"))
    estimated = _day(order.get("order_estimated_delivery_date")
                     or data.get("estimated_delivery_date"))
    conflicts: list[dict[str, Any]] = []
    if found:
        pairs = [
            ("delivery_date", order.get("order_delivered_customer_date"), data.get("delivered_at")),
            ("handed_to_carrier_date", order.get("order_delivered_carrier_date"),
             data.get("handed_to_carrier_at")),
        ]
        for name, order_value, shipment_value in pairs:
            if order_value and shipment_value and _day(order_value) != _day(shipment_value):
                conflicts.append({"field": name, "order": order_value,
                                  "shipment": shipment_value})
    # Carrier tracking is preferred; the policy agent confirms it for conflicts.
    delivered = (data.get("delivered_at") if found else None) or \
        order.get("order_delivered_customer_date")
    handed = (data.get("handed_to_carrier_at") if found else None) or \
        order.get("order_delivered_carrier_date")
    delivered_day = _day(delivered)
    late_days = None
    if delivered_day and estimated:
        late_days = (date.fromisoformat(delivered_day) - date.fromisoformat(estimated)).days
    limit = order_info.get("latest_shipping_limit")
    result = {
        "found": found,
        "shipment_id": data.get("shipment_id") if found else None,
        "carrier_id": data.get("carrier_id") if found else None,
        "status": data.get("status") if found else None,
        "delivered": delivered,
        "handed": handed,
        "late_days": late_days,
        "is_late": late_days is not None and late_days > 0,
        "seller_late_handover": bool(handed and limit and handed > limit),
        "same_day_handover": bool(handed and limit and handed > limit
                                  and _day(handed) == _day(limit)),
        "conflicts": conflicts,
    }
    if late_days is None:
        code = "NOT_DELIVERED" if not delivered else "NO_ESTIMATE"
    elif result["is_late"]:
        code = "LATE_SELLER_HANDOVER" if result["seller_late_handover"] else "LATE_IN_TRANSIT"
    else:
        code = "ON_TIME"
    run.handoff("shipment-agent", code, late_days=late_days, conflicts=len(conflicts))
    return result


async def refund_agent(run: CaseRun, order_id: str, received_at: str) -> dict[str, Any]:
    run.assign("refund-agent", "CHECK_REFUNDS")
    data = await run.fetch("refund-agent", "get_refunds", order_id=order_id)
    refunds = data.get("refunds", []) if data.get("found", True) else []
    failed = [r for r in refunds if r.get("status") == "failed"]
    pending = [r for r in refunds if r.get("status") == "pending"]
    if failed:
        code = "REFUND_FAILED"
    elif pending:
        within = all(received_at <= (r.get("expected_by") or "") for r in pending)
        code = "REFUND_PENDING_WITHIN_SLA" if within else "REFUND_PENDING_PAST_SLA"
    elif refunds:
        code = "REFUND_OTHER_STATUS"
    else:
        code = "NO_REFUND"
    run.handoff("refund-agent", code, refunds=len(refunds))
    return {"refunds": refunds, "failed": failed, "pending": pending, "code": code}


async def policy_agent(run: CaseRun, topic: str, decision: str) -> dict[str, Any]:
    run.assign("policy-agent", f"POLICY_{topic.upper()}")
    key = f"policy:{topic}"
    data = await run.fetch("policy-agent", "get_policy", key=key, topic=topic)
    run.trace.emit(case_id=run.cid, event_type="policy_decided", actor="policy-agent",
                   decision_code=decision, evidence_refs=run.ev.refs(key))
    run.handoff("policy-agent", decision)
    return data


# --------------------------------------------------------------------------- coordinator


def _base_output(cid: str) -> dict[str, Any]:
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": cid,
        "assessment": {},
        "affected_entities": {"order_ids": [], "item_ids": [], "seller_ids": [],
                              "payment_references": [], "shipment_ids": []},
        "claim_assessments": [],
        "root_cause_analysis": {"ranked_causes": [], "responsible_parties": []},
        "evidence_refs": [],
        "data_conflicts": [],
        "financial_resolution": {"currency": "BRL", "recommended_refund_brl": 0.0,
                                 "refund_lines": []},
        "resolution_actions": [],
    }


def _finish(out: dict[str, Any], *, issue: str, confidence: float, cause: str,
            parties: list[tuple[str, str | None]], refs: list[str],
            lines: list[tuple[str, float, str | None]], actions: list[str],
            claim: str) -> dict[str, Any]:
    out["assessment"] = {"primary_issue": issue, "case_status": ACTION_STATUS[issue],
                         "confidence": confidence}
    out["root_cause_analysis"] = {
        "ranked_causes": [{"cause_code": cause, "rank": 1}],
        "responsible_parties": [{"party_type": t, "party_id": i} for t, i in parties],
    }
    out["evidence_refs"] = list(dict.fromkeys(refs))
    refund_lines = [{"reason_code": r, "amount_brl": _money(a), "entity_id": e}
                    for r, a, e in lines]
    out["financial_resolution"]["refund_lines"] = refund_lines
    out["financial_resolution"]["recommended_refund_brl"] = _money(
        sum(line["amount_brl"] for line in refund_lines))
    out["resolution_actions"] = list(dict.fromkeys(actions))
    out["claim_assessments"] = [{"claim_id": "CUSTOMER_CLAIM", "verdict": claim,
                                 "confidence": confidence,
                                 "evidence_refs": out["evidence_refs"][:30]}]
    return out


async def coordinate(run: CaseRun) -> dict[str, Any]:
    case = run.case
    cid = run.cid
    out = _base_output(cid)
    topics = detect_topics(case.get("customer_message", ""))
    received_at = (case.get("received_at") or "").replace("T", " ").rstrip("Z")
    order_ids = case.get("referenced_order_ids") or []

    if not order_ids:
        return _finish(out, issue="insufficient_evidence", confidence=CONF_INSUFFICIENT,
                       cause="NO_ORDER_REFERENCED", parties=[("unknown", None)], refs=[],
                       lines=[], actions=["REQUEST_ORDER_ID_FROM_CUSTOMER"],
                       claim="insufficient_evidence")
    order_id = order_ids[0]

    # 1. Order agent: does the order exist, what was bought.
    info = await order_agent(run, order_id)
    if not info["found"]:
        return _finish(out, issue="insufficient_evidence", confidence=CONF_INSUFFICIENT,
                       cause="ORDER_NOT_FOUND", parties=[("unknown", None)],
                       refs=run.ev.refs("get_order"), lines=[],
                       actions=["ESCALATE_TO_MANUAL_REVIEW", "REQUEST_PROOF_OF_PURCHASE"],
                       claim="insufficient_evidence")

    order = info["order"]
    status = str(order.get("order_status") or "")
    ents = out["affected_entities"]
    ents["order_ids"] = [order_id]
    customer_id = order.get("customer_id")

    # 2. Coordinator plans which specialists are needed (order status + claim topic).
    need_refund = status in {"canceled", "unavailable"} or "refund" in topics
    need_payment = status in {"canceled", "unavailable"} or "payment" in topics \
        or not topics & {"late", "not_received"}
    need_shipment = bool(topics & {"late", "not_received"}) or not (need_payment or need_refund)

    refund = await refund_agent(run, order_id, received_at) if need_refund else None
    payment = await payment_agent(run, order_id, info["items_total"]) if need_payment else None
    shipment = await shipment_agent(run, order_id, info) if need_shipment else None

    item_ids = [i["item_id"] for i in info["items"]]

    # 3. Decide primary_issue from evidence, in priority order.
    if refund and refund["failed"]:
        await policy_agent(run, "refund_sla", "REISSUE_FAILED_REFUND")
        failed = refund["failed"]
        ents["payment_references"] = sorted({r["payment_reference"] for r in failed
                                             if r.get("payment_reference")})
        return _finish(
            out, issue="refund_failed", confidence=CONF_HIGH,
            cause="REFUND_FAILED_AT_PAYMENT_PROVIDER", parties=[("payment_provider", None)],
            refs=run.ev.refs("get_refunds", "policy:refund_sla"),
            lines=[("REFUND_REISSUE", r["amount"], r["refund_id"]) for r in failed],
            actions=["REISSUE_REFUND", "NOTIFY_CUSTOMER"], claim="supported")

    if refund and refund["pending"]:
        within = refund["code"] == "REFUND_PENDING_WITHIN_SLA"
        await policy_agent(run, "refund_sla",
                           "PENDING_WITHIN_SLA" if within else "PENDING_PAST_SLA")
        ents["payment_references"] = sorted({r["payment_reference"] for r in refund["pending"]
                                             if r.get("payment_reference")})
        if within:
            return _finish(
                out, issue="refund_pending", confidence=CONF_HIGH,
                cause="REFUND_WITHIN_SLA", parties=[("platform", None)],
                refs=run.ev.refs("get_refunds", "policy:refund_sla"), lines=[],
                actions=["INFORM_CUSTOMER_EXPECTED_REFUND_DATE"], claim="partially_supported")
        return _finish(
            out, issue="refund_pending", confidence=CONF_DEGRADED,
            cause="REFUND_PENDING_PAST_SLA", parties=[("platform", None)],
            refs=run.ev.refs("get_refunds", "policy:refund_sla"), lines=[],
            actions=["ESCALATE_TO_MANUAL_REVIEW"], claim="partially_supported")

    if status in {"canceled", "unavailable"} and payment and payment["captured"] > 0:
        issue = "canceled_order_paid" if status == "canceled" else "unavailable_order_paid"
        pol = await policy_agent(run, "refund", "REFUND_FULL_CAPTURED_AMOUNT")
        ents["payment_references"] = [p["payment_reference"] for p in payment["captures"]]
        ents["item_ids"] = item_ids
        ents["seller_ids"] = info["seller_ids"]
        claimed = re.search(r"R\$\s*([0-9]+(?:\.[0-9]{1,2})?)", case.get("customer_message", ""))
        claim = "supported"
        if claimed and abs(float(claimed.group(1)) - payment["captured"]) > 0.01:
            claim = "partially_supported"
        entity = order_id if pol.get("refund_line_entity", "order_id") == "order_id" else None
        if issue == "canceled_order_paid":
            refs = run.ev.refs("get_order", "get_payments", "policy:refund")
            parties: list[tuple[str, str | None]] = [("platform", None)]
            cause = "ORDER_CANCELED_AFTER_CAPTURE"
        else:
            refs = run.ev.refs("get_order", "get_order_items", "get_payments", "policy:refund")
            sellers = info["seller_ids"]
            parties = [("seller", s) for s in sellers] or [("seller", None)]
            cause = "ITEM_UNAVAILABLE_AFTER_CAPTURE"
        return _finish(
            out, issue=issue, confidence=CONF_HIGH, cause=cause, parties=parties, refs=refs,
            lines=[("FULL_REFUND_CAPTURED_AMOUNT", payment["captured"], entity)],
            actions=["REFUND_FULL_AMOUNT", "NOTIFY_CUSTOMER"], claim=claim)

    if payment and payment["code"] in {"DUPLICATE_CAPTURE", "OVERCHARGE", "VALID_SPLIT"}:
        ents["payment_references"] = [p["payment_reference"] for p in payment["captures"]]
        if payment["code"] == "DUPLICATE_CAPTURE":
            await policy_agent(run, "payments", "REFUND_DUPLICATE_CAPTURE")
            return _finish(
                out, issue="duplicate_charge", confidence=CONF_HIGH, cause="DUPLICATE_CAPTURE",
                parties=[("payment_provider", None)],
                refs=run.ev.refs("get_payments", "policy:payments"),
                lines=[("DUPLICATE_CAPTURE", d["payment_value"], d["payment_reference"])
                       for d in payment["duplicates"]],
                actions=["REFUND_DUPLICATE_CAPTURE", "NOTIFY_CUSTOMER"], claim="supported")
        ents["item_ids"] = item_ids
        if payment["code"] == "OVERCHARGE":
            await policy_agent(run, "payments", "REFUND_OVERCHARGE_DIFFERENCE")
            captures = payment["captures"]
            entity = captures[0]["payment_reference"] if len(captures) == 1 else order_id
            return _finish(
                out, issue="payment_mismatch", confidence=CONF_HIGH,
                cause="CAPTURED_ABOVE_ORDER_TOTAL", parties=[("payment_provider", None)],
                refs=run.ev.refs("get_payments", "get_order_items", "policy:payments"),
                lines=[("OVERCHARGE_DIFFERENCE", payment["overcharge"], entity)],
                actions=["REFUND_OVERCHARGE", "NOTIFY_CUSTOMER"], claim="supported")
        await policy_agent(run, "payments", "SPLIT_PAYMENT_VALID")
        return _finish(
            out, issue="valid_split_payment", confidence=CONF_HIGH,
            cause="SPLIT_PAYMENT_MATCHES_ORDER_TOTAL", parties=[("customer", customer_id)],
            refs=run.ev.refs("get_payments", "get_order_items", "policy:payments"), lines=[],
            actions=["EXPLAIN_SPLIT_PAYMENT_TO_CUSTOMER"], claim="unsupported")

    if shipment and (topics & {"late", "not_received"} or shipment["is_late"]):
        return await _delivery_decision(run, out, info, shipment, topics, customer_id)

    # Evidence exists but contradicts (or does not match) the claim.
    if payment and payment["code"] == "SINGLE_CAPTURE_OK" and "payment" in topics:
        await policy_agent(run, "payments", "CLAIM_CONTRADICTED_BY_PAYMENTS")
        ents["payment_references"] = [p["payment_reference"] for p in payment["captures"]]
        return _finish(
            out, issue="unsupported_claim", confidence=CONF_BORDERLINE,
            cause="PAYMENT_MATCHES_ORDER_TOTAL", parties=[("customer", customer_id)],
            refs=run.ev.refs("get_payments", "get_order_items", "policy:payments"), lines=[],
            actions=["INFORM_CUSTOMER_CLAIM_NOT_SUPPORTED"], claim="unsupported")

    return _finish(out, issue="insufficient_evidence", confidence=CONF_INSUFFICIENT,
                   cause="NO_RULE_MATCHED_EVIDENCE", parties=[("unknown", None)],
                   refs=run.ev.refs("get_order"), lines=[],
                   actions=["ESCALATE_TO_MANUAL_REVIEW"], claim="insufficient_evidence")


async def _delivery_decision(run: CaseRun, out: dict[str, Any], info: dict[str, Any],
                             shipment: dict[str, Any], topics: set[str],
                             customer_id: str | None) -> dict[str, Any]:
    order_id = out["affected_entities"]["order_ids"][0]
    ents = out["affected_entities"]
    if shipment["shipment_id"]:
        ents["shipment_ids"] = [shipment["shipment_id"]]
    refs: list[str] = []

    # Source conflict: ask which source is authoritative, use it, record the conflict.
    if shipment["conflicts"]:
        sources = await policy_agent(run, "data_sources", "SHIPMENT_AUTHORITATIVE")
        trusted = "shipment" if "shipment" in str(sources.get("delivery_date", "")).lower() \
            or "carrier" in str(sources.get("delivery_date", "")).lower() else "order"
        for conflict in shipment["conflicts"]:
            out["data_conflicts"].append({
                "field": conflict["field"], "sources": ["order", "shipment"],
                "selected_source": trusted,
                "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE" if trusted == "shipment"
                else "ORDER_RECORD_AUTHORITATIVE",
            })
        refs += run.ev.refs("policy:data_sources")

    if shipment["delivered"] is None:
        out["data_conflicts"] = out["data_conflicts"][:5]
        return _finish(out, issue="insufficient_evidence", confidence=CONF_INSUFFICIENT,
                       cause="DELIVERY_NOT_CONFIRMED", parties=[("unknown", None)],
                       refs=run.ev.refs("get_order", "get_shipment") + refs, lines=[],
                       actions=["ESCALATE_TO_MANUAL_REVIEW"], claim="insufficient_evidence")

    if not shipment["is_late"]:
        await policy_agent(run, "late_delivery", "DELIVERED_ON_TIME")
        cause = "DELIVERY_CONFIRMED_BY_CARRIER" if "not_received" in topics \
            else "DELIVERED_BY_ESTIMATED_DATE"
        return _finish(
            out, issue="unsupported_claim", confidence=CONF_HIGH, cause=cause,
            parties=[("customer", customer_id)],
            refs=run.ev.refs("get_order", "get_shipment", "policy:late_delivery") + refs,
            lines=[], actions=["INFORM_CUSTOMER_CLAIM_NOT_SUPPORTED"], claim="unsupported")

    seller = shipment["seller_late_handover"]
    await policy_agent(run, "late_delivery",
                       "SELLER_LATE_HANDOVER" if seller else "LOGISTICS_DELAY")
    ents["item_ids"] = [i["item_id"] for i in info["items"]]
    ents["seller_ids"] = info["seller_ids"]
    if seller:
        issue, cause = "late_delivery_seller", "SELLER_HANDED_OVER_AFTER_SHIPPING_LIMIT"
        parties = [("seller", s) for s in info["seller_ids"]] or [("seller", None)]
    else:
        issue, cause = "late_delivery_logistics", "CARRIER_DELIVERED_AFTER_ESTIMATE"
        parties = [("logistics_provider", shipment["carrier_id"])]
    confidence = CONF_BORDERLINE if shipment["same_day_handover"] else CONF_HIGH
    return _finish(
        out, issue=issue, confidence=confidence, cause=cause, parties=parties,
        refs=run.ev.refs("get_order", "get_order_items", "get_shipment",
                         "policy:late_delivery") + refs,
        lines=[("LATE_DELIVERY_FREIGHT_REFUND", info["freight_total"], order_id)],
        actions=["REFUND_FREIGHT", "NOTIFY_CUSTOMER"], claim="supported")


# --------------------------------------------------------------------------- verifier


def verify(run: CaseRun, out: dict[str, Any]) -> list[str]:
    """Invariants checked before finalize; returns the list of violated checks."""
    problems: list[str] = []
    fin = out["financial_resolution"]
    total = _money(sum(line["amount_brl"] for line in fin["refund_lines"]))
    if abs(total - fin["recommended_refund_brl"]) > 0.005:
        problems.append("REFUND_TOTAL_MISMATCH")
    status = out["assessment"]["case_status"]
    if status == "no_action" and fin["recommended_refund_brl"] > 0:
        problems.append("NO_ACTION_WITH_REFUND")
    if status == "action_required" and not out["resolution_actions"]:
        problems.append("ACTION_REQUIRED_WITHOUT_ACTION")
    if status == "action_required" and fin["recommended_refund_brl"] <= 0:
        problems.append("ACTION_REQUIRED_WITHOUT_REFUND")
    if not set(out["evidence_refs"]) <= run.ev.all_refs():
        problems.append("REF_NOT_RECEIVED_IN_CASE")
    if out["assessment"]["primary_issue"] != "insufficient_evidence" and not out["evidence_refs"]:
        problems.append("CONCLUSION_WITHOUT_EVIDENCE")
    if out["assessment"]["primary_issue"] == "insufficient_evidence" and (
            fin["recommended_refund_brl"] > 0 or out["assessment"]["confidence"] > 0.5):
        problems.append("INSUFFICIENT_WITH_REFUND_OR_HIGH_CONFIDENCE")
    if not 0 <= out["assessment"]["confidence"] <= 1:
        problems.append("CONFIDENCE_OUT_OF_RANGE")
    referenced = set(run.case.get("referenced_order_ids") or [])
    if not set(out["affected_entities"]["order_ids"]) <= referenced:
        problems.append("ORDER_OUT_OF_SCOPE")
    sellers = set(out["affected_entities"]["seller_ids"])
    for party in out["root_cause_analysis"]["responsible_parties"]:
        party_id = party["party_id"]
        if party["party_type"] == "seller" and party_id and party_id not in sellers:
            problems.append("SELLER_NOT_IN_ENTITIES")
    return problems


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Coordinator → specialists → policy → verifier for one case.

    ``gateway.call`` raises ``GatewayError`` when a source stays unreachable after retries;
    the CLI then writes the ``insufficient_evidence`` fallback for the whole case.
    """
    run = CaseRun(case, gateway, trace)
    out = await coordinate(run)

    trace.emit(case_id=run.cid, event_type="task_assigned", actor="coordinator",
               target="verifier", decision_code="VERIFY_DRAFT")
    problems = verify(run, out)
    if problems:
        # Downgrade, never "fix" the draft: keep only refs really received in this case.
        received = [r for r in out["evidence_refs"] if r in run.ev.all_refs()]
        out = insufficient_evidence_output(run.cid, reason=f"VERIFIER_{problems[0]}",
                                           evidence_refs=received)
    trace.emit(case_id=run.cid, event_type="verification_completed", actor="verifier",
               decision_code="PASS" if not problems else f"DOWNGRADED_{problems[0]}"[:80],
               evidence_refs=out["evidence_refs"][:20],
               attributes={"primary_issue": out["assessment"]["primary_issue"],
                           "checks_failed": len(problems)})
    trace.emit(case_id=run.cid, event_type="handoff", actor="verifier", target="coordinator",
               decision_code="FINALIZE" if not problems else "FINALIZE_DOWNGRADED")
    return out
