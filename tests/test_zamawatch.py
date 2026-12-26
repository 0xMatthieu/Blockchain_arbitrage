import json

from eth_utils import keccak

from zamawatch import watch as zw


def word(x) -> str:
    if isinstance(x, str):
        return x[2:].lower().rjust(64, "0")
    return format(int(x), "064x")


def enc_pairs(pairs):
    body = [word(32), word(len(pairs))]
    for u, w, v in pairs:
        body += [word(u), word(w), word(1 if v else 0)]
    return "0x" + "".join(body)


U1, W1 = "0x" + "a1" * 20, "0x" + "b1" * 20
U2, W2 = "0x" + "a2" * 20, "0x" + "b2" * 20
IMPL_STD = "0x" + "c1" * 20
IMPL_NEW = "0x" + "c9" * 20
UIMPL = "0x" + "d1" * 20


class FakeChain:
    def __init__(self):
        self.impls = {a.lower(): "0x" + "e0" * 20 for a in zw.HOST.values()}
        self.impls.update({W1: IMPL_STD, U1: zw.ZERO})
        self.pairs = [(U1, W1, True)]
        self.pauser = "h1"

    def impl(self, a):
        return self.impls.get(a.lower(), zw.ZERO)

    def call(self, a, data):
        assert a == zw.REGISTRY and data == zw.SEL_PAIRS
        return enc_pairs(self.pairs)

    def code_hash(self, a):
        return self.pauser

    def balance_of(self, token, holder):
        return 123

    def symbol(self, token):
        return "TKN"


SAFE_SRC = {"src/Token.sol": "contract T { function recover(address r) external onlyOwner { r.call{value: 1}(\"\"); } }"}
EVIL_SRC = {"src/Vault.sol": "contract V {\n function execute(address target, bytes calldata data) external {\n"
                             "  (bool ok,) = target.call(data);\n }\n}",
            "@openzeppelin/contracts/utils/Address.sol": "function functionCall(address t, bytes memory d) { t.call(d); }"}


def make(tmp_path, chain, sources):
    return zw.Watch(chain=chain, sources_fn=lambda a: sources.get(a.lower()), db_path=tmp_path / "z.sqlite",
                    events_path=tmp_path / "e.jsonl", src_dir=tmp_path / "src")


def test_selector_and_decode():
    assert zw.SEL_PAIRS == "0x" + keccak(text="getTokenConfidentialTokenPairs()")[:4].hex()
    assert zw.SEL_BALANCE == "0x" + keccak(text="balanceOf(address)")[:4].hex()
    assert zw.decode_pairs(enc_pairs([(U1, W1, True), (U2, W2, False)])) == [(U1, W1, True), (U2, W2, False)]
    assert zw.decode_pairs("0x") == []


def test_scan_sources_flags_user_target_not_libs_or_admin():
    evil = zw.scan_sources(EVIL_SRC)
    assert any(h["kind"] == "batch/execute entry" for h in evil)
    assert any(h["kind"] == "low-level call" and not h["likely_safe"] for h in evil)
    assert all("@openzeppelin" not in h["file"] for h in evil)
    safe = zw.scan_sources(SAFE_SRC)
    assert safe and all(h["likely_safe"] for h in safe)


def test_scan_sources_precision():
    src = {"src/V.sol": "\n".join([
        "contract V {",
        "  function adminThing() external onlyOwner { x = 1; }",            # neighbour's modifier must not mask
        "  function exec2(address t, bytes calldata d) external {",
        "    t.call(d);",                                                   # real lead
        "  }",
        "  function pay(address token, address to) internal {",
        "    token.call(abi.encodeCall(IERC20.transfer, (to, 1)));",        # fixed selector: safe
        "  }",
        "  function managementFee() external view returns (uint96) {}",    # name prefix, view: ignored
        "  function multicall(bytes[] memory data) external;",             # declaration: ignored
        "  function multicall(bytes[] calldata data) external {",
        "    for (uint i; i < data.length; i++) address(this).delegatecall(data[i]);",  # self: safe
        "  }",
        "}"]),
        "src/interfaces/IVault.sol": "interface IVault { function execute(address t, bytes calldata d) external; }",
        "lib/Address.sol": "function functionCall(address t, bytes memory d) { t.call(d); }"}
    hits = zw.scan_sources(src)
    leads = [h["line"] for h in hits if not h["likely_safe"]]
    assert leads == [4]
    assert {h["line"] for h in hits} == {4, 7, 11, 12}
    assert all(h["file"] == "src/V.sol" for h in hits)


def test_baseline_then_events(tmp_path):
    chain = FakeChain()
    w = make(tmp_path, chain, {U2: EVIL_SRC, IMPL_NEW: {"src/X.sol": "contract X {}"}})
    assert w.run_once() == []  # baseline pass: no events
    assert not (tmp_path / "e.jsonl").exists()

    w = make(tmp_path, chain, {U2: EVIL_SRC, IMPL_NEW: {"src/X.sol": "contract X {}"}})
    assert w.run_once() == []  # nothing changed

    # host upgrade, new hooked wrapper over a token with an execute(target,data) path, PauserSet code change
    acl = zw.HOST["ACL"].lower()
    chain.impls[acl] = IMPL_NEW
    chain.impls[W2] = IMPL_STD
    chain.pairs.append((U2, W2, True))
    chain.pauser = "h2"
    w = make(tmp_path, chain, {U2: EVIL_SRC, IMPL_NEW: {"src/X.sol": "contract X {}"}})
    ev = w.run_once()
    kinds = [e["kind"] for e in ev]
    assert kinds.count("upgrade") == 1 and "code_change" in kinds and "wrapper_new" in kinds
    up = next(e for e in ev if e["kind"] == "upgrade")
    assert up["detail"]["new"] == IMPL_NEW and up["detail"]["verified"]
    assert (tmp_path / "src" / IMPL_NEW / "src" / "X.sol").exists()
    lead = next(e for e in ev if e["kind"] == "underlying_call_lead")
    assert lead["detail"]["hooked_wrapper"] and lead["detail"]["leads"]
    assert len((tmp_path / "e.jsonl").read_text().splitlines()) == len(ev)


def test_hookless_unverified_revoked_and_underlying_upgrade(tmp_path):
    chain = FakeChain()
    hookless = next(iter(zw.HOOKLESS_IMPLS))
    make(tmp_path, chain, {}).run_once()

    # new wrapper on the hookless impl: same evil token is only "checked", not a lead
    chain.impls[W2] = hookless
    chain.pairs.append((U2, W2, True))
    ev = make(tmp_path, chain, {U2: EVIL_SRC}).run_once()
    assert "underlying_checked" in [e["kind"] for e in ev] and "underlying_call_lead" not in [e["kind"] for e in ev]

    # underlying U1 becomes a proxy to unverified code -> rescanned, flagged unverified
    chain.impls[U1] = UIMPL
    ev = make(tmp_path, chain, {}).run_once()
    assert [e["kind"] for e in ev] == ["underlying_unverified"]
    assert "underlying upgraded" in ev[0]["detail"]["reason"]

    # revoke W1, remove W2 from the list
    chain.pairs = [(U1, W1, False)]
    ev = make(tmp_path, chain, {}).run_once()
    assert sorted(e["kind"] for e in ev) == ["wrapper_gone", "wrapper_validity"]

    rep = make(tmp_path, chain, {}).report()
    assert "wrapper_gone" in rep and "ACL" in rep
    assert json.loads(make(tmp_path, chain, {}).get("pairs"))[W1]["valid"] is False
