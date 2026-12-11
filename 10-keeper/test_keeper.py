#!/usr/bin/env python3
"""Offline tests for keeper.py. Standard library only; no network: every node call goes to MockNode.

Run from this directory:
  python3 -I test_keeper.py -v

With KEEPER_FIXTURE_DIR set, every distinct merge the tests build is also written there as one
JSON file ({"name", "fund", "build_height", "inputs", "outputs"}) and, beside it, one line file
for the Rust harness (`H fund build_height name`, then `I value creationHeight ergoTree
n_assets n_registers` per input and the same with `O` per output), for a cross-check against
the compiled contracts:
  KEEPER_FIXTURE_DIR=<dir> python3 -I test_keeper.py
  KEEPER_FIXTURE_TXT=<dir> cargo test --test keeper_merge_layout -- --ignored
Without it nothing is written.
"""
import argparse, atexit, builtins, contextlib, copy, hashlib, importlib.util, io, json, os, random, re, shutil, stat, sys
import tempfile, threading, traceback, unicodedata, unittest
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
    """An arbitrary 32-byte id (transaction ids, block ids). Box ids come from bx()."""
    return hashlib.sha256(name.encode()).hexdigest()


def enc_bytes(b):
    return "0e" + kp.vlq(len(b)).hex() + b.hex()


def raw_of(b):
    """The box serialized as the node's /utxo/byIdBinary gives it: value, script, creation
    height, tokens, registers, transaction id, output index. Its blake2b256 is the box id."""
    out = kp.vlq(b["value"]) + bytes.fromhex(b["ergoTree"]) + kp.vlq(b["creationHeight"])
    out += bytes([len(b["assets"])]) + b"".join(bytes.fromhex(t["tokenId"]) + kp.vlq(t["amount"]) for t in b["assets"])
    regs = b["additionalRegisters"]
    out += bytes([len(regs)]) + b"".join(bytes.fromhex(regs[k]) for k in sorted(regs))
    return out + bytes.fromhex(b["transactionId"]) + kp.vlq(b["index"])


def bx(name, value, tree, ch=OLD, assets=None, regs=None, index=0):
    b = {"value": value, "ergoTree": tree, "creationHeight": ch, "assets": assets or [],
         "additionalRegisters": regs or {}, "transactionId": bid("tx" + name), "index": index}
    b["boxId"] = kp.b2b(raw_of(b)).hex()
    return b


_STATE_ROOT = tempfile.mkdtemp(prefix="keeper-test-state-")
atexit.register(shutil.rmtree, _STATE_ROOT, True)


def state_path():
    """A fresh state file path (the file does not exist yet)."""
    return os.path.join(tempfile.mkdtemp(dir=_STATE_ROOT), "state.json")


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
    lines = [f"H {fund} {height} {safe}-{h[:8]}"]
    for tag, boxes in (("I", doc["inputs"]), ("O", doc["outputs"])):
        for b in boxes:
            lines.append(f"{tag} {b['value']} {b['creationHeight']} {b['ergoTree']} {len(b['assets'])} "
                         f"{len(b['additionalRegisters'])}")
    with open(os.path.join(FIX_DIR, f"{safe}-{h[:8]}.txt"), "w") as f:
        f.write("\n".join(lines) + "\n")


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
        tc.assertGreater(height, b["creationHeight"] + CD, "old enough at the build height, where the wallet signs")
    tc.assertLessEqual(kp.tx_size(tx, [0] * len(acc) + [56] * len(other)), kp.SIZE_LIMIT)
    if write:
        write_fixture(name or tc.id().rsplit(".", 1)[-1] + f"-{fund_of(tree)}-{'B' if other else 'A'}{len(acc)}",
                      fund_of(tree), height, tx, ins)


# ---------------------------------------------------------------- mock node

class MockNode(kp.Node):
    """Answers the node API paths keeper.py uses, from in-memory boxes and pool transactions.
    Like the real node, /utxo/withPool/byIds returns a box a pool transaction spends, and
    /wallet/transaction/sign evaluates every input at HEIGHT = the tip: an accumulation input
    with creationHeight + COOLDOWN >= tip, or output 0 dated above the tip, makes it refuse."""

    def __init__(self, boxes, tip=TIP, pool=(), wallet=(), coinbase=None, genesis_regs=None, tips=None,
                 on_sign=None, check_fails=None, headers_lag=0):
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
        self.headers_lag, self.raw_override = headers_lag, {}
        self.send_fails, self.send_id = None, bid("tx")     # an exception POST /transactions raises; its id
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
            return {"fullHeight": self.tip, "headersHeight": self.tip + self.headers_lag}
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
            if tail in self.raw_override:
                return {"boxId": tail, "bytes": self.raw_override[tail]}
            if tail in self.boxes:
                return {"boxId": tail, "bytes": raw_of(self.boxes[tail]).hex()}
            raise kp.Fail("mock: box not found")
        if base.startswith("/utils/ergoTreeToAddress/"):
            return {"address": "ADDR" + tail[:12]}
        if base == "/wallet/boxes/unspent":
            off, lim = int(q["offset"]), int(q["limit"])
            return [{"box": copy.deepcopy(self.boxes[i])} for i in self.wallet if i in self.boxes][off:off + lim]
        if base == "/wallet/transaction/sign":
            tx = data["tx"]
            for i in tx["inputs"]:
                b = self.boxes[i["boxId"]]
                if b["ergoTree"] in (TACC, LACC) and b["creationHeight"] + CD >= self.tip:
                    raise kp.Fail("node refused /wallet/transaction/sign: HTTP 400: Script reduced to false")
            if tx["outputs"][0]["creationHeight"] > self.tip:
                raise kp.Fail("node refused /wallet/transaction/sign: HTTP 400: Script reduced to false")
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
            if self.send_fails:
                raise self.send_fails
            return self.send_id
        raise kp.Fail("mock: no route " + path)

    def sent(self):
        return [d for p, d in self.posts if p == "/transactions"]


GENESIS_ID = MockNode([]).genesis[0]["boxId"]       # the chain a state file of these tests belongs to


def page500(tc):
    """Tests that count index pages were written for pages of 500 boxes."""
    tc.addCleanup(setattr, kp, "SCAN_PAGE", kp.SCAN_PAGE)
    kp.SCAN_PAGE = 500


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


def main_with(node, argv, stdin=None):
    """kp.main against the mock: (exit code, stdout, stderr)."""
    saved_node, saved_stdin = kp.Node, sys.stdin
    kp.Node = lambda url, key_file=None: node
    sys.stdin = stdin if stdin is not None else io.StringIO()
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = kp.main(argv)
    finally:
        kp.Node, sys.stdin = saved_node, saved_stdin
    return code, out.getvalue(), err.getvalue()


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

    def test_cost_table_holds_the_measured_merges(self):
        self.assertEqual(set(kp.COST_TABLE), {"A", "B"})
        self.assertEqual(sorted(kp.COST_TABLE["A"]), [3, 5, 10, 20, 30, 50, 75, 100, 125, 150, 175, 190, 197, 198, 200])
        self.assertEqual(kp.COST_TABLE["A"][197] + kp.FEE_OUTPUT_COST, 1_000_058)      # the refusal's own sum
        self.assertGreater(kp.COST_TABLE["A"][197] + kp.FEE_OUTPUT_COST, kp.RELAY_COST_LIMIT)
        self.assertLess(kp.COST_TABLE["A"][190] + kp.FEE_OUTPUT_COST, kp.RELAY_COST_LIMIT)
        self.assertEqual(kp.COST_TABLE["B"], {1: 14_855, 2: 17_045, 3: 19_261, 50: 156_403, 100: 373_203})
        self.assertEqual((kp.RELAY_COST_LIMIT, kp.FEE_OUTPUT_COST, kp.MAX_BOXES_LIMIT), (1_000_000, 2_100, 190))

    def test_cost_line(self):
        tail = "; with 2,100 for the fee output that is {:,} of the relay limit 1,000,000"
        # an exact entry
        self.assertEqual(kp.cost_line(50), "ESTIMATE 153,350 (measured for 50 boxes on a private chain, 4 Dec 2026)"
                         + tail.format(155_450))
        self.assertEqual(kp.cost_line(50, "A"), kp.cost_line(50))
        self.assertEqual(kp.cost_line(50, "B"), "ESTIMATE 156,403 (measured for 50 boxes on a private chain, 4 Dec 2026)"
                         + tail.format(158_503))
        # between two measured counts: the line between them, rounded up
        self.assertEqual(-(-(252_375 - 153_350) * 10 // 25) + 153_350, 192_960)
        self.assertEqual(kp.cost_line(60), "ESTIMATE about 192,960 (between the measured 50 and 75 boxes)"
                         + tail.format(195_060))
        self.assertEqual(kp.cost_line(4), "ESTIMATE about 18,977 (between the measured 3 and 5 boxes)"   # 2,248.5 up
                         + tail.format(21_077))
        # layout B with no entry: layout A's figure plus 5,000 for the signed box
        self.assertEqual(kp.SIGNED_BOX_COST, 5_000)
        for n in (3, 50, 100):                                   # what the signed box added in the measured merges
            self.assertLess(kp.COST_TABLE["B"][n] - kp.COST_TABLE["A"][n], kp.SIGNED_BOX_COST)
        self.assertEqual(kp.cost_line(60, "B"), "ESTIMATE about 197,960 (between the measured 50 and 75 boxes, plus "
                         "5,000 for the signed box)" + tail.format(200_060))
        self.assertEqual(kp.cost_line(10, "B"), "ESTIMATE about 37,980 (measured for 10 boxes on a private chain, "
                         "4 Dec 2026, plus 5,000 for the signed box)" + tail.format(40_080))
        # below the smallest measured count
        self.assertEqual(kp.cost_line(2), "ESTIMATE at most about 16,728 (measured for 3 boxes, the smallest measured "
                         "merge)" + tail.format(18_828))
        self.assertIn("ESTIMATE 17,045 (measured for 2 boxes", kp.cost_line(2, "B"))
        # 196, the largest merge the node accepted, lies between 190 and 197; 199 between 198 and 200
        self.assertIn("between the measured 190 and 197 boxes", kp.cost_line(196))
        self.assertIn("between the measured 198 and 200 boxes", kp.cost_line(199))
        # above the largest measured count
        for layout in ("A", "B"):
            self.assertEqual(kp.cost_line(201, layout), "not measured for 201 boxes (the largest measured merge is "
                             "200 boxes)")
        for n in range(1, 201):
            for layout in ("A", "B"):
                self.assertIn("ESTIMATE", kp.cost_line(n, layout))
                self.assertNotIn("provisional", kp.cost_line(n, layout))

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

def sel_of(boxes, tip=TIP, pool_spent=(), reserve=0, max_boxes=50, keeper=False, tree=TACC, rent_margin=20160):
    present = {b["boxId"]: b for b in boxes}
    return kp.select(boxes, present, set(pool_spent), tree, tip, reserve, 10_000_000, max_boxes, keeper, rent_margin)


class Selection(unittest.TestCase):
    def test_eligible_first_oldest_first_dust_into_room(self):
        boxes = [bx("a", 3 * N, TACC, 900), bx("b", ELIG - 1, TACC, 100), bx("c", 3 * N, TACC, 500),
                 bx("d", 3 * N, TACC, 500), bx("e", ELIG, TACC, 700), bx("f", 1, TACC, 50)]
        bid = dict(zip("abcdef", (b["boxId"] for b in boxes))).get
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
        # The wallet signs at HEIGHT = TIP, so a box must be old enough there already:
        # creationHeight <= TIP - 20161. A box at TIP - 20160 would pass only in the next block.
        ok = bx("ok", 3 * N, TACC, TIP - CD - 1)        # 20,161 old at TIP
        edge = bx("edge", 3 * N, TACC, TIP - CD)        # 20,160 old at TIP: not yet
        kb = bx("K", N, KEEPER, TIP - 5)
        for keeper in (False, True):                    # both layouts
            s = sel_of([ok, edge], keeper=keeper)
            self.assertEqual([b["boxId"] for b in s["chosen"]], [ok["boxId"]], keeper)
            self.assertEqual(s["left"]["too young"], [edge["boxId"]], keeper)
            s = sel_of([ok, edge], tip=TIP + 1, keeper=keeper)
            self.assertEqual(len(s["chosen"]), 2, keeper)
            k = kb if keeper else None
            with self.assertRaisesRegex(kp.Fail, "too young"):
                kp.build_merge(shares("treasury", [3 * N] * 2) + [edge], TACC, TIP, MIN_FEE, k)
            kp.build_merge(shares("treasury", [3 * N] * 2) + [ok], TACC, TIP, MIN_FEE, k)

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
        s = kp.select([lp] + good, present, set(), TACC, TIP, 0, 10_000_000, 50, False, 20160)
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
        # Near the storage rent age (boxes r0..r6 within the margin at tip + 1): the reserved ones
        # among them may be merged, yet the reserve is still the same 50 that fundsign takes.
        margin = 20160
        tip = OLD + 6 + kp.RENT_AGE - margin - 1
        s = sel_of(boxes, reserve=50, tip=tip, rent_margin=margin)
        theirs_ids = [b["boxId"] for b in theirs]
        near = [b["boxId"] for b in boxes[:7]]
        near_reserved = [x for x in theirs_ids if x in near]
        self.assertEqual(len(near_reserved), 5)          # r3 holds a token, r5 is below 0.01: not reserved
        left_reserved = s["left"]["reserved for the signers' next forward"]
        self.assertEqual(left_reserved, [x for x in theirs_ids if x not in near])
        self.assertEqual(len(left_reserved) + len(near_reserved), len(theirs))
        chosen = [b["boxId"] for b in s["chosen"]]
        # r2 carries registers: it goes through the normal rule and is left for that
        self.assertEqual(s["left"]["carrying registers"][0], boxes[2]["boxId"])
        for x in near_reserved:
            if x != boxes[2]["boxId"]:
                self.assertIn(x, chosen)
        self.assertEqual(chosen[:4], [boxes[i]["boxId"] for i in (0, 1, 4, 6)])

    def test_reserved_boxes_near_the_rent_age_are_merged(self):
        margin = 20160
        boxes = shares("treasury", [3 * N] * 8)              # creation heights OLD .. OLD + 7
        tip = OLD + 1 + kp.RENT_AGE - margin - 1             # OLD and OLD + 1 are within the margin at tip + 1
        s = sel_of(boxes, reserve=4, tip=tip, rent_margin=margin)
        self.assertEqual(s["left"]["reserved for the signers' next forward"], [b["boxId"] for b in boxes[2:4]])
        self.assertEqual([b["boxId"] for b in s["chosen"]], [b["boxId"] for b in boxes[:2] + boxes[4:]])
        # one block earlier none is near: all four reserved boxes are left
        s = sel_of(boxes, reserve=4, tip=tip - 2, rent_margin=margin)
        self.assertEqual(s["left"]["reserved for the signers' next forward"], [b["boxId"] for b in boxes[:4]])
        # through a whole run: the reserved old box is merged
        node = MockNode(boxes, tip=tip)
        out, err = run(node, "treasury", "--reserve", "4")
        self.assertIsNone(err, out)
        tx = [d for p, d in node.posts if p == "/transactions/check"][0]
        self.assertEqual([i["boxId"] for i in tx["inputs"]], [b["boxId"] for b in boxes[:2] + boxes[4:]])
        self.assertIn("left out          2 reserved", out)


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
        with self.assertRaisesRegex(kp.Fail, "keeper box carries registers"):
            kp.build_merge(acc, TACC, TIP, MIN_FEE, bx("KR", N, KEEPER, TIP - 5, regs={"R4": "0e0100"}))
        tx, _ = kp.build_merge(acc, TACC, TIP, MIN_FEE, self.k())
        with self.assertRaisesRegex(kp.Fail, "keeper box .* carries registers"):
            kp.audit(tx, acc + [dict(self.k(), additionalRegisters={"R4": "0e0100"})], TACC)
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
                      "keeper box        none",
                      "cost              ESTIMATE 32,980 (measured for 10 boxes on a private chain, 4 Dec 2026); "
                      "with 2,100 for the fee output that is 35,080 of the relay limit 1,000,000",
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
        out, err = run(node, "lp", "--send", "--yes", "--reserve", "0", "--state-file", state_path())
        self.assertIsNone(err, out)
        self.assertIn("building it again", out)
        sent = node.sent()
        self.assertEqual(len(sent), 1)
        self.assertTrue(all(o["creationHeight"] == TIP + 9 for o in sent[0]["outputs"]))
        self.assertIn(f"it must be mined by height {TIP + 19}", out)
        # two blocks left: sent as built
        node = MockNode(boxes, tips=[TIP, TIP, TIP + 8])
        out, err = run(node, "lp", "--send", "--yes", "--reserve", "0", "--state-file", state_path())
        self.assertIsNone(err, out)
        self.assertNotIn("building it again", out)
        self.assertTrue(all(o["creationHeight"] == TIP for o in node.sent()[0]["outputs"]))

    def test_rebuild_with_a_changed_batch_asks_again(self):
        boxes = acc_boxes("treasury", 5)
        node = MockNode(boxes, tips=[TIP, TIP, TIP + 10, TIP + 10, TIP + 10])
        young = bx("late", 3 * N, TACC, TIP + 9 - CD)           # qualifies only from the rebuild height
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
        self.assertIn("nothing qualifies at the current height", out)
        self.assertNotIn("next block", out)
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
        node.boxes[fwd["inputs"][0]["boxId"]] = bx("fundbox", 100 * N, "00")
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
        out, err = run(node, "lp", "--reserve", "0", "--send", "--yes", "--state-file", state_path())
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
        # a stale one: its window has closed. An error (exit 1), not a quiet stop
        merge = pool_tx("stale", boxes[:3], [kp.out_box(9 * N - MIN_FEE, LACC, TIP - 11),
                                              kp.out_box(MIN_FEE, kp.MINER_FEE_TREE, TIP - 11)])
        node = MockNode(boxes, pool=[merge])
        out, err = run(node, "lp", "--reserve", "0", "--send", "--yes", "--state-file", state_path())
        self.assertIsInstance(err, kp.Fail)
        self.assertIn("It will never be mined", str(err))
        self.assertIn("--own-box", str(err))
        self.assertNotIn("its keeper box", str(err))
        self.assertEqual(self.built(node), [])
        code, _, e = main_with(MockNode(boxes, pool=[merge]), ["lp", "--reserve", "0"])
        self.assertEqual(code, 1)
        self.assertIn("It will never be mined", e)
        # window closing exactly: outputs dated TIP - 10 can still go in block TIP... but not TIP + 1
        merge = pool_tx("edge", boxes[:3], [kp.out_box(9 * N - MIN_FEE, LACC, TIP - 10),
                                             kp.out_box(MIN_FEE, kp.MINER_FEE_TREE, TIP - 10)])
        out, err = run(MockNode(boxes, pool=[merge]), "lp", "--reserve", "0")
        self.assertRegex(str(err), "It will never be mined")
        merge = pool_tx("live", boxes[:3], [kp.out_box(9 * N - MIN_FEE, LACC, TIP - 9),
                                             kp.out_box(MIN_FEE, kp.MINER_FEE_TREE, TIP - 9)])
        out, err = run(MockNode(boxes, pool=[merge]), "lp", "--reserve", "0")
        self.assertIsNone(err, out)
        self.assertIn(f"can be mined up to height {TIP + 1}", out)
        # a stale layout B merge: its keeper box is named, with the advice to use another
        kb = bx("Kstale", N, KEEPER, TIP - 50)
        merge = pool_tx("staleB", boxes[:3] + [kb], [kp.out_box(9 * N - MIN_FEE, LACC, TIP - 11), kp.out_box(N, KEEPER, TIP - 11),
                                                     kp.out_box(MIN_FEE, kp.MINER_FEE_TREE, TIP - 11)])
        node = MockNode(boxes, pool=[merge], wallet=[kb])
        out, err = run(node, "lp", "--reserve", "0")
        self.assertIn(f"its keeper box {kb['boxId']}", str(err))
        self.assertIn("--own-box-id", str(err))

    def test_pool_scan_is_bounded(self):
        boxes = acc_boxes("treasury", 4)
        many = [pool_tx(f"p{i}", [], [kp.out_box(N, TACC, TIP)]) for i in range(kp.POOL_PAGE * kp.POOL_MAX_PAGES)]
        out, err = run(MockNode(boxes, pool=many), "treasury", "--reserve", "0")
        self.assertRegex(str(err), "cannot check which boxes they spend")

    def pages(self, node):
        return [c for c in node.calls if c.startswith("/blockchain/box/unspent/byErgoTree")]

    def test_scan_is_paged_and_bounded(self):
        # nothing qualifies in the first 1,100 boxes: the scan pages up to --scan-limit and stops there,
        # and since no merge is built that is an error naming --scan-limit
        page500(self)
        young = acc_boxes("treasury", 1200, ch0=TIP - 100, prefix="Y")
        node = MockNode(young + acc_boxes("treasury", 5))
        out, err = run(node, "treasury", "--reserve", "0", "--scan-limit", "1100")
        self.assertIsInstance(err, kp.Fail)
        pages = self.pages(node)
        self.assertEqual(len(pages), 4)                  # three pages, then one probe past the limit
        self.assertEqual(["limit=500&" in c for c in pages], [True, True, False, False])
        self.assertIn("limit=100&", pages[2])
        self.assertIn("offset=1100&limit=1&", pages[3])
        self.assertIn("--scan-limit 1,100", str(err))
        self.assertIn("read 1,100 boxes", str(err))
        self.assertIn("1,100 too young", str(err))
        self.assertIn("boxes after them were not looked at", str(err))
        self.assertNotIn("nothing qualifies at the current height", out + str(err))
        self.assertEqual(self.built(node), [])
        # the whole index read when it ends first
        node = MockNode(young + acc_boxes("treasury", 10))
        out, err = run(node, "treasury", "--reserve", "0")
        self.assertIsNone(err, out)
        self.assertIn("read 1,210 boxes at the script (to the end of the index)", out)
        self.assertEqual(len(self.pages(node)), 3)
        self.assertIn("boxes in          10", out)

    def test_scan_limit_equal_to_the_index_is_not_a_cut(self):
        # the last page is exactly full and the index ends there: a probe for the next position
        # finds nothing, so this is the end of the index (exit 0), not a cut by --scan-limit
        young = acc_boxes("treasury", 500, ch0=TIP - 100, prefix="Y")
        node = MockNode(young)
        code, out, err = main_with(node, ["treasury", "--reserve", "0", "--scan-limit", "500"])
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("nothing qualifies at the current height", out)
        self.assertIn("read 500 boxes at the script (to the end of the index)", out)
        self.assertIn("offset=500&limit=1&", self.pages(node)[-1])
        # one box more: the probe finds it, and that is a cut (exit 1)
        node = MockNode(young + acc_boxes("treasury", 1, ch0=TIP - 100, prefix="Z"))
        code, out, err = main_with(node, ["treasury", "--reserve", "0", "--scan-limit", "500"])
        self.assertEqual(code, 1)
        self.assertIn("--scan-limit 500", err)

    def test_boxes_spent_while_later_pages_are_read_are_not_merged(self):
        # page 1 holds five old boxes; two of them are spent while page 2 is read. The boxes
        # chosen are checked once more after the scan, so the two are not in the merge.
        page500(self)
        old = acc_boxes("treasury", 5)
        young = acc_boxes("treasury", 600, ch0=TIP - 100, prefix="Y")
        node = MockNode(old + young)
        orig = node.call

        def spend_on_page_2(path, data=None):
            if path.startswith("/blockchain/box/unspent/byErgoTree?offset=500&"):
                for b in old[:2]:
                    node.boxes.pop(b["boxId"], None)
            return orig(path, data)
        node.call = spend_on_page_2
        out, err = run(node, "treasury", "--reserve", "0")
        self.assertIsNone(err, out)
        self.assertEqual(len(self.pages(node)), 2)
        tx = [d for p, d in node.posts if p == "/transactions/check"][0]
        self.assertEqual([i["boxId"] for i in tx["inputs"]], [b["boxId"] for b in old[2:]])
        self.assertIn("left out          2 no longer unspent", out)

    def test_scan_stops_at_a_full_batch(self):
        # a normal chain: the reserve, then qualifying boxes, then thousands of young ones.
        # One page holds a full batch: nothing more is read.
        page500(self)
        boxes = (acc_boxes("treasury", 50, prefix="R") + acc_boxes("treasury", 60, ch0=2_000)
                 + acc_boxes("treasury", 3000, ch0=TIP - 3000, prefix="Y"))
        node = MockNode(boxes)
        out, err = run(node, "treasury")
        self.assertIsNone(err, out)
        self.assertEqual(len(self.pages(node)), 1)
        # one for the page, one for the boxes chosen, checked again after the scan
        self.assertEqual(sum(1 for c in node.calls if c == "/utxo/withPool/byIds"), 2)
        self.assertIn("read 500 boxes at the script; stopped once a full batch was found; boxes after them were not "
                      "looked at", out)
        self.assertIn("boxes in          50 (50 of at least 0.025 YOLO", out)
        self.assertIn("left out          50 reserved", out)
        # the size cap fills a batch as well: one box of at least 0.025 YOLO left over it. check_args
        # refuses --max-boxes above MAX_BOXES_LIMIT (the relay cost limit binds long before the size
        # limit), so the cap is raised after it, to reach the size cap in the scan
        with self.assertRaisesRegex(kp.Fail, "--max-boxes must be at most 190"):
            args("treasury", "--max-boxes", "100000")
        many = acc_boxes("treasury", 3000, ch0=1, prefix="M")          # about 2,890 fit under 98,304 bytes
        node = MockNode(many + acc_boxes("treasury", 600, ch0=TIP - 3000, prefix="Y"))
        a = args("treasury", "--reserve", "0")
        a.max_boxes = 100000
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            kp.run(node, a)
        out = buf.getvalue()
        self.assertIn("read 3,000 boxes at the script; stopped once a full batch was found", out)
        self.assertEqual(len(self.pages(node)), 6)
        self.assertIn("of at least 0.025 YOLO over the cap", out)

    def test_scan_past_a_front_of_boxes_that_never_merge(self):
        # 5,100 token boxes, or 5,100 clean dust boxes, in front: the old fixed count of 5,000
        # reported "nothing qualifies" with exit 0. The scan now reads on and finds the shares.
        tok = [bx(f"T{i}", 3 * N, TACC, OLD, assets=[{"tokenId": "55" * 32, "amount": 1}]) for i in range(5100)]
        dust = [bx(f"D{i}", 5_000_000, TACC, OLD) for i in range(5100)]   # below the reserve's 0.01
        for front, label in ((tok, "5,100 holding tokens"), (dust, "dust with no room left")):
            shares_ = acc_boxes("treasury", 60, ch0=2_000)
            node = MockNode(front + shares_)
            code, out, err = main_with(node, ["treasury"])
            self.assertEqual((code, err), (0, ""), out)
            self.assertIn("MERGE", out)
            self.assertIn("read 5,160 boxes at the script (to the end of the index)", out)
            self.assertEqual(len(self.pages(node)), 2)          # pages of 5,000 boxes: 5,000 then 160
            self.assertIn(label, out)
            tx = [d for p, d in node.posts if p == "/transactions/check"][0]
            ids = [i["boxId"] for i in tx["inputs"]]
            self.assertEqual(ids[:10], [b["boxId"] for b in shares_[50:]])   # the first 50 shares are reserved
        # a small --scan-limit that cuts before any qualifying box: exit 1, naming --scan-limit
        node = MockNode(tok[:600] + acc_boxes("treasury", 10))
        code, out, err = main_with(node, ["treasury", "--reserve", "0", "--scan-limit", "500"])
        self.assertEqual(code, 1)
        self.assertIn("--scan-limit 500", err)
        self.assertIn("500 holding tokens", err)
        self.assertNotIn("nothing qualifies at the current height", out)
        # cut with too few: below --min-boxes among the boxes read is an error too
        node = MockNode(acc_boxes("treasury", 2) + tok[:600] + acc_boxes("treasury", 10, prefix="Z"))
        code, out, err = main_with(node, ["treasury", "--reserve", "0", "--scan-limit", "500"])
        self.assertEqual(code, 1)
        self.assertIn("only 2 box(es)", err)
        self.assertIn("--scan-limit 500", err)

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

    def test_node_behind_its_headers_builds_nothing(self):
        boxes = acc_boxes("treasury", 5)
        node = MockNode(boxes, headers_lag=1)              # one block behind: allowed
        out, err = run(node, "treasury", "--reserve", "0")
        self.assertIsNone(err, out)
        self.assertIn("MERGE", out)
        node = MockNode(boxes, headers_lag=2)              # two: still catching up
        out, err = run(node, "treasury", "--reserve", "0")
        self.assertRegex(str(err), f"still catching up \\(full height {TIP}, headers {TIP + 2}\\)")
        self.assertEqual(self.built(node), [])
        # the re-read after YES checks it too (TIP + 8: two blocks of the window left, so no rebuild)
        node = MockNode(boxes, tips=[TIP, TIP, TIP + 8])
        orig = node.call

        def lagging(path, data=None):
            r = orig(path, data)
            if path == "/info" and node.tip == TIP + 8:
                r["headersHeight"] = TIP + 12
            return r
        node.call = lagging
        out, err = run(node, "treasury", "--reserve", "0", "--send", "--yes", "--state-file", state_path())
        self.assertRegex(str(err), "still catching up")
        self.assertEqual(node.sent(), [])

    def test_node_check_failure_is_an_error(self):
        node = MockNode(acc_boxes("treasury", 3), check_fails="Scripts of all transaction inputs should pass verification")
        out, err = run(node, "treasury", "--reserve", "0", "--send", "--yes", "--state-file", state_path())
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
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--api-key-file", "x", "--send", "--yes",
                       "--state-file", state_path())
        self.assertIsNone(err, out)
        sign = [d for p, d in node.posts if p == "/wallet/transaction/sign"][0]
        self.assertEqual(sign["inputsRaw"], [raw_of(b).hex() for b in boxes + [kb]])
        self.assertIn(f"(box {kb['boxId']})", out)                  # the keeper box id in the summary
        self.assertIn(f"its keeper box {kb['boxId']}", out)         # and in the advice after the send
        self.assertIn(f"--own-box-id BOXID --send --api-key-file FILE (BOXID not {kb['boxId']})", out)
        self.assertEqual(sign["dataInputsRaw"], [])
        self.assertEqual([i["boxId"] for i in sign["tx"]["inputs"]], [b["boxId"] for b in boxes + [kb]])
        check_merge(self, sign["tx"], boxes + [kb], TACC, TIP, name="run-signed-treasury-B3")
        self.assertEqual(len(node.sent()), 1)
        self.assertEqual(node.sent()[0]["outputs"][1]["value"], 2 * N)

    def test_summary_gives_the_cost_of_the_layout_built(self):
        node, boxes, kb = self.setup()
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--api-key-file", "x")
        self.assertIsNone(err, out)
        self.assertIn("MERGE (layout B", out)
        self.assertIn("cost              ESTIMATE 19,261 (measured for 3 boxes on a private chain, 4 Dec 2026); with "
                      "2,100 for the fee output that is 21,361 of the relay limit 1,000,000", out)
        # the same three boxes without a keeper box: layout A's figure
        out, err = run(MockNode(boxes), "treasury", "--reserve", "0")
        self.assertIsNone(err, out)
        self.assertIn("MERGE (layout A", out)
        self.assertIn("cost              ESTIMATE 16,728 (measured for 3 boxes", out)
        # four boxes in layout B: no entry, so layout A's figure plus 5,000
        node = MockNode(acc_boxes("treasury", 4), wallet=[kb])
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--api-key-file", "x")
        self.assertIsNone(err, out)
        self.assertIn("cost              ESTIMATE about 23,977 (between the measured 3 and 5 boxes, plus 5,000 for the "
                      "signed box)", out)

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
            out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--api-key-file", "x", "--send", "--yes",
                           "--state-file", state_path())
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
        regb = bx("KR", 2 * N, KEEPER, TIP - 5, regs={"R4": "0e0100"})      # smaller than good, but has a register
        node = MockNode(boxes, wallet=[tokb, p2s, tiny, spent, regb, good, big], pool=[pending])
        b = kp.pick_keeper_box(node, 0)
        self.assertEqual(b["boxId"], good["boxId"])
        with self.assertRaisesRegex(kp.Fail, "carries registers"):
            kp.pick_keeper_box(node, 0, regb["boxId"])
        # a bad sponsor is skipped, and refused when named
        self.assertEqual(kp.pick_keeper_box(node, 0, bad={good["boxId"]})["boxId"], big["boxId"])
        with self.assertRaisesRegex(kp.Fail, "not mined"):
            kp.pick_keeper_box(node, 0, good["boxId"], bad={good["boxId"]})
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
        self.assertIn(f"(box {big['boxId']})", out)

    def test_edge_box_left_out_and_the_sign_succeeds(self):
        # layout B, youngest candidate exactly at TIP - 20160: it would pass in block TIP + 1 but
        # not at HEIGHT = TIP, where the wallet signs. It is left out and the sign goes through.
        boxes = acc_boxes("treasury", 3)
        edge = bx("edge", 3 * N, TACC, TIP - CD)
        kb = bx("K", 2 * N, KEEPER, TIP - 5)
        node = MockNode(boxes + [edge], wallet=[kb])
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--api-key-file", "x", "--send", "--yes",
                       "--state-file", state_path())
        self.assertIsNone(err, out)
        self.assertIn("left out          1 too young", out)
        sign = [d for p, d in node.posts if p == "/wallet/transaction/sign"][0]
        self.assertNotIn(edge["boxId"], [i["boxId"] for i in sign["tx"]["inputs"]])
        self.assertEqual(len(node.sent()), 1)
        # one block later the edge box is old enough at the signing height and goes in
        node = MockNode(boxes + [edge], tip=TIP + 1, wallet=[kb])
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--api-key-file", "x", "--send", "--yes",
                       "--state-file", state_path())
        self.assertIsNone(err, out)
        sign = [d for p, d in node.posts if p == "/wallet/transaction/sign"][0]
        self.assertIn(edge["boxId"], [i["boxId"] for i in sign["tx"]["inputs"]])

    def test_mock_signer_refuses_what_the_node_refuses(self):
        # the mock's signer must bite, or the tests above prove nothing
        boxes = acc_boxes("treasury", 3)
        edge = bx("edge", 3 * N, TACC, TIP - CD)
        kb = bx("K", 2 * N, KEEPER, TIP - 5)
        node = MockNode(boxes + [edge], wallet=[kb])

        def sign(tx):
            return node.call("/wallet/transaction/sign", {"tx": tx, "inputsRaw": [], "dataInputsRaw": []})
        # built one block ahead (the old rule), then re-dated to TIP: the edge box is in it
        tx, _ = kp.build_merge(boxes + [edge], TACC, TIP + 1, MIN_FEE, kb)
        for o in tx["outputs"]:
            o["creationHeight"] = TIP
        with self.assertRaisesRegex(kp.Fail, "HTTP 400: Script reduced to false"):
            sign(tx)
        # the same without the edge box signs
        tx, _ = kp.build_merge(boxes, TACC, TIP, MIN_FEE, kb)
        self.assertEqual(len(sign(tx)["inputs"]), 4)
        # output 0 dated above the tip: refused
        tx, _ = kp.build_merge(boxes, TACC, TIP + 1, MIN_FEE, kb)
        with self.assertRaisesRegex(kp.Fail, "HTTP 400"):
            sign(tx)

    def test_raw_bytes_bound_to_the_box_checked(self):
        b = bx("RB", 3 * N, TACC, OLD, index=2)
        kp.check_raw(b, raw_of(b).hex())                            # a clean pass
        kb = bx("RK", 2 * N, KEEPER, TIP - 5, index=300)          # a two-byte index
        kp.check_raw(kb, raw_of(kb).hex())
        # bytes that do not hash to the id
        other = raw_of(dict(b, value=b["value"] + 1)).hex()
        with self.assertRaisesRegex(kp.Fail, f"raw bytes of box {b['boxId']} do not hash to its id"):
            kp.check_raw(b, other)
        # a token in the bytes behind a clean JSON (the id is the hash of those bytes)
        tok = dict(b, assets=[{"tokenId": "55" * 32, "amount": 1}])
        raw_tok = raw_of(tok)
        clean_json = dict(b, boxId=kp.b2b(raw_tok).hex())
        with self.assertRaisesRegex(kp.Fail, "not the box checked"):
            kp.check_raw(clean_json, raw_tok.hex())
        # a register in the bytes behind a clean JSON
        reg = raw_of(dict(b, additionalRegisters={"R4": "0e0100"}))
        with self.assertRaisesRegex(kp.Fail, "not the box checked"):
            kp.check_raw(dict(b, boxId=kp.b2b(reg).hex()), reg.hex())
        # trailing bytes after the index, and a short transaction id
        for raw in (raw_of(b) + b"\x00", raw_of(b)[:-2]):
            with self.assertRaisesRegex(kp.Fail, "transaction id and an output index"):
                kp.check_raw(dict(b, boxId=kp.b2b(raw).hex()), raw.hex())
        # another output index than the JSON's
        moved = dict(b, index=3)
        with self.assertRaisesRegex(kp.Fail, "another transaction id or output index"):
            kp.check_raw(dict(b, boxId=kp.b2b(raw_of(moved)).hex()), raw_of(moved).hex())
        # another transaction id than the JSON's (same output index; the id is the hash of those bytes)
        raw_tx = raw_of(dict(b, transactionId=bid("another tx")))
        with self.assertRaisesRegex(kp.Fail, "another transaction id"):
            kp.check_raw(dict(b, boxId=kp.b2b(raw_tx).hex()), raw_tx.hex())
        # in a run: one input's raw bytes swapped for a token-holding box's: nothing is signed
        boxes = acc_boxes("treasury", 3)
        node = MockNode(boxes, wallet=[kb])
        node.raw_override[boxes[1]["boxId"]] = raw_of(dict(boxes[1], assets=[{"tokenId": "55" * 32, "amount": 1}])).hex()
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--api-key-file", "x", "--send", "--yes",
                       "--state-file", state_path())
        self.assertRegex(str(err), f"raw bytes of box {boxes[1]['boxId']} do not hash")
        self.assertNotIn("/wallet/transaction/sign", node.calls)
        self.assertEqual(node.sent(), [])


# Three refusal texts a real node (release 3) returned on 4 Dec 2026, in the detail field of its
# HTTP 400 reply; ids replaced. Text 2 quotes the whole transaction before the reason. Text 3 is
# as POST /transactions gives it, without the "Malformed transaction: " that only the check path adds.
REFUSAL_COST = (f"Malformed transaction: Mempool policy declines transaction {bid('r1')}: it costs 997958 and its 1 fee "
                "output(s) add up to 2100 to the miner's fee transaction, together 1000058, above the transaction cost "
                "limit 1000000 (ergo.node.maxTransactionCost)")
REFUSAL_QUOTED = (
    f"Malformed transaction: Transaction ErgoTransaction(id: {bid('r2')}, inputs: "
    + '[{"boxId":"' + bid("r2in0") + '","spendingProof":{"proofBytes":"","extension":{}}},{'
    + "".join('"boxId":"' + bid(f"r2in{i}") + '","spendingProof":{"proofBytes":"","extension":{}}},'
              + '{"value":1000000,"ergoTree":"(x' + str(i) + ')). (y)","creationHeight":1},{' for i in range(1, 20))
    + '"transactionId":"' + bid("r2tx") + '","index":1}], size: 7371) has too high cost 1005744')
REFUSAL_BOXES = (f"Mempool policy declines transaction {bid('r3')}: it spends 3 box(es) refused "
                 "after a transaction spending them failed or went over its recorded cost at block assembly; add an "
                 "input of your own, a plain key-signed box (P2PK with its signature), to spend them")


def refusal_body(text):
    return json.dumps({"error": 400, "reason": "bad.request", "detail": text}).encode()


def declined(text):
    """The Declined that Node.call raises for this refusal of POST /transactions."""
    return kp.Declined(f"node refused /transactions: HTTP 400: {kp.node_message(refusal_body(text))}")


class StateFile(unittest.TestCase):
    """--state-file: what an unattended keeper remembers between runs."""

    def load(self, path):
        with open(path) as f:
            return json.load(f)

    def send(self, node, path, *extra):
        return run(node, "treasury", "--reserve", "0", "--send", "--yes", "--state-file", path, *extra)

    def test_state_written_after_a_send(self):
        path = state_path()
        boxes = acc_boxes("treasury", 5)
        node = MockNode(boxes)
        out, err = self.send(node, path)
        self.assertIsNone(err, out)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(sorted(os.listdir(os.path.dirname(path))), ["state.json", "state.json.lock"])  # no temporary file
        self.assertEqual(stat.S_IMODE(os.stat(path + ".lock").st_mode), 0o600)
        st = self.load(path)
        self.assertEqual(set(st), {"version", "chain", "funds"})
        self.assertEqual(st["version"], 1)
        self.assertEqual(st["chain"], GENESIS_ID)
        self.assertEqual(set(st["funds"]), {"treasury", "lp"})
        self.assertEqual(st["funds"]["lp"], {"last": None, "suspect": [], "bad_sponsors": []})
        self.assertEqual(st["funds"]["treasury"], {
            "last": {"txid": bid("tx"), "inputs": [b["boxId"] for b in boxes], "keeper_box": None,
                     "built_height": TIP, "last_height": TIP + 10},
            "suspect": [], "bad_sponsors": []})

    def test_a_held_lock_stops_the_run_before_any_node_call(self):
        path = state_path()
        fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        kp.fcntl.flock(fd, kp.fcntl.LOCK_EX | kp.fcntl.LOCK_NB)      # another run holds it
        node = MockNode(acc_boxes("treasury", 5))
        out, err = self.send(node, path)
        self.assertIsInstance(err, kp.Fail)
        self.assertEqual(str(err), "another keeper run holds the state file; nothing done")
        self.assertEqual(node.calls, [])
        self.assertFalse(os.path.exists(path))
        code, _, e = main_with(node, ["treasury", "--reserve", "0", "--send", "--yes", "--state-file", path])
        self.assertEqual(code, 1)
        self.assertIn("another keeper run holds the state file", e)
        self.assertEqual(node.calls, [])
        # released: the next run goes ahead, and the lock is released when it returns
        kp.fcntl.flock(fd, kp.fcntl.LOCK_UN)
        self.assertIsNone(self.send(node, path)[1])
        kp.fcntl.flock(fd, kp.fcntl.LOCK_EX | kp.fcntl.LOCK_NB)

    def test_record_written_before_the_send(self):
        path = state_path()
        boxes = acc_boxes("treasury", 5)
        node = MockNode(boxes)
        orig_call, orig_save = node.call, kp.save_state
        seen = []

        def call(p, data=None):
            if p == "/transactions":
                seen.append(self.load(path)["funds"]["treasury"]["last"])     # the file as the POST meets it
            return orig_call(p, data)

        def save(pth, st):
            node.calls.append("save_state")
            return orig_save(pth, st)
        node.call = call
        self.addCleanup(setattr, kp, "save_state", orig_save)
        kp.save_state = save
        out, err = self.send(node, path)
        self.assertIsNone(err, out)
        self.assertLess(node.calls.index("save_state"), node.calls.index("/transactions"))
        want = {"txid": bid("tx"), "inputs": [b["boxId"] for b in boxes], "keeper_box": None,
                "built_height": TIP, "last_height": TIP + 10}
        self.assertEqual(seen, [want])
        self.assertEqual(self.load(path)["funds"]["treasury"]["last"], want)
        # the send gives another id than the check: that id is recorded
        path = state_path()
        node = MockNode(boxes)
        node.send_id = bid("other id")
        warn = io.StringIO()
        with contextlib.redirect_stderr(warn):
            out, err = self.send(node, path)
        self.assertIsNone(err, out)
        self.assertIn(f"the send gave {bid('other id')}", warn.getvalue())
        self.assertEqual(self.load(path)["funds"]["treasury"]["last"]["txid"], bid("other id"))

    def test_state_not_writable_sends_nothing(self):
        if os.geteuid() == 0:
            self.skipTest("root writes into a read-only directory")
        path = state_path()
        d = os.path.dirname(path)
        open(path + ".lock", "w").close()                 # the lock file exists; the state file cannot be written
        os.chmod(d, 0o500)
        self.addCleanup(os.chmod, d, 0o700)
        node = MockNode(acc_boxes("treasury", 5))
        code, out, err = main_with(node, ["treasury", "--reserve", "0", "--send", "--yes", "--state-file", path])
        self.assertEqual(code, 1)
        self.assertIn("could not be written", err)
        self.assertIn("nothing sent", err)
        self.assertEqual(node.sent(), [])
        self.assertNotIn("/transactions", node.calls)
        self.assertFalse(os.path.exists(path))

    def test_declined_send_drops_the_record(self):
        path = state_path()
        node = MockNode(acc_boxes("treasury", 5))
        node.send_fails = kp.Declined("node refused /transactions: HTTP 400: Malformed transaction")
        out, err = self.send(node, path)
        self.assertIsInstance(err, kp.Declined)
        self.assertEqual(len(node.sent()), 1)
        self.assertIsNone(self.load(path)["funds"]["treasury"]["last"])

    def test_send_of_refused_boxes_marks_them(self):
        path = state_path()
        boxes = acc_boxes("treasury", 5)
        ids = [b["boxId"] for b in boxes]
        k1 = bx("K1", 2 * N, KEEPER, TIP - 5)
        node = MockNode(boxes, wallet=[k1])
        node.send_fails = declined(REFUSAL_BOXES)
        out, err = self.send(node, path)
        self.assertIsInstance(err, kp.Declined)
        self.assertEqual(str(err), f"node refused /transactions: HTTP 400: {REFUSAL_BOXES}. These boxes are now marked "
                                   f"in {path}; run again with --own-box --phrase-file FILE (or --api-key-file FILE)")
        self.assertEqual(len(node.sent()), 1)
        got = self.load(path)                                    # read back from disk
        self.assertEqual(got["funds"]["treasury"], {"last": None, "suspect": ids, "bad_sponsors": []})
        self.assertEqual(got["funds"]["lp"], {"last": None, "suspect": [], "bad_sponsors": []})
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        # through main, with a second state file: exit 1 with the message on stderr (a second send)
        code, _, e = main_with(node, ["treasury", "--reserve", "0", "--send", "--yes", "--state-file", state_path()])
        self.assertEqual(code, 1)
        self.assertIn("These boxes are now marked", e)
        self.assertEqual(len(node.sent()), 2)
        # the next run in layout A is refused before any send: the boxes are marked
        node.send_fails = None
        out, err = self.send(node, path)
        self.assertRegex(str(err), "5 box\\(es\\) of this batch were in a merge that was not mined within its window, "
                                   "or that the node declined because it had refused them; ")
        self.assertEqual(len(node.sent()), 2)
        # with a box of the keeper's own it goes ahead
        out, err = self.send(node, path, "--own-box", "--api-key-file", "x")
        self.assertIsNone(err, out)
        sign = [d for p, d in node.posts if p == "/wallet/transaction/sign"][-1]
        self.assertEqual([i["boxId"] for i in sign["tx"]["inputs"]], ids + [k1["boxId"]])
        self.assertEqual(len(node.sent()), 3)

    def test_send_of_refused_boxes_with_a_keeper_box_marks_both(self):
        path = state_path()
        boxes = acc_boxes("treasury", 5)
        ids = [b["boxId"] for b in boxes]
        k1, k2 = bx("K1", 2 * N, KEEPER, TIP - 5), bx("K2", 3 * N, KEEPER, TIP - 5)
        old = "cd" * 32
        with open(path, "w") as f:                               # one box already marked, one sponsor refused before
            json.dump({"version": 1, "chain": GENESIS_ID, "funds": {
                "treasury": {"last": None, "suspect": [ids[0]], "bad_sponsors": [old]}}}, f)
        node = MockNode(boxes, wallet=[k1, k2])
        node.send_fails = declined(REFUSAL_BOXES)
        out, err = self.send(node, path, "--own-box", "--api-key-file", "x")
        self.assertIsInstance(err, kp.Declined)
        self.assertIn("it spends 3 box(es) refused", REFUSAL_BOXES)    # more than the keeper box: all marked
        self.assertEqual(str(err), f"node refused /transactions: HTTP 400: {REFUSAL_BOXES}. These boxes and the keeper "
                                   f"box are now marked in {path}; run again with --own-box-id BOXID naming a "
                                   "different box of your own")
        st = self.load(path)["funds"]["treasury"]
        self.assertEqual(st, {"last": None, "suspect": ids, "bad_sponsors": [old, k1["boxId"]]})   # no duplicates
        # the next run picks another keeper box, and naming the refused one is refused
        node.send_fails = None
        out, err = self.send(node, path, "--own-box-id", k1["boxId"], "--api-key-file", "x")
        self.assertRegex(str(err), "was the keeper box of a merge that was not mined within its window, or that the "
                                   "node declined for refused boxes; ")
        out, err = self.send(node, path, "--own-box", "--api-key-file", "x")
        self.assertIsNone(err, out)
        sign = [d for p, d in node.posts if p == "/wallet/transaction/sign"][-1]
        self.assertEqual([i["boxId"] for i in sign["tx"]["inputs"]], ids + [k2["boxId"]])
        st = self.load(path)["funds"]["treasury"]
        self.assertEqual((st["suspect"], st["bad_sponsors"], st["last"]["keeper_box"]),
                         (ids, [old, k1["boxId"]], k2["boxId"]))

    def test_send_of_refused_boxes_without_a_state_file(self):
        boxes = acc_boxes("treasury", 5)
        node = MockNode(boxes)
        node.send_fails = declined(REFUSAL_BOXES)
        out, err = run(node, "treasury", "--reserve", "0", "--send", stdin_tty=True, answers=["YES"])
        self.assertIsInstance(err, kp.Declined)
        self.assertEqual(str(err), f"node refused /transactions: HTTP 400: {REFUSAL_BOXES}. Run again with --own-box "
                                   "--phrase-file FILE (or --api-key-file FILE)")
        kb = bx("K", 2 * N, KEEPER, TIP - 5)
        node = MockNode(boxes, wallet=[kb])
        node.send_fails = declined(REFUSAL_BOXES)
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--api-key-file", "x", "--send",
                       stdin_tty=True, answers=["YES"])
        self.assertIsInstance(err, kp.Declined)
        self.assertEqual(str(err), f"node refused /transactions: HTTP 400: {REFUSAL_BOXES}. Run again with --own-box-id "
                                   "BOXID naming a different box of your own")
        # a text that already ends with a full stop does not get a second one
        node = MockNode(boxes)
        node.send_fails = declined(REFUSAL_BOXES + ".")
        out, err = run(node, "treasury", "--reserve", "0", "--send", stdin_tty=True, answers=["YES"])
        self.assertEqual(str(err), f"node refused /transactions: HTTP 400: {REFUSAL_BOXES}. Run again with --own-box "
                                   "--phrase-file FILE (or --api-key-file FILE)")

    def test_send_of_one_refused_box_with_a_keeper_box_marks_only_the_keeper_box(self):
        one = REFUSAL_BOXES.replace("it spends 3 box(es)", "it spends 1 box(es)")
        self.assertNotEqual(one, REFUSAL_BOXES)
        path = state_path()
        boxes = acc_boxes("treasury", 5)
        ids = [b["boxId"] for b in boxes]
        k1, k2 = bx("K1", 2 * N, KEEPER, TIP - 5), bx("K2", 3 * N, KEEPER, TIP - 5)
        node = MockNode(boxes, wallet=[k1, k2])
        node.send_fails = declined(one)
        out, err = self.send(node, path, "--own-box", "--api-key-file", "x")
        self.assertIsInstance(err, kp.Declined)
        self.assertEqual(str(err), f"node refused /transactions: HTTP 400: {one}. The keeper box is now marked in "
                                   f"{path}; run again with --own-box-id BOXID naming a different box of your own")
        self.assertEqual(self.load(path)["funds"]["treasury"], {"last": None, "suspect": [], "bad_sponsors": [k1["boxId"]]})
        # the next run in layout A over the same boxes is not stopped by a suspect mark
        node.send_fails = None
        out, err = self.send(node, path)
        self.assertIsNone(err, out)
        self.assertIn("MERGE (layout A", out)
        self.assertEqual([i["boxId"] for i in node.sent()[-1]["inputs"]], ids)
        self.assertEqual(len(node.sent()), 2)
        # without a state file: the hint as before
        node = MockNode(boxes, wallet=[k1])
        node.send_fails = declined(one)
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--api-key-file", "x", "--send",
                       stdin_tty=True, answers=["YES"])
        self.assertEqual(str(err), f"node refused /transactions: HTTP 400: {one}. Run again with --own-box-id BOXID "
                                   "naming a different box of your own")

    def test_refused_boxes_with_no_count_read_marks_them_all(self):
        vague = REFUSAL_BOXES.replace("it spends 3 box(es) refused", "it spends box(es) refused")
        self.assertNotEqual(vague, REFUSAL_BOXES)
        self.assertIn(kp.REFUSED_MARK, vague)
        boxes = acc_boxes("treasury", 5)
        ids = [b["boxId"] for b in boxes]
        k1 = bx("K1", 2 * N, KEEPER, TIP - 5)
        path = state_path()
        node = MockNode(boxes, wallet=[k1])
        node.send_fails = declined(vague)
        out, err = self.send(node, path, "--own-box", "--api-key-file", "x")
        self.assertIn("These boxes and the keeper box are now marked", str(err))
        self.assertEqual(self.load(path)["funds"]["treasury"], {"last": None, "suspect": ids, "bad_sponsors": [k1["boxId"]]})
        # with the check path's "Malformed transaction: " before it the mark is found all the same
        path = state_path()
        node = MockNode(boxes)
        node.send_fails = declined("Malformed transaction: " + REFUSAL_BOXES)
        out, err = self.send(node, path)
        self.assertIn("These boxes are now marked", str(err))
        self.assertEqual(self.load(path)["funds"]["treasury"], {"last": None, "suspect": ids, "bad_sponsors": []})

    def test_send_of_refused_boxes_when_the_state_cannot_be_written(self):
        path = state_path()
        boxes = acc_boxes("treasury", 5)
        ids = [b["boxId"] for b in boxes]
        node = MockNode(boxes)
        node.send_fails = declined(REFUSAL_BOXES)
        orig_save, saves = kp.save_state, []

        def save(pth, st):
            saves.append(pth)
            if len(saves) == 2:                                  # the save in the handler of the refusal
                raise OSError(28, "No space left on device")
            return orig_save(pth, st)
        self.addCleanup(setattr, kp, "save_state", orig_save)
        kp.save_state = save
        out, err = self.send(node, path)
        self.assertEqual(len(saves), 2)
        self.assertIsInstance(err, kp.Declined)
        self.assertEqual(str(err), f"node refused /transactions: HTTP 400: {REFUSAL_BOXES}. The state file {path} could "
                                   "not be written ([Errno 28] No space left on device): its record of this merge "
                                   f"stays, so the next run waits until height {TIP + 10} and then marks these boxes")
        self.assertNotIn("are now marked", str(err))
        self.assertEqual(self.load(path)["funds"]["treasury"], {
            "last": {"txid": bid("tx"), "inputs": ids, "keeper_box": None, "built_height": TIP, "last_height": TIP + 10},
            "suspect": [], "bad_sponsors": []})
        # the next run waits, as the message says
        kp.save_state = orig_save
        node.send_fails = None
        out, err = self.send(node, path)
        self.assertIsNone(err, out)
        self.assertIn(f"can still be mined up to height {TIP + 10}", out)
        self.assertEqual(len(node.sent()), 1)

    def test_any_other_refusal_only_clears_the_record(self):
        boxes = acc_boxes("treasury", 5)
        kb = bx("K", 2 * N, KEEPER, TIP - 5)
        for extra in ((), ("--own-box", "--api-key-file", "x")):
            for text in (REFUSAL_COST, REFUSAL_QUOTED, "Malformed transaction"):
                path = state_path()
                node = MockNode(boxes, wallet=[kb])
                node.send_fails = declined(text)
                out, err = self.send(node, path, *extra)
                self.assertIs(err, node.send_fails, (extra, text[:40]))         # re-raised unchanged
                self.assertEqual(self.load(path)["funds"]["treasury"], {"last": None, "suspect": [], "bad_sponsors": []})
                # without a state file: the same refusal, unchanged
                node = MockNode(boxes, wallet=[kb])
                node.send_fails = declined(text)
                out, err = run(node, "treasury", "--reserve", "0", "--send", *extra, stdin_tty=True, answers=["YES"])
                self.assertIs(err, node.send_fails)

    def test_send_without_answer_keeps_the_record(self):
        path = state_path()
        boxes = acc_boxes("treasury", 5)
        node = MockNode(boxes)
        node.send_fails = kp.Fail("cannot reach node at http://127.0.0.1:9: timed out")
        out, err = self.send(node, path)
        self.assertIsInstance(err, kp.Fail)
        self.assertNotIsInstance(err, kp.Declined)
        self.assertIn("outcome of the send is unknown", str(err))
        self.assertIn(f"the record of merge {bid('tx')} was kept", str(err))
        last = self.load(path)["funds"]["treasury"]["last"]
        self.assertEqual(last["txid"], bid("tx"))
        self.assertEqual(last["inputs"], [b["boxId"] for b in boxes])
        # so the next run waits for it
        node.send_fails = None
        out, err = self.send(node, path)
        self.assertIsNone(err, out)
        self.assertIn("can still be mined", out)
        self.assertEqual(len(node.sent()), 1)

    def test_state_of_another_chain_is_refused_and_left(self):
        path = state_path()
        other = "ab" * 32
        body = json.dumps({"version": 1, "chain": other, "funds": {
            "treasury": {"last": None, "suspect": ["cd" * 32], "bad_sponsors": []}}})
        with open(path, "w") as f:
            f.write(body)
        node = MockNode(acc_boxes("treasury", 5))
        out, err = self.send(node, path)
        self.assertIsInstance(err, kp.Fail)
        self.assertIn(other[:12], str(err))
        self.assertIn(GENESIS_ID[:12], str(err))
        self.assertIn("another chain", str(err))
        with open(path) as f:
            self.assertEqual(f.read(), body)
        self.assertEqual(node.sent(), [])

    def test_a_dry_run_never_writes_the_state(self):
        path = state_path()
        boxes = acc_boxes("treasury", 5)
        node = MockNode(boxes)
        self.assertIsNone(self.send(node, path)[1])
        with open(path, "rb") as f:
            before = f.read()
        node.tip = TIP + 11                                 # window closed: a run would mark suspects
        out, err = run(node, "treasury", "--reserve", "0", "--state-file", path)
        self.assertIn("was not mined", out)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), before)
        # a --send run saves the same transitions
        out, err = self.send(node, path)
        st = self.load(path)["funds"]["treasury"]
        self.assertEqual((st["last"], st["suspect"]), (None, [b["boxId"] for b in boxes]))

    def test_a_refused_sponsor_is_avoided_by_the_other_fund(self):
        path = state_path()
        k1, k2 = bx("K1", 2 * N, KEEPER, TIP - 5), bx("K2", 3 * N, KEEPER, TIP - 5)
        with open(path, "w") as f:
            json.dump({"version": 1, "chain": GENESIS_ID, "funds": {
                "treasury": {"last": None, "suspect": [], "bad_sponsors": [k1["boxId"]]}}}, f)
        node = MockNode(acc_boxes("lp", 3), wallet=[k1, k2])
        out, err = run(node, "lp", "--reserve", "0", "--own-box", "--api-key-file", "x", "--state-file", path)
        self.assertIsNone(err, out)
        self.assertIn(f"(box {k2['boxId']})", out)
        self.assertNotIn(k1["boxId"], out)
        out, err = run(node, "lp", "--reserve", "0", "--own-box-id", k1["boxId"], "--api-key-file", "x",
                       "--state-file", path)
        self.assertRegex(str(err), "was the keeper box of a merge that was not mined")

    def test_inside_the_window_the_next_run_waits(self):
        path = state_path()
        node = MockNode(acc_boxes("treasury", 5))
        self.assertIsNone(self.send(node, path)[1])
        before = self.load(path)
        for tip in (TIP + 1, TIP + 9):
            node.tip = tip
            n_calls = len(node.calls)
            out, err = self.send(node, path)
            self.assertIsNone(err, out)
            self.assertEqual(out.strip(), f"Treasury: merge {bid('tx')} sent earlier can still be mined up to height "
                                          f"{TIP + 10} (chain at {tip}); nothing built.")
            later = node.calls[n_calls:]
            self.assertNotIn("/transactions/check", later)
            self.assertNotIn("/transactions", later)
            self.assertFalse(any(c.startswith("/blockchain/box/unspent") for c in later), "nothing chosen")
            self.assertEqual(len(node.sent()), 1)
            self.assertEqual(self.load(path), before)
        code, out, err = main_with(node, ["treasury", "--reserve", "0", "--send", "--yes", "--state-file", path])
        self.assertEqual((code, err), (0, ""))
        # at TIP + 10 block TIP + 10, the last that could hold the merge, is applied: the window has closed
        node.tip = TIP + 10
        out, err = self.send(node, path)
        self.assertIn(f"merge {bid('tx')} was not mined by height {TIP + 10}", out)
        self.assertIsInstance(err, kp.Fail)
        st = self.load(path)["funds"]["treasury"]
        self.assertEqual((st["last"], len(st["suspect"])), (None, 5))
        self.assertEqual(len(node.sent()), 1)

    def test_not_mined_marks_suspects_and_needs_own_box(self):
        path = state_path()
        boxes = acc_boxes("treasury", 5)
        node = MockNode(boxes)
        self.assertIsNone(self.send(node, path)[1])
        node.tip = TIP + 11                        # window closed; the inputs are still unspent
        out, err = self.send(node, path)
        self.assertIsInstance(err, kp.Fail)
        self.assertIn(f"merge {bid('tx')} was not mined by height {TIP + 10}", out)
        self.assertIn("5 box(es) of this batch were in a merge that was not mined", str(err))
        self.assertIn("--own-box --api-key-file FILE", str(err))
        self.assertEqual(len(node.sent()), 1)
        st = self.load(path)["funds"]["treasury"]
        self.assertEqual(st, {"last": None, "suspect": [b["boxId"] for b in boxes], "bad_sponsors": []})
        # exit 1 through main as well, and the marks stay
        code, _, e = main_with(node, ["treasury", "--reserve", "0", "--send", "--yes", "--state-file", path])
        self.assertEqual(code, 1)
        self.assertIn("not mined within its window", e)
        # a batch with no marked box goes ahead in layout A
        fresh = acc_boxes("treasury", 4, ch0=3_000, prefix="F")
        node2 = MockNode(fresh)
        out, err = self.send(node2, path)
        self.assertIsNone(err, out)

    def test_rebuild_with_own_box_avoids_the_recorded_sponsor(self):
        path = state_path()
        boxes = acc_boxes("treasury", 3)
        k1, k2 = bx("K1", 2 * N, KEEPER, TIP - 5), bx("K2", 3 * N, KEEPER, TIP - 5)
        node = MockNode(boxes, wallet=[k1, k2])
        argv = ("--own-box", "--api-key-file", "x")
        out, err = self.send(node, path, *argv)
        self.assertIsNone(err, out)
        self.assertEqual(self.load(path)["funds"]["treasury"]["last"]["keeper_box"], k1["boxId"])   # the smallest
        node.tip = TIP + 11
        out, err = self.send(node, path, *argv)
        self.assertIsNone(err, out)
        self.assertIn(f"its keeper box {k1['boxId']} is not used again", out)
        signs = [d for p, d in node.posts if p == "/wallet/transaction/sign"]
        self.assertEqual(len(signs), 2)
        ins = [i["boxId"] for i in signs[1]["tx"]["inputs"]]
        self.assertEqual(ins, [b["boxId"] for b in boxes] + [k2["boxId"]])
        check_merge(self, signs[1]["tx"], boxes + [k2], TACC, TIP + 11, name="state-rebuild-treasury-B3")
        st = self.load(path)["funds"]["treasury"]
        self.assertEqual(st["bad_sponsors"], [k1["boxId"]])
        self.assertEqual(st["suspect"], [b["boxId"] for b in boxes])
        self.assertEqual(st["last"]["keeper_box"], k2["boxId"])
        self.assertEqual(st["last"]["built_height"], TIP + 11)
        # that one is not mined either: both sponsors are now refused, and naming one is refused
        node.tip = TIP + 30
        out, err = self.send(node, path, "--own-box-id", k1["boxId"], "--api-key-file", "x")
        self.assertRegex(str(err), "was the keeper box of a merge that was not mined")
        self.assertEqual(self.load(path)["funds"]["treasury"]["bad_sponsors"], [k1["boxId"], k2["boxId"]])
        out, err = self.send(node, path, *argv)
        self.assertRegex(str(err), "no confirmed P2PK box")
        self.assertEqual(len(node.sent()), 2)

    def test_mined_merge_is_forgotten(self):
        path = state_path()
        boxes = acc_boxes("treasury", 5)
        node = MockNode(boxes)
        self.assertIsNone(self.send(node, path)[1])
        for b in boxes:                             # mined: its inputs are gone
            del node.boxes[b["boxId"]]
        more = acc_boxes("treasury", 4, ch0=3_000, prefix="F")
        for b in more:
            node.boxes[b["boxId"]] = b
            node.index.append(b)
        node.tip = TIP + 3                          # still inside the old merge's window
        out, err = self.send(node, path)
        self.assertIsNone(err, out)
        self.assertEqual([i["boxId"] for i in node.sent()[1]["inputs"]], [b["boxId"] for b in more])
        st = self.load(path)["funds"]["treasury"]
        self.assertEqual(st["last"]["inputs"], [b["boxId"] for b in more])
        self.assertEqual(st["suspect"], [])
        # a dry run after a mined merge forgets it in memory only; a --send run clears it in the file
        path2 = state_path()
        node = MockNode(boxes)
        self.assertIsNone(self.send(node, path2)[1])
        for b in boxes[:4]:
            del node.boxes[b["boxId"]]
        out, err = run(node, "treasury", "--reserve", "0", "--state-file", path2)
        self.assertIsNone(err, out)
        self.assertIn("can still be mined", out)     # one input still unspent and inside the window: waits
        del node.boxes[boxes[4]["boxId"]]
        out, err = run(node, "treasury", "--reserve", "0", "--state-file", path2)
        self.assertIsNone(err, out)
        self.assertIsNotNone(self.load(path2)["funds"]["treasury"]["last"])
        out, err = self.send(node, path2)
        self.assertIsNone(err, out)
        self.assertIsNone(self.load(path2)["funds"]["treasury"]["last"])

    def test_spent_suspects_are_pruned(self):
        path = state_path()
        boxes = acc_boxes("treasury", 4)
        gone = bx("gone", 3 * N, TACC)
        st = {"version": 1, "chain": GENESIS_ID,
              "funds": {"treasury": {"last": None, "suspect": [gone["boxId"], boxes[0]["boxId"]], "bad_sponsors": []}}}
        with open(path, "w") as f:
            json.dump(st, f)
        kb = bx("K", 2 * N, KEEPER, TIP - 5)
        out, err = run(MockNode(boxes, wallet=[kb]), "treasury", "--reserve", "0", "--own-box", "--api-key-file", "x",
                       "--send", "--yes", "--state-file", path)
        self.assertIsNone(err, out)
        got = self.load(path)
        self.assertEqual(got["funds"]["treasury"]["suspect"], [boxes[0]["boxId"]])
        self.assertEqual(got["funds"]["lp"], {"last": None, "suspect": [], "bad_sponsors": []})
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_a_state_file_not_ours_is_an_error_and_left_alone(self):
        boxes = acc_boxes("treasury", 5)
        c = f'"chain": "{GENESIS_ID}", '
        for body in ("{not json", "", "[]", '{' + c + '"version": 2, "funds": {}}',
                     '{"version": 1, "funds": {}}', '{"version": 1, "chain": "zz", "funds": {}}',
                     '{' + c + '"version": 1, "funds": {"treasury": {"last": null, "suspect": ["zz"], "bad_sponsors": []}}}',
                     '{' + c + '"version": 1, "funds": {"btc": {"last": null, "suspect": [], "bad_sponsors": []}}}',
                     '{' + c + '"version": 1, "funds": {"lp": {"last": {"txid": "x"}, "suspect": [], "bad_sponsors": []}}}'):
            path = state_path()
            with open(path, "w") as f:
                f.write(body)
            node = MockNode(boxes)
            out, err = self.send(node, path)
            self.assertIsInstance(err, kp.Fail, body)
            self.assertRegex(str(err), "does not parse|is not this tool's", body)
            self.assertIn("left as it is", str(err))
            with open(path) as f:
                self.assertEqual(f.read(), body)
            self.assertEqual(node.sent(), [])
            self.assertEqual(node.calls, [], "refused before any node call")
        # a symbolic link is refused, and its target is not touched
        target = state_path()
        with open(target, "w") as f:
            f.write("keep")
        link = state_path()
        os.symlink(target, link)
        out, err = self.send(MockNode(boxes), link)
        self.assertRegex(str(err), "symbolic link")
        with open(target) as f:
            self.assertEqual(f.read(), "keep")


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

    def test_max_boxes_is_capped(self):
        n = MockNode([])
        code, out, err, made = self.main(n, ["lp", "--max-boxes", "191"])
        self.assertEqual(code, 1)
        self.assertEqual(err, "keeper: --max-boxes must be at most 190: the node refuses a merge of 197 boxes on cost "
                              "(relay limit 1,000,000)\n")
        self.assertEqual((n.calls, made), ([], []), "refused before any node call")
        self.assertEqual(args("lp", "--max-boxes", "190").max_boxes, 190)
        self.assertEqual(args("lp").max_boxes, 50)
        code, out, err, _ = self.main(MockNode(acc_boxes("treasury", 3)), ["treasury", "--reserve", "0",
                                                                          "--max-boxes", "190"])
        self.assertEqual(code, 0, err)

    def test_min_boxes_below_three_needs_allow_small(self):
        for k in ("1", "2"):
            n = MockNode([])
            code, out, err, made = self.main(n, ["lp", "--min-boxes", k])
            self.assertEqual(code, 1)
            self.assertIn("--min-boxes below 3 needs --allow-small", err)
            self.assertEqual((n.calls, made), ([], []))
        code, out, err, _ = self.main(MockNode(acc_boxes("treasury", 3)),
                                      ["treasury", "--reserve", "0", "--min-boxes", "2", "--allow-small"])
        self.assertEqual(code, 0, err)

    def test_yes_needs_a_state_file(self):
        n = MockNode(acc_boxes("treasury", 3))
        code, out, err, made = self.main(n, ["treasury", "--reserve", "0", "--send", "--yes"])
        self.assertEqual(code, 1)
        self.assertIn("--yes needs --state-file", err)
        self.assertIn("not sent again blindly", err)
        self.assertEqual((n.calls, made), ([], []))

    def test_end_of_input_at_the_question_is_one_line(self):
        class Tty(io.StringIO):
            def isatty(self):
                return True
        node = MockNode(acc_boxes("treasury", 3))
        code, out, err = main_with(node, ["treasury", "--reserve", "0", "--send"], stdin=Tty(""))
        self.assertEqual(code, 1)
        self.assertEqual(err, "keeper: no answer (end of input); nothing sent\n")
        self.assertNotIn("Traceback", err)
        self.assertEqual(node.sent(), [])

    def test_other_io_errors_are_one_line(self):
        import http.client
        for exc in (PermissionError(13, "Permission denied"), http.client.IncompleteRead(b"x", 5)):
            node = MockNode(acc_boxes("treasury", 3))

            def boom(path, data=None, exc=exc):
                raise exc
            node.call = boom
            code, out, err = main_with(node, ["treasury"])
            self.assertEqual(code, 1)
            self.assertTrue(err.startswith("keeper: "), err)
            self.assertEqual(len(err.strip().splitlines()), 1, err)

    def test_malformed_reply_exit_1(self):
        node = MockNode([])
        node.genesis = [{"assets": [1]}, {}, {}]
        code, out, err, _ = self.main(node, ["treasury"])
        self.assertEqual(code, 1)
        self.assertIn("malformed node reply", err)

    def test_help_states_the_max_boxes_limit(self):
        h = kp.parser().format_help()
        flat = " ".join(h.split())
        self.assertNotIn("provisional", h.lower())
        self.assertNotIn("provisional", kp.__doc__.lower())
        self.assertIn("default 50, at most 190", flat)
        self.assertIn("the cost grows faster than the box count (about 2.8 times from 100 to 200 boxes), and 50 boxes "
                      "cost about 153,000 of the 1,000,000 limit", flat)
        self.assertNotIn("square", flat)
        self.assertIn("The --fee default is decided (operator, 4 Dec 2026): 0.001 YOLO flat", flat)
        self.assertIn("The --own-box default (off) is still the operator's open decision.", flat)
        d = kp.parser().parse_args(["treasury"])
        self.assertEqual((d.fee, d.max_boxes, d.min_boxes, d.reserve, d.own_box, d.send, d.scan_limit, d.state_file),
                         ("0.001", 50, 3, 50, False, False, 100000, None))
        self.assertIn("20,161 blocks before the current height", " ".join(h.split()))
        self.assertIn("hard cap", h)
        self.assertIn("--state-file", h)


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

    def test_refusal_and_no_answer_are_told_apart(self):
        kp.OPENER = FakeOpener(b'{"detail": "Malformed transaction"}', code=400)
        with self.assertRaises(kp.Declined):
            kp.Node("http://127.0.0.1:9").call("/transactions", {})

        class Down:
            def open(self, req, timeout=None):
                raise urllib.error.URLError("connection refused")
        kp.OPENER = Down()
        with self.assertRaises(kp.Fail) as cm:
            kp.Node("http://127.0.0.1:9").call("/transactions", {})
        self.assertNotIsInstance(cm.exception, kp.Declined)
        self.assertIn("cannot reach node", str(cm.exception))

    def test_the_node_s_refusals_come_through_readable(self):
        # the cost refusal and the refused-boxes refusal are longer than the old 300 characters: kept whole
        for text in (REFUSAL_COST, REFUSAL_BOXES):
            self.assertGreater(len(text), 300)
            self.assertLessEqual(len(text), 400)
            self.assertEqual(kp.node_message(refusal_body(text)), text)
        # the refusal that quotes the whole transaction: only the reason after it
        self.assertGreater(len(REFUSAL_QUOTED), 2000)
        self.assertTrue(REFUSAL_QUOTED.startswith("Malformed transaction: Transaction ErgoTransaction(id: "))
        self.assertIn("). ", REFUSAL_QUOTED)
        self.assertEqual(kp.node_message(refusal_body(REFUSAL_QUOTED)), "the transaction has too high cost 1005744")
        # the cut is at the end of the quoted transaction, not at the last bracket
        made_up = REFUSAL_QUOTED + " (limit 1000000)"
        self.assertTrue(made_up.endswith('}], size: 7371) has too high cost 1005744 (limit 1000000)'))
        self.assertEqual(kp.node_message(refusal_body(made_up)), "the transaction has too high cost 1005744 (limit 1000000)")
        # a quoted transaction followed by a reason longer than 300 characters: cut as before, the reason's end kept
        reason = "has too high cost 1005744 " + "and a long explanation " * 15
        self.assertGreater(len(reason.strip()), 300)
        got = kp.node_message(refusal_body(REFUSAL_QUOTED.replace("has too high cost 1005744", reason)))
        self.assertLessEqual(len(got), 400)
        self.assertEqual(got[-300:], reason[-300:])
        # a quoted transaction with nothing after it is withheld
        self.assertEqual(kp.node_message(refusal_body("Transaction ErgoTransaction(id: x, inputs: [(a)], size: 12)")),
                         "(message withheld: it quotes the request)")
        # a text with ErgoTransaction( but no ", size: N)" goes through the other handling
        self.assertEqual(kp.node_message(refusal_body("Transaction ErgoTransaction(id: x, inputs: [(a)]). reason here")),
                         "reason here")
        self.assertEqual(kp.node_message(refusal_body("Transaction ErgoTransaction(id: x, inputs: [(a)])")),
                         "Transaction ErgoTransaction(id: x, inputs: [(a)])")
        # the other texts are cut as before
        self.assertEqual(kp.node_message(b'{"detail": "Request(POST /x) failed"}'),
                         "(message withheld: it quotes the request)")
        self.assertEqual(kp.node_message(b'{"detail": "Request(a). reason here"}'), "reason here")
        self.assertEqual(kp.node_message(json.dumps({"detail": "z" * 500}).encode()), "z" * 400)
        # through Node.call: a Declined whose text holds the mark the send path looks for
        kp.OPENER = FakeOpener(refusal_body(REFUSAL_BOXES), code=400)
        with self.assertRaises(kp.Declined) as cm:
            kp.Node("http://127.0.0.1:9").call("/transactions", {})
        self.assertEqual(str(cm.exception), f"node refused /transactions: HTTP 400: {REFUSAL_BOXES}")
        self.assertIn(kp.REFUSED_MARK, str(cm.exception))
        self.assertNotIn(kp.REFUSED_MARK, REFUSAL_COST + REFUSAL_QUOTED)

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
                files = sorted(os.listdir(d))
                self.assertEqual(len(files), 2)
                self.assertEqual([f.rsplit(".", 1)[1] for f in files], ["json", "txt"])
                self.assertEqual(files[0][:-5], files[1][:-4])
                with open(os.path.join(d, files[0])) as f:
                    doc = json.load(f)
                self.assertEqual(set(doc), {"name", "fund", "build_height", "inputs", "outputs"})
                self.assertEqual(set(doc["inputs"][0]), set(FIX_FIELDS_IN))
                self.assertEqual(set(doc["outputs"][0]), set(FIX_FIELDS_OUT))
                with open(os.path.join(d, files[1])) as f:
                    lines = f.read().splitlines()
                self.assertEqual(lines[0], f"H lp {TIP + 1} {files[1][:-4]}")
                self.assertEqual(len(lines[0].split(" ")), 4)
                self.assertEqual(lines[1:4], [f"I {b['value']} {b['creationHeight']} {LACC} 0 0" for b in acc])
                self.assertEqual(lines[4:], [f"O {o['value']} {TIP + 1} {o['ergoTree']} 0 0" for o in tx["outputs"]])
            finally:
                FIX_DIR = saved
                _written.clear()


# ---------------------------------------------------------------- signing from a phrase file

# Three throwaway phrases, NEVER FUNDED and never to be funded, made for these tests only by an
# independent implementation: ergo-appkit 6.0.1 through keeper-wallet/tools/signer.jar (KeeperSigner.scala),
# whose "genenv" wrote each phrase and whose "tree" gave the plain key script of the phrase's first
# address (EIP-3, m/44'/429'/0'/0/0), 10 Dec 2026. They are test vectors, not wallets.
THROWAWAY = [
    ("same employ nuclear pool hip hammer perfect argue buffalo erode chimney throw exercise mango young",
     "0008cd02a6beaef1f696bf0d6c621673a3fd43b43c11613526afe631c1c27f2b5e4b56f3"),
    ("goddess culture essay patrol guide hero tiger bike account couple this inspire dismiss impact such",
     "0008cd026066e956e894a5980714ab517377c6a404133f2b573efc2c8fb2c223cac00c76"),
    ("embody merry purpose loud end pride stairs marble thrive still rebel dynamic behave sail net",
     "0008cd039598afe75d60fe5500103b4fb37f0be4fb9fadd49c5c5dc463d376346ca54833"),
]

# Four layout-B merges of the liquidity fund that settled on the public YOLO testnet on 10 Dec 2026,
# signed by appkit (keeper-wallet/out/testnet-merge-lp-{1,2,3,50}.signed.json): id, the keeper input's
# proof, the outputs' height and values (O0 at TESTNET_LACC, O1 at TESTNET_KEEPER, O2 the miner fee). Their
# input boxes, spent by these merges, were read once from the home node (GET /blockchain/box/byId); per
# input: box id, value, creation height, transaction id, output index. The accumulation inputs are at
# TESTNET_LACC and the last input at TESTNET_KEEPER, whose address the node gave as TESTNET_KEEPER_ADDRESS.
TESTNET_LACC = ("10140400040004000e20f83f62387702a407e4f14ccd5166472fe7151d386d2cec74df36a328983322020502040005000580"
                "e1eb170402040205c0843d050005000e691005040004000e36100204a00b08cd0279be667ef9dcbbac55a06295ce870b07029bfc"
                "db2dce28d959f2815b16f81798ea02d192a39a8cc7a701730073011001020402d19683030193a38cc7b2a57300000193c2b2a573"
                "01007473027303830108cdeeac93b1a57304040004000480bb02041401000500d804d601b2a5730000d602c2a7d603d9010363d8"
                "01d605db63087203ed91b17205730193b27205730200860273037304d604b2a4730500d1ec9593c272017202d804d605c17201d6"
                "06b5a4d901066393c272067202d607b072067306d9010741639a8c720701c18c720702d608b1b57206d901086392c172087307ed"
                "edededededed9272059972079591720873089c7e997208730905730a730b92b0a5730cd901094163d802d60b8c720902d60c8c72"
                "09019593c2720b730d9a720cc1720b720c997207720593b1db6308a7730e93b1db63087201730f91a39a8cc7a7017310928cc772"
                "010199a37311908cc7720101a3efe6c67201040e7312edededda720301720494c272047202da720301720192c17201b0a47313d9"
                "01054163d803d6078c720502d608c27207d6098c72050195ec9372087202937208c272049a7209c172077209")
TESTNET_KEEPER = "0008cd02c734149f6162371b42f60b23c14ab0a326c2e141473ea436580d69d58390ea9f"
TESTNET_KEEPER_ADDRESS = "3Wx7wUtg1jb78Ad6YBQ8XN3rU3iwzsMuwhjAkaDEAW9ve6k9FECm"
REAL_MERGES = {
    1: {"id": "b1fc9b02f6268d50c5578b3640812eda7f21d2a3c2497ceed17d0b9aac6a3c55",
         "proof": "4186c2a3843354cd246d8b8d2ba0dc71cf33733d6720468e509ce6665b51bc67b2adbd903f3d19e22cb5fd41cc35b2534c086a09c1257265",
         "height": 20645, "outs": [1125000000, 1999000000, 1000000],
         "inputs": [
             ("9d46f46ae4a991f2753141afb520fa162f5b396cdabaaba3a85769b8625447f1", 1125000000, 107, "acc9bfadc26b9314fc83164f54d8123b5e6f3323fcfb8d9a259e21c8452708c4", 2),
             ("487816a122d3dfab7ec83dca595be96d00a2679b7111f59c288eb39600ee29d7", 2000000000, 5993, "c74d8b601507789e291b3086e4dd5cd6cc87f35e74308e68c3a5b01bbc02ad62", 5),
         ]},
    2: {"id": "75564aec2b28bc8011808324003613c200e7bb089c5da0d122e5f05450c09d0c",
         "proof": "54bcb024d7fc5cb78a7597895a0cf8db0bd7c379f72841bed4efdf0a74e4a215f7c1241c5ad86d9c0215438deef3183d762b4ceca6502f62",
         "height": 20648, "outs": [2249500000, 1998500000, 1000000],
         "inputs": [
             ("f07be842a0bcfcb0caa3bae3cb31a77a39873845dd09a0a81f6ee3269e6119ee", 1125000000, 108, "7cad292957a9b9edf890be86ddd3908d6833ab8e12fa808d697afa406e71f1d5", 2),
             ("439f359c91e7edc91f3b921bc9398e2694150e31c16f31d94e3e7d53aa91e3ac", 1125000000, 109, "50a751706e133d4260887c32258c6f6719089f5c6c354f036f3765be538ed0dc", 2),
             ("dbdc172530e9f39c58e31829ee5216cbdc17f29170a4a296a464eb7d5c7609b7", 1999000000, 20645, "b1fc9b02f6268d50c5578b3640812eda7f21d2a3c2497ceed17d0b9aac6a3c55", 1),
         ]},
    3: {"id": "f3d0d08bf8bdfdd06718e56a4d9222e46f4e97e8fc17dc9dee397259c954295b",
         "proof": "df83a64e289e6c86b4a97005c3ee2389b908f39e3335e524bcecc36ce720380eb29a20df2cfa2b312792d8b1ebe282dded5b5105b351ec8b",
         "height": 20690, "outs": [3374000000, 1998500000, 1000000],
         "inputs": [
             ("17f37a8713cdfd4ddc43f017b96e5fc1901bae1f88c7a6e382523aea9742b25f", 1125000000, 419, "b21b750a8bdda72088c9daeac98817c00e1f7b864a124e6bf5de2dcef7c55684", 2),
             ("1b6a2624bb813f717283b04834f5ebddd0cef1efbf52410a02a53182a46d5755", 1125000000, 420, "f93efbd7177de539c84f129666a61ee8ae170f7e38a8a3ffdac6f4a87ac0e67d", 2),
             ("d868e007045f3c6c86c13e4b60626a0491a82ad3e4fcf2849c2f3dad305bf756", 1125000000, 421, "111a2ae5226fe270c45796c76f3ebe43217dba73e7668c94bdd84471b6bdc3b0", 2),
             ("0ee0f21d3e5716d5b711d3cf87190a72864fc4f9b0b2cc89ab97a1bcf67b0c0e", 1998500000, 20671, "e39f17a9b53c69450f42e5ac1aca936b44e10a2e00b8fb3c9d29f77c690bfd69", 1),
         ]},
    50: {"id": "e39f17a9b53c69450f42e5ac1aca936b44e10a2e00b8fb3c9d29f77c690bfd69",
         "proof": "0a814a9d982a73f932f46691931d78792c16b4d3a21585d195b878349e35e2540d02a01d636dfd15046177ea377f6b97c8c084b3e3bccd30",
         "height": 20671, "outs": [56249000000, 1998500000, 1000000],
         "inputs": [
             ("7ab6ea12ff8721ca2b6e19f0cb49747dab0458a9d805c60006ad42f3ec2078c5", 1125000000, 119, "5f03b5a042258b515db8d54f7a2ebd690cb168790372ffb298dc8a5aca72f0db", 2),
             ("fbf091c87dcfd09f06134754f71012b6d92fefd2640b0dcfc1e7c473298300cc", 1125000000, 120, "a8454904e424b7b4559e980d0abd13180a5fcd7988d2b70fccb60abff3e4e9a7", 2),
             ("9706adeb9a3af8390c9dc569f1e2ac6fead1a60fec3f864f7a7c61920e309b15", 1125000000, 121, "22626970908b2715993cebecf5fb736fba5be05332ef1b6b45272613cdc5db5a", 2),
             ("b6288c260947bf2528176457bf0919390f29df03b97affdc1dfbc42cb3eefd79", 1125000000, 122, "9ddac5b8d38a720470fc04972116b5ad1b38f0de3e70ad31ab353a310a778970", 2),
             ("951be453fa9caf766f062022ec7eb9d7bf7473ac95701e999028ceef2c1f38e0", 1125000000, 123, "0823d943ed32a057c6881c7eb6c46293f6c4f125e11afb06980df624a6dfe7de", 2),
             ("1580e6cf900a9bdbcbeded9d188235f7488843370ff9b0c218a7f419cdcfdbd9", 1125000000, 124, "fb803bcf79901d8ffd2e298c363ab6e365f6ab2ba6ebfea16bfe5543f6946a45", 2),
             ("5f68454619db2147e0a19772231b0b2aeb1e66234c6a85a62cd7c7e7a2e9b920", 1125000000, 125, "fa45de9871b543aab0c9578fad78a88a5cdc7870b7c9a46ff499bacad80a92c5", 2),
             ("99cceba1b437b2552e76a614a77dea2675173843d8b112a43206bfe8ad04e645", 1125000000, 126, "43854bc83d28051c90fe4ef88452d596fad9c772eada7df08732c4e4c868751e", 2),
             ("8f630330861b07dc8710c5a9ce8c90eaefd2417c46fe3a47d66ee42b25aa6b66", 1125000000, 127, "d08156ca6549788d440e37cdb39818e81781c0f1321b5f0e7014a73333d8989a", 2),
             ("d734f450e5750486e7a0b8662a72f1cefd1d21d0beef19ef57a9eb0922a4c28e", 1125000000, 128, "80ab26f68564c6f16aaf6bc55cb3da2b4d8a83b9a47c205b3fe09f639684dcdb", 2),
             ("ccc849be212d96c4e3b5276dde5e58519410c60f744bbded0e8877ad28608586", 1125000000, 129, "d4e32b99e59a8a370bcf507f49d80f5952b06ec72d7b23368188de6688ef7126", 2),
             ("6a33f886b40ccac010a97e7adc7c6d1983a69cabc32af89667d8f43bcf41ca0b", 1125000000, 130, "183428c4b4a16443178aff72902997ab701e443460462e89a819627d00ccd841", 2),
             ("69ee305953fd38783eb68e9119c483810ee1a075ba6adcf6be78f625f9e15ec6", 1125000000, 131, "ccbe43c08c2bc6879ae911356f55022629ea2226f7a4e974fe24fe55c89cf313", 2),
             ("3ef5d8803e8875e4044e6b866804bcabce5b6f2256bd70023a2c686f3d3a5714", 1125000000, 132, "4bede85d870f52b67093b030d332645e15251ae627e16c2069e481d6f067af4c", 2),
             ("2e9bee0e0ebdadadbbfa7e9652a65f6287983c78d765eb60b4bbac35c52e155e", 1125000000, 133, "d3ac638ae41ba474cb9e5b47779ff6cdc61cb58eb92731854ec7283703349470", 2),
             ("a51515cf0bed46aac3c452f5453b70a755ccdcba4da5f183640effd11e59bcf5", 1125000000, 134, "d0ae2257aa57b075354921a4640edf630ad23cf65e63bd01cc21b8db0fa69f43", 2),
             ("295adce26b13ce885cbe37e278d3888f94725dc35d3b87164130a310be0ab519", 1125000000, 135, "1a4bac589fb8cf5ac1cf4b0d38293c34052aa0bdb5ab5f6b9fa6ee83ffd4c872", 2),
             ("8e5b71c2660029e0f0f78f70ded259061a31c735938a2e6df4580f8d324a1d97", 1125000000, 136, "4b44abb9946317992f2d5bc63072996cf273bcfd664a7e4050444e224aa31518", 2),
             ("47a1769effef767d40f5cf91e9754f8094463c19371b1e0f6af510d9ccb304bd", 1125000000, 137, "48ee959cb50a46ab10ed3877a569fcf0dfbe0593a1199f3d5e7e6e2616d439a8", 2),
             ("e79e5dd80eda8a5cc10437ea2dc4f2be82527c3635cb68aec054d84b73ea3025", 1125000000, 138, "09ddb063e6c181f4db9771c39e8809cd57c4411923e5ad8de36b8c131eb687e6", 2),
             ("c4f2df3b247289a33753b32541fa483a29ddf6ad4bf3b2135ed4c415bf0e0dc7", 1125000000, 139, "9e55798a85760144a77695b8d08f89c51ec9617ff247cbc13fd771cd227f447a", 2),
             ("ab27e3c31c27fa359de9d6542fa4fc631a64b6c06d750e2cf12de5068fad5186", 1125000000, 140, "c56502aefd96fe8aa9774290d8fad0c95af3c53a61513861c9047546eb5e5a05", 2),
             ("e49a69b900c9f21679fafe3a9249c4e05d3206ef2b39fc21eec206a0e7971fdb", 1125000000, 141, "f5843b7045dfb14b44fd2d609147bae12e06558cf348bcec0ec3d2c0458f6307", 2),
             ("ba2d45762d3214a42aebe7341cebf1550cd9be794c82444eca1abf61272c2dc2", 1125000000, 142, "e0ed19b0dff8334e0446c25413e50a428792e44edd16af77c9d1ea68aba2647d", 2),
             ("3ad4e14395a10c110ebe0973118d8decf204ad17671082c7183e86810bb87a8d", 1125000000, 143, "669ee41100c2e461bc4f824050e88a19acefbcad3170b86547cc9f7a4fa81454", 2),
             ("fd72a988299afee6ec3d94a38711291eb622cfcf22057b8ce92e33889283cf79", 1125000000, 144, "0b55a267a29782b03fd3bec4c3ff6be562b693375a8309d78cccd7aebe8db925", 2),
             ("d7f83ece672656352cb6ffbaf3613be0b5fdbbd6a911240e67ed3bed92f5b4e0", 1125000000, 145, "409caf519b3f94fac0c3c4049929c060d3642a89565be8a5c9e0cbb3fd3cb704", 2),
             ("25c844a182b27d4b067725a8d4f4b774f72696b967ae9ed417fd7364ada3f15f", 1125000000, 146, "ecf5ce0d7e224b1cd4eabdb247b2e9c3fdcdd3f6e1b68449793b2f06c0fb72d4", 2),
             ("cc53cf37ab24f1c3d7f3638c33683977bccaddf4fd318136d8621d5c442ed82c", 1125000000, 147, "17b745c67ba771f0f3c3d98c8fb3e6b33ee9df338cd8c705b2a9f0ce5dbab4fa", 2),
             ("350a1e59dae0fd07e213f14f7266780241b23327b24e36cb53955d19fea4401c", 1125000000, 148, "3ba95c3a06df280b3430a3ecd81849b21b7d041757916b8c6698979d154f757b", 2),
             ("7ba2a4fe187dd940f2fd886c152f1e2ca65ebaa14e2d35037ec6fc6eefdb03c0", 1125000000, 149, "c6a3ae3e484869ccd1740dbd3bd359f7f06c2e6ce03bbe852867ed6107a635c4", 2),
             ("233d75d42c96c6e65b84a4ae8ccad8f2e97b731ff3d3d4ff067880d12d432f25", 1125000000, 150, "9c09facf14bfc3c535b068dc7c333733dd308933028e101d3fefe5ba0219171a", 2),
             ("17e013530fa02cbb240446dbee49cdb7a1b158570a09a467de0d7b7cac063116", 1125000000, 151, "91af81f5572a160734ea5e8d1b991727fd8c9af2dcca0ff0620f117a76ec3892", 2),
             ("3240c77ecc170741c0a43e94922080c423c8376e49f61d848a70db63211534d5", 1125000000, 152, "bcaa287f813206d6ac0ca93892e778b653d199ee568c80940acb52e907201f30", 2),
             ("27a046a95691d929b3df6eb6c95aec13c6408892f6da81d606c70d10ce2d4c2d", 1125000000, 153, "e69f0e0dc40877c60609c82a71842bc590b823291d3e026d614a6f454dc454e1", 2),
             ("52df84595a9326f9d2c213aa9346d4e8f0d4abd3dd3e30c5eac39db346a115ad", 1125000000, 154, "3d111f0756f20000df266fbd55382ed77fe7b90305663d79110b02379ce27e31", 2),
             ("6aeced722156aa4c1c2dbe085c424bdd3fcf4d44578a8b4f475fcbb70cae11cf", 1125000000, 155, "d53e5fd61fa4f207075249a4bf5ffbeee8d95c7015fa1f5cfa12d15c6eb423c0", 2),
             ("25bb5aab9ebc7c777b5abf3050c7a8341ed86bc1b237ff09b0737f864f134f75", 1125000000, 156, "65e3ec4780ed710734c781eab87c29a6318e07528c9dd966f22c576551f78f37", 2),
             ("d7918cf650ba2d801c69eb2c302a3927833f1cc8fbdc88952463d48a6ed46aaf", 1125000000, 157, "197d03e82859eea0fe3a8131d7bb57c598489fa080413f848cbe57c6a541d1ee", 2),
             ("9bd0be2967fa364c988d1e3f578fe8f2d099ba15f034a908c0389749a29c6b03", 1125000000, 158, "e813789c96780235a256b1df6b1d8a6326d35b1622ba44a865b0be0171b6bffc", 2),
             ("a6e8ef50f8f5c861fc1c219aeb305c264aeb82893404ab24186c47512147965e", 1125000000, 159, "6e3571c1e1a58b7d54f7009b6fec6c3fe6d040f8912a963a2e05a9a8e3bdb43a", 2),
             ("f753d9f4c961b3a8595c97e31f522424e02526a8703bc81fda639cafc5316b12", 1125000000, 160, "900be99a2a42999841bfdc98c86bf30071d6df6f0151db08373f948b51aab23b", 2),
             ("c90bc97b594d44e0f434d12ef5dada633826774286f51b3f5b4055e052fca5a7", 1125000000, 161, "7d1d055881034994efd722c2f43730fb77786b473b7db2235ba62acc6a44901f", 2),
             ("dadb0684d7b971c8228ae7f2838f4572a0c255194d08b2aa2a1c1c88e623adc7", 1125000000, 162, "58998f3dbecfedc5aaebce5e7cfbe8cf89ec4fafda46f92592a9f7b2e8ffb2dc", 2),
             ("5348b876f5f480f0c50d45302c7de8e35a9cb40294fe9f022af7a3af551470dd", 1125000000, 163, "c6f3cc0a6e9d883f7aa2ecfc373e2a777048ada19af97edce63140cf09bef195", 2),
             ("c9600617656f269af30d05f4b7a84dba84f71f3cc220dc68038f50ccb8de545d", 1125000000, 164, "e8d31ab0a9a313d5a4a964e96128ba4ade67421eaa1d577c8d9fbdf636f97601", 2),
             ("c5688b62d2a779a968e29cff7d35aa1ba0b9419388fa5b06f84e90733056e062", 1125000000, 165, "f8f9b2470e825e1245ac8cb8357a8eb6722cd71e89154def8b7b20223b0f8a18", 2),
             ("bcf79d1a71699621bf4b9c88175a7bd89c8eb03533357f6d0c52e85cd0ffa003", 1125000000, 166, "cb6375ba4285a2f4bc7fb37b1fd955ffb7f341bdcd42a7bb4cd0658945a876fb", 2),
             ("e855ee19485a231f07070883f0d195570cf74f3d72bcef382aaaa11594edfe30", 1125000000, 167, "7fe9aa58f9142097bb56ae3a6ce2f96728e360cbfa3f1ffe5ffba4a198cf77c0", 2),
             ("0d29b804f622130f8724c7f217f879e7f4cda1aad05807191ef0f4087b045338", 1125000000, 168, "dc1b5bb04511fdb2368d11c58799ecca4e547dccd004ae271604d17045377f99", 2),
             ("ee3041396454c953bdb1bbea06223b3a14226830429b030298127c415888a16d", 1998500000, 20667, "5ac24be6fa4dfab7e0920592d912a74b05771923cc76aae6aa30ae8573993785", 1),
         ]},
}

# Two unsigned layout-A merges (no keeper box, every proof empty) mined on the public YOLO testnet, read
# once from the home node (GET /blockchain/transaction/byId), 10 Dec 2026: a merge of 150 liquidity fund
# boxes (a count above 127, so two VLQ bytes) and a merge of 3 treasury boxes. Per merge: the input box ids
# in order, joined into one string, and per output (value, script, creation height). TESTNET_TACC is the
# treasury accumulation script that merge's output 0 is at.
TESTNET_TACC = ("10140400040004000e20cae623c9ddaa122712f2d88f5e643e761d9102a427847f8e1e0ccbc04e88a5220502040005000580e1eb"
                "170402040205c0843d050005000e691005040004000e36100204a00b08cd0279be667ef9dcbbac55a06295ce870b07029bfcdb2d"
                "ce28d959f2815b16f81798ea02d192a39a8cc7a701730073011001020402d19683030193a38cc7b2a57300000193c2b2a5730100"
                "7473027303830108cdeeac93b1a57304040004000480bb02041401000500d804d601b2a5730000d602c2a7d603d9010363d801d6"
                "05db63087203ed91b17205730193b27205730200860273037304d604b2a4730500d1ec9593c272017202d804d605c17201d606b5"
                "a4d901066393c272067202d607b072067306d9010741639a8c720701c18c720702d608b1b57206d901086392c172087307ededed"
                "edededed9272059972079591720873089c7e997208730905730a730b92b0a5730cd901094163d802d60b8c720902d60c8c720901"
                "9593c2720b730d9a720cc1720b720c997207720593b1db6308a7730e93b1db63087201730f91a39a8cc7a7017310928cc7720101"
                "99a37311908cc7720101a3efe6c67201040e7312edededda720301720494c272047202da720301720192c17201b0a47313d90105"
                "4163d803d6078c720502d608c27207d6098c72050195ec9372087202937208c272049a7209c172077209")
REAL_UNSIGNED = {
    "469b6539b8378cdd744f5ff162fb267d975ee5d158f5d800411cfc2147053224": {
        "inputs": (
            "823bdb78862c1e6e08f5e1fde9a3f38492143964e60951c7d66ff13d1ce0c2c8534394b1b0e3d02c266ed83999ce74d236bb150c11800619d527a169626dfd9b"
            "e2f17448aeb8ba8ad536f6f04e143a65cd61f325b53a3c0273bf16f2980bc50134817acc4e6289086585157d3855b78690b8f8362cf9b68ef13a6bda4ff6acd8"
            "7672a93264e0227679b79c55d6b0819788529b638cb2c72f6ec75deb3e449122478936700253505a5cc16434e4f9562c64546e290dda8f8308444ed5d8090fe0"
            "2725618185e4ebad8509f76c87730d7bd5a86e33ca6a515ffb165ff7107324958c2f622c5f265fbc6e8c43ec5408a45f048cff43473b082883323ede11d38852"
            "98b39bfad15edef07aa4c9ad0cce69824c7b00627a66da7135ec84aa88e4b928a0fe55e8f2c5ca0d07580a71258c2a18a0e9d8807f64981daf7aabe69f3cd497"
            "f76af5bff017847f297bd0788eff5faf1171a9724a2a8e5481d39c779d96c60dc73c5efc30b1fefff188e6a686d8b24b5f12b49897960164e49ef0b29f25d31e"
            "8c538a5bd4ef7cae8345a2b9f1ffbb265f9fa32ab09ea2cfd3344c0502d0f9decdce2cc1fefcd88375ef8d6c1e5cb53bc719d4a915aa5f56ffb7daf50f14367f"
            "b2b508d391bfb91459e53fe3ceec57c38a4dbb44950fa94187a2886086c693887f72cd5c9923ef1ebc6796147ef1dfc42073c204feab996b020265bcef267eab"
            "9a032128dcab9df7efe325bdc6e7174aec9fb14f9a5f01780fd3f3bdf60d3dae85821948dbce63c865b713eb1ae12dc9da35d620624498339055e48c7d78afa5"
            "78c3774e8b586917d1654fd0bfae926829f2de60b094b11973cc01888bb7e3612fb7e73bf5cc93945f9a722f046c6b43f0ab75c63bdd4c0c85a447de219c692d"
            "4228f3bb67f4c13a413ee9f3556bee410cc87b9d4bad203369f4767f2217d99a62e467214b2016ae288a81f55da611b3689b658a34e2e01bbf1c3b0d6474acbc"
            "275a9c1108e2ba039d4b9d3cdd455597b64a9e10c5eb4ebded07e0497db4e552f4ec8e99998597fe2afa1f12b48802b0af8176339015f854df8616d96745c76a"
            "9147046fc322b1109cff35e6ddacbe0d4b4f2bb95a741a0fc22a365af2440c9833c6abbeb63b6a9033f93c1f3d8cd1753c3e6ba0fea34b316491346f9c9a0c6b"
            "70f2c99ea124d65b41f049f858e3d09b064d75f8cdfccf56157599a7bd0053611d4c51fbe337fffad09161578369336529d2f5b1f93c90c580c1835770d496ad"
            "b85fba7a32ccaa81f138d8c152a501949e1fbdd84b1f05d15ac4c20f8b38d4931871443c0e8982c561896a6eefe5bc792efece5abe7089d430ced35dc83807cd"
            "cfe35cfa7c05e131053f492298586472357f06a1332d2383cc1311aa155d2b26404c5a109fa3a48b711c4659a65b1a0860007875251d5bc744b25139eb210e5d"
            "c0be13c7b6165e4fb7c27bdbd3f37baeb4f084473fd740fa7040d117518ef28312c353d8c8be41fc4a27b68e918435b6ce09ece2dc9d1ed52caf6ef0ac9bcbd9"
            "2c586fc766148fb353344d46c6aeb2a7127bfcd2a3aeee40031e1bf9fac618c13fa955b5edcc14891a781bf0bb4702785b44ee0a7135ecabee62d0aa80cd4a49"
            "c64fc9e80707d07e2a2a9d53fa0abed008b145a3c2f8821db1c0ad50deb30b8bdf018dad62899e415eaccab21f0f98246ce617488e0e95f3983b4ca72e4c8eb4"
            "725e8df2588ae0ad4b5f82da07b750e2471fc479043e5d58b2feabb6664f941b7756bb88645798777b5c3b889807ffb9660469fd740684dd95ac5e301023a48c"
            "949049885cc527e5bc0055239c8ae978670c0e44f08a18541d52ad5b5ec95c2d663e88b6c64e79ea08deebf41a92cf61d130fa969f2e036f2ecf3f941ae65df1"
            "6faa6c1cc1d1c55a35ea7ec7affac1a16832467f2bbbd8661ef9fbc8ada616e54e17507742a26dadab5632de0e2e34e4a3e3af4396f9104add3520402528fe1c"
            "3318b1833f2867afc6807a6d62c3684a5f23ce0e0d13cf9fe69df1d469c42bdf10decbfaa97cffcb9d546ed9bc7b2bed6b4453bc40f653e53558aa7ee97f2a29"
            "a53a29451baa6c397cad86bc6bec61053517273fec5194f243f87a568490f76766df41660581b143f05c0491af6ec17c51111d9e69d3e95ca6ea196eaf213f49"
            "5901e453ef65d2429ec8fb3089d69ed8b7746b5a525bbfabcf7005cfeb24b0779a6dea755987f2d6e9729679064d5d61cf0e154c81a059c71d138d221a291683"
            "13d0fdc8c30bc0cc357fd4c913ce0a05d7bf360a4c136027396f7414b10f44a3aaa9bbccedc8ba8d3e33bcacd753647233f0b70a63b0d6b9323d563c8fb7da8e"
            "7aeb62b6de4b4e6b19f2d6621191e83cebf3a9752bd1c3e24eb83272c8c812705f30e41202b039b8a5a90b935e16986158f30cb414cf13d944c041ffd8ed0516"
            "a23f37757781ca2f796c255006289a51b3b4c45ba17f130a1c844a1dd4a94e7573fcd2cc5b75190dae1ff785f3dcc56e2eb5d3bbdbb631a141e7aa6ebb0f7b76"
            "be956567d301f9380cc06fbd78d2f61a8d9df6fb9d0f91a99e63772c3be8011b9deb8123ad2c9607e2e3989168da7130add5a4040525b5af5581e3dbfb8ddcbb"
            "c8bbc4bcea2f93c06741d8b6156b7a06576e9b37cf2daa50150be2a0f8c8d863c9299070595d080be8ca1fc25e6b96fb6b76ccf2f4c12f27278e8602e6bdae65"
            "8a70957aff93be16656d0b1d320272b23a6540266f5329a916524a13f02f172a0edcc8cc3c0dbfae3e935cbd1572a6be8d0c8294022e76626f3c038d20c63f91"
            "20b5af8d3360bf82dfe7a152d748d33062657985fb66f1ca990e12d9b561c38e7d3a2244146bf5f53d50ec91dc1227c8f09c25cb46c9247746e81355bc39c527"
            "071e35036e6e7e06f4e1ee3c746175c8e891caa445295a1ff20f11680e75b0e43b035c87c0a98adb93cd1a49aa7fdf4bcd9a8b4ab9a5d65bc1ab5730442869bc"
            "5c4e5ec4181789248d47a7a6168ce9ab6fa46cb8e60cad8d350a0231e2665667c263cdb43e93e691cb0bdad4945afbd08faaed0108c0862f1623c01d43239ed7"
            "10ba26fbc0595d363a206aac74da35dc8a2ed2c898877fbaaed2e1f4dd9c39bac6fe04e7c8b29fc45886c784781a2a1d702efd2de93c1e5419c0167e646ba274"
            "2996cb302e2d527727283a960300d8d632a31c89f1966090e7db5230567ee819fe38b10749c065879a88d81fd205d89f07122bc4c923c11df45001300599dc8f"
            "1805a9cc686cb9e662aa010af00f556e78c9cbd889f98ea55980580719623f810d26b4d6bdbb15b6de386f4f101a2a5ef15f1ca5645d0d92b02e4b09d617582d"
            "9c3673d7560d66070d9db1195e015bff0fb370a96365b6f73be60c4aa7cd3874b5efb72053e09614f1ada71fa6b780e58b7abd74bd425e5d7bece611d2d718f2"
            "d3b6e991ffc4d015d9950ad628d33a46a99c623794b4d9ce2d13529478b3c84cd4b76e919719fb557eb9e95a6b7b148440127ee2ca054417676a406987471f66"
            "0372b5deaf1682518f20777d114923861d6426881cb09bb1930351c7292be30cb930b8cbc6391d2341e788d471a2d45f9045ff605672bc42ede51848e87e4020"
            "5ecfb3003dde9fb5aa6fbbda1d9c594e2ecb149830425748e7fe0b6959d8f5baea26f6171b131ae377850656373b24270f74d46078ad033cdd207f61275dd997"
            "a495ae5b6a44076fbe601b75283b4f621f2d65d2a73b5572bc10eed013e94acb8684ee87b673069de32c747fe089d6699e18c716e761ed6cc10a42c8e4f3fb35"
            "7804b9b68f367e625ef86d87ca9ac53a5baa303365112ee4dc019d284ef6ce0776de0c8b547cece223aa891e085b396fb1ab9d9e304cb51b5df772dd9083c139"
            "ea9939c2ede348d4885ef64085635f7ff0c35ff108354ac05ffa564c5b278889e3a74f624490bd5bab9dff0ac45237cdcbc7779c1fbbb4e183e48cc1d01cb748"
            "1c80c91e4a02650f2eea866f4267f77039d2ba31369ad25cc48f9df5e1a621643ddc6f3bfd829f689544944bbbdcc22940d5fbc73ce6e7dd72b50465fea8b603"
            "4aafeb068607593e06a51843cf04d34e013bb34f3b36dd7e6a4d208e3110a7d897442741d310886fcc651183116ce845b0b6a3d10d563e4858f87bb0c778b93c"
            "ef1bd96da0baf041810337527a1a803601e393d0c1d800dbcac5095f2e154992e6b925b134a4b679713789a57d279c30620f1f1a71108d022f62aa7fe9343f81"
            "05efae4ff1fad227f5e43ed4881231fd4d5afda0fb3fbafa15ca07e73c2418895dc14ce469f73c8d4429abc5cafee255a2aba8d6ea7b3009379326b8b45e2ea4"
            "dd8fee288dbd41406053aeeaf6f65fef54d95aa36ec51b8bf9e28fa7aedb1aa2f49fbd2b247606288c287754d7419e935e161750d387003bb55f72586efed2d1"
            "0933d59cbb3e12e0154b2957419a6810d6f47d9aee1fae4e5905cb13b1943fc3198e1fddbca3591687911b823228569a3c59d579f750fb05eb80a6f7b14cf32f"
            "08e1e3787f7461a27db0f5b9e4899e6ba9987cc1244463c2481e0d3312ebebb34879f10e06fe8c15f979bf04ef2a7e97af83b393dc9e7575c53df7a7cd036596"
            "2a08d59d317e877240d67c98717e2a321a7d9d906e051a27b41df2e0b23390c357fb15e34b392a5f5fb515aa16239eeccc94c0698c608616a39eb5504817ffbf"
            "36cf7957aacba72703a406f0900f5334bc52de2a309ba46db2c83def8b49d916e8b3de250db8775284ee469d0daf965a00b421ff5dd88a178c52c176402db1fa"
            "7001ac4eaceec24e38dd60fb1feed6ff400d555c37937cd818b72af51e05596d0aa37a0a30d7045b7e2b88ec9a5f6d13cea59a323b0eed4c3b6173015e721152"
            "4da759d26e4f7d2f6ceb30ff4f7f11eba924658c2680083a7a5ea9083d5124447c87b5ce9b79ff8d7531471d41b3d319415d61030314402cc0f63903eed4cfb0"
            "61320b67b8ca25d4cbac951fb8a9e6d55b8446a1e165c3afe64380fcda0c2491f7f287deec8d6119e9e3d91dc4817af02a665c10e3382a6b3748040b8a296061"
            "a0ca8d6dc513e3fac962e1c25f5930c4d8a53e06b42ca6980540f2c525047f7d8b96348120585cbb3abcc2734c790cb2bf7f4159783b55ed5debfe2035ee657a"
            "c184df397783f85c7f34e3ee4c4e906a7a76ca1af39bbd823c7dfd831f041d10eed4fa35ce685fbf24dfba50313284e59d9d19ee81236598f0f75e8944118f27"
            "dafb615195bccebe2d35bbdbd141429bf2a4290fea0119fdca479c34dc1423c28599662d3ba792598860675427bf51b4b3c239277d1111bf867c6bdf20490777"
            "d71c287020e0712cae4be238325edffa2fda33611863c0b456f1eff21be9662711cad5e5705e369e025265e9177b1266714bfa50810a9cdfe59ad84c8208b8e3"
            "e9922f29736f5448b29d4b9265eaaeadb10bcdcdbb64d0b386747e8437af8abf54c1a924373d71594067256f1ad69fa0fd7421891f8309257131339230542e91"
            "aac52eeca138dec88977027dd78ac5b9eba6de91bf54de953302824f0be9be72f2b52f46ed6c3f2850b8f21a8a8210d8018fc57f837ce1f7b0bfdec3b98749a0"
            "f5215b60d5f2effb03d6b33d51a21820700681551cfeaf22cc0142625695aa19bf168f87a571cfda5a9a0d136462044475f8f13bbcce2f99fc134d980108eb91"
            "b338ec0acce1c5e9fe6fa637a68111c8613b5d8e0abbbf3a5a3ce53a9d9dd0c2b2edcc157c59f79059f36d567fc87094dcde42253f63a44c689232b9262dae92"
            "160280a37088aab537f8ac2e588aebdb4e43cbfa0a55ffae714da50b2bad6143a00acc9464cbc0e58668368fcd30bf077f02abdbb098196950f83a98b519a641"
            "618068f205b3b07eccfad18a9f09f05274f57629ce01b376cc2a5f8d798d51ee4cb188aee42ecf1bb088ba3946004fc6365a8c7c96f84a6c6d0186edbdc960ad"
            "6772f814f31e7ea35c18e4d1f009e1d94d11a1c1c209621e398cefc22a8208069d99bbafd609f99d0a6e88ac93229b00c6f94750ab046e657efa3c9b8ae50215"
            "316b7b52bbfead8965bcfe0b9012e49647a7fe20644483cc77026ac415b4c97506fb1e5be4445b0bdf5da8490283c9be658bf98a7a5bc53e3e924a8657b574fd"
            "0463a1e2724eb3732a769f634db1f997b8549e74888414ff4c1dd4bb063bd59543978632c72f00448a63579afd3998841551402f89e318f767812c87d0d18c69"
            "c5be24eed0d085bb4de28089a90080ab2b3734c5c3181cfa19dd01be98e2637f823810812f7b6442f65f3c9598665e31e6d549ccd17037f5a7c2afa6deb88a0d"
            "601c6319f64fe339a67f81927c0eca0a8f11d76f3e6966433b2371419ba7b1bb551b8ffee71395db7689f289d2cd8f0a13492a019a64f02f44872bd8fe18bc6a"
            "45ae8d67deb9b3cbfd99a01b33c07838fe69dcf860ea91b732d074b185407ff51ce04e61a8c405d4b30fb85071c8219cd7dba995f803b26ae2fefbc7ffc01610"
            "765a6e390900b43cb27af91a11981a5a15f6518af42a79e3b91e858f958d7f2e620c8a16d0c21e440ec4cd4fa784cc9947b3071569a5375628cc35cf3186b386"
            "ab928bfd3be0f742b862eb9923e88aef8e4090f9a9419da1320d80df29e2b389ce0eb5cf3fe1e01332d039f54591bcb702fa444253eece24a1959b7f3cde1764"
            "5371301462a80515a1be3e34e209789ca12dea35f63edcb547f150a174f85fe2d0e9bf493a802278cf161a937bbd36e74aad97da652c078cbf0d76ef5d7cdea1"),
        "outputs": [(168749000000, TESTNET_LACC, 20676), (1000000, kp.MINER_FEE_TREE, 20676)]},
    "fdf9cea5d893e48ff7cc40c16316882736bab3692e18fe0f9c6c2e6d57353de2": {
        "inputs": (
            "c49b5b544ae9e9485e3f92ab820d402241affc4aae67cde52f5cb6aff25064638249838bb94094d3a1e14964324e02c008634e9113baa3ab4932927c0908a663"
            "37c769e75188790cfd497dbe2ec58515d45cb3eb1eba41fda39f58492974aa25"),
        "outputs": [(4499000000, TESTNET_TACC, 20214), (1000000, kp.MINER_FEE_TREE, 20214)]},
}

# Reference vectors read from sigma-rust 0.28 on disk (~/.cargo/registry/src/index.crates.io-1949cf8c6b5b557f/):
# ergo-lib-0.28.0/src/wallet/mnemonic.rs (to_seed), mnemonic_generator.rs (the Trezor vectors, passphrase
# "TREZOR"), ext_secret_key.rs (BIP32 vectors 1 and 2, the Ergo node vector, the Ergo issue 1627 vector and
# the appkit vector).
SEED_VECTORS = [   # mnemonic.rs: phrases of no BIP39 length, so to_seed alone
    ("change me do not use me change me do not use me", "",
     "c5b2537b52b27b903b34c423783ced17c489e4385ec6d49d6a19a7f892ecd3917db36675de36bcbe3b8dbc6f803877f4155bdf83482ca5f0fc4282a61ac842a3"),
    ("change me do not use me change me do not use me", "password123",
     "dfe3088b88e2eb8588482e8c56d9cde497c4e1f63fd29b480cbb0ed0227331d51301cfc2d461acce642868ecb618a37b4fd75d48dc6189674c55fbafd807d69c"),
]
TREZOR_VECTORS = [   # mnemonic_generator.rs test_trezor_vectors: (entropy, phrase, seed with passphrase "TREZOR")
    ("00000000000000000000000000000000",
     "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about",
     "c55257c360c07c72029aebc1b53c05ed0362ada38ead3e3e9efa3708e53495531f09a6987599d18264c1e1c92f2cf141630c7a3c4ab7c81b2f001698e7463b04"),
    ("ffffffffffffffffffffffffffffffff",
     "zoo zoo zoo zoo zoo zoo zoo zoo zoo zoo zoo wrong",
     "ac27495480225222079d7be181583751e86f571027b0497b5b5d11218e0a8a13332572917f0f8e5a589620c6f15b11c61dee327651a14c34e18231052e48c069"),
    ("808080808080808080808080808080808080808080808080",
     "letter advice cage absurd amount doctor acoustic avoid letter advice cage absurd amount doctor acoustic avoid letter always",
     "107d7c02a5aa6f38c58083ff74f04c607c2d2c0ecc55501dadd72d025b751bc27fe913ffb796f841c49b1d33b610cf0e91d3aa239027f5e99fe4ce9e5088cd65"),
    ("0000000000000000000000000000000000000000000000000000000000000000",
     "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon "
     "abandon abandon abandon abandon abandon abandon abandon abandon abandon art",
     "bda85446c68413707090a52022edd26a1c9462295029f2e60cd7c4f2bbd3097170af7a4d73245cafa9c3cca8d561a7c3de6f5d4a10be8ed2a5e608d68f92fcc8"),
    ("68a79eaca2324873eacc50cb9c6eca8cc68ea5d936f98787c60c7ebc74e6ce7c",
     "hamster diagram private dutch cause delay private meat slide toddler razor book happy fancy gospel tennis maple "
     "dilemma loan word shrug inflict delay length",
     "64c87cde7e12ecf6704ab95bb1408bef047c22db4cc7491c4271d170a1b213d20b385bc1588d9c7b38f1b39d415665b8a9030c9ec653d75e65f847d8fc1fc440"),
]
BIP32_VECTORS = [   # ext_secret_key.rs bip32_test_vector1 and 2: master key, chain code, then (index, hardened, key)
    ("e8f32e723decf4051aefac8e2c93c9c5b214313817cdb01a1494b917c8436b35",
     "873dff81c02f525623fd1fe5167eac3a55a049de3d314bb42ee227ffed37d508",
     [(0, True, "edb2e14f9ee77d26dd93b4ecede8d16ed408ce149b6cd80b0715a2d911a0afea"),
      (1, False, "3c6cb8d0f6a264c91ea8b5030fadaa8e538b020f0a387421a12de9319dc93368"),
      (2, True, "cbce0d719ecf7431d88e6a89fa1483e02e35092af60c042b1df2ff59fa424dca"),
      (2, False, "0f479245fb19a38a1954c5c7c0ebab2f9bdfd96a17563ef28a6a4b1a2a764ef4"),
      (1000000000, False, "471b76e389e528d6de6d816857e012c5455051cad6660850e58372a6c3e6e7c8")]),
    ("4b03d6fc340455b363f51020ad3ecca4f0850280cf436c70c727923f6db46c3e",
     "60499f801b896d83179a4374aeb7822aaeaceaa0db1f85ee3e904c4defbd9689",
     [(0, False, "abe74a98f6c7eabee0428f53798f0ab8aa1bd37873999041703c742f15ac7e1e"),
      (2147483647, True, "877c779ad9687164e9c2f4f0f4ff0340814392330693ce95a58fe18fd52e6e93"),
      (1, False, "704addf544a06e5ee4bea37098463c23613da32020d604506da8c0518e1da4b7"),
      (2147483646, True, "f1c7c871a54a804afe328b4c83a1c33b8e5ff48f5087273f04efa83b247d6a2d"),
      (2, False, "bb7d39bdb83ecf58f2fd82b6d918341cbef428661ef01ab97c28a4842125ac23")]),
]


def real_tx(n):
    """Real merge n as signed: inputs with their proofs, outputs."""
    m = REAL_MERGES[n]
    last = len(m["inputs"]) - 1
    return {"inputs": [{"boxId": i[0], "spendingProof": {"proofBytes": m["proof"] if k == last else "", "extension": {}}}
                       for k, i in enumerate(m["inputs"])],
            "dataInputs": [],
            "outputs": [kp.out_box(v, t, m["height"]) for v, t in zip(m["outs"], (TESTNET_LACC, TESTNET_KEEPER,
                                                                                    kp.MINER_FEE_TREE))]}


def real_boxes(n):
    """Real merge n's input boxes, as the node gave them."""
    m = REAL_MERGES[n]
    last = len(m["inputs"]) - 1
    return [{"boxId": b, "value": v, "ergoTree": TESTNET_KEEPER if k == last else TESTNET_LACC, "creationHeight": ch,
             "assets": [], "additionalRegisters": {}, "transactionId": t, "index": ix}
            for k, (b, v, ch, t, ix) in enumerate(m["inputs"])]


def tpub(k):
    return bytes.fromhex(THROWAWAY[k][1][6:])


def taddr(k, prefix=0x11):
    """Throwaway k's address with the testnet prefix (network 16 + type 1)."""
    return kp.p2pk_address(prefix, tpub(k))


def tsecret(k, password=""):
    return kp.eip3_secret(kp.bip39_seed(THROWAWAY[k][0], password))


def env_file(text, mode=0o600, name="keeper.env"):
    d = tempfile.mkdtemp(dir=_STATE_ROOT)
    p = os.path.join(d, name)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(p, mode)
    return p


def env_of(k, mode=0o600, **extra):
    """A phrase file holding throwaway k, with any extra KEY=value lines."""
    return env_file("\n".join([f'KEEPER_MNEMONIC="{THROWAWAY[k][0]}"'] + [f"{x}={v}" for x, v in extra.items()]) + "\n",
                    mode)


def leaks(text, phrase):
    """True when the text holds the phrase or any three of its words in a row."""
    w = phrase.split()
    return phrase in text or any(" ".join(w[i:i + 3]) in text for i in range(len(w) - 2))


class PhraseCrypto(unittest.TestCase):
    """Derivation, serialisation, proofs: against the reference's own vectors, an independent
    wallet (appkit) and real signed merges from the testnet. No node."""

    def test_word_list_is_the_reference_copy(self):
        self.assertEqual(len(kp.BIP39_WORDS), 2048)
        self.assertEqual(len(set(kp.BIP39_WORDS)), 2048)
        # sha256 of ergo-lib-0.28.0/src/wallet/wordlist/english.txt, one word per line
        self.assertEqual(hashlib.sha256(("\n".join(kp.BIP39_WORDS) + "\n").encode()).hexdigest(),
                         "2f5eed53a4727b4bf8880d8f3f199efc90e58503646d9ff8eff3a2ed3b24dbda")
        self.assertEqual(kp.BIP39_INDEX["abandon"], 0)
        self.assertEqual(kp.BIP39_INDEX["zoo"], 2047)

    def test_seed_and_checksum_against_the_reference_vectors(self):
        for phrase, pw, seed in SEED_VECTORS:
            self.assertEqual(kp.bip39_seed(phrase, pw).hex(), seed)
        for entropy, phrase, seed in TREZOR_VECTORS:
            kp.check_phrase(phrase, "F")                                  # a valid word list and checksum
            self.assertEqual(kp.bip39_seed(phrase, "TREZOR").hex(), seed)
            # the entropy is what the words carry, ahead of the checksum bits
            bits = 0
            for w in phrase.split():
                bits = bits << 11 | kp.BIP39_INDEX[w]
            cs = len(phrase.split()) * 11 // 33
            self.assertEqual((bits >> cs).to_bytes(cs * 4, "big").hex(), entropy)
        # one word changed in a vector: the checksum fails
        words = TREZOR_VECTORS[0][1].split()
        with self.assertRaisesRegex(kp.Fail, "fails the BIP39 checksum"):
            kp.check_phrase(" ".join(words[:-1] + ["abandon"]), "F")

    def test_bip32_against_the_reference_vectors(self):
        for key, chain, steps in BIP32_VECTORS:
            k, c = int(key, 16), bytes.fromhex(chain)
            for index, hardened, want in steps:
                k, c = kp.bip32_child(k, c, index, hardened)
                self.assertEqual(k.to_bytes(32, "big").hex(), want, (index, hardened))
        # ext_secret_key.rs ergo_node_key_tree_derivation_from_seed: keys as base58 of their 32 bytes
        k, c = kp.bip32_master(kp.bip39_seed("edge talent poet tortoise trumpet dose", ""))
        self.assertEqual(kp.b58encode(k.to_bytes(32, "big")), "4rEDKLd17LX4xNR8ss4ithdqFRc3iFnTiTtQbanWJbCT")
        for index, hardened, want in ((1, False, "CLdMMHxNtiPzDnWrVuZQr22VyUx8deUG7vMqMNW7as7M"),
                                      (2, False, "9icjp3TuTpRaTn6JK6AHw2nVJQaUnwmkXVdBdQSS98xD"),
                                      (2, True, "DWMp3L9JZiywxSb5gSjc5dYxPwEZ6KkmasNiHD6VRcpJ")):
            k, c = kp.bip32_child(k, c, index, hardened)
            self.assertEqual(kp.b58encode(k.to_bytes(32, "big")), want)

    def test_first_address_is_the_corrected_derivation(self):
        # ext_secret_key.rs ergo_wallet_incorrect_bip32_derivation: the old ergo-wallet (issue 1627) gave
        # 9ewv8sxJ1jfr6j3WUSbGPMTVx3TZgcJKdnjKCbJWhiJp5U62uhP for this phrase; the corrected derivation, which
        # sigma-rust and today's wallets use, gives 9eYMpbGg... (mainnet prefix: network 0 + type 1)
        phrase = "race relax argue hair sorry riot there spirit ready fetch food hedgehog hybrid mobile pretty"
        kp.check_phrase(phrase, "F")
        pub = kp.ec_bytes(kp.ec_mul(kp.eip3_secret(kp.bip39_seed(phrase, ""))))
        self.assertEqual(kp.p2pk_address(0x01, pub), "9eYMpbGgBf42bCcnB2nG3wQdqPzpCCw5eB1YaWUUen9uCaW3wwm")
        self.assertNotEqual(kp.address_key("9ewv8sxJ1jfr6j3WUSbGPMTVx3TZgcJKdnjKCbJWhiJp5U62uhP")[1], pub)
        # ext_secret_key.rs appkit_test_vector: addresses 0 and 1 of one phrase
        phrase = "slow silly start wash bundle suffer bulb ancient height spin express remind today effort helmet"
        seed = kp.bip39_seed(phrase, "")
        self.assertEqual(kp.p2pk_address(0x01, kp.ec_bytes(kp.ec_mul(kp.eip3_secret(seed)))),
                         "9eatpGQdYNjTi5ZZLK7Bo7C3ms6oECPnxbQTRn6sDcBNLMYSCa8")
        k, c = kp.bip32_master(seed)
        for index, hardened in kp.EIP3_PATH[:-1] + ((1, False),):
            k, c = kp.bip32_child(k, c, index, hardened)
        self.assertEqual(kp.p2pk_address(0x01, kp.ec_bytes(kp.ec_mul(k))), "9iBhwkjzUAVBkdxWvKmk7ab7nFgZRFbGpXA9gP6TAoakFnLNomk")
        self.assertEqual(kp.EIP3_PATH, ((44, True), (429, True), (0, True), (0, False), (0, False)))

    def test_derivation_matches_an_independent_wallet(self):
        self.assertEqual(len({p for p, _ in THROWAWAY}), 3)
        for phrase, tree in THROWAWAY:
            kp.check_phrase(phrase, "F")
            self.assertEqual(kp.p2pk_tree(kp.ec_bytes(kp.ec_mul(kp.eip3_secret(kp.bip39_seed(phrase, ""))))), tree)

    def test_addresses_on_real_chain_data(self):
        pub = bytes.fromhex(TESTNET_KEEPER[6:])
        self.assertEqual(kp.address_key(TESTNET_KEEPER_ADDRESS), (0x11, pub))   # testnet: network 16 + type 1
        self.assertEqual(kp.p2pk_address(0x11, pub), TESTNET_KEEPER_ADDRESS)
        broken = TESTNET_KEEPER_ADDRESS[:-1] + ("a" if TESTNET_KEEPER_ADDRESS[-1] != "a" else "b")
        self.assertIsNone(kp.address_key(broken))                                # checksum
        self.assertIsNone(kp.address_key(kp.p2pk_address(0x13, pub)))           # type 3 (P2S): not a plain key
        self.assertIsNone(kp.address_key(TESTNET_KEEPER_ADDRESS + "1"))
        self.assertIsNone(kp.address_key("0OIl"))                               # not base58
        self.assertIsNone(kp.address_key(None))
        self.assertIsNone(kp.ec_point(b"\x02" + b"\xff" * 32))                  # x above the field prime
        self.assertIsNone(kp.ec_point(bytes(33)))                               # the point at infinity is no key
        self.assertEqual(kp.ec_point(bytes.fromhex(KEEPER[6:])), kp.SECP_G)    # k = 1
        self.assertEqual(kp.ec_bytes(kp.ec_mul(1)).hex(), KEEPER[6:])

    def test_serialiser_gives_the_ids_of_real_merges(self):
        for n, m in REAL_MERGES.items():
            tx = real_tx(n)
            self.assertEqual(kp.b2b(kp.tx_bytes_to_sign(tx)).hex(), m["id"], n)
            # the same transaction as the tool builds it (inputs with only an extension) has the same bytes
            built = dict(tx, inputs=[{"boxId": i["boxId"], "extension": {}} for i in tx["inputs"]])
            self.assertEqual(kp.tx_bytes_to_sign(built), kp.tx_bytes_to_sign(tx))
        # what this tool never builds is refused, not serialised wrongly
        tx = real_tx(3)
        for bad in (lambda t: t["inputs"][0]["spendingProof"].update(extension={"1": "0402"}),
                    lambda t: t["outputs"][0].update(assets=[{"tokenId": "55" * 32, "amount": 1}]),
                    lambda t: t["outputs"][1].update(additionalRegisters={"R4": "0e0100"}),
                    lambda t: t["outputs"][2].update(value=0)):
            t = copy.deepcopy(tx)
            bad(t)
            with self.assertRaises(kp.Fail):
                kp.tx_bytes_to_sign(t)

    def test_real_inputs_pass_the_tool_s_own_checks(self):
        for n, m in REAL_MERGES.items():
            boxes, tx = real_boxes(n), real_tx(n)
            for b in boxes:
                kp.check_raw(b, raw_of(b).hex())        # the box as the node holds it hashes to its id
            built = dict(tx, inputs=[{"boxId": i["boxId"], "extension": {}} for i in tx["inputs"]])
            fig = kp.audit(built, boxes, TESTNET_LACC)
            self.assertEqual((fig["boxes"], fig["fee"], fig["keeper_id"]), (len(boxes) - 1, MIN_FEE, boxes[-1]["boxId"]))
            kp.same_transaction(built, tx)

    def test_verifier_accepts_appkit_proofs_and_rejects_changes(self):
        pub = bytes.fromhex(TESTNET_KEEPER[6:])
        for n, m in REAL_MERGES.items():
            msg = kp.tx_bytes_to_sign(real_tx(n))
            self.assertTrue(kp.schnorr_verify(pub, msg, bytes.fromhex(m["proof"])), n)
        msg, proof = kp.tx_bytes_to_sign(real_tx(3)), bytes.fromhex(REAL_MERGES[3]["proof"])
        self.assertEqual(len(proof), kp.P2PK_PROOF_BYTES)
        for pos in range(len(proof)):                  # one bit flipped anywhere in the proof
            bad = proof[:pos] + bytes([proof[pos] ^ 1]) + proof[pos + 1:]
            self.assertFalse(kp.schnorr_verify(pub, msg, bad), pos)
        for pos in (0, 1, 33, len(msg) // 2, len(msg) - 1):    # one bit flipped in the message
            bad = msg[:pos] + bytes([msg[pos] ^ 0x80]) + msg[pos + 1:]
            self.assertFalse(kp.schnorr_verify(pub, bad, proof), pos)
        self.assertFalse(kp.schnorr_verify(pub, msg + b"\x00", proof))
        self.assertFalse(kp.schnorr_verify(tpub(0), msg, proof))                 # another key
        self.assertFalse(kp.schnorr_verify(pub, msg, proof[:-1]))
        self.assertFalse(kp.schnorr_verify(pub, msg, proof + b"\x00"))
        self.assertFalse(kp.schnorr_verify(pub, msg, b""))
        self.assertFalse(kp.schnorr_verify(pub, msg, proof[:24] + kp.SECP_N.to_bytes(32, "big")))   # z = n is refused
        self.assertFalse(kp.schnorr_verify(bytes(33), msg, proof))
        # another merge's message: rejected
        self.assertFalse(kp.schnorr_verify(pub, kp.tx_bytes_to_sign(real_tx(2)), proof))

    def test_sign_and_verify(self):
        w, pub = tsecret(0), tpub(0)
        self.assertEqual(kp.ec_bytes(kp.ec_mul(w)), pub)
        msg = kp.tx_bytes_to_sign(real_tx(3))
        p1, p2 = kp.schnorr_sign(w, pub, msg), kp.schnorr_sign(w, pub, msg)
        self.assertEqual((len(p1), len(p2)), (56, 56))
        self.assertNotEqual(p1, p2)                    # a fresh nonce each time
        self.assertNotEqual(p1[:24], p2[:24])
        for p in (p1, p2):
            self.assertTrue(kp.schnorr_verify(pub, msg, p))
            self.assertFalse(kp.schnorr_verify(tpub(1), msg, p))                 # the wrong key
            self.assertFalse(kp.schnorr_verify(bytes.fromhex(TESTNET_KEEPER[6:]), msg, p))
            self.assertFalse(kp.schnorr_verify(pub, msg[:-1] + bytes([msg[-1] ^ 1]), p))
        with self.assertRaisesRegex(kp.Fail, "does not belong to the public key"):
            kp.schnorr_sign(tsecret(1), pub, msg)
        # the signature the verifier accepts is the one for this message only
        self.assertFalse(kp.schnorr_verify(pub, kp.tx_bytes_to_sign(real_tx(1)), p1))

    def test_the_nonce_comes_from_the_operating_system(self):
        w, pub, msg = tsecret(0), tpub(0), b"message"
        asked = []

        def fixed(n):
            asked.append(n)
            return b"\x07" * n
        saved = kp.secrets.token_bytes
        self.addCleanup(setattr, kp.secrets, "token_bytes", saved)
        kp.secrets.token_bytes = fixed
        # with the operating system's randomness held still, the proof does not change: nothing else
        # (no clock, no counter) goes into the nonce
        p1, p2 = kp.schnorr_sign(w, pub, msg), kp.schnorr_sign(w, pub, msg)
        self.assertEqual(p1, p2)
        self.assertEqual(asked, [64, 64])
        self.assertTrue(kp.schnorr_verify(pub, msg, p1))
        # the key and the message are mixed in: the same randomness gives another nonce for another message
        self.assertNotEqual(kp.schnorr_sign(w, pub, b"other")[:24], p1[:24])
        kp.secrets.token_bytes = saved
        self.assertNotEqual(kp.schnorr_sign(w, pub, msg), p1)

    def test_the_nonce_is_bound_to_the_message_and_the_key(self):
        # with the operating system's randomness held still, the nonce r = z - e w (mod n) read back from
        # each proof differs between two messages and between two keys
        saved = kp.secrets.token_bytes
        self.addCleanup(setattr, kp.secrets, "token_bytes", saved)
        kp.secrets.token_bytes = lambda n: b"\x07" * n

        def nonce(k, msg):
            w, pub = tsecret(k), tpub(k)
            p = kp.schnorr_sign(w, pub, msg)
            e, z = int.from_bytes(p[:24], "big"), int.from_bytes(p[24:], "big")
            r = (z - e * w) % kp.SECP_N
            self.assertEqual(kp.fs_challenge(pub, kp.ec_bytes(kp.ec_mul(r)), msg), p[:24])   # r read back right
            return r
        m1, m2 = kp.tx_bytes_to_sign(real_tx(3)), kp.tx_bytes_to_sign(real_tx(2))
        r01, r02, r11 = nonce(0, m1), nonce(0, m2), nonce(1, m1)
        self.assertNotEqual(r01, r02)
        self.assertNotEqual(r01, r11)
        self.assertEqual(nonce(0, m1), r01)

    def test_secret_multiplication_is_the_same_point_over_a_fixed_loop(self):
        n = kp.SECP_N
        rnd = random.Random(20261210)
        ks = [0, 1, 2, 3, n - 1, n - 2, n, n + 1, 2 ** 256 - 1, 2 ** 255, n // 2]
        ks += [2 ** b for b in range(0, 256, 17)] + [2 ** b - 1 for b in range(1, 40)] + [rnd.randrange(1, 2 ** 24)
                                                                                          for _ in range(20)]
        ks += [rnd.randrange(1, n) for _ in range(200)]
        for k in ks:
            self.assertEqual(kp.ec_mul_secret(k), kp.ec_mul(k), k)
        # the double-and-add runs over 257 bits for a 1-bit scalar and for a 256-bit one: count the doublings
        saved = kp.ec_add
        self.addCleanup(setattr, kp, "ec_add", saved)
        counts = {}
        for k in (1, 2, 2 ** 255 + 12345, n - 1, 0):
            seen = [0]

            def counting(p, q, seen=seen):
                if p is not None and p is q:
                    seen[0] += 1
                return saved(p, q)
            kp.ec_add = counting
            kp.ec_mul_secret(k)
            counts[k] = seen[0]
        kp.ec_add = saved
        self.assertEqual(set(counts.values()), {257}, counts)
        # every multiplication of a secret goes through it: with ec_mul unusable, the phrase still gives its key
        # and a proof is made (the verifier, on public values only, still uses ec_mul)
        saved_mul = kp.ec_mul
        self.addCleanup(setattr, kp, "ec_mul", saved_mul)
        kp.ec_mul = None
        pub, _ = kp.phrase_public(env_of(0))
        proof = kp.schnorr_sign(tsecret(0), tpub(0), b"m")
        kp.ec_mul = saved_mul
        self.assertEqual(pub, tpub(0))
        self.assertTrue(kp.schnorr_verify(tpub(0), b"m", proof))

    def test_nfkd_normalises_the_passphrase(self):
        p = THROWAWAY[0][0]
        want = hashlib.pbkdf2_hmac("sha512", unicodedata.normalize("NFKD", p).encode(), b"mnemonicfi", 2048)
        self.assertEqual(kp.bip39_seed(p, "\ufb01"), want)                # the ligature becomes "fi" under NFKD only
        self.assertNotEqual(hashlib.pbkdf2_hmac("sha512", p.encode(), "mnemonic\ufb01".encode(), 2048), want)
        self.assertEqual(unicodedata.normalize("NFC", "\ufb01"), "\ufb01")

    def test_counts_above_127_take_two_bytes(self):
        tx = {"inputs": [{"boxId": bid(f"in{k}"), "extension": {}} for k in range(191)], "dataInputs": [],
              "outputs": [kp.out_box(N, KEEPER, TIP)]}
        msg = kp.tx_bytes_to_sign(tx)
        self.assertTrue(msg.startswith(b"\xbf\x01"))
        self.assertEqual(msg[2:34].hex(), bid("in0"))
        # anchored on the chain: unsigned merges mined on the public testnet, one of 150 inputs, one of the treasury
        for txid, m in REAL_UNSIGNED.items():
            ids = m["inputs"]
            tx = {"inputs": [{"boxId": ids[i:i + 64], "extension": {}} for i in range(0, len(ids), 64)],
                  "dataInputs": [], "outputs": [kp.out_box(v, t, h) for v, t, h in m["outputs"]]}
            msg = kp.tx_bytes_to_sign(tx)
            self.assertEqual(kp.b2b(msg).hex(), txid)
            self.assertTrue(msg.startswith(kp.vlq(len(tx["inputs"]))))
        self.assertEqual(sorted(len(m["inputs"]) // 64 for m in REAL_UNSIGNED.values()), [3, 150])
        self.assertEqual(kp.vlq(150), b"\x96\x01")
        self.assertEqual({m["outputs"][0][1] for m in REAL_UNSIGNED.values()}, {TESTNET_LACC, TESTNET_TACC})


class PhraseFile(unittest.TestCase):
    """The phrase file: its format and every refusal, each before any node call."""

    def test_quotes_comments_and_unknown_keys(self):
        phrase = THROWAWAY[0][0]
        for body in (f'KEEPER_MNEMONIC="{phrase}"\n', f"KEEPER_MNEMONIC='{phrase}'\n", f"KEEPER_MNEMONIC={phrase}\n",
                     f"# the keeper's throwaway\n\n  KEEPER_MNEMONIC = {phrase}  \nOTHER=1\n# KEEPER_MNEMONIC=nope\n",
                     f'NODE_URL="http://127.0.0.1:9"\nKEEPER_MNEMONIC="{phrase}"\nKEEPER_EXPECTED_ADDRESS=""\nno equals sign\n'):
            pub, expected = kp.phrase_public(env_file(body))
            self.assertEqual((pub, expected), (tpub(0), None), body[:20])

    def test_expected_address(self):
        a = taddr(0)
        for v in (a, f'"{a}"', f"'{a}'"):
            self.assertEqual(kp.phrase_public(env_of(0, KEEPER_EXPECTED_ADDRESS=v)), (tpub(0), a))
        self.assertEqual(kp.phrase_public(env_of(0, KEEPER_EXPECTED_ADDRESS=taddr(0, 0x01)))[0], tpub(0))  # the key is compared
        path = env_of(0, KEEPER_EXPECTED_ADDRESS=taddr(1))
        with self.assertRaises(kp.Fail) as cm:
            kp.phrase_public(path)
        self.assertEqual(str(cm.exception), f"the phrase in {path} gives the address {a}, not KEEPER_EXPECTED_ADDRESS "
                                            f"{taddr(1)}; nothing built")
        for bad in (a[:-1] + ("a" if a[-1] != "a" else "b"), "3W", TESTNET_KEEPER_ADDRESS + "x", kp.p2pk_address(0x13, tpub(0))):
            with self.assertRaisesRegex(kp.Fail, "is not a valid plain key \\(P2PK\\) address; nothing built"):
                kp.phrase_public(env_of(0, KEEPER_EXPECTED_ADDRESS=bad))

    def test_passphrase(self):
        pub, _ = kp.phrase_public(env_of(0, KEEPER_MNEMONIC_PASSWORD='"TREZOR"'))
        self.assertNotEqual(pub, tpub(0))
        self.assertEqual(pub, kp.ec_bytes(kp.ec_mul(tsecret(0, "TREZOR"))))
        self.assertEqual(kp.phrase_public(env_of(0, KEEPER_MNEMONIC_PASSWORD=""))[0], tpub(0))

    def refused(self, path, pattern):
        """The file is refused with this message, by phrase_public and by main before any node call."""
        with self.assertRaisesRegex(kp.Fail, pattern):
            kp.phrase_public(path)
        n = MockNode([])
        code, out, err = main_with(n, ["lp", "--own-box", "--phrase-file", path])
        self.assertEqual(code, 1, err)
        self.assertRegex(err, pattern)
        self.assertEqual(n.calls, [], "refused before any node call")
        for phrase, _ in THROWAWAY:
            self.assertFalse(leaks(err + out, phrase), "a refusal shows the phrase")
        return err

    def test_refusals(self):
        phrase = THROWAWAY[0][0]
        words = phrase.split()
        d = tempfile.mkdtemp(dir=_STATE_ROOT)
        self.refused(os.path.join(d, "none.env"), "does not exist")
        target = env_of(0)
        link = os.path.join(d, "link.env")
        os.symlink(target, link)
        self.refused(link, "is a symbolic link; refusing to read through it")
        for mode in (0o640, 0o604, 0o620, 0o602, 0o610, 0o601, 0o644, 0o660):
            err = self.refused(env_of(0, mode=mode), f"is open to group or others \\(mode {mode:o}\\); it must be "
                                                     "owner-only: chmod 600")
            self.assertNotIn("KEEPER_MNEMONIC=", err)
        self.refused(d, "is not a regular file")
        self.refused(env_file("KEEPER_EXPECTED_ADDRESS=x\n"), "has no KEEPER_MNEMONIC line, or it is empty")
        self.refused(env_file('KEEPER_MNEMONIC=""\n'), "has no KEEPER_MNEMONIC line, or it is empty")
        self.refused(env_file(f"KEEPER_MNEMONIC={phrase}\nKEEPER_MNEMONIC={phrase}\n"), "sets KEEPER_MNEMONIC more than once")
        for n in (9, 11, 13, 25):
            self.refused(env_file(f"KEEPER_MNEMONIC={' '.join((words * 3)[:n])}\n"), f"has {n} words; 12, 15, 18, 21 or 24")
        self.refused(env_file(f"KEEPER_MNEMONIC={phrase.upper()}\n"), "lowercase words one space apart")
        self.refused(env_file(f"KEEPER_MNEMONIC={'  '.join(words)}\n"), "lowercase words one space apart")
        self.refused(env_file(f"KEEPER_MNEMONIC={phrase} # mine\n"), "has a comment after a value")
        self.assertNotIn("yolo", kp.BIP39_INDEX)
        self.refused(env_file("KEEPER_MNEMONIC=" + " ".join(words[:4] + ["yolo"] + words[5:]) + "\n"),
                     "word 5 of the phrase in .* is not in the BIP39 English word list")
        swap = next(" ".join(words[:-1] + [w]) for w in kp.BIP39_WORDS if w != words[-1] and not self.valid(words[:-1] + [w]))
        self.refused(env_file(f"KEEPER_MNEMONIC={swap}\n"), "fails the BIP39 checksum")
        p = env_file("x")
        with open(p, "wb") as f:
            f.write(b"KEEPER_MNEMONIC=\xff\n")
        self.refused(p, "is not UTF-8 text")
        self.refused(env_file("#" * (kp.PHRASE_FILE_MAX + 1)), "is larger than 65,536 bytes")

    def valid(self, words):
        try:
            kp.check_phrase(" ".join(words), "F")
            return True
        except kp.Fail:
            return False

    def test_a_named_pipe_is_refused_without_waiting(self):
        d = tempfile.mkdtemp(dir=_STATE_ROOT)
        p = os.path.join(d, "fifo.env")
        os.mkfifo(p, 0o600)
        os.chmod(p, 0o600)
        got = []

        def read():
            try:
                kp.phrase_public(p)
                got.append("read")
            except kp.Fail as e:
                got.append(str(e))
        t = threading.Thread(target=read, daemon=True)
        t.start()
        t.join(5)
        if t.is_alive():                                  # a regression: open() waits for a writer; release it
            os.close(os.open(p, os.O_WRONLY | os.O_NONBLOCK))
            t.join(5)
            self.fail("reading a named pipe as the phrase file waited instead of refusing it")
        self.assertEqual(got, [f"the phrase file {p} is not a regular file"])

    def test_bom_export_misspelt_keys_quotes_and_comments(self):
        phrase, a0, a1 = THROWAWAY[0][0], taddr(0), taddr(1)
        pw = "pw9Secret"

        def raw_file(text):
            p = env_file("x")
            with open(p, "wb") as f:
                f.write(text.encode("utf-8"))
            return p
        # a byte order mark before the first line: dropped, and the line it starts is read
        self.assertEqual(kp.phrase_public(raw_file(f'\ufeffKEEPER_MNEMONIC="{phrase}"\n')), (tpub(0), None))
        path = raw_file(f'\ufeffKEEPER_EXPECTED_ADDRESS={a1}\nKEEPER_MNEMONIC="{phrase}"\n')
        self.refused(path, f"gives the address {a0}, not KEEPER_EXPECTED_ADDRESS {a1}; nothing built")
        # an export prefix: the line is read
        self.refused(env_file(f'export KEEPER_EXPECTED_ADDRESS={a1}\nexport KEEPER_MNEMONIC="{phrase}"\n'),
                     f"gives the address {a0}, not KEEPER_EXPECTED_ADDRESS {a1}; nothing built")
        self.assertEqual(kp.phrase_public(env_file(f'export KEEPER_MNEMONIC="{phrase}"\nexport  KEEPER_EXPECTED_ADDRESS={a0}\n')),
                         (tpub(0), a0))
        # any other KEEPER_ key is refused, without its text
        for key in ("KEEPER_EXPECTED_ADRESS", "KEEPER_MNEMONIC_PASSPHRASE", "keeper_mnemonic", "export KEEPER_PHRASE"):
            err = self.refused(env_file(f'KEEPER_MNEMONIC="{phrase}"\n{key}={a0}\n'),
                               "has a KEEPER_ line that is not KEEPER_MNEMONIC, KEEPER_EXPECTED_ADDRESS or "
                               "KEEPER_MNEMONIC_PASSWORD; nothing built")
            self.assertNotIn(key.split()[-1], err)
        # a quote opened and not closed, or text after the closing quote
        for value in (f'"{pw}" # c', f"'{pw}", f"\"{pw}'", "'", '"', f'"{pw}"x'):
            err = self.refused(env_file(f'KEEPER_MNEMONIC="{phrase}"\nKEEPER_MNEMONIC_PASSWORD={value}\n'),
                               "has a value that opens a quote it does not close, or has text after the closing "
                               "quote; nothing built")
            self.assertNotIn(pw, err)
        # a comment after an unquoted value
        for value in (f"{pw} # c", f"{pw}\t# c", f"{pw} #"):
            err = self.refused(env_file(f'KEEPER_MNEMONIC="{phrase}"\nKEEPER_MNEMONIC_PASSWORD={value}\n'),
                               'has a comment after a value; put comments on their own lines, and quote a value that '
                               'contains " #"; nothing built')
            self.assertNotIn(pw, err)
        # a quoted value may hold " #", and keeps its spaces
        for value, want in (('"p #w"', "p #w"), ("'p #w'", "p #w"), ('" p w "', " p w "), ("p#w", "p#w")):
            pub, _ = kp.phrase_public(env_file(f'KEEPER_MNEMONIC="{phrase}"\nKEEPER_MNEMONIC_PASSWORD={value}\n'))
            self.assertEqual(pub, kp.ec_bytes(kp.ec_mul(tsecret(0, want))), value)
            self.assertNotEqual(pub, tpub(0))

    def test_core_dumps_are_switched_off_on_the_phrase_path_only(self):
        import resource
        events = []
        saved_set, saved_read = resource.setrlimit, kp.read_phrase_file
        self.addCleanup(setattr, resource, "setrlimit", saved_set)
        self.addCleanup(setattr, kp, "read_phrase_file", saved_read)
        resource.setrlimit = lambda what, limits: events.append(("core", what, limits))
        kp.read_phrase_file = lambda path: events.append("read") or saved_read(path)
        args("lp", "--own-box", "--phrase-file", env_of(0))
        self.assertEqual(events, [("core", resource.RLIMIT_CORE, (0, 0)), "read"])     # before the file is read
        del events[:]
        args("lp")
        args("lp", "--own-box", "--api-key-file", "x")
        args("treasury", "--send", "--yes", "--state-file", state_path())
        self.assertEqual(events, [])
        # a platform where it fails: the run goes on

        def refuse(what, limits):
            raise OSError("not permitted")
        resource.setrlimit = refuse
        self.assertEqual(args("lp", "--own-box", "--phrase-file", env_of(0)).phrase_pub, tpub(0))

    def test_mode_is_checked_before_the_content(self):
        p = env_file("not a phrase file at all\n", mode=0o644)
        self.refused(p, "owner-only")

    def test_a_file_of_another_user_is_refused(self):
        p = env_of(0)
        saved = kp.os.geteuid
        self.addCleanup(setattr, kp.os, "geteuid", saved)
        kp.os.geteuid = lambda: saved() + 1
        with self.assertRaisesRegex(kp.Fail, "is owned by another user"):
            kp.phrase_public(p)


class PhraseNode(MockNode):
    """MockNode for the phrase path. Like a real node, /transactions/check and /transactions answer the
    id of the transaction posted, and refuse a plain key input whose proof does not verify. Any wallet
    endpoint fails the test."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.check_id = None              # an id /transactions/check answers instead of the real one
        self.address_prefix = None        # when set, a plain key script's address is written as a node does
        self.no_address = False           # when set, /utils/ergoTreeToAddress fails

    def call(self, path, data=None):
        if path.startswith("/wallet"):
            raise AssertionError("a node wallet endpoint was called on the phrase path: " + path)
        if path.startswith("/utils/ergoTreeToAddress/"):
            tree = path.rsplit("/", 1)[-1]
            if self.no_address:
                self.calls.append(path)
                raise kp.Fail("mock: no address")
            if self.address_prefix is not None and kp.is_p2pk(tree):
                self.calls.append(path)
                return {"address": kp.p2pk_address(self.address_prefix, bytes.fromhex(tree[6:]))}
        if path in ("/transactions/check", "/transactions") and not self.check_fails and not (
                path == "/transactions" and self.send_fails):
            super().call(path, data)
            msg = kp.tx_bytes_to_sign(data)
            for i in data["inputs"]:
                b = self.boxes[i["boxId"]]
                proof = i["spendingProof"]["proofBytes"]
                if kp.is_p2pk(b["ergoTree"]) and not kp.schnorr_verify(bytes.fromhex(b["ergoTree"][6:]), msg,
                                                                       bytes.fromhex(proof)):
                    raise kp.Declined(f"node refused {path}: HTTP 400: Script reduced to false")
            if path == "/transactions/check" and self.check_id:
                return self.check_id
            return kp.b2b(msg).hex()
        return super().call(path, data)


class PhrasePath(unittest.TestCase):
    """--own-box --phrase-file against the fake node: the keeper box is chosen at the phrase's
    address from the node's index and signed here; no node wallet endpoint, no API key."""

    def setUp(self):
        self.ta = THROWAWAY[0][1]
        self.boxes = acc_boxes("treasury", 3)
        self.kb = bx("PK", 2 * N, self.ta, TIP - 5)
        self.big = bx("PB", 9 * N, self.ta, TIP - 5)
        self.others = [bx("PS", kp.MIN_BOX - 1, self.ta, TIP - 5),                            # too small
                       bx("PT", N, self.ta, TIP - 5, assets=[{"tokenId": "55" * 32, "amount": 1}]),
                       bx("PR", N, self.ta, TIP - 5, regs={"R4": "0e0100"})]
        self.wallet = [bx("W", N, KEEPER, TIP - 5)]                                         # never used here

    def node(self, **k):
        return PhraseNode(self.boxes + self.others + [self.big, self.kb], wallet=self.wallet, **k)

    def test_signed_send(self):
        node, path, sp = self.node(), env_of(0), state_path()
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--phrase-file", path, "--send", "--yes",
                       "--state-file", sp)
        self.assertIsNone(err, out)
        self.assertEqual(node.key, "")
        self.assertFalse([c for c in node.calls if c.startswith("/wallet")])
        self.assertIn("MERGE (layout B, with a box of the keeper's own, signed from the phrase file)", out)
        self.assertIn(f"the phrase file {path} gives ADDR{self.ta[:12]}; the file names no KEEPER_EXPECTED_ADDRESS, so "
                      "this address was not checked against one", out)
        self.assertTrue(out.startswith(f"keeper: the phrase file {path} gives"), out[:200])
        self.assertIn("node check        after signing (the keeper box is signed from the phrase file first)", out)
        self.assertIn(f"(box {self.kb['boxId']})", out)                       # the smallest usable box at the address
        self.assertIn(f"--own-box-id BOXID --send --phrase-file FILE (BOXID not {self.kb['boxId']})", out)
        sent = node.sent()
        self.assertEqual(len(sent), 1)
        tx = sent[0]
        self.assertEqual([i["boxId"] for i in tx["inputs"]], [b["boxId"] for b in self.boxes + [self.kb]])
        self.assertEqual([i["spendingProof"]["proofBytes"] for i in tx["inputs"][:-1]], ["", "", ""])
        self.assertTrue(kp.schnorr_verify(tpub(0), kp.tx_bytes_to_sign(tx),
                                          bytes.fromhex(tx["inputs"][-1]["spendingProof"]["proofBytes"])))
        check_merge(self, tx, self.boxes + [self.kb], TACC, TIP, name="run-phrase-treasury-B3")
        self.assertEqual(tx["outputs"][1], kp.out_box(2 * N, self.ta, TIP))   # change back to the phrase's address
        txid = kp.b2b(kp.tx_bytes_to_sign(tx)).hex()
        self.assertIn(f"sent: {txid}", out)
        with open(sp) as f:
            st = json.load(f)["funds"]["treasury"]
        self.assertEqual(st["last"], {"txid": txid, "inputs": [b["boxId"] for b in self.boxes],
                                      "keeper_box": self.kb["boxId"], "built_height": TIP, "last_height": TIP + 10})
        # the raw bytes of every input were read and checked, as on the node-wallet path
        self.assertEqual([c for c in node.calls if c.startswith("/utxo/byIdBinary/")],
                         [f"/utxo/byIdBinary/{b['boxId']}" for b in self.boxes + [self.kb]])

    def test_dry_run_with_an_expected_address(self):
        node, path = self.node(), env_of(0, KEEPER_EXPECTED_ADDRESS=taddr(0))
        node.address_prefix = 0x11                    # the node writes the address as a testnet node does
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--phrase-file", path)
        self.assertIsNone(err, out)
        self.assertIn(f"signer            the phrase file {path} gives {taddr(0)}, the KEEPER_EXPECTED_ADDRESS "
                      "it names", out)
        self.assertNotIn("not checked", out)
        self.assertFalse(out.startswith("keeper:"))
        self.assertIn("dry run: nothing sent", out)
        self.assertEqual(node.sent(), [])
        self.assertNotIn("/transactions/check", node.calls)
        # the same with the expected address of another phrase: refused before any node call
        n = self.node()
        code, out, err = main_with(n, ["treasury", "--own-box", "--phrase-file",
                                       env_of(0, KEEPER_EXPECTED_ADDRESS=taddr(2))])
        self.assertEqual(code, 1)
        self.assertIn(f"gives the address {taddr(0)}, not KEEPER_EXPECTED_ADDRESS {taddr(2)}; nothing built", err)
        self.assertEqual(n.calls, [])

    def test_expected_address_of_another_network_is_refused(self):
        # the same key, written with the mainnet prefix, on a node that writes testnet addresses: refused
        # before anything is built
        mainnet = taddr(0, 0x01)
        path = env_of(0, KEEPER_EXPECTED_ADDRESS=mainnet)
        self.assertEqual(kp.phrase_public(path), (tpub(0), mainnet))           # the key itself matches
        node = self.node()
        node.address_prefix = 0x11
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--phrase-file", path, "--send", "--yes",
                       "--state-file", state_path())
        self.assertEqual(str(err), f"the phrase in {path} gives the key of KEEPER_EXPECTED_ADDRESS {mainnet}, but that "
                                   f"address is written for another network: this node writes it {taddr(0)}; correct "
                                   "the file; nothing built")
        self.assertEqual(out, "")
        self.assertEqual(node.sent(), [])
        self.assertNotIn("/transactions/check", node.calls)
        self.assertFalse([c for c in node.calls if c.startswith("/blockchain/box/unspent/byErgoTree")])
        node = self.node()
        node.address_prefix = 0x11
        code, out, err = main_with(node, ["treasury", "--reserve", "0", "--own-box", "--phrase-file", path])
        self.assertEqual(code, 1)
        self.assertIn("is written for another network", err)
        self.assertNotIn("dry run", out)

    def test_signer_line_when_the_node_gives_no_address(self):
        node, path = self.node(), env_of(0, KEEPER_EXPECTED_ADDRESS=taddr(0))
        node.no_address = True
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--phrase-file", path)
        self.assertIsNone(err, out)
        self.assertIn(f"signer            the phrase file {path} gives the key of the KEEPER_EXPECTED_ADDRESS it names "
                      f"({taddr(0)}); the node did not give the address, so its network prefix was not compared", out)
        self.assertNotIn(f"gives {taddr(0)},", out)
        self.assertIn("dry run: nothing sent", out)

    def test_without_an_expected_address_the_public_key_is_printed(self):
        node, path = self.node(), env_of(0)
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--phrase-file", path)
        self.assertIsNone(err, out)
        self.assertIn(f"keeper: the phrase file {path} gives ADDR{self.ta[:12]}; the file names no "
                      "KEEPER_EXPECTED_ADDRESS, so this address was not checked against one; its public key is "
                      f"{tpub(0).hex()}.", out)
        self.assertEqual(len(tpub(0)), 33)

    def test_keeper_box_choice_at_the_scan_cap(self):
        ta = self.ta
        saved = kp.OWN_SCAN_LIMIT
        self.addCleanup(setattr, kp, "OWN_SCAN_LIMIT", saved)
        kp.OWN_SCAN_LIMIT = 500
        usable = bx("CU", 20 * N, ta, TIP - 5)
        small = [bx(f"CS{i}", N, ta, TIP - 5) for i in range(500)]
        # exactly the cap: the index ended there; no notice
        notes = []
        node = PhraseNode([usable] + small[:499])
        self.assertEqual(kp.pick_keeper_box(node, 10 * N, own_tree=ta, notes=notes)["boxId"], usable["boxId"])
        self.assertEqual(notes, [])
        self.assertIn(f"/blockchain/box/unspent/byErgoTree?offset=500&limit=1&sortDirection=asc", node.calls)
        # one more than the cap, a usable box among the first 500: chosen, with the notice
        node = PhraseNode([usable] + small)
        self.assertEqual(kp.pick_keeper_box(node, 10 * N, own_tree=ta, notes=notes)["boxId"], usable["boxId"])
        self.assertEqual(notes, ["more than 500 boxes at the phrase file's address; the keeper box was chosen among "
                                 "the first 500"])
        # one more than the cap, none usable among the first 500: refused
        node = PhraseNode(small + [usable])
        with self.assertRaisesRegex(kp.Fail, "^more than 500 boxes at the phrase file's address .*; name the keeper box "
                                             "with --own-box-id BOXID$"):
            kp.pick_keeper_box(node, 10 * N, own_tree=ta)
        # in a run, the notice is in the summary
        node = PhraseNode(self.boxes + [usable] + small)
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--phrase-file", env_of(0))
        self.assertIsNone(err, out)
        self.assertIn("  keeper choice     more than 500 boxes at the phrase file's address; the keeper box was chosen "
                      "among the first 500", out)
        self.assertIn("keeper box        1 YOLO", out)           # the smallest usable box among the first 500
        self.assertNotIn(small[-1]["boxId"], out)                 # not the box past the cap

    def test_a_late_yes_rebuilds_reads_the_file_again_and_signs_once(self):
        events = []
        saved_read, saved_sign, saved_plan = kp.read_phrase_file, kp.schnorr_sign, kp.plan
        self.addCleanup(setattr, kp, "read_phrase_file", saved_read)
        self.addCleanup(setattr, kp, "schnorr_sign", saved_sign)
        self.addCleanup(setattr, kp, "plan", saved_plan)
        signed = []

        def sign(w, pub, msg):
            events.append("sign")
            proof = saved_sign(w, pub, msg)
            signed.append((msg, proof))
            return proof
        kp.read_phrase_file = lambda path: events.append("read") or saved_read(path)
        kp.schnorr_sign = sign
        kp.plan = lambda *a, **k: events.append("plan") or saved_plan(*a, **k)
        node = self.node(tips=[TIP, TIP, TIP + 9, TIP + 9, TIP + 9])
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--phrase-file", env_of(0), "--send",
                       stdin_tty=True, answers=["YES"])
        self.assertIsNone(err, out)
        self.assertIn(f"only 1 block(s) of the merge's window left (chain at {TIP + 9}); building it again", out)
        self.assertEqual(events, ["read", "plan", "plan", "read", "sign"])
        sent = node.sent()
        self.assertEqual(len(sent), 1)
        tx = sent[0]
        self.assertTrue(all(o["creationHeight"] == TIP + 9 for o in tx["outputs"]))
        msg = kp.tx_bytes_to_sign(tx)
        self.assertEqual(len(signed), 1)
        self.assertEqual(signed[0][0], msg)                     # the one signature is over the rebuilt merge
        self.assertEqual(bytes.fromhex(tx["inputs"][-1]["spendingProof"]["proofBytes"]), signed[0][1])
        self.assertTrue(kp.schnorr_verify(tpub(0), msg, signed[0][1]))
        self.assertIn(f"sent: {kp.b2b(msg).hex()}", out)
        self.assertIn(f"it must be mined by height {TIP + 19}", out)

    def assert_no_secret(self, *texts):
        w, phrase = tsecret(0), THROWAWAY[0][0]
        seed = kp.bip39_seed(phrase, "")
        for text in texts:
            self.assertFalse(leaks(text, phrase))
            for secret in (f"{w:064x}", f"{w:x}", seed.hex(), str(w)):
                self.assertNotIn(secret, text)

    def test_no_secret_on_the_failure_paths(self):
        def state_text(sp):
            if not os.path.exists(sp):
                return ""
            with open(sp) as f:
                return f.read()
        argv = ["treasury", "--reserve", "0", "--own-box", "--phrase-file", env_of(0), "--send", "--yes",
                "--state-file"]
        # a send the node declines
        node, sp = self.node(), state_path()
        node.send_fails = declined(REFUSAL_BOXES)
        code, out, err = main_with(node, argv + [sp])
        self.assertEqual(code, 1)
        self.assertIn("now marked", err)
        self.assertTrue(os.path.exists(sp))
        self.assert_no_secret(out, err, state_text(sp))
        # the node's check refuses
        node, sp = self.node(check_fails="Script reduced to false"), state_path()
        code, out, err = main_with(node, argv + [sp])
        self.assertEqual(code, 1)
        self.assertIn("Script reduced to false", err)
        self.assertEqual(node.sent(), [])
        self.assert_no_secret(out, err, state_text(sp))
        # interrupted inside signing: the traceback Python would print holds no secret either
        saved = kp.schnorr_sign
        self.addCleanup(setattr, kp, "schnorr_sign", saved)

        def interrupted(w, pub, msg):
            raise KeyboardInterrupt
        kp.schnorr_sign = interrupted
        node, sp = self.node(), state_path()
        saved_node, saved_stdin = kp.Node, sys.stdin
        kp.Node = lambda url, key_file=None: node
        sys.stdin = io.StringIO()
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                with self.assertRaises(KeyboardInterrupt) as cm:
                    kp.main(argv + [sp])
        finally:
            kp.Node, sys.stdin = saved_node, saved_stdin
        tb = "".join(traceback.format_exception(type(cm.exception), cm.exception, cm.exception.__traceback__))
        self.assertEqual(node.sent(), [])
        self.assert_no_secret(out.getvalue(), err.getvalue(), tb, state_text(sp))

    def test_keeper_box_choice(self):
        node = self.node()
        spent = bx("PX", 3 * N, self.ta, TIP - 4)
        node.boxes[spent["boxId"]] = spent
        node.index.append(spent)
        node.pool.append(pool_tx("phrase-spend", [spent], [kp.out_box(3 * N - MIN_FEE, self.ta, TIP),
                                                           kp.out_box(MIN_FEE, kp.MINER_FEE_TREE, TIP)]))
        ta = self.ta
        self.assertEqual(kp.pick_keeper_box(node, 0, own_tree=ta)["boxId"], self.kb["boxId"])
        # with the smallest box refused before, the next is spent by a pool transaction: the one after
        self.assertEqual(kp.pick_keeper_box(node, 0, bad={self.kb["boxId"]}, own_tree=ta)["boxId"], self.big["boxId"])
        self.assertEqual(kp.pick_keeper_box(node, 0, wanted=self.big["boxId"], own_tree=ta)["boxId"], self.big["boxId"])
        with self.assertRaisesRegex(kp.Fail, "is not at the phrase file's address ADDR0008cd0.*; only a box of that key "
                                             "can be signed from the phrase file"):
            kp.pick_keeper_box(node, 0, wanted=self.wallet[0]["boxId"], own_tree=ta)
        with self.assertRaisesRegex(kp.Fail, "not mined"):
            kp.pick_keeper_box(node, 0, wanted=self.kb["boxId"], bad={self.kb["boxId"]}, own_tree=ta)
        with self.assertRaisesRegex(kp.Fail, "already spent"):
            kp.pick_keeper_box(node, 0, wanted=spent["boxId"], own_tree=ta)
        with self.assertRaisesRegex(kp.Fail, "holds tokens"):
            kp.pick_keeper_box(node, 0, wanted=self.others[1]["boxId"], own_tree=ta)
        with self.assertRaisesRegex(kp.Fail, "^there is no confirmed box at the phrase file's address ADDR0008cd0.* of at "
                                             "least 9.001 YOLO without tokens or registers that the pool does not already "
                                             "spend \\(and that was not the keeper box of a merge that was not mined\\)$"):
            kp.pick_keeper_box(node, 9 * N, bad={"00" * 32}, own_tree=ta)
        self.assertFalse([c for c in node.calls if c.startswith("/wallet")])
        # an index that answers a box of another key for the phrase's script: that box is never chosen
        class LooseIndex(PhraseNode):
            def call(self, path, data=None):
                got = super().call(path, data)
                if path.startswith("/blockchain/box/unspent/byErgoTree") and data == ta and "offset=0&" in path:
                    got = [copy.deepcopy(self.boxes[wb["boxId"]])] + got
                return got
        wb = bx("PW", 5 * N, KEEPER, TIP - 5)
        loose = LooseIndex([wb, self.big])
        self.assertEqual(kp.pick_keeper_box(loose, 0, own_tree=ta)["boxId"], self.big["boxId"])
        # an address with more boxes than the cap and none usable among those read: refused, with the way out
        saved = kp.OWN_SCAN_LIMIT
        self.addCleanup(setattr, kp, "OWN_SCAN_LIMIT", saved)
        kp.OWN_SCAN_LIMIT = 500
        crowd = PhraseNode([bx(f"C{i}", N, ta, TIP - 5) for i in range(501)])
        notes = []
        with self.assertRaisesRegex(kp.Fail, "more than 500 boxes at the phrase file's address .*--own-box-id BOXID"):
            kp.pick_keeper_box(crowd, 10 * N, own_tree=ta, notes=notes)
        self.assertEqual(notes, [])
        # in a run: the named box, and a box of another key refused
        out, err = run(node, "treasury", "--reserve", "0", "--own-box-id", self.big["boxId"], "--phrase-file", env_of(0))
        self.assertIsNone(err, out)
        self.assertIn("keeper box        9 YOLO", out)
        out, err = run(node, "treasury", "--reserve", "0", "--own-box-id", self.wallet[0]["boxId"], "--phrase-file",
                       env_of(0))
        self.assertRegex(str(err), "is not at the phrase file's address")

    def test_refused_boxes_are_marked_as_before(self):
        path, sp = env_of(0), state_path()
        ids = [b["boxId"] for b in self.boxes]
        node = self.node()
        node.send_fails = declined(REFUSAL_BOXES)
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--phrase-file", path, "--send", "--yes",
                       "--state-file", sp)
        self.assertIsInstance(err, kp.Declined)
        self.assertEqual(str(err), f"node refused /transactions: HTTP 400: {REFUSAL_BOXES}. These boxes and the keeper "
                                   f"box are now marked in {sp}; run again with --own-box-id BOXID naming a "
                                   "different box of your own")
        with open(sp) as f:
            self.assertEqual(json.load(f)["funds"]["treasury"], {"last": None, "suspect": ids,
                                                                 "bad_sponsors": [self.kb["boxId"]]})
        node.send_fails = None
        out, err = run(node, "treasury", "--reserve", "0", "--own-box-id", self.kb["boxId"], "--phrase-file", path,
                       "--send", "--yes", "--state-file", sp)
        self.assertRegex(str(err), "was the keeper box of a merge that was not mined within its window, or that the "
                                   "node declined for refused boxes; ")
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--phrase-file", path, "--send", "--yes",
                       "--state-file", sp)
        self.assertIsNone(err, out)
        self.assertEqual([i["boxId"] for i in node.sent()[-1]["inputs"]], ids + [self.big["boxId"]])
        # a batch of marked boxes in layout A is refused, and the hint names both ways to sign
        sp2 = state_path()
        with open(sp2, "w") as f:
            json.dump({"version": 1, "chain": GENESIS_ID, "funds": {
                "treasury": {"last": None, "suspect": ids, "bad_sponsors": []}}}, f)
        out, err = run(self.node(), "treasury", "--reserve", "0", "--send", "--yes", "--state-file", sp2)
        self.assertIn("rerun with --own-box --api-key-file FILE or --own-box --phrase-file FILE", str(err))

    def test_option_refusals(self):
        path = env_of(0)
        for argv, pat in ((["lp", "--own-box", "--phrase-file", path, "--api-key-file", "x"],
                           "--api-key-file and --phrase-file are two ways to sign the keeper box; give one, not both"),
                          (["lp", "--phrase-file", path], "--phrase-file signs a keeper box: it needs --own-box or "
                                                          "--own-box-id"),
                          (["lp", "--own-box"], "--own-box needs a way to sign the keeper box: --phrase-file FILE"),
                          (["lp", "--own-box-id", "ab" * 32], "--phrase-file FILE .* or --api-key-file FILE")):
            n = PhraseNode([])
            code, out, err = main_with(n, argv)
            self.assertEqual(code, 1, argv)
            self.assertRegex(err, pat)
            self.assertEqual(n.calls, [], "refused before any node call")

    def test_raw_bytes_are_checked_on_this_path(self):
        node = self.node()
        node.raw_override[self.boxes[1]["boxId"]] = raw_of(dict(self.boxes[1], value=self.boxes[1]["value"] + 1)).hex()
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--phrase-file", env_of(0), "--send", "--yes",
                       "--state-file", state_path())
        self.assertRegex(str(err), f"raw bytes of box {self.boxes[1]['boxId']} do not hash to its id; nothing signed")
        self.assertEqual(node.sent(), [])
        self.assertNotIn("/transactions/check", node.calls)

    def test_a_proof_that_fails_the_check_is_never_sent(self):
        saved = kp.schnorr_sign
        self.addCleanup(setattr, kp, "schnorr_sign", saved)
        for spoil in (lambda p: p[:-1] + bytes([p[-1] ^ 1]), lambda p: p[:24] + bytes(32), lambda p: p[:-1]):
            kp.schnorr_sign = lambda w, pub, msg, spoil=spoil: spoil(saved(w, pub, msg))
            node = self.node()
            out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--phrase-file", env_of(0), "--send", "--yes",
                           "--state-file", state_path())
            self.assertEqual(str(err), "the proof made from the phrase file does not pass this tool's check; nothing sent")
            self.assertEqual(node.sent(), [])
            self.assertNotIn("/transactions/check", node.calls)

    def test_a_phrase_file_changed_during_the_run_signs_nothing(self):
        path = env_of(0)
        a = args("treasury", "--reserve", "0", "--own-box", "--phrase-file", path, "--send", "--yes",
                 "--state-file", state_path())
        with open(path, "w") as f:                            # another phrase now, same mode
            f.write(f'KEEPER_MNEMONIC="{THROWAWAY[1][0]}"\n')
        node = self.node()
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(kp.Fail) as cm:
                kp.run(node, a)
        self.assertEqual(str(cm.exception), f"the phrase file {path} gives another key than when the run started; "
                                            "nothing signed")
        self.assertEqual(node.sent(), [])
        # loosened to group-readable in between: refused the same way, at the second read
        with open(path, "w") as f:
            f.write(f'KEEPER_MNEMONIC="{THROWAWAY[0][0]}"\n')
        a = args("treasury", "--reserve", "0", "--own-box", "--phrase-file", path, "--send", "--yes",
                 "--state-file", state_path())
        os.chmod(path, 0o640)
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(kp.Fail, "owner-only"):
                kp.run(self.node(), a)

    def test_the_node_s_id_must_be_the_one_computed_here(self):
        node = self.node()
        node.check_id = bid("another id")
        out, err = run(node, "treasury", "--reserve", "0", "--own-box", "--phrase-file", env_of(0), "--send", "--yes",
                       "--state-file", state_path())
        self.assertRegex(str(err), "the node's check gives the id " + bid("another id") + ", but this tool computed "
                                   "[0-9a-f]{64} for the transaction it signed; not sent")
        self.assertEqual(node.sent(), [])

    def test_only_a_keeper_box_of_the_phrase_key_is_signed(self):
        a = args("treasury", "--own-box", "--phrase-file", env_of(0))
        kb = bx("K", 2 * N, KEEPER, TIP - 5)
        tx, _ = kp.build_merge(self.boxes, TACC, TIP, MIN_FEE, kb)
        with self.assertRaisesRegex(kp.Fail, "the keeper box is not at the phrase file's address; nothing signed"):
            kp.sign_from_phrase(tx, self.boxes + [kb], a)
        with self.assertRaisesRegex(kp.Fail, "the inputs do not match the boxes checked; nothing signed"):
            kp.sign_from_phrase(tx, list(reversed(self.boxes)) + [kb], a)
        tx, _ = kp.build_merge(self.boxes, TACC, TIP, MIN_FEE, self.kb)
        signed, txid = kp.sign_from_phrase(tx, self.boxes + [self.kb], a)
        self.assertEqual(txid, kp.b2b(kp.tx_bytes_to_sign(tx)).hex())
        kp.same_transaction(tx, signed)

    def test_no_secret_reaches_the_output_or_the_state(self):
        path, sp = env_of(0), state_path()
        node = self.node()
        code, out, err = main_with(node, ["treasury", "--reserve", "0", "--own-box", "--phrase-file", path, "--send",
                                          "--yes", "--state-file", sp])
        self.assertEqual(code, 0, err)
        with open(sp) as f:
            state = f.read()
        w = tsecret(0)
        seed = kp.bip39_seed(THROWAWAY[0][0], "")
        posted = json.dumps(node.posts)
        for text in (out, err, state, posted):
            self.assertFalse(leaks(text, THROWAWAY[0][0]))
            for secret in (f"{w:064x}", seed.hex(), str(w)):
                self.assertNotIn(secret, text)

    def test_help_and_docstring_describe_the_phrase_file(self):
        saved = os.environ.get("COLUMNS")
        self.addCleanup(lambda: os.environ.pop("COLUMNS") if saved is None else os.environ.update(COLUMNS=saved))
        os.environ["COLUMNS"] = "10000"                # no wrapping, which would cut --api-key-file at a hyphen
        flat = " ".join(kp.parser().format_help().split())
        for s in ("--phrase-file FILE", "KEEPER_MNEMONIC=<the words>", "KEEPER_EXPECTED_ADDRESS=<address>",
                  "KEEPER_MNEMONIC_PASSWORD=<BIP39 passphrase, default none>", "owner-only (chmod 600)",
                  "checked against the BIP39 English word list and its checksum", "Not with --api-key-file",
                  "Not with --phrase-file", "m/44'/429'/0'/0/0"):
            self.assertIn(s, flat)
        doc = " ".join(kp.__doc__.split())
        for s in ("Phrase file (--phrase-file FILE)", "m/44'/429'/0'/0/0", "Ergo issue 1627",
                  "KEEPER_MNEMONIC_PASSWORD=<the BIP39 passphrase>", "with no node wallet and no API key",
                  "never printed, logged or written anywhere"):
            self.assertIn(s, doc)
        self.assertNotIn("\u2014", kp.__doc__ + flat)


if __name__ == "__main__":
    unittest.main()
