"""Bridge configuration. Defaults are deliberately conservative."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, asdict
from pathlib import Path

from .exits import ExitRules


@dataclass
class RiskLimits:
    max_position_pct: float = 0.20          # one name (or one put's assignment) <= 20% of net liq
    max_trade_risk_pct: float = 0.01        # stock: (limit - stop) * qty <= 1% of net liq
    max_spread_risk_pct: float = 0.01       # one put spread's max loss <= 1% of net liq
    max_open_spread_risk_pct: float = 0.05  # all put spreads together <= 5% of net liq
    max_orders_per_day: int = 10            # runaway-loop brake
    max_dte: int = 60                       # no options further out than this
    min_dte: int = 1                        # no same-day expiries
    require_stop_for_stock: bool = True
    allowed_symbols: list[str] | None = None    # None = any symbol
    # Size every limit as if the account were this big (None = use the real net liq). Paper accounts start at $1M;
    # this keeps paper trades the size real ones will be.
    sizing_capital: float | None = None


LONG_TERM_FUNDS = ("VTI", "VXUS", "BND")


@dataclass
class LiveConfig:
    """Real-money trading. OFF unless the owner turns it on in ibkr.json:
      "live": {"enabled": true, "sleeve_enabled": true, "account": "U1234567"}
    It can never be switched on from overrides.json or anything else in the state folder. Every order that opens a
    position is approved on the phone. risk.check_live applies these limits."""
    enabled: bool = False               # connects to the real account and shows it
    sleeve_enabled: bool = False        # the second switch: orders for the real account
    account: str | None = None          # the exact live account id (U...); required
    host: str = "127.0.0.1"
    port: int = 4001                    # IB Gateway live (TWS live = 7496)
    client_id: int = 27
    # who may propose an order: the swing desk, the owner in the chat, Claude on its own, a buy-back after a crash
    # sale, a hedge
    strategies: list[str] = field(default_factory=lambda: ["swingdesk", "ask", "claude", "reentry", "hedge"])
    max_risk_pct: float = 0.01          # the most one trade can lose
    max_open_risk_pct: float = 0.05     # all open spreads together
    name_max_pct: float = 0.15          # one name (shares + puts that could be assigned)
    min_buy_usd: float = 500.0         # a smaller position pays too much in fees
    max_holdings: int = 10              # no NEW name past this many held (adding to a held name is fine)
    max_new_week: int = 3               # new positions of the system per New York week (Mon-Fri)
    hedge_max_pct: float = 0.02         # a hedge (bought index puts): the premium
    capped_only: bool = True            # no uncapped sold puts on real money: put spreads only
    income_max_pct: float = 0.25        # cash-secured puts: all assignment cash together
    brake_drawdown: float = 0.20        # this far under the account's high -> no new trades until the owner resumes
    # held for the long term: no rule sells them and they need no stop
    long_term_funds: list[str] = field(default_factory=lambda: list(LONG_TERM_FUNDS))
    # Separate real accounts by purpose (accounts.py). `account` above is the ACTIVE account. roles =
    # {"income": "U...", "longterm": "U..."} comes ONLY from the top-level "accounts" key of ibkr.json (never
    # overrides.json). A role account is used once it holds >= min_funded; until then its trades stay on the active one.
    roles: dict = field(default_factory=dict)
    min_funded: float = 500.0


@dataclass
class GuardConfig:
    """Intraday market guard (guard.py): runs every interval_sec in US market hours."""
    enabled: bool = True
    interval_sec: int = 120
    market_drop: float = 0.02           # SPY down 2% on the day -> alert (3% -> "falling hard")
    vix_jump: float = 0.25              # VIX up 25% on the day
    option_day_drop: float = 0.40       # a bought option down 40% today
    option_total_drop: float = 0.50     # ... or down 50% from what it cost
    short_option_mult: float = 2.0      # a sold option now worth 2x the credit
    stock_day_drop: float = 0.05        # a stock down 5% today
    reentry_bounce: float = 0.03        # re-entry ping when it's 3% back above the guard exit


@dataclass
class OvernightConfig:
    """24-hour watch outside US regular hours (overnight.py): US futures, Asia/Europe, held positions pre/after."""
    enabled: bool = True
    futures_watch: float = 0.010        # ES/NQ down 1% vs the US cash close -> heads-up
    futures_shock: float = 0.020        # 2% -> shock (new longs wait at the open)
    futures_severe: float = 0.040       # 4% -> severe (trim leveraged/high-beta outside RTH, tap for live)
    index_shock: float = 0.030          # Japan / Korea / Europe index down 3%
    held_shock: float = 0.05            # a held stock down 5% pre/after market vs its close
    held_severe: float = 0.10           # ... 10% -> severe trim candidate
    btc_drop: float = 0.10
    usdjpy_move: float = 0.025           # yen carry unwind
    yield_jump_bp: float = 20.0         # US 10-year up 20bp
    max_pushes: int = 5                 # per night / session
    trim_fraction: float = 0.5          # severe: sell half of the position


@dataclass
class CrashConfig:
    """Crash protocol (crash.py): a market crash sells before the stops, around the clock, then watches to buy back."""
    enabled: bool = True
    fraction: float = 0.5               # share of an ordinary position sold (leveraged / high beta / -10% names: all)
    high_beta: float = 1.5
    slip: float = 0.01                  # LMT this far under the last price in regular hours
    ext_slip: float = 0.02              # ... pre-market / after hours
    night_slip: float = 0.03            # ... IBKR overnight venue (20:00-03:50 ET, thin)
    overnight_route: bool = True        # sell through the OVERNIGHT venue at night instead of waiting for 04:00


@dataclass
class AIConfig:
    """Claude on the server (ai.py): reviews, briefs, headline triage, ask, weekly. Key: ANTHROPIC_API_KEY (server env)."""
    enabled: bool = True
    # ALERT line, never a stop: the system skips nothing because of it; pushes at 80% and 100%, then every +$50
    # over it
    monthly_usd: float = 100.0
    # a day that spends this much (and every +$25 after) pushes too: shows a runaway loop.
    # Past the day's target the system PACES: background events (news, earnings reports, indicator zones) go to the
    # inbox without a Claude run and timed check-ins come half as often. Protection, tripwires, earnings
    # moves, system problems, order reviews, the desk and the owner's own questions always get Claude.
    day_alert_usd: float = 10.0
    # target spend per trading day (weekends: weekend_day_usd). A HARD budget for the alert dispatcher and timed
    # check-ins: past it only emergencies wake Claude
    day_target_usd: float = 5.0
    weekend_day_usd: float = 2.0
    dispatch_max_day: int = 20          # dispatcher Claude runs per NY day; then only emergencies
    review_model: str = "claude-sonnet-5-6"
    # The strongest model where a decision is made: the three rounds, order reviews, the owner's chat, and
    # alerts that can't wait (crash, guard). Everything else keeps Sonnet / Haiku.
    # Empty = review_model.
    round_model: str = "claude-opus-5-6"
    order_model: str = "claude-opus-5-6"  # order reviews (decide / ai.review)
    chat_model: str = "claude-opus-5-6"   # Ask Claude in the app
    urgent_model: str = "claude-opus-5-6"  # dispatcher batches with an event that can't wait
    deep_model: str = "claude-opus-5-6"   # weekly evaluation
    brief_model: str = "claude-sonnet-5-6"  # daily briefs (half Opus's price)
    # headline triage + the dispatcher's gatekeeper (gate.py): Haiku triages alert batches before Sonnet. 'auto'
    # = shadow (judge + log only) until gate_live_from, then on unless the shadow record shows a batch it would
    # have skipped where Sonnet acted. 'off' | 'shadow' | 'on' force a mode.
    fast_model: str = "claude-haiku-5-5"
    effort: str = "medium"              # how much Claude thinks: low | medium | high | xhigh. The fast model always runs on low
    gate_mode: str = "auto"
    # decide_mode (decide.py): one decider with one answer schema. 'shadow' = the review / desk / one-door paths
    # decide on their own and the one decider answers the same questions on the side (logged + graded, never
    # acted on), at most decide_shadow_day_usd a day. 'on' = the roles take their verdict from it; only the
    # owner turns it on.
    # fallback: a second route to the same models when the first-party API is down or its monthly limit is used
    # up. "aws" = Claude Platform on AWS (Anthropic-operated, same API, bare model ids, web search + caching
    # work; billed through AWS). OFF until the owner sets it up: AWS credentials + AWS_REGION +
    # ANTHROPIC_AWS_WORKSPACE_ID in the server's environment (never in this config) and `anthropic[aws]` in the image.
    fallback: str = "off"               # off | aws
    fallback_region: str = ""           # else AWS_REGION
    fallback_workspace: str = ""        # else ANTHROPIC_AWS_WORKSPACE_ID
    decide_mode: str = "on"             # off | shadow | on (see above)
    # with 'on', only these roles use the one decider; the one door + desk keep their own paths
    decide_roles: tuple = ("review",)
    decide_shadow_day_usd: float = 1.0
    gate_live_from: str = ""
    cache_ttl: str = "1h"               # system + tools prompt cache for the tool loop: 1h (2x write, survives gaps
                                        # between alert runs) or 5m; refused by the API -> falls back to 5m
    review_searches: int = 2           # searches are most of a review's cost
    brief_searches: int = 6            # web searches per brief
    reviews_per_run: int = 6           # symbols per run (all of a symbol's orders = one review)
    reuse_hours: int = 2               # same symbol + strategy reviewed today within this -> reuse (stale = 3 h -> fresh look)
    pm_brief: str = "auto"               # auto = only on days that need it (earnings on your names, sell-off, big moves); always | off
    triage_per_run: int = 25
    agentic: bool = True               # alerts go to Claude first (agentic.py): it acts, then pushes what it did


@dataclass
class StandingConfig:
    """Standing approvals (standing.py): rule sets the owner pre-approves so the system can act while they are away.
    Read ONLY from the top-level "standing" key of ibkr.json, written by ~/vantage/standing.sh, which
    the owner runs; never from overrides.json. Everything off by default. Each auto-approval still goes through the
    full risk re-check on fresh account data, and new risky ideas (swings, option buys) are never covered."""
    exits: bool = False             # risk-reducing closes: a plan's exit, protective stops (not guard panic closes, not rolls)
    ladders: bool = False           # the other bids of an order you asked for at several prices, once you approved one
    claude: bool = False            # system buys Claude's review marked OK today (or Claude's own fix), within day_usd
    day_usd: float = 5000.0        # opening trades auto-approved per New York day (notional / put collateral)


def home() -> Path:
    """The folder that holds this copy's settings and data: .state inside the project (git ignores it). A second
    checkout has its own folder, so two installations on one machine never read each other's settings or orders."""
    return Path(os.environ.get("VANTAGE_STATE") or Path(__file__).resolve().parent.parent / ".state")


def settings_file() -> Path:
    """ibkr.json. On the server it lies outside the data folder ($VANTAGE_IBKR_CONFIG), read-only for the services."""
    return Path(os.path.expanduser(os.environ.get("VANTAGE_IBKR_CONFIG") or str(home() / "ibkr.json")))


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 4002                # IB Gateway paper. TWS paper = 7497. Live ports are refused below.
    client_id: int = 17
    account: str | None = None      # None = first managed account
    state_dir: str = field(default_factory=lambda: str(home()))
    risk: RiskLimits = field(default_factory=RiskLimits)
    exits: ExitRules = field(default_factory=ExitRules)
    live: LiveConfig = field(default_factory=LiveConfig)
    # Every paper proposal is placed automatically, so results measure the proposals, not which ones got tapped.
    # Real money always needs a tap.
    paper_autopilot: bool = True
    guard: GuardConfig = field(default_factory=lambda: GuardConfig())
    overnight: OvernightConfig = field(default_factory=lambda: OvernightConfig())
    crash: CrashConfig = field(default_factory=lambda: CrashConfig())
    ai: AIConfig = field(default_factory=lambda: AIConfig())
    standing: StandingConfig = field(default_factory=lambda: StandingConfig())

    @property
    def state_path(self) -> Path:
        p = Path(os.path.expanduser(self.state_dir))
        p.mkdir(parents=True, exist_ok=True)
        return p

    def to_dict(self) -> dict:
        return asdict(self)


LIVE_PORTS = {4001, 7496, 4003}   # IB Gateway live, TWS live, the live API inside the Docker setup


def load_config(path: str | None = None) -> Config:
    """Load settings_file() (or the given path); missing keys fall back to defaults."""
    path = path or str(settings_file())
    cfg = Config()
    if os.path.exists(path):
        raw = json.load(open(path))
        risk = raw.pop("risk", {})
        for role, acct in (raw.pop("accounts", {}) or {}).items():     # real accounts by purpose: ibkr.json only
            if role in ("income", "longterm") and acct:
                if not str(acct).upper().startswith("U"):
                    raise SystemExit(f"accounts.{role} must be a real account id (U...), got {acct}")
                cfg.live.roles[role] = str(acct)
        for k, v in (raw.pop("standing", {}) or {}).items():   # standing approvals: ONLY ibkr.json (standing.sh)
            if hasattr(cfg.standing, k):
                setattr(cfg.standing, k, v)
        for k, v in raw.pop("live", {}).items():          # live settings: ONLY from ibkr.json
            if hasattr(cfg.live, k):
                setattr(cfg.live, k, v)
        for k, v in raw.pop("exits", {}).items():
            if hasattr(cfg.exits, k):
                setattr(cfg.exits, k, v)
        for k, v in raw.items():
            if hasattr(cfg, k):
                setattr(cfg, k, v)
        for k, v in risk.items():
            if hasattr(cfg.risk, k):
                setattr(cfg.risk, k, v)
    # Optional overrides next to the state (same shape as ibkr.json). Lets settings be
    # changed from the app without touching ibkr.json.
    ov = Path(os.path.expanduser(cfg.state_dir)) / "overrides.json"
    if ov.exists():
        o = json.load(open(ov))
        for section in ("risk", "exits", "guard", "overnight", "crash", "ai"):
            target = getattr(cfg, section)
            for k, v in o.pop(section, {}).items():
                if hasattr(target, k):
                    setattr(target, k, v)
        o.pop("live", None)                                # never enable real money from the Vantage folder
        o.pop("accounts", None)                            # ... nor point it at other real accounts
        o.pop("standing", None)                            # ... nor pre-approve real-money orders
        for k, v in o.items():
            if hasattr(cfg, k) and k not in ("port", "state_dir", "live", "standing"):   # never flip ports from here
                setattr(cfg, k, v)
    if int(cfg.port) in LIVE_PORTS:
        raise SystemExit(f"Port {cfg.port} is a LIVE trading port. The paper bridge only talks to paper "
                         f"(IB Gateway 4002 / TWS 7497); real money goes through the separate 'live' block.")
    if cfg.live.enabled:
        acct = str(cfg.live.account or "")
        if not acct or acct.upper().startswith("DU"):
            raise SystemExit("live.enabled needs live.account set to your real account id (U...), not a paper DU id")
        if int(cfg.live.port) == int(cfg.port):
            raise SystemExit("live.port must differ from the paper port")
    return cfg
