# Audit and Alarms

Every management request appends one record to the `auth_audit` table in `state/kurrent.db` with principal class, principal, issuer, serial, fingerprint, route, decision, reason and request_id. Secrets and token plaintext are never recorded.

The audit table is a fixed-capacity rolling window: it keeps the most recent 500,000 rows or 365 days, whichever comes first, and drops the oldest records beyond that. Row-cap pruning is amortised into the write path; age pruning runs once a day in the maintenance thread. `auth_audit` and `operations` share the same policy.

If the write fails, the request returns 503 (fail-closed).

## Alarm Events

Eight event classes are written as `event=alarm`:

- boot credentials injected but TPM attestation not verified;
- component or control principals on a management route;
- unknown issuer / CRL hit;
- a burst of authentication failures from the same source;
- bootstrap identity or CN mismatch;
- user/admin certificate issuance, CRL update, CA generation;
- audit write failure.

## Delivery

With `KURRENT_CP_ALARM_WEBHOOK` set, alarm events are POSTed as JSON by a background queue; delivery stays outside the request path.

## What's next

- Back to [Identity and Access](../identity.md)
- Audit constraints in the threat model: [Security Model](../../concepts/architecture/security.md)
- Alarm troubleshooting: [Troubleshooting](../../tasks/troubleshooting.md)
