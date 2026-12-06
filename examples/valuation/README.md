# Valuation and decisions

Start with a queued operating company and a dated assessment in its dossier. Prepare a case JSON file and run the decision against the research database. The decision command computes the valuation, applies the review gates, and saves an auditable copy of the inputs and result. The history command shows the saved decisions for the same cycle and issuer.

```sh
python -m value_screen.decision 2024-06 CO15 --db data/research.sqlite \
  --case case.json --as-of 2024-06-30T15:00:00Z
python -m value_screen.decision 2024-06 CO15 --db data/research.sqlite --history
```

The example targets the synthetic June cycle. For a complete sample case and evidence setup, see [the worked example test](../../tests/test_decision.py). Use your own issuer, analysis date, and assessment ID for a different dossier. All dates in the case below are timestamps with UTC offsets.

## Case input

The top-level keys are `issuer_id`, `quote`, `review`, and `valuation`. Jobs saved before company type was recorded also need `company_kind` set to the correct type. The current model handles operating companies.

| Object | Fields |
|---|---|
| `quote` | `price`, `currency` set to USD, `available_at`, and `source`. A quote published after the decision time or more than seven days old requires a refresh. |
| `review` | `reviewer`, `reviewed_at`, `valid_until`, and the current dossier's `assessment_id`. Choose a `valuation_basis` of `downside`, `base`, or `earnings_power`, and provide `margin_of_safety` as a fraction from zero up to but excluding one. |
| Review statuses | `competence` is `understood`, `uncertain`, or `outside_scope`. `risk` is `resolved`, `unresolved`, or `unacceptable`. `thesis` is `intact`, `unresolved`, or `broken`. |
| Review notes | `who_pays`, `why_customers_choose_it`, `what_could_disrupt_it`, `loss_mechanism`, `risk_cushion`, `thesis_summary`, `countercase`, and `review_trigger`. Use the risk notes to connect a stress scenario to the company's ability to fund its obligations. |
| `valuation` | `as_of`, `currency` set to USD, `bridge`, `earnings_power`, and `scenarios`. Enter monetary figures and diluted shares in compatible units so their quotient is dollars per share. |
| `valuation.bridge` | `cash`, `debt`, `preferred_equity`, `minority_interest`, `diluted_shares`, and `source`. Use only cash appropriate to add outside the operating valuation and verify senior claims and share dilution. |
| `valuation.earnings_power` | `normalized_ebit`, `tax_rate`, `depreciation`, `maintenance_capex`, `discount_rate`, and `rationale`. Use the rationale to explain what one full business cycle implies about normal profit and maintenance spending. |
| `valuation.scenarios` | Three objects keyed by `downside`, `base`, and `upside`. Each includes `discount_rate`, `terminal_growth`, `terminal_roic`, `terminal_operating_margin`, `tax_rate`, `rationale`, and a five-entry `years` array. Every year supplies `revenue`, `operating_margin`, `depreciation`, `capex`, and `working_capital_change`. |

When the analysis is incomplete, a case can provide only the known inputs. Omit an unavailable quote, review, or valuation to receive a **needs research** result. Submit a complete review when signing off. The output shows the unresolved gate, the available evidence identifiers, and any valuation already calculated.

## Calculations

- **Earnings power.** Divide normalized after-tax operating profit plus depreciation less maintenance capex by the discount rate. The no-growth case assumes no incremental working-capital investment.
- **Scenario DCF.** Calculate annual free cash flow to the firm as after-tax operating profit plus depreciation less capex and the increase in operating working capital. Discount at year-end. Loss years receive no immediate tax shield in this version. In the terminal year, calculate reinvestment as growth divided by return on capital. Terminal growth must be below the discount rate and can be no greater than terminal return on capital.
- **Per-share value.** Add cash and subtract debt, preferred equity, and minority interests from enterprise value. Divide by diluted shares. The output shows the discounted terminal contribution and separate one-percentage-point changes in the base case's discount rate, terminal growth, and terminal margin. An invalid sensitivity cell is reported as null. [DCF methodology reference](https://pages.stern.nyu.edu/~adamodar/pdfiles/dcfallA.pdf)

## Decisions

An explicit outside-competence result, unacceptable permanent-loss risk, or broken thesis produces **pass**. An expired review, missing or unresolved sign-off, or a stale quote produces **needs research**. The workflow requires a supported assessment and asks for a new review if it sees a later uncited challenge. The approved value must be positive and at or below base DCF. Review price is the approved per-share value times one minus the required safety margin, rounded to the nearest cent. A price above that threshold produces **wait for price**. A price at or below it produces **consider**.

The synthetic example uses a downside value of $80 and a 25% margin of safety to arrive at $60. A $76 quote produces **wait for price**. A $58 quote produces **consider** while the thesis is current. Evidence of a lost major customer changes the result to **needs research** pending a new review. The investor supplies and signs off on the assumptions in each case.
