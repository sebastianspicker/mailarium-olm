"""Exceptions raised by the compact EWS transport."""

# The only codes that blame one item or attachment. Everything else may be the server's state, and an item skipped
# for that would be lost, because the folder cursor moves on.
ITEM_CODES = frozenset(
    {
        "ErrorCannotOpenFileAttachment",
        "ErrorContentConversionFailed",
        "ErrorCorruptData",
        "ErrorItemCorrupt",
        "ErrorItemNotFound",
        "ErrorMimeContentConversionFailed",
        "ErrorUnsupportedMimeConversion",
    }
)
# Codes that make further requests in this run pointless; any other code fails only the folder it came from.
REQUEST_WIDE_CODES = frozenset(
    {
        "ErrorInternalServerTransientError",
        "ErrorInvalidRequest",
        "ErrorInvalidServerVersion",
        "ErrorMailboxMoveInProgress",
        "ErrorMailboxStoreUnavailable",
        "ErrorSchemaValidation",
        "ErrorServerBusy",
        "ErrorTimeoutExpired",
        "SOAPFault",
    }
)


class EWSError(Exception):
    """Base class for EWS transport failures."""


class EWSConfigurationError(EWSError):
    """Raised for unsafe or incomplete local configuration."""


class EWSAuthenticationError(EWSError):
    """Raised when Exchange rejects authentication."""


class EWSHTTPError(EWSError):
    """Carry a bounded non-success HTTP response to the SOAP parser without logging its body."""

    def __init__(self, status_code: int, body: bytes) -> None:
        super().__init__(f"EWS HTTP {status_code}")
        self.status_code = status_code
        self.body = bytes(body)


class EWSFaultError(EWSError):
    """A SOAP fault or non-success EWS response."""

    def __init__(self, code: str, message: str, *, http_status: int | None = None, fault_code: str = "") -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.http_status = http_status
        self.fault_code = fault_code


class EWSValidationError(EWSError):
    """Raised before a malformed or unsafe SOAP request is sent."""


class EWSResponseTooLargeError(EWSValidationError):
    """Exchange answered, but the response exceeds the local size limit; a write may already have happened."""


class EWSDraftCorrelatedError(EWSError):
    """SendItem failed after the draft was tagged for its proposal, so the draft's change key has moved on."""

    def __init__(self, message: str, *, change_key: str = "") -> None:
        super().__init__(message)
        self.change_key = change_key
