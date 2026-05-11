"""
Shared async OpenAI client for AI-powered features with retry logic and rate limiting.
Implements exponential backoff, circuit breaker, and graceful degradation.
"""

import httpx
import asyncio
import time
from enum import Enum
from openai import AsyncOpenAI, APIError, RateLimitError as OpenAIRateLimitError
from app.core.config import get_settings
from app.core.exceptions import AIParsingError, RateLimitError
from app.core.logging import get_logger

logger = get_logger(__name__)

_client: AsyncOpenAI | None = None
_rate_limit_state = {
    "quota_exceeded_until": 0.0,  # Unix timestamp
    "consecutive_errors": 0,
    "last_error_time": 0.0,
}


class CircuitBreakerState(Enum):
    """Circuit breaker states for managing API quota exhaustion."""
    CLOSED = "closed"  # Normal operation
    OPEN = "open"      # Quota exceeded, rejecting all requests
    HALF_OPEN = "half_open"  # Testing if quota is recovered


def _check_circuit_breaker() -> None:
    """Check if circuit breaker is open (quota exceeded)."""
    current_time = time.time()
    quota_timeout = _rate_limit_state["quota_exceeded_until"]
    
    if current_time < quota_timeout:
        remaining = quota_timeout - current_time
        raise RateLimitError(
            f"OpenAI quota exceeded. Service will retry in {int(remaining)}s. "
            f"Check your OpenAI plan and billing at https://platform.openai.com/account/billing/overview",
            details={"retry_after": int(remaining + 1)}
        )


def _handle_quota_exceeded() -> None:
    """Mark OpenAI quota as exceeded, preventing new requests for 60 seconds."""
    _rate_limit_state["quota_exceeded_until"] = time.time() + 60
    _rate_limit_state["consecutive_errors"] += 1
    logger.warning("openai_quota_exceeded_circuit_breaker_activated", timeout_seconds=60)


def _reset_rate_limit_state() -> None:
    """Reset rate limit state on successful request."""
    _rate_limit_state["consecutive_errors"] = 0


def get_openai_client() -> AsyncOpenAI:
    """Get or create shared AsyncOpenAI client with retry configuration."""
    global _client
    if _client is None:
        settings = get_settings()
        if not settings.openai_api_key:
            raise AIParsingError("OpenAI API key not configured")
        t = settings.openai_timeout_seconds
        timeout = httpx.Timeout(t, connect=min(30.0, t))
        _client = AsyncOpenAI(
            api_key=settings.openai_api_key,
            max_retries=3,  # Exponential backoff: 1s, 2s, 4s
            timeout=timeout,
        )
        logger.info("openai_client_initialized", timeout_seconds=t, max_retries=3)
    return _client


async def call_openai_with_retry(coro, operation_name: str = "openai_call"):
    """
    Wrap OpenAI API calls with circuit breaker and better error messages.
    
    Args:
        coro: The coroutine to execute (e.g., client.chat.completions.create())
        operation_name: Name of the operation for logging
    
    Returns:
        The API response
        
    Raises:
        RateLimitError: If quota is exceeded or rate limited
        AIParsingError: If API call fails
    """
    # Check circuit breaker before making request
    _check_circuit_breaker()
    
    try:
        result = await coro
        _reset_rate_limit_state()
        return result
    except OpenAIRateLimitError as e:
        # Rate limited - quota exceeded
        _handle_quota_exceeded()
        raise RateLimitError(
            "OpenAI quota exceeded or rate limited. Check your billing and usage at "
            "https://platform.openai.com/account/billing/overview",
            details={"original_error": str(e)}
        ) from e
    except APIError as e:
        # Other API errors (auth, model not found, etc)
        error_msg = str(e)
        if "insufficient_quota" in error_msg or "quota" in error_msg.lower():
            _handle_quota_exceeded()
            raise RateLimitError(
                "OpenAI account has insufficient quota. Please check your plan and billing at "
                "https://platform.openai.com/account/billing/overview",
                details={"original_error": error_msg}
            ) from e
        else:
            _rate_limit_state["consecutive_errors"] += 1
            logger.warning(f"{operation_name}_api_error", error=error_msg)
            raise AIParsingError(f"OpenAI API error: {error_msg}") from e
    except httpx.HTTPStatusError as e:
        # HTTP errors (429, 500, 503, etc)
        status = e.response.status_code
        error_msg = str(e)
        
        if status == 429:
            # Rate limited
            _handle_quota_exceeded()
            raise RateLimitError(
                "OpenAI rate limited (429). Service is busy, will retry soon.",
                details={"status_code": status, "retry_after": 60}
            ) from e
        elif status in (500, 502, 503, 504):
            # Server error - transient, will auto-retry
            _rate_limit_state["consecutive_errors"] += 1
            logger.warning(f"{operation_name}_http_error", status=status, error=error_msg)
            raise AIParsingError(f"OpenAI server error ({status}). Please try again soon.") from e
        else:
            # Other HTTP errors
            raise AIParsingError(f"OpenAI HTTP error {status}: {error_msg}") from e
    except asyncio.TimeoutError as e:
        # Timeout - might be quota issue
        _rate_limit_state["consecutive_errors"] += 1
        logger.warning(f"{operation_name}_timeout")
        raise AIParsingError(
            "OpenAI request timed out. Service may be overloaded. Please try again soon."
        ) from e
    except Exception as e:
        # Unexpected error
        _rate_limit_state["consecutive_errors"] += 1
        logger.exception(f"{operation_name}_unexpected_error", error=str(e))
        raise AIParsingError(f"Unexpected error during OpenAI call: {str(e)}") from e
