"""Digest-pinned exact-integer charge estimates and assessed evidence.

Schedules define estimates, not proof of current broker, exchange or statutory
terms. Assessed charges require a separately supplied qualified-evidence
verifier. All authoritative arithmetic in this module uses integer INR paise.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol

SCHEMA_VERSION = "broker-charge-schedule-v1"
ESTIMATED = "ESTIMATED"
ASSESSED = "ASSESSED"
SYNTHETIC_UNQUALIFIED = "SYNTHETIC_UNQUALIFIED"
QUALIFIED_BROKER_EVIDENCE = "QUALIFIED_BROKER_EVIDENCE"
MAX_INT64 = (1 << 63) - 1
MIN_INT64 = -(1 << 63)
CHARGE_TYPES = (
    "BROKERAGE",
    "STT",
    "EXCHANGE",
    "SEBI",
    "GST",
    "STAMP",
    "DP",
    "SLIPPAGE",
)
BROKER_CHARGE_TYPES = CHARGE_TYPES[:-1]
ROUNDING_MODES = frozenset(
    {"EXACT", "FLOOR", "HALF_UP", "NEAREST_RUPEE_HALF_UP"}
)
ROOT_KEYS = frozenset(
    {
        "schemaVersion",
        "scheduleId",
        "scheduleVersion",
        "scheduleDigest",
        "broker",
        "exchange",
        "segment",
        "product",
        "currency",
        "minorUnit",
        "effectiveFrom",
        "effectiveTo",
        "evidenceQualification",
        "sourceEvidence",
        "settlementSemantics",
        "rules",
    }
)
RULE_KEYS = frozenset(
    {
        "chargeType",
        "side",
        "basis",
        "baseChargeTypes",
        "rateNumerator",
        "rateDenominator",
        "minimumPaise",
        "maximumPaise",
        "rounding",
        "effectiveFrom",
        "effectiveTo",
        "evidenceIds",
    }
)
EVIDENCE_KEYS = frozenset(
    {
        "evidenceId",
        "sourceType",
        "sourceReference",
        "capturedAtUtc",
        "sourceSha256",
    }
)
SETTLEMENT_KEYS = frozenset({"dpAggregation", "dpEstimateOnly"})
ASSESSED_KEYS = frozenset(
    {
        "scheduleId",
        "scheduleVersion",
        "scheduleDigest",
        "rawEvidenceSha256",
        "lines",
    }
)
ASSESSED_LINE_KEYS = frozenset(
    {"chargeType", "amountPaise", "sourceEvidenceSha256"}
)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z"
)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")


class ChargeContractError(ValueError):
    """A charge contract, context, amount or digest failed closed."""


class QualifiedBrokerChargeEvidenceVerifier(Protocol):
    """External trust boundary for actual broker charge evidence."""

    def verify(
        self,
        schedule: ChargeSchedule,
        context: ChargeContext,
        evidence: Mapping[str, Any],
    ) -> bool:
        """Return True only for authenticated, qualified broker evidence."""


def _canonical(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ChargeContractError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ChargeContractError(f"non-standard JSON constant: {value}")


def _integer(value: object, field: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ChargeContractError(f"{field} must be an exact integer")
    if value < minimum or value > MAX_INT64:
        raise ChargeContractError(
            f"{field} is outside its signed 64-bit domain"
        )
    return value


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ChargeContractError(f"{field} must be non-empty trimmed text")
    if len(value) > 4096 or not value.isascii():
        raise ChargeContractError(f"{field} must be bounded printable ASCII")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise ChargeContractError(f"{field} must be printable ASCII")
    return value


def _token(value: object, field: str) -> str:
    text = _text(value, field)
    if _TOKEN.fullmatch(text) is None:
        raise ChargeContractError(f"{field} is not a bounded identity token")
    return text


def _sha256(value: object, field: str) -> str:
    text = _text(value, field)
    if _SHA256.fullmatch(text) is None:
        raise ChargeContractError(f"{field} must be lowercase SHA-256")
    return text


def _day(value: object, field: str) -> date:
    text = _text(value, field)
    if _DATE.fullmatch(text) is None:
        raise ChargeContractError(f"{field} must be an ISO calendar date")
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ChargeContractError(
            f"{field} is not a valid calendar date"
        ) from exc


def _timestamp(value: object, field: str) -> str:
    text = _text(value, field)
    if _TIMESTAMP.fullmatch(text) is None:
        raise ChargeContractError(f"{field} must be an RFC 3339 UTC second")
    try:
        parsed = datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise ChargeContractError(f"{field} is invalid") from exc
    if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != text:
        raise ChargeContractError(f"{field} is not canonical")
    return text


def _checked_add(left: int, right: int) -> int:
    result = left + right
    if result < MIN_INT64 or result > MAX_INT64:
        raise ChargeContractError("signed 64-bit charge addition overflow")
    return result


def _checked_multiply(left: int, right: int) -> int:
    result = left * right
    if result < MIN_INT64 or result > MAX_INT64:
        raise ChargeContractError(
            "signed 64-bit charge multiplication overflow"
        )
    return result


def _rounded_amount(base: int, rule: Mapping[str, Any]) -> int:
    numerator = rule["rateNumerator"]
    denominator = rule["rateDenominator"]
    product = _checked_multiply(base, numerator)
    quotient, remainder = divmod(product, denominator)
    rounding = rule["rounding"]
    if rounding == "EXACT":
        if remainder:
            raise ChargeContractError("EXACT charge rate produced a fraction")
    elif rounding == "HALF_UP":
        if remainder * 2 >= denominator:
            quotient = _checked_add(quotient, 1)
    elif rounding == "NEAREST_RUPEE_HALF_UP":
        rupees, paise = divmod(quotient, 100)
        if paise >= 50:
            rupees = _checked_add(rupees, 1)
        quotient = _checked_multiply(rupees, 100)
    elif rounding != "FLOOR":
        raise ChargeContractError("unsupported charge rounding")
    quotient = max(quotient, rule["minimumPaise"])
    quotient = min(quotient, rule["maximumPaise"])
    return _integer(quotient, "rounded charge")


def _document_without_digest(document: Mapping[str, Any]) -> dict:
    body = dict(document)
    body.pop("scheduleDigest", None)
    return body


def schedule_digest(document: Mapping[str, Any]) -> str:
    """Return the canonical schedule digest excluding its digest member."""
    try:
        encoded = _canonical(_document_without_digest(document)).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ChargeContractError("schedule is not canonical JSON") from exc
    return hashlib.sha256(encoded).hexdigest()


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType(
            {key: _freeze(item) for key, item in value.items()}
        )
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def dp_settlement_key(context: ChargeContext) -> str:
    """Return the unambiguous DP aggregation key for a selling context."""
    if not isinstance(context, ChargeContext):
        raise ChargeContractError("context must be a ChargeContext")
    return f"{context.settlement_date.isoformat()}|{context.instrument_id}"


@dataclass(frozen=True, slots=True)
class ChargeContext:
    """One exact turnover and settlement context for a delivery transaction."""

    broker: str
    exchange: str
    segment: str
    product: str
    side: str
    trade_date: date
    turnover_paise: int
    instrument_id: str
    settlement_date: date | None = None
    dp_already_charged: bool = False

    def __post_init__(self) -> None:
        for name in (
            "broker",
            "exchange",
            "segment",
            "product",
            "instrument_id",
        ):
            _token(getattr(self, name), name)
        if self.side not in {"BUY", "SELL"}:
            raise ChargeContractError("side must be BUY or SELL")
        if isinstance(self.trade_date, datetime) or not isinstance(
            self.trade_date, date
        ):
            raise ChargeContractError("trade_date must be a calendar date")
        settlement = self.settlement_date or self.trade_date
        if isinstance(settlement, datetime) or not isinstance(settlement, date):
            raise ChargeContractError("settlement_date must be a calendar date")
        if settlement < self.trade_date:
            raise ChargeContractError(
                "settlement_date cannot precede trade_date"
            )
        object.__setattr__(self, "settlement_date", settlement)
        _integer(self.turnover_paise, "turnover_paise")
        if not isinstance(self.dp_already_charged, bool):
            raise ChargeContractError("dp_already_charged must be Boolean")


@dataclass(frozen=True, slots=True)
class ChargeBreakdown:
    """Integer-paise components bound to one schedule and evidence status."""

    components_paise: Mapping[str, int]
    total_paise: int
    status: str
    schedule_id: str
    schedule_version: int
    schedule_digest: str
    settlement_key: str | None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "components_paise", _freeze(dict(self.components_paise))
        )

    def amount(self, charge_type: str) -> int:
        """Return one component, defaulting an inapplicable charge to zero."""
        return self.components_paise.get(charge_type, 0)

    @property
    def broker_total_paise(self) -> int:
        """Return broker-evidence charge types excluding estimated slippage."""
        result = 0
        for charge_type in BROKER_CHARGE_TYPES:
            result = _checked_add(result, self.amount(charge_type))
        return result

    def as_dict(self) -> dict:
        """Return a canonical-JSON-compatible charge record."""
        return {
            "componentsPaise": dict(sorted(self.components_paise.items())),
            "scheduleDigest": self.schedule_digest,
            "scheduleId": self.schedule_id,
            "scheduleVersion": self.schedule_version,
            "settlementKey": self.settlement_key,
            "status": self.status,
            "totalPaise": self.total_paise,
        }


@dataclass(frozen=True, slots=True)
class ChargeSchedule:
    """Validated immutable charge definitions and their canonical document."""

    document: Mapping[str, Any]
    digest: str

    def __post_init__(self) -> None:
        _validate_schedule(self.document)
        actual = schedule_digest(self.document)
        if self.digest != actual or self.document["scheduleDigest"] != actual:
            raise ChargeContractError(
                "embedded charge schedule digest mismatch"
            )
        object.__setattr__(self, "document", _freeze(self.document))

    @property
    def schedule_id(self) -> str:
        return self.document["scheduleId"]

    @property
    def schedule_version(self) -> int:
        return self.document["scheduleVersion"]

    @property
    def synthetic(self) -> bool:
        return self.document["evidenceQualification"] == SYNTHETIC_UNQUALIFIED

    def _bind(
        self,
        context: ChargeContext,
        expected_schedule_version: int,
        expected_schedule_digest: str,
    ) -> dict[str, Mapping[str, Any]]:
        if not isinstance(context, ChargeContext):
            raise ChargeContractError("context must be a ChargeContext")
        expected_version = _integer(
            expected_schedule_version, "expected_schedule_version", minimum=1
        )
        expected_digest = _sha256(
            expected_schedule_digest, "expected_schedule_digest"
        )
        if expected_version != self.schedule_version:
            raise ChargeContractError("charge schedule version mismatch")
        if expected_digest != self.digest:
            raise ChargeContractError("charge schedule digest mismatch")
        for name in ("broker", "exchange", "segment", "product"):
            if getattr(context, name) != self.document[name]:
                raise ChargeContractError(f"unsupported charge context {name}")
        trade_day = context.trade_date.isoformat()
        if (
            not self.document["effectiveFrom"]
            <= trade_day
            <= self.document["effectiveTo"]
        ):
            raise ChargeContractError(
                "trade_date is outside schedule effectiveness"
            )
        return {rule["chargeType"]: rule for rule in self.document["rules"]}

    def estimate(
        self,
        context: ChargeContext,
        *,
        expected_schedule_version: int,
        expected_schedule_digest: str,
    ) -> ChargeBreakdown:
        """Calculate an exact estimate or raise without returning partial money."""
        rules = self._bind(
            context, expected_schedule_version, expected_schedule_digest
        )
        values = {charge_type: 0 for charge_type in CHARGE_TYPES}
        settlement_key = None
        trade_day = context.trade_date.isoformat()
        for charge_type in CHARGE_TYPES:
            rule = rules[charge_type]
            if rule["side"] not in {"BOTH", context.side}:
                continue
            if not rule["effectiveFrom"] <= trade_day <= rule["effectiveTo"]:
                raise ChargeContractError(
                    f"{charge_type} has no effective rule"
                )
            if context.turnover_paise == 0:
                continue
            if charge_type == "DP":
                if context.side != "SELL" or context.dp_already_charged:
                    continue
                settlement_key = dp_settlement_key(context)
                base = 1
            elif charge_type == "GST":
                base = 0
                for base_type in rule["baseChargeTypes"]:
                    base = _checked_add(base, values[base_type])
            else:
                base = context.turnover_paise
            values[charge_type] = _rounded_amount(base, rule)
        total = 0
        for charge_type in CHARGE_TYPES:
            total = _checked_add(total, values[charge_type])
        return ChargeBreakdown(
            components_paise=values,
            total_paise=total,
            status=ESTIMATED,
            schedule_id=self.schedule_id,
            schedule_version=self.schedule_version,
            schedule_digest=self.digest,
            settlement_key=settlement_key,
        )


def _validate_schedule(document: Mapping[str, Any]) -> None:
    if not isinstance(document, Mapping) or set(document) != ROOT_KEYS:
        raise ChargeContractError(
            "charge schedule members are incomplete or unknown"
        )
    if document["schemaVersion"] != SCHEMA_VERSION:
        raise ChargeContractError("unsupported charge schema version")
    _token(document["scheduleId"], "scheduleId")
    _integer(document["scheduleVersion"], "scheduleVersion", minimum=1)
    for name in ("broker", "exchange", "segment", "product"):
        _token(document[name], name)
    if (
        document["broker"] != "UPSTOX"
        or document["exchange"] != "NSE"
        or document["segment"] != "CASH_EQUITY"
        or document["product"] != "DELIVERY"
    ):
        raise ChargeContractError(
            "only Upstox NSE cash-equity delivery is defined"
        )
    if document["currency"] != "INR" or document["minorUnit"] != "PAISE":
        raise ChargeContractError(
            "charge schedule must denominate integer INR paise"
        )
    effective_from = _day(document["effectiveFrom"], "effectiveFrom")
    effective_to = _day(document["effectiveTo"], "effectiveTo")
    if effective_from > effective_to:
        raise ChargeContractError(
            "charge schedule effective interval is reversed"
        )
    qualification = document["evidenceQualification"]
    if qualification not in {SYNTHETIC_UNQUALIFIED, QUALIFIED_BROKER_EVIDENCE}:
        raise ChargeContractError("unknown charge evidence qualification")
    evidence = document["sourceEvidence"]
    if not isinstance(evidence, list) or not evidence:
        raise ChargeContractError("sourceEvidence must be a non-empty array")
    evidence_ids: set[str] = set()
    for item in evidence:
        if not isinstance(item, Mapping) or set(item) != EVIDENCE_KEYS:
            raise ChargeContractError("source evidence members are invalid")
        evidence_id = _token(item["evidenceId"], "evidenceId")
        if evidence_id in evidence_ids:
            raise ChargeContractError("duplicate source evidence identity")
        evidence_ids.add(evidence_id)
        expected_type = (
            "SYNTHETIC_FIXTURE"
            if qualification == SYNTHETIC_UNQUALIFIED
            else "QUALIFIED_BROKER_CHARGE_EVIDENCE"
        )
        if item["sourceType"] != expected_type:
            raise ChargeContractError(
                "source evidence type does not match qualification"
            )
        _text(item["sourceReference"], "sourceReference")
        _timestamp(item["capturedAtUtc"], "capturedAtUtc")
        _sha256(item["sourceSha256"], "sourceSha256")
    settlement = document["settlementSemantics"]
    if (
        not isinstance(settlement, Mapping)
        or set(settlement) != SETTLEMENT_KEYS
    ):
        raise ChargeContractError("settlement semantics members are invalid")
    if (
        settlement["dpAggregation"]
        != "FIRST_SELL_PER_SETTLEMENT_DATE_AND_INSTRUMENT"
    ):
        raise ChargeContractError("unsupported DP settlement aggregation")
    if not isinstance(settlement["dpEstimateOnly"], bool):
        raise ChargeContractError("dpEstimateOnly must be Boolean")
    if (
        qualification == SYNTHETIC_UNQUALIFIED
        and not settlement["dpEstimateOnly"]
    ):
        raise ChargeContractError(
            "synthetic DP definitions must remain estimate-only"
        )
    rules = document["rules"]
    if not isinstance(rules, list) or len(rules) != len(CHARGE_TYPES):
        raise ChargeContractError(
            "rules must define every supported charge exactly once"
        )
    seen: set[str] = set()
    for rule in rules:
        if not isinstance(rule, Mapping) or set(rule) != RULE_KEYS:
            raise ChargeContractError(
                "charge rule members are incomplete or unknown"
            )
        charge_type = rule["chargeType"]
        if charge_type not in CHARGE_TYPES or charge_type in seen:
            raise ChargeContractError(
                "charge type is unsupported or duplicated"
            )
        seen.add(charge_type)
        if rule["side"] not in {"BUY", "SELL", "BOTH"}:
            raise ChargeContractError("charge rule side is invalid")
        expected_basis = "CHARGE_SUM" if charge_type == "GST" else "TURNOVER"
        if charge_type == "DP":
            expected_basis = "SETTLEMENT_EVENT"
        if rule["basis"] != expected_basis:
            raise ChargeContractError(f"{charge_type} basis is invalid")
        base_types = rule["baseChargeTypes"]
        if charge_type == "GST":
            allowed_bases = {"BROKERAGE", "STT", "EXCHANGE", "SEBI"}
            if (
                not isinstance(base_types, list)
                or not base_types
                or len(set(base_types)) != len(base_types)
                or any(item not in allowed_bases for item in base_types)
            ):
                raise ChargeContractError("GST baseChargeTypes is invalid")
        elif base_types != []:
            raise ChargeContractError("baseChargeTypes is only valid for GST")
        _integer(rule["rateNumerator"], "rateNumerator")
        _integer(rule["rateDenominator"], "rateDenominator", minimum=1)
        minimum = _integer(rule["minimumPaise"], "minimumPaise")
        maximum = _integer(rule["maximumPaise"], "maximumPaise")
        if minimum > maximum:
            raise ChargeContractError("charge minimum exceeds maximum")
        if rule["rounding"] not in ROUNDING_MODES:
            raise ChargeContractError("unsupported rounding mode")
        rule_from = _day(rule["effectiveFrom"], "rule effectiveFrom")
        rule_to = _day(rule["effectiveTo"], "rule effectiveTo")
        if (
            rule_from < effective_from
            or rule_to > effective_to
            or rule_from > rule_to
        ):
            raise ChargeContractError(
                "rule effectiveness is outside the schedule"
            )
        ids = rule["evidenceIds"]
        if (
            not isinstance(ids, list)
            or not ids
            or len(set(ids)) != len(ids)
            or any(item not in evidence_ids for item in ids)
        ):
            raise ChargeContractError("rule evidence references are invalid")
        if charge_type == "STT" and rule["rounding"] != "NEAREST_RUPEE_HALF_UP":
            raise ChargeContractError(
                "STT requires nearest-rupee half-up rounding"
            )
        if charge_type == "DP" and rule["side"] != "SELL":
            raise ChargeContractError(
                "DP estimates apply only to SELL settlement"
            )
        if charge_type == "STAMP" and rule["side"] != "BUY":
            raise ChargeContractError("stamp duty applies only to BUY")
    if seen != set(CHARGE_TYPES):
        raise ChargeContractError("charge type set is incomplete")


def load_charge_schedule(
    source: str | Path | Mapping[str, Any],
    *,
    expected_schedule_digest: str | None = None,
) -> ChargeSchedule:
    """Parse, authenticate and validate one versioned charge schedule."""
    if isinstance(source, Mapping):
        document = dict(source)
    else:
        try:
            text = Path(source).read_text(encoding="utf-8")
        except (OSError, UnicodeError, TypeError) as exc:
            raise ChargeContractError("cannot read charge schedule") from exc
        try:
            document = json.loads(
                text,
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_constant,
            )
        except (json.JSONDecodeError, ChargeContractError) as exc:
            raise ChargeContractError(
                "charge schedule is not strict JSON"
            ) from exc
    _validate_schedule(document)
    embedded = _sha256(document["scheduleDigest"], "scheduleDigest")
    actual = schedule_digest(document)
    if embedded != actual:
        raise ChargeContractError("embedded charge schedule digest mismatch")
    if expected_schedule_digest is not None:
        expected = _sha256(expected_schedule_digest, "expected_schedule_digest")
        if expected != actual:
            raise ChargeContractError("pinned charge schedule digest mismatch")
    return ChargeSchedule(document=document, digest=actual)


def assess_broker_charges(
    schedule: ChargeSchedule,
    context: ChargeContext,
    evidence: Mapping[str, Any],
    *,
    expected_schedule_version: int,
    expected_schedule_digest: str,
    verifier: QualifiedBrokerChargeEvidenceVerifier,
) -> ChargeBreakdown:
    """Accept assessed amounts only after qualified external verification."""
    if not isinstance(schedule, ChargeSchedule):
        raise ChargeContractError("schedule must be a ChargeSchedule")
    rules = schedule._bind(
        context, expected_schedule_version, expected_schedule_digest
    )
    if schedule.synthetic:
        raise ChargeContractError(
            "synthetic schedules cannot create assessed charges"
        )
    if not isinstance(evidence, Mapping) or set(evidence) != ASSESSED_KEYS:
        raise ChargeContractError("assessed evidence members are invalid")
    if evidence["scheduleId"] != schedule.schedule_id:
        raise ChargeContractError("assessed evidence schedule ID mismatch")
    if evidence["scheduleVersion"] != schedule.schedule_version:
        raise ChargeContractError("assessed evidence schedule version mismatch")
    if evidence["scheduleDigest"] != schedule.digest:
        raise ChargeContractError("assessed evidence schedule digest mismatch")
    raw_digest = _sha256(evidence["rawEvidenceSha256"], "rawEvidenceSha256")
    lines = evidence["lines"]
    if not isinstance(lines, list) or len(lines) != len(BROKER_CHARGE_TYPES):
        raise ChargeContractError(
            "assessed evidence must define every broker charge"
        )
    values = {charge_type: 0 for charge_type in CHARGE_TYPES}
    seen: set[str] = set()
    for line in lines:
        if not isinstance(line, Mapping) or set(line) != ASSESSED_LINE_KEYS:
            raise ChargeContractError(
                "assessed evidence line members are invalid"
            )
        charge_type = line["chargeType"]
        if charge_type not in BROKER_CHARGE_TYPES or charge_type in seen:
            raise ChargeContractError(
                "assessed charge type is unsupported or repeated"
            )
        seen.add(charge_type)
        if (
            _sha256(line["sourceEvidenceSha256"], "sourceEvidenceSha256")
            != raw_digest
        ):
            raise ChargeContractError(
                "assessed line is not bound to raw evidence"
            )
        amount = _integer(line["amountPaise"], "assessed amountPaise")
        rule = rules[charge_type]
        if rule["side"] not in {"BOTH", context.side} and amount != 0:
            raise ChargeContractError(
                "assessed charge has an inapplicable side"
            )
        if charge_type == "DP" and amount and context.dp_already_charged:
            raise ChargeContractError(
                "assessed DP settlement was already charged"
            )
        values[charge_type] = amount
    if seen != set(BROKER_CHARGE_TYPES):
        raise ChargeContractError("assessed broker charge set is incomplete")
    try:
        verified = verifier.verify(schedule, context, evidence) is True
    except Exception as exc:
        raise ChargeContractError(
            "qualified broker evidence verification failed"
        ) from exc
    if not verified:
        raise ChargeContractError(
            "qualified broker evidence verification failed"
        )
    total = 0
    for charge_type in CHARGE_TYPES:
        total = _checked_add(total, values[charge_type])
    return ChargeBreakdown(
        components_paise=values,
        total_paise=total,
        status=ASSESSED,
        schedule_id=schedule.schedule_id,
        schedule_version=schedule.schedule_version,
        schedule_digest=schedule.digest,
        settlement_key=dp_settlement_key(context) if values["DP"] else None,
    )
