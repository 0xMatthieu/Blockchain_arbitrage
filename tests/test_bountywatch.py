import json
from datetime import datetime, timezone

from bountywatch import sources as S
from bountywatch.watch import Watch, is_open


def cantina_json(status="live", pot="1000", scope=None):
    return json.dumps([{"id": "c1", "name": "Foo", "url": "https://cantina.xyz/bounties/c1", "status": status,
                        "timeframe": {"start": "2026-12-01T00:00:00Z", "end": None}, "totalRewardPot": pot,
                        "submissionFee": "50.00", "kycRequired": True, "company": {"name": "Foo Labs"},
                        "assetGroups": scope or [{"name": "Smart Contracts", "assets": ["0xabc"]}]}])


def immunefi_html(updated="2026-12-11T09:01:32Z", paused=None):
    prog = {"contentfulId": "db_1", "slug": "rysk-finance", "url": "/bug-bounty/rysk-finance/information/",
            "launchDate": "2026-12-03T15:00:00.000Z", "updatedDate": updated, "pausedAt": paused, "kyc": False,
            "maxBounty": 150000, "project": "Rysk Finance", "tags": {"language": ["Solidity"], "programType": ["Smart Contract"]},
            "inviteOnly": False, "isPayToSubmit": True, "payToSubmitFeeUsdc": 50}
    payload = '["$","main",null,{"bounties":[' + json.dumps(prog) + "]}]"
    escaped = json.dumps(payload)[1:-1]   # as a JS string literal inside the page
    half = len(escaped) // 2
    while escaped[half - 1] == "\\":
        half += 1
    return (f'<script>self.__next_f.push([1,"{escaped[:half]}"])</script>'
            f'<script>self.__next_f.push([1,"{escaped[half:]}"])</script>')


HP = """<span class="_badge"><!--[--> Live<!--]--></span></div><a href="/audit-programs/beldex-audit-contest" class="_t">
<!--[--><h3 class="x"><!--[-->Beldex &amp; Co Audit Contest<!--]--></h3><!--]--></a></div><p>desc</p><dl>
<div><dt><!--[-->Start date:<!--]--></dt><dd><!--[-->09 Dec 2026<!--]--></dd></div><div><dt><!--[-->End date:<!--]--></dt>
<dd><!--[-->30 Dec 2026<!--]--></dd></div><div><dt><!--[-->Submissions:<!--]--></dt><dd><!--[-->781<!--]--></dd></div></dl>
<dl><div><dt><!--[--> Up to: <!--]--></dt><dd><!--[-->$40,000<!--]--></dd></div></dl>"""


def test_parsers():
    c = S.parse_cantina(cantina_json(), "bounty")[0]
    assert (c["status"], c["reward_usd"], c["fee_usd"], c["kind"]) == ("live", 1000.0, 50.0, "bounty")
    i = S.parse_immunefi(immunefi_html(), "bounty")[0]
    assert (i["id"], i["reward_usd"], i["fee_usd"], i["status"]) == ("rysk-finance", 150000.0, 50.0, "live")
    assert i["url"] == "https://immunefi.com/bug-bounty/rysk-finance/information/"
    assert S.parse_immunefi(immunefi_html(paused="2026-12-20T00:00:00Z"), "bounty")[0]["status"] == "paused"
    h = S.parse_hackenproof(HP)[0]
    assert (h["name"], h["status"], h["reward_usd"], h["start"], h["end"]) == \
        ("Beldex & Co Audit Contest", "live", 40000.0, "09 Dec 2026", "30 Dec 2026")


def test_open_needs_future_end():
    now = datetime(2026, 12, 21, tzinfo=timezone.utc)
    assert is_open({"status": "live", "end": "2026-12-30T00:00:00Z"}, now)
    assert not is_open({"status": "live", "end": "2026-12-20T23:00:00.000Z"}, now)   # ended, still labelled live
    assert is_open({"status": "live", "end": None}, now)
    assert is_open({"status": "live", "end": "30 Dec 2026"}, now)
    assert not is_open({"status": "complete", "end": None}, now)


def test_baseline_then_events(tmp_path):
    w = Watch(tmp_path / "w.sqlite", tmp_path / "e.jsonl")
    src = {"pot": "1000", "scope": None, "status": "live", "extra": []}

    def fetch():
        items = S.parse_cantina(cantina_json(src["status"], src["pot"], src["scope"]), "bounty")
        return items + src["extra"]

    assert w.run_once({"cantina": fetch}) == []                       # first pass: baseline only
    assert w.run_once({"cantina": fetch}) == []                       # nothing changed
    src["scope"] = [{"name": "Smart Contracts", "assets": ["0xabc", "0xdef"]}]   # new contract in scope
    ev = w.run_once({"cantina": fetch})
    assert [e["event"] for e in ev] == ["changed"] and "scope" in ev[0]["detail"]
    src["status"] = "paused"
    w.run_once({"cantina": fetch})
    src["status"] = "live"
    assert [e["event"] for e in w.run_once({"cantina": fetch})] == ["opened"]
    extra = S.parse_cantina(cantina_json().replace('"c1"', '"c2"'), "bounty")
    src["extra"] = extra
    assert [e["event"] for e in w.run_once({"cantina": fetch})] == ["new"]
    assert len((tmp_path / "e.jsonl").read_text().splitlines()) == 4
    assert "Foo" in w.report()


def test_broken_source_does_not_stop_others(tmp_path):
    w = Watch(tmp_path / "w.sqlite", tmp_path / "e.jsonl")
    def boom():
        raise RuntimeError("HTTP 429")
    w.run_once({"bad": boom, "cantina": lambda: S.parse_cantina(cantina_json(), "bounty")})
    runs = w.db.execute("SELECT platform, ok FROM runs ORDER BY platform").fetchall()
    assert runs == [("bad", 0), ("cantina", 1)]
