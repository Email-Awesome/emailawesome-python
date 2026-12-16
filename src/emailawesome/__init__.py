"""Email Awesome Python SDK."""

from ._types import (
    BillingDebitTransaction,
    BulkValidationResult,
    Callback,
    EmailMetrics,
    ListExport,
    Validation,
    ValidationEmailMetrics,
    ValidationList,
    ValidationListDetails,
)
from ._version import __version__
from .account import AccountStatus, Subscription
from .callback import is_final, parse_callback
from .client import EmailAwesome
from .errors import (
    ApiError,
    AuthenticationError,
    BadRequestError,
    CallbackParseError,
    ConfigurationError,
    ConnectionError,
    DuplicateListUploadError,
    EmailAwesomeError,
    NotFoundError,
    RateLimitedError,
    ServerError,
    TimeoutError,
)
from .realtime import MxRecord, RealtimeResult

__all__ = [
    "AccountStatus",
    "ApiError",
    "AuthenticationError",
    "BadRequestError",
    "BillingDebitTransaction",
    "BulkValidationResult",
    "Callback",
    "CallbackParseError",
    "ConfigurationError",
    "ConnectionError",
    "DuplicateListUploadError",
    "EmailAwesome",
    "EmailAwesomeError",
    "EmailMetrics",
    "ListExport",
    "MxRecord",
    "NotFoundError",
    "RateLimitedError",
    "RealtimeResult",
    "ServerError",
    "Subscription",
    "TimeoutError",
    "Validation",
    "ValidationEmailMetrics",
    "ValidationList",
    "ValidationListDetails",
    "__version__",
    "is_final",
    "parse_callback",
]
