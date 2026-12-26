"""Live headlines: classify, merge/dedupe, pushes only for real holdings / alarms."""
import json
from datetime import datetime, timezone

from ibkr_bridge import newsfeed as nf

NOW = datetime(2026, 10, 22, 15, 0, tzinfo=timezone.utc)


def test_classify():
    assert nf.classify("Apple cuts guidance, shares plunge") == ("high", "bearish", False)
    assert nf.classify("Microsoft beats and raises outlook")[:2] == ("high", "bullish")
    assert nf.classify("Circuit breaker halts trading after 7% drop")[2] is True
    assert nf.classify("Five charts to watch this week")[0] == "normal"


def test_run_pushes_only_real_holdings_and_alarms(tmp_path):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({"account": {"positions": [
        dict(symbol="AAPL", sec_type="STK", qty=2)]}}))
    (tmp_path / "ibkr_snapshot.json").write_text(json.dumps({"account": {"positions": [
        dict(symbol="KO", sec_type="STK", qty=100)]}}))
    y = {"AAPL": [dict(title="Apple cuts guidance", url="u1", source="Reuters", at="2026-10-22T14:00:00+00:00",
                       tickers=["AAPL"])],
         "KO": [dict(title="Coca-Cola downgraded", url="u2", source="X", at="2026-10-22T14:00:00+00:00", tickers=["KO"])]}
    rss = lambda n, u: [dict(title="Circuit breaker halts trading on NYSE", url=f"r-{n}", source=n,
                             at="2026-10-22T14:30:00+00:00", tickers=[])] if n == "CNBC" else []
    sent = []

    class R:
        def alert(self, t, b, tk, pr, kind, **kw): sent.append((t, tk))
        def publish(self, k, d): self.doc = d

    r = R()
    d = nf.run(tmp_path, r, NOW, log=lambda *a: None, fetch_yahoo=lambda s: y.get(s, []), fetch_rss=rss)
    assert {tk for _, tk in sent} == {"AAPL", "NEWS"}           # paper KO downgrade: no push
    assert any(x["heldPaper"] == ["KO"] for x in d["items"])
    nf.run(tmp_path, r, NOW, log=lambda *a: None, fetch_yahoo=lambda s: y.get(s, []), fetch_rss=rss)
    assert len(sent) == 2                                    # once per headline


def test_clickbait_never_alarms():
    assert nf.classify("If a Stock Market Crash Is Coming, History Says Do This")[2] is False
    assert nf.classify("NYSE trading halted after circuit breaker trips")[2] is True
