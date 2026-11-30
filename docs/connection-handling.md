# Connection handling

How the integration reacts when a request to the UniFi console fails, what
it retries, what it never retries, and how the Thread health polls back off.
This was added for issue #29: right after a Home Assistant restart the first
request often failed with "Could not connect to UniFi", while a request a
minute later always worked.

## What is retried

A **read only request (GET)** is sent once more, after a pause of 2 seconds,
when the first attempt fails with a connection class error:

| Stage     | Examples                                                       |
|-----------|----------------------------------------------------------------|
| `connect` | the connection could not be opened, or opening it timed out    |
| `tls`     | the TLS handshake failed (never a certificate change)          |
| `request` | the connection was reset or closed, or the answer timed out    |

The reads are the client list, the Thread network list, the Matter node list
and the controller info. A read never changes anything on the console, so
sending it twice is harmless. A typical cause is a kept alive connection that
the console closed in the meantime (for example during a restart): the
second attempt opens a fresh one.

There is exactly one retry per request. If the second attempt fails too, the
same error as before is raised, and the report or the health poll fails as
it always did.

## What is never retried

- **The Matter add POST.** The console may have received it even when no
  answer arrived, so a second POST could add the device twice. A lost answer
  is still reconciled by reading the Matter node list, exactly as before.
- **The login POST.** A failed login is not sent again by the retry. The only
  repeated login is the existing one after an HTTP 401 (expired session),
  which is still limited by the login throttle.
- **A certificate fingerprint mismatch.** The console certificate changed;
  this stops polling and starts re-authentication and the repair issue.
- **Authentication errors** (401 after a fresh login, 403) and **every HTTP
  status**, including 4xx, 429 and 5xx. The console answered, so the
  connection works and a repeat would get the same answer.
- **A response body that is not JSON.**

## Login throttle and circuit breaker

The retry only repeats the GET. It never logs in, so:

- the throttle still allows at most one login per 60 seconds;
- the 15 minute circuit breaker after an HTTP 429 on login is neither opened
  nor extended by a retry;
- a retry never counts as a failed login and cannot lock the account.

## Health poll backoff

The first health poll runs about one minute after Home Assistant starts.
While polls succeed, they run every interval (5 minutes by default) and never
faster. After a failed poll the next one waits:

| Failures in a row | Wait before the next poll (5 minute interval) |
|-------------------|-----------------------------------------------|
| 1                 | 1 minute                                      |
| 2                 | 2 minutes                                     |
| 3                 | 4 minutes                                     |
| 4                 | 8 minutes                                     |
| 5                 | 16 minutes                                    |
| 6 and more        | 20 minutes (four times the interval, the cap) |

The first wait is always one minute, then it doubles per failure, capped at
four times the configured interval. With a 1 minute interval the cap is
4 minutes. One successful poll resets the wait to the interval.

So a single failure right after a restart recovers about two minutes after
startup (first poll at one minute, retry one minute later) instead of after
ten minutes as before. The one minute wait is also long enough for the login
throttle: when a poll failed during its own login, the retry finds that login
more than 60 seconds old, so it may log in again.

Polls are still skipped while a write run or a share holds the sync lock. A
skipped poll sends nothing and does not change the backoff.

## What is logged

When a request fails, one warning is logged per failure episode (from the
first failure until the next request that gets an answer), not one per
request or retry. It names only:

- what was sent: `login`, `read` or `add`;
- the stage: `connect`, `tls`, `login` or `request`;
- the exception class name, for example `ClientConnectorError`.

For example: `UniFi read failed at stage connect: ClientConnectorError`.
Later failures in the same episode are logged at debug level. When a request
gets an answer again, `UniFi connection recovered` is logged at info level.
A read that succeeds on its retry logs the stage of the first failure at info
level, which helps to find the cause of the restart failures.

Error messages, addresses, ports, URLs, request and response bodies,
credentials, tokens and certificate fingerprints are never logged.
