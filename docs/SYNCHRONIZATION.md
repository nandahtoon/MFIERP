# Portfolio synchronization and recovery

Version `20.0.11.0.0`, reviewed 2026-12-04. This runbook describes read-only synchronization of Fineract projections into Odoo. Fineract remains authoritative for account state, balances, schedules, transactions and its ledger. [VALIDATION.md](VALIDATION.md) records checks actually performed; this document does not establish live UAT, Enterprise compatibility or target-scale acceptance.

## Read and interpret the status

An MFIERP Administrator opens **Configuration → Fineract Connections**, selects an allowed-company connection and chooses **Synchronize Portfolio**. **Resource Synchronization** shows a read-only row for each of the 13 registered resources after an attempt. Other MFIERP roles cannot read these diagnostic rows or change them through RPC. The connection's aggregate status remains available under the existing connection-read policy.

| Field | Meaning |
| --- | --- |
| State | Outcome of the most recent attempted full read of that resource |
| Last attempt | Start time of that attempt, including a failed attempt |
| Last success | Completion time of the last successful resource read; a failure leaves it unchanged |
| Rows in last successful read | Rows processed by that successful read, including zero for an empty response; not a tenant-wide completeness or unique-record count |
| Last attempt duration | Elapsed seconds for the latest attempt, including a failed attempt |
| Last failure / failed attempts | Most recent failure time and cumulative failure count; a later success retains this history |
| Error category / HTTP status | Fixed redacted category and a valid HTTP status when available; zero means no HTTP status was recorded |

The overall **Last Sync** advances only when all 13 resources succeed. Partial synchronization shows a warning with resource success/failure counts. Successful resources can have a newer last-success timestamp than the overall last-sync time. A failed attempt preserves its previous successful count and timestamp, so assess those fields alongside the latest state and attempt time. A first failed attempt has no successful-read evidence.

## Failure isolation and freshness

Each resource's complete read is applied in one database savepoint. A recognized remote or data-validation failure, including a later-page failure, rolls back every snapshot change from that resource's current attempt and records its failure. Other resources continue. Successful changes and diagnostics commit with the surrounding Odoo transaction; they are not independently durable checkpoints. An unexpected uncaught application/database failure can still roll back the entire transaction.

Remote records require a positive integer source ID; booleans, strings, missing IDs and non-positive IDs are rejected. The reviewed currency, summary and timeline fields must be mappings when present, and status must use a supported shape. Invalid data fails the resource instead of silently omitting a malformed row. Existing financial projections are unchanged.

Snapshots absent from a later response remain as history. Synchronization does not infer deletion, archive records or prove that a remote record still exists. A portfolio list read updates list freshness; it does not refresh existing account schedule/transaction detail rows. Check **Financial Details Updated** separately and use the account's explicit detail refresh when needed. A resource success timestamp is not proof of current financial detail or command completion.

## Recover a failed read

| Error category | Administrator action |
| --- | --- |
| Connection Configuration | Check the archived/active state, reviewed connection settings and deployment-supplied credential references through the normal deployment procedure. No credential value is stored in diagnostics. |
| Remote Authorization | Have the deployment owner verify the correct tenant/service account and read permission for the named resource. A successful office connection test does not prove all resource permissions. |
| Remote Rate Limit | Wait for upstream capacity and follow the approved service limit procedure before a deliberate read retry. No automatic rate-limit backoff is implemented. |
| Remote HTTP Failure | Use the recorded status and authorized upstream monitoring to investigate; retain old snapshots until a successful read. |
| Remote Read Failure | Check connectivity, TLS, response size/format and page limits through authorized monitoring. The diagnostic deliberately omits raw exception details. |
| Invalid Remote Data | Compare the resource response contract and deployed Fineract version with the reviewed source. Correct or independently review the mismatch before retrying. Do not edit cached rows to hide it. |

After resolving the cause, run the full synchronization again and review every resource. It restarts from the first page and rereads all resources. This is a read retry, not permission to resend a financial command. Unknown financial dispatch outcomes retain the separate [outcome-verification procedure](OUTCOME_VERIFICATION.md).

A full sync and connection identity changes share a non-waiting connection row lock. Another manual attempt reports that the connection is busy; a scheduled attempt skips it without replacing its active worker's diagnostics. Wait for the running action to finish and inspect its status before a deliberate retry. This does not serialize all manual detail refreshes or promise global concurrent-upsert safety.

Company, API URL, tenant, environment and expected version/commit cannot be changed after snapshots, commands, datatable contracts or any synchronization status exists. Even a failed first attempt establishes history. Create a separately reviewed connection for a different identity or runtime pin; do not delete diagnostic history to repoint an existing connection.

## Bounds and remaining WP07 work

The existing transport still sends `paged=true`, an ID sort and 200-row limit/offset requests, with at most 50 pages for a paged response. Reaching that limit before completion fails the resource and rolls back its current attempt. An array response is consumed once as a whole response; the page-count/200-row bounds do not cap its number of rows. The existing 8 MiB HTTP-response bound still applies.

Pinned source review distinguishes seven array resources, four paged resources and two switchable resources. This increment does not implement endpoint-specific modes or change the existing request parameters/array fallback. It must not be described as a reviewed 10,000-row cap for every resource. See [source references](SOURCES.md#wp07-synchronization-review--2026-12-04).

Durable page checkpoints/resume, source-supported incremental filters, endpoint-specific pagination, rate-limit backoff, global concurrent-upsert handling, approved deletion/retention policy, representative load and restore drills remain open under [issue #4](https://github.com/nandahtoon/MFIERP/issues/4) and [WP07](parity/WORK_PACKAGE_PLAN.md). Office restrictions still require the approved policy in issue #3. This narrow increment adds visibility and failure isolation without closing those work packages or promoting financial, edition or operator acceptance.
