from eth_abi import encode

from radar.scan import _symbol_stable


def _sym(s: str) -> str:
    return "0x" + encode(["string"], [s]).hex()


def test_solidly_symbol_says_stable_curve():
    assert _symbol_stable(_sym("sAMMV2-msUSD/USDC")) == 1
    assert _symbol_stable(_sym("sAMM-USDC/USDbC")) == 1
    assert _symbol_stable(_sym("vAMMV2-WETH/KTA")) == 0
    assert _symbol_stable(None) == 0
    assert _symbol_stable("0x") == 0
