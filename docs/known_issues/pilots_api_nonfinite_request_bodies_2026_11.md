# NaN / Infinity in API request bodies: persisted, or a 500 instead of a 422 (2026-11)

**Status:** Fixed 2026-11-25 (T4 bug sweep, `api/` slot). Severity S3.

## Symptom

- `POST /decisions {"conviction": NaN}` returned 200 and wrote a bare `NaN` token into `decision_log.jsonl`
  (CONSTRAINT #4: an unmeasured conviction stored as a number).
- `POST /pilots/paper-broker/reset {"cash": Infinity}` passed `gt=0`, so the reset would wipe the paper account
  and re-seed it with infinite cash. `{"cash": NaN}` failed validation but came back as a **500**, not a 422.
- `POST /pilots/paper-broker/order` accepted `Infinity` for `quantity` / `dollar_amount` / `limit_price`, and
  `POST /pilots/{id}/simulate` accepted `allocation_amount: Infinity` (read-token tier; `inf/inf` → NaN weights).

## Root cause

Starlette's `json.loads` accepts the bare `NaN` / `Infinity` / `-Infinity` tokens and pydantic `float` fields
accept them unless `allow_inf_nan=False` (`gt=0` rejects NaN but not `inf`). Separately, FastAPI's default
`RequestValidationError` handler echoes each error's `input` and renders with `allow_nan=False`, so **any** body
that failed validation because of a non-finite number raised `ValueError` while building the 422 and became a 500.

## Fix

- `api/_redact.py::install_redacting_exception_handler` (installed by the Pilots, Control, Data and Metrics APIs)
  now also registers a `RequestValidationError` handler that returns the usual 422 with non-finite floats
  rendered as strings.
- `PilotSimulationRequest`, `DecisionCreateRequest`, `PaperBrokerResetRequest` and `EquityOrderRequestModel` set
  `model_config = ConfigDict(allow_inf_nan=False)`, so NaN/Infinity is a 422 before anything is written. The
  `/settings/*` writers and `PUT /strategy/modules` already checked `math.isfinite`.

## Test

`tests/test_pilots_api_nonfinite_request_bodies.py`: NaN conviction, non-finite reset cash (store's
`reset_account` never called), infinite order fields (`execute_equity_order` never called) and an infinite
simulation allocation are all 422; a finite decision is still 200. 8 of the 9 original cases failed before the fix
(200 or 500).
