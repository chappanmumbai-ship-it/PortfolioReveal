# Aavishkar — Low-level design

**Status:** Final. Version 1.0. Read with the [high-level design](hld.md).

This is the build contract for the local first release: two services, the normalized holding, versioned loads, tree blends, and the aggregation rules. What-if execution and limit alerts are specified so they can be added later. They are not built first.

## 1. Processes on the local machine

| Process | Listens | Role |
| --- | --- | --- |
| PostgreSQL | local socket or `5432` | Databases `aavishkar_holdings` and `aavishkar_analytics` |
| Holdings API | `127.0.0.1:8001` | Portfolios, ingestion, versions, tags |
| Holdings worker | none | Claims ingestion jobs |
| Analytics API | `127.0.0.1:8002` | Exposure, look-through, limits |
| Ollama | `127.0.0.1:11434` | Local model, only when a file needs it |
| Web | `127.0.0.1:3000` | Browser client. Calls the two APIs |

Statement files live in a local directory named by `STATEMENT_DIR`. Analytics reaches Holdings at `HOLDINGS_BASE_URL`, default `http://127.0.0.1:8001`.

There is no message queue. The worker polls the Holdings job table. Analytics reads Holdings over HTTP when a user asks for exposure.

## 2. Code layout

```text
packages/kernel/                  # Decimal money, currency, ids. No database
services/holdings/
  api/
  modules/identity|portfolio|ingestion|audit/
  platform/db|storage|jobs|llm|figi/
services/analytics/
  api/
  modules/exposure|reference|marketdata|lookthrough|limits/
  platform/db|holdings_client|fx/
apps/web/
```

Each module exposes `public.py` and keeps SQL in `repo.py`. Domain code does not import FastAPI, the database driver, or the model client.

Ports that a later deployment may replace:

| Port | First adapter | Later adapter |
| --- | --- | --- |
| Holdings repositories | PostgreSQL | Another database |
| Analytics repositories | PostgreSQL | Another database |
| Statement storage | Local directory | Object storage |
| Job claim | Holdings job table | A queue, if hosting needs one |
| Model | Ollama | Another model behind the same JSON schema |
| FX | Frankfurter | Another rate source |
| Identifier map | OpenFIGI | Another mapper |

Exposure math stays in Analytics application code. It is not a SQL view. That is what lets the database change without changing the weights.

PostgreSQL-only features, including `SKIP LOCKED` and partial unique indexes, stay inside the PostgreSQL adapter. A replacement adapter must still commit a version in one transaction and let only one worker claim a job.

## 3. Kernel

| Type | Rule |
| --- | --- |
| `Money` | `Decimal` plus ISO 4217. Never `float` |
| `Quantity` | Signed `Decimal`. `10.125` and `0.0001` are valid |
| `Currency` | ISO 4217 |
| `Country` | ISO 3166-1 alpha-2 |
| `AsOf` | Calendar date |
| `LoadedAt` | Timestamp set at commit |

| Use | Storage |
| --- | --- |
| Quantity | `numeric(28, 10)` |
| Price, market value, average cost | `numeric(24, 8)` |
| FX rate | `numeric(20, 10)` |
| Weights and HHI | `numeric(12, 8)` |

Zero quantity is rejected. More than 10 decimal places is rounded half-even and warned. A short is stored as a negative quantity. APIs return quantities and money as strings.

## 4. Normalized holding

This is the contract between ingestion, the Holdings read API, and Analytics. A CSV, spreadsheet, PDF, JSON file, or image all become this shape.

```json
{
  "holding_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
  "portfolio_id": "leaf-or-tree-id",
  "source_portfolio_id": "leaf-id",
  "account_id": "account-id",
  "version_id": "version-id",
  "version": 2,
  "as_of_date": "2026-03-31",
  "loaded_at": "2026-04-02T09:15:00Z",
  "line_no": 14,
  "instrument_id": "instrument-id-or-null",
  "identifiers": [
    { "type": "isin", "value": "US67066G1040" },
    { "type": "figi", "value": "BBG000BBJQV0" },
    { "type": "cusip", "value": "67066G104" },
    { "type": "ticker", "value": "NVDA", "mic": "XNAS" }
  ],
  "name": "NVIDIA CORP",
  "asset_class_hint": "equity",
  "quantity": "10.125",
  "native_currency": "USD",
  "price": "875.10",
  "market_value": "8860.3875",
  "average_cost": "450.20",
  "member_weight": "1",
  "resolution_status": "resolved",
  "tags": { "strategy": "core" },
  "source_ref": { "sheet": "Holdings", "row": 14, "page": null }
}
```

Rules:

- `quantity`, `price`, `market_value`, `average_cost`, and `member_weight` are strings.
- `market_value` is the statement value after any tree member weight. On a leaf read, `member_weight` is `"1"`.
- `identifiers` lists every identifier the statement or resolver supplied. Missing types are omitted.
- `tags` is the effective map: a later overlay replaces the file value for that key.
- On a tree read, `source_portfolio_id` is the leaf the line came from.
- Unresolved lines are still returned, with `instrument_id` null and `resolution_status` `unresolved`.

The positions response wraps these lines with `kind`, `base_currency`, `mixed_as_of`, and the version list (`version_id`, `as_of_date`, `version`, `loaded_at`).

## 5. Holdings data

`organisations`, `users`, `memberships`, `api_keys` — identity. A local install still creates one organisation and one owner.

`portfolios` — `id`, `organisation_id`, `name`, `kind` (`leaf` or `tree`), `base_currency`, `created_at`.

`portfolio_members` — `parent_id`, `child_id`, `member_weight` default `1`, in `(0, 1]`. Parent must be a tree. Depth at most 5. Cycles rejected with `409` / `cycle`.

`custody_accounts` — leaf only. `label`, `broker_name`, `market_code`, `account_mask` (last 4 characters).

`position_versions` — `id`, `account_id`, `as_of_date`, `version`, `loaded_at`, `ingestion_job_id`, `is_latest`, `created_by`. One `is_latest` row per `(account_id, as_of_date)`. Unique `(account_id, as_of_date, version)`.

`positions` — the stored form of the normalized holding, plus `raw_symbol`, `raw_exchange`, `raw_isin`, `raw_cusip`, `raw_sedol`, `raw_name`, `holding_key`, `source_ref`.

`position_tags` — tags frozen on that version. One value per key.

`holding_tag_overlays` — tags edited after the load. Unique `(account_id, holding_key, tag_key)`. An overlay does not create a version and does not change `loaded_at`.

`holding_key` is `instrument:{instrument_id}` when resolved, else `raw:{isin}`, else `raw:{symbol}|{exchange}|{name}`.

`instruments` — `id`, `name`, `asset_class`, `listing_country`, `issuer_country`, `quote_currency`.

`instrument_identifiers` — `instrument_id`, `id_type` (`isin`, `figi`, `cusip`, `sedol`, `ticker`), `value`, `exchange_mic`. Ticker uniqueness includes the exchange. Other types are unique on `(id_type, value)`.

Asset class: `equity`, `etf`, `mutual_fund`, `bond`, `cash`, `derivative`, `other`, `unknown`.

### Latest read

For a leaf, each account contributes the `is_latest` version with the greatest `as_of_date`. For a tree, walk members, apply the product of member weights, and reject `duplicate_leaf` if one account is reached twice. Attach effective tags. `mixed_as_of` is true when statement dates differ.

`GET` of a specific `version_id` returns that immutable load and requires `versions:read`. The default read never returns a superseded version.

A replacement commit, in one transaction: next version number, previous `is_latest` set false, new version inserted with `loaded_at`, positions and file tags inserted. Old rows are not deleted.

## 6. Identifier resolution

First match wins:

1. ISIN.
2. FIGI.
3. CUSIP, if this statement or an earlier one already stored that CUSIP.
4. SEDOL, on the same rule.
5. Ticker plus exchange, after aliases such as `NASDAQ` → `XNAS`, `HKEX` → `XHKG`, `NSE` → `XNSE`, `BSE` → `XBOM`.
6. Exact name, only if one instrument matches.
7. Otherwise unresolved. The line is kept. No instrument is invented.

OpenFIGI may be called with a ticker and exchange, or with an ISIN, to fill a FIGI. A failed lookup leaves the line as it is. CUSIP and SEDOL are stored only when the user’s statement contains them. The first release does not download a CUSIP or SEDOL master file.

Cash lines become `resolution_status = cash`. A user can set the instrument during review (`manual`).

## 7. Analytics data

`classifications` — one row per `instrument_id`: `scheme` (`local`), `sector`, `industry_group`, `industry`, `sub_industry`, `source` (`statement`, `manual`, or `alias`). The first release does not require a GICS licence. Sector names come from the statement or from a local map.

`sector_aliases` — raw statement wording to sector and optional industry.

`themes` and `instrument_themes` — curated labels such as AI infrastructure. The ingestion model cannot write them. User tags are a separate dimension.

`fund_constituents` — `fund_instrument_id`, `as_of_date`, `constituent_instrument_id`, `weight`, `source`. Weights in `(0, 1]`, sum at most 1. Use the latest set on or before the statement date.

`fx_rates` — `rate_date`, `base`, `quote`, `rate`, `source`. Frankfurter is the first source. Store the rate, the date, and the source. Use the statement date or the latest prior rate within 5 calendar days. Cross through USD when needed. A missing rate leaves the line unconverted.

`prices` — optional. Used only when the statement has quantity and no market value and no price. The first release may leave this table empty. Those lines stay unvalued.

`analytics_limits` — portfolio id, metric (`weight`, `top1`, `hhi`), dimension, optional `tag_key`, optional bucket, operator, threshold, enabled. No default threshold is compiled into the service.

`exposure_snapshots` — cached payload for the latest view, keyed by portfolio, look-through flag, and tag key. A fingerprint of version ids, member weights, tag overlay times, constituent sets, and FX rows decides whether to recompute.

## 8. Aggregation

Analytics calls Holdings for the normalized holdings of the leaf or tree. Member weights are already applied.

**Native value of one line**

1. Statement `market_value`, if present.
2. Else `quantity * price`, if both are present.
3. Else `quantity *` a stored price, if one exists.
4. Else the line is unvalued.

**Base value**

`value_base = native_value * fx(native_currency → portfolio base, as_of_date)`.

If FX is missing, the line is unconverted. Unvalued and unconverted lines are returned in the counts and excluded from the weight denominator.

**Look-through**, when requested:

- Not an ETF or mutual fund: keep the line.
- No constituent set: keep the line, `look_through_status = unavailable`.
- Otherwise emit `parent_value * weight` for each constituent, copy the parent’s tags, and use the constituent’s sector, industry, country, and currency. Recurse up to depth 5. A cycle stops that branch. A set that sums to less than 1 emits a residual slice.

**Bucket sum**

For a partition dimension, add `value_base` of every included line or slice whose key matches. Weight = bucket sum / sum of included `value_base`.

| Dimension | Key |
| --- | --- |
| Asset class | Classification, else hint, else `unknown` |
| Sector, industry | Local classification, else `Unclassified` |
| Market | Account market |
| Country | Issuer country, else listing country, else account market |
| Currency | Native currency |
| Tag | Effective value for the requested key, else `Untagged` |
| Theme | Full value in each theme. Not a partition |

Do not add native values across currencies. Do not use quantity as the exposure weight. Do not use average cost as the exposure value.

**Concentration**, for each partition: largest weight, sum of the top five weights, Herfindahl index `sum(weight^2)`, and effective count `1 / HHI`. A breach is reported only when an enabled limit row matches.

## 9. Ingestion

Job states: `uploaded` → `extracting` → `interpreting` → `resolving` → `needs_review` or `ready` → `committed`. Failure from the working states is `failed`.

The worker claims one `uploaded` job. CSV, XLSX, and JSON use parsers. PDF uses pdfplumber, then the local model only for pages or columns the parser cannot map. The model must return the holding fields as JSON, with numbers as strings. One retry, then `failed` / `llm_schema`.

### Images

Accepted types: `image/jpeg`, `image/png`, `image/webp`, `image/heic`. `detected_format` is `image`. One job may contain one image or several images of the same statement, in upload order. Each image is one page.

1. Store the original bytes unchanged.
2. Apply EXIF orientation and write a working copy. The long edge of the working copy is at most 2000 pixels. The original is what audit keeps.
3. Send each working copy to the local vision model. The model returns the same holdings JSON as a PDF extract: statement date, identifiers, fractional quantity, currency, price, market value, tags, and `source_ref` with the image index.
4. If the vision model is not available, the job fails with `vision_unconfigured`. A spreadsheet path does not depend on it.
5. An image job always ends in `needs_review`, even when every field is present. Commit stays blocked until the user confirms the rows.

A photo that cannot be decoded fails with `unreadable_image`. A job whose images together exceed 25 MB fails with `413`. Each original image is kept in the statement folder beside the other uploads.

`source_ref` for an image line is `{ "image": 1, "row": null }`. Image index starts at 1.

Review is required when quantity is missing, zero, or not a decimal; market value and price are both missing; currency or statement date is missing; confidence is below `0.80`; no account is bound; the file repeats an ISIN or a ticker plus exchange; or the job came from an image.

Commit writes a Holdings version only. It does not call Analytics. Destination `scenario` is rejected in the first release.

Column aliases include `Symbol`, `Qty`, `Quantity`, `Units`, `Market Value`, `ISIN`, `CUSIP`, `SEDOL`, `CCY`, and `tag:<key>`.

## 10. HTTP

Holdings, port 8001:

| Method | Path |
| --- | --- |
| POST | `/v1/auth/register`, `/v1/auth/login`, `/v1/auth/introspect` |
| POST, GET | `/v1/portfolios` |
| GET | `/v1/portfolios/{id}` |
| POST | `/v1/portfolios/{id}/accounts` |
| POST | `/v1/portfolios/{id}/members` |
| GET | `/v1/portfolios/{id}/positions` |
| GET | `/v1/portfolios/{id}/versions/{version_id}` |
| PUT | `/v1/accounts/{account_id}/tags` |
| POST | `/v1/ingestions` |
| GET | `/v1/ingestions/{id}`, `/v1/ingestions/{id}/proposals` |
| PATCH | `/v1/ingestions/{id}/proposals/{proposal_id}` |
| POST | `/v1/ingestions/{id}/commit` |

Analytics, port 8002:

| Method | Path |
| --- | --- |
| GET | `/v1/portfolios/{id}/exposures` |
| GET | `/v1/portfolios/{id}/concentration` |
| PUT | `/v1/funds/{instrument_id}/constituents` |
| POST, GET | `/v1/portfolios/{id}/limits` |
| PATCH | `/v1/limits/{id}` |

Exposure query: `look_through`, optional `on`, optional `version_id`, optional `tag_key`. The portfolio id may be a leaf or a tree.

Errors use `{ "error": { "code", "message", "details" } }`. Another organisation’s id returns 404. A bad state returns 409. A business rule returns 422.

Local internal use still logs in. The session is a token signed by Holdings. Analytics verifies that token.

## 11. Audit

Holdings writes `audit_events` in the same transaction as upload, review edit, commit, tree change, and tag overlay. A commit event stores `version_id`, `version`, `as_of_date`, and `loaded_at`. Superseded position rows are the history of the book.

## 12. Tests that lock the rules

- `10.125` survives ingest as a decimal.
- A second load of the same account and statement date becomes version 2. Version 1 remains readable by id and is absent from the default read.
- A tree returns the union of its leaves. A cycle is rejected. Member weight `0.5` halves quantity and market value.
- USD and HKD lines are converted before they are added. The sector total is not the sum of the native amounts.
- A missing FX rate increments `unconverted_count` and is left out of the weight.
- Look-through of weights `0.7` and `0.2` emits two slices and a `0.1` residual. A missing constituent file keeps the fund line and increments the unavailable count.
- An overlay tag changes the latest view and does not insert a version.
- Holdings commit succeeds with Analytics stopped.
- With no limit rows, concentration is not flagged.
- A JPEG holdings photo becomes proposed holdings in the normalized shape, and the job stays in `needs_review` until the user confirms it.
- An unreadable image fails with `unreadable_image` and writes no version.

## 13. Build order

1. Local PostgreSQL, kernel, identity.
2. Leaf portfolios, accounts, trees.
3. CSV and XLSX ingest, fractional quantities, tags, versioned commit.
4. Latest read and version read.
5. PDF, images, and the local model.
6. Identifier resolution and OpenFIGI.
7. Analytics, Frankfurter FX, exposure for a leaf and a tree.
8. Constituent files and look-through.
9. Limit rows.
10. Local web screens against the two APIs.

Step 3 is the first usable slice on the local machine: a file in, a versioned book out, older loads still stored.
