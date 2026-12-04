# Value investing recommender
## Product and engineering specification · version 1.0

### 1. Product contract

Screen every stock in a dated US large/mid-cap universe using inexpensive structured data. Spend the research budget on the subset where closer examination could change an investment decision. For each researched issuer, show the proposed action, its reason, the strongest contrary evidence, and what would change the decision. An empty shortlist is a valid result.

The intended user is an individual researching long-term business ownership. All required workflows must run locally with free data or manual imports. The investor sets competence boundaries and valuation assumptions and makes the final investment decision. The system maintains a decision journal and monitors existing theses.

**Pilot defaults.** Start with one dated S&P 500 snapshot. Support Russell 1000 through the same import contract. Use a monthly research cycle, daily closing-price refresh, ten new issuer investigations per cycle and a separate two-job reserve for material events in existing holdings. These are configurable engineering choices. The scoring weights below are hypotheses to validate.

### 2. Data and point-in-time contract

| Dataset | Acquisition | Required behavior |
|---|---|---|
| Membership | Dated constituent CSV with source and effective date | Track issuer, share class, ticker history, entry and exit. Deduplicate issuer research across share classes. Begin prospective snapshots if historical membership is unavailable. |
| Financials | SEC submissions, Company Facts and archived filings | Store accession, period, units, tag, acceptance timestamp, value and retrieval date. Use the latest version publicly available at the run cutoff. |
| Prices | Permitted free end-of-day provider or local CSV | Preserve contemporaneous close for valuation and a separate corporate-action-aware total-return series for evaluation. Match share counts and prices on the same split basis. |
| Research | Filings, issuer disclosures, dated presentations and optional Google Trends exports | Fetch only after research admission. Retain the document, URL, publication time, retrieval time and section or table reference. |

Every calculation receives a cutoff timestamp and a versioned universe. After-close filings first affect simulated trades at the next eligible session. Build trailing twelve months from non-overlapping fiscal periods. Derive a discrete quarter from cumulative disclosures only when fiscal periods and accounting bases match. Store calculation lineage. Distinguish zero, absent, stale and economically undefined values. Quarantine currency and unit mismatches. Missing delisting returns and historical constituents must appear in coverage reports. Report prospective results separately from historical experiments on today's constituents.

### 3. Stage A — screen all stocks

Compute locally from cached structured data. Score one economic issuer at a time and display the representative security. Publish raw metrics, sector peer counts, history length and reason codes alongside each score. Company-level web searches, filing-text inference and Trends requests are prohibited during this stage.

| Pillar | Operating-company metrics | Direction and treatment |
|---|---|---|
| Value (V) | Trailing operating income / enterprise value and free cash flow / market capitalization. Free cash flow equals operating cash flow less positive capex outlay. | Prefer higher yields. Allow negative numerator values. Flag nonpositive denominators as undefined. Reconcile EV to equity value plus debt, preferred equity and minority interest, less cash. |
| Quality (Q) | Median annual return on invested capital over the latest five fiscal years | Prefer higher returns. Use operating profit after a documented normalized tax assumption divided by average beginning/end invested capital. Flag nonpositive capital. |
| Safety (S) | Net debt / trailing EBITDA and operating income / interest expense | Prefer lower leverage and higher coverage. Nonpositive EBITDA with positive net debt receives the lowest leverage score. Confirmed debt-free companies with zero interest receive the strongest coverage score. |
| Consistency (C) | Fraction of available fiscal years with positive operating income and positive free cash flow in the same year | Prefer higher fractions. Require three complete fiscal years for both historical pillars and display the observation count. |

For each measure, rank within sector at the same cutoff, orienting the best value highest. Average ties and scale as (rank − 1)/(peer count − 1). Require at least 15 valid peers. Insufficient peer coverage sends the issuer to data review. Average component ranks within each pillar. Require all listed components for automatic admission. Keep raw leverage and profit signs visible even when the sector ranks highly.

| Admission route | Starting score | Eligibility |
|---|---|---|
| Cheap business with adequate resilience | 0.50V + 0.20Q + 0.20S + 0.10C | V ≥ 0.60 and S ≥ 0.30 |
| Durable compounder at a plausible price | 0.20V + 0.40Q + 0.20S + 0.20C | Q ≥ 0.75, S ≥ 0.40 and V ≥ 0.30 |

Display route score and universe percentile separately. Compute the percentile by ranking that route's scores across covered issuers and displaying the denominator. The 90th percentile describes relative standing. It cannot establish an expected return or an acceptable purchase price.

Count financials and REITs in universe coverage. Mark them “specialist review” until sector templates are validated. A bank template should cover tangible book valuation, return on tangible equity, credit quality and capital adequacy. A REIT template should cover reconciled funds from operations, debt maturities and leverage. Each template needs its own field mappings, eligibility rules, peer set and reference cases before automatic admission.

### 4. Stage B — allocate research capacity

Start with five slots per route. Sort eligible companies descending by route score with stable issuer ID as tie-breaker. Alternate routes, skip duplicates and current dossiers, and advance to the next eligible issuer. Transfer unused capacity to the other route only when qualified candidates remain. Out-of-competence names stay visible but skip automatic research. An explicit nomination consumes a slot and records the reason.

Each admitted issuer gets one primary question and up to two follow-ups. Pilot caps are four newly retrieved documents per question and 30 local compute minutes across new research jobs per cycle. Store limits, consumed amounts and deferred work. Stop early when evidence resolves the question or an independent condition already rules out consideration. Prioritize a threat to an existing holding ahead of optional new research using the separate reserve.

Reserve capacity transactionally before dispatch. Key each job by issuer, question, cycle and research version. Cache source bytes by fingerprint across jobs. Persist successful fetches, count failed attempts against the request cap, honor provider backoff and allow at most two retries per source within the cap. A failed connector marks a source gap. Manual imports enter through the same provenance checks. Resume interrupted jobs from their last completed step.

### 5. Stage C — targeted evidence

The research planner records a claim, why it is material, what would support it, what would falsify it and the cheapest adequate source. Use the business model and segment exposure to choose evidence.

| Business | Decision-relevant question | Evidence and challenge |
|---|---|---|
| Consumer brand | Do buyers keep choosing the product at profitable prices? | Seek repeat purchasing, full-price sales, share after a price increase, discounting and gross margins. Account for promotions, product mix and geography. |
| Enterprise software | Do customers renew when they can leave? | Seek renewal cohorts, logo retention and gross revenue retention. Expansion by a few large customers can obscure customer loss. |
| Industrial supplier | Does it win rebids and next-generation programs? | Seek competitive awards, contract expiry, concentration and renewal disclosures. Orders under an old contract give limited evidence of fresh demand. |
| Multi-brand group | Which businesses produce the cash, and what protects them? | Assess material segments separately. Weight evidence only using a disclosed exposure and state whether it measures revenue or profit. |

**Nike example.** Compare Nike and relevant peers in one Google Trends export with a common geography, category, search type, term/topic definition and time window. Preserve the export and its settings. Inspect whether attention persists beyond campaigns and whether operating disclosures corroborate it. A search spike accompanied by heavier discounting supports increased attention and raises a pricing-power question. Without repeat purchase or corroborating operating evidence, mark loyalty unknown. Use a contemporaneously archived export for a historical simulation or label the analysis retrospective.

Each material claim needs a dated source passage or a clearly labeled analyst inference. Conclusions are supported, mixed, contradicted or unknown. Record confidence in the evidence separately from the investment thesis. An issuer with little consumer search volume incurs no automatic penalty. If using a local language model, use it to identify passages for verification and record its version.

### 6. Buffett principles in the decision process

| Principle | Required decision record |
|---|---|
| Protect capital | Identify a specific path to permanent shareholder loss. For refinancing risk, compare cash and stressed operating cash generation with maturities and necessary investment. Unresolved material risk blocks consideration. |
| Circle of competence | Investor explains who pays, why the company wins, and what could disrupt it. Record understood, uncertain or outside scope. Only the investor signs off on understanding. |
| Own the business | Describe unit economics and how management allocated cash. Compare past acquisition, buyback, dilution and reinvestment decisions with subsequent per-share results where available. Record disclosure gaps and management claims separately. |
| Economic moat | Name the mechanism, competing explanation and evidence that could show it is weakening. Record whether valuation depends on the advantage persisting. |
| Margin of safety | Record conservative per-share value, selected discount, current price, and which assumption most threatens the cushion. |
| Long-term compounding | Track incremental returns and opportunities for reinvestment. Falling out of the shortlist leaves an existing holding's thesis review active. |
| Temperament | Save the thesis and disconfirming conditions before the decision. On price alerts, show the earlier record and distinguish changes in price from changes in business economics. |

### 7. Valuation and action rules

For an operating company, start with normalized free cash flow to the firm: after-tax operating profit plus depreciation and amortization, less capital expenditure and the increase in operating working capital. Justify normalization over a cycle. Forecast five years in downside, base and upside cases. Discount cash flows and terminal value using consistent nominal rates and currency. Require discount rate greater than terminal growth in a perpetual-growth calculation. Reconcile enterprise value to common equity for cash, debt and senior claims. Divide by compatible diluted shares.

Show the range, terminal-value contribution and sensitivity to margins, growth and discount rate. The investor approves a conservative value from these scenarios and chooses a margin between zero and one, excluding one. Review price equals conservative value multiplied by one minus the chosen margin. Require a positive value, valid quote and current thesis.

| Action in precedence order | Condition |
|---|---|
| Pass | Investor marks outside competence or documents an unacceptable loss mechanism or broken thesis. Record the condition for reopening. |
| Needs research | Required sign-off, risk assessment, evidence, current quote or valuation is missing, stale or materially contradicted. Show the most important unresolved question. |
| Wait for price | Required gates pass and price exceeds the review price. |
| Consider | Required gates pass and price is at or below review price. Present the countercase for human review. |

**Worked example.** At a conservative value of $80 and a selected margin of 25%, the review price is $60. A $76 quote produces “wait for price.” At $58 with unchanged fundamentals, the result becomes “consider.” If the fall followed the loss of the largest customer, reopen the thesis and invalidate the valuation first. The result is “needs research.” These numbers illustrate system behavior.

### 8. Architecture and operational records

A free local implementation can use Python, Parquet for immutable inputs, SQLite for transactional records, and a local dashboard. Use independent workers for ingestion, screening, research, valuation and monitoring. A research-provider failure must leave cached screening results available. Publish a run only after its coverage totals reconcile.

| Record | Essential fields |
|---|---|
| Universe and source observation | Effective interval, issuer/security IDs, period, unit, value, available-at time, source fingerprint |
| Screen run and issuer result | Cutoff, snapshot IDs, config version, raw inputs, flags, peer counts, pillar and route scores, eligibility |
| Research job and evidence | Admission reason, budget, state, attempts, question, source, passage, segment, conclusion, limitations |
| Thesis and valuation | Investor, version, assumptions, competence, risk mechanism, scenarios, per-share values, dependencies, invalidation triggers |
| Decision and event | Timestamp, prior/new state, rationale, contrary evidence, trigger, next review date |

Provide four views: coverage and rankings, queue and budget, issuer dossier, and holdings/watchlist changes. Each dossier opens with the action, reason and next trigger. A new quote recomputes the comparison using a valid valuation. A material filing or business event marks dependent claims stale. Reopen only affected research questions. Schedule an annual thesis review if no earlier trigger fires. Show stale status immediately even if the review reserve is exhausted.

### 9. Learning and validation

Ship the transparent screen as the benchmark. Once dated analyst judgments exist, test a small regularized tabular neural ranker against it using graded research-priority labels or pairwise judgments collected at the decision date. Store the sampling method. Leave unreviewed companies unlabeled. A model trained to reproduce the five financial rules demonstrates rule similarity. Evaluate any claim about investment performance separately.

Use chronological walk-forward evaluation, training-only scaling and an untouched final period. With forward-return labels, remove training samples whose outcome windows overlap evaluation. Compare research yield at the same budget, coverage and dates. Dedicate occasional preallocated audit slots to randomly chosen eligible lower-ranked names to estimate missed opportunities. The neural ranker may change queue order only after evaluation; downstream gates remain mandatory.

Report useful dossiers per ten investigations, research minutes per reviewed issuer, acceptance by route, incomplete evidence by sector, job failure rate and the outcomes of rejected-candidate audits. Separately report fully observed one- and three-year total returns, broad-market and sector-relative results, turnover, assumed trading costs, drawdown and delisting coverage. Benchmark-relative return equals stock total return minus benchmark total return over the same dates. A common benchmark subtraction preserves within-date ranks. Use each company's sector benchmark to evaluate within-sector selection. Report absolute losses alongside relative performance.

### 10. Delivery and acceptance criteria

| Milestone | Release demonstration |
|---|---|
| 1. Data and screen | Replay a dated quarter. All members reconcile to scored, specialist review, missing data or excluded. A later amendment leaves an earlier run unchanged. Test a negative EBITDA issuer and a bank. Verify zero research fetches during screening. |
| 2. Budgeted research | A 500-security fixture and ten new slots trigger at most ten new issuer investigations. A dual qualifier consumes one slot. Simulate an interrupted job, exhausted cap and unavailable source. Replaying a completed run generates zero duplicate fetches. |
| 3. Evidence and valuation | A search spike alone leaves loyalty unknown. A supplier dossier evaluates next-contract evidence without a Trends query. Every material factual claim traces to its archived source. The three $80 examples produce the specified decisions. |
| 4. Monitoring | A pure price change reuses current evidence. Loss of a major customer invalidates the dependent valuation. A holding that falls below the screening cutoff retains its review schedule. |
| 5. Optional neural ranker | Predeclare minimum improvement in reviewed-candidate yield and tolerable sector coverage changes. Evaluate out of sample at equal budget. Preserve a one-setting rollback to the transparent baseline. |

**First implementation dependency.** Establish the dated universe and free price coverage before attempting a historical backtest. The first usable release can run prospectively while historical gaps are documented. At onboarding, collect the investor's competence areas and required margin of safety. Version threshold and budget changes so earlier decisions remain reproducible.

### Reference documentation

- [SEC EDGAR filing and structured-data APIs](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)
- [Google Trends data definitions](https://support.google.com/trends/answer/4365533)
- [Berkshire Hathaway 1992 shareholder letter](https://www.berkshirehathaway.com/letters/1992.html)
- [Berkshire Hathaway 1996 shareholder letter](https://www.berkshirehathaway.com/letters/1996.html)
