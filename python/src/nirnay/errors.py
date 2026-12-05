"""Typed failures shared by the domain and infrastructure boundaries."""

from __future__ import annotations


class NirnayError(Exception):
    """Base class for expected platform failures."""


class ValidationError(NirnayError):
    """An external or domain value violates a declared contract."""


class IntegrityError(NirnayError):
    """Persisted or received evidence failed an integrity check."""


class DurabilityError(NirnayError):
    """A write may or may not have committed; the writer must be reopened."""


class WriterLocked(NirnayError):
    """Another local process owns the exclusive writer lock."""


class WriterPoisoned(NirnayError):
    """The writer encountered an uncertain commit and refuses more writes."""


class FencingError(NirnayError):
    """The supplied local writer token is stale, unknown, or mismatched."""


class IdempotencyConflict(NirnayError):
    """An idempotency identity was reused for different content."""


class IllegalTransition(NirnayError):
    """A state transition is not allowed by the domain state machine."""


class AdmissionBlocked(NirnayError):
    """An external evidence/governance gate has not admitted the operation."""


class OrderRouteDisabled(NirnayError):
    """Broker order writes are unavailable in this migration."""


class AdapterUnavailable(NirnayError):
    """An adapter cannot provide the requested capability."""
