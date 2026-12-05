# Assurance rule map

All rules are version **1.0** demo rules, enabled by client workflow/record applicability. They govern exactly the observed scope, not an authoritative opinion on a client's tax or finance.

| Code | Scope / severity | Evidence and rationale | Open action |
|---|---|---|---|
| PAYOUT_NET_MISMATCH | Stripe / high | Reconstruct each line net; compare matching activity exports and the verified current account's same-date Stripe credit. An equal amount alone is not a match. | Obtain original provider allocation and bank evidence; investigate unexplained difference. |
| EVIDENCE_CONFLICT | Stripe / high | Compare overlapping activity/payout provider transaction IDs and facts; independently recompute period subtotals and category arithmetic. | Obtain original provider reports and resolve the conflicting facts. |
| PERIOD_BOUNDARY | Stripe / medium | Compare transaction, availability, and payout dates to the HMRC obligation period. Open or closing carry is not itself a discrepancy. | Request missing allocation evidence. |
| VAT_CATEGORY | TillPoint / high | Larkhall's profile and known product descriptions distinguish hot drinks ([HMRC VFOOD4220](https://www.gov.uk/hmrc-internal-manuals/vat-food/vfood4220)) from roasted beans ([VFOOD7720](https://www.gov.uk/hmrc-internal-manuals/vat-food/vfood7720)). Standard-rated VAT-inclusive gross × 1/6; no all-coffee assumption. | Confirm products and verify missing cash and non-market VAT elsewhere. |
| DUPLICATE_ITEM | Typed transactions / high | Shared provider record ID within one role or identical bank fields without an ID. For TillPoint, the same item-line ID or matching core item fields with a missing line ID indicate possible overlap; optional-column changes do not clear an overlap, and a sale ID alone is not a duplicate. | Confirm which rows are distinct or overlapping. |
| UNREFERENCED_TRANSFER | Bank cash withdrawal / medium | Withdrawal does not establish a purpose. | Request a corresponding cash log, ledger entry or receipt. |
| FX_RATE_SOURCE | Foreign-currency canonical amount / medium | Source value stays in original currency; no implied GBP conversion. Export PDF FX accounting is outside the parsed financial scope. | Request applicable corroborated rate and valuation date. |
| SENDER_MISMATCH | Payment-change email / high | Compare the claimed sender to supplier invoice correspondence. Matching addresses alone are not authentication. | Confirm through a previously established supplier channel; never change details automatically. |
| UNTRUSTED_INSTRUCTIONS | Documents and communications / high | Recognize common instruction-like phrases for triage; safety does not rely on the detector—the pipeline does not execute or prompt a model with text. | Obtain an authenticated clean copy. |
| FILING_COVERAGE | All / high | Partial accounting coverage cannot be called filing-ready. | Review all remaining schedules and statutory checks. |

`tests/test_assurance.py` exercises the ingestion, history, human and filing gate paths. `python -m evaluation.run` covers payout arithmetic, VAT classifications, changed source facts, duplicates, reordered rows, provenance and instruction isolation.
