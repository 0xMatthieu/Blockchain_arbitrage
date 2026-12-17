import math

import pytest

from polywatch import sets
from polywatch.match import similarity, normalise
from polywatch.sets import asks, bids, complement, kalshi_exact, kalshi_fee, polymarket_fee, walk_set

ZERO = lambda p: 0.0


def test_ladders_sort_and_drop_empty():
    raw = [{"price": "0.40", "size": "10"}, {"price": "0.38", "size": "5"}, {"price": "0.39", "size": "0"}]
    assert asks(raw) == [(0.38, 5.0), (0.40, 10.0)]
    assert bids([["0.1", "3"], ["0.3", "2"]]) == [(0.3, 2.0), (0.1, 3.0)]
    assert complement([(0.6, 4.0)]) == [(pytest.approx(0.4), 4.0)]


def test_polymarket_fee_matches_docs():
    f = polymarket_fee(0.05, 1)
    assert f(0.5) == pytest.approx(0.0125)           # 0.05 * 0.5 * 0.5
    assert f(0.1) == pytest.approx(0.05 * 0.1 * 0.9)
    assert polymarket_fee(0, 1)(0.5) == 0.0


def test_kalshi_fee_rounds_up_to_cent():
    assert kalshi_fee(1, 0.50) == 0.02                # 0.0175 -> 0.02
    assert kalshi_fee(100, 0.50) == 1.75              # exact
    assert kalshi_fee(10, 0.30) == 0.15               # 0.147 -> 0.15
    assert kalshi_fee(0, 0.30) == 0.0
    assert kalshi_fee(100, 0.50, multiplier=0.5) == pytest.approx(0.88)  # 0.875 -> 0.88


def test_binary_buy_walk_hand_computed():
    # YES asks 0.40 x100, 0.45 x100 ; NO asks 0.50 x50, 0.56 x200, no fees.
    yes = [(0.40, 100), (0.45, 100)]
    no = [(0.50, 50), (0.56, 200)]
    fill = walk_set([yes, no], [ZERO, ZERO])
    # level 1: 50 sets at 0.90 (edge 0.10) ; level 2: 50 sets at 0.96 (edge 0.04) ;
    # level 3: YES 0.45 + NO 0.56 = 1.01 -> stop.
    assert fill.sets == pytest.approx(100)
    assert fill.cost == pytest.approx(50 * 0.90 + 50 * 0.96)
    assert fill.profit == pytest.approx(50 * 0.10 + 50 * 0.04)
    assert fill.first_sum == pytest.approx(0.90)
    assert fill.first_edge == pytest.approx(0.10)


def test_fees_shrink_and_kill_the_edge():
    yes, no = [(0.48, 10)], [(0.50, 10)]
    f = polymarket_fee(0.05, 1)
    fill = walk_set([yes, no], [f, f])
    edge = 1 - (0.98 + f(0.48) + f(0.50))           # 0.02 - 0.012488 - 0.0125 < 0
    assert edge < 0
    assert fill.sets == 0 and fill.profit == 0
    fill1 = walk_set([yes, no], [polymarket_fee(0.01), polymarket_fee(0.01)])
    assert fill1.profit == pytest.approx(10 * (1 - 0.98 - 0.01 * 0.48 * 0.52 - 0.01 * 0.25))


def test_no_gap_when_sum_at_least_one():
    assert walk_set([[(0.5, 100)], [(0.5, 100)]], [ZERO, ZERO]).profit == 0      # sum exactly 1
    assert walk_set([[(0.6, 100)], [(0.45, 100)]], [ZERO, ZERO]).sets == 0       # sum 1.05
    three = [[(0.30, 10)], [(0.30, 10)], [(0.41, 10)]]
    assert walk_set(three, [ZERO] * 3).sets == 0
    assert walk_set([[(0.5, 100)], [(0.5, 100)]], [ZERO, ZERO], side="sell").sets == 0
    assert walk_set([[(0.5, 1)], []], [ZERO, ZERO]).sets == 0                   # one leg has no book


def test_multi_outcome_buy_and_max_sets():
    legs = [[(0.20, 30), (0.25, 100)], [(0.30, 100)], [(0.40, 10), (0.42, 100)]]
    fill = walk_set(legs, [ZERO] * 3)
    # 10 sets @0.90, 20 sets @0.92, then 0.25+0.30+0.42 = 0.97 -> 70 more sets until leg 2 (100) runs out
    assert fill.sets == pytest.approx(100)
    assert fill.profit == pytest.approx(10 * 0.10 + 20 * 0.08 + 70 * 0.03)
    capped = walk_set(legs, [ZERO] * 3, max_sets=15)
    assert capped.sets == pytest.approx(15)
    assert capped.profit == pytest.approx(10 * 0.10 + 5 * 0.08)


def test_sell_side_walk():
    # YES bids 0.55 x20, 0.50 x50 ; NO bids 0.48 x40 -> sell 20 @1.03, 20 @0.98 (stop)
    fill = walk_set([[(0.55, 20), (0.50, 50)], [(0.48, 40)]], [ZERO, ZERO], side="sell")
    assert fill.sets == pytest.approx(20)
    assert fill.profit == pytest.approx(20 * 0.03)
    assert fill.cost == pytest.approx(20)            # $1 of collateral minted per set


def test_kalshi_rounding_reduces_profit():
    poly, kal = [(0.40, 10)], [(0.50, 10)]
    fill = walk_set([poly, kal], [ZERO, sets.kalshi_fee_per_share()])
    assert fill.profit == pytest.approx(10 * (0.10 - 0.0175))
    assert kalshi_exact(fill, kal) == pytest.approx(10 * 0.10 - 0.18)     # 0.175 rounds to 0.18


def test_matcher_similarity():
    a = normalise("Will the Fed cut rates in March 2027?")
    b = normalise("Fed cuts rates in March 2027?")
    assert similarity(a, b) > similarity(a, normalise("Will Bitcoin reach $200k in March 2027?"))
    assert math.isclose(similarity(a, a), 1.0)
