# Sagegrass protocol v1.0

**Sagegrass documentation** · [Python guide](https://github.com/oatgrass/oatgrass/blob/main/packages/sagegrass/src/sagegrass/docs/sagegrass-library-v1-how-to-call.md) · [Protocol v1.0](https://github.com/oatgrass/oatgrass/blob/main/packages/sagegrass/src/sagegrass/docs/sagegrass-protocol-v1-definition.md)

**Status: Final** since 30 December 2026.

Sagegrass coordinates API requests from independent scripts on one computer. Two scripts
can each respect a service's limit and still exceed it together. For example, both may
read the same balance before either receives a new reply. Sagegrass requires each
session to reserve the cost of a request in a shared SQLite database before the script sends it.

This specification and the [v1 test vectors](https://github.com/oatgrass/oatgrass/tree/main/packages/sagegrass/vectors/v1) define Sagegrass protocol v1.0.
The Python library is a reference implementation. A compatible implementation in any
language can participate in the same request count.

## Contents

1. [Terminology and requirements](#1-terminology-and-requirements)
2. [Versions and forks](#2-versions-and-forks)
3. [Shared file and transactions](#3-shared-file-and-transactions)
4. [Scope and limits](#4-scope-and-limits)
5. [Permission to send](#5-permission-to-send)
6. [Cost budget](#6-cost-budget)
7. [Cost lists](#7-cost-lists)
8. [Reporting results](#8-reporting-results)
9. [Slowdown and recovery](#9-slowdown-and-recovery)

**Reference** · [Known services](#known-services) · [Tables](#tables) · [Test vectors](#test-vectors)

## 1. Terminology and requirements

The key words **MUST**, **MUST NOT**, **SHOULD** and **MAY** have the meanings
defined in [RFC 2119](https://www.rfc-editor.org/rfc/rfc2119) and
[RFC 8174](https://www.rfc-editor.org/rfc/rfc8174) only when written in uppercase.

| Term | Meaning |
| --- | --- |
| Script | The program that sends requests and reports the results. |
| Session | One running process that uses the shared file. The implementation acts on behalf of that process. |
| Attempt | A single request for which a session seeks permission. A retry is a new attempt. |
| Service | The set of rules that applies to a site, such as `red` or `ops`. |
| Scope | One service and one server domain. All sessions share the request count and any cost budget for this pair. |
| Request window | A limit of `requests` calls in any interval of `seconds` seconds. A service can have several such limits. |
| Budget window | The period during which a service charges calls against one balance. |
| Current time | The reading of the boot clock taken in the current transaction, as defined in [section 3](#3-shared-file-and-transactions). |

## 2. Versions and forks

The two components of a protocol version are the major and minor version.
A change of major version requires a separate file. A higher minor version uses
the same file and may change the decision rules.

A session MUST record the tool name and version, library name and version, and
protocol version in [`sessions`](#sessions). Sessions MUST NOT base decisions on
the name or version of the tool or library. Every session MUST follow the lowest v1.x version
among the running sessions. If any running session declares a version outside
v1.x, sessions MUST NOT send requests.

A session MUST accept a file used by any v1.x implementation. To preserve compatibility,
each session MUST observe the following rules.

- Name the columns in reads and writes. Update existing rows in place. Ignore and
  preserve unknown columns, tables and `meta` keys.
- Treat an unknown `outcome` as `no_figures`. Enforce a pause even when its
  `pause_reason` is unknown.
- Give each new column a default value or allow NULL.

Only this specification assigns Sagegrass protocol versions. An implementation
that claims conformance to Sagegrass protocol v1.0 MUST pass the v1.0 test vectors.

### 2.1. Forks

Use the common protocol wherever possible so that all Sagegrass scripts can
coordinate their requests. A fork MAY store additional information under its
own name in the shared file, for example in the `meta` key `sagegrass-NT.colour`.
A fork that changes who may send or when is incompatible with Sagegrass protocol v1.
It MUST use its own protocol identifier and a separate file.

## 3. Shared file and transactions

### 3.1. File location and access

To share a count, sessions MUST use the same file under the same operating system account on one computer.
A container with a private `/tmp` has its own count unless it shares the file.
Only processes that read the same boot clock can share it. A virtual machine has its own clock,
and so do containers on macOS and Windows, which run in one.

| Setting or system | File location |
| --- | --- |
| `SAGEGRASS_PATH` | If set and not empty, this environment variable overrides the default path. A leading `~` means the user's home directory. The path SHOULD be absolute, because a relative one means another file in each working directory. |
| Linux and macOS | `/tmp/sagegrass-<uid>/sagegrass-v1.sqlite3` |
| Windows | `%TEMP%\sagegrass-<user>\sagegrass-v1.sqlite3`. `<user>` is the value of the environment variable `USERNAME`, with each Unicode code point other than `A`–`Z`, `a`–`z` and `0`–`9` replaced with `_`, so that `José` becomes `Jos_`. Use `%TEMP%` and `USERNAME` only. `TMPDIR`, `TMP`, `USER` and `LOGNAME` can differ between scripts. |

On Linux and macOS the default directory MUST belong to the user and MUST NOT
be a symbolic link. Its mode MUST be `0700`. The session MUST tighten looser
permissions. These checks do not apply to a user-specified `SAGEGRASS_PATH`.

The file is temporary and can disappear between requests or at a restart.
When the file is absent or contains no tables, the session MUST create an SQLite 3 database using
the [specified schema](#tables) and SQLite's default rollback journal. The tables and the identifier MUST be
written in one transaction, or a script that is stopped halfway leaves a file that nobody can use.
Sessions MUST NOT enable write-ahead logging (WAL). The protocol identifier
is `sagegrass/v1`, stored under `api_id` in `meta`.

Before using an existing database, a session MUST verify the protocol identifier
and the presence of every [required table](#tables). A missing table or an
incorrect or missing identifier makes the file unusable.

A session MUST NOT store an API key, a value derived from a key, URL parameters,
a search term or a reply in the file.

If a session cannot open, read, lock or interpret the file, the session MUST NOT
send a request. It MUST NOT repair, empty or replace a file it does not understand.

### 3.2. Clock and units

Sessions MUST store local timestamps as floating-point seconds on the system
boot clock. Durations are in seconds unless otherwise stated. The server's
`window_id` is a separate value derived from an HTTP date.

| System | Clock |
| --- | --- |
| Linux | `clock_gettime(CLOCK_MONOTONIC)` |
| macOS | `mach_absolute_time()` converted to seconds, equivalent to `CLOCK_UPTIME_RAW` |
| Windows | `GetTickCount64()` divided by 1000. Sessions MUST NOT use `QueryPerformanceCounter`, which Python uses from version 3.13. |

These are operating system functions. Some languages need native code to call them. Do
not rely on a language's own monotonic timer unless it reads the clock in this
table. On macOS, for example, the timers of Node.js include the time asleep. With such a timer, other
sessions detect a restart that never happened and clear the shared state. `CLOCK_MONOTONIC` on macOS also counts the time asleep, so it is a different clock too. On Windows, many languages build their timer on
`QueryPerformanceCounter`.

The Linux and macOS clocks stop during sleep, which can extend a wait.
Rounding can decide either way at the exact moment of a deadline, and both answers are correct. For the answers that the
test vectors expect, add the duration to the stored time and compare the sum with the current time.
Local deadlines use the boot clock. Conversion of an HTTP date in
[`Retry-After`](#82-automatic-pauses) can require the computer's wall clock.

### 3.3. Transaction boundaries

For each decision, the session MUST perform all relevant reads and writes in
one transaction. The session MUST begin with `BEGIN IMMEDIATE`, wait up to 30
seconds for the lock and treat the file as unusable if the wait times out.

The session MUST read the clock only after acquiring the lock. Before committing,
the session MUST write that reading to `clock.written`. A transaction MUST NOT
remain open during a network call, a sleep or the execution of the script's own code.

### 3.4. Restart detection

The file can survive a system restart while the boot clock resets. If `clock.written`
exceeds the current time by **more than 5 seconds**, the first session to open
the file MUST perform the following steps in one transaction before normal processing.

1. For each scope, take the maximum of `attempts.counts_until`, `services.pause_until`
   and `budgets.window_ends`. Subtract the previous `clock.written` to obtain
   the remaining wait.
2. Delete the rows in all [defined tables](#tables) except `meta`, `clock` and
   `cost_lists`. This clears manual pauses. Preserve unknown tables. A later version
   that adds a table MUST provide its own way to detect timestamps from before a restart.
3. Retain the keys and prices in `cost_lists`. Set `failures` to 0 and clear
   `expires`, `fetch_attempt`, `fetch_until`, `ask_after` and `missing_after` to NULL.
   Each list requires a fresh request.
4. For each positive remaining wait, insert a row in `services`. Set `pause_until`
   to the current time plus the remaining wait and `pause_reason` to `restart`.
   The one-day limit in [section 8.2](#82-automatic-pauses) does not apply to this pause.

## 4. Scope and limits

### 4.1. Service and domain

Sessions MUST share one count for each service and server domain across all keys
and accounts. An API key does not identify its account to Sagegrass.

- For a request window, the combined traffic of two accounts stays within the
  limit for one account.
- For a cost budget, both accounts share one balance. [Section 6](#6-cost-budget)
  explains how sessions reconcile different balances. A reply can still be attributed
  to the wrong account. For reliable separation, use one account per operating system user.

For a site in the table of [known services](#known-services), the service name MUST be the one given there. A site
that follows the rules of a known service, such as a test server, SHOULD use that service's name. For any other site,
the service name SHOULD be the server domain defined below. Two scripts that choose different names for one site
have separate counts, and neither can detect it.

To derive the domain, sessions MUST convert the host name to lower case,
remove trailing dots and strip a leading `www.` label. Use the last two labels
of the resulting name, subject to the exceptions below.
For example, `beta.red.example` and `www.red.example` share `red.example`.
Names under `.ts.net` retain three labels. IP addresses and single-label names
retain the entire address or name. Use the compressed form of an IPv6 address. The domain excludes the port.

A tool MAY assign its own **label** to a site. A label affects display and manual
pauses, but never creates a separate count. [Cost lists](#7-cost-lists) use the
lower-case host without trailing dots, retaining `www.` and any explicit port.

### 4.2. Combining limits

Each session MUST declare its limits in [`limits`](#limits) for each scope it uses. A session can declare one request
window for each scope. The rows can disappear when a session has been idle for 30 minutes or when the file is deleted. In every transaction that
can grant permission, the session MUST therefore ensure that its own `sessions` and `limits` rows exist.
All sessions in that scope MUST enforce the longest `spacing` and every declared
request window simultaneously. If any session declares cost accounting or slowdown
after refusals, all sessions MUST apply that rule.

A script that wants to slow only its own requests MUST enforce that delay locally.
A session MAY declare a longer `spacing` when the user wants a longer interval
for all Sagegrass scripts in the scope. A larger budget never reduces `spacing`.

### 4.3. Sharing with other tools

The user MAY specify the total number of tools sharing an account (`total_tools`,
T) and the number outside Sagegrass (`unseen_tools`, N). T MUST be at least 2
and N MUST be between 1 and T − 1 inclusive.

Sessions MUST apply the share `(T − N) / T` as follows.

- Divide `spacing` by the share.
- Multiply each window's request limit by the share, round down and retain a
  minimum of 1 request. This applies whether or not the service has a budget.
- Reserve `floor(capacity × N / T)` units of the budget for other tools.
  [Section 6.2](#62-budget-eligibility) defines the exception for costly calls.

By default the session MUST store the latest setting and set `disagreement` to 0.
If another session submitted a different setting less than 5 seconds earlier,
the session MUST instead set `disagreement` to 1 and keep the setting with the
larger N / T. For equal fractions, use the new setting. In every case, record the submitting
session in `set_by` and the current time in `set_at` and `last_live`.

The setting remains in effect while any session has limits for this scope
and for 60 seconds afterwards. When no limits remain, the first session to
declare new limits MUST remove an expired setting before recording its own limits.

### 4.4. Manual pauses

The user can pause one service or all services until someone resumes them or the computer [restarts](#34-restart-detection). Before reserving
a request, the session MUST check [`pauses`](#pauses) in the transaction that
grants permission. The first matching entry determines the result, in order
of label, service and `*`. Without a match there is no manual pause.

When pausing or resuming `*`, the session MUST remove all other entries. A global pause also
covers services that no session has used yet. A session MUST NOT create an
entry when the requested state already applies. Such an entry could override
a later, broader pause.

To resume a single target, the session MUST delete its entry. If a broader
entry still pauses the target, the session MUST store `paused` = 0 for it instead.
When no entry with `paused` = 1 remains, the session MUST delete all entries.

## 5. Permission to send

A session MUST make each permission decision in one [transaction](#33-transaction-boundaries).
A grant reserves the request immediately. The script MUST send the authorised
request once, without delay, after the transaction commits. A retry requires
a new attempt. A waiting script MUST request permission again after each wait.

### 5.1. Decision procedure

Before evaluating the request, the session MUST process [overdue reports](#83-missing-reports)
across all scopes. If the session's `unreported` count is at least 3, the
session MUST reject the request.
For services that charge by cost, the session MUST apply the [cost list rules](#7-cost-lists)
after registering the original attempt and checking for a manual pause. If an automatic
pause applies and those rules give no price, the session MUST return the wait for that pause.
It MUST NOT reject the attempt or request the list until the pause ends. The original attempt retains its arrival time during
a price lookup. A request for the list is a separate attempt.

The session MUST apply these steps in order.

1. **Register the attempt.** On the first request for permission, insert a row
   in [`attempts`](#attempts), even if a pause applies. Preserve `arrived` and
   `head_start` on subsequent requests. Each time an attempt asks for permission,
   its session MUST write the current time in that attempt's `asked` column.
   If the price is unavailable or the script imposes a longer local interval,
   set `asked` to the current time minus 5 seconds while the attempt waits.
2. **Check manual pauses.** If a manual pause applies, set `asked` to the current
   time minus 5 seconds and return a wait. This preserves the attempt's place
   while allowing other attempts to proceed.
3. **Check the automatic pause.** If the current time is earlier than `pause_until`,
   return a wait. The queue remains in order throughout this pause.
4. **Check the trial request.** If another attempt holds an unexpired
   [trial](#92-trial-requests), return a wait for its result.
5. **Check the maximum cost.** If the service charges by cost, `capacity_exact`
   is 1 and the price exceeds `capacity`, reject the attempt permanently.
6. **Determine the queue order.** Apply [section 5.2](#52-queue-order). Skip
   attempts that the budget prevents from proceeding, except those that
   [retain their turn](#63-retaining-a-turn). Skipping an attempt preserves
   its place for a later decision.
7. **Check spacing and request windows.** The interval since the most recent
   `sent` MUST be at least the effective `spacing`. Every request window MUST
   contain fewer than its effective limit of `requests` calls, even when the
   budget would cover the request. Apply [section 5.3](#53-request-windows).
8. **Reserve the request.** Grant permission only if this attempt is first,
   the spacing and windows permit it and the budget allows it. In the same
   transaction, record the current time in `sent`, the current `services.burst`
   in `burst` and the retention deadline in `counts_until`. For a charged service,
   reserve the cost under [section 6](#6-cost-budget). If any condition for a
   grant fails at this step, return a wait. A session MUST NOT use another attempt's turn.

### 5.2. Queue order

Sessions take turns. A script with hundreds of pending requests gets one turn
per round, as does a script with only one. A script that starts ten processes
has ten sessions.

Each session MUST calculate the order for the scope as follows.

1. Exclude sent attempts and waiting attempts whose `asked` is at least 5 seconds
   old. An inactive attempt becomes eligible again at its original place when
   its session requests permission again. Apply the budget exclusions in step 6.
2. Within each session, order eligible attempts by increasing **place**,
   `arrived − head_start`, breaking ties by increasing `id`. Number the resulting
   attempts from first to last within that session.
3. Across sessions, order by that number. All first attempts precede all second
   attempts, and so on.
4. For attempts of the same number, calculate the later of `arrived` and the
   most recent `sent` among the same session's earlier places in this scope,
   including the `id` tie-break. If there is no such send, use `arrived`.
   Subtract the attempt's `head_start` from that time. Order by increasing
   result, then by increasing `id`.

A later attempt that overtakes an earlier one therefore does not delay the
earlier attempt's turn. A normal attempt has a `head_start` of 0 seconds.
High priority gives a 60-second head start. Sessions MUST clamp values to
the range 0 through 60. The advantage is bounded so that a stream of new
high-priority requests cannot indefinitely postpone an eligible request.

### 5.3. Request windows

A session MUST count every authorised attempt in the scope, regardless of the
sending session or outcome. For each request window, counting begins at `sent`.

| State of the attempt | When the attempt leaves this request window |
| --- | --- |
| The outcome is still NULL. | The attempt continues to count while the outcome is pending. |
| A report has arrived. | The attempt stops counting at `reported + seconds`. |
| The attempt has an outcome but no report. | The attempt stops counting at `sent + seconds`. |

The service may have counted a request as late as the first report. Using
`sent` alone for a reported request could admit another request too soon.

### 5.4. Attempt retention

The retention deadline `counts_until` determines when a row may be removed
and how much time a [restart](#34-restart-detection) must preserve. Individual
request windows still use section 5.3.

At reservation, the session MUST set `counts_until` to `sent` plus the longest
of all declared request windows, the effective spacing, 60 seconds and, for
a charged service, `window_length + 2` seconds (62 seconds if the length is unknown).

On **each report**, including a repeated report that adds no information,
the session MUST retain the later of the existing deadline and the current
time plus the applicable interval below. Use the length stored **before**
processing the report's budget figures. Only the first report sets `reported`.

- For a charged service or a scope with no remaining limits, the interval is
  `window_length + 2` seconds, or 62 seconds if the length is unknown.
- Otherwise, the interval is the longest declared request window, or 10 seconds
  if no window is declared.

A session MAY remove a row once its retention deadline, if any, has passed
and 10 minutes have elapsed since `sent` for a sent attempt or `asked` for an unsent one.

### 5.5. Waiting decisions

A waiting decision MUST specify a reason and a delay before the next permission
request. The wait estimate is for display and can change as other sessions act.

| `reason` | Cause |
| --- | --- |
| `manual` | The user paused the service. |
| `refusal` | A refusal caused the active pause. |
| `trial` | Another attempt holds the trial. |
| `budget` | The cost budget prevents the request. |
| `costs` | Another session is retrieving the list or a transient failure delays retrieval. |
| `limit` | Spacing, a request window, queue position or another pause prevents the request. |

The session MUST estimate `wait_seconds` from the current state. For a queued
attempt, add the effective spacing for each attempt ahead to the time until
the next opening. A request without an outcome is estimated to leave its request
window `seconds` from now. A manual pause has no estimate.

For a charged service with a known budget, every decision after step 5 also gives
`balance`: the units left after a grant or, for a wait, the units available now.
In a fresh window, that is the capacity minus the outstanding costs.

For `ask_again_seconds`, the session MUST use `wait_seconds` limited to the
range 0.05 through 2 seconds. Use 2 seconds for a manual pause. Use 0.5 seconds
when another result could end the wait, including a trial, the first request
to determine a budget, pending requests or a cost list fetch. A waiting script
MUST request permission at least once every 2 seconds.

A budget wait can exceed 86,400 seconds (one day) if a service reports an
erroneous `ttl`. The session MUST NOT send requests during that wait. It
SHOULD warn the user that the wait exceeds one day and advise contacting
the service's staff.

## 6. Cost budget

A service that charges by cost determines the size and length of its budget
windows. Both can change and may differ between users. Sessions MUST learn
`capacity` and `window_length` from replies. The fixed 60- and 62-second
intervals in this specification are protocol time limits.

A budget window starts with its first charged request. A reply can report
`balance` (units remaining), `ttl` (seconds remaining, rounded up) and
`total` (requests charged in the window).

### 6.1. Outstanding charges and renewal

A session MUST treat a request as **outstanding** if the service could still
charge it to the current window. Either of the following conditions qualifies.

- The request has been sent and `outcome` is NULL.
- The outcome is `no_reply`, `no_figures`, `refused_no_figures` or an unknown value and less than
  `window_length + 1` seconds have elapsed since `reported`, or since `sent`
  if there was no report. Use 62 seconds when the length is unknown.

The extra second accounts for services that count whole seconds. A window may
last almost a second longer than an earlier estimate. A request that arrives
during the second of renewal can also cause the server to carry unused units
into the next window.

The session MUST treat the window as over at `window_ends + 1`, subject to one
exception. An attempt began the stored window if its `sent` differs from
`window_ends − window_length` by less than 0.001 seconds. If that attempt ended
without figures, use the later of the usual renewal time and `reported + window_length + 2`,
substituting `sent` if there was no report. The server could have started the
window as late as the report. After a reply corrects `window_ends`, there may
be no matching attempt.

At renewal, the available balance is `capacity` minus the costs of all
outstanding requests. The window is **fresh** until the next request.
That request sets `window_ends` to `sent + window_length`. Its reply can
correct the estimate. If capacity or length is unavailable, apply section 6.2.

### 6.2. Budget eligibility

For an ordinary request, the session MUST deduct the cost as soon as it grants
permission. The remaining balance MUST cover the [reserve](#43-sharing-with-other-tools).
The reserve is zero when there is no sharing setting or no known capacity.
The following exceptions govern requests that cannot use the ordinary rule.

**Unknown budget.** A budget is unknown when no balance is available or when
the window has ended and either capacity or length is unknown. The session
MAY authorise one request only when no other request is outstanding.
The session MUST record its ID in `first_attempt`, set
`first_until` to `sent + 30` and set `balance` and `window_ends` to NULL.
Other requests MUST wait until that attempt is reported or the 30 seconds
expire, even if another reply has supplied a balance. This rule takes precedence
over the rule for costly requests: such a request neither checks nor changes `costly_after`. Expiry only ends this exclusive reservation. Outstanding requests
still count. A report for that attempt or the next ordinary reservation MUST
clear both `first_attempt` and `first_until`.

**Unknown price or uncertain capacity.** The first cost list request may have
no known price. A price can also be [in doubt](#72-fetch-results) after a refusal, and then counts as unknown. A request whose price exceeds an inexact capacity may also
fit the actual budget. With a known budget, either request requires a fresh
window and no outstanding requests. The session MUST reserve the request
as it would the single request for an unknown budget.

**Costly request.** A request is costly when the reserve is positive and
the cost exceeds `capacity − reserve`. Such a request cannot leave the
reserve intact. The session MAY authorise it only in a fresh window with
sufficient balance and at or after `costly_after`. When authorising it, the
session MUST set `costly_after` to the end of this window plus `window_length`.
One whole window therefore separates consecutive costly requests.
Ordinary requests remain eligible. Priority does not shorten this interval.

### 6.3. Retaining a turn

In a fresh window, an attempt MUST retain its turn if outstanding charges
are the only reason it cannot proceed. Other attempts MUST NOT overtake it
while it waits for those charges to clear. Otherwise a steady stream of
cheaper requests without figures could postpone it indefinitely.

### 6.4. Processing budget figures

A session MUST apply the following rules when a report includes budget figures.
A session MAY apply repeated figures again under the same rules.
The **stored** values are those in the database before the report. Use the
current transaction time for `now`. The window length calculated in section
6.6 is the **updated length**.

- If `total` is 0, ignore the figures. The service did not charge the request
  to the window described by the reply. For example, the service may have
  rejected the login or started a new window when writing the reply to an
  earlier request. [Section 8.1](#81-outcomes) defines `not_counted`.
- Otherwise, determine the window and capacity, calculate the updated length
  and combine the figures under sections 6.5 through 6.7.

### 6.5. Capacity

A reply identifies a **new window** if `sent + ttl − 1` exceeds the stored
`window_ends` by more than 2 seconds. This test uses `sent` because a slow
reply alone could make `now + ttl` appear to belong to a later window.

Another request's reply may have started the window with `total` equal to 0.
A session MUST assume this is possible if any other sent attempt in the same
scope meets either condition below.

- The other attempt has no outcome yet.
- Its outcome is `no_reply`, `no_figures`, `refused_no_figures`, `not_counted` or an unknown value
  and its `reported` (or `sent` without a report) is later than this request's
  `sent` minus `(window_length + 1)` seconds. Use the stored length for this
  test, or a total interval of 62 seconds if no length is known.

Only the most recently sent request in this scope can establish capacity.
If any other attempt has a later `sent`, the session MUST NOT update capacity.
The later request could have started another window before the server wrote
this reply, so the balance and the cost might refer to different windows.

The session MUST ignore refusals, unknown costs and nonpositive sums when
calculating capacity. Otherwise, the candidate capacity is the reply's
`balance` plus the request's cost.

| Evidence | Required update |
| --- | --- |
| `total` is 1. | Store the candidate as the exact capacity, subject to the exceptions below. |
| Any other eligible report | Store the candidate as a lower bound only if capacity is absent or the stored capacity is both smaller and inexact. |

Once a capacity exists, the session MUST apply three restrictions.

1. A reply from a new window MUST NOT increase capacity. The service may have
   carried unused units forward during the second of renewal.
2. A reply MUST NOT increase capacity if another request's reply may have
   started the window. A series of requests without figures can therefore
   delay recognition of an actual increase.
3. A reply MUST NOT change capacity in either direction if `sent` precedes
   the stored `window_ends − window_length` by more than 0.001 seconds.
   The service may have charged the request to a previous window.

### 6.6. Window length

If `ttl` exceeds a known length, the session MUST increase the length to `ttl`.
A smaller `ttl` alone does not establish a shorter window.

When `total` is 1 and no other reply could have started the window under
section 6.5, the upper bound on its length is `ttl + (now − sent)`.
The session MUST store this bound if no length exists or the stored length
exceeds the bound by more than 1 second. If another reply could have started
the window, the session MUST NOT use this observation to shorten or initialise
the length.

### 6.7. Balance and window end

Apply the first matching case below. For cost deductions, count other outstanding
requests using the updated length. The reported end is `now + ttl`.

1. **No stored balance.** Store the reported balance minus the costs of other
   outstanding requests. Set `window_ends` to the reported end.
2. **New window.** Apply the same rule as in case 1, with one exception.
   If the reported end minus the updated length precedes the stored end by
   more than 2 seconds, the windows overlap. The service may be reporting
   another account's balance, or the stored end may be wrong. In that case,
   retain the lower of the stored and reported balances and the later end.
3. **Old window.** If the reported end is at or before the stored
   `window_ends − window_length + 2`, ignore the reported balance and keep
   the stored end. This test requires the length from **before** the report.
   Without that length, a session MUST NOT classify the window as old.
4. **Same window.** Keep the lower balance and the later end. A service charges
   a refused request like any other, so a refusal never raises the balance
   within a window. If section 6.6 established a shorter length, use the
   reported end even when it precedes the stored end.

The script SHOULD report the server's `Date` header. Convert a valid date to
seconds since 1970-01-01 00:00:00 UTC before adding `ttl`. When merging budget
figures, the session MUST set `observed` to the current time and `window_id`
to `Date + ttl` rounded to the nearest whole second, with ties to even.
If `Date` is missing or unreadable, the session MUST set `window_id` to NULL.
This is never an error. No decision depends on `window_id`. It is reserved for
future expansion.

### 6.8. Limits of budget estimation

A service may lengthen its windows before any reply reveals the change.
Until a reply supplies sufficient figures, a session using the old length
may authorise a request too early. The same risk applies when windows exceed
62 seconds and the service has yet to reveal their length.

Three other circumstances can temporarily inflate the estimated capacity.
The service may lower a price before the sessions fetch the new list.
A tool outside Sagegrass may use the same account while a request takes many
seconds to reach the service. A script may also report a reply almost a whole
window late. The service may refuse a request before that refusal or the next
reply that begins a window corrects the estimate.

## 7. Cost lists

A service that charges by cost publishes prices for its actions. Each exact
host has a separate [cost list](#cost_lists) shared by all sessions. Hosts
in the same scope share a balance. The script sends the request for the list.
The session determines when the script may send it. On OPS, the script uses
`action=endpoint`. The session looks up the price under `endpoint` and records
the action as `cost list` in `attempts`.

### 7.1. Lookup and reservation

A session MUST NOT authorise a request with an unknown price except for a
request for the cost list that the stored list doesn't price, and a request whose price is [in doubt](#72-fetch-results). A usable list remains current for one hour.
A refusal (HTTP 429) on a charged service MUST clear `expires` in every list
for that service because prices may have changed. The next request that needs
a price requires a refresh, subject to section 7.2.

Each fetch, including each retry, MUST have its own attempt ID. The session
MUST copy the original request's arrival time and head start. Use the last
known price of the list request, if available. When granting permission, the
session MUST store the fetch ID in `fetch_attempt` and set `fetch_until` to
60 seconds after the grant. Other attempts that need the list MUST wait for
the fetch to finish or that deadline to expire.

A missing action on a current list triggers one refresh unless `missing_after`
is still in the future. Until then, the session MUST report the action as
unlisted and MUST NOT authorise it. The deadline is the later of 60 seconds
after any successful fetch and one hour after a successful refresh for a
missing action. A refresh is for a missing action if the stored list is still current
when the new one arrives, whichever session stores it.

### 7.2. Fetch results

A list is usable if at least one action has a whole-number price of 0 or
more. The session MUST store a usable list with lower-case names and assign
each alias its action's price. Clear the fetch reservation, set `failures`
to 0 and set `ask_after` to NULL.

On failure, the session MUST release the fetch reservation and retain the
last usable list. Apply the rules below.

| Result | Required action |
| --- | --- |
| Rejected login (HTTP 401, 403, a 3xx redirect or a reply without a usable list and with `total` equal to 0) | Clear only `fetch_attempt` and `fetch_until` in the list row. End the original attempt even when a cached price exists. Another session may immediately request the list under the normal permission rules. |
| No reply, no connection (`not_sent`) or a refusal | Leave `failures` unchanged and set `ask_after` to the current time plus 5 seconds. |
| Any other reply without a usable list, including HTTP 5xx | Increment `failures`. Set `ask_after` to the current time plus 5 seconds for the first two failures and plus 10 minutes from the third onwards. The service may be down or may have renamed the request, and the sessions MUST NOT keep asking it. |

Until `ask_after`, the session MUST use the last usable list regardless of
age and MUST report an action that is missing from it as unlisted. If no list exists,
the attempt waits with the reason `costs`. From the third counted failure onwards,
the session MUST instead reject it with `no_cost_list`.

If `expires` is NULL during that time, a refusal or a restart has put the prices in doubt. They may be too low, and
the same request could be refused again and again. The session MUST then set the attempt's `cost` to NULL and apply
the rule for an [unknown price](#62-budget-eligibility), so that the request goes alone at the start of a budget window.
If the listed price exceeds `capacity − reserve`, the session MUST instead keep that price and apply the rules for it:
the request is too expensive for any window, its capacity is uncertain, or it is costly.

The rejected-login rule always ends the affected attempt.

## 8. Reporting results

### 8.1. Outcomes

The script MUST report the result of each authorised request. The session
MUST record one outcome per attempt. The first report sets `reported`.
Later reports may supply missing figures or report a refusal. They do not
create additional attempts, and they never turn a refusal into an accepted request. Apply the [retention rules](#54-attempt-retention)
on every report.

| `outcome` | When | What follows |
| --- | --- | --- |
| `accepted` | The reply has a status other than HTTP 429, subject to the two cases below. | The request can contribute to [recovery](#93-recovery). |
| `no_figures` | A charged service accepts the request but the reply lacks usable `balance` and `ttl` figures. | Apply the recovery rule for `accepted`. A later report with usable, counted figures changes the outcome to `accepted`. |
| `not_counted` | A charged service accepts the request but reports `total` equal to 0. If a previous report supplied figures that counted, retain the previous outcome. | Apply the recovery rule for `accepted`. The request is no longer outstanding. Ignore these figures. |
| `refused` | The status is HTTP 429. | Pause the scope and apply any required slowdown. |
| `refused_no_figures` | The status is HTTP 429, the service charges by cost and no report of this attempt has supplied usable figures with a `total` other than 0. | As for `refused`. The service may have charged the request to the next window, so the request remains [outstanding](#61-outstanding-charges-and-renewal). A later report with usable figures changes the outcome to `refused`. |
| `no_reply` | No status arrived. The service may have refused the request. | Pause the scope under section 8.2. |
| `not_sent` | The script could not establish a connection. | The request still counts against request windows. It causes no pause. |

### 8.2. Automatic pauses

A session MUST enforce the later of an existing pause and a new pause,
retaining the reason for the later deadline. No new automatic pause lasts
longer than **86,400 seconds** (one day), whether a refusal or a missing reply
caused it. A longer value may be erroneous. If the service still refuses requests after a day, the
next refusal causes a new pause.

**Refusal.** A positive `Retry-After` interval requires a pause of that
interval plus 1 second. For an HTTP date, the script MUST subtract the
reply's `Date` from the requested date. If `Date` is missing or unreadable,
subtract the computer's current wall-clock time instead. Interpret a date
without a time zone as GMT.

If `Retry-After` is absent, unreadable or yields a nonpositive interval,
the session MUST pause for the applicable window below plus 1 second.
Use any updated window length learned from the refusal itself.

**Reported timeout.** When a script reports `no_reply`, the session MUST pause
for the applicable window below plus 1 second. If the service charges by cost or the scope has no remaining
limits, a future `window_ends` takes precedence. In that case the session
MUST pause until `window_ends + 1`.

| Available limits | Applicable window |
| --- | --- |
| Charged service, or no remaining limits for this scope | Use `window_length`, or 60 seconds if the length is unknown. |
| Uncharged service with request windows | Use the longest request window. |
| Uncharged service with limits but no request window | Use 10 seconds. |

### 8.3. Missing reports

Sagegrass assumes that each request ends within 60 seconds. The script MUST
use a shorter timeout. If 60 seconds have elapsed since `sent` without a report,
the request counts as lost even though the service may have charged it.
If the service charges a request after the script has given up on it, that
charge can begin a window that ends after the pause. No client can know this,
so a script SHOULD wait for as long as a working request can take.

For each lost request with no outcome, the session MUST perform these updates.

1. Set `outcome` to `no_reply` and leave `reported` NULL. Apply the
   [pause for a reported timeout](#82-automatic-pauses) from the time of detection, but make it
   last at least one full applicable window plus 1 second. Nobody knows when the service charged the request.
2. Increment `unreported` in the sending session's row.
3. If the attempt matches `first_attempt`, clear `first_attempt` and `first_until`.
   Release a matching cost list reservation under section 7.2.
4. If the attempt matches `trial_attempt`, clear `trial_attempt` and set
   `trial_until` to the current time. Another trial remains due. A late
   acceptance of the expired attempt does not satisfy that requirement.

When `unreported` reaches 3, the session MUST refuse further requests from
that process until it receives a report. Other sessions continue normally.
Any report from the process, including a late report, MUST reset its
`unreported` to 0.

An attempt row can be missing because the attempt is old or because the
shared file was deleted while the request was outstanding. If the report is
a refusal, the session MUST still impose the [pause for a refusal](#82-automatic-pauses)
on the scope and set `expires` to NULL in the service's cost lists if the
service charges by cost. It MUST NOT count the refusal towards a slowdown.
Any other report without an attempt row MUST have no effect other than resetting `unreported`.

## 9. Slowdown and recovery

Only services with `slows_down` use the following slowdown rules. Their
replies provide no usage count, so refusals are the only indication that
the combined rate is too high. Other services use the automatic pause alone.

### 9.1. Bursts of refusals

A session MUST start a new burst only when the refused attempt's `burst`
equals the current `services.burst`. For a new burst, increment both
`services.burst` and `refusals` by 1 and record the current time in
`last_burst`. A refusal from an earlier burst can only extend the pause.

| `refusals` | Fraction of normal rate | Minimum pause for a new burst |
| --- | --- | --- |
| 1 | 1/2 | The automatic pause applies. |
| 2 | 1/3 | The automatic pause applies. |
| 3 | 1/4 | The automatic pause applies. |
| 4 | 1/4 | 1 minute |
| 5 | 1/4 | 2 minutes |
| 6 | 1/4 | 4 minutes |
| 7 | 1/4 | 8 minutes |
| 8 or more | 1/4 | 15 minutes |

Sessions MUST apply the smaller of this fraction and the share for other
tools. Divide the spacing by that fraction and multiply the request limit
by it under the [same rounding rules](#43-sharing-with-other-tools).
A minimum pause never shortens the automatic pause.

### 9.2. Trial requests

From the fourth burst onwards, the session MUST mark a trial as due by
setting `trial_until` to the current time and clearing `trial_attempt`.
The first request after the pause is the trial. When granting permission
for the trial, the session MUST write its ID to `trial_attempt` and set
`trial_until` to the current time plus 60 seconds. Other attempts MUST wait
for the result or the deadline.

- If the active trial receives an accepted response before `trial_until`, the session MUST clear both trial fields,
  cap `refusals` at 3 and set `quiet_since` to the current time. A reset
  during the pause may already have reduced `refusals` to 0.
- If the service refuses the trial, apply the burst rule in section 9.1. If fewer than
  four bursts count after that refusal, clear both trial fields.
- If the trial produces no result or the deadline expires, another attempt
  can take over the trial subject to any applicable pause. See
  [section 8.3](#83-missing-reports) for an overdue attempt.

### 9.3. Recovery

Each new burst requires 5 quiet minutes before recovery, or 1 hour if the
preceding burst began less than 1 hour earlier. The session MUST store this
interval in `quiet_needed`. Paused time does not count. The session MUST
set `quiet_since` to the end of the pause and advance it if the pause is
extended. Resuming a manual pause restarts the quiet interval of every scope from the
current time, subject to any remaining automatic pause.

On the first report of an accepted request sent during the current burst, the session MUST
reduce a positive `refusals` by 1 when at least `quiet_needed` seconds have
elapsed since `quiet_since` and no trial is due. Set `quiet_since` to the
current time after each reduction. An accepted trial instead follows
section 9.2.

### 9.4. Reset

The user MAY clear the slowdown and the sharing setting. For each affected
scope the session MUST delete the `sharing` row, set `refusals` to 0, clear
`last_burst`, `quiet_since` and `quiet_needed`, and increment `burst` by 1.
This assigns outstanding attempts to an earlier burst. If the scope has no
`services` row, the session MUST insert one for this purpose. The session MUST
preserve all other state, including automatic and manual pauses, pending
trials, attempts and budgets.

The protocol provides no way to end an automatic pause early. A user who
is certain that a pause is erroneous can stop all scripts using the file,
delete the file and wait one minute before restarting them. This also
discards the record of requests that would otherwise still count.

## Known services

Sessions MUST declare limits at least as strict as the following profiles for the named services.
A session that knows of a lower limit SHOULD declare it, which protects every session in the scope.
Both `spacing` and request window lengths are in seconds.

| Service | `spacing` | `requests` in `seconds` | `charged` | `slows_down` | Where it comes from |
| --- | --- | --- | --- | --- | --- |
| `red` | 2 | 10 in 10 | no | yes | The RED API allows 10 requests in 10 seconds with an API key and 5 with a normal login. Sagegrass protocol v1.0 covers API keys only. |
| `ops` | 2.05 | 5 in 10 | yes | no | The OPS API specifies a cost budget and at most 5 requests in 10 seconds. At exactly 2-second intervals a sixth request could arrive within 10 seconds. The window also accounts for variation in arrival times. |
| `discogs` | 2.4 | 25 in 60 | no | no | Discogs counts requests per network address and allows 60 per minute with a token or 25 without one. |

## Tables

[`meta`](#meta) · [`clock`](#clock) · [`sessions`](#sessions) · [`limits`](#limits) · [`attempts`](#attempts) · [`services`](#services) · [`budgets`](#budgets) · [`cost_lists`](#cost_lists) · [`sharing`](#sharing) · [`pauses`](#pauses)

When creating a file, a session MUST execute the following statements and
insert `api_id` with the value `sagegrass/v1` in `meta`. Column names and
types MUST match exactly. Implementations MAY add indexes. NULL represents
an unknown or absent value. In `services` and `budgets`, a missing row means
the default values, and a session MUST insert the row only when it has something to store. [Section 3.2](#32-clock-and-units) defines the
time base.

```sql
CREATE TABLE meta (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE clock (
    id INTEGER PRIMARY KEY CHECK (id = 1), written REAL NOT NULL
);
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, tool TEXT NOT NULL, tool_version TEXT, library TEXT NOT NULL, library_version TEXT NOT
    NULL, protocol TEXT NOT NULL, pid INTEGER, started REAL NOT NULL, seen REAL NOT NULL, unreported INTEGER NOT
    NULL DEFAULT 0
);
CREATE TABLE limits (
    session TEXT NOT NULL, service TEXT NOT NULL, domain TEXT NOT NULL, label TEXT NOT NULL, profile_version
    TEXT NOT NULL, spacing REAL NOT NULL, requests INTEGER, seconds REAL, charged INTEGER NOT NULL DEFAULT 0,
    slows_down INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (session, service, domain)
);
CREATE TABLE attempts (
    id TEXT PRIMARY KEY, session TEXT NOT NULL, service TEXT NOT NULL, domain TEXT NOT NULL, action TEXT NOT
    NULL, arrived REAL NOT NULL, head_start REAL NOT NULL DEFAULT 0, asked REAL NOT NULL, cost INTEGER, burst
    INTEGER, sent REAL, counts_until REAL, reported REAL, outcome TEXT
);
CREATE TABLE services (
    service TEXT NOT NULL, domain TEXT NOT NULL, pause_until REAL, pause_reason TEXT, burst INTEGER NOT NULL
    DEFAULT 0, refusals INTEGER NOT NULL DEFAULT 0, last_burst REAL, quiet_since REAL, quiet_needed REAL,
    trial_attempt TEXT, trial_until REAL, PRIMARY KEY (service, domain)
);
CREATE TABLE budgets (
    service TEXT NOT NULL, domain TEXT NOT NULL, balance INTEGER, capacity INTEGER, capacity_exact INTEGER NOT
    NULL DEFAULT 0, window_ends REAL, window_id INTEGER, observed REAL, first_attempt TEXT, first_until REAL,
    costly_after REAL, window_length REAL, PRIMARY KEY (service, domain)
);
CREATE TABLE cost_lists (
    service TEXT NOT NULL, host TEXT NOT NULL, costs TEXT, expires REAL, fetch_attempt TEXT, fetch_until REAL,
    failures INTEGER NOT NULL DEFAULT 0, ask_after REAL, missing_after REAL, PRIMARY KEY (service, host)
);
CREATE TABLE sharing (
    service TEXT NOT NULL, domain TEXT NOT NULL, total_tools INTEGER NOT NULL, unseen_tools INTEGER NOT NULL,
    set_by TEXT NOT NULL, set_at REAL NOT NULL, last_live REAL NOT NULL, disagreement INTEGER NOT NULL DEFAULT
    0, PRIMARY KEY (service, domain)
);
CREATE TABLE pauses (
    name TEXT PRIMARY KEY, paused INTEGER NOT NULL
);
```

### `meta`

| Column | Meaning |
| --- | --- |
| `key` | Primary key. The `api_id` entry is mandatory. |
| `value` | Text value for this key. |

### `clock`

| Column | Meaning |
| --- | --- |
| `id` | The single row has ID 1. |
| `written` | Boot-clock time of the last write. |

### `sessions`

Each session MUST insert or refresh its row when it declares limits, asks for permission
or reports a result. It MUST remove its row on exit. Reading limits, pauses or the protocol version does not require a row.
Sessions MUST remove any session row whose `seen` is more than 30 minutes
old. Removing a session MUST also remove its `limits` and unsent `attempts`.
Requests already sent continue to count.

| Column | Meaning |
| --- | --- |
| `id` | A new random UUID for each process. A forked child MUST obtain its own UUID. |
| `tool` | Name of the script, for example `oatgrass`. |
| `tool_version` | Version of the script. |
| `library` | Implementation name, for example `sagegrass`. |
| `library_version` | Implementation version. |
| `protocol` | Protocol version implemented by the session, for example `1.0`. |
| `pid` | Process ID, for display only. |
| `started` | Time of the session's first use of the file. |
| `seen` | Time when the session last joined or refreshed its row. |
| `unreported` | Number of consecutive requests from this session for which no report arrived. |

### `limits`

Each session declares one row per scope under [section 4.2](#42-combining-limits).

| Column | Meaning |
| --- | --- |
| `session` | Session ID. |
| `service` | Lower-case service name. |
| `domain` | Server domain. |
| `label` | The tool's lower-case name for the site. |
| `profile_version` | Version of the service rules, for display only. |
| `spacing` | Minimum interval between requests in seconds. |
| `requests` | Maximum number of requests in each window. |
| `seconds` | Duration of the request window. |
| `charged` | 1 if the service charges by cost. |
| `slows_down` | 1 if refusals trigger a slowdown. |

### `attempts`

Each attempt has one row from its first request for permission. A NULL
`sent` denotes a waiting attempt. [Section 5](#5-permission-to-send) defines
queue order, priority and retention.

| Column | Meaning |
| --- | --- |
| `id` | A new random UUID for each attempt. |
| `session` | ID of the session requesting permission. |
| `service` | Service name as in `limits`. |
| `domain` | Server domain as in `limits`. |
| `action` | Action name, for example `browse`, or `cost list` for a price lookup. The session MUST omit all parameters. |
| `arrived` | Time of the initial request for permission. A cost list attempt inherits the original arrival time. |
| `head_start` | Priority advantage in seconds, from 0 to 60. |
| `asked` | Time of the last request for permission, adjusted under section 5.1 to skip a waiting attempt. It has no effect after authorisation. |
| `cost` | Request cost, if known. |
| `burst` | Value of `services.burst` at authorisation. |
| `sent` | Time when the session authorised the request. |
| `counts_until` | Retention deadline used for cleanup and restart recovery. |
| `reported` | Time of the first report. |
| `outcome` | One of `accepted`, `no_figures`, `not_counted`, `refused`, `refused_no_figures`, `no_reply` or `not_sent`. An unknown value counts as `no_figures`. |

### `services`

Each row records [automatic pauses](#82-automatic-pauses) and
[slowdown and recovery](#9-slowdown-and-recovery) for one scope.

| Column | Meaning |
| --- | --- |
| `service` | Service name as in `limits`. |
| `domain` | Server domain as in `limits`. |
| `pause_until` | Earliest time the automatic pause allows another request. |
| `pause_reason` | `refusal`, `no_reply` or `restart`. This field is for display. An unknown value does not invalidate a pause. |
| `burst` | Current burst number. |
| `refusals` | Number of bursts contributing to the current slowdown. |
| `last_burst` | Start of the most recent burst. |
| `quiet_since` | Start of the current quiet interval. |
| `quiet_needed` | Seconds of quiet required for one recovery step. |
| `trial_attempt` | ID of the active trial attempt. |
| `trial_until` | NULL when no trial is due. Otherwise, the time at which another attempt can take over the trial. |

### `budgets`

All hosts in a scope share one [budget](#6-cost-budget), even if their prices differ.

| Column | Meaning |
| --- | --- |
| `service` | Service name as in `limits`. |
| `domain` | Server domain as in `limits`. |
| `balance` | Units remaining in this window. |
| `capacity` | Units available in a full window. |
| `capacity_exact` | 1 for an exact capacity or 0 for a lower bound. |
| `window_ends` | Estimated end of the window on the boot clock. |
| `window_id` | Server-clock end derived from `Date` and `ttl` under section 6.7. Reserved for future expansion. |
| `observed` | Time of the most recent budget observation. |
| `first_attempt` | ID of the single request authorised to establish the budget. |
| `first_until` | End of the exclusive reservation for that request. |
| `costly_after` | Earliest time another costly request may proceed. |
| `window_length` | Duration of a full window in seconds, learned from replies. |

### `cost_lists`

Each service has one [price list](#7-cost-lists) per exact host.

| Column | Meaning |
| --- | --- |
| `service` | Service name as in `limits`. |
| `host` | Host name including the port if the URL specifies one. |
| `costs` | JSON object mapping action names to whole-number prices. |
| `expires` | Time when the list requires a refresh. NULL means a refresh is due. |
| `fetch_attempt` | ID of the attempt retrieving the list. |
| `fetch_until` | Time when another session may take over retrieval. |
| `failures` | Count of unsuccessful fetches under section 7.2. |
| `ask_after` | Earliest time to retry a failed fetch. |
| `missing_after` | Earliest time a missing action may trigger a refresh. |

### `sharing`

The user's `--slow` and `--unseen` settings determine the share under
[section 4.3](#43-sharing-with-other-tools).

| Column | Meaning |
| --- | --- |
| `service` | Service name as in `limits`. |
| `domain` | Server domain as in `limits`. |
| `total_tools` | Total number of tools sharing the account. |
| `unseen_tools` | Number of those tools outside Sagegrass. |
| `set_by` | Session that submitted the setting. |
| `set_at` | Time the session submitted the setting. |
| `last_live` | Last use of this service by a session. A session MUST update this field on exit as well. |
| `disagreement` | 1 when two sessions disagree and the more cautious setting applies. |

### `pauses`

| Column | Meaning |
| --- | --- |
| `name` | A label, a service or `*` for all services. |
| `paused` | 1 for a manual pause or 0 for an exception to a broader pause. |

## Test vectors

Each file in [`vectors/v1/`](https://github.com/oatgrass/oatgrass/tree/main/packages/sagegrass/vectors/v1) contains one JSON object. Vector
limits isolate individual rules and can differ from the [service profiles](#known-services).

| Field | Meaning |
| --- | --- |
| `protocol` | First protocol version to which the vector applies. |
| `about` | Rule or scenario under test. |
| `start` | Optional initial state. Execute the `sql` statements on a new, empty v1 file before the first step. |
| `steps` | Operations to execute in order. |
| `rows` | Optional expected final rows, sorted by the first two columns. Compare only the named columns. An empty list requires an empty table. |

Each step specifies a boot-clock time (`at`), a session ID (`client`) and
an operation (`do`). A step MAY override the session's `library` and `protocol`.
The `expect` field gives the required answer or the fields to compare. Compare times and durations to within 0.001 seconds.

If `"error": true`, the implementation MUST reject the file without changing
it. Other values of `error` identify the reason for rejecting the attempt.
The possible values are
`costs_too_much`, `not_listed`, `no_cost_list`, `unreported` or `already_sent`.

| `do` | What happens |
| --- | --- |
| `join`, `leave` | The session records or removes its row. |
| `sql` | The test runner executes the supplied statements. |
| `limits`, `common_limits` | The session declares its limits or reads the strictest combined limits. After its rows were removed, a vector declares them again, as [section 4.2](#42-combining-limits) requires. |
| `agreed_protocol` | The session determines the common protocol version. |
| `pause`, `resume`, `is_paused` | The session changes or checks a manual pause. The target can be a service or a label. Omitting `name` on a change targets all services. |
| `sharing` | The session submits `total` and `unseen`. The result gives T, N and whether the sessions disagree. |
| `ask` | The session requests permission for `attempt` at a known `cost`. Without `cost` on a service that charges, the price is unknown, as for the first cost list request. The decision includes `go` and, for a wait, `wait_seconds`, `ask_again_seconds` and `reason`. |
| `next` | The session requests permission with a price lookup. The result's `what` is `call` or `list`. The step supplies `list_attempt` as the fetch attempt ID. |
| `report` | The session reports an `outcome` for `attempt`, with `retry_after`, `info` (`balance`, `ttl`, `total`) and `date` when supplied. `scope` is given if the attempt's row is missing. A late price is given as `cost`. The answer is the remaining pause in seconds. |
| `store_costs`, `costs_failed` | The session stores a list or records a failure. `answered` means a reply other than a refusal, which counts towards the failure threshold. `login_refused` identifies a rejected login. |
| `reset` | The result indicates whether a sharing setting and a slowdown existed, in that order. |
