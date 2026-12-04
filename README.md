# Value Investment System

A local value investing research pipeline. The first implementation runs the inexpensive stock screen in the [product specification](SPEC.md). It returns two research-priority scores per covered issuer, along with raw financial metrics, source references, and the reasons an issuer qualifies or remains unscored.

## Run the screen

Use Python 3.11 or newer with the IANA time-zone database installed. A clean checkout needs no third-party Python packages. Generate the synthetic data and run the same command used for real snapshots.

```sh
python -m tests.fixture > /tmp/value-screen-snapshot.json
python -m value_screen /tmp/value-screen-snapshot.json \
  --as-of 2024-06-28T16:05:00-04:00 > screen.json
python -m unittest -v
```

The example reports 16 scored issuers and one bank marked for specialist review. Compare each issuer's `routes.value` and `routes.compounder` objects to see eligibility, failed pillar thresholds, scores, and universe percentiles. The reported coverage reconciles to the supplied membership snapshot. Use `--help` for quote and financial age limits, minimum peer count, and route configuration.

## Local input format

Provide a JSON object with the four entries below. Use ISO dates for periods and ISO timestamps with UTC offsets for availability. Each `source` identifies the archived input, such as a filing accession plus section or a price file plus row. Monetary data uses USD in the same units across the whole snapshot. Use JSON null for an unavailable figure and explicit zero for confirmed zeros.

| Entry | Structure and required fields |
|---|---|
| `universe` | Object with `name`, `effective_date`, `available_at`, `source`, and `members`. Each member has `issuer_id`, `security_id`, `ticker`, `sector`, and `kind`. Kinds are `operating`, `bank`, `insurer`, `reit`, and `excluded`. Excluded rows also require `exclusion_reason`. Supply one representative security per issuer. |
| `prices` | Array keyed by `security_id`, with `period` (quote date), `available_at`, `source`, `currency`, `close`, and issuer-wide `market_cap` on a basis compatible with the quote. Include the other share classes in the issuer-wide market cap where applicable. |
| `trailing` | Array keyed by `issuer_id`, with `period` (fiscal period end), `available_at`, `source`, and `currency`. Include trailing twelve-month `operating_income`, `operating_cash_flow`, `capex`, `ebitda`, `interest_expense`, and period-end `debt`, `cash`, `preferred_equity`, and `minority_interest`. |
| `annual` | Array keyed by `issuer_id`, with `period` (fiscal year end), `available_at`, `source`, `currency`, `operating_income`, `operating_cash_flow`, `capex`, `tax_rate` as a fraction, `invested_capital_start`, and `invested_capital_end`. Supply one period end per fiscal year and preserve versions of that period under the same date. |

Import capex as a positive outlay. For normalized records assembled from multiple inputs, use the latest availability timestamp of any contributing input and keep the contributing records in your source archive. A later amendment belongs in a new observation with its real publication timestamp. Keep the prior observation for historical replays. Use the membership file applicable on each cutoff. The screen selects the latest available revision per entity and period, then takes the newest visible period for the quote and trailing metrics.

The pilot uses New York market dates, a seven-calendar-day maximum quote age, a 185-day maximum trailing financial age, and at least 15 valid observations per sector metric. The annual screen inspects up to five periods and requires at least three complete fiscal years. Sector-qualified results use the configured minimums. To change the defaults, pass a JSON file with `value` and/or `compounder` objects containing `weights` and/or `minimums`. A supplied weights object must specify `value`, `quality`, `safety`, and `consistency`, summing to one. A supplied minimums object replaces the thresholds for that route. The report records the effective settings.

## Cash flow to debt

The operating-company report includes `diagnostics.fcf_to_debt`. It divides trailing operating cash flow less capex by total debt. A negative result highlights cash burn after capex, including cases where EBITDA-based leverage and interest coverage look strong. The ratio uses total debt at the financial period end and provides no information about when that debt matures.

The diagnostic includes the numerator, denominator, ratio and status. Confirmed zero debt produces `debt_free` and a null ratio. Missing inputs, negative debt, and missing, stale or incompatible financial statements produce a null ratio and a reason. The diagnostic uses the same point-in-time financial observation as the screen and can be calculated without a market quote. It carries no weight in either research route.

## Implementation boundary

This initial release accepts normalized local data. The test snapshot is synthetic. Automated SEC ingestion, real dated membership and price coverage, budgeted research, valuation and thesis monitoring are subsequent milestones. Research scores are inputs to that later workflow.
