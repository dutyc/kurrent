# Audit and Alarms

Every management request appends one record to the `auth_audit` table in `state/audit.db` with principal class, principal, issuer, serial, fingerprint, route, decision, reason and request_id. Secrets and token plaintext are never recorded. Audit uses a dedicated SQLite database and a single writer thread with batched commits, so it does not contend with the business ledger write lock and the request path performs no direct SQLite write.

The audit table is a fixed-capacity rolling window: it keeps the most recent 500,000 rows or 365 days, whichever comes first, and drops the oldest records beyond that. Row-cap pruning is amortised after batch commits; age pruning runs once a day in the maintenance thread. `auth_audit` and `operations` share the same retention policy in separate databases.

If the write fails or the audit queue is unavailable, the request returns 503 (fail-closed). Authenticated principals are rate limited per principal (600 requests per minute by default, override with `KURRENT_CP_RATE_LIMIT_MANAGEMENT`); anonymous failures are sampled per source within a global budget. Over-limit requests return 429 and leave only throttled alarms, so floods do not amplify audit writes.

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
