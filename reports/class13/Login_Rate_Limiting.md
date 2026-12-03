# Class 13 — Login rate limiting

**Name:** Siyuan Wu

**Test date:** 3 December 2026

## Before the fix

In the pre-fix version (`a3d4550`), a login submission went straight to the
database and password verification. The handler had no failed-attempt
counter and no HTTP 429 branch. The pre-fix evidence is a source review.
The lab's two pre-fix measurements were not recorded.

## Fix

The login handler keeps two independent counts of failed attempts in a rolling
60-second window. Five failures for one username block the next attempt for
that account. Twenty failures from one IP block the next attempt from that
address. Either limit returns **HTTP 429** before any database query or
password verification. The higher IP threshold allows several users behind
one shared address to make occasional mistakes.

The check reserves a slot while a request is being verified, so concurrent
requests share the same limit. On completion, a failed authentication is
timestamped in both counters. Other outcomes release the slot.

With the HTTPS configuration, Nginx sets the client address and Flask uses it
for the IP counter. The direct Flask configuration uses the connection's
source address. [Login implementation](../../web/app.py) ·
[HTTPS configuration](../../docker-compose.https.yml)

## Verification

| Check | Result |
| --- | --- |
| Normal student login through local HTTPS | `POST /login` returned **302** and `GET /dashboard` returned **200**. Alice's grades loaded in Chrome. |
| Account limit in the Flask test | Five failed logins returned **200**. The next submission, with the correct password, returned **429** without contacting the database. |
| Other account and recovery | Bob could sign in from the same address during Alice's block. Alice could sign in once the failures were 60 seconds old. Both returned **302**. |
| IP limit in the Flask test | I set the test IP's counter to twenty failures. A login for an otherwise unblocked account returned **429** from that address and **302** from a different test address. |
| Request state | Six correct logins after one failure all returned **302**, confirming that the failure flag was cleared after each request. |

Flask verification used fixture accounts, addresses and a simulated clock.
The live browser check used the course's local test account. All nine existing
regression tests also passed. [Captured verification results](screenshots/02-rate-limit-checks.png)

An account can still be temporarily unavailable to its owner if someone else
repeatedly submits an incorrect password for that username. The lab counters
are stored in the Web process and reset when it restarts.

[Class 13 requirements](https://kristenpire.github.io/epita-security-labs/class13/count-the-tries/#what-you-hand-in)
