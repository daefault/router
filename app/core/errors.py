from __future__ import annotations

from enum import StrEnum


class ErrorCode(StrEnum):
    INVALID_REQUEST = "INVALID_REQUEST"
    UNAUTHORIZED = "UNAUTHORIZED"
    NOT_FOUND = "NOT_FOUND"
    CONFLICT = "CONFLICT"
    RESULT_EXPIRED = "RESULT_EXPIRED"
    PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
    RATE_LIMITED = "RATE_LIMITED"
    SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"

    DLP_POLICY = "DLP_POLICY"

    DLP_UNAVAILABLE = "DLP_UNAVAILABLE"
    DLP_INVALID_RESPONSE = "DLP_INVALID_RESPONSE"
    DLP_TIMEOUT = "DLP_TIMEOUT"
    DLP_EXPIRED = "DLP_EXPIRED"
    CONTEXT_UNSAFE = "CONTEXT_UNSAFE"
    MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
    MODEL_FORBIDDEN = "MODEL_FORBIDDEN"
    UNSUPPORTED_CAPABILITY = "UNSUPPORTED_CAPABILITY"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    PROVIDER_TIMEOUT = "PROVIDER_TIMEOUT"
    PROVIDER_ERROR = "PROVIDER_ERROR"
    UNKNOWN_OUTCOME = "UNKNOWN_OUTCOME"
    TIMEOUT = "TIMEOUT"
    INTERNAL_ERROR = "INTERNAL_ERROR"


SAFE_MESSAGES: dict[str, str] = {
    ErrorCode.INVALID_REQUEST: "Invalid request payload",
    ErrorCode.UNAUTHORIZED: "Authentication required",
    ErrorCode.NOT_FOUND: "Request not found",
    ErrorCode.CONFLICT: "Request ID conflict with different payload",
    ErrorCode.RESULT_EXPIRED: "Operation result has expired",
    ErrorCode.PAYLOAD_TOO_LARGE: "Request exceeds configured size limits",
    ErrorCode.RATE_LIMITED: "Queue or rate limit exceeded",
    ErrorCode.SERVICE_UNAVAILABLE: "Service temporarily unavailable",
    ErrorCode.DLP_POLICY: "Request blocked by security policy",
    ErrorCode.DLP_UNAVAILABLE: "Request could not be processed",
    ErrorCode.DLP_INVALID_RESPONSE: "Security verification returned an invalid response",
    ErrorCode.DLP_TIMEOUT: "Security verification timed out",
    ErrorCode.DLP_EXPIRED: "Security verification expired before dispatch",
    ErrorCode.CONTEXT_UNSAFE: "Request context failed safety checks",
    ErrorCode.MODEL_UNAVAILABLE: "Requested model is unavailable",
    ErrorCode.MODEL_FORBIDDEN: "Requested model is not permitted",
    ErrorCode.UNSUPPORTED_CAPABILITY: "Model does not support requested parameters or context size",
    ErrorCode.BUDGET_EXCEEDED: "Insufficient budget",
    ErrorCode.PROVIDER_TIMEOUT: "Model provider timed out",
    ErrorCode.PROVIDER_ERROR: "Model provider returned an error",
    ErrorCode.UNKNOWN_OUTCOME: "Model execution outcome is unknown",
    ErrorCode.TIMEOUT: "Operation deadline exceeded",
    ErrorCode.INTERNAL_ERROR: "Internal processing error",
}


def safe_message_for(code: str) -> str:
    return SAFE_MESSAGES.get(code, SAFE_MESSAGES[ErrorCode.INTERNAL_ERROR])
