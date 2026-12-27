# Aavishkar — High-level design

**Status:** Final. Version 1.0.
**Product name:** Aavishkar
**Companion:** [Low-level design](lld.md)

Aavishkar collects holdings from several markets, blends them into one book, and shows where the money actually sits: asset class, sector, industry, country, currency, theme, and tags the user attaches to each holding. ETFs and mutual funds can be opened into their constituents so a single fund line does not hide concentration.

The first deployment is local, on one machine, for internal use. The same design can later run as two hosted services. Holdings collection can be offered without Analytics.

## 1. Problem

An investor may hold a Hong Kong account, a US account, and an India account. Each broker app looks diversified on its own. Across the three, the same industry can dominate, and a fund that looks like one line can be concentrated once its holdings are visible. Currency exposure is split across HKD, USD, and INR. Quantities are often fractional: partial shares and fund units.

Aavishkar does not replace the broker. It stores what the user already holds and makes the combined picture explicit. It does not recommend trades.

## 2. System shape

Two services. Each owns its data. They talk over HTTP. There is no message queue between them.

```mermaid
flowchart TB
  User[Browser on this machine]

  subgraph holdings [Holdings service]
    HApi[Holdings API]
    Worker[Ingestion worker]
    HDb[(Holdings database)]
    Files[Statement folder]
  end

  subgraph analytics [Analytics service]
    AApi[Analytics API]
    ADb[(Analytics database)]
  end

  Model[Local model]
  Fx[Frankfurter FX]
  Figi[OpenFIGI]

  User --> HApi
  User --> AApi
  HApi --> HDb
  HApi --> Files
  Worker --> Files
  Worker --> HDb
  Worker --> Model
  Worker --> Figi
  AApi --> HApi
  AApi --> ADb
  AApi --> Fx
```

| Service | Responsibility | Talks to |
| --- | --- | --- |
| Holdings | Users, leaf and tree portfolios, file ingestion, versions, tags, normalized holdings | Its database, the statement folder, the local model, OpenFIGI |
| Analytics | FX conversion, exposure, concentration, fund look-through, stored limits | Holdings API, its own database, Frankfurter |

Holdings never calls Analytics. A statement commit succeeds if Analytics is stopped. Analytics never opens the Holdings database. It asks the Holdings API for the latest book.

An image follows the same path as a PDF. The worker stores the photo, reads holdings from it with the local vision model, and writes the same normalized holding. Image jobs always stop for review before commit.

On the local machine the pieces are processes, not cloud products: PostgreSQL, the Holdings API, the worker, the Analytics API, a statement folder, and Ollama. The browser talks to `localhost`.

## 3. Portfolios

| Kind | Holds | Example |
| --- | --- | --- |
| Leaf | Custody accounts and loaded holdings | US brokerage, India funds |
| Tree | Other portfolios, each with a member weight. No file of its own | All markets = Hong Kong + US + India |

The same holdings read and the same analytics read accept a leaf id or a tree id. A tree has its own base currency. Each position is converted from its native currency into the currency of the portfolio being queried.

A leaf can belong to more than one tree. Cycles are rejected. If the same account is reached twice in one tree, the read fails rather than counting the money twice.

## 4. What the first release includes

**Holdings**

- Leaf portfolios, accounts, and tree portfolios.
- Fractional quantities as decimals.
- Ingestion of PDF, XLSX, CSV, JSON, and images, with a review step before commit. An image is a photo or screenshot of a holdings statement: JPEG, PNG, WebP, or HEIC.
- Custom tags on a holding, from the file or from a later edit.
- Each load stores the statement date `as_of_date`, the commit time `loaded_at`, and a version number for that account and statement date.
- A normal read returns the latest version. Older versions for the same statement date stay stored for audit.
- Instrument identity from the identifiers on the statement, resolved in the order in the low-level design.

**Analytics**

- Exposure and concentration for a leaf or a tree, in that portfolio’s base currency.
- Look-through of ETFs and mutual funds when a constituent file exists for that fund and date.
- Limits stored as rows. No threshold is hard-coded. A read can say whether the current book breaches a stored limit. Alerts are later.

**Later, without changing the holdings contract**

- What-if holdings, overlaid on the latest book, without writing a new holdings version.
- Limit alerts when a new load breaches a limit.
- Value at risk, grouped by the same dimensions, including tags.
- Broker connectors, performance, and a mobile app.
- A hosted deployment, still with the same two APIs.

## 5. Normalized holding

Every imported line becomes one holding in a single shape, whatever the file format was. Numbers travel as strings so a fraction is not rounded by a JSON float. The full schema is in the low-level design.

A holding carries the account, the version, the statement date, the load time, identifiers, fractional quantity, native currency, price, statement market value, asset-class hint, tags, and the sheet or page it came from. Analytics reads this shape. It does not read broker files.

## 6. How aggregation works

Exposure is not a sum of native market values, and it is not a sum of quantities.

1. Take the latest version of each account in the leaf or the tree.
2. Scale quantity and market value by the tree member weights.
3. Value the line in its native currency. Prefer the market value printed on the statement. If that is missing, use quantity times price.
4. Convert that native value into the base currency of the portfolio being queried, using the FX rate for the statement date.
5. If look-through is on, replace an ETF or mutual fund with constituent slices: parent value times constituent weight. Slices keep the tags on the fund line.
6. Add the converted values inside each bucket: sector, industry, currency, tag, and the other dimensions.
7. Weight is bucket value divided by the total that could be valued and converted. Lines with no value, no FX rate, or no fund constituents stay visible and are counted. They are not dropped.

Quantities are summed only when the question is “how many units of this same instrument.” Risk views sum money, after conversion. A theme is a lens: one holding can add its full value to two themes, so theme weights may exceed 100 percent. A tag key with one value is a normal partition.

Cost basis is stored. Exposure uses market value.

## 7. Identifiers

ISIN is the best cross-market identifier when the statement has one. It is not enough on its own. US lines often show a CUSIP, UK lines a SEDOL, and many statements show only a ticker and an exchange. The same company listed in two markets can have two ISINs.

Each instrument gets an internal id. Attached identifiers may include ISIN, FIGI, CUSIP, SEDOL, and ticker plus exchange. Resolution tries ISIN, then FIGI, then a CUSIP or SEDOL already seen on an earlier statement, then ticker plus exchange, then a unique name. OpenFIGI can map a ticker to a FIGI. The first release stores a CUSIP or SEDOL that the user’s own statement contains. It does not buy or redistribute those master files.

## 8. Market data

The first release does not need a paid price feed.

| Need | Source | Cost |
| --- | --- | --- |
| Market value | The statement | None |
| FX | Frankfurter, ECB reference rates, stored with the rate date | None |
| Identifier map | OpenFIGI | None |
| Sector and industry | The statement, or a map maintained locally | None |
| Fund constituents | A file the user supplies | None |
| A missing price | Left unvalued and shown as such | None |

GICS, SEDOL master data, CUSIP master data, and vendor prices that would be shown to other customers are out of the first release. They can be added behind the same reference ports later.

## 9. Storage and a later database change

PostgreSQL is the first database, because it is free and handles the transactions a commit needs. The design does not put SQL in the valuation rules.

- Each module reads and writes through a repository interface.
- PostgreSQL-specific SQL stays in that module’s adapter.
- Exposure math runs in Analytics on holdings fetched over HTTP, not as a SQL report.
- Files go through a storage interface. Locally that is a folder. A hosted deployment can point the same interface at object storage.

Moving to another database means a new adapter and a migration of stored rows. It does not mean rewriting ingestion or exposure. The new store must support a transaction for commit and a way for the worker to claim one job. Those two needs are the portability limit.

## 10. Messages

No message broker is used. Holdings and Analytics are request and response over HTTP. The worker claims ingestion jobs from a table in the Holdings database. That is enough on one machine, and it keeps a second piece of infrastructure off the internal install.

If a later hosted deployment needs Analytics to refresh as soon as a load commits, that notification can be added behind a small event port. The first release does not depend on it. Analytics computes on read.

## 11. Versions

| Field | Meaning |
| --- | --- |
| `as_of_date` | Date the statement claims |
| `loaded_at` | Time the version was committed |
| `version` | 1, 2, 3 for the same account and statement date |

Reloading the same account and statement date writes a new version and keeps the previous one. The default read returns the latest version of the newest statement date on each account. An owner can open an older version by id.

## 12. Security on a local install

The internal install listens on the local machine. Statement files stay in a private folder. Account numbers are reduced to the last four characters before they are stored as the account mask. The local model sees extracted tables and statement images on this machine, not a reason to send files to an outside provider. If a hosted model is ever used, account-number-like text is stripped first.

Every portfolio belongs to an organisation, even when there is one user, so a later hosted or partner deployment does not require a new data model.

## 13. Technology

| Piece | Choice |
| --- | --- |
| Services | Python, FastAPI |
| Database | PostgreSQL, one server, two databases |
| Files | Local folder behind the storage interface |
| PDF, spreadsheets | pdfplumber, openpyxl |
| Images | Local decode, then a local vision model through Ollama |
| Model | Ollama, local |
| FX | Frankfurter |
| Identifiers | OpenFIGI, plus identifiers on the statement |
| Money and quantity | Decimal |

## 14. Decisions locked in this version

1. Two services, two databases, HTTP between them, no message queue.
2. Local machine first, for internal use. Open-source software.
3. Fractional quantities.
4. Leaf portfolios and tree portfolios, same reads for both.
5. Custom tags as an analytics dimension.
6. Versioned loads with `loaded_at`. Default read is the latest version.
7. Aggregation sums converted market value, after member weights and optional look-through. It does not sum raw native values or quantities.
8. ISIN is preferred when present. FIGI, CUSIP, SEDOL, and ticker plus exchange are also stored when the statement has them.
9. Statement market value, free FX, and free identifier lookup. No paid market-data licence in the first release.
10. Repository and storage interfaces, so the database and the file store can be replaced later.
11. ETF and mutual-fund look-through when a constituent file exists.
12. What-if and limit alerts are later. Limits themselves are stored rows.
13. No single risk score, and no investment advice.
