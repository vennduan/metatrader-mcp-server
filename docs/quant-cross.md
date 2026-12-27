# Quant Cross - dual model cross validation trading pipeline (phase 1)

Two language models (GPT and DeepSeek, both through an OpenAI compatible
endpoint) produce a **structured signal** for the same instrument and
timeframe. The signals are cross validated, checked against a config driven
**risk engine**, sized by the engine and only then handed to an execution
adapter.

**Phase 1 ships in dry-run mode. No real order is ever sent, no money is
touched.** The MetaTrader 5 adapter exists as code plus mocked unit tests
only - this machine has no MT5 terminal and no broker account.

---

## 1. Architecture

```
                    +-----------------------+
                    |  quant_cross pipeline |
                    +-----------------------+
                              |
   +--------------------------+---------------------------+
   |                          |                           |
   v                          v                           v
+----------+            +-----------+               +------------+
|  Model A |            |  Model B  |               | Risk engine|
|  (GPT)   |            |(DeepSeek) |               +------------+
+----------+            +-----------+                     |
   |  strict JSON          |  strict JSON                 | allowed?
   v                       v                              v
+-----------------------------------------------------------+
|              cross validation (5 conditions)             |
|  (a) same direction, no abstention                       |
|  (b) both SL/TP present, stops close, ATR mults in range |
|  (c) valid_until windows overlap                         |
|  (d) position sized from the *wider* stop                |
|  (e) every mismatch logged (direction / SL / confidence) |
|  + anti-copy check (rationale similarity > 0.9)          |
+-----------------------------------------------------------+
                              |  agreed
                              v
                    +-------------------+
                    |  sizing (engine)  |  size = risk / stop distance
                    +-------------------+
                              |  intent
                              v
                 +-------------+-------------+
                 |                           |
        +--------v--------+         +--------v--------+
        | dryrun adapter  |         | mt5 adapter     |
        | (records only)  |         | (demo guard)    |
        +-----------------+         +-----------------+
                              |
                              v
                 logs/quant_cross/<timestamp>.jsonl
```

Module map (`src/quant_cross/`):

| file | responsibility |
|------|----------------|
| `schema.py` | strict signal schema + JSON parsing (errors are raised, never swallowed) |
| `prompts.py` | the prompts and the JSON contract handed to the models |
| `llm/` | `OpenAICompatibleClient` (httpx) and `MockLLMClient` (offline) |
| `strategies.py` | asks both models, parses their answers |
| `validation.py` | the five cross validation conditions + anti-copy check |
| `risk.py` | the risk engine (pure functions, fully unit tested) |
| `sizing.py` | `size = risk budget / stop distance` |
| `execution/` | `dryrun` and `mt5` adapters behind one interface |
| `portfolio.py` | open positions, open risk, correlation groups, `signal_id` idempotency |
| `account.py` | account state providers (static for dry-run, terminal for demo) |
| `breaker.py` | monthly drawdown breaker (manual reset) |
| `stats.py` | dry-run log aggregation, per model win rate / expectancy, demo gate |
| `pipeline.py` | one round: models -> validation -> risk -> sizing -> execution |
| `cli.py` | `python -m quant_cross run ...` and `python -m quant_cross --stats` |

---

## 2. Signal schema

The models must answer with **one JSON object** and nothing else. The schema
lives in `src/quant_cross/schema.py`; a ready to send sample is in
[`docs/quant-cross/schema.sample.json`](quant-cross/schema.sample.json).

```json
{
  "signal_id": "gpt-EURUSD-H1-20261223T0900-a1",
  "symbol": "EURUSD",
  "timeframe": "H1",
  "direction": "long",
  "entry_rules": "close above the 20 EMA with rising momentum",
  "sl_atr_mult": 2.0,
  "tp_atr_mult": 2.5,
  "valid_until": 12,
  "time_stop_bars": 8,
  "invalidation_condition": "close below the 50 EMA",
  "prohibited_windows": ["ECB release 14:15 CET", "rollover 21:00-21:05 UTC"],
  "correlation_group": "EURUSD_MAJOR",
  "confidence": 0.72,
  "rationale": "trend continuation after a pullback into the 20 EMA",
  "data_asof": "2026-12-23T09:00:00Z",
  "instrument_meta_ref": "EURUSD",
  "mode": "dryrun"
}
```

Rules enforced by the schema (a violation is a hard error, the round is
aborted and logged):

* no extra keys - the model **cannot** state a lot size, a position size, a
  tick size or a contract size. `size_pct`, `lots`, `volume` ... are all
  rejected;
* `sl_atr_mult` / `tp_atr_mult` must be within **[1.5, 3.0]** - outside that
  range the signal is **rejected, never trimmed**;
* `direction` is `long` / `short` / `flat`; `mode` is `dryrun` / `demo`;
* `confidence` may be missing - a missing confidence is an **abstention**;
* `valid_until` and `time_stop_bars` are positive bar counts.

---

## 3. Cross validation - five conditions, all required

| # | condition | failure reason in the log |
|---|-----------|---------------------------|
| a | same `direction` and **neither model abstains** (abstention = flat direction, missing confidence, or confidence < 0.6) | `direction_mismatch`, `first_abstained`, `second_abstained` |
| b | both models give SL and TP, the two stops are within `max_sl_deviation_pct` (30 %) of each other, both ATR multiples inside [1.5, 3.0] | `sl_deviation_too_large`, `first_missing_sl_or_tp` |
| c | the two `valid_until` windows overlap (both models accept the same stretch of chart) and neither has expired | `valid_until_no_overlap`, `first_signal_expired` |
| d | the position is sized from the **wider** of the two stops (`sl_mult = max(...)`), the target from the closer one | - (this is the sizing rule) |
| e | every mismatch is logged with both directions, both stops and both confidences | `cross.details.models` in the log record |

**Necessary, not sufficient:** passing (a)-(e) only means the signal may
enter the risk engine. The risk engine can still reject it.

**Anti-copy check:** if the two rationales are nearly identical (normalized
similarity > `max_rationale_similarity`, default 0.9) the signal is treated
as an *invalid consensus* and is not traded (`invalid_consensus`). Two models
that simply echo each other are not two opinions.

**Optional adversarial review** (`[cross] adversarial_review = true`): one
model is asked to review the other's signal and may veto it.

---

## 4. Risk engine

The engine is a pure function of (signal, account state, limits) and is fully
unit tested - no broker, no network, no LLM.

| limit | config key | default | behaviour |
|-------|-----------|---------|-----------|
| risk per trade | `[risk] risk_per_trade_pct` | **0.25 %** of equity | the *only* source of the risk budget; the position size is derived from it |
| daily loss stop | `[risk] max_daily_loss_pct` | **1.0 %** | no new trade when the day is already at -1.0 % |
| weekly loss stop | `[risk] max_weekly_loss_pct` | **2.0 %** | same, weekly |
| monthly drawdown | `[risk] max_monthly_drawdown_pct` | **4.0 %** | trips the breaker |
| concurrent positions | `[risk] max_open_positions` | **3** | |
| aggregated open risk | `[risk] max_open_risk_pct` | **1.5 %** | sum of the risk of all open positions |
| correlation group | `[risk] max_positions_per_correlation_group` | **1** | one position per `correlation_group` |
| confidence | `[risk] min_confidence` | **0.6** | below that a model abstains |
| triggers per round | `[risk] max_trades_per_round` | **1** | at most one order per round |

### Why these defaults

* **0.25 % per trade.** LLM generated strategies have **zero track record**.
  Until a signal set has a measured expectancy, the only defensible budget is
  one where a long run of wrong calls cannot hurt. The desk rule is: keep
  0.25 % until at least **100 cross validated dry-run signals** with a
  positive expectancy have been collected; only then may the value be raised
  to 0.5 % - **manually, in the config file**. The engine never raises it
  automatically.
* **-1 % / -2 % / -4 % daily / weekly / monthly.** Three different speeds of
  stop: a day that goes wrong is stopped quickly, a week that goes wrong is
  stopped before it becomes a month, and a 4 % monthly drawdown trips a
  breaker that only a human can clear.
* **3 concurrent positions and 1.5 % open risk.** The concurrency limit
  bounds how many independent bets can be wrong at the same time; the
  aggregated risk limit bounds the *total* exposure even when the positions
  are uncorrelated by name.
* **1 position per correlation group.** The classic trap: EURUSD long and
  EURUSD short look like two different trades but are the same risk. The
  correlation group is declared by the model and enforced by the engine.
* **Confidence is only an abstention threshold.** It is not a sizing knob -
  a model that is not sure must abstain, not trade smaller.

### Position sizing (engine only)

```
risk_budget = equity * risk_per_trade_pct / 100        # 0.25 % of equity
stop_distance = ATR * max(sl_atr_mult_A, sl_atr_mult_B) # the wider stop wins
volume = risk_budget / (stop_distance / tick_size * value_per_point)
```

The model never influences the size. `tick_size`, `value_per_point`,
`min_volume`, `volume_step` and the ATR come from the engine side
`[instruments.*]` table, which the model may only *name* through
`instrument_meta_ref`.

### Breaker

When the monthly drawdown limit is hit the engine writes
`logs/breaker_state.json` and refuses to trade. Restarting the process does
**not** clear it - a human has to edit the file (`"tripped": false`) or
delete it after a review.

---

## 5. Configuration

Copy `config.example.toml` to `config.toml` and adjust. Secrets never live
in the config file: only the *names* of the environment variables that hold
them (see `configs/quant_cross.env.example`).

| section / key | default | meaning |
|---------------|---------|---------|
| `[general] symbol` | `EURUSD` | instrument the pipeline trades |
| `[general] timeframe` | `H1` | chart timeframe (also the bar length of `valid_until`) |
| `[general] log_dir` | `logs` | root of the run logs |
| `[general] asof` | `""` | fixed clock for reproducible dry runs; empty = real clock |
| `[general] context` | `""` | free-form market context handed to the models |
| `[llm.<name>].provider` | `mock` | `mock` (offline replay) or `openai` (any OpenAI compatible endpoint) |
| `[llm.<name>].base_url` | - | e.g. `https://api.deepseek.com/v1` |
| `[llm.<name>].model` | - | model id |
| `[llm.<name>].api_key_env` | - | **name** of the env var holding the key |
| `[llm.<name>].mock_response_file` | - | file with a canned answer (mock provider) |
| `[llm.<name>].mock_response_files` | - | several canned answers, replayed one per round |
| `[llm.<name>].temperature` | `0.0` | sampling temperature |
| `[risk] risk_per_trade_pct` | `0.25` | see the risk table above |
| `[risk] max_daily_loss_pct` | `1.0` | daily loss stop |
| `[risk] max_weekly_loss_pct` | `2.0` | weekly loss stop |
| `[risk] max_monthly_drawdown_pct` | `4.0` | monthly drawdown / breaker |
| `[risk] max_open_positions` | `3` | concurrent positions |
| `[risk] max_open_risk_pct` | `1.5` | aggregated open risk |
| `[risk] max_positions_per_correlation_group` | `1` | positions per correlation group |
| `[risk] min_confidence` | `0.6` | below that: abstention |
| `[risk] max_trades_per_round` | `1` | orders per round |
| `[cross] require_agreement` | `true` | direction must match |
| `[cross] max_sl_deviation_pct` | `0.30` | max relative difference of the two stops |
| `[cross] max_rationale_similarity` | `0.90` | above this the consensus is invalid |
| `[cross] adversarial_review` | `false` | let one model veto the other |
| `[cross] reviewer` | - | which model reviews (must be configured) |
| `[execution] mode` | `dryrun` | `dryrun` or `demo` |
| `[execution] live` | `false` | extra acknowledgement for live trading |
| `[execution] i_understand_live_risk` | `false` | **second** acknowledgement |
| `[execution] live_authorization_file` | `""` | **third** gate: path to the owner's written authorization (must contain `AUTHORIZED_FOR_LIVE_TRADING`) |
| `[execution] magic` / `comment` / `deviation` | - | order metadata |
| `[execution] login_env` / `password_env` / `server_env` / `path_env` | `LOGIN` / `PASSWORD` / `SERVER` / `MT5_PATH` | names of the MT5 credential env vars |
| `[pricing] price_series` | `{}` | optional price series for the dry-run (one step per round) |
| `[account] equity` | `10000.0` | equity used by the dry-run risk engine |
| `[account] open_positions` / `open_risk_pct` / `open_correlation_groups` | `0` / `0.0` / `[]` | positions the engine must assume |
| `[account] daily_loss_pct` / `weekly_loss_pct` / `monthly_drawdown_pct` | `0.0` | loss counters |
| `[breaker] enabled` | `true` | monthly breaker on/off |
| `[breaker] state_file` | `logs/breaker_state.json` | breaker state file |
| `[demo_gate] enabled` | `true` | dry-run history gate for a demo environment |
| `[demo_gate] min_signals` | `50` | minimum number of dry-run signals |
| `[demo_gate] min_weeks` | `4` | minimum dry-run coverage in weeks |
| `[demo_gate] require_positive` | `true` | win rate and expectancy must be positive |
| `[demo_gate] skip_allowed` | `false` | allow starting anyway (loud warning) |
| `[demo_gate] allow_unseasoned` | `false` | explicit, auditable override of the gate (demo only) |
| `[demo_gate] stats_dir` | `logs/quant_cross` | where the dry-run logs live |
| `[instruments.<ref>].tick_size` / `contract_size` / `value_per_point` | - | contract specification (engine owned) |
| `[instruments.<ref>].min_volume` / `volume_step` / `digits` | `0.01` / `0.01` / `5` | broker limits |
| `[instruments.<ref>].atr` | `0.002` | ATR used to convert the ATR multiples into prices |
| `[instruments.<ref>].entry_price` | - | entry price for the dry-run (demo mode reads the tick) |

---

## 6. Running it

```bash
# one round, dry run, structured JSON on stdout + logs/quant_cross/<ts>.jsonl
PYTHONPATH=src python -m quant_cross run --config config.toml --once

# N rounds with a pause in between
PYTHONPATH=src python -m quant_cross run --config config.toml --loop 20 --interval 300

# per model statistics (signal count, win rate, expectancy, coverage)
PYTHONPATH=src python -m quant_cross --config config.toml --stats

# demo environment whose dry-run history is too short (explicit, audited)
PYTHONPATH=src python -m quant_cross run --config config.toml --once     --allow-unseasoned-demo
```

From a checkout the package is not on the import path, so `PYTHONPATH=src` is
required. After `pip install -e .` the console script `quant-cross` does the
same thing:

```bash
quant-cross run --config config.toml --once
quant-cross --config config.toml --stats
```

The JSON log record contains: the two strategies, the cross verdict (with the
reasons), the risk decision (with every rule), the intent and the execution
result. The same record is written to `logs/quant_cross/*.jsonl` (logs are
git ignored).

---

## 7. Connecting MetaTrader 5

1. Install and log into the MT5 terminal; create a **demo** account.
2. Put the credentials into the environment (`LOGIN`, `PASSWORD`, `SERVER`,
   optionally `MT5_PATH`).
3. Set `[execution] mode = "demo"`.
4. The adapter reuses the MT5 client that already ships in this repository
   (`metatrader_client`) - it does not re-implement the connection.

### The hard guards

| guard | rule |
|-------|------|
| demo account | on start the adapter reads the account info. Only `ACCOUNT_TRADE_MODE_DEMO` (**0**) is accepted. `ACCOUNT_TRADE_MODE_CONTEST` (1) and `ACCOUNT_TRADE_MODE_REAL` (2) are refused, each with its own message. |
| same account | the login of the connected account must match the login the credentials belong to. A terminal that is already logged into another account is refused. |
| live triple gate | `live = true` requires BOTH `i_understand_live_risk = true` **in the config file** AND `live_authorization_file` pointing at the owner's written authorization (an existing file containing `AUTHORIZED_FOR_LIVE_TRADING`). Any one missing refuses to start. |

Plus the **demo gate** (§8): a demo environment may only start after the
dry-run history satisfies the configured thresholds.

#### Demo accounts on MetaQuotes-Demo

The trade mode of the account decides, and only the constant decides:

```
mt5.ACCOUNT_TRADE_MODE_DEMO     = 0
mt5.ACCOUNT_TRADE_MODE_CONTEST  = 1
mt5.ACCOUNT_TRADE_MODE_REAL     = 2
```

The adapter reads those constants from the MetaTrader5 package (with `0/1/2`
as the offline fallback) and accepts **only** `ACCOUNT_TRADE_MODE_DEMO`. A
contest account and a real account are refused with their own message, so a
mistake in the account type is never hidden behind a generic error.

Note: the upstream helper `metatrader_client/account/get_account_type.py`
maps the same values the other way round (`0 -> "real"`, `1 -> "demo"`,
`2 -> "contest"`). The quant_cross adapter therefore reads the raw
`trade_mode` of the account info and does **not** use that helper.

#### Filling mode

`ORDER_FILLING_*` are *order* enum values - `ORDER_FILLING_FOK` is **0** - and
must never be used in a bit test. The modes a symbol supports are reported by
`symbol_info().filling_mode` as a `SYMBOL_FILLING_*` bit mask (FOK = 1,
IOC = 2, RETURN = 4). The adapter prefers FOK, downgrades to RETURN / IOC
when the broker rejects the mode with retcode 10030, and writes the mode that
was finally used into the structured log (`execution.response.filling`). The
EURUSD symbol of the MetaQuotes-Demo account supports **FOK only**
(`filling_mode = 1`).

#### AutoTrading

The terminal refuses to execute orders while *Algo Trading* is off
(retcode `10027`). The Python API cannot switch it on, so the adapter stops
with a readable message ("open the terminal, click the Algo Trading button")
instead of retrying - a retry would only produce the same error.

#### Closing positions

```bash
# one demo round
PYTHONPATH=src python -m quant_cross run --once --config config.demo.toml --allow-unseasoned-demo
# close what the bot opened (exits non-zero while a position is still open)
PYTHONPATH=src python -m quant_cross close --config config.demo.toml
# both in one go: one round, then close and assert that nothing is left open
PYTHONPATH=src python -m quant_cross e2e --config config.demo.toml --allow-unseasoned-demo
```

The command lists the open positions of this bot (filtered by the configured
`magic`), closes each one with an opposite `TRADE_ACTION_DEAL` and prints the
positions before and after (including the open time of every position). It
exits non-zero when a position is still open - of this bot
(`open_count_after`) or of anybody else (`open_count_after_all`) - so "the
close was sent" can never be mistaken for "the position is closed". Closing
reduces risk, so the dry-run evidence gate does not block it - the demo
account guard and the live acknowledgement still do.

The `e2e` command is the fixed end-to-end flow: one round, then close, and it
only succeeds when `positions_get()` is empty afterwards.

---

## 8. Demo gate - the road to a real environment

> A real environment (a demo account counts as one) may only be used after
> the dry-run has run for **at least 4 weeks** with **at least 50**
> cross validated signals, and both the win rate and the expectancy must be
> **positive**.

The gate is implemented in `stats.py` and enforced by the CLI before the MT5
adapter is used. `--stats` prints the numbers it is based on:

```
source     : logs/quant_cross
rounds     : 412 (executed 61)
coverage   : 4.31 weeks (2026-12-01T00:00:00+00:00 .. 2026-12-29T09:00:00+00:00)

model         signals  produced   wins  losses  pending  win_rate  expectancy
gpt               61        61     35       18        8     0.660       0.412
deepseek          61        61     33       20        8     0.623       0.298
```

### Overriding the gate (explicit, auditable, demo only)

The four week / fifty signal evidence bar cannot exist on day one, so the gate
can be overridden - but only in the open:

```bash
PYTHONPATH=src python -m quant_cross run --config config.toml --once --allow-unseasoned-demo
```

or permanently in the config file:

```toml
[demo_gate]
allow_unseasoned = true
```

What the override does - and what it does **not** do:

| | behaviour |
|---|---|
| scope | only `execution.mode = "demo"`; in dry-run the flag is ignored (a note is printed) |
| start-up | a loud `WARNING: THE DEMO GATE WAS OVERRIDDEN ...` on stderr |
| log | the run log starts with a `kind = "guard"` record carrying `demo_gate_overridden = true` plus the signal count and the week coverage that was measured at that moment; every round record repeats `demo_gate_overridden` and the same numbers |
| live trading | **never** bypassed: `live = true` without `i_understand_live_risk = true` and the written authorization file is refused, and live trading additionally refuses to start on an unseasoned override |
| breaker | the monthly drawdown breaker is not affected by the override |

The override does not cancel the gate, it turns a hard refusal into an
explicit, auditable, informed release.

---

## 9. Statistics

Paper trades are closed automatically: every round the dry-run adapter checks
the current price against the stop and the target of every open paper trade.
A price that touches the stop **and** the target counts as a loss (the intrabar
order is unknown). With a configured `[pricing] price_series` the whole cycle
runs offline:

```toml
[pricing]
price_series = { EURUSD = [1.10000, 1.10200, 1.10400, 1.10550] }
```

`python -m quant_cross --stats` aggregates the dry-run logs and reports, per
model:

* `signals` - cross validated signals that were actually traded (dry-run);
* `produced` - valid signals the model produced (before cross validation);
* `wins` / `losses` / `pending` - resolved / unresolved outcomes;
* `win_rate` and `expectancy` (mean R multiple) over the resolved signals;
* `coverage_weeks` - the calendar span of the dry-run history.

The same report feeds the demo gate.

---

## 10. Risk statement

* **This software can lose money.** A wrong model output, a wrong risk
  configuration or a wrong instrument profile can all produce a losing trade.
* Phase 1 is **dry-run only**: the `dryrun` adapter records what it *would*
  have sent and never opens a socket to a broker.
* The `mt5` adapter refuses to start on a non-demo account and requires the
  `i_understand_live_risk` acknowledgement **and** the owner's written
  authorization file for live trading (triple gate).
* The model output is untrusted input. It is validated against a strict
  schema, cross validated against a second model, and it never influences
  the position size.
* The risk limits are only as good as the account numbers behind them: in
  demo mode the equity, the loss counters and the open positions must be fed
  from the terminal (or from `[account]` in dry-run). Stale numbers weaken
  every limit.
* Backtesting and dry-running are not the market. A 4 week dry-run with 50
  signals is a *minimum* evidence bar, not a performance guarantee.
