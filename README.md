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

## Plan the research queue

Use the screen report to reserve research slots for one New York market calendar month. The default budget is ten new issuers. The planner alternates between the value and compounder rankings, uses issuer ID to break score ties, takes a dual qualifier once, and fills unused slots from either route. Inspect queued jobs and deferred candidates with their reasons.

```sh
mkdir -p data
python -m value_screen.research plan screen.json --db data/research.sqlite
python -m value_screen.research show 2024-06 --db data/research.sqlite
```

Pass `--budget` to change the number of slots before publishing. Pass `--policy policy.json` to supply optional issuer-level settings. For the synthetic fixture:

```json
{
  "outside_competence": ["CO10"],
  "current_dossiers": ["CO12"],
  "business_models": {"CO15": "consumer_brand"},
  "nominations": [
    {
      "issuer_id": "BANK",
      "reason": "Specialist review",
      "question": "How does the capital buffer behave under stress?"
    }
  ]
}
```

The supported business models are `consumer_brand`, `enterprise_software`, `industrial_supplier`, and `multi_brand`. A company with negative free cash flow gets a capital-protection question first. Other automatic jobs receive a question based on the supplied business model or qualifying route. The job includes evidence to seek, evidence that would challenge the thesis, and the initial source to check. Manual nominations consume the same budget and supply their own question.

Use one database per investor or independent research workflow. The first call to `plan` saves an immutable admission list for that month. Replaying the same report, policy, and budget returns the saved queue. Changes to those inputs require a new monthly cycle or a separate database for experiments. SQLite reserves the slots and stores the jobs in one transaction.

## Collect evidence and review a dossier

Use the cycle and issuer ID from the saved queue. The commands below use the top issuer in the synthetic June cycle. Save a source locally and prepare an evidence record with publication and retrieval timestamps, both with UTC offsets.

```json
{
  "source_url": "https://example.com/filing",
  "published_at": "2024-05-01T10:00:00-04:00",
  "retrieved_at": "2024-06-28T15:00:00-04:00",
  "locator": "Management discussion, working capital",
  "claim": "Quarterly cash consumption is temporary",
  "observation": "The quarter included a seasonal inventory build",
  "direction": "supports",
  "limitations": "The full-year cash outcome is still unknown",
  "reviewer": "Analyst"
}
```

```sh
python -m value_screen.evidence add 2024-06 CO15 --db data/research.sqlite --record observation.json --file filing.txt
python -m value_screen.evidence show 2024-06 CO15 --db data/research.sqlite
```

An evidence observation can support or challenge a claim, or record inconclusive findings. Each research question accepts four distinct URL and file-content pairs. Multiple observations can point to the same archived file without taking another source slot. The database stores document bytes once per SHA-256 hash. Individual files can be up to 10 MiB. The dossier labels evidence published after the screen or collected later so it stays distinguishable from contemporaneous evidence.

Use `assess` to save a JSON record with `conclusion`, `rationale`, `reviewer`, `reviewed_at`, and `evidence_ids`. Conclusions are `supported`, `mixed`, `contradicted`, or `unknown`. Copy the IDs from the dossier. Conclusions other than `unknown` require at least one source observation from that job, retrieved by the review time. Later observations remain visible alongside prior conclusions.

```sh
python -m value_screen.evidence assess 2024-06 CO15 --db data/research.sqlite --record assessment.json
python -m value_screen.evidence source 2024-06 CO15 EVIDENCE_ID --db data/research.sqlite > archived-filing.txt
```

Replace `EVIDENCE_ID` with the ID returned by `add` or `show`. The source command writes the original bytes.

## Real-data pilot

The [SEC pilot](examples/sec-pilot/README.md) shows how to combine public EDGAR annual financials with local historical closes and produce a research queue.

## Value a shortlisted operating company

The [valuation walkthrough](examples/valuation/README.md) describes the case input, earnings-power and DCF calculations, and decision journal. It uses a human-approved business review and the evidence already saved in the dossier.

## Retrieve candidate SEC filings

After planning the queue, the SEC retrieval worker selects filings for issuers with cached submissions from the [SEC pilot](examples/sec-pilot/README.md). Set `SEC_CONTACT` to an organization name and valid contact email. The collection cutoff can follow the screen. Only filings accepted by that cutoff are candidates.

```sh
python -m value_screen.sec_research run 2025-12 --db data/sec-pilot.sqlite   --cache data/sec --as-of 2025-12-19T16:05:00-05:00 --sec-user-agent "$SEC_CONTACT"
python -m value_screen.sec_research status 2025-12 --db data/sec-pilot.sqlite
```

The worker considers the latest annual filing, quarterly filing, and a recent 8-K covering a selected material-event item. It prioritizes the annual report for a cash-shortfall question. It skips unqueued companies and reports missing or unusable cached submissions. The live HP pilot archived a 10-Q, 10-K, and 8-K. Commercial search and Trends sources can still be imported manually.

The database reserves at most four requests per primary research question, including failures, with at most two retries of an individual filing. It reserves a 20-second request allowance per attempt up to 30 minutes per cycle and honors any SEC backoff across runs using the same database. A rerun with the original cutoff continues pending work. A completed archive can also be reused in a later cycle. Use the same database for concurrent workers.

Use the accession from the output to export the archived filing. Give `evidence add` the URL and dates returned by the worker, the exported file, and the observation with a passage reference. The dossier uses the original publication time and the actual retrieval time. The worker archives candidate sources. Evidence interpretation and assessments remain explicit analyst steps.

```sh
python -m value_screen.sec_research source 2025-12 0000047217 ACCESSION   --db data/sec-pilot.sqlite > archived-filing.htm
```

## Monitor holdings and watchlist entries

Track a saved `decision_id` from the decision command or its history. A holding or watch entry stays active across later screens. The monitor compares updated prices with the approved valuation, preserves the original review and decision, and flags material changes before showing a price comparison.

```sh
python -m value_screen.monitor track DECISION_ID --kind holding \
  --as-of 2024-06-30T15:00:00Z --db data/research.sqlite
python -m value_screen.monitor run --as-of 2024-07-01T14:00:00Z \
  --db data/research.sqlite --quotes quotes.json
```

The optional quote file maps issuer IDs to quote records. For example, `{"CO15":{"price":58,"currency":"USD","available_at":"2024-07-01T13:00:00Z","source":"closing-price file"}}` updates the synthetic holding. Quotes are saved and selected by availability. Omit `--quotes` to reuse stored prices, subject to the decision engine's freshness limit.

Record a business event with `python -m value_screen.monitor event CO15 --db data/research.sqlite --record event.json`. Supply `kind` as `material_change` or `filing_release`, plus `summary`, `source`, and `available_at`. An optional `--sec-cache data/sec` on the run command checks the local SEC submissions files for newly accepted quarterly or annual filings. New contrary evidence or a changed assessment also prompts review. The next routine review falls at the earlier of the signed review expiry and 365 days after the review.

The separate monthly review reserve defaults to two issuers. You can set `--review-budget` at the first run for a month. Material changes come first, with holdings taking priority over watchlist entries for the same trigger. An issuer deferred for capacity still appears as **needs research** with its valuation marked stale. Run each month in chronological order. Reserved work can use the existing research dossier.

After reviewing an event, save a new decision and track it with `--resolve-event EVENT_ID`. The updated investor review must be dated at or after the event. Use `--kind watchlist` to track a candidate or `--kind inactive` to stop monitoring it. Dated tracking entries, events, and prior decisions remain available in the database.

## Implementation boundary

The pipeline screens normalized inputs, plans research, retrieves SEC filings for queued issuers, collects evidence, records investment decisions, and monitors holdings from supplied quotes and local events. The SEC pilot covers three issuers using annual filings. A scheduled monitoring runner, live price ingestion, quarterly financial normalization, complete universe ingestion, non-SEC retrieval, and specialist valuations remain future work.
