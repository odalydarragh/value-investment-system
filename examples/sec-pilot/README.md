# SEC pilot

This is a three-issuer retrospective smoke test on December 19, 2025. Apple, HP and Hewlett Packard Enterprise appear in the December 11 snapshot of the [historical constituent dataset](https://github.com/fja05680/sp500/blob/master/S%26P%20500%20Historical%20Components%20%26%20Changes%20%28Updated%29.csv). The cohort was selected retrospectively. Its cutoff and the 16:05 price-availability timestamp are replay conventions.

## Run

From the repository root, set `SEC_CONTACT` to an organization name and a valid contact email for the SEC User-Agent. Files already in the cache are reused. Omit the User-Agent option for offline runs against a populated cache.

```sh
mkdir -p data
python -m value_screen.sec_import examples/sec-pilot/manifest.json \
  --cache data/sec --prices examples/sec-pilot/prices.csv \
  --sec-user-agent "$SEC_CONTACT" > data/sec-pilot-snapshot.json
python -m value_screen data/sec-pilot-snapshot.json \
  --as-of 2025-12-19T16:05:00-05:00 --min-peers 2 > data/sec-pilot-report.json
python -m value_screen.research plan data/sec-pilot-report.json \
  --db data/sec-pilot.sqlite --budget 2
```

The importer joins SEC Company Facts to its submissions history by accession. It uses annual-duration facts and balances from the same filing. Filing acceptance controls when each row becomes visible. The snapshot retains tag lineage, filing links, and hashes for the raw SEC downloads. Filings with unresolved required fields produce screen coverage flags.

The CSV uses unadjusted closing prices and publication timestamps supplied by the operator. Supply a zoned `session_close` column for early-close dates. The pilot estimates company market cap from the close and the latest visible SEC cover-page share count, using that calculation only for explicitly configured single-common-class companies and rejecting share counts older than 185 days. For additional share classes or corporate actions, supply a compatible `market_cap` and `market_cap_source`. The current import uses U.S. annual 10-K facts, recent submissions metadata, a normalized tax rate of 25% unless overridden, and issuer-specific debt tag mappings.

## Pilot results

| Ticker | Closing price | FY2025 free cash flow | FY2025 total debt | FCF/debt | Screen result |
|---|---:|---:|---:|---:|---|
| AAPL | $273.67 | $98.767B | $98.657B | 100.1% | No comparable FY2025 interest-expense fact in the configured mapping |
| HPQ | $23.26 | $2.800B | $9.666B | 29.0% | Scored and entered the research queue through the value route |
| HPE | $24.43 | $0.627B | $22.365B | 2.8% | Scored and remained outside the queue |

The two-peer minimum is for this smoke test. The normal screen requires 15. The filing checks used the FY2025 [Apple 10-K](https://www.sec.gov/Archives/edgar/data/320193/000032019325000079/aapl-20250927.htm), [HP 10-K](https://www.sec.gov/Archives/edgar/data/47217/000004721725000071/hpq-20251031.htm), and [HPE 10-K](https://www.sec.gov/Archives/edgar/data/1645590/000164559025000130/hpe-20251031.htm). HPE's EV uses the Series C issuance amount as a preferred equity proxy. Its reported leverage includes financing operations. The price sources are recorded in the CSV.

## Scope of the import

The latest visible annual filing supplies trailing data. Applying this across the full index requires dated constituent coverage, compatible pricing and share counts, quarterly rolling periods, and further tag reconciliation. The replay verifies data and pipeline behavior for these three issuers.
