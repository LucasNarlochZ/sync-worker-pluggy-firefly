# finance-worker

Synchronize MeuPluggy transactions into a self-hosted Firefly III instance. Firefly III owns accounts, categorization, budgets, tags, notes, and reporting. The worker runs as one polling process and stores integration state in SQLite. It requires no listening ports.

## Configure and deploy

1. Connect your banks at [Meu Pluggy](https://meu.pluggy.ai/). In the Pluggy Dashboard, open your application's Demo, choose **Connect Account**, and select the **MeuPluggy** connector. Copy each connected item's ID from the Demo and the application's client credentials from the Dashboard. Enter the IDs as a comma-separated list. MeuPluggy refreshes the bank data roughly every 24 hours. Renew authorization through the connector when needed, then check whether any item or account IDs changed. [Official MeuPluggy guide](https://docs.pluggy.ai/pt/docs/guides/meu-pluggy-personal-use)
2. In Firefly III, open **Profile → OAuth → Personal Access Tokens** and create a token for the account that owns the financial administration. Use a private URL reachable from the worker container, such as the Firefly III server's Tailscale DNS name or IP. Test reachability with `doctor`. With Tailscale on the Docker host, ensure containers can resolve the name and route to the tailnet. If Firefly III runs on the same Docker host, `host.docker.internal` maps to the host gateway. Prefer HTTPS for the configured Firefly III base URL.
3. On a fresh checkout, create `.env` and restrict its permissions. For an upgrade, keep the existing file and add `SYNC_INTERVAL_MINUTES`, `RETRY_BASE_DELAY_SECONDS`, and `RETRY_MAX_DELAY_SECONDS` as needed. Existing Pluggy, Firefly III, Discord, and reconciliation settings still apply.

```sh
cp -n .env.example .env
chmod 600 .env
${EDITOR:-vi} .env

docker compose build worker
docker compose run --rm worker migrate
docker compose run --rm worker accounts discover
docker compose run --rm worker accounts firefly
```

Create any needed accounts in Firefly III and repeat the following command for each source account. Checking and savings accounts use Firefly III asset accounts, and credit cards use asset accounts with the credit-card role. Supported loan, debt, and mortgage accounts use Firefly III liabilities. Currencies must match.

```sh
docker compose run --rm worker accounts map \
  --pluggy-account-id YOUR_PLUGGY_ACCOUNT_ID \
  --firefly-account-id YOUR_FIREFLY_ACCOUNT_ID

docker compose run --rm worker doctor
docker compose run --rm worker bootstrap --dry-run
docker compose run --rm worker bootstrap
docker compose up -d --remove-orphans worker
docker compose exec worker finance-worker status
docker compose logs -f worker
```

Before importing into an existing ledger, add `pluggy:<source-transaction-id>` as the external ID on any existing Firefly III journal you want the worker to adopt. Check the dry-run summary. Two independent purchases with the same date, description, and amount are kept separate. For a replacement Pluggy account, deactivate the former mapping with `accounts unmap --pluggy-account-id OLD_ID`, then map the new ID with an explicitly checked local-date cutoff using `accounts map ... --from YYYY-MM-DD`. Reconnection can change source transaction IDs. Overlapping statements with newly issued IDs require manual reconciliation.

To run directly on Linux with Python 3.12 and uv, use the same `.env` and replace the Docker command prefix with `uv run --locked finance-worker`.

```sh
uv sync --locked
uv run --locked finance-worker migrate
uv run --locked finance-worker doctor
uv run --locked finance-worker sync --dry-run
uv run --locked finance-worker run
```

## Counterparties

For a new withdrawal or deposit, the worker checks your aliases, Pluggy merchant or payment-party metadata, and the normalized description in that order. Matching ignores case and repeated whitespace. The worker strips trailing, explicitly labeled references such as `REF: 123456789` and retains merchant names and meaningful numbers. It looks up existing accounts of the correct type and lets Firefly III create a missing expense or revenue account as part of the transaction. Generic names are `Unknown Expense` and `Unknown Revenue`. Ambiguous or inactive exact-name accounts require review.

Firefly III applies its native rules on creation. Existing descriptions, counterparties, categories, budgets, tags, and notes stay under Firefly III control. Assets, savings, credit cards, liabilities, investment accounts, and goals require explicit setup. [Firefly III OpenAPI specification](https://raw.githubusercontent.com/firefly-iii/api-docs/v6.7.8/dist/firefly-iii-v6.7.8-v1.yaml)

```sh
finance-worker counterparties alias add 'AMAZON MARKETPLACE' Amazon
finance-worker counterparties alias add 'AMAZON BR' Amazon
finance-worker counterparties aliases
finance-worker counterparties list
finance-worker counterparties alias remove 'AMAZON BR'
```

Aliases affect future imports. The list command shows account resolutions recorded from successful imports, including the counterpart Firefly III returned after applying rules.

## Savings products and Piggy Banks

Create the Firefly III checking and savings assets yourself and map the checking account with `accounts map`. For Inter, use one asset for checking and another such as **Inter - Porquinho** for the bank product. In Firefly III create **Emergency Fund** and link it solely to the savings asset in the same currency. The Piggy Bank tracks an allocation within the asset. A BRL 500 contribution transfers BRL 500 from checking to savings and increases the allocation by BRL 500 when Firefly III accepts the full allocation. A withdrawal reverses those movements. Both preserve total net worth and stay outside income and spending reports. Enable inclusion in net worth for both Firefly III asset accounts.

```sh
finance-worker savings discover
finance-worker piggy-banks list
finance-worker savings mappings
```

- **Separate bank account.** If discovery lists the savings account, also register it with `finance-worker accounts map --pluggy-account-id SAVINGS_PLUGGY_ID --firefly-account-id SAVINGS_ID`. Pass `--provider-account-id SAVINGS_PLUGGY_ID` to `savings map`. The worker combines two posted legs with matching amount, currency, nearby dates, and strong reference or account-coordinate evidence into one transfer. Unpaired savings rows require review unless an explicit income rule applies. Keep polling paused during the account and savings setup if the savings account was previously unmapped.
- **Investment position.** Pass `--provider-investment-id INVESTMENT_ID` for a discovered position. The worker validates the selection and compares the published balance during reconciliation. MeuPluggy documents investment and investment-transaction coverage, but authorization and available products vary by connection. An unavailable endpoint or empty list leaves the checking-movement option available. Position values and investment trades alone do not establish the corresponding bank cash movement. [Pluggy connector coverage](https://docs.pluggy.ai/en/docs/connections/connectors-coverage) · [Pluggy investment transactions](https://docs.pluggy.ai/en/docs/products/investment-transactions)
- **Checking movements only.** Omit both optional provider IDs and supply a rules file with descriptions or metadata confirmed on your own statement. Inter Porquinho can use this setup whenever the checking feed has reliable evidence. Discover the actual representation for your item. If the feed lacks reliable evidence, manual review is required and the worker cannot establish the bank balance from that feed alone.

The [Inter Porquinho rules](savings-rules.json) in the repository root match the observed CDB Porquinho checking-account labels. Verify these labels against your own connection before applying them. Each rule requires `kind`, `account` (`source` or `savings`), `direction` (`out` or `in`), and at least one selector. Selectors combine with AND. `description` is a case-insensitive regular expression. `merchant` matches normalized names. `operation` and `reference` match Pluggy values exactly. Use `kind: "review"` when a known statement pattern lacks enough evidence to book the movement. Overlapping rules for different outcomes or products also hold the movement for review. The JSON below illustrates the format with fictional descriptions.

```json
[
  {"kind":"contribution","account":"source","direction":"out","description":"^Confirmed savings contribution$"},
  {"kind":"redemption","account":"source","direction":"in","description":"^Confirmed principal redemption$"},
  {"kind":"income","account":"source","direction":"in","description":"^Confirmed interest retained in savings$"}
]
```

Use `withdrawal` or `redemption` only when the recorded amount represents principal. Use `income` only for a separately identified return genuinely credited to the savings asset. For a separate savings account, configure income against its own feed. The worker records that return as a deposit and leaves the goal allocation unchanged. A mixed redemption or a difference between balances cannot establish a return. Use one authoritative source per movement to avoid duplicate booking.

```sh
finance-worker savings map --source-account-id SOURCE_ID --savings-account-id SAVINGS_ID \
  --piggy-bank-id GOAL_ID --rules-file savings-rules.json --dry-run
finance-worker savings map --source-account-id SOURCE_ID --savings-account-id SAVINGS_ID \
  --piggy-bank-id GOAL_ID --rules-file savings-rules.json
```

Repeat for each product, giving each a distinct savings account and goal. The Piggy Bank ID is optional. Mapping and unmapping change local configuration only. `finance-worker savings unmap --mapping-id MAPPING_ID` deactivates the product and retains its audit history.

When running the command in an existing Compose worker, pass the host file through standard input. Run this from the repository root.

```sh
docker compose exec -T worker finance-worker savings map \
  --source-account-id SOURCE_ID --savings-account-id SAVINGS_ID \
  --piggy-bank-id GOAL_ID --rules-file /dev/stdin --dry-run < savings-rules.json
```

### Initialize before polling

Choose a first import date. For an opening balance, that date is the first date **after** the period covered by the balance. Set the opening balance and goal allocation in Firefly III first. Initialization verifies the savings ledger balance and allocation against your explicit amounts and records the cutoff in SQLite.

```sh
finance-worker savings initialize --mapping-id MAPPING_ID --from YYYY-MM-DD \
  --opening-balance 500.00 --opening-allocation 500.00 --dry-run
finance-worker savings initialize --mapping-id MAPPING_ID --from YYYY-MM-DD \
  --opening-balance 500.00 --opening-allocation 500.00 --confirm
finance-worker sync --dry-run
```

For historical reconstruction, omit both opening amount options and choose the first date covered by reliable available history. The worker requires an empty savings ledger and zero allocation before reconstruction. The strategies are mutually exclusive per mapping. Transactions matched to a savings product before its cutoff are excluded from import. A two-leg transfer crossing the cutoff goes to review.

### Allocation verification and recovery

```sh
finance-worker piggy-banks status --piggy-bank-id GOAL_ID
finance-worker transactions pending-review
finance-worker reconcile --dry-run
```

The worker sends the Piggy Bank ID only on the original transfer request with Firefly III rules enabled. Avoid a Firefly III rule that also allocates that same transfer to the same goal. SQLite records the source transaction, Firefly III journal, and verified Piggy Bank event. A failed event read retries on later polls, including after a restart. A confirmed missing, duplicate, or mismatched event goes to review. Firefly III may cap contributions at the goal target and withdrawals at the available allocation.

The transaction update schema offers no Piggy Bank association field and the events endpoint is read-only. If the financial transfer exists and the native event is missing, inspect the transfer and allocation in Firefly III and correct the goal there if appropriate. A manual allocation adjustment can lack a journal link, so the worker may continue reporting the discrepancy. The worker never creates an extra transfer to repair an allocation. Reconciliation also reports inactive or invalid savings mappings, missing transfers and counterparties, duplicate mappings, and source-to-ledger balance discrepancies when both balances are available. It preserves manual changes and historical records. [Firefly III API](https://api-docs.firefly-iii.org/) · [Versioned API specification](https://raw.githubusercontent.com/firefly-iii/api-docs/v6.7.8/dist/firefly-iii-v6.7.8-v1.yaml)

## Polling and reconciliation

The worker migrates SQLite before startup, then polls immediately. It waits `SYNC_INTERVAL_MINUTES` between completed runs, 60 minutes by default. Every 24 hours by default, one poll performs full reconciliation through the same synchronization pipeline. Bootstrap and manual reconciliation check existing Firefly III records, while regular polls can skip remote journal reads for unchanged source fingerprints. If the host was offline, the next run reads the available history again and imports late arrivals even when their financial date predates the last run.

Pluggy's item response exposes `lastUpdatedAt` and consent expiry. The timestamp identifies the last upstream synchronization. The API contract gives no guarantee that this timestamp changes for every transaction revision, so the worker treats it as health information and reads the complete available history through the paginated transaction endpoint. An item with expired consent, required bank interaction, or incomplete source data is reported in status or notifications. Empty history leaves previous imports in place. The worker reads Pluggy and lets MeuPluggy manage bank refreshes. [Pluggy item API](https://docs.pluggy.ai/en/reference/items/items-retrieve) · [Pluggy transactions](https://docs.pluggy.ai/en/docs/products/transactions)

A lock beside SQLite serializes scheduled runs and CLI commands against the same database. Keep the volume on a local filesystem with working file locks. The Compose service has an automatic restart policy and a process-level health check. Use `status` to see whether polls are succeeding, including recent execution history, transaction failures, item consent, and the last successful item sync and full reconciliation.

### Settings

| Setting | Default or format |
| --- | --- |
| `PLUGGY_CLIENT_ID`, `PLUGGY_CLIENT_SECRET`, `PLUGGY_ITEM_IDS` | Pluggy application credentials and comma-separated item IDs |
| `FIREFLY_BASE_URL`, `FIREFLY_ACCESS_TOKEN` | Private instance URL and personal access token |
| `FIREFLY_EXPENSE_ACCOUNT_ID`, `FIREFLY_REVENUE_ACCOUNT_ID` | Optional legacy counterpart IDs for explicitly mapped liabilities |
| `DATABASE_URL` | `sqlite:///./data/finance.db` locally. Compose uses `/app/data/finance.db` in its named volume. |
| `SYNC_INTERVAL_MINUTES`, `RECONCILIATION_INTERVAL_HOURS` | `60`, `24` |
| `MAX_RETRY_ATTEMPTS` | `5` attempts for safe requests and the threshold for repeated transaction-failure notifications |
| `RETRY_BASE_DELAY_SECONDS`, `RETRY_MAX_DELAY_SECONDS` | `2`, `60` seconds for exponential backoff with jitter |
| `DISCORD_WEBHOOK_URL` | Empty by default. An optional Discord URL sends outbound notifications. |
| `LOG_LEVEL`, `TIMEZONE` | `INFO`, `America/Sao_Paulo` |

## Financial behavior

- Pluggy amounts are decoded directly as decimals. The worker uses the source account type and transaction metadata to determine direction and imports posted entries. Firefly III's native rules run when a journal is created.
- Bank and credit-card purchases are withdrawals. A card-bill payment and the corresponding bank debit become one transfer when exactly one eligible pair can be identified using mapped accounts, amount, currency, direction, date proximity, and available payment metadata. Internal transfers require similarly corroborated evidence. The incoming side shares the local journal mapping of the outgoing side. Foreign-currency mismatches, uncertain transfers, and insufficiently identified bill payments go to review.
- New journals receive `external_id=pluggy:<source-transaction-id>`. On later source changes the worker can update the amount and transaction date. Firefly III owns categories, budgets, tags, notes, descriptions, account associations, and manual classifications. Reconciliation flags a missing or changed Firefly III link for review and does not recreate a previously linked journal automatically. [Firefly III API reference](https://api-docs.firefly-iii.org/) · [Verified OpenAPI spec](https://raw.githubusercontent.com/firefly-iii/api-docs/v6.7.8/dist/firefly-iii-v6.7.8-v1.yaml)

## Recovery and operations

| Command | Effect |
| --- | --- |
| `run` | Run migrations, poll immediately, and continue on the configured schedule. May write transactions. |
| `sync` | Poll once and apply new or changed transactions. |
| `bootstrap [--item-id ID] [--from YYYY-MM-DD]` | Import available history within the requested scope. The date limits that invocation. Use a mapping cutoff for a persistent date restriction. |
| `reconcile` | Verify source history and existing Firefly III links and apply safe changes. |
| `doctor`, `status` | Check configuration and connectivity, or inspect local state, respectively. |
| `accounts discover`, `accounts firefly`, `accounts mappings` | Inspect available source accounts, Firefly III accounts, and active mappings. |
| `accounts map`, `accounts unmap` | Change local account mappings while preserving existing transaction links. |
| `transactions failed`, `transactions pending-review` | Inspect durable failures and review reasons. |
| `transactions retry [ID]` | Re-read source history and retry one transaction or all pending failures. |
| `migrate` | Upgrade the existing SQLite database in place. |

`sync`, `bootstrap`, `reconcile`, and `transactions retry` accept `--dry-run`. Preview runs read both APIs and SQLite. They make no ledger writes, send no notifications, and do not update run history.

Safe requests retry temporary failures with bounded exponential backoff and jitter. The worker respects a longer `Retry-After` by deferring that operation. Failed transaction writes are recorded with the source ID, attempt count, and next eligible retry time. The next poll can retry an available source record, and a manual retry can bypass local backoff. Other transactions continue through the run. Review reports and repeated failure notices are deduplicated when Discord is configured. [Pluggy rate limits](https://docs.pluggy.ai/en/reference/rate-limits)

Before sending a Firefly III create, the worker saves a local write intent. If the response is lost or the process exits before committing the mapping, later runs search Firefly III by the exact external ID and recover the journal when found. If no result is visible, the intent remains held. After independently confirming the original create did not commit, run `transactions retry ID --confirm-absent` to release the hold and retry. The command also searches Firefly III before releasing the intent. An ambiguous response to a journal update is resolved by re-reading the journal before applying fields again.

### Upgrading an existing database

Keep the existing `finance-data` volume and take a consistent SQLite backup before upgrading. The deployment command removes obsolete containers from the Compose project while retaining the volume. Revision `0002_polling` adds run history, item synchronization timestamps, and per-transaction failures while preserving account mappings, transaction mappings, existing write intents, and notification state. Revision `0003_retire_inbox` drops the old inbox once it is empty of outstanding work or a full reconciliation verifies that outstanding transaction IDs were recovered. Any receipt whose coverage cannot be proven, including link-only receipts and transactions outside available history, remains in the dormant legacy table. `status` reports the remaining count. The scheduler can continue polling while this migration is deferred. Revision `0004_savings` adds counterparty aliases and resolutions, savings mappings, and allocation verification state. It preserves existing records. Savings configuration and alias management become available after the legacy inbox migration completes.

### Consistency and privacy

Firefly III does not provide an atomic create-and-record operation shared with SQLite. Run one worker per database and keep it as the only importer using the `pluggy:` identifier namespace. Imports performed separately or with fresh source IDs across reconnects may require manual matching. Pluggy provides a finite history window. Older failures remain visible when the current source no longer returns those transactions. Transfers that cannot be supported by the available statement evidence require a human decision.

SQLite contains operational records, including source identifiers and source-owned monetary fields. Restrict database and backup access. Keep credential-bearing environment files private. JSON logs omit secrets, bank account numbers, and transaction descriptions. Discord summaries contain counts or review reasons and never include credentials or amounts.

## Development checks

```sh
uv sync --locked
make check
FINANCE_ENV_FILE=.env.example docker compose config --quiet
```

Tests use mocked HTTP APIs and temporary SQLite databases. They require no financial-service credentials.
