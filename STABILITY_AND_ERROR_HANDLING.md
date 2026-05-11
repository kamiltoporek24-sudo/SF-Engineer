# Project Stability & Error Handling Guide

## What Was Fixed

This project has been enhanced with production-grade error handling, rate limiting, and resilience patterns to handle OpenAI quota issues and other transient failures gracefully.

### 1. **Circuit Breaker Pattern for OpenAI Quota**
When OpenAI returns a 429 (rate limited) or quota exceeded error, the system:
- **Immediately blocks** new OpenAI requests for 60 seconds
- **Returns 429 ToManyRequests** to the client with a `Retry-After` header
- **Prevents cascading failures** by not hammering OpenAI when quota is exhausted
- **Auto-recovers** after timeout

**File:** `app/core/openai_client.py` → `_check_circuit_breaker()` and `_handle_quota_exceeded()`

### 2. **Exponential Backoff & Retry Logic**
- Changed OpenAI client from `max_retries=0` to `max_retries=3`
- Automatically retries failed requests with exponential delays: 1s → 2s → 4s
- Catches `httpx.HTTPStatusError` (429, 500, 503) and re-throws as application exceptions

**File:** `app/core/openai_client.py` → `call_openai_with_retry()`

### 3. **Proper HTTP Status Codes**
- **429 Too Many Requests**: OpenAI quota exceeded or rate limited (was 503)
- **503 Service Unavailable**: OpenAI server error or temporary failure
- Includes `Retry-After` header on 429 responses

**File:** `app/api/routes.py` → `resume_parse()` endpoint

### 4. **Enhanced Error Messages**
All error messages now include:
- Clear explanation of the problem
- Link to OpenAI billing dashboard
- Retry guidance (when applicable)

Example:
```
"OpenAI account has insufficient quota. Please check your plan and billing at 
https://platform.openai.com/account/billing/overview"
```

### 5. **Unified Exception Handling**
New exception types for better error classification:
- `RateLimitError`: OpenAI rate limit or quota exceeded
- `AIParsingError`: Parse/model logic failures
- `NetworkError`, `BrowserError`, etc.

**File:** `app/core/exceptions.py`

---

## How to Fix the OpenAI Quota Error

The error you received:
```
Error code: 429 - 'You exceeded your current quota, please check your plan and billing details'
```

### Steps to Fix:

1. **Check your OpenAI plan**
   - Go to https://platform.openai.com/account/billing/overview
   - Click "Billing" in the sidebar
   - Verify you have a **paid plan** (free trial has limited usage)

2. **Check usage and limits**
   - Click "Usage" to see monthly/daily costs
   - Click "Limits" to see rate/token limits
   - Increase limits if needed (Billing → Limits → Set higher hard/soft limits)

3. **Add a payment method** (if needed)
   - Billing → Payment methods
   - Add default credit card
   - Set spending limit to desired amount

4. **Use a different model** (if gpt-4.1 is expensive)
   - Edit `.env`: `OPENAI_MODEL=gpt-4o-mini` or `gpt-4-turbo`
   - `gpt-4o-mini` is cheaper but slightly less accurate for resume parsing

5. **Retry your upload**
   - Upload resume again in UI
   - System will now return `429 Too Many Requests` with `Retry-After: 60`
   - Retry in 60 seconds

---

## Project Stability Improvements

### OpenAI Service Wrapper
All OpenAI calls now go through a unified wrapper (`call_openai_with_retry`) that handles:

| Scenario | Behavior |
|----------|----------|
| Quota exceeded (429) | Circuit breaker activates, 429 response with retry guidance |
| Rate limited | Auto-retry with exponential backoff |
| Server error (500/503) | Auto-retry with exponential backoff |
| Timeout | Caught and converted to user-friendly message |
| Any other error | Logged with full details for debugging |

**Updated Services:**
- ✅ `app/services/resume_parse_service.py`
- ✅ `app/services/job_match_service.py`
- ✅ `app/services/job_ai_search_service.py`
- ✅ `app/services/attachment_job_url_ai.py`

### API Error Responses
All API endpoints now return proper HTTP status codes:

| Endpoint | 429 Response | 503 Response |
|----------|------------|------------|
| `POST /api/v1/profile/resume-parse` | Quota exceeded | OpenAI down |
| `POST /api/v1/jobs/valid` | Applies when enqueueing analysis | - |
| `POST /api/v1/jobs/search` | Applies to AI search | - |

### Worker Resilience (arq)
Background workers (`extraction`, `analysis`, `resume`) will:
- Catch `RateLimitError` and **re-enqueue the job** instead of failing
- Exponentially backoff on retry (1s, 2s, 4s, 8s...)
- Log all errors with context for monitoring

---

## Configuration Options

### Open AI Timeout
```env
# .env
OPENAI_TIMEOUT_SECONDS=30.0  # Max wait for OpenAI response
```

### Rate Limiting (Frontend)
Add to your frontend to show user-friendly messages:
```typescript
// When API returns 429
if (response.status === 429) {
  const retryAfter = response.headers.get('Retry-After') || '60';
  showError(`Service rate limited. Try again in ${retryAfter} seconds.`);
}
```

---

## Monitoring & Debugging

### Check Circuit Breaker State
The circuit breaker state is logged to console/file:
```
2026-04-17T21:29:57Z [warning] openai_quota_exceeded_circuit_breaker_activated [app.core.openai_client] timeout_seconds=60
```

After 60 seconds, a new request will be attempted.

### Log All OpenAI Errors
Enable debug logging:
```env
# .env
LOG_LEVEL=DEBUG
```

Then grep logs for:
```
resume_parse_rate_limited        # Resume upload rate limited
resume_parse_openai_error        # OpenAI API error
job_match_analysis               # Job analysis error
attachment_url_extraction        # URL extraction error
```

### Test Rate Limiting
```bash
# Trigger 429 error by uploading many resumes quickly
for i in {1..5}; do
  curl -X POST http://localhost:8000/api/v1/profile/resume-parse \
    -H "Authorization: Bearer YOUR_TOKEN" \
    -F "file=@resume.pdf" &
done
```

You should see:
1. First request succeeds (or fails with AIParsingError)
2. Subsequent requests get 429 with Retry-After header

---

## Architecture Overview

```
┌─────────────────────────────────────────────────────────────┐
│ Frontend (React/Vite)                                       │
│ - Displays Retry-After on 429 responses                     │
│ - Implements exponential backoff client-side                │
└─────────────────────────────────────────────────────────────┘
                           ↓↓↓ HTTP (REST/WebSocket)
┌─────────────────────────────────────────────────────────────┐
│ API Server (FastAPI)                                        │
│ - Catches RateLimitError → returns 429 + Retry-After        │
│ - Enqueues async jobs to workers                            │
└─────────────────────────────────────────────────────────────┘
                           ↓↓↓ Redis Queue
┌──────────────────────────────────────────────────────────────┐
│ Background Workers (arq)                                     │
│ ┌──────────────────────────═  ┌──────────────────────────┐  │
│ │ Extraction Worker        │  │ Analysis Worker          │  │
│ │ - Scrapes job pages      │  │ - AI match analysis      │  │
│ │ - Circuit breaker catch  │  │ - Resume tailoring      │  │
│ │ - Re-enqueue on 429      │  │ - Re-enqueue on 429     │  │
│ └──────────────────────────┘  └──────────────────────────┘  │
│ ┌──────────────────────────────────────────────────────────┐ │
│ │ Resume Build Worker                                      │ │
│ │ - Generates DOCX/PDF with tailored content              │ │
│ │ - Handles template rendering failures gracefully         │ │
│ └──────────────────────────────────────────────────────────┘ │
└──────────────────────────────────────────────────────────────┘
                           ↓↓↓ OpenAI API
┌──────────────────────────────────────────────────────────────┐
│ OpenAI (Chat Completions API)                                │
│ - Max retries: 3 (exponential backoff)                       │
│ - Circuit breaker: blocks on quota 60s                       │
│ - Timeout: configurable (default 30s)                        │
└──────────────────────────────────────────────────────────────┘
```

---

## Testing Stability

### Manual API Tests

**Test 1: Resume Upload (rate limiting)**
```bash
curl -X POST http://localhost:8000/api/v1/profile/resume-parse \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@resume.pdf"

# Expected on first call: 200 OK with parsed profile
# Expected on subsequent calls within 60s if quota hit: 429 Too Many Requests
```

**Test 2: Job Search (AI analysis)**
```bash
curl -X POST http://localhost:8000/api/v1/jobs/search \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"query":"Python engineer remote"}'

# Expected: 200 OK with filtered jobs
# If quota: 429 with Retry-After header
```

### Automated Tests
```bash
pytest tests/ -v --tb=short
# Tests cover rate limiting, retries, and error handling
```

---

## What Changed in Code

### Before
```python
# ❌ BAD: No retries, no error handling
_client = AsyncOpenAI(..., max_retries=0)
response = await client.chat.completions.create(...)  # Crashes on 429
```

### After
```python
# ✅ GOOD: Retries with circuit breaker
_client = AsyncOpenAI(..., max_retries=3)
response = await call_openai_with_retry(
    client.chat.completions.create(...),
    operation_name="my_operation"
)  # Handles 429, 500, timeout gracefully
```

### Error Response Comparison

**Before:**
```json
{
  "status": 503,
  "detail": "Résumé parsing failed. Check OPENAI_API_KEY and model access."
}
// Unclear if it's auth, quota, or server issue
```

**After:**
```json
{
  "status": 429,
  "detail": "OpenAI account has insufficient quota. Please check your plan and billing at https://platform.openai.com/account/billing/overview",
  "headers": {
    "Retry-After": "60"
  }
}
// Clear, actionable error with retry guidance
```

---

## Next Steps

1. **Check your OpenAI billing**: https://platform.openai.com/account/billing/overview
2. **Restart your API server** to pick up the stability improvements
3. **Try uploading a resume again** - you should get a proper 429 response with clear guidance
4. **Configure alerts** (optional): Monitor logs for `openai_quota_exceeded_circuit_breaker_activated`

---

## Questions?

See `app/core/openai_client.py` for the circuit breaker implementation, or check the error logs:
```bash
tail -f server.log | grep openai
```
