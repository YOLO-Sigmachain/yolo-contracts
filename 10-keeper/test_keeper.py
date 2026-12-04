#!/usr/bin/env python3
"""Offline tests for keeper.py. Standard library only; no network: every node call goes to MockNode.

Run from this directory:
  python3 -I test_keeper.py -v

With KEEPER_FIXTURE_DIR set, every distinct merge the tests build is also written there as one
JSON file ({"name", "fund", "build_height", "inputs", "outputs"}), for a cross-check against the
compiled contracts. Without it nothing is written.
"""
import argparse, builtins, contextlib, copy, hashlib, importlib.util, io, json, os, re, sys, tempfile, unittest
import urllib.error

sys.dont_write_bytecode = True     # leave no __pycache__ beside keeper.py or fundsign.py
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_spec = importlib.util.spec_from_file_location("keeper", os.path.join(HERE, "keeper.py"))
kp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kp)


def read_tree(rel):
    with open(os.path.join(ROOT, rel)) as f:
        return f.read().strip()


# The compiled accumulation contracts (NFT placeholders substituted by the contract test suites).
TACC = read_tree("02-treasury-tests/trees/treasury_accumulation.hex")
LACC = read_tree("03-lp-fund-tests/trees/lp_accumulation.hex")
TREES = {"treasury": TACC, "lp": LACC}
KEEPER = "0008cd0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"   # k = 1, as in the Rust harness
KEEPER2 = "0008cd03" + "cc" * 32
P2S = "100104c801d17300"
N = kp.NANO
MIN_FEE = kp.NODE_MIN_FEE
PER = kp.MERGE_FEE_PER_BOX
ELIG = kp.FEE_ELIGIBLE_MIN
CD = kp.COOLDOWN
TIP = 60_000
OLD = 1_000


def bid(name):
    return hashlib.sha256(name.encode()).hexdigest()


def enc_bytes(b):
    return "0e" + kp.vlq(len(b)).hex() + b.hex()


def bx(name, value, tree, ch=OLD, assets=None, regs=None):
    return {"boxId": bid(name), "value": value, "ergoTree": tree, "creationHeight": ch,
            "assets": assets or [], "additionalRegisters": regs or {},
            "transactionId": bid("tx" + name), "index": 0}


def shares(fund, values, ch0=OLD, prefix="S"):
    return [bx(f"{prefix}{fund}{i}", v, TREES[fund], ch0 + i) for i, v in enumerate(values)]


# ---------------------------------------------------------------- fixtures for the quarterback's harness

FIX_DIR = os.environ.get("KEEPER_FIXTURE_DIR")
_written = set()
FIX_FIELDS_IN = ("boxId", "value", "ergoTree", "creationHeight", "assets", "additionalRegisters")
FIX_FIELDS_OUT = ("value", "ergoTree", "creationHeight", "assets", "additionalRegisters")


def write_fixture(name, fund, height, tx, inputs):
    if not FIX_DIR:
        return
    by_id = {b["boxId"]: b for b in inputs}
    doc = {"name": name, "fund": fund, "build_height": height,
           "inputs": [{k: by_id[i["boxId"]][k] for k in FIX_FIELDS_IN} for i in tx["inputs"]],
           "outputs": [{k: o[k] for k in FIX_FIELDS_OUT} for o in tx["outputs"]]}
    body = {k: doc[k] for k in ("fund", "build_height", "inputs", "outputs")}
    h = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    if h in _written:
        return
    _written.add(h)
    os.makedirs(FIX_DIR, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    with open(os.path.join(FIX_DIR, f"{safe}-{h[:8]}.json"), "w") as f:
        json.dump(doc, f, indent=1)


def fund_of(tree):
    return next(f for f, t in TREES.items() if t == tree)


def check_merge(tc, tx, inputs, tree, height, name=None, write=True):
    """What every built merge must be: the verified layout, balanced to the nano."""
    by_id = {b["boxId"]: b for b in inputs}
    ins = [by_id[i["boxId"]] for i in tx["inputs"]]
    tc.assertEqual(tx["dataInputs"], [])
    acc = [b for b in ins if b["ergoTree"] == tree]
    other = [b for b in ins if b["ergoTree"] != tree]
    tc.assertEqual(ins[:len(acc)], acc, "accumulation boxes first")
    tc.assertLessEqual(len(other), 1)
    outs = tx["outputs"]
    tc.assertEqual(len(outs), 3 if other else 2)
    tc.assertEqual(sum(b["value"] for b in ins), sum(o["value"] for o in outs), "inputs = outputs, to the nano")
    tc.assertEqual(outs[0]["ergoTree"], tree, "O0 at the same accumulation script")
    fee_outs = [o for o in outs if o["ergoTree"] == kp.MINER_FEE_TREE]
    tc.assertEqual(len(fee_outs), 1, "one fee output")
    tc.assertIs(fee_outs[0], outs[-1])
    for o in outs:
        tc.assertEqual(o["assets"], [], "no tokens on any output")
        tc.assertEqual(o["additionalRegisters"], {}, "no registers on any output")
        tc.assertEqual(o["creationHeight"], height, "every output dated with the build height")
    for b in ins:
        tc.assertEqual(b["assets"], [], "no tokens on any input")
    if other:
        tc.assertEqual(outs[1]["ergoTree"], other[0]["ergoTree"], "change to the keeper box's own script")
    n_el = sum(1 for b in acc if b["value"] >= ELIG)
    ceiling = (n_el - 1) * PER if n_el > 1 else 0
    short = sum(b["value"] for b in acc) - outs[0]["value"]
    tc.assertGreaterEqual(short, 0)
    tc.assertLessEqual(short, ceiling, "the fund gives no more than the contract's ceiling")
    tc.assertGreaterEqual(fee_outs[0]["value"], short, "the fee output covers what O0 is short")
    tc.assertGreaterEqual(fee_outs[0]["value"], MIN_FEE)
    for b in acc:
        tc.assertGreater(height + 1, b["creationHeight"] + CD, "old enough at height + 1")
    tc.assertLessEqual(kp.tx_size(tx, [0] * len(acc) + [56] * len(other)), kp.SIZE_LIMIT)
    if write:
        write_fixture(name or tc.id().rsplit(".", 1)[-1] + f"-{fund_of(tree)}-{'B' if other else 'A'}{len(acc)}",
                      fund_of(tree), height, tx, ins)


# ---------------------------------------------------------------- mock node

class MockNode(kp.Node):
    """Answers the node API paths keeper.py uses, from in-memory boxes and pool transactions.
    Like the real node, /utxo/withPool/byIds returns a box a pool transaction spends."""

    def __init__(self, boxes, tip=TIP, pool=(), wallet=(), coinbase=None, genesis_regs=None, tips=None,
                 on_sign=None, check_fails=None):
        self.url, self.key = "http://127.0.0.1:9", ""
        self.boxes = {b["boxId"]: copy.deepcopy(b) for b in list(boxes) + list(wallet)}
        self.index = [copy.deepcopy(b) for b in boxes]            # the extra index, ascending
        self.pool = [copy.deepcopy(t) for t in pool]
        self.wallet = [b["boxId"] for b in wallet]
        self.tip, self.tips = tip, list(tips or [])
        self.coinbase = coinbase if coinbase is not None else [TACC, LACC, KEEPER]
        regs = {"R4": enc_bytes(kp.b2b(bytes.fromhex(TACC))), "R5": enc_bytes(kp.b2b(bytes.fromhex(LACC)))}
        regs.update(genesis_regs or {})
        self.genesis = [bx("emission", 1, "0008cd" + "02" * 33, 0, [{"tokenId": "ee" * 32, "amount": 1}], regs),
                        bx("gT", 100 * N, "00", 0, [{"tokenId": "aa" * 32, "amount": 1}]),
                        bx("gL", 100 * N, "00", 0, [{"tokenId": "bb" * 32, "amount": 1}])]
        self.on_sign, self.check_fails = on_sign, check_fails
        self.calls, self.posts = [], []

    def height(self):
        return super().height()

    def call(self, path, data=None):
        self.calls.append(path)
        if data is not None:
            self.posts.append((path, copy.deepcopy(data)))
        base = path.split("?")[0]
        tail = base.rsplit("/", 1)[-1]
        q = dict(re.findall(r"(\w+)=([^&]+)", path.split("?", 1)[1])) if "?" in path else {}
        if path == "/info":
            if self.tips:
                self.tip = self.tips.pop(0)
            return {"fullHeight": self.tip}
        if path == "/utxo/genesis":
            return copy.deepcopy(self.genesis)
        if base.startswith("/blocks/at/"):
            return [bid("block")]
        if base == f"/blocks/{bid('block')}/transactions":
            return {"transactions": [{"outputs": [{"ergoTree": t} for t in self.coinbase]}]}
        if base == "/blockchain/box/unspent/byErgoTree":
            assert q.get("sortDirection") == "asc"
            off, lim = int(q["offset"]), int(q["limit"])
            items = [copy.deepcopy(b) for b in self.index if b["ergoTree"] == data and b["boxId"] in self.boxes]
            return items[off:off + lim]          # a plain list, as the node answers
        if base == "/utxo/withPool/byIds":
            created = {o.get("boxId"): o for t in self.pool for o in t["outputs"] if o.get("boxId")}
            return [copy.deepcopy(self.boxes.get(i) or created[i]) for i in data if i in self.boxes or i in created]
        if base == "/transactions/unconfirmed/byErgoTree":
            off, lim = int(q.get("offset", 0)), int(q.get("limit", 50))
            hits = []
            for t in self.pool:
                ins = [dict(i, **self.boxes[i["boxId"]]) if i["boxId"] in self.boxes else dict(i) for i in t["inputs"]]
                if any(i.get("ergoTree") == data for i in ins) or any(o["ergoTree"] == data for o in t["outputs"]):
                    hits.append(dict(t, inputs=ins))
            return copy.deepcopy(hits[off:off + lim])
        if base.startswith("/utxo/byId/"):
            if tail in self.boxes:
                return copy.deepcopy(self.boxes[tail])
            raise kp.Fail("mock: box not found")
        if base.startswith("/utxo/byIdBinary/"):
            if tail in self.boxes:
                return {"bytes": "ff" + tail}
            raise kp.Fail("mock: box not found")
        if base.startswith("/utils/ergoTreeToAddress/"):
            return {"address": "ADDR" + tail[:12]}
        if base == "/wallet/boxes/unspent":
            off, lim = int(q["offset"]), int(q["limit"])
            return [{"box": copy.deepcopy(self.boxes[i])} for i in self.wallet if i in self.boxes][off:off + lim]
        if base == "/wallet/transaction/sign":
            tx = data["tx"]
            signed = {"id": bid("signed"),
                      "inputs": [{"boxId": i["boxId"], "spendingProof": {
                          "proofBytes": "aa" * 56 if self.boxes[i["boxId"]]["ergoTree"].startswith("0008cd") else "",
                          "extension": {}}} for i in tx["inputs"]],
                      "dataInputs": [],
                      "outputs": [dict(o, boxId=bid(f"out{k}"), transactionId=bid("signed"), index=k)
                                  for k, o in enumerate(tx["outputs"])]}
            if self.on_sign:
                self.on_sign(signed)
            return signed
        if base == "/transactions/check":
            if self.check_fails:
                raise kp.Fail("node refused /transactions/check: HTTP 400: " + self.check_fails)
            return bid("tx")
        if base == "/transactions":
            return bid("tx")
        raise kp.Fail("mock: no route " + path)

    def sent(self):
        return [d for p, d in self.posts if p == "/transactions"]


def args(*argv):
    return kp.check_args(kp.parser().parse_args(list(argv)))


def run(node, *argv, stdin_tty=False, answers=()):
    """Run the tool's main path against the mock; returns (stdout, exception or None)."""
    a = args(*argv)
    out = io.StringIO()
    answers = list(answers)
    saved_input, saved_stdin = builtins.input, sys.stdin

    class Stdin(io.StringIO):
        def isatty(self):
            return stdin_tty

    builtins.input = lambda prompt="": answers.pop(0)
    sys.stdin = Stdin()
    try:
        with contextlib.redirect_stdout(out):
            kp.run(node, a)
        return out.getvalue(), None
    except kp.Fail as e:
        return out.getvalue(), e
    finally:
        builtins.input, sys.stdin = saved_input, saved_stdin


def pool_tx(name, spends, outputs):
    return {"id": bid(name), "inputs": [{"boxId": b["boxId"], "spendingProof": {"proofBytes": "", "extension": {}}}
                                        for b in spends],
            "dataInputs": [], "outputs": [dict(o, boxId=bid(name + str(k))) for k, o in enumerate(outputs)]}


# ---------------------------------------------------------------- helpers

class Helpers(unittest.TestCase):
    def test_coins_and_amounts(self):
        self.assertEqual(kp.coins(0), "0 YOLO")
        self.assertEqual(kp.coins(1_000_000), "0.001 YOLO")
        self.assertEqual(kp.coins(1234 * N + 5), "1,234.000000005 YOLO")
        self.assertEqual(kp.to_nano("0.001"), 1_000_000)
        for bad in ["-1", "0", "0.0000000001", "nan", "inf", "abc", ""]:
            with self.assertRaises(kp.Fail, msg=bad):
                kp.to_nano(bad)

    def test_ids_and_p2pk(self):
        for bad in ["AB" * 32, "ab" * 31, "../../wallet/lock", None]:
            with self.assertRaises(kp.Fail):
                kp.check_id(bad)
        self.assertTrue(kp.is_p2pk(KEEPER))
        self.assertFalse(kp.is_p2pk(P2S))
        self.assertFalse(kp.is_p2pk(TACC))

    def test_contract_constants_match_the_source(self):
        for rel in ("02-treasury-tests/treasury_accumulation.es", "03-lp-fund-tests/lp_accumulation.es"):
            with open(os.path.join(ROOT, rel)) as f:
                src = f.read()
            self.assertIn(f"val cooldownBlocks: Int = {kp.COOLDOWN}", src)
            self.assertIn(f"val mergeFeePerBox: Long = {kp.MERGE_FEE_PER_BOX}L", src)
            self.assertIn(f"val feeEligibleMin: Long = {kp.FEE_ELIGIBLE_MIN}L", src)
            self.assertIn(f'fromBase16("{kp.MINER_FEE_TREE}")', src)
            self.assertIn("out0.creationInfo._1 >= HEIGHT - 10", src)

    def test_cost_table_is_empty_and_labelled(self):
        self.assertEqual(kp.COST_TABLE, {})
        self.assertIn("not measured yet", kp.cost_line(50))
        saved = dict(kp.COST_TABLE)
        try:
            kp.COST_TABLE.update({10: 100_000, 50: 600_000})
            self.assertIn("ESTIMATE", kp.cost_line(50))
            self.assertIn("ESTIMATE at most about 600,000", kp.cost_line(20))
            self.assertIn("not measured for 60 boxes", kp.cost_line(60))
        finally:
            kp.COST_TABLE.clear()
            kp.COST_TABLE.update(saved)

    def test_size_bound_covers_the_computed_size(self):
        for fund in TREES:
            for n in (1, 2, 3, 50, 500):
                acc = shares(fund, [3 * N] * n)
                tx, _ = kp.build_merge(acc, TREES[fund], TIP, MIN_FEE, bx("K", 5 * N, KEEPER, TIP - 5))
                self.assertLessEqual(kp.tx_size(tx, [0] * n + [56]), kp.size_bound(n, TREES[fund], True))
                if n >= 3:
                    tx, _ = kp.build_merge(acc, TREES[fund], TIP, MIN_FEE)
                    self.assertLessEqual(kp.tx_size(tx, [0] * n), kp.size_bound(n, TREES[fund], False))

    def test_tx_size_by_hand(self):
        # one input with no proof, one output: 1 + (32+1+0+1) + 1 + 1 + 1 + (1 + 8 + 1 + 1 + 1)
        tx = {"inputs": [{"boxId": "00" * 32}], "dataInputs": [],
              "outputs": [{"value": 1, "ergoTree": "00" * 8, "creationHeight": 1, "assets": [], "additionalRegisters": {}}]}
        self.assertEqual(kp.tx_size(tx, [0]), 1 + 34 + 1 + 1 + 1 + 12)
        self.assertEqual(kp.tx_size(tx, [56]), 1 + 90 + 1 + 1 + 1 + 12)


# ---------------------------------------------------------------- the fund's script

class TreeDerivation(unittest.TestCase):
    def test_each_fund_finds_its_own_tree(self):
        node = MockNode([])
        self.assertEqual(kp.accumulation_tree(node, "treasury"), TACC)
        self.assertEqual(kp.accumulation_tree(node, "lp"), LACC)

    def test_a_tree_not_matching_the_genesis_hash_is_refused(self):
        node = MockNode([], coinbase=[KEEPER, TACC[:-2] + "00"])
        with self.assertRaisesRegex(kp.Fail, "no treasury accumulation output"):
            kp.accumulation_tree(node, "treasury")
        # the genesis names another script: the real one is not taken
        node = MockNode([], genesis_regs={"R5": enc_bytes(kp.b2b(b"some other script"))})
        with self.assertRaisesRegex(kp.Fail, "no lp accumulation output"):
            kp.accumulation_tree(node, "lp")
        self.assertEqual(kp.accumulation_tree(node, "treasury"), TACC)

    def test_genesis_sanity(self):
        node = MockNode([], genesis_regs={"R5": enc_bytes(kp.b2b(bytes.fromhex(TACC)))})
        with self.assertRaisesRegex(kp.Fail, "same accumulation script"):
            kp.accumulation_tree(node, "lp")
        node = MockNode([])
        node.genesis = node.genesis[:2]
        with self.assertRaisesRegex(kp.Fail, "YOLO genesis"):
            kp.accumulation_tree(node, "treasury")


# ---------------------------------------------------------------- selection

def sel_of(boxes, tip=TIP, pool_spent=(), reserve=0, max_boxes=50, keeper=False, tree=TACC):
    present = {b["boxId"]: b for b in boxes}
    return kp.select(boxes, present, set(pool_spent), tree, tip, reserve, 10_000_000, max_boxes, keeper)


class Selection(unittest.TestCase):
    def test_eligible_first_oldest_first_dust_into_room(self):
        boxes = [bx("a", 3 * N, TACC, 900), bx("b", ELIG - 1, TACC, 100), bx("c", 3 * N, TACC, 500),
                 bx("d", 3 * N, TACC, 500), bx("e", ELIG, TACC, 700), bx("f", 1, TACC, 50)]
        s = sel_of(boxes)
        self.assertEqual([b["boxId"] for b in s["chosen"]],
                         [bid(x) for x in ("c", "d", "e", "a", "f", "b")])   # ties keep index order
        self.assertEqual((s["eligible"], s["dust"]), (4, 2))
        s = sel_of(boxes, max_boxes=5)
        self.assertEqual([b["boxId"] for b in s["chosen"]][-1], bid("f"))
        self.assertEqual(s["left"]["dust with no room left"], [bid("b")])
        s = sel_of(boxes, max_boxes=3)
        self.assertEqual([b["boxId"] for b in s["chosen"]], [bid(x) for x in ("c", "d", "e")])
        self.assertEqual(s["left"]["of at least 0.025 YOLO over the cap"], [bid("a")])
        self.assertEqual(len(s["left"]["dust with no room left"]), 2)

    def test_age_edge_at_tip_plus_one(self):
        ok = bx("ok", 3 * N, TACC, TIP - CD)            # 20,161 old at TIP + 1
        young = bx("young", 3 * N, TACC, TIP - CD + 1)  # 20,160 old at TIP + 1: not yet
        s = sel_of([ok, young])
        self.assertEqual([b["boxId"] for b in s["chosen"]], [ok["boxId"]])
        self.assertEqual(s["left"]["too young"], [young["boxId"]])
        s = sel_of([ok, young], tip=TIP + 1)
        self.assertEqual(len(s["chosen"]), 2)
        with self.assertRaisesRegex(kp.Fail, "too young"):
            kp.build_merge(shares("treasury", [3 * N] * 2) + [young], TACC, TIP, MIN_FEE)
        kp.build_merge(shares("treasury", [3 * N] * 2) + [ok], TACC, TIP, MIN_FEE)

    def test_tokens_registers_dust(self):
        tok = bx("tok", 3 * N, TACC, assets=[{"tokenId": "55" * 32, "amount": 9}])
        pad = bx("pad", 3 * N, TACC, regs={"R4": "0e0100"})
        dust = bx("dust", ELIG - 1, TACC)
        good = shares("treasury", [3 * N] * 3)
        s = sel_of([tok, pad, dust] + good)
        self.assertEqual(s["left"]["holding tokens (can never be merged)"], [tok["boxId"]])
        self.assertEqual(s["left"]["carrying registers"], [pad["boxId"]])
        self.assertEqual([b["boxId"] for b in s["chosen"]], [b["boxId"] for b in good] + [dust["boxId"]])
        self.assertEqual((s["eligible"], s["dust"]), (3, 1))

    def test_other_script_and_gone(self):
        lp = bx("lpbox", 3 * N, LACC)
        good = shares("treasury", [3 * N] * 3)
        present = {b["boxId"]: b for b in good[1:] + [lp]}
        s = kp.select([lp] + good, present, set(), TACC, TIP, 0, 10_000_000, 50, False)
        self.assertEqual(s["left"]["at another script"], [lp["boxId"]])
        self.assertEqual(s["left"]["no longer unspent"], [good[0]["boxId"]])
        self.assertEqual(len(s["chosen"]), 2)

    def test_byte_cap(self):
        n = 4000
        acc = shares("treasury", [3 * N] * n, ch0=1)
        s = sel_of(acc, max_boxes=10**6)
        k = len(s["chosen"])
        self.assertLess(k, n)
        self.assertLessEqual(kp.size_bound(k, TACC, False), kp.SIZE_LIMIT)
        self.assertGreater(kp.size_bound(k + 1, TACC, False), kp.SIZE_LIMIT)
        self.assertEqual(len(s["left"]["of at least 0.025 YOLO over the cap"]), n - k)
        tx, fig = kp.build_merge(s["chosen"], TACC, TIP, MIN_FEE)
        self.assertLessEqual(fig["size"], kp.SIZE_LIMIT)
        check_merge(self, tx, s["chosen"], TACC, TIP, write=False)
        with self.assertRaisesRegex(kp.Fail, "above the relay limit"):
            kp.build_merge(acc, TACC, TIP, MIN_FEE)
        sb = sel_of(acc, max_boxes=10**6, keeper=True)
        self.assertLess(len(sb["chosen"]), k)

    def test_reserve_skips_what_fundsign_forward_takes(self):
        # fundsign forward: ascending index order, no tokens, value >= its --min-box (0.01)
        tok = bx("tok", 3 * N, TACC, assets=[{"tokenId": "55" * 32, "amount": 1}])
        small = bx("small", 9_999_999, TACC)
        pad = bx("pad", 3 * N, TACC, regs={"R4": "0e0100"})
        rest = shares("treasury", [3 * N] * 8)
        boxes = [rest[0], tok, small, pad] + rest[1:]
        s = sel_of(boxes, reserve=3)
        reserved = s["left"]["reserved for the signers' next forward"]
        self.assertEqual(reserved, [rest[0]["boxId"], pad["boxId"], rest[1]["boxId"]])
        self.assertEqual([b["boxId"] for b in s["chosen"]], [b["boxId"] for b in rest[2:]] + [small["boxId"]])
        self.assertEqual(s["left"]["holding tokens (can never be merged)"], [tok["boxId"]])

    def test_reserve_matches_fundsign_itself(self):
        path = os.path.join(ROOT, "09-fund-signing", "fundsign.py")
        if not os.path.exists(path):
            self.skipTest("fundsign.py not found")
        spec = importlib.util.spec_from_file_location("fundsign_ro", path)
        fs = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fs)
        boxes = []
        for i in range(130):
            if i % 7 == 3:
                boxes.append(bx(f"r{i}", 3 * N, TACC, OLD + i, assets=[{"tokenId": "55" * 32, "amount": 1}]))
            elif i % 11 == 5:
                boxes.append(bx(f"r{i}", 5_000_000, TACC, OLD + i))
            elif i % 13 == 2:
                boxes.append(bx(f"r{i}", 3 * N, TACC, OLD + i, regs={"R4": "0e0100"}))
            else:
                boxes.append(bx(f"r{i}", 3 * N + i, TACC, OLD + i))
        node = MockNode(boxes)

        class Shim:          # fundsign's Chain needs only these
            pass
        chain = Shim()
        chain.node = node
        chain.accumulation_tree = lambda name: TACC
        theirs = fs.Chain.accumulation_boxes(chain, "treasury", 50, fs.to_nano("0.01"))
        s = sel_of(boxes, reserve=50)
        self.assertEqual(s["left"]["reserved for the signers' next forward"], [b["boxId"] for b in theirs])
        self.assertEqual(len(theirs), 50)


# ---------------------------------------------------------------- fee, ceiling and layouts (the pure builder)

class Builder(unittest.TestCase):
    def k(self, value=N, name="K"):
        return bx(name, value, KEEPER, TIP - 5)

    def test_ceiling(self):
        self.assertEqual([kp.fee_ceiling(n) for n in (0, 1, 2, 3, 50)], [0, 0, PER, 2 * PER, 49 * PER])

    def test_layout_a(self):
        for fund, tree in TREES.items():
            for n in (3, 4, 50):
                acc = shares(fund, [3 * N] * n)
                tx, f = kp.build_merge(acc, tree, TIP, MIN_FEE)
                check_merge(self, tx, acc, tree, TIP, name=f"layoutA-{fund}-{n}")
                self.assertEqual((f["taken"], f["fee"], f["ceiling"]), (MIN_FEE, MIN_FEE, (n - 1) * PER))
                self.assertEqual(tx["outputs"][0]["value"], n * 3 * N - MIN_FEE)
                self.assertEqual(f["last_height"], TIP + 10)
            # 1 and 2 boxes, and 3 with one dust: the merge cannot pay 0.001, so layout A is refused
            for vals in ([3 * N], [3 * N, 3 * N], [3 * N, 3 * N, ELIG - 1]):
                with self.assertRaisesRegex(kp.Fail, "--own-box"):
                    kp.build_merge(shares(fund, vals), tree, TIP, MIN_FEE)
            # 3 eligible plus dust: the dust is merged and the fee is still covered
            acc = shares(fund, [3 * N, 3 * N, 3 * N, ELIG - 1])
            tx, f = kp.build_merge(acc, tree, TIP, MIN_FEE)
            check_merge(self, tx, acc, tree, TIP, name=f"layoutA-{fund}-3plus1dust")
            self.assertEqual((f["eligible"], f["dust"], f["ceiling"]), (3, 1, 2 * PER))
            self.assertEqual(tx["outputs"][0]["value"], 9 * N + ELIG - 1 - MIN_FEE)
            # exactly 0.025 counts
            acc = shares(fund, [3 * N, 3 * N, ELIG])
            tx, f = kp.build_merge(acc, tree, TIP, MIN_FEE)
            self.assertEqual(f["ceiling"], MIN_FEE)
            # a higher fee: the merge pays it only when the ceiling covers it, else a keeper box adds the rest
            acc = shares(fund, [3 * N] * 5)
            tx, f = kp.build_merge(acc, tree, TIP, 2 * MIN_FEE)
            self.assertEqual((f["taken"], f["ceiling"]), (2 * MIN_FEE, 4 * PER))
            acc = shares(fund, [3 * N] * 4)
            with self.assertRaisesRegex(kp.Fail, "--own-box"):
                kp.build_merge(acc, tree, TIP, 2 * MIN_FEE)
            kb = bx("K2", N, KEEPER, TIP - 5)
            tx, f = kp.build_merge(acc, tree, TIP, 2 * MIN_FEE, kb)
            check_merge(self, tx, acc + [kb], tree, TIP, name=f"layoutB-{fund}-4-fee0.002")
            self.assertEqual((f["taken"], f["keeper_pays"], f["keeper_change"]), (3 * PER, PER, N - PER))

    def test_layout_b(self):
        for fund, tree in TREES.items():
            for vals, pays in (([3 * N], MIN_FEE), ([3 * N] * 2, MIN_FEE - PER), ([3 * N] * 3, 0),
                               ([3 * N] * 50, 0), ([3 * N, 3 * N, ELIG - 1], MIN_FEE - PER),
                               ([ELIG - 1], MIN_FEE)):
                acc = shares(fund, vals)
                kb = self.k()
                tx, f = kp.build_merge(acc, tree, TIP, MIN_FEE, kb)
                check_merge(self, tx, acc + [kb], tree, TIP,
                            name=f"layoutB-{fund}-{len(vals)}" + ("-dust" if min(vals) < ELIG else ""))
                self.assertEqual(f["keeper_pays"], pays)
                self.assertEqual(f["keeper_change"], N - pays)
                self.assertEqual(tx["outputs"][1]["value"], N - pays)
                self.assertEqual(f["taken"], MIN_FEE - pays)
                self.assertEqual(tx["inputs"][-1]["boxId"], kb["boxId"])
                self.assertEqual(tx["outputs"][0]["value"], sum(vals) - (MIN_FEE - pays))
            # three or more: the keeper box comes back whole
            tx, f = kp.build_merge(shares(fund, [3 * N] * 3), tree, TIP, MIN_FEE, self.k())
            self.assertEqual(f["keeper_change"], N)

    def test_refusals(self):
        acc = shares("treasury", [3 * N] * 3)
        tok = dict(acc[0], assets=[{"tokenId": "55" * 32, "amount": 1}])
        with self.assertRaisesRegex(kp.Fail, "holds tokens"):
            kp.build_merge([tok] + acc[1:], TACC, TIP, MIN_FEE)
        with self.assertRaisesRegex(kp.Fail, "holds tokens"):
            kp.build_merge(acc, TACC, TIP, MIN_FEE, dict(self.k(), assets=[{"tokenId": "55" * 32, "amount": 1}]))
        with self.assertRaisesRegex(kp.Fail, "registers"):
            kp.build_merge([dict(acc[0], additionalRegisters={"R4": "0e0100"})] + acc[1:], TACC, TIP, MIN_FEE)
        with self.assertRaisesRegex(kp.Fail, "plain public key"):
            kp.build_merge(acc, TACC, TIP, MIN_FEE, bx("P", N, P2S, TIP - 5))
        with self.assertRaisesRegex(kp.Fail, "must hold at least"):    # two boxes: pays 0.0005, change 0.0005
            kp.build_merge(acc[:2], TACC, TIP, MIN_FEE, self.k(MIN_FEE))
        kp.build_merge(acc[:2], TACC, TIP, MIN_FEE, self.k(MIN_FEE + PER))   # change exactly 0.001: allowed
        with self.assertRaisesRegex(kp.Fail, "node's minimum"):
            kp.build_merge(acc, TACC, TIP, MIN_FEE - 1)
        with self.assertRaisesRegex(kp.Fail, "at most"):
            kp.build_merge(acc, TACC, TIP, kp.FEE_CAP + 1, self.k())
        with self.assertRaisesRegex(kp.Fail, "listed twice"):
            kp.build_merge(acc + [acc[0]], TACC, TIP, MIN_FEE)
        # one fund per merge
        with self.assertRaisesRegex(kp.Fail, "not at the accumulation script"):
            kp.build_merge(acc + shares("lp", [3 * N]), TACC, TIP, MIN_FEE)
        with self.assertRaisesRegex(kp.Fail, "no accumulation boxes"):
            kp.build_merge([], TACC, TIP, MIN_FEE)

    def test_audit_refuses_other_layouts(self):
        acc = shares("treasury", [3 * N] * 3)
        tx, _ = kp.build_merge(acc, TACC, TIP, MIN_FEE)

        def bad(mut, pattern, inputs=acc):
            t = copy.deepcopy(tx)
            mut(t)
            with self.assertRaisesRegex(kp.Fail, pattern):
                kp.audit(t, inputs, TACC)
        bad(lambda t: t["outputs"][0].update(additionalRegisters={"R4": "0e0100"}), "registers")
        bad(lambda t: t["outputs"][-1].update(assets=[{"tokenId": "55" * 32, "amount": 1}]), "tokens")
        bad(lambda t: t["outputs"].reverse(), "output 0 is not at the accumulation script")
        bad(lambda t: t["outputs"].insert(1, dict(t["outputs"][-1], value=MIN_FEE)), "outputs")
        bad(lambda t: t["outputs"][0].update(value=t["outputs"][0]["value"] - 1), "do not balance")
        bad(lambda t: t["outputs"][1].update(creationHeight=TIP + 1), "dated")
        bad(lambda t: t.update(dataInputs=[{"boxId": acc[0]["boxId"]}]), "data inputs")
        # over the ceiling, though balanced
        acc2 = shares("treasury", [3 * N] * 2)
        t = {"inputs": [{"boxId": b["boxId"], "extension": {}} for b in acc2], "dataInputs": [],
             "outputs": [kp.out_box(6 * N - MIN_FEE, TACC, TIP), kp.out_box(MIN_FEE, kp.MINER_FEE_TREE, TIP)]}
        with self.assertRaisesRegex(kp.Fail, "short of the boxes merged"):
            kp.audit(t, acc2, TACC)


# ---------------------------------------------------------------- whole runs against the mock node

def acc_boxes(fund, n, value=3 * N, ch0=OLD, prefix="A"):
    return shares(fund, [value] * n, ch0, prefix)


class Runs(unittest.TestCase):
    def built(self, node):
        return [d for p, d in node.posts if p in ("/transactions/check", "/transactions")]

    def test_dry_run_sends_nothing(self):
        for fund in TREES:
            boxes = acc_boxes(fund, 60)
            node = MockNode(boxes)
            out, err = run(node, fund)
            self.assertIsNone(err, out)
            self.assertIn("dry run: nothing sent", out)
            self.assertNotIn("/transactions", node.calls)
            self.assertNotIn("/wallet/transaction/sign", node.calls)
            checked = [d for p, d in node.posts if p == "/transactions/check"]
            self.assertEqual(len(checked), 1)
            tx = checked[0]
            self.assertEqual(len(tx["inputs"]), 10)          # 60 boxes, 50 reserved
            self.assertTrue(all(i["spendingProof"] == {"proofBytes": "", "extension": {}} for i in tx["inputs"]))
            self.assertEqual([i["boxId"] for i in tx["inputs"]], [b["boxId"] for b in boxes[50:]])
            check_merge(self, {"inputs": tx["inputs"], "dataInputs": tx["dataInputs"], "outputs": tx["outputs"]},
                        boxes, TREES[fund], TIP, name=f"run-dry-{fund}-A10")
            for s in ("boxes in          10 (10 of at least 0.025 YOLO, 0 dust)", "total in          30 YOLO",
                      "merged box        29.999 YOLO to ADDR", "miner fee         0.001 YOLO",
                      "taken from fund   0.001 YOLO; the contract's ceiling here is 0.0045 YOLO (9 x 0.0005)",
                      "keeper box        none", "cost              not measured yet",
                      f"built at height   {TIP}; every output dated {TIP}; it can be mined at heights {TIP + 1} to {TIP + 10}",
                      "left out          50 reserved for the signers' next forward", "node check        accepted"):
                self.assertIn(s, out)
            self.assertNotIn("/wallet/boxes/unspent", node.calls)

    def test_send_layout_a_after_yes(self):
        boxes = acc_boxes("treasury", 5)
        node = MockNode(boxes)
        out, err = run(node, "treasury", "--send", "--reserve", "0", stdin_tty=True, answers=["YES"])
        self.assertIsNone(err, out)
        sent = node.sent()
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(sent[0]["inputs"]), 5)
        self.assertIn(f"sent: {bid('tx')}", out)
        self.assertIn(f"it must be mined by height {TIP + 10}", out)
        self.assertIn("--own-box --send", out)
        self.assertNotIn("/wallet/transaction/sign", node.calls)

    def test_send_refused_without_yes(self):
        node = MockNode(acc_boxes("treasury", 5))
        out, err = run(node, "treasury", "--send", "--reserve", "0", stdin_tty=True, answers=["yes"])
        self.assertRegex(str(err), "stopped")
        self.assertEqual(node.sent(), [])
        node = MockNode(acc_boxes("treasury", 5))
        out, err = run(node, "treasury", "--send", "--reserve", "0", stdin_tty=False)
        self.assertRegex(str(err), "refusing to send this merge without confirmation")
        self.assertEqual(node.sent(), [])

    def test_window_reread_and_rebuild_after_yes(self):
        # build at TIP; after YES the chain is at TIP + 9: one block left, so it is built again
        boxes = acc_boxes("lp", 5)
        node = MockNode(boxes, tips=[TIP, TIP, TIP + 9, TIP + 9, TIP + 9])
        out, err = run(node, "lp", "--send", "--yes", "--reserve", "0")
        self.assertIsNone(err, out)
        self.assertIn("building it again", out)
        sent = node.sent()
        self.assertEqual(len(sent), 1)
        self.assertTrue(all(o["creationHeight"] == TIP + 9 for o in sent[0]["outputs"]))
        self.assertIn(f"it must be mined by height {TIP + 19}", out)
        # two blocks left: sent as built
        node = MockNode(boxes, tips=[TIP, TIP, TIP + 8])
        out, err = run(node, "lp", "--send", "--yes", "--reserve", "0")
        self.assertIsNone(err, out)
        self.assertNotIn("building it again", out)
        self.assertTrue(all(o["creationHeight"] == TIP for o in node.sent()[0]["outputs"]))

    def test_rebuild_with_a_changed_batch_asks_again(self):
        boxes = acc_boxes("treasury", 5)
        node = MockNode(boxes, tips=[TIP, TIP, TIP + 10, TIP + 10, TIP + 10])
        young = bx("late", 3 * N, TACC, TIP + 10 - CD)          # qualifies only from the rebuild height
        node.boxes[young["boxId"]] = young
        node.index.append(young)
        out, err = run(node, "treasury", "--send", "--reserve", "0", stdin_tty=True, answers=["YES", "no"])
        self.assertRegex(str(err), "stopped")
        self.assertEqual(node.sent(), [])
        self.assertIn("boxes in          6", out)
        node = MockNode(boxes + [young], tips=[TIP, TIP, TIP + 10, TIP + 10, TIP + 10])
        out, err = run(node, "treasury", "--send", "--reserve", "0", stdin_tty=True, answers=["YES", "YES"])
        self.assertIsNone(err, out)
        self.assertEqual(len(node.sent()[0]["inputs"]), 6)

    def test_nothing_qualifies_is_one_line(self):
        node = MockNode(acc_boxes("treasury", 30, ch0=TIP - 100))
        out, err = run(node, "treasury", "--reserve", "0")
        self.assertIsNone(err)
        self.assertEqual(len(out.strip().splitlines()), 1, out)
        self.assertIn("nothing qualifies", out)
        self.assertIn("30 too young", out)
        self.assertEqual(self.built(node), [])
        node = MockNode([])
        out, err = run(node, "lp")
        self.assertIsNone(err)
        self.assertEqual(len(out.strip().splitlines()), 1)

    def test_min_boxes_and_small_merges(self):
        two = acc_boxes("treasury", 2) + [bx("dust", ELIG - 1, TACC)]
        node = MockNode(two)
        out, err = run(node, "treasury", "--reserve", "0")
        self.assertIsNone(err)
        self.assertIn("only 2 box(es) of at least 0.025 YOLO qualify, below --min-boxes 3", out)
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertEqual(self.built(node), [])
        # --allow-small without a box of the keeper's own: refused, naming the flag
        out, err = run(MockNode(two), "treasury", "--reserve", "0", "--allow-small")
        self.assertRegex(str(err), "--own-box")
        # with one
        kb = bx("K", 2 * N, KEEPER, TIP - 5)
        node = MockNode(two, wallet=[kb])
        out, err = run(node, "treasury", "--reserve", "0", "--allow-small", "--own-box", "--api-key-file", "x")
        self.assertIsNone(err, out)
        self.assertIn("small merge       2 box(es)", out)
        self.assertIn("pays 0.0005 YOLO, gets back 1.9995 YOLO", out)
        self.assertNotIn("/transactions/check", node.calls)     # layout B is checked after signing
        # --min-boxes raised: 5 boxes are not enough for 6
        out, err = run(MockNode(acc_boxes("lp", 5)), "lp", "--reserve", "0", "--min-boxes", "6")
        self.assertIn("below --min-boxes 6", out)

    def test_small_merge_near_rent_age(self):
        margin = 20160
        tip = OLD + kp.RENT_AGE - margin - 1          # the box reaches the margin at tip + 1
        one = [bx("old", 3 * N, LACC, OLD)]
        kb = bx("K", 2 * N, KEEPER, tip - 5)
        node = MockNode(one, tip=tip, wallet=[kb])
        out, err = run(node, "lp", "--reserve", "0", "--own-box", "--api-key-file", "x")
        self.assertIsNone(err, out)
        self.assertIn("within 20,160 blocks of the storage rent age", out)
        self.assertIn("pays 0.001 YOLO", out)
        node = MockNode(one, tip=tip - 1, wallet=[kb])
        out, err = run(node, "lp", "--reserve", "0", "--own-box", "--api-key-file", "x")
        self.assertIn("below --min-boxes 3", out)
        # near the rent age but no box of the keeper's own: an error, not a silent skip
        out, err = run(MockNode(one, tip=tip), "lp", "--reserve", "0")
        self.assertRegex(str(err), "--own-box")
        # a wider margin
        node = MockNode(one, tip=tip - 1, wallet=[kb])
        out, err = run(node, "lp", "--reserve", "0", "--own-box", "--api-key-file", "x", "--rent-margin", str(margin + 1))
        self.assertIsNone(err, out)

    def test_pool_spent_boxes_are_dropped(self):
        boxes = acc_boxes("treasury", 6)
        fwd = pool_tx("forward", [bx("fundbox", 100 * N, "00"), boxes[1]], [kp.out_box(103 * N, "00", TIP)])
        node = MockNode(boxes, pool=[fwd])
        node.boxes[bid("fundbox")] = bx("fundbox", 100 * N, "00")
        out, err = run(node, "treasury", "--reserve", "0")
        self.assertIsNone(err, out)
        tx = [d for p, d in node.posts if p == "/transactions/check"][0]
        self.assertNotIn(boxes[1]["boxId"], [i["boxId"] for i in tx["inputs"]])
        self.assertEqual(len(tx["inputs"]), 5)
        self.assertIn("left out          1 spent by a pool transaction", out)

    def test_pending_merge_stops_cleanly(self):
        boxes = acc_boxes("lp", 8)
        merge = pool_tx("merge", boxes[:3], [kp.out_box(9 * N - MIN_FEE, LACC, TIP - 2),
                                              kp.out_box(MIN_FEE, kp.MINER_FEE_TREE, TIP - 2)])
        node = MockNode(boxes, pool=[merge])
        out, err = run(node, "lp", "--reserve", "0", "--send", "--yes")
        self.assertIsNone(err, out)
        self.assertIn("a merge of this fund is already in the node's pool", out)
        self.assertIn(f"can be mined up to height {TIP + 8}", out)
        self.assertEqual(self.built(node), [])
        # a pending merge of the OTHER fund does not stop this one
        node = MockNode(boxes + acc_boxes("treasury", 3), pool=[])
        tm = pool_tx("tmerge", acc_boxes("treasury", 3), [kp.out_box(9 * N - MIN_FEE, TACC, TIP),
                                                          kp.out_box(MIN_FEE, kp.MINER_FEE_TREE, TIP)])
        node.pool = [tm]
        out, err = run(node, "lp", "--reserve", "0")
        self.assertIsNone(err, out)
        self.assertIn("MERGE", out)
        # a stale one: its window has closed
        merge = pool_tx("stale", boxes[:3], [kp.out_box(9 * N - MIN_FEE, LACC, TIP - 11),
                                              kp.out_box(MIN_FEE, kp.MINER_FEE_TREE, TIP - 11)])
        out, err = run(MockNode(boxes, pool=[merge]), "lp", "--reserve", "0")
        self.assertIsNone(err)
        self.assertIn("It will never be mined", out)
        self.assertIn("--own-box", out)

    def test_pool_scan_is_bounded(self):
        boxes = acc_boxes("treasury", 4)
        many = [pool_tx(f"p{i}", [], [kp.out_box(N, TACC, TIP)]) for i in range(kp.POOL_PAGE * kp.POOL_MAX_PAGES)]
        out, err = run(MockNode(boxes, pool=many), "treasury", "--reserve", "0")
        self.assertRegex(str(err), "cannot check which boxes they spend")

    def test_scan_is_paged_and_bounded(self):
        boxes = acc_boxes("treasury", 1200)
        node = MockNode(boxes)
        out, err = run(node, "treasury", "--reserve", "0", "--scan-limit", "1100")
        self.assertIsNone(err, out)
        pages = [c for c in node.calls if c.startswith("/blockchain/box/unspent/byErgoTree")]
        self.assertEqual(len(pages), 3)
        self.assertTrue(all("limit=500" in c or "limit=100" in c for c in pages))
        self.assertIn("the scan stopped at --scan-limit 1,100", out)
        node = MockNode(boxes)
        out, err = run(node, "treasury", "--reserve", "0")
        self.assertIn("read 1,200 boxes at the script (all of them)", out)
        self.assertIn("left out          1,150 of at least 0.025 YOLO over the cap", out)

    def test_tokens_are_reported_and_left(self):
        tok = bx("tok", 3 * N, TACC, assets=[{"tokenId": "55" * 32, "amount": 1}])
        boxes = acc_boxes("treasury", 3) + [tok]
        node = MockNode(boxes)
        out, err = run(node, "treasury", "--reserve", "0")
        self.assertIsNone(err, out)
        self.assertIn("1 holding tokens (can never be merged)", out)
        self.assertIn(tok["boxId"][:16], out)
        tx = [d for p, d in node.posts if p == "/transactions/check"][0]
        self.assertNotIn(tok["boxId"], [i["boxId"] for i in tx["inputs"]])

    def test_node_check_failure_is_an_error(self):
        node = MockNode(acc_boxes("treasury", 3), check_fails="Scripts of all transaction inputs should pass verification")
        out, err = run(node, "treasury", "--reserve", "0", "--send", "--yes")
        self.assertRegex(str(err), "should pass verification")
        self.assertEqual(node.sent(), [])


class SignedPath(unittest.TestCase):
    def setup(self, on_sign=None, wallet=None):
        boxes = acc_boxes("treasury", 3)
        kb = bx("K", 2 * N, KEEPER, TIP - 5)
        node = MockNode(boxes, wallet=wallet if wallet is not None else [kb], on_sign=on_sign)
        return node, boxes, kb

    def test_signed_send(self):
        node, boxes, kb = self.setup()
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--api-key-file", "x", "--send", "--yes")
        self.assertIsNone(err, out)
        sign = [d for p, d in node.posts if p == "/wallet/transaction/sign"][0]
        self.assertEqual(sign["inputsRaw"], ["ff" + b["boxId"] for b in boxes + [kb]])
        self.assertEqual(sign["dataInputsRaw"], [])
        self.assertEqual([i["boxId"] for i in sign["tx"]["inputs"]], [b["boxId"] for b in boxes + [kb]])
        check_merge(self, sign["tx"], boxes + [kb], TACC, TIP, name="run-signed-treasury-B3")
        self.assertEqual(len(node.sent()), 1)
        self.assertEqual(node.sent()[0]["outputs"][1]["value"], 2 * N)

    def test_signed_transaction_must_be_the_one_built(self):
        tampers = [
            lambda s: s["outputs"][0].update(value=s["outputs"][0]["value"] - 1),
            lambda s: s["outputs"][1].update(ergoTree=KEEPER2),
            lambda s: s["inputs"].reverse(),
            lambda s: s.update(dataInputs=[{"boxId": "00" * 32}]),
            lambda s: s["outputs"].append(dict(s["outputs"][-1])),
            lambda s: s["outputs"][0].update(additionalRegisters={"R4": "0e0100"}),
            lambda s: s["outputs"][2].update(assets=[{"tokenId": "55" * 32, "amount": 1}]),
        ]
        for t in tampers:
            node, _, _ = self.setup(on_sign=t)
            out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--api-key-file", "x", "--send", "--yes")
            self.assertRegex(str(err), "not sent")
            self.assertEqual(node.sent(), [])
            self.assertNotIn("/transactions/check", node.calls)

    def test_keeper_box_choice(self):
        tokb = bx("KT", 50 * N, KEEPER, TIP - 5, assets=[{"tokenId": "55" * 32, "amount": 1}])
        p2s = bx("KP", 50 * N, P2S, TIP - 5)
        tiny = bx("KS", kp.MIN_BOX - 1, KEEPER, TIP - 5)   # below MIN_BOX: never usable
        good = bx("KG", 3 * N, KEEPER2, TIP - 5)
        big = bx("KB", 9 * N, KEEPER, TIP - 5)
        spent = bx("KX", 2 * N, KEEPER, TIP - 5)
        boxes = acc_boxes("treasury", 3)
        pending = pool_tx("wallet-spend", [spent], [kp.out_box(2 * N - MIN_FEE, KEEPER, TIP),
                                                    kp.out_box(MIN_FEE, kp.MINER_FEE_TREE, TIP)])
        node = MockNode(boxes, wallet=[tokb, p2s, tiny, spent, good, big], pool=[pending])
        b = kp.pick_keeper_box(node, 0)
        self.assertEqual(b["boxId"], good["boxId"])
        with self.assertRaisesRegex(kp.Fail, "holds tokens"):
            kp.pick_keeper_box(node, 0, tokb["boxId"])
        with self.assertRaisesRegex(kp.Fail, "plain public key"):
            kp.pick_keeper_box(node, 0, p2s["boxId"])
        with self.assertRaisesRegex(kp.Fail, "already spent"):
            kp.pick_keeper_box(node, 0, spent["boxId"])
        with self.assertRaisesRegex(kp.Fail, "no confirmed P2PK box"):
            kp.pick_keeper_box(MockNode(boxes, wallet=[tokb, p2s, tiny]), 0)
        out, err = run(node, "treasury", "--reserve", "0", "--own-box-id", big["boxId"], "--api-key-file", "x")
        self.assertIsNone(err, out)
        self.assertIn("keeper box        9 YOLO", out)


class Main(unittest.TestCase):
    def setUp(self):
        self.saved = kp.Node
        self.addCleanup(setattr, kp, "Node", self.saved)

    def main(self, node, argv):
        made = []

        def factory(url, key_file=None):
            made.append((url, key_file))
            return node
        kp.Node = factory
        out, err = io.StringIO(), io.StringIO()
        saved_stdin = sys.stdin
        sys.stdin = io.StringIO()          # never a terminal here: confirm() must refuse, not wait
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = kp.main(argv)
        finally:
            sys.stdin = saved_stdin
        return code, out.getvalue(), err.getvalue(), made

    def test_clean_exits(self):
        code, out, err, _ = self.main(MockNode([]), ["treasury"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("nothing qualifies", out)
        code, out, err, _ = self.main(MockNode(acc_boxes("treasury", 2)), ["treasury", "--reserve", "0"])
        self.assertEqual(code, 0)
        code, out, err, _ = self.main(MockNode(acc_boxes("treasury", 3)), ["treasury", "--reserve", "0"])
        self.assertEqual(code, 0)
        self.assertIn("dry run", out)

    def test_errors_exit_1_on_stderr(self):
        node = MockNode([], coinbase=[KEEPER])
        code, out, err, _ = self.main(node, ["treasury"])
        self.assertEqual(code, 1)
        self.assertTrue(err.startswith("keeper: no treasury accumulation output"))
        for argv, pat in ((["lp", "--own-box"], "--api-key-file"), (["lp", "--fee", "0.0009"], "node's minimum"),
                          (["lp", "--fee", "0.02"], "at most"), (["lp", "--yes"], "--send only"),
                          (["lp", "--max-boxes", "2"], "below --min-boxes"), (["lp", "--own-box-id", "zz"], "box id"),
                          (["lp", "--reserve", "-1"], "negative")):
            n = MockNode([])
            code, out, err, made = self.main(n, argv)
            self.assertEqual(code, 1, argv)
            self.assertIn(pat, err, argv)
            self.assertEqual((n.calls, made), ([], []), "refused before any node call")
        code, out, err, _ = self.main(MockNode(acc_boxes("treasury", 3)), ["treasury", "--reserve", "0", "--send"])
        self.assertEqual(code, 1)
        self.assertIn("without confirmation", err)

    def test_malformed_reply_exit_1(self):
        node = MockNode([])
        node.genesis = [{"assets": [1]}, {}, {}]
        code, out, err, _ = self.main(node, ["treasury"])
        self.assertEqual(code, 1)
        self.assertIn("malformed node reply", err)

    def test_help_marks_max_boxes_provisional(self):
        h = kp.parser().format_help()
        self.assertIn("PROVISIONAL", h)
        d = kp.parser().parse_args(["treasury"])
        self.assertEqual((d.fee, d.max_boxes, d.min_boxes, d.reserve, d.own_box, d.send, d.scan_limit),
                         ("0.001", 50, 3, 50, False, False, 5000))


class FakeOpener:
    def __init__(self, body=b"[]", code=None):
        self.body, self.code, self.reqs = body, code, []

    def open(self, req, timeout=None):
        self.reqs.append(req)
        if self.code:
            raise urllib.error.HTTPError(req.full_url, self.code, "x", {}, io.BytesIO(self.body))
        return contextlib.closing(io.BytesIO(self.body))


class Transport(unittest.TestCase):
    def setUp(self):
        self.saved = kp.OPENER
        self.addCleanup(setattr, kp, "OPENER", self.saved)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def test_no_key_on_the_unsigned_path(self):
        kp.OPENER = FakeOpener(b'{"fullHeight": 5}')
        n = kp.Node("http://127.0.0.1:9")
        self.assertEqual(n.height(), 5)
        self.assertNotIn("Api_key", kp.OPENER.reqs[0].headers)

    def test_key_from_file_sent_never_shown(self):
        path = os.path.join(self.dir.name, "k")
        with open(path, "w") as f:
            f.write("SECRETKEYVALUE\n")
        kp.OPENER = FakeOpener(b'{"detail": "bad"}', code=400)
        n = kp.Node("http://127.0.0.1:9", path)
        with self.assertRaises(kp.Fail) as cm:
            n.call("/wallet/boxes/unspent?limit=1")
        self.assertEqual(kp.OPENER.reqs[0].headers.get("Api_key"), "SECRETKEYVALUE")
        self.assertNotIn("SECRET", str(cm.exception))

    def test_redirect_refused_and_loopback_warning(self):
        with self.assertRaisesRegex(kp.Fail, "redirect"):
            kp.NoRedirect().redirect_request(None, None, 302, "Found", {}, "http://elsewhere/")
        self.assertTrue(any(isinstance(h, kp.NoRedirect) for h in self.saved.handlers))
        for url, local in (("http://127.0.0.1:9153", True), ("http://localhost:9153", True),
                           ("http://10.0.0.5:9153", False)):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                kp.Node(url)
            self.assertEqual("WARNING" in err.getvalue(), not local, url)


class Fixtures(unittest.TestCase):
    """The merges the quarterback's harness runs against the compiled contracts: layouts A and B
    with 1, 2, 3 and 50 boxes, and dust. Layout A with 1 or 2 boxes cannot pay the node's minimum
    fee and is refused by the tool (asserted in Builder.test_layout_a), so it has no fixture."""

    def test_fixture_set(self):
        for fund, tree in TREES.items():
            for n in (3, 50):
                acc = shares(fund, [3 * N] * n, prefix="FX")
                tx, _ = kp.build_merge(acc, tree, TIP, MIN_FEE)
                check_merge(self, tx, acc, tree, TIP, name=f"fixture-{fund}-A{n}")
            acc = shares(fund, [3 * N, 3 * N, 3 * N, ELIG - 1], prefix="FX")
            tx, _ = kp.build_merge(acc, tree, TIP, MIN_FEE)
            check_merge(self, tx, acc, tree, TIP, name=f"fixture-{fund}-A3-plus-dust")
            for vals, tag in (([3 * N], "B1"), ([3 * N] * 2, "B2"), ([3 * N] * 3, "B3"), ([3 * N] * 50, "B50"),
                              ([3 * N, 3 * N, ELIG - 1], "B2-plus-dust")):
                acc = shares(fund, vals, prefix="FX")
                kb = bx("FXK", N, KEEPER, TIP - 5)
                tx, _ = kp.build_merge(acc, tree, TIP, MIN_FEE, kb)
                check_merge(self, tx, acc + [kb], tree, TIP, name=f"fixture-{fund}-{tag}")

    def test_writer_writes_only_with_the_variable(self):
        global FIX_DIR
        saved = FIX_DIR
        with tempfile.TemporaryDirectory() as d:
            try:
                FIX_DIR = None
                acc = shares("lp", [3 * N] * 3, prefix="W")
                tx, _ = kp.build_merge(acc, LACC, TIP, MIN_FEE)
                write_fixture("w", "lp", TIP, tx, acc)
                self.assertEqual(os.listdir(d), [])
                FIX_DIR = d
                write_fixture("w-test", "lp", TIP + 1, dict(tx, outputs=[dict(o, creationHeight=TIP + 1) for o in tx["outputs"]]), acc)
                files = os.listdir(d)
                self.assertEqual(len(files), 1)
                with open(os.path.join(d, files[0])) as f:
                    doc = json.load(f)
                self.assertEqual(set(doc), {"name", "fund", "build_height", "inputs", "outputs"})
                self.assertEqual(set(doc["inputs"][0]), set(FIX_FIELDS_IN))
                self.assertEqual(set(doc["outputs"][0]), set(FIX_FIELDS_OUT))
            finally:
                FIX_DIR = saved
                _written.clear()


if __name__ == "__main__":
    unittest.main()
