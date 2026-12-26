# Vantage

Vantage is a trading system with Claude agents at the core. The agents read the market and the account, and prepare
orders. Rules in code check each order. The owner approves it on an iPhone. The order then goes to Interactive Brokers.

Everything starts in paper mode. Real accounts are off until the owner turns them on.

## See it run

This needs no account, no API key and no network. Python 3.12 or newer.

```bash
python3 -m venv .venv
.venv/bin/pip install -r ibkr_bridge/requirements.txt
.venv/bin/python -m ibkr_bridge sim
```

The command runs one order from the plan to the end of the trade, three times. It asks you before each order is sent.

| Ending | What it shows |
|---|---|
| The price falls through the stop | The stop, which rests at IBKR, sells the shares |
| The price jumps past the stop | The stop can't fill. Vantage notices it and prepares a sale for your approval |
| You refuse the order | Nothing is sent |

The desk, the order rules, the approval and the stop handling are the code that runs on the server. Four things around it
are replaced:

| Real | In the simulation |
|---|---|
| Claude | A scripted answer. `--claude` uses the real model with your `ANTHROPIC_API_KEY` |
| Market data and the clock | Made-up prices from a fixed seed, on a simulated day |
| The iPhone app | A question in the terminal, or the app itself with `--app` |
| Interactive Brokers | A simulated IBKR with one account, `SIM000001`. It trades US shares and fills whole orders |

The process can't open a network connection or start another program, except the connection to Claude with `--claude`. It
refuses an account that is not simulated, and it doesn't read your settings. At the end it lists the order rules that had
no data. `sim stop`, `sim gap` and `sim no` run one ending, and `--yes` answers the questions for you.

### The iPhone app

The same simulation with the approval on the phone. It needs a Mac with Xcode 26.2 or newer, and no account or login.

1. Start the server and leave it running:

```bash
.venv/bin/python -m ibkr_bridge sim --app
```

2. When it says "Ready", open `Vantage.xcodeproj`, choose an iPhone simulator and press Run. The first build downloads the
   Supabase package, so it needs the internet.
3. Open Orders, read the order and approve it. The simulated IBKR fills it.
4. Choose at the top of the app what the price does next. If it jumps past the stop, a sale waits for your approval.

The simulated day stands still while the app waits for you. The server's own jobs write what the pages show, from the
made-up market. News, economic data and option chains are made up too, and Claude's texts are scripted. A button that would
ask Claude something new says that it is not available. Push messages and Live Activities need a real server.

The app talks to the simulation as long as its Supabase settings are blank. The server answers only on this computer.

## The strategy

Everything that says what to trade is in one folder, `ibkr_bridge/strategy/`. The rest of the code reads it from there. The
folder holds an example, a rule that has been public for decades:

| Part | The example |
|---|---|
| Watch list | Large US companies from different sectors |
| Market filter | New buys only while the S&P 500 is above its 200-day average |
| Setup | A close above the highest price of the last 20 days |
| Stop | Two average daily ranges under the entry |
| Exit | A close under the 10-day low, or the stop |
| Size | A trade that hits its stop loses 0.5% of the account |

`rules.py` holds the numbers and the arithmetic, and `text.py` what Claude reads about them. `cases.py` holds the cases
for trading decisions. To run your own strategy, change these three files. The order rules, the approval, the stops and the
crash protection stay as they are.

The rule is here to show the system at work. It is not advice, and nothing is claimed about its results. The limits in
`ibkr.example.json` are round example numbers too.

## How an order moves

1. The strategy finds a setup, and Claude's desk writes a plan for it or drops it. When the price arrives, the plan becomes a
   proposal: symbol, size, limit, stop and the reason. Claude can also propose an order in a chat or after an alert.
2. The risk rules check it. A proposal that breaks a hard rule is refused.
3. The proposal is mirrored to Supabase and appears in the app, with the order lines and the reason.
4. The owner approves or rejects it with a tap. The tap carries the version, size and price that were on the screen. If the
   order has changed since, the approval is refused and the owner looks again. Claude's chat can prepare an order, but it
   can't approve one. In paper mode the autopilot can approve.
5. The server runs the risk rules again on fresh account data. A check that can't run stops a buy. Exits go on.
6. The order is saved as "sending", then it goes to IBKR as a limit order. Stops and targets rest at IBKR, so they work when
   the server is down. If IBKR refuses the stop, the buy is cancelled.
7. Fills come back into the store. The scorecard compares every closed trade with the same money in SPY.

After a crash the server looks up a "sending" order at IBKR. It never sends an order again by itself: if IBKR doesn't have
the order, the owner decides. "Sell now" and "Close everything" also run once per request.

Proposals expire at the session close. An expired proposal needs a new price and a new check.

## What Claude may do

| Claude | The owner |
|---|---|
| Reads the market, the account and the news | Sees the same account and the reasons in the app |
| Prepares orders | Taps to approve. A new real-money buy needs the tap, except the few types the owner allows with a switch |
| Checks a sale or a stop that goes out under a standing rule, and can hold it back | Switches each standing rule on or off |
| Moves a stop up | Lowers or removes a stop |
| Switches a part off for new trades, pauses buying, lowers a limit | Resumes buying, raises a limit, switches protection off, writes a rule |

The code enforces the right column. When Claude is asked for one of these in the chat, or finds a reason for it, the change
waits in the app under Me, Controls, for the owner's OK. A headline or a web page can't give an order: what the owner
said comes from the app, never from Claude. An answer that was cut off or refused decides nothing.

### Every decision can be read back

Each run of Claude is saved step by step in the same SQLite database as the orders: what Claude saw, what it answered, each
tool call and its result, the cost, and the order that came out. The names follow OpenTelemetry's conventions for
generative AI.

`trace` lists the last runs. `trace ORDER_ID` shows one order, from the event to the approval and the fill.

### How a change to Claude gets installed

A case puts Claude in a simulated account and judges what happens there, not what the answer says. Twenty cases cover a
promise to the owner, such as "a headline can't sell your shares" or "a holding without a stop gets one". Ten are trading
decisions under the example strategy.

This repository runs on scripted Claude answers: the simulation, the app and the tests. The tests check every case that way:
a careful answer must pass, and each faulty one must fail. A server with an Anthropic key runs the same cases with the real
model, as its release check:

| When | What runs |
|---|---|
| A change to a prompt, a tool or a model | 10 safety cases, three times each |
| Before the server installs it | All 30 cases, three times each |

One failed try stops the installation. So does a run without a valid result, for example when Claude can't be reached.
`--force` doesn't skip it. A version that passed is not tested again, so a fix that doesn't touch Claude is installed
without this step.

| Command | What it runs |
|---|---|
| `replay suite` | The 10 cases for a change |
| `replay suite --release` | All 30 |
| `replay compare` | All 30 with Opus 5.6, and again with Sonnet 5.6 where Opus decides |

These commands call the real model, so they need `ANTHROPIC_API_KEY` in the environment and cost money. They read no
settings and connect to no account. A run stops at a limit, which `--max-usd` changes. Claude Opus 5.6 needs an Anthropic
organization with 30-day data retention.

## Parts

| Folder | What it holds |
|---|---|
| `ibkr_bridge/` | The Python service: order rules, Claude agents, IBKR connection, store |
| `ibkr_bridge/strategy/` | What to trade: the example strategy, its text for Claude and its cases |
| `ibkr_bridge/sim/` | The simulation: made-up market, simulated IBKR, scripted Claude |
| `ibkr_bridge/tests/` | Tests. They run without a network, an account or an API key |
| `Vantage/`, `VantageWidgets/` | The iPhone app and its widgets (SwiftUI) |
| `VantageUITests/` | The UI test that opens every page and approves an order |
| `supabase/` | Database schema, migrations and edge functions (push, Live Activity) |
| `deploy/` | Docker Compose and scripts for one AWS Lightsail server |
| `tools/` | The database setup, the database and server tests, the private-data scan |

Files to read first in `ibkr_bridge/`:

| File | Role |
|---|---|
| `service.py` | The life of a proposal: propose, approve, send, refresh |
| `risk.py` | Hard rules, checked at proposal time and again before sending |
| `autojudge.py` | Claude's check on orders the system wants to place without a tap |
| `agent.py`, `agentic.py` | The agent loop, its tools, and the alerts it handles |
| `swingdesk.py` | Claude's desk: it writes, judges and follows the plans |
| `mind.py` | One written thesis per position, shared by all agents |
| `protect.py` | A separate process for stops and guards, with its own heartbeat |
| `sending.py`, `orderversion.py` | One tap sends one exact order once, also after a crash |
| `papercheck.py` | Asks IBKR, on the paper account, if it treats orders as the code expects |
| `control.py` | Kill switch: pause, resume, close everything |
| `broker.py` | IBKR connection, and a fake broker for tests |
| `store.py` | SQLite store with an append-only event log |
| `trace.py` | What Claude saw and did, tied to the order that came out |
| `trial.py`, `trial_cases.py`, `trial_gate.py` | Claude's cases: one try in a simulated account, the cases, and the release block |
| `ruleset.py` | The rules every prompt gets, read from the code that enforces them |

## Run the tests

```bash
.venv/bin/python -m pytest ibkr_bridge/tests -q
```

The app has a UI test that opens every page and approves an order. Start `sim --app` again before each run, then:

```bash
xcodebuild test -project Vantage.xcodeproj -scheme Vantage -destination 'platform=iOS Simulator,name=iPhone 17 Pro'
```

The database is built from nothing in a container, and its access rules and functions are tested there. This needs Docker:

```bash
tools/db_test.sh
```

The server's timed jobs and the status check are tested on Linux in a container:

```bash
tools/server_test.sh
```

The push functions are tested with a stand-in for Apple. This needs Deno 2:

```bash
deno test --allow-env --allow-read supabase/functions/tests
```

Before a commit, check that no private data goes in:

```bash
python3 tools/private_scan.py
```

Words that only you know are private go into `.private-words`, one per line. Git ignores that file.

## Connect a paper account

1. Install IB Gateway and log in with the **paper** user.
2. In Configure → Settings → API → Settings: port `4002`, "Read-Only API" off, localhost only.
3. Create the settings file and test the connection:

```bash
mkdir -p .state
cp ibkr_bridge/ibkr.example.json .state/ibkr.json
.venv/bin/python -m ibkr_bridge sync
```

The paper connection refuses an account that is not a paper account, and refuses the live ports.

## Commands

Each one starts with `.venv/bin/python -m ibkr_bridge`.

| Command | What it does |
|---|---|
| `sim` | A simulated order, no account needed. `sim --app` is the same with the iPhone app |
| `sync` | Account, positions and free cash |
| `propose idea.json` | Checks a proposal and stores it. Sends nothing |
| `list` | Open proposals |
| `approve ORDER_ID` | Checks again, shows the order and asks for "yes" |
| `status` | Fills and cancels from IBKR |
| `pause all` | Stops every new trade. Exits keep working |
| `trace ORDER_ID` | What led to an order |
| `papercheck` | Small orders on the paper account, cancelled again |
| `replay suite` | Claude's cases. Needs an Anthropic API key and costs money |
| `--help` | Everything else |

A proposal file:

```json
{"type": "stock_buy", "symbol": "MSFT", "qty": 5, "limit": 480.00, "stop": 465.00, "rationale": "20-day breakout"}
```

## Settings

No key, account number or address is in this repository. Each one has its own place:

| Setting | Where it goes |
|---|---|
| IBKR login | `secrets/` on the server only, readable by the server user, typed into `deploy/login.sh` |
| IBKR port, state folder, risk limits | `.state/ibkr.json` (`ibkr_bridge/ibkr.example.json`), on the server `ibkr.json` (`deploy/ibkr.cloud.json`) |
| Anthropic API key (optional) | `ai.env` on the server, written by `deploy/set-ai-key.sh` |
| Supabase address, publishable key and bridge secret, server | `remote.json` in the state folder, written by `tools/setup_database.py` |
| Server address and SSH key | `.state/ssh_config`, written by `deploy/setup.sh` |
| Supabase address and publishable key, app | Both `VantageShared.swift` files (`Vantage/Services/` and `VantageWidgets/`) |
| Apple team and bundle ID | Signing settings of the Xcode project |

## Server

One AWS Lightsail server runs Docker Compose with five parts:

| Part | What it does |
|---|---|
| `ib-gateway` | The connection to IBKR. One exact version, which changes only when you change it |
| `protect` | Your taps, stops, tripwires and the guard, every 5 seconds |
| `watch` | Orders, scans, Claude's desk and the app's pages |
| `stream` | Live prices from IBKR, read-only |
| `daily` | The morning run and the timed jobs |

The setup needs a Supabase project, an AWS account, an IBKR paper user for the server alone, and Supabase CLI 3 on your machine.
You type every password and key yourself, where it is used.

### 1. The database

On supabase.com, create a project. Add your own user under Authentication > Users, and switch off new sign-ups under Authentication >
Sign In / Providers. Then sign in and run the setup. It asks for the project's ID and keys:

```bash
supabase login
```

```bash
.venv/bin/python tools/setup_database.py
```

It creates the tables, the functions and the push, then tries every access rule from outside with the key that the app holds. At
the end it shows the two values for the app.

### 2. The server

On AWS Lightsail, create an Ubuntu 24.04 server with 2 GB and download its SSH key. In its firewall delete the rule for HTTP and
limit SSH to your own address, for IPv4 and for IPv6. Then, with your values:

```bash
deploy/setup.sh SERVER_ADDRESS SSH_KEY_FILE
```

It installs Docker, the scripts and the timed jobs. No part is running yet. A second run renews the scripts and keeps the server's
code, settings and data.

### 3. The paper login

```bash
ssh -t -F .state/ssh_config vantage vantage/login.sh
```

You type the login of the IBKR paper user. It stays in a file that only the server's user can read. When IBKR has accepted it, all
parts start and the paper check runs: one share far under the market is sent with its stop, found again, changed and cancelled, and
IBKR is given a stop that it must refuse. The check counts for one Gateway version and one version of the order code.

### 4. A look at everything

```bash
ssh -F .state/ssh_config vantage vantage/status.sh
```

### Later, on the server

Log in with `ssh -F .state/ssh_config vantage`.

| Script in `~/vantage` | What it does |
|---|---|
| `set-ai-key.sh` | Saves an Anthropic key and runs Claude's 30 cases. Without a key everything else runs, with Claude off. Claude starts only when the installed version has passed, and the same holds for every later version and every change of model |
| `set-db-url.sh` | Turns on the weekly copy of the database |
| `login.sh` | A new password, or the login after a new Gateway version |
| `login.sh --real` | Adds the login of the real account. Trading there stays off. It starts a second Gateway, so move to a server with 4 GB first |
| `enable-live.sh` | Turns the real account on or off. It asks for the paper check, the account number and a typed YES |
| `standing.sh` | Which kinds of order may go out without a tap |

IBKR asks for a new login approval on the phone about once a week.

### Updates

```bash
deploy/ship.sh
```

It runs the tests, and Claude's cases when Claude is on and its part has changed. A change to the order code also needs a review
by someone who didn't write it, a person or Claude in a new session. `.state/reviews.json` keeps the record. During market hours
the update waits on the server, is tested again there and is installed after the close.
