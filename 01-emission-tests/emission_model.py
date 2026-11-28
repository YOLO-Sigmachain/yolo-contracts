"""
emission_model.py — Reference emission model for SigmaChain

This is the source of truth. The ErgoScript contract and all tests
are validated against this model. If this model and the contract
disagree, investigate both — but this model defines intent.

All values in nanocoins (1 coin = 1_000_000_000 nanocoins).
"""

# ============================================================
# PARAMETERS — change these, everything else recalculates
# ============================================================

NANOCOIN = 1_000_000_000

BLOCK_TIME_SECONDS = 30
BLOCKS_PER_YEAR = 365 * 24 * 3600 // BLOCK_TIME_SECONDS  # 1,051,200 (365-day year)

INITIAL_REWARD = 37_500_000_000          # 37.5 coins/block in nanocoins (year 1)
BLOCKS_PER_HALVING = BLOCKS_PER_YEAR    # halves every year
NUM_EXPLICIT_HALVINGS = 3                # halvings 0..2 produce 37.5, 18.75 and
                                         # 9.375 YOLO; halvings >= 3 floor at
                                         # MIN_REWARD (emission.es v1.5,
                                         # 2026-11-27). Before v1.5: six arms
                                         # from 75 YOLO and a 1.5 YOLO tail.
MIN_REWARD = 4_687_500_000               # 4.6875 coins: tail reward, equal to
                                         # INITIAL_REWARD / 8 (the next halving,
                                         # held until the box is empty)
CHAIN_YEARS = 25                         # display / loop bound: the box runs
                                         # out in chain year 25 (about 24.98
                                         # years). Not a contract constant.

# Total supply, locked 2026-11-09 and unchanged by v1.5. It is a parameter,
# not a sum over a whole number of years any more. The pins at the bottom of
# the core functions check that, paid from height 0 (schedule view), it runs
# out exactly on a block boundary: 3 arm years plus SCHEDULE_TAIL_BLOCKS tail
# blocks, ending at SCHEDULE_END_HEIGHT.
TOTAL_SUPPLY_LITERAL = 177_291_450_000_000_000  # 177,291,450 YOLO
SCHEDULE_TAIL_BLOCKS = 23_105_376                # 108,306,450 YOLO / 4.6875
SCHEDULE_END_HEIGHT = 26_258_976                 # 3 x 1,051,200 + 23,105,376

# Genesis fund boxes (decided 2026-11-12): the treasury fund box
# and the LP fund box are each created at genesis holding 100 YOLO, and
# that 200 YOLO comes out of the emission box. Total supply is unchanged.
GENESIS_TREASURY_FUND_BOX = 100 * NANOCOIN
GENESIS_LP_FUND_BOX = 100 * NANOCOIN

# Genesis emission box: total supply minus the two fund boxes.
GENESIS_EMISSION_BOX_LITERAL = 177_291_250_000_000_000  # 177,291,250 YOLO

# Split percentages (must sum to 100)
MINER_PCT = 93
TREASURY_PCT = 4
# LP gets remainder: 100 - 93 - 4 = 3

# ============================================================
# CORE FUNCTIONS
# ============================================================

def block_reward(height: int) -> int:
    """Block reward in nanocoins at a given height.

    Matches emission.es v1.5: halvings 0..NUM_EXPLICIT_HALVINGS-1 (=0..2)
    shift right by 2^halvings (37.5, 18.75, 9.375 YOLO); halvings >=
    NUM_EXPLICIT_HALVINGS pay MIN_REWARD (4.6875 YOLO).
    """
    halvings = height // BLOCKS_PER_HALVING
    if halvings >= NUM_EXPLICIT_HALVINGS:
        return MIN_REWARD
    reward = INITIAL_REWARD >> halvings  # integer right-shift = divide by 2^n
    return max(reward, MIN_REWARD)


def split_reward(reward: int) -> tuple[int, int, int]:
    """
    Split block reward into (miner, treasury, lp) in nanocoins.
    LP gets remainder to avoid rounding loss.
    """
    miner = reward * MINER_PCT // 100
    treasury = reward * TREASURY_PCT // 100
    lp = reward - miner - treasury
    return miner, treasury, lp


def paid_between(lo: int, hi: int) -> int:
    """Sum of block_reward(h) for every height h in [lo, hi), by epoch.

    No end height: the tail reward continues past any bound, as in the
    contract (which has no end height; the box value ends it)."""
    if hi <= lo:
        return 0
    total = 0
    e = lo // BLOCKS_PER_HALVING
    while e * BLOCKS_PER_HALVING < hi:
        a = max(lo, e * BLOCKS_PER_HALVING)
        b = min(hi, (e + 1) * BLOCKS_PER_HALVING)
        total += block_reward(a) * (b - a)
        e += 1
    return total


def total_supply() -> int:
    """
    Total supply: the locked parameter (177,291,450 YOLO). Routed through
    `block_reward`, the schedule paid from height 0 sums to exactly this
    at SCHEDULE_END_HEIGHT (pinned below).
    """
    return TOTAL_SUPPLY_LITERAL


def genesis_box_value() -> int:
    """
    How many nanocoins the genesis emission box holds: total supply minus
    the 100 YOLO treasury fund box and the 100 YOLO LP fund box
    (2026-11-12). 177,291,250 YOLO.
    """
    return total_supply() - GENESIS_TREASURY_FUND_BOX - GENESIS_LP_FUND_BOX


def emission_box_value_at(height: int, start: int = None) -> int:
    """
    Expected emission box value at a given height, model view: every height
    in [0, height) is paid. Starts at `start` (default genesis_box_value()),
    decreases by block_reward each block. Pass start=total_supply() for the
    schedule view (the full total supply, which runs out exactly at
    SCHEDULE_END_HEIGHT). The real chain never mines height 0; see
    real_box_value_at(). Negative once more than `start` has been paid.
    """
    value = genesis_box_value() if start is None else start
    return value - paid_between(0, height)


def final_emission_height(start: int = None) -> int:
    """
    Model view (height 0 paid): the first height at which the box holds less
    than one block reward, i.e. the number of whole rewards `start` pays.
    Starts at `start` (default genesis_box_value()). With
    start=total_supply() this is SCHEDULE_END_HEIGHT (26,258,976), where the
    box holds exactly 0.
    """
    remaining = genesis_box_value() if start is None else start
    height = 0
    for h in range(NUM_EXPLICIT_HALVINGS):
        reward = block_reward(h * BLOCKS_PER_HALVING)
        epoch_total = reward * BLOCKS_PER_HALVING
        if remaining < epoch_total:
            # exhaustion happens in this epoch
            return height + remaining // reward
        remaining -= epoch_total
        height += BLOCKS_PER_HALVING
    # tail: MIN_REWARD per block until the box holds less than one reward
    return height + remaining // MIN_REWARD


def real_box_value_at(height: int) -> int:
    """
    Real-chain emission box value immediately before the spend at `height`
    (height >= 1). Height 0 is never mined, so heights 1 .. height-1 are
    paid. Negative once the box is spent out (after the terminal spend).
    """
    return genesis_box_value() - paid_between(1, height)


def real_terminal_height() -> int:
    """
    First height at which the real-chain box holds at most one block reward,
    i.e. the height of the terminal-path spend (emission.es `insufficient`).
    26,258,941 for the v1.5 schedule (box 1.5625 YOLO, reward 4.6875).
    """
    lo, hi = 1, (CHAIN_YEARS + 1) * BLOCKS_PER_HALVING
    while lo < hi:
        mid = (lo + hi) // 2
        if real_box_value_at(mid) <= block_reward(mid):
            hi = mid
        else:
            lo = mid + 1
    return lo


# Derive-then-pin. The schedule, paid from height 0, must exhaust the locked
# total supply exactly at SCHEDULE_END_HEIGHT (3 arm years plus a whole
# number of tail blocks), and the emission box plus the two fund boxes must
# equal the total supply.
_ARM_YEARS = sum(block_reward(e * BLOCKS_PER_HALVING) * BLOCKS_PER_HALVING
                 for e in range(NUM_EXPLICIT_HALVINGS))
assert (TOTAL_SUPPLY_LITERAL - _ARM_YEARS) % MIN_REWARD == 0, (
    "total supply minus the arm years is not a whole number of tail rewards")
assert (TOTAL_SUPPLY_LITERAL - _ARM_YEARS) // MIN_REWARD == SCHEDULE_TAIL_BLOCKS
assert SCHEDULE_END_HEIGHT == NUM_EXPLICIT_HALVINGS * BLOCKS_PER_HALVING + SCHEDULE_TAIL_BLOCKS
assert paid_between(0, SCHEDULE_END_HEIGHT) == TOTAL_SUPPLY_LITERAL, (
    f"schedule total {paid_between(0, SCHEDULE_END_HEIGHT)} != locked literal "
    f"{TOTAL_SUPPLY_LITERAL}"
)
assert final_emission_height(TOTAL_SUPPLY_LITERAL) == SCHEDULE_END_HEIGHT
assert genesis_box_value() == GENESIS_EMISSION_BOX_LITERAL, (
    f"derived genesis {genesis_box_value()} != locked literal "
    f"{GENESIS_EMISSION_BOX_LITERAL}"
)
assert (GENESIS_EMISSION_BOX_LITERAL + GENESIS_TREASURY_FUND_BOX
        + GENESIS_LP_FUND_BOX == TOTAL_SUPPLY_LITERAL)


# ============================================================
# VALIDATION HELPERS
# ============================================================

def validate_split(height: int) -> bool:
    """Verify miner + treasury + lp == block_reward at height."""
    reward = block_reward(height)
    miner, treasury, lp = split_reward(reward)
    return miner + treasury + lp == reward


def validate_no_overflow(height: int) -> bool:
    """Verify no intermediate calculation exceeds i64 range."""
    reward = block_reward(height)
    max_i64 = (2**63) - 1
    # Worst case intermediate: reward * 93
    return (reward * MINER_PCT) < max_i64


# ============================================================
# REPORTING
# ============================================================

def print_schedule():
    """Print the full emission schedule."""
    print("=" * 72)
    print("EMISSION SCHEDULE")
    print("=" * 72)
    print(f"Block time:          {BLOCK_TIME_SECONDS}s")
    print(f"Blocks per year:     {BLOCKS_PER_YEAR:,}")
    print(f"Blocks per halving:  {BLOCKS_PER_HALVING:,}")
    print(f"Initial reward:      {INITIAL_REWARD / NANOCOIN} coins")
    print(f"Min reward:          {MIN_REWARD / NANOCOIN} coins")
    print(f"Explicit arms:       {NUM_EXPLICIT_HALVINGS} (then the tail reward)")
    print(f"Split:               {MINER_PCT}% miner / {TREASURY_PCT}% treasury / {100-MINER_PCT-TREASURY_PCT}% LP")
    print()

    print(f"{'Epoch':<6} {'Year':<6} {'Height Range':<28} {'Reward/Block':<16} {'Epoch Supply':<20} {'Cumulative':<20}")
    print("-" * 100)

    cumulative = 0
    for h in range(NUM_EXPLICIT_HALVINGS + 1):
        start = h * BLOCKS_PER_HALVING
        reward = block_reward(start)
        end = (h + 1) * BLOCKS_PER_HALVING - 1
        epoch_supply = reward * BLOCKS_PER_HALVING
        cumulative += epoch_supply
        coins = reward / NANOCOIN
        epoch_coins = epoch_supply / NANOCOIN
        cum_coins = cumulative / NANOCOIN

        print(f"{h:<6} {h+1:<6} {start:>12,} - {end:>12,}  {coins:>12.5f}    {epoch_coins:>16,.1f}  {cum_coins:>16,.1f}")

        if reward == MIN_REWARD:
            print(f"  ... (minimum reward reached, tail emission continues)")
            break

    print()
    print(f"Total supply:        {total_supply() / NANOCOIN:,.1f} coins")
    print(f"Genesis box value:   {genesis_box_value() / NANOCOIN:,.1f} coins "
          f"(+ {GENESIS_TREASURY_FUND_BOX / NANOCOIN:,.0f} treasury fund box, "
          f"+ {GENESIS_LP_FUND_BOX / NANOCOIN:,.0f} LP fund box)")
    print(f"Real-chain terminal height: {real_terminal_height():,} "
          f"(box {real_box_value_at(real_terminal_height()) / NANOCOIN} coins)")
    print(f"Final emission ~height: {final_emission_height():,}")
    print(f"Final emission ~year:   {final_emission_height() / BLOCKS_PER_YEAR:.1f}")
    print()

    # Validate splits at every halving boundary
    print("SPLIT VALIDATION")
    print("-" * 72)
    for h in range(CHAIN_YEARS + 1):
        height = h * BLOCKS_PER_HALVING
        reward = block_reward(height)
        miner, treasury, lp = split_reward(reward)
        ok = "OK" if miner + treasury + lp == reward else "FAIL"
        print(f"  Height {height:>12,}: reward={reward/NANOCOIN:>10.5f}  "
              f"miner={miner/NANOCOIN:>10.4f}  treasury={treasury/NANOCOIN:>10.4f}  "
              f"lp={lp/NANOCOIN:>10.4f}  sum_check={ok}")

    # Overflow check
    print()
    print("OVERFLOW VALIDATION")
    print("-" * 72)
    ok = validate_no_overflow(0)
    print(f"  Height 0 (max reward): {'OK' if ok else 'FAIL'}")
    print(f"  Max intermediate value: {INITIAL_REWARD * MINER_PCT:,} (i64 max: {(2**63)-1:,})")


def print_halving_boundaries():
    """Print detailed values at every halving boundary ±1 block."""
    print()
    print("HALVING BOUNDARY DETAIL")
    print("=" * 72)
    for h in range(NUM_EXPLICIT_HALVINGS + 1):
        boundary = h * BLOCKS_PER_HALVING
        for offset in [-1, 0, 1]:
            height = boundary + offset
            if height < 0:
                continue
            reward = block_reward(height)
            miner, treasury, lp = split_reward(reward)
            box_val = emission_box_value_at(height)
            print(f"  H={height:>12,}  reward={reward/NANOCOIN:>10.5f}  "
                  f"miner={miner/NANOCOIN:>10.4f}  treasury={treasury/NANOCOIN:>10.4f}  "
                  f"lp={lp/NANOCOIN:>10.4f}  box={box_val/NANOCOIN:>16,.1f}")
        print()


if __name__ == "__main__":
    print_schedule()
    print_halving_boundaries()
