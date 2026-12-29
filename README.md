# Payments reconciliation engine

**The problem.** When money moves, more than one system records it, and those records can disagree. A payment goes missing, is recorded twice, or has the wrong amount. Unless someone compares them, nobody notices.

**What this does.** It records card payments (Stripe sandbox) and real USDC transfers (Ethereum) in one double-entry ledger. It then checks every payment against a second source and reports anything missing, duplicated, or wrong. It also checks that the data is complete, because comparing incomplete data can look perfect.

This is a portfolio project in plain Python and SQL, not a production system.

## How it works

```mermaid
flowchart LR
    subgraph L["Ledger input"]
        E["Etherscan<br/>USDC transfers"]
        S["Stripe<br/>charges and refunds"]
    end
    subgraph C["Second source"]
        A["Alchemy<br/>Transfer logs"]
        B["Stripe<br/>balance transactions"]
    end
    E --> R[("Raw JSONL files<br/>saved unchanged")]
    S --> R
    A --> R
    B --> R
    R -->|ledger side| P[("Postgres<br/>double-entry ledger")]
    B -.->|fees only| P
    P --> K["Completeness checks"]
    R --> K
    P --> M["Matcher"]
    R -->|check side| M
    K --> H[("Run history<br/>and breaks")]
    M --> H
```

A difference between the two sides is called a **break**. There are four types:

| Break | Meaning |
|---|---|
| `missing_in_ledger` | The second source has it, the ledger doesn't |
| `missing_in_source` | The ledger has it, the second source doesn't |
| `duplicate` | The ledger has more copies than the second source |
| `amount_mismatch` | Both have it, with different amounts |

USD and USDC are never added together. Amounts are exact integers in the smallest unit (cents, or millionths of a USDC), never floats.

## Setup

You need Python 3.11 or newer and four free accounts:

- [Stripe](https://dashboard.stripe.com/register): a **sandbox** secret key (`sk_test_...`) from a US account that settles in USD. Any other key type is refused.
- [Etherscan](https://etherscan.io/apis): an API key
- [Alchemy](https://www.alchemy.com/): an API key with Ethereum mainnet enabled
- [Neon](https://neon.com/): a Postgres connection string

**Windows (PowerShell)**

```powershell
git clone https://github.com/madhavg6/payments-reconciliation-engine.git recon
cd recon
py -3 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

If PowerShell blocks the activation script, skip that line and use `.venv\Scripts\python.exe` instead of `python`.

**Mac/Linux**

```bash
git clone https://github.com/madhavg6/payments-reconciliation-engine.git recon
cd recon
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

Fill in the four values in `.env`, which git ignores. Then:

```
python check_keys.py              # read-only test of the three API keys
python seed_stripe.py --create    # create 50 test charges and 5 refunds
python run.py --fresh             # first run: 2 to 3 minutes
```

The first run has to be `--fresh`, because a new clone has no saved data.

I tested all of these steps in a new clone on Windows with Python 3.14, and developed the project on 3.13. I haven't tested the Mac/Linux steps.

## Commands

| Command | What it does |
|---|---|
| `python run.py` | Re-runs everything on the newest saved data. Takes seconds |
| `python run.py --fresh` | Fetches a new Stripe snapshot and 100 recent blocks into a new folder in `data/runs/` |
| `python run.py --resume NAME` | Finishes an interrupted `--fresh` run. `NAME` is its folder in `data/runs/` |
| `python -m pytest` | Runs the tests. No API calls. Database tests use temporary schemas, and are skipped without `DATABASE_URL` |
| `python inject.py` | Plants known errors in a copy of the data and scores the matcher |
| `python inject.py --postgres` | Also runs one seed through a temporary Postgres schema |

`run.py` exits 0 only if every check passed and there were no breaks. Every run, including failed ones, is saved in the `recon.runs` table, and its breaks in `recon.run_breaks`.

## Results

Every number here comes from a run on December 28, 2026 (US time).

### Real data

| Run | Blocks | USDC matched | Stripe matched | Breaks | Runtime |
|---|---|---|---|---|---|
| Saved data | 26732709–26732808 | 6,227 | 55 | 0 | 6.3 s |
| `--fresh` | 26733016–26733115 | 7,228 | 55 | 0 | 185.2 s |

**What this measures:** for these blocks and this sandbox, the ledger and the second source agree on every record. It doesn't show that either source is correct. Of the 185 seconds, 165 were spent on Etherscan, which is fetched one block at a time.

- **Repeated runs:** posting the same data again added 0 ledger transactions.
- **Killed connection:** I had the server cut the connection halfway through a batch. That left 3,000 complete ledger transactions and 0 partial ones, and re-running added the rest.

### Planted errors

A matcher that finds nothing would also report 0 breaks. So `inject.py` plants known errors in a copy of the data, using 30 fixed random seeds, and scores what the matcher finds. The matcher never sees the answers.

- **Easy set:** one error at a time, in groups with a single transfer.
- **Hard set:** several errors in one group, errors on identical transfers, and one-unit changes.

| Measure | Easy (1,560 errors) | Hard (1,410 errors) |
|---|---|---|
| Damaged groups with at least one break | 100% | 100% (960 of 960) |
| Errors detected, whatever the label | 100% | 87.2% |
| **Errors with the exact label and amounts (recall)** | **100%** | **49.9%** |
| Reported breaks that were exactly right (precision) | 100% | 57.2% |

**What this measures:** the easy score only shows that the matcher follows its own rules. The hard score shows where those rules run out: it noticed every damaged group, but described only half of the errors exactly. Neither is an estimate of accuracy on real-world errors, and the hard totals depend on the mix of cases I chose.

These scores use the first 100-block dataset. A new clone scores its own data, so the numbers will differ slightly: a second dataset gave 49.8% recall and 57.1% precision on the hard set. If a dataset has too few groups of one kind, such as identical transfers, `inject.py` stops and says what's missing instead of planting fewer errors.

## Design decisions

- **Match by count, not by unique value.** One transaction can hold identical transfers that are all real. In the first 100 blocks there were 19 such extra copies, worth 1,083,526.515082 USDC, and removing "duplicates" would have lost them. Etherscan gives no log index to tell them apart, so the matcher compares how many times each transfer appears.
- **Postgres enforces the balance, at commit.** A transaction can't balance until both of its entries exist, so the check is a deferred trigger. It rejects unbalanced entries even from plain SQL. Reconciliation is still needed, because a wrong amount can balance perfectly.
- **Check completeness separately from matching.** If the same record is missing from both sides, the matcher sees nothing. Separate checks cover block coverage, record counts, the seeded Stripe objects, and Stripe's account balance. The balance check adds back items the ledger leaves out: ledger net + net of excluded balance transactions = Balance API total.
- **Idempotency keys include a hash of the request.** An identical retry reuses its key, and a corrected request gets a new one. Stripe can delete keys after 24 hours, so the seed script also looks up seed IDs in metadata before creating anything.
- **Ingest can resume.** Each finished block or page is saved as one line. After an interruption, a half-written last line is dropped and only missing pieces are fetched.

## Bugs this caught

- **Silent truncation.** I asked Etherscan for 10,000 rows and got exactly 1,000, with a success status and no warning. A full page is now never treated as the end of the data.
- **37 of 50 charges, 0 breaks.** I took a Stripe snapshot too soon after creating the test data. It held 37 of 50 charges and no refunds, yet both sides matched perfectly. Runs now wait out a safety margin and check that every seeded object is present.
- **Success reported on real breaks.** The load script exited 0 when the matcher found breaks but the completeness checks passed. An automated job would have seen a pass. It now exits 1, and a test covers it.

## Limitations

- **The Stripe data is synthetic.** It's 50 charges and 5 refunds that I created in a sandbox.
- **Both USDC sources read the same blockchain.** This catches errors in fetching, loading, and posting. It can't catch a transfer that both providers miss.
- **Stripe's two sides both come from Stripe,** so this isn't a check against a bank.
- **Fees aren't independently verified.** They appear only on balance transactions, so they're posted but not matched.
- **Matcher labels can be wrong:**
  - Leftovers are paired by amount order, so two errors in one group are often paired wrongly.
  - A Stripe charge posted twice, the second time with a wrong amount, is called `missing_in_source`.
  - One missing copy in the source looks the same as one extra copy in the ledger.
  - The `ambiguous` flag is a weak signal. Flagged breaks were exactly right 54.6% of the time, and unflagged ones 60.0%.
- **The planted errors favor some designs.** Wrong amounts are mostly within 10% of the original, so a matcher that paired the closest amounts would look better here than it might on real errors.
- **Free plans limit the size.** Etherscan returns 1,000 rows per request at 3 requests per second, and Alchemy allows 10 blocks per log query. This handles 100 blocks (about 20 minutes of Ethereum), not a full history.
- **The Stripe balance check needs a recent snapshot.** After new Stripe activity it can't run, and `run.py` fails until you use `--fresh`.
- **Unsupported Stripe types aren't posted.** Payouts, disputes, and non-USD items are counted and reported, but not reconciled. The USD ones are included in the balance check, so a payout doesn't make it fail. That is tested with made-up data, because my sandbox has had no payouts.

## Files

| File | Purpose |
|---|---|
| `run.py` | Runs the pipeline and records each run |
| `etherscan.py`, `alchemy.py`, `ingest_usdc.py` | USDC ingest |
| `seed_stripe.py`, `stripe_ingest.py` | Stripe test data and ingest |
| `http_util.py`, `raw_store.py`, `config.py` | Retries, raw storage, and secrets |
| `normalize.py`, `matcher.py` | Shared record format and matching rules |
| `schema.sql`, `runs.sql`, `ledger.py`, `load_ledger.py` | Ledger, run history, posting, and checks |
| `inject.py` | Plants errors and scores the matcher |
