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
import argparse, atexit, builtins, contextlib, copy, hashlib, importlib.util, io, json, os, re, shutil, stat, sys
import tempfile, unittest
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
                                   f"in {path}; run again with --own-box --api-key-file FILE")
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
                                   "--api-key-file FILE")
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
                                   "--api-key-file FILE")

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


if __name__ == "__main__":
    unittest.main()
