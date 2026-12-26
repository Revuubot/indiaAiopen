# Discovery note: Dellivery NDR rescue

## Problem
About 18% of COD shipments fail on the first attempt. A 40-person NDR desk in Gurugram calls from a spreadsheet, reaches about 35% of customers, and is usually too late: the shipment is already marked for return. Each RTO costs the brand INR 150–200, and brands are leaving over it.

## Users
| User | Needs |
|---|---|
| Customer | A quick fix in their own language, and a STOP that works |
| NDR desk (Fatima) | Every conversation visible, takeover, only the hard cases |
| Ops head (Ritu) | Shipments rescued and cost per rescue |
| TMS owner (Karan) | No double bookings, respect for the rate limit |
| Brands | No unauthorised promises |

## Today and proposed
Today: failed attempt → spreadsheet → phone call → manual TMS update.
Proposed: poll TMS → message customer → collect outcome → confirm → write to TMS → log. No reply: one reminder, then the desk.

## What the pilot data shows (2,000 NDR events)
- Reasons: not reachable 38%, address issue 23%, future delivery 14%, refused or "not ordered" 13%, COD not ready 12%.
- Preferred language: Hindi 34%, English 23%, Tamil 13%, unset 31%. Hinglish is not a TMS value, so it must be detected from replies.

## Success metrics
| Metric | Definition | Target (4 weeks) |
|---|---|---|
| RTO rate, pilot brands | Returned / shipped | 31% → below 24% |
| Re-attempt success | Delivered / re-attempted | Above 70% |
| Time to resolve | Median, NDR to TMS write | Under 2 hours |
| Time to first contact | NDR to first message | Within 30 minutes |
| Cost per rescue | LLM and messaging cost / rescued | At or below INR 10 |
| Wrong writes | Writes not matching what the customer confirmed | 0 |

"Rescued" means delivered after our intervention. Until delivery status is available, the console reports "outcome captured" and does not call it rescued. To attribute the RTO change to the agent, keep a holdout group (needs Ritu's approval).

## Scope
**In:** the five NDR reasons; English, Hindi, Hinglish, Tamil; re-attempt, address correction with pincode check, prepaid switch, RTO, opt-out; one reminder; ops console with takeover; per-brand tone, actions and languages.

**Optional bonus:** one voice follow-up to non-responders (date and slot only), off by default.

**Out:** discounts, refunds or free delivery, payment processing (the TMS sends the link), courier routing, production WhatsApp onboarding.

## Decisions
- The customer confirms before any write.
- Poll as the source of truth; the webhook drops events.
- An address correction does not also book a re-attempt. The sample gold outcomes expect only the address update.
- "Not ordered" or refusal: no argument. RTO after the customer confirms.
- Abuse: close politely, give the desk contact, write nothing.

## Risks
| Risk | Mitigation |
|---|---|
| Lost response causes a double booking | Idempotency-Key stored before sending; verify on the timeline |
| Rate limit and 5xx errors | Shared limiter per key, backoff, write priority |
| PII reaches the LLM | Address and phone handled in code; masking tested |
| Wrong date (relative words, Sunday) | Dates computed in code in IST and confirmed with weekday |
| False STOP or missed STOP | Phrase rules with tests; "stop wasting my time" is not an opt-out |
| Overfitting to templated samples | Separate paraphrased test set |

## Open questions for Dellivery
1. How long before the reminder? Assumed 30 minutes, configurable.
2. Should an address fix also trigger a re-attempt?
3. Where do we get final delivery status to measure rescue?
4. What contact do we give customers for the desk?
5. Is Hinglish acceptable as the opening message when no language is set?
