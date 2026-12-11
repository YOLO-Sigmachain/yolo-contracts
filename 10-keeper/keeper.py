#!/usr/bin/env python3
"""keeper: merge old fund-income boxes at one of YOLO's two accumulation contracts.

Each block pays the treasury's share and the liquidity fund's share into a new box at that
fund's accumulation script. This tool merges old boxes of ONE fund into a single box at the
same script, by the contract's merge path. A merge needs no fund key: anyone may run it.
Run once per fund; it is a one-shot command, safe to run again or on a timer.

  keeper.py treasury                     dry run: choose boxes, build, print the summary
  keeper.py lp --send                    build, print, ask for a typed YES, send
  keeper.py treasury --send --yes --state-file keeper-state.json
                                         unattended (no question; --yes needs a state file)
  keeper.py lp --own-box --send --phrase-file keeper.env
                                         add a plain key box of the keeper's, signed here
                                         from the wallet phrase in keeper.env
  keeper.py lp --own-box --send --api-key-file key.txt
                                         add a plain key box of the node wallet, signed by it

Two layouts, both checked against the compiled contracts:
  A (default, no key needed): inputs = the accumulation boxes; outputs = O0 the merged box
    at the same script (no tokens, no registers), O1 the one miner fee output. Sent unsigned
    through POST /transactions. The fee comes out of the merge, so it must be within the
    contract's ceiling: 0.0005 YOLO for each input of at least 0.025 YOLO beyond the first.
  B (--own-box): the same, plus one box of the keeper's (plain P2PK, no tokens, no registers)
    after the accumulation boxes; outputs = O0, O1 change back to that box's address, O2 the
    miner fee. The keeper box pays what the ceiling does not cover. Use it for merges of one
    or two boxes, and to rebuild a merge that was not mined within its window (a node that
    refused its boxes admits a spend of them only beside a signed plain key box). Only the
    keeper box needs a signature; it is made one of two ways, and exactly one must be given:
      --phrase-file FILE: signed here, from a wallet phrase kept in FILE (see "Phrase file"
        below), with no node wallet and no API key. The keeper box is chosen among the
        unspent boxes at the phrase's first address, read from the node's index.
      --api-key-file FILE: signed through the node wallet (/wallet/transaction/sign; the
        wallet must be unlocked and the API key is read from FILE). The keeper box is a box
        of the node wallet.
    Either way, before signing, the raw bytes of each input must hash to the box id and hold
    the box that was checked, and the signed transaction must be the one built.

Choosing boxes, at the current height (the wallet signs at the current height, so a box must
be old enough there already, not only in the next block):
  - the node's index is read page by page, in ascending order, until a full batch is found
    (--max-boxes boxes of at least 0.025 YOLO, or one left over the cap) or the index ends;
    --scan-limit is a hard cap on the boxes read, and reaching it without a merge is an error;
  - the first --reserve boxes that `fundsign.py forward` would take are left alone (same
    ascending index order, same filter: no tokens, value at least --reserve-min-box), except
    a reserved box within --rent-margin blocks of the storage rent age: it still counts toward
    the reserve but may be merged;
  - boxes spent by a transaction in the node's pool are dropped; if a merge of this fund is
    already in the pool the tool says so and stops (an error once that merge's window has
    closed);
  - only boxes with no tokens, no registers and created at least 20,161 blocks before the
    current height qualify;
  - boxes of at least 0.025 YOLO first, oldest creation height first; dust only into room
    left over; capped by --max-boxes (at most 190, for the relay cost limit) and by the relay
    size limit (98,304 bytes);
  - fewer than --min-boxes boxes of at least 0.025 YOLO: nothing is built, unless
    --allow-small, or the oldest box chosen is within --rent-margin blocks of the one-year
    storage rent age.

Every output is dated with the node's current height; the node must not be behind its own
header chain. The merge must be mined within the next 10 blocks; a merge not mined by then is
treated as refused somewhere: rebuild it with --own-box (and a keeper box other than the one
it carried). Do not run this while a fund signing round (forward) is open: a merge of a box
the forward names voids the signed forward.

Phrase file (--phrase-file FILE): a text file, owner-only (chmod 600), owned by the user who
runs the tool and not a symbolic link, with the lines
  KEEPER_MNEMONIC=<the wallet phrase: 12, 15, 18, 21 or 24 BIP39 English words>
  KEEPER_EXPECTED_ADDRESS=<the address the phrase must give>   (optional; recommended)
  KEEPER_MNEMONIC_PASSWORD=<the BIP39 passphrase>               (optional; default none)
A value may be in single or double quotes; quote a passphrase that has leading or trailing spaces
or a #. An `export ` prefix before a key is accepted. Blank lines and lines starting with # are
skipped; comments go on their own lines (an unquoted value holding " #" is refused). Any other
KEEPER_ key is refused; other keys are ignored. The phrase must be lowercase words one space
apart, each in the BIP39 English word list, with a valid BIP39 checksum. The key is the one Ergo
wallets give the phrase's first address: the BIP39 seed, then BIP32 on secp256k1 along
m/44'/429'/0'/0/0 (EIP-3), the corrected derivation of today's wallets (Ergo issue 1627). With
KEEPER_EXPECTED_ADDRESS the derived key must be that address's key (its checksum is checked), or
nothing is built; then the node's own writing of the derived key's address must be the same
string as KEEPER_EXPECTED_ADDRESS, so an address written for another network is refused too
(when the node gives no address, the network prefix is not compared, and the run says so).
Without it the tool prints the derived address and public key and says that the address was not
checked against one. Before anything is sent, the proof made
for the keeper box must pass this tool's own check, the signed transaction's id must be the
built one's, and the node's check must accept it and give that id.
The phrase, the seed and the key are never printed, logged or written anywhere; the file is
read once when the run starts and once more just before signing, and must give the same key.

State file (--state-file, needed with --yes): JSON, written owner-only. Just before a send the
tool records the merge; a dry run never writes the file. The next run waits (exit 0) while
that merge can still be mined; once its window has closed with its boxes still unspent, those
boxes are marked as refused somewhere and its keeper box is never used again: a batch holding
a marked box is built only with --own-box. A send the node declines because it refused the
boxes marks them (and its keeper box) at once.

Exit status: 0 when a merge was built (and sent with --send) or when there is nothing to do;
1 on any error, with the message on stderr (among them: a stale merge of this fund in the
pool, and a scan cut by --scan-limit with no merge built).

Python 3.8+, standard library only. The node needs extraIndex = true.
"""
import argparse, errno, fcntl, hashlib, hmac, http.client, ipaddress, json, os, re, secrets, stat, sys, tempfile
import unicodedata, urllib.error, urllib.parse, urllib.request
from decimal import Decimal, InvalidOperation

NANO = 10**9
# The standard miner fee script (the same bytes the accumulation contracts name).
MINER_FEE_TREE = ("1005040004000e36100204a00b08cd0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"
                  "ea02d192a39a8cc7a701730073011001020402d19683030193a38cc7b2a57300000193c2b2a57301007473027303830108"
                  "cdeeac93b1a57304")

# ---- from the accumulation contracts (treasury_accumulation.es, lp_accumulation.es)
COOLDOWN = 20160               # cooldownBlocks: mined height must be > creation height + 20160
OUT_WINDOW = 10                # O0 creation height must be within HEIGHT - 10 .. HEIGHT
MERGE_FEE_PER_BOX = 500_000    # mergeFeePerBox, 0.0005 YOLO
FEE_ELIGIBLE_MIN = 25_000_000  # feeEligibleMin, 0.025 YOLO

# ---- node and chain
NODE_MIN_FEE = 1_000_000       # node minimalFeeAmount (application.conf); /transactions/check does not apply it
FEE_CAP = 10_000_000           # this tool refuses a fee above 0.01 YOLO (a typo guard, as in fundsign.py)
SIZE_LIMIT = 98_304            # relay size limit, maxTransactionSize (application.conf)
RELAY_COST_LIMIT = 1_000_000   # relay cost limit, maxTransactionCost (application.conf)
FEE_OUTPUT_COST = 2_100        # what the node adds per miner fee output when it compares a cost with that limit
# The node relays a merge of 196 boxes and refuses 197 on cost; 190 leaves a margin.
MAX_BOXES_LIMIT = 190
# The node's words when it refuses a transaction because it refused its boxes before: it admits
# a spend of them only beside a signed plain key box.
REFUSED_MARK = "refused after a transaction spending them failed"
MIN_VALUE_PER_BYTE = 360       # Parameters.MinValuePerByteDefault
RENT_AGE = 1_051_200           # storage rent period, one year of blocks
MIN_BOX = 1_000_000            # smallest change output this tool creates (as in fundsign.py)
P2PK_PROOF_BYTES = 56          # one Schnorr signature: 24-byte challenge + 32-byte response
P2PK_PROOF_BOUND = 100         # what the size cap allows for it, with room to spare
FUNDS = {"treasury": "R4", "lp": "R5"}     # emission box register holding the accumulation script hash
NAMES = {"treasury": "Treasury", "lp": "Liquidity fund"}
FUNDSIGN_MAX_BOXES = 50        # fundsign.py forward --max-boxes default
FUNDSIGN_MIN_BOX = "0.01"      # fundsign.py forward --min-box default

SCAN_PAGE = 5000
POOL_PAGE = 100
POOL_MAX_PAGES = 50
BYIDS_CHUNK = 500

# Cost of a merge, by layout: {number of accumulation boxes: cost}. Measured 4 Dec 2026 on a
# private chain (node release 3): the cost the node's pool recorded. When the node compares a
# cost with the relay limit of 1,000,000 it adds 2,100 for each fee output (a merge has one).
# 196 boxes is the largest merge the node's check accepted; 197 was refused. The entries for
# 197, 198 and 200 boxes are the costs the node gave when it refused them.
COST_TABLE = {
    "A": {3: 16_728, 5: 21_225, 10: 32_980, 20: 58_680, 30: 87_300, 50: 153_350, 75: 252_375,
          100: 369_600, 125: 505_200, 150: 659_100, 175: 831_300, 190: 943_290,
          197: 997_958, 198: 1_005_744, 200: 1_021_600},
    "B": {1: 14_855, 2: 17_045, 3: 19_261, 50: 156_403, 100: 373_203},
}
# a signed box added 2,533, 3,053 and 3,603 at 3, 50 and 100 boxes in the measured merges; 5,000 covers 190
SIGNED_BOX_COST = 5_000

ID_RE = re.compile(r"[0-9a-f]{64}")
HEX_RE = re.compile(r"(?:[0-9a-f]{2})+")
P2PK_RE = re.compile(r"0008cd[0-9a-f]{66}")


class Fail(Exception):
    pass


class Declined(Fail):
    """The node answered and refused (an HTTP error reply), as opposed to no answer at all."""


def check_id(s, what="box id"):
    if not isinstance(s, str) or not ID_RE.fullmatch(s):
        raise Fail(f"not a valid {what}: {str(s)[:80]!r}")
    return s


def check_hex(s, what):
    if not isinstance(s, str) or not HEX_RE.fullmatch(s):
        raise Fail(f"{what} is not lowercase hex of even length")
    return s


def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def is_p2pk(tree):
    return isinstance(tree, str) and P2PK_RE.fullmatch(tree) is not None


def vlq(n):
    if n < 0:
        raise ValueError("negative vlq")
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def read_vlq(b, i):
    n = shift = 0
    while True:
        if i >= len(b):
            raise Fail("truncated register value")
        c = b[i]
        i += 1
        n |= (c & 0x7F) << shift
        if not c & 0x80:
            return n, i
        shift += 7


def dec_bytes(hexv):
    b = bytes.fromhex(hexv)
    if not b or b[0] != 0x0E:
        raise Fail(f"register is not Coll[Byte]: {hexv[:16]}")
    n, i = read_vlq(b, 1)
    if i + n != len(b):
        raise Fail("bad Coll[Byte] length")
    return b[i:]


def b2b(b):
    return hashlib.blake2b(b, digest_size=32).digest()


def to_nano(text):
    try:
        d = Decimal(text)
    except InvalidOperation:
        raise Fail(f"not an amount: {text}")
    n = d * NANO
    if not d.is_finite() or n != n.to_integral_value() or n <= 0:
        raise Fail(f"amount must be positive with at most 9 decimals: {text}")
    return int(n)


def coins(n):
    sign, n = ("-", -n) if n < 0 else ("", n)
    s = f"{n // NANO:,}.{n % NANO:09d}".rstrip("0").rstrip(".")
    return sign + s + " YOLO"


# ---------------------------------------------------------------- node

class NoRedirect(urllib.request.HTTPRedirectHandler):
    """The API key and signing requests go only to the address given; a redirect is refused."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Fail(f"the node answered with a redirect (HTTP {code}); refusing to follow it")


OPENER = urllib.request.build_opener(NoRedirect)


def is_loopback(url):
    host = urllib.parse.urlsplit(url).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def node_message(body):
    """The node's error text. Its 400 replies can quote the whole request or transaction first,
    so only the text after the quoted part is kept."""
    try:
        d = json.loads(body)
        d = d.get("detail") or d.get("reason") or ""
    except (ValueError, AttributeError):
        d = body.decode(errors="replace") if isinstance(body, bytes) else str(body)
    if not isinstance(d, str):
        d = json.dumps(d)
    if "ErgoTransaction(" in d:
        # "Transaction ErgoTransaction(id: ..., inputs: [...], size: N) has too high cost C":
        # the reason is what follows the quoted transaction, which ends ", size: N)"
        ends = list(re.finditer(r", size: \d+\)", d))
        if ends:
            tail = d[ends[-1].end():].strip()
            if not tail:
                return "(message withheld: it quotes the request)"
            if len(tail) <= 300:
                return "the transaction " + tail
    i = d.rfind("). ")
    if i >= 0:
        d = d[i + 3:]
    elif "Request(" in d:
        d = "(message withheld: it quotes the request)"
    return d[-400:]


class Node:
    def __init__(self, url, key_file=None):
        self.url = url.rstrip("/")
        if not is_loopback(self.url):
            print(f"keeper: WARNING: --node {self.url} is not a loopback address; requests "
                  "(and the API key, if one is given) go over the network", file=sys.stderr)
        self.key = ""
        if key_file:
            with open(key_file) as f:
                self.key = f.read().strip()

    def call(self, path, data=None):
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["api_key"] = self.key
        req = urllib.request.Request(
            self.url + path, data=None if data is None else json.dumps(data).encode(), headers=headers)
        try:
            with OPENER.open(req, timeout=90) as r:
                body = r.read()
                return json.loads(body) if body else None
        except urllib.error.HTTPError as e:
            raise Declined(f"node refused {path.split('?')[0][:80]}: HTTP {e.code}: {node_message(e.read())}")
        except (urllib.error.URLError, OSError) as e:
            raise Fail(f"cannot reach node at {self.url}: {e}")

    def height(self):
        h = self.call("/info")["fullHeight"]
        if not is_int(h) or h < 0:
            raise Fail("the node reported no full height")
        return h

    def build_height(self):
        """The full height to build at, read with the header height from one /info: refused
        while the node is still catching up with its own header chain (maxPeerHeight, a peer's
        unchecked claim, is not used)."""
        info = self.call("/info")
        h = info["fullHeight"]
        if not is_int(h) or h < 0:
            raise Fail("the node reported no full height")
        hh = info.get("headersHeight")
        if is_int(hh) and hh - h > 1:
            raise Fail(f"the node is still catching up (full height {h}, headers {hh}); nothing built")
        return h

    def box(self, box_id):
        return self.call(f"/utxo/byId/{check_id(box_id)}")

    def raw(self, box_id):
        return self.call(f"/utxo/byIdBinary/{check_id(box_id)}")["bytes"]

    def address_of(self, tree):
        try:
            check_hex(tree, "ergoTree")
            return self.call(f"/utils/ergoTreeToAddress/{tree}")["address"]
        except (Fail, KeyError, TypeError):
            return "script " + str(tree)[:24] + "..."


def items_of(r):
    return r["items"] if isinstance(r, dict) else r


# ---------------------------------------------------------------- the fund's script

def accumulation_tree(node, fund):
    """The fund's accumulation script, found in a recent block's emission transaction and
    checked against the hash the genesis emission box holds (R4 treasury, R5 liquidity fund).
    Never hard-coded."""
    g = node.call("/utxo/genesis")
    if not isinstance(g, list) or len(g) < 3 or not g[0].get("assets"):
        raise Fail("this node's genesis does not look like a YOLO genesis")
    want = dec_bytes(g[0]["additionalRegisters"][FUNDS[fund]])
    other = dec_bytes(g[0]["additionalRegisters"][FUNDS["lp" if fund == "treasury" else "treasury"]])
    if want == other:
        raise Fail("the genesis names the same accumulation script for both funds")
    tip = node.height()
    for h in range(tip, max(tip - 50, 0), -1):
        hid = check_id(node.call(f"/blocks/at/{int(h)}")[0], "block id")
        for o in node.call(f"/blocks/{hid}/transactions")["transactions"][0]["outputs"]:
            t = o.get("ergoTree")
            if isinstance(t, str) and HEX_RE.fullmatch(t) and b2b(bytes.fromhex(t)) == want:
                return t
    raise Fail(f"no {fund} accumulation output found in the last 50 blocks")


def genesis_id(node):
    """The chain a state file belongs to: the box id of the genesis emission box (element 0 of
    /utxo/genesis)."""
    return check_id(node.call("/utxo/genesis")[0]["boxId"], "genesis box id")


# ---------------------------------------------------------------- reading the chain and the pool

OVER_CAP = "of at least 0.025 YOLO over the cap"


def scan_and_select(node, tree, tip, a, pool_spent):
    """Unspent boxes at the script from the node's index, in ascending index order, as
    `fundsign.py forward` reads them, read page by page. After each page the new boxes are
    checked as present (/utxo/withPool/byIds) and everything read so far is run through
    select(). Reading stops when the batch is full (--max-boxes boxes of at least 0.025 YOLO
    chosen, or one left over the cap), when the index ends, or when --scan-limit boxes have
    been read. The boxes chosen are then checked as present once more (a box spent while later
    pages were read is dropped and the choice made again). Returns (scanned, present, selection,
    end), end one of "index", "batch", "limit"."""
    scanned, seen, present, offset, read = [], set(), {}, 0, 0

    def choose():
        return select(scanned, present, pool_spent, tree, tip, a.reserve, a.reserve_min_nano, a.max_boxes,
                      a.own_box, a.rent_margin)
    while True:
        page = min(SCAN_PAGE, a.scan_limit - read)
        items = items_of(node.call(
            f"/blockchain/box/unspent/byErgoTree?offset={offset}&limit={page}&sortDirection=asc", tree)) or []
        read += len(items)
        new = []
        for b in items:
            if b.get("boxId") not in seen:
                seen.add(b["boxId"])
                scanned.append(b)
                new.append(b["boxId"])
        present.update(present_boxes(node, [x for x in new if isinstance(x, str) and ID_RE.fullmatch(x)]))
        sel = choose()
        if len(items) < page:
            end = "index"
            break
        if sel["eligible"] >= a.max_boxes or sel["left"][OVER_CAP]:
            end = "batch"
            break
        if read >= a.scan_limit:
            # the last page was exactly full: one probe tells whether the index ended there
            more = items_of(node.call(
                f"/blockchain/box/unspent/byErgoTree?offset={offset + page}&limit=1&sortDirection=asc", tree))
            end = "limit" if more else "index"
            break
        offset += page
    ids = [b["boxId"] for b in sel["chosen"]]
    still = present_boxes(node, ids)
    gone = [x for x in ids if x not in still]
    if gone:
        for x in gone:
            present.pop(x, None)
        sel = choose()
    return scanned, present, sel, end


def present_boxes(node, ids):
    """The boxes the node holds as unspent (POST /utxo/withPool/byIds), by id. This view adds
    the pool's outputs to the UTXO set; it does NOT drop boxes the pool spends."""
    found = {}
    for i in range(0, len(ids), BYIDS_CHUNK):
        chunk = [check_id(x) for x in ids[i:i + BYIDS_CHUNK]]
        for b in node.call("/utxo/withPool/byIds", chunk) or []:
            if isinstance(b, dict) and b.get("boxId") in chunk:
                found[b["boxId"]] = b
    return found


def pool_txs(node, tree):
    """Pool transactions with an input or an output at `tree`. Paged and bounded: an unbounded
    pool means the spent check cannot be trusted, so the tool stops."""
    out, offset = [], 0
    for _ in range(POOL_MAX_PAGES):
        items = items_of(node.call(f"/transactions/unconfirmed/byErgoTree?offset={offset}&limit={POOL_PAGE}", tree))
        if not items:
            return out
        out.extend(items)
        if len(items) < POOL_PAGE:
            return out
        offset += POOL_PAGE
    raise Fail(f"the pool holds more than {POOL_PAGE * POOL_MAX_PAGES} transactions at this script; "
               "cannot check which boxes they spend, so nothing is built")


def pool_view(txs, tree, known_ids):
    """(ids spent by pool transactions, pending merges of this fund). A merge is a pool
    transaction whose output 0 is at the script and which spends a box at the script."""
    spent, merges = set(), []
    for tx in txs:
        ins = tx.get("inputs") or []
        for i in ins:
            spent.add(i.get("boxId"))
        outs = tx.get("outputs") or []
        if outs and outs[0].get("ergoTree") == tree and any(
                i.get("ergoTree") == tree or i.get("boxId") in known_ids for i in ins):
            merges.append(tx)
    return spent, merges


# ---------------------------------------------------------------- choosing (pure)

def fee_ceiling(n_eligible):
    """What the contract lets the fund give: 0.0005 YOLO per eligible input beyond the first."""
    return (n_eligible - 1) * MERGE_FEE_PER_BOX if n_eligible > 1 else 0


def out_size(value, tree_hex, height, assets=(), regs=None):
    """Serialized size of an output inside a transaction (no token ids table)."""
    n = len(vlq(value)) + len(tree_hex) // 2 + len(vlq(height)) + 1
    n += sum(1 + len(vlq(a["amount"])) for a in assets)
    n += 1 + sum(len(v) // 2 for v in (regs or {}).values())
    return n


def tx_size(tx, proof_lens):
    """Serialized size of the transaction with the given proof length per input. Each input:
    32-byte id, proof length, proof, an empty context extension (1 byte)."""
    n = len(vlq(len(tx["inputs"])))
    for i, _ in enumerate(tx["inputs"]):
        pl = proof_lens[i]
        n += 32 + len(vlq(pl)) + pl + 1
    n += len(vlq(len(tx["dataInputs"]))) + 32 * len(tx["dataInputs"])
    ids = []
    for o in tx["outputs"]:
        for a in o["assets"]:
            if a["tokenId"] not in ids:
                ids.append(a["tokenId"])
    n += len(vlq(len(ids))) + 32 * len(ids)
    n += len(vlq(len(tx["outputs"])))
    for o in tx["outputs"]:
        n += out_size(o["value"], o["ergoTree"], o["creationHeight"], o["assets"], o["additionalRegisters"])
    return n


def size_bound(n_acc, tree_hex, keeper):
    """An upper bound of the merge's size with n_acc accumulation inputs (values at 9 bytes,
    heights at 5, the keeper's signature at P2PK_PROOF_BOUND)."""
    n = 3 + n_acc * 34 + 1 + 1 + 1
    n += 9 + len(tree_hex) // 2 + 5 + 2 + 9 + len(MINER_FEE_TREE) // 2 + 5 + 2
    if keeper:
        n += 32 + 1 + P2PK_PROOF_BOUND + 1 + 9 + 36 + 5 + 2
    return n


REASONS = ("reserved for the signers' next forward", "spent by a pool transaction", "no longer unspent",
           "holding tokens (can never be merged)", "carrying registers", "too young",
           "of at least 0.025 YOLO over the cap", "dust with no room left", "at another script")


def select(scanned, present, pool_spent, tree, tip, reserve, reserve_min, max_boxes, with_keeper, rent_margin):
    """Choose the boxes to merge. `scanned` is the index's list in ascending order; `present`
    the ids the node holds unspent; `pool_spent` the ids pool transactions spend. Qualifying at
    the current height already (the wallet signs at HEIGHT = tip): no tokens, no registers,
    creationHeight <= tip - COOLDOWN - 1. Boxes of at least 0.025 YOLO first, oldest creation
    height first; dust only into room left over. A reserved box within `rent_margin` blocks of
    the storage rent age still counts toward the reserve but is not left out for it."""
    left = {r: [] for r in REASONS}
    reserved, eligible, dust = 0, [], []
    for pos, b in enumerate(scanned):
        bid = b.get("boxId")
        if b.get("ergoTree") != tree:
            left["at another script"].append(bid)
            continue
        if bid not in present:
            left["no longer unspent"].append(bid)
            continue
        b = present[bid]
        if b.get("ergoTree") != tree:
            left["at another script"].append(bid)
            continue
        if reserved < reserve and not b["assets"] and b["value"] >= reserve_min:
            reserved += 1
            near_rent = is_int(b["creationHeight"]) and b["creationHeight"] + RENT_AGE - rent_margin <= tip + 1
            if not near_rent:
                left["reserved for the signers' next forward"].append(bid)
                continue
        if bid in pool_spent:
            left["spent by a pool transaction"].append(bid)
        elif b["assets"]:
            left["holding tokens (can never be merged)"].append(bid)
        elif b["additionalRegisters"]:
            left["carrying registers"].append(bid)
        elif not is_int(b["creationHeight"]) or b["creationHeight"] > tip - COOLDOWN - 1:
            left["too young"].append(bid)
        elif b["value"] >= FEE_ELIGIBLE_MIN:
            eligible.append((b["creationHeight"], pos, b))
        else:
            dust.append((b["creationHeight"], pos, b))
    eligible.sort(key=lambda t: t[:2])
    dust.sort(key=lambda t: t[:2])
    chosen, over_cap = [], []
    for group, over in ((eligible, OVER_CAP), (dust, "dust with no room left")):
        for _, _, b in group:
            if len(chosen) < max_boxes and size_bound(len(chosen) + 1, tree, with_keeper) <= SIZE_LIMIT:
                chosen.append(b)
            else:
                left[over].append(b["boxId"])
                over_cap.append(b)
    n_el = sum(1 for b in chosen if b["value"] >= FEE_ELIGIBLE_MIN)
    return {"chosen": chosen, "eligible": n_el, "dust": len(chosen) - n_el, "left": left,
            "qualifying": len(eligible) + len(dust), "over_cap": over_cap}


# ---------------------------------------------------------------- building (pure)

def out_box(value, tree, height):
    return {"value": value, "ergoTree": tree, "creationHeight": height, "assets": [], "additionalRegisters": {}}


def min_value(o):
    """The least value the node accepts for this box: its size, as a box, times 360."""
    return (out_size(o["value"], o["ergoTree"], o["creationHeight"], o["assets"], o["additionalRegisters"])
            + 32 + 3) * MIN_VALUE_PER_BYTE


def build_merge(acc, tree, height, fee, keeper=None):
    """The merge transaction (unsigned) and its figures. acc: the accumulation boxes (full
    boxes), tree: their script, height: the node's full height (every output is dated with it),
    fee: the whole miner fee in nanoYOLO, keeper: an optional plain P2PK box of the keeper's.
    No node is involved."""
    if not acc:
        raise Fail("no accumulation boxes to merge")
    if not is_int(height) or height < 0:
        raise Fail("bad build height")
    if not is_int(fee) or fee < NODE_MIN_FEE:
        raise Fail(f"the fee must be at least the node's minimum, {coins(NODE_MIN_FEE)}")
    if fee > FEE_CAP:
        raise Fail(f"the fee must be at most {coins(FEE_CAP)}")
    ids = [b["boxId"] for b in acc] + ([keeper["boxId"]] if keeper else [])
    if len(set(ids)) != len(ids):
        raise Fail("a box is listed twice")
    for b in acc:
        check_id(b["boxId"])
        if b["ergoTree"] != tree:
            raise Fail(f"box {b['boxId'][:12]} is not at the accumulation script")
        if b["assets"]:
            raise Fail(f"box {b['boxId'][:12]} holds tokens; refusing, since they would be lost")
        if b["additionalRegisters"]:
            raise Fail(f"box {b['boxId'][:12]} carries registers; this tool merges only boxes without")
        if not is_int(b["value"]) or b["value"] <= 0:
            raise Fail(f"box {b['boxId'][:12]} has a bad value")
        if not is_int(b["creationHeight"]) or b["creationHeight"] > height - COOLDOWN - 1:
            raise Fail(f"box {b['boxId'][:12]} is too young to merge: it must be created at least "
                       f"{COOLDOWN + 1:,} blocks before the current height, where the wallet signs")
    n_el = sum(1 for b in acc if b["value"] >= FEE_ELIGIBLE_MIN)
    ceiling = fee_ceiling(n_el)
    taken = min(fee, ceiling)
    total = sum(b["value"] for b in acc)
    outputs = [out_box(total - taken, tree, height)]
    inputs = list(acc)
    change = None
    if keeper is None:
        if taken < fee:
            raise Fail(f"the merge may give at most {coins(ceiling)} to the miner ({n_el} boxes of at least "
                       f"0.025 YOLO) and the fee is {coins(fee)}: add a box of your own with --own-box "
                       "(signed from a phrase file or by the node wallet), or merge more boxes")
    else:
        check_id(keeper["boxId"])
        if not is_p2pk(keeper["ergoTree"]):
            raise Fail("the keeper box is not at a plain public key address (P2PK)")
        if keeper["assets"]:
            raise Fail("the keeper box holds tokens; refusing, since they would be lost")
        if keeper["additionalRegisters"]:
            raise Fail("the keeper box carries registers; this tool uses only a keeper box without")
        if keeper["ergoTree"] == tree:
            raise Fail("the keeper box is at the accumulation script")
        change = keeper["value"] - (fee - taken)
        if change < MIN_BOX:
            raise Fail(f"the keeper box must hold at least {coins(fee - taken + MIN_BOX)}")
        inputs.append(keeper)
        outputs.append(out_box(change, keeper["ergoTree"], height))
    outputs.append(out_box(fee, MINER_FEE_TREE, height))
    tx = {"inputs": [{"boxId": b["boxId"], "extension": {}} for b in inputs], "dataInputs": [], "outputs": outputs}
    fig = audit(tx, inputs, tree)
    return tx, fig


def audit(tx, inputs, tree):
    """Work out the figures of a merge from the transaction and its input boxes, and refuse
    anything that is not the verified layout. Used on every built and every signed merge."""
    ids = [i["boxId"] for i in tx["inputs"]]
    if ids != [b["boxId"] for b in inputs]:
        raise Fail("the inputs do not match the boxes given")
    if tx.get("dataInputs"):
        raise Fail("the merge has data inputs")
    acc = [b for b in inputs if b["ergoTree"] == tree]
    other = [b for b in inputs if b["ergoTree"] != tree]
    if not acc or len(other) > 1 or any(not is_p2pk(b["ergoTree"]) for b in other):
        raise Fail("the inputs are not accumulation boxes and at most one plain key box")
    if inputs[:len(acc)] != acc:
        raise Fail("the keeper box must come after the accumulation boxes")
    for b in inputs:
        if b["assets"]:
            raise Fail(f"input {b['boxId'][:12]} holds tokens; refusing, since they would be lost")
    for b in other:
        if b["additionalRegisters"]:
            raise Fail(f"the keeper box {b['boxId'][:12]} carries registers; refusing")
    outs = tx["outputs"]
    want = 3 if other else 2
    if len(outs) != want:
        raise Fail(f"the merge must have {want} outputs")
    o0, fee_o = outs[0], outs[-1]
    if o0["ergoTree"] != tree:
        raise Fail("output 0 is not at the accumulation script")
    if fee_o["ergoTree"] != MINER_FEE_TREE or sum(1 for o in outs if o["ergoTree"] == MINER_FEE_TREE) != 1:
        raise Fail("the merge must have exactly one miner fee output, the last")
    if other and outs[1]["ergoTree"] != other[0]["ergoTree"]:
        raise Fail("output 1 is not the keeper's change")
    for k, o in enumerate(outs):
        if not is_int(o["value"]) or o["value"] <= 0:
            raise Fail(f"output {k} has a bad value")
        if o["assets"] or o["additionalRegisters"]:
            raise Fail(f"output {k} carries tokens or registers")
        if o["value"] < min_value(o):
            raise Fail(f"output {k} holds less than the node's minimum box value")
    heights = {o["creationHeight"] for o in outs}
    if len(heights) != 1:
        raise Fail("the outputs are not all dated with the build height")
    height = heights.pop()
    total_in = sum(b["value"] for b in inputs)
    total_out = sum(o["value"] for o in outs)
    if total_in != total_out:
        raise Fail(f"inputs {total_in} and outputs {total_out} do not balance")
    acc_sum = sum(b["value"] for b in acc)
    n_el = sum(1 for b in acc if b["value"] >= FEE_ELIGIBLE_MIN)
    ceiling = fee_ceiling(n_el)
    taken = acc_sum - o0["value"]
    fee = fee_o["value"]
    if taken < 0 or taken > ceiling or fee < taken:
        raise Fail(f"output 0 is {coins(taken)} short of the boxes merged; the contract allows {coins(ceiling)}")
    if fee < NODE_MIN_FEE:
        raise Fail(f"the fee {coins(fee)} is below the node's minimum, {coins(NODE_MIN_FEE)}")
    if fee > FEE_CAP:
        raise Fail(f"the fee {coins(fee)} is above {coins(FEE_CAP)}")
    change = outs[1]["value"] if other else None
    size = tx_size(tx, [0] * len(acc) + [P2PK_PROOF_BYTES] * len(other))
    if size > SIZE_LIMIT:
        raise Fail(f"the merge is {size:,} bytes, above the relay limit of {SIZE_LIMIT:,}")
    return {"boxes": len(acc), "eligible": n_el, "dust": len(acc) - n_el, "total_in": acc_sum,
            "merged": o0["value"], "fee": fee, "taken": taken, "ceiling": ceiling,
            "keeper_in": other[0]["value"] if other else None, "keeper_pays": fee - taken if other else 0,
            "keeper_change": change, "size": size, "height": height, "last_height": height + OUT_WINDOW,
            "keeper_tree": other[0]["ergoTree"] if other else None,
            "keeper_id": other[0]["boxId"] if other else None}


def check_raw(box, raw_hex):
    """The raw bytes the wallet is given for an input must be the box that was checked: they
    hash (blake2b256) to its id and are vlq(value), the script, vlq(creation height), 0x00 (no
    tokens), 0x00 (no registers), then exactly the 32-byte transaction id and the VLQ output
    index (1 to 3 bytes). Any mismatch: nothing is signed."""
    bid = box["boxId"]
    try:
        raw = bytes.fromhex(check_hex(raw_hex, "raw box"))
    except Fail:
        raise Fail(f"the raw bytes of box {bid} are not hex; nothing signed")
    if b2b(raw).hex() != bid:
        raise Fail(f"the raw bytes of box {bid} do not hash to its id; nothing signed")
    head = (vlq(box["value"]) + bytes.fromhex(check_hex(box["ergoTree"], "ergoTree"))
            + vlq(box["creationHeight"]) + b"\x00\x00")
    if not raw.startswith(head):
        raise Fail(f"the raw bytes of box {bid} are not the box checked (value, script, creation height, no "
                   "tokens, no registers); nothing signed")
    rest = raw[len(head):]
    idx = rest[32:]
    if (len(rest) < 33 or not 1 <= len(idx) <= 3 or idx[-1] & 0x80
            or not all(c & 0x80 for c in idx[:-1])):
        raise Fail(f"the raw bytes of box {bid} do not end in a transaction id and an output index; nothing signed")
    tid, index = box.get("transactionId"), box.get("index")
    if (isinstance(tid, str) and rest[:32].hex() != tid) or (is_int(index) and read_vlq(idx, 0)[0] != index):
        raise Fail(f"the raw bytes of box {bid} name another transaction id or output index; nothing signed")


def cost_estimate_a(n):
    """Layout A's cost for n boxes from COST_TABLE["A"]: (word, cost, why), or None above the
    largest measured count. Between two measured counts the line between them, rounded up (the
    cost grows faster than the box count, so the line errs high)."""
    t = COST_TABLE["A"]
    if n in t:
        return "", t[n], f"measured for {n} boxes on a private chain, 4 Dec 2026"
    lo = max((k for k in t if k < n), default=None)
    hi = min((k for k in t if k > n), default=None)
    if hi is None:
        return None
    if lo is None:
        return "at most about ", t[hi], f"measured for {hi} boxes, the smallest measured merge"
    cost = t[lo] - (-(t[hi] - t[lo]) * (n - lo) // (hi - lo))
    return "about ", cost, f"between the measured {lo} and {hi} boxes"


def cost_line(n, layout="A"):
    """The merge's cost for n accumulation boxes in layout "A" or "B", from the measured table,
    and what the node compares with its relay limit (that cost plus one fee output)."""
    t = COST_TABLE[layout]
    if n in t:
        word, cost, why = "", t[n], f"measured for {n} boxes on a private chain, 4 Dec 2026"
    else:
        est = cost_estimate_a(n)
        if est is None:
            return f"not measured for {n} boxes (the largest measured merge is {max(COST_TABLE['A'])} boxes)"
        word, cost, why = est
        if layout == "B":
            word, cost, why = word or "about ", cost + SIGNED_BOX_COST, why + f", plus {SIGNED_BOX_COST:,} for the signed box"
    total = cost + FEE_OUTPUT_COST
    return (f"ESTIMATE {word}{cost:,} ({why}); with {FEE_OUTPUT_COST:,} for the fee output that is {total:,} of the "
            f"relay limit {RELAY_COST_LIMIT:,}")


# ---------------------------------------------------------------- keeper box

def pool_spent_at(node, tree):
    spent, _ = pool_view(pool_txs(node, tree), tree, set())
    return spent


def pick_keeper_box(node, need, wanted=None, acc_tree=None, bad=(), own_tree=None, notes=None):
    """A box of the keeper that pays `need` and gets the rest back: at a plain public key
    address (P2PK), no tokens, no registers, not spent in the pool, holding at least
    need + MIN_BOX, and not in `bad` (keeper boxes of merges that were not mined). Without
    `own_tree` it is a box of the node wallet; with `own_tree` (the phrase file's P2PK script)
    it is an unspent box at that script, read from the node's index, and never a wallet call;
    at most OWN_SCAN_LIMIT boxes are read there: when there are more, the box is chosen among
    those read (a line saying so is added to `notes`), and with none usable among them the
    keeper box must be named. Smallest usable box first, unless `wanted` names one."""
    def usable(b):
        return (is_p2pk(b["ergoTree"]) and not b["assets"] and not b["additionalRegisters"]
                and b["ergoTree"] != acc_tree and b["value"] >= need + MIN_BOX and b["boxId"] not in bad
                and (own_tree is None or b["ergoTree"] == own_tree))

    if wanted:
        if wanted in bad:
            raise Fail(f"box {wanted} was the keeper box of a merge that was not mined within its window, or that the "
                       "node declined for refused boxes; a node "
                       "that refused that merge refuses this box too: choose another box with --own-box-id")
        b = node.box(wanted)
        if not b:
            raise Fail(f"box {wanted[:12]} is not unspent on this node")
        if not is_p2pk(b["ergoTree"]):
            raise Fail("the keeper box is not at a plain public key address (P2PK); choose a box that is")
        if own_tree is not None and b["ergoTree"] != own_tree:
            raise Fail(f"box {wanted[:12]} is not at the phrase file's address {node.address_of(own_tree)}; only a box "
                       "of that key can be signed from the phrase file")
        if b["assets"]:
            raise Fail("the keeper box holds tokens; choose a box with none")
        if b["additionalRegisters"]:
            raise Fail("the keeper box carries registers; choose a box with none")
        if b["value"] < need + MIN_BOX:
            raise Fail(f"the keeper box must hold at least {coins(need + MIN_BOX)}")
        if b["boxId"] in pool_spent_at(node, b["ergoTree"]):
            raise Fail("the keeper box is already spent by a transaction in the pool")
        return b
    cands, offset, page, capped = [], 0, 500, False
    while True:
        if own_tree is None:
            items = node.call(f"/wallet/boxes/unspent?minConfirmations=1&minInclusionHeight=0&limit={page}&offset={offset}")
            items = [item["box"] for item in items]
        else:
            if offset >= OWN_SCAN_LIMIT:
                # the cap reached on a full page: one probe tells whether the index ended there
                more = items_of(node.call(
                    f"/blockchain/box/unspent/byErgoTree?offset={offset}&limit=1&sortDirection=asc", own_tree))
                capped = bool(more)
                break
            items = items_of(node.call(
                f"/blockchain/box/unspent/byErgoTree?offset={offset}&limit={page}&sortDirection=asc", own_tree)) or []
        for b in items:
            if usable(b):
                cands.append(b)
        if len(items) < page:
            break
        offset += page
    cands.sort(key=lambda b: (b["value"], b["boxId"]))
    spent_by_tree = {}
    for c in cands:
        t = c["ergoTree"]
        if t not in spent_by_tree:
            spent_by_tree[t] = pool_spent_at(node, t)
        if c["boxId"] in spent_by_tree[t]:
            continue
        try:
            b = node.box(c["boxId"])
        except Fail:
            continue
        if b and usable(b):
            if capped and notes is not None:
                notes.append(f"more than {OWN_SCAN_LIMIT:,} boxes at the phrase file's address; the keeper box was "
                             f"chosen among the first {OWN_SCAN_LIMIT:,}")
            return b
    if capped:
        raise Fail(f"more than {OWN_SCAN_LIMIT:,} boxes at the phrase file's address {node.address_of(own_tree)}; "
                   "name the keeper box with --own-box-id BOXID")
    tail = " (and that was not the keeper box of a merge that was not mined)" if bad else ""
    if own_tree is not None:
        raise Fail(f"there is no confirmed box at the phrase file's address {node.address_of(own_tree)} of at least "
                   f"{coins(need + MIN_BOX)} without tokens or registers that the pool does not already spend" + tail)
    raise Fail(f"the node wallet has no confirmed P2PK box of at least {coins(need + MIN_BOX)} without tokens "
               "that the pool does not already spend" + tail)


# ---------------------------------------------------------------- signing from a phrase file
#
# With --phrase-file the keeper box is signed here, from a wallet phrase kept in a file, the way an
# Ergo wallet signs it: no node wallet, no API key. Each step follows sigma-rust 0.28 (the crates
# ergo-lib and ergotree-interpreter), named in each function. The curve arithmetic is plain Python
# integers: slow next to a library and not constant-time, which a command-line tool run on the
# keeper's own machine can accept. A secret scalar (a key, a BIP32 parent key, the nonce) is
# multiplied by ec_mul_secret(), which runs the double-and-add over exactly 257 bits whatever the
# scalar, so the loop's length does not follow the scalar's length; it is not constant-time
# arithmetic (an addition is still skipped for a zero bit, and Python's integers take time by their
# values). ec_mul() stays for public scalars (the verifier). The secret key is derived once when the
# run starts, in phrase_public(), which drops it at once; it is derived again inside
# sign_from_phrase(), which keeps it only while it signs.

SECP_P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F   # field prime (k256 0.13 field.rs)
SECP_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141   # group order (k256 0.13 lib.rs)
SECP_G = (0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,  # generator (k256 0.13 affine.rs)
          0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)
# m/44'/429'/0'/0/0: (index, hardened) from the master key down to a wallet's first address
# (ergo-lib derivation_path.rs: purpose 44', coin 429', account 0', change 0 by EIP-3, address 0)
EIP3_PATH = ((44, True), (429, True), (0, True), (0, False), (0, False))
SOUNDNESS_BYTES = 24           # the challenge's size (ergotree-interpreter sigma_protocol.rs)
PHRASE_KEYS = ("KEEPER_MNEMONIC", "KEEPER_EXPECTED_ADDRESS", "KEEPER_MNEMONIC_PASSWORD")
PHRASE_FILE_MAX = 65_536       # a phrase file larger than this is refused
OWN_SCAN_LIMIT = 10_000        # most boxes read at the phrase file's address when choosing the keeper box
BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def ec_add(p, q):
    """Point addition on secp256k1 (y^2 = x^3 + 7); None is the point at infinity."""
    if p is None:
        return q
    if q is None:
        return p
    if p[0] == q[0]:
        if (p[1] + q[1]) % SECP_P == 0:
            return None
        lam = 3 * p[0] * p[0] * pow(2 * p[1], -1, SECP_P) % SECP_P
    else:
        lam = (q[1] - p[1]) * pow(q[0] - p[0], -1, SECP_P) % SECP_P
    x = (lam * lam - p[0] - q[0]) % SECP_P
    return x, (lam * (p[0] - x) - p[1]) % SECP_P


def ec_mul(k, p=SECP_G):
    """k times the point p (the generator by default), k taken mod n."""
    r, k = None, k % SECP_N
    while k:
        if k & 1:
            r = ec_add(r, p)
        p = ec_add(p, p)
        k >>= 1
    return r


def ec_mul_secret(k):
    """k times the generator for a secret k (a key, a BIP32 parent key, the nonce): the same point as
    ec_mul(k), with the double-and-add run over exactly 257 bits whatever k is, with no early exit.
    k is taken mod n, then n is added once, or twice when that still leaves 256 bits or fewer, so the
    scalar always has exactly 257 bits; adding n does not change the point (n times the generator is
    the point at infinity). This fixes the length of the loop; it is not constant-time arithmetic."""
    k2 = k % SECP_N + SECP_N
    if k2.bit_length() <= SECP_N.bit_length():
        k2 += SECP_N
    r, p = None, SECP_G
    for i in range(SECP_N.bit_length() + 1):
        if (k2 >> i) & 1:
            r = ec_add(r, p)
        p = ec_add(p, p)
    return r


def ec_bytes(pt):
    """A point as Ergo writes it (ergo-chain-types ec_point.rs): 33 bytes, compressed (0x02 or 0x03
    by the parity of y, then x); the point at infinity as 33 zero bytes."""
    if pt is None:
        return bytes(33)
    return bytes([2 + (pt[1] & 1)]) + pt[0].to_bytes(32, "big")


def ec_point(b):
    """The point of a 33-byte compressed public key, or None if the bytes are not one."""
    if not isinstance(b, bytes) or len(b) != 33 or b[0] not in (2, 3):
        return None
    x = int.from_bytes(b[1:], "big")
    if x >= SECP_P:
        return None
    y2 = (pow(x, 3, SECP_P) + 7) % SECP_P
    y = pow(y2, (SECP_P + 1) // 4, SECP_P)
    if y * y % SECP_P != y2:
        return None
    return x, (y if y & 1 == b[0] & 1 else SECP_P - y)


def b58encode(b):
    n, out = int.from_bytes(b, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = BASE58[r] + out
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + out


def b58decode(s):
    n = 0
    for ch in s:
        d = BASE58.find(ch)
        if d < 0:
            return None
        n = n * 58 + d
    return bytes(len(s) - len(s.lstrip("1"))) + n.to_bytes((n.bit_length() + 7) // 8, "big")


def p2pk_address(prefix, pub):
    """An address of a public key (ergotree-ir address.rs): base58 of the prefix byte (network +
    type 1, plain key), the 33-byte key, and the first 4 bytes of blake2b256 of those two."""
    body = bytes([prefix]) + pub
    return b58encode(body + b2b(body)[:4])


def address_key(addr):
    """(prefix byte, 33-byte public key) of a plain key (P2PK) address, or None when it is not one:
    wrong length, wrong checksum, another address type, or no valid key."""
    raw = b58decode(addr) if isinstance(addr, str) else None
    if raw is None or len(raw) != 38 or raw[0] & 0x0F != 1 or b2b(raw[:34])[:4] != raw[34:]:
        return None
    if ec_point(raw[1:34]) is None:
        return None
    return raw[0], raw[1:34]


def check_phrase(phrase, path):
    """The phrase must be BIP39 English: 12, 15, 18, 21 or 24 lowercase words one space apart, each
    in the word list, and the last ENT/32 bits must be the first bits of sha256 of the entropy (as
    ergo-lib mnemonic_generator.rs from_entrophy builds a phrase). Messages name the file and a
    word's place, never a word."""
    n = len(phrase.split())
    if n not in (12, 15, 18, 21, 24):
        raise Fail(f"the phrase in {path} has {n} words; 12, 15, 18, 21 or 24 expected")
    if not re.fullmatch(r"[a-z]+(?: [a-z]+)*", phrase):
        raise Fail(f"the phrase in {path} must be lowercase words one space apart, with nothing else on the line")
    bits = 0
    for k, w in enumerate(phrase.split(" "), 1):
        if w not in BIP39_INDEX:
            raise Fail(f"word {k} of the phrase in {path} is not in the BIP39 English word list")
        bits = bits << 11 | BIP39_INDEX[w]
    cs = n * 11 // 33                     # checksum bits, ENT / 32, where ENT + ENT / 32 = 11 n
    ent = (bits >> cs).to_bytes(cs * 4, "big")
    if int.from_bytes(hashlib.sha256(ent).digest(), "big") >> (256 - cs) != bits & ((1 << cs) - 1):
        raise Fail(f"the phrase in {path} fails the BIP39 checksum: a word is wrong, missing or out of place")


def bip39_seed(phrase, password):
    """ergo-lib mnemonic.rs to_seed: PBKDF2-HMAC-SHA512, 2048 rounds, the phrase as the password and
    "mnemonic" + the passphrase as the salt, both NFKD-normalised."""
    return hashlib.pbkdf2_hmac("sha512", unicodedata.normalize("NFKD", phrase).encode("utf-8"),
                               ("mnemonic" + unicodedata.normalize("NFKD", password)).encode("utf-8"), 2048)


def bip32_master(seed):
    """ergo-lib ext_secret_key.rs derive_master: HMAC-SHA512 keyed "Bitcoin seed" over the seed; the
    left half is the key, the right half the chain code. A key outside 1 .. n-1 is refused (the
    reference refuses n and above; a key of 0 has no address either)."""
    i = hmac.new(b"Bitcoin seed", seed, hashlib.sha512).digest()
    k = int.from_bytes(i[:32], "big")
    if not 0 < k < SECP_N:
        raise Fail("the phrase gives no valid master key; use another phrase")
    return k, i[32:]


def bip32_child(k, chain, index, hardened):
    """ergo-lib ext_secret_key.rs child: HMAC-SHA512 keyed by the chain code over, for a hardened
    index, 0x00 and the parent key as exactly 32 bytes (the fixed form of Ergo issue 1627, not the
    older shortened one), or else the parent's compressed public key; then the index as 4 bytes
    big-endian, the top bit set when hardened. The child key is the left half plus the parent key,
    mod n. As in the reference (BIP32), a left half of n or more, or a child key of 0, moves on to
    the next index."""
    while True:
        if hardened and index >= 2**31:
            raise Fail("BIP32 ran out of hardened indexes; use another phrase")
        data = b"\x00" + k.to_bytes(32, "big") if hardened else ec_bytes(ec_mul_secret(k))
        i = hmac.new(chain, data + ((index | 2**31) if hardened else index).to_bytes(4, "big"), hashlib.sha512).digest()
        il = int.from_bytes(i[:32], "big")
        if il < SECP_N:
            child = (il + k) % SECP_N
            if child:
                return child, i[32:]
        index += 1


def eip3_secret(seed):
    """The secret key of a wallet's first address: m/44'/429'/0'/0/0 from the seed."""
    k, chain = bip32_master(seed)
    for index, hardened in EIP3_PATH:
        k, chain = bip32_child(k, chain, index, hardened)
    return k


def read_phrase_file(path):
    """The phrase file's values, by key. Refused: a missing file, a symbolic link (opened with
    O_NOFOLLOW), anything but a regular file (opened with O_NONBLOCK, so a named pipe is refused
    instead of waited on), a file another user owns, any permission for group or others, or more
    than PHRASE_FILE_MAX bytes. Lines are KEY=value; one leading byte order mark is dropped; an
    `export ` prefix before the key is accepted; a value may be in single or double quotes, and a
    quote it opens must close at the end of the value; quote a passphrase that has leading or
    trailing spaces or a #. Blank lines and lines starting with # are skipped; comments go on their
    own lines (an unquoted value holding " #" or a tab then # is refused). Any other key starting
    with KEEPER_ is refused; other keys are ignored; a key given twice is refused. Messages name the
    file, never what is in it."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise Fail(f"the phrase file {path} is a symbolic link; refusing to read through it") from None
        if e.errno == errno.ENOENT:
            raise Fail(f"the phrase file {path} does not exist") from None
        raise Fail(f"the phrase file {path} cannot be opened ({e.strerror})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Fail(f"the phrase file {path} is not a regular file")
        if st.st_uid != os.geteuid():
            raise Fail(f"the phrase file {path} is owned by another user; it must be the keeper user's own")
        if st.st_mode & 0o077:
            raise Fail(f"the phrase file {path} is open to group or others (mode {stat.S_IMODE(st.st_mode):o}); "
                       f"it must be owner-only: chmod 600 {path}")
        data = b""
        while len(data) <= PHRASE_FILE_MAX:
            chunk = os.read(fd, PHRASE_FILE_MAX + 1 - len(data))
            if not chunk:
                break
            data += chunk
    finally:
        os.close(fd)
    if len(data) > PHRASE_FILE_MAX:
        raise Fail(f"the phrase file {path} is larger than {PHRASE_FILE_MAX:,} bytes; refusing it")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Fail(f"the phrase file {path} is not UTF-8 text") from None
    if text.startswith("\ufeff"):
        text = text[1:]
    vals = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (x.strip() for x in line.split("=", 1))
        if key.startswith("export "):
            key = key[len("export "):].strip()
        if key not in PHRASE_KEYS:
            if key.upper().startswith("KEEPER_"):
                raise Fail(f"the phrase file {path} has a KEEPER_ line that is not KEEPER_MNEMONIC, "
                           "KEEPER_EXPECTED_ADDRESS or KEEPER_MNEMONIC_PASSWORD; nothing built")
            continue
        if value[:1] in ("'", '"'):
            if len(value) < 2 or value[-1] != value[0]:
                raise Fail(f"the phrase file {path} has a value that opens a quote it does not close, or has text "
                           "after the closing quote; nothing built")
            value = value[1:-1]
        elif " #" in value or "\t#" in value:
            raise Fail(f'the phrase file {path} has a comment after a value; put comments on their own lines, and '
                       'quote a value that contains " #"; nothing built')
        if key in vals:
            raise Fail(f"the phrase file {path} sets {key} more than once")
        vals[key] = value
    return vals


def phrase_key(path):
    """(secret key, 33-byte public key, KEEPER_EXPECTED_ADDRESS or None) from the phrase file. Only
    sign_from_phrase() keeps the secret, and only while it signs; every other caller drops it at
    once. Any failure is a Fail that names the file and nothing of its content."""
    try:
        vals = read_phrase_file(path)
        phrase = vals.get("KEEPER_MNEMONIC", "")
        if not phrase:
            raise Fail(f"the phrase file {path} has no KEEPER_MNEMONIC line, or it is empty")
        check_phrase(phrase, path)
        w = eip3_secret(bip39_seed(phrase, vals.get("KEEPER_MNEMONIC_PASSWORD", "")))
        del phrase
        return w, ec_bytes(ec_mul_secret(w)), vals.get("KEEPER_EXPECTED_ADDRESS") or None
    except Fail:
        raise
    except Exception as e:
        raise Fail(f"the phrase file {path} could not be used ({type(e).__name__})") from None


def phrase_public(path):
    """The phrase file checked when the run starts: (public key, expected address or None). With
    KEEPER_EXPECTED_ADDRESS the derived key must be that address's key, or nothing is built. No
    secret is kept."""
    w, pub, expected = phrase_key(path)
    del w
    if expected is not None:
        got = address_key(expected)
        if got is None:
            raise Fail(f"KEEPER_EXPECTED_ADDRESS in the phrase file {path} is not a valid plain key (P2PK) address; "
                       "nothing built")
        if got[1] != pub:
            raise Fail(f"the phrase in {path} gives the address {p2pk_address(got[0], pub)}, not KEEPER_EXPECTED_ADDRESS "
                       f"{expected}; nothing built")
    return pub, expected


def p2pk_tree(pub):
    return "0008cd" + pub.hex()


def tx_bytes_to_sign(tx):
    """The bytes a signature covers, and whose blake2b256 is the transaction id (ergo-lib
    transaction.rs bytes_to_sign and sigma_serialize, input.rs, prover_result.rs, ergo_box.rs): the
    number of inputs; each input's box id, an empty proof (0x00) and its context extension (empty
    here: 0x00); the data inputs; the table of token ids (empty: no output here holds tokens); then
    each output: value, script, creation height, 0x00 for no tokens, 0x00 for no registers. The
    counts and numbers are VLQ. Anything this tool never builds is refused."""
    out = bytearray(vlq(len(tx["inputs"])))
    for i in tx["inputs"]:
        ext = i["extension"] if "extension" in i else (i.get("spendingProof") or {}).get("extension")
        if ext:
            raise Fail("an input carries a context extension; this tool signs only inputs without one")
        out += bytes.fromhex(check_id(i["boxId"])) + b"\x00\x00"
    dis = tx.get("dataInputs") or []
    out += vlq(len(dis))
    for d in dis:
        out += bytes.fromhex(check_id(d["boxId"]))
    out += vlq(0)
    out += vlq(len(tx["outputs"]))
    for o in tx["outputs"]:
        if o["assets"] or o["additionalRegisters"]:
            raise Fail("an output carries tokens or registers; this tool signs only outputs without")
        if not is_int(o["value"]) or o["value"] <= 0 or not is_int(o["creationHeight"]) or o["creationHeight"] < 0:
            raise Fail("an output has a bad value or creation height")
        out += vlq(o["value"]) + bytes.fromhex(check_hex(o["ergoTree"], "ergoTree")) + vlq(o["creationHeight"]) + b"\x00\x00"
    return bytes(out)


def fs_challenge(pub, commitment, message):
    """The challenge of a proof for one plain key (ergotree-interpreter fiat_shamir.rs
    fiat_shamir_tree_to_bytes and prover.rs steps 7 and 8): 0x01 (a leaf), the statement's length as
    2 bytes big-endian, the statement, the commitment's length the same way, the commitment, then
    the message; the challenge is the first 24 bytes of blake2b256 of all that. The statement is
    written as an ErgoTree with header 0x10 (version 0, constants segregated), one constant (0x01),
    of type SigmaProp (0x08), a ProveDlog (0xcd) of the 33-byte key, and a root that is the
    placeholder of constant 0 (0x73 0x00)."""
    prop = b"\x10\x01\x08\xcd" + pub + b"\x73\x00"
    s = b"\x01" + len(prop).to_bytes(2, "big") + prop + len(commitment).to_bytes(2, "big") + commitment + message
    return b2b(s)[:SOUNDNESS_BYTES]


def schnorr_sign(w, pub, message):
    """A proof that the signer knows the key of `pub` (ergotree-interpreter dlog_protocol.rs
    first_message and second_message, sig_serializer.rs serialize_sig): a = g^r, e = the challenge
    of (pub, a, message), z = r + e * w mod n; the proof is e (24 bytes) then z (32 bytes). The
    nonce r is fresh from the operating system (secrets), hashed together with the key and the
    message: never reused, never taken from the clock."""
    if ec_bytes(ec_mul_secret(w)) != pub:
        raise Fail("the key does not belong to the public key to sign for; nothing signed")
    r = 0
    while not r:
        r = int.from_bytes(hashlib.sha512(secrets.token_bytes(64) + w.to_bytes(32, "big") + b2b(message)).digest(),
                           "big") % SECP_N
    e = fs_challenge(pub, ec_bytes(ec_mul_secret(r)), message)
    z = (r + int.from_bytes(e, "big") * w) % SECP_N
    return e + z.to_bytes(32, "big")


def schnorr_verify(pub, message, proof):
    """ergotree-interpreter verifier.rs for one plain key: read e (24 bytes) and z (32 bytes),
    compute a = g^z * pub^-e (dlog_protocol.rs compute_commitment), and accept when the challenge of
    (pub, a, message) is e. Stricter than the reference, which reads a short z as if padded and
    reduces z mod n: here the proof must be exactly 56 bytes and z below n."""
    h = ec_point(pub)
    if h is None or not isinstance(proof, bytes) or len(proof) != SOUNDNESS_BYTES + 32:
        return False
    e, z = proof[:SOUNDNESS_BYTES], int.from_bytes(proof[SOUNDNESS_BYTES:], "big")
    if z >= SECP_N:
        return False
    a = ec_add(ec_mul(z), ec_mul(SECP_N - int.from_bytes(e, "big"), h))
    return hmac.compare_digest(fs_challenge(pub, ec_bytes(a), message), e)


def sign_from_phrase(tx, inputs, a):
    """Layout B signed here from the phrase file: (signed transaction, its id). The keeper box, the
    last input, must be at the phrase's key; the accumulation boxes take an empty proof. The file is
    read again and must give the key the run started with. The proof must pass schnorr_verify, and
    the signed transaction's id must be the built one's; otherwise nothing goes further."""
    if [i["boxId"] for i in tx["inputs"]] != [b["boxId"] for b in inputs]:
        raise Fail("the inputs do not match the boxes checked; nothing signed")
    if inputs[-1]["ergoTree"] != p2pk_tree(a.phrase_pub):
        raise Fail("the keeper box is not at the phrase file's address; nothing signed")
    message = tx_bytes_to_sign(tx)
    built_id = b2b(message).hex()
    w, pub, _ = phrase_key(a.phrase_file)
    try:
        if pub != a.phrase_pub:
            raise Fail(f"the phrase file {a.phrase_file} gives another key than when the run started; nothing signed")
        proof = schnorr_sign(w, pub, message)
    finally:
        del w
    if not schnorr_verify(pub, message, proof):
        raise Fail("the proof made from the phrase file does not pass this tool's check; nothing sent")
    last = len(tx["inputs"]) - 1
    signed = {"inputs": [{"boxId": i["boxId"], "spendingProof": {"proofBytes": proof.hex() if k == last else "",
                                                                  "extension": {}}}
                         for k, i in enumerate(tx["inputs"])],
              "dataInputs": [], "outputs": [dict(o) for o in tx["outputs"]]}
    again = tx_bytes_to_sign(signed)
    if b2b(again).hex() != built_id:
        raise Fail("the signed transaction's id is not the built transaction's; not sent")
    if not schnorr_verify(pub, again, bytes.fromhex(signed["inputs"][last]["spendingProof"]["proofBytes"])):
        raise Fail("the proof in the signed transaction does not pass this tool's check; not sent")
    return signed, built_id


# ---------------------------------------------------------------- state file

STATE_LAST_KEYS = {"txid", "inputs", "keeper_box", "built_height", "last_height"}


def empty_fund_state():
    return {"last": None, "suspect": [], "bad_sponsors": []}


def is_id(x):
    return isinstance(x, str) and ID_RE.fullmatch(x) is not None


def check_state(d, path):
    """The state file's shape: {"version": 1, "chain": genesis box id, "funds": {"treasury":
    {...}, "lp": {...}}}, each fund {"last": null or {txid, inputs, keeper_box, built_height,
    last_height}, "suspect": [box ids], "bad_sponsors": [box ids]}. Anything else is not this
    tool's file."""
    def bad(where):
        raise Fail(f"the state file {path} is not this tool's ({where}); it is left as it is")
    if not isinstance(d, dict) or set(d) != {"version", "chain", "funds"}:
        bad("top level")
    if not is_int(d["version"]) or d["version"] != 1:
        bad("version")
    if not is_id(d["chain"]):
        bad("chain")
    funds = d["funds"]
    if not isinstance(funds, dict) or not set(funds) <= set(FUNDS):
        bad("funds")
    for name, e in funds.items():
        if not isinstance(e, dict) or set(e) != {"last", "suspect", "bad_sponsors"}:
            bad(name)
        for k in ("suspect", "bad_sponsors"):
            if not isinstance(e[k], list) or not all(is_id(x) for x in e[k]):
                bad(f"{name}.{k}")
        last = e["last"]
        if last is not None and (
                not isinstance(last, dict) or set(last) != STATE_LAST_KEYS or not isinstance(last["txid"], str)
                or not isinstance(last["inputs"], list) or not last["inputs"] or not all(is_id(x) for x in last["inputs"])
                or not (last["keeper_box"] is None or is_id(last["keeper_box"]))
                or not is_int(last["built_height"]) or not is_int(last["last_height"])):
            bad(f"{name}.last")
    for f in FUNDS:
        funds.setdefault(f, empty_fund_state())
    return d


def load_state(path):
    """The state file, or a fresh state when there is none. A file that does not parse, or is
    not this tool's shape, is an error and is left as it is. A symbolic link is refused."""
    if os.path.islink(path):
        raise Fail(f"the state file {path} is a symbolic link; refusing to read or write through it")
    if not os.path.lexists(path):
        return {"version": 1, "chain": None, "funds": {f: empty_fund_state() for f in FUNDS}}
    try:
        with open(path) as f:
            d = json.load(f)
    except ValueError as e:
        raise Fail(f"the state file {path} does not parse ({type(e).__name__}); it is left as it is")
    return check_state(d, path)


def save_state(path, st):
    """Write the state owner-only (0600): to a temporary file in the same directory, then
    os.replace. Never through a symbolic link."""
    if os.path.islink(path):
        raise Fail(f"the state file {path} is a symbolic link; refusing to read or write through it")
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix=".keeper-state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            os.fchmod(f.fileno(), 0o600)
            json.dump(st, f, indent=1, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def state_start(node, fund, st, tip, path):
    """At the start of a run with a state file, before choosing. Drops spent boxes from
    `suspect`; then looks at the merge last sent: mined (none of its inputs unspent) -> forgotten;
    still within its window -> (stop lines, None); window closed with inputs unspent -> those
    inputs become suspects, its keeper box a bad sponsor. The changes are written to `path` only
    when it is given (a --send run); a dry run passes None and never writes the state file.
    Returns (stop lines or None, note or None)."""
    e = st["funds"][fund]
    changed, note = False, None
    if e["suspect"]:
        here = present_boxes(node, e["suspect"])
        keep = [x for x in e["suspect"] if x in here]
        if keep != e["suspect"]:
            e["suspect"], changed = keep, True
    last = e["last"]
    if last is not None:
        here = present_boxes(node, last["inputs"])
        still = [x for x in last["inputs"] if x in here]
        if not still:
            e["last"], changed = None, True
        elif tip < last["last_height"]:
            if changed and path is not None:
                save_state(path, st)
            return [f"{NAMES[fund]}: merge {last['txid']} sent earlier can still be mined up to height "
                    f"{last['last_height']} (chain at {tip}); nothing built."], None
        else:
            e["suspect"] += [x for x in still if x not in e["suspect"]]
            if last["keeper_box"] and last["keeper_box"] not in e["bad_sponsors"]:
                e["bad_sponsors"].append(last["keeper_box"])
            e["last"], changed = None, True
            note = (f"{NAMES[fund]}: merge {last['txid']} was not mined by height {last['last_height']}; its boxes "
                    f"are treated as refused somewhere ({len(still)} still unspent, marked)"
                    + (f" and its keeper box {last['keeper_box']} is not used again" if last["keeper_box"] else "")
                    + ".")
    if changed and path is not None:
        save_state(path, st)
    return None, note


# ---------------------------------------------------------------- one run

def plan(node, fund, tree, a, st=None, start=False):
    """Read the node, choose, build. Returns {"stop": [lines]} when there is nothing to do, or
    the plan: tx, input boxes, figures, summary lines. `st`: the state (with --state-file);
    `start`: the first plan of a run, which first looks at the merge last sent."""
    tip = node.build_height()
    if st is not None and start:
        stop, note = state_start(node, fund, st, tip, a.state_file if a.send else None)
        if stop:
            return {"stop": stop}
        if note:
            print(note)
    fst = st["funds"][fund] if st is not None else empty_fund_state()
    txs = pool_txs(node, tree)
    spent, _ = pool_view(txs, tree, set())
    scanned, present, sel, end = scan_and_select(node, tree, tip, a, spent)
    scan_note = f"read {len(scanned):,} boxes at the script" + {
        "index": " (to the end of the index)",
        "batch": "; stopped once a full batch was found; boxes after them were not looked at",
        "limit": f"; stopped at --scan-limit {a.scan_limit:,}; boxes after them were not looked at"}[end]
    ids = [b["boxId"] for b in scanned if isinstance(b.get("boxId"), str) and ID_RE.fullmatch(b["boxId"])]
    known = set(ids)
    _, merges = pool_view(txs, tree, known)
    if merges:
        lines = [f"{NAMES[fund]}: a merge of this fund is already in the node's pool; nothing built."]
        stale = False
        for m in merges:
            ch = (m.get("outputs") or [{}])[0].get("creationHeight")
            mid = m.get("id", "?")
            if is_int(ch) and tip + 1 > ch + OUT_WINDOW:
                stale = True
                lines.append(f"  {mid}: outputs dated {ch}; its window closed at height {ch + OUT_WINDOW} (chain at "
                             f"{tip}). It will never be mined: treat it as refused somewhere, and once it has left "
                             "the pool rebuild with --own-box.")
                kb = [i.get("boxId") for i in m.get("inputs") or []
                      if i.get("ergoTree") != tree and i.get("boxId") not in known]
                if kb:
                    lines.append(f"  its keeper box {', '.join(str(x) for x in kb)} is refused too wherever the merge "
                                 "was: rebuild with a different box of your own (--own-box-id BOXID).")
            elif is_int(ch):
                lines.append(f"  {mid}: can be mined up to height {ch + OUT_WINDOW} (chain at {tip}).")
            else:
                lines.append(f"  {mid}")
        if stale:
            raise Fail("\n".join(lines))
        return {"stop": lines}
    left_lines = [f"  left out          {len(v):,} {k}" for k, v in sel["left"].items() if v]
    tok = sel["left"]["holding tokens (can never be merged)"]
    if tok:
        left_lines.append("  boxes with tokens " + ", ".join(t[:16] + "..." for t in tok[:5]) + (" and more" if len(tok) > 5 else ""))
    chosen = sel["chosen"]
    head = f"{NAMES[fund]} accumulation, chain at height {tip}:"
    short = "; ".join(f"{len(v):,} {k}" for k, v in sel["left"].items() if v) or "none"

    def cut(what):
        return Fail(f"{head} {what}, but the scan stopped at --scan-limit {a.scan_limit:,}: it read "
                    f"{len(scanned):,} boxes at the script (left out: {short}) and boxes after them were not "
                    "looked at; nothing built. Raise --scan-limit to look further.")
    if not chosen:
        if end == "limit":
            raise cut("nothing qualifies among the boxes read")
        return {"stop": [f"{head} nothing qualifies at the current height; nothing built "
                         f"({scan_note}; left out: {short})."]}
    oldest = min(b["creationHeight"] for b in chosen)
    near_rent = oldest + RENT_AGE - a.rent_margin <= tip + 1
    if sel["eligible"] < a.min_boxes and not a.allow_small and not near_rent:
        if end == "limit":
            raise cut(f"only {sel['eligible']} box(es) of at least 0.025 YOLO qualify among the boxes read "
                      f"({sel['dust']} dust), below --min-boxes {a.min_boxes}")
        return {"stop": [f"{head} only {sel['eligible']} box(es) of at least 0.025 YOLO qualify, below "
                         f"--min-boxes {a.min_boxes}; nothing built ({sel['dust']} dust; {scan_note}; "
                         f"left out: {short}). A smaller merge needs --allow-small."]}
    sus = [b["boxId"] for b in chosen if b["boxId"] in set(fst["suspect"])]
    if sus and not a.own_box:
        raise Fail(f"{head} {len(sus)} box(es) of this batch were in a merge that was not mined within its window, "
                   "or that the node declined because it had refused them; "
                   "a node that refused them admits them only beside a signed plain key box: rerun with --own-box "
                   "--api-key-file FILE or --own-box --phrase-file FILE (or --own-box-id BOXID); nothing built.")
    keeper, keeper_notes = None, []
    if a.own_box:
        taken = min(a.fee_nano, fee_ceiling(sel["eligible"]))
        avoid = {x for e in st["funds"].values() for x in e["bad_sponsors"]} if st is not None else set()
        keeper = pick_keeper_box(node, a.fee_nano - taken, a.own_box_id, tree, avoid, own_tree=phrase_tree_of(a),
                                 notes=keeper_notes)
    tx, fig = build_merge(chosen, tree, tip, a.fee_nano, keeper)
    lines = summary(node, fund, tree, fig, sel, a, near_rent, oldest)
    lines += [f"  keeper choice     {n}" for n in keeper_notes]
    lines += left_lines + [f"  scan              {scan_note}"]
    urgent = [b for b in sel["over_cap"] if b["creationHeight"] + RENT_AGE - a.rent_margin <= tip + 1]
    if urgent:
        lines.append(f"  WARNING           {len(urgent)} qualifying box(es) left over the cap are within "
                     f"{a.rent_margin:,} blocks of the storage rent age; run again after this merge")
    return {"tx": tx, "inputs": chosen + ([keeper] if keeper else []), "fig": fig, "sel": sel, "lines": lines,
            "keeper": keeper, "tip": tip}


def phrase_tree_of(a):
    """The phrase file's plain key script with --phrase-file, else None."""
    pub = getattr(a, "phrase_pub", None)
    return p2pk_tree(pub) if pub is not None else None


def phrase_note(node, a):
    """What the run says about the phrase file's address: checked against KEEPER_EXPECTED_ADDRESS, or not.
    The key was compared when the run started; here the node's writing of the derived address must be
    the very string KEEPER_EXPECTED_ADDRESS gives (same network prefix), or nothing is built. When the
    node gives no address, the prefix is not compared and the note says so."""
    addr = node.address_of(phrase_tree_of(a))
    rendered = not addr.startswith("script ")        # address_of's text when the node gave no address
    if a.phrase_expected is not None:
        if not rendered:
            return (f"the phrase file {a.phrase_file} gives the key of the KEEPER_EXPECTED_ADDRESS it names "
                    f"({a.phrase_expected}); the node did not give the address, so its network prefix was not compared")
        if addr != a.phrase_expected:
            raise Fail(f"the phrase in {a.phrase_file} gives the key of KEEPER_EXPECTED_ADDRESS {a.phrase_expected}, but "
                       f"that address is written for another network: this node writes it {addr}; correct the file; "
                       "nothing built")
        return f"the phrase file {a.phrase_file} gives {addr}, the KEEPER_EXPECTED_ADDRESS it names"
    return (f"the phrase file {a.phrase_file} gives {addr}; the file names no KEEPER_EXPECTED_ADDRESS, so this "
            f"address was not checked against one; its public key is {a.phrase_pub.hex()}")


def summary(node, fund, tree, f, sel, a, near_rent, oldest):
    signer = "signed from the phrase file" if phrase_tree_of(a) is not None else "signed by the node wallet"
    lay = f"B, with a box of the keeper's own, {signer}" if f["keeper_in"] is not None \
        else "A, accumulation boxes only, sent unsigned"
    L = [f"{NAMES[fund]} accumulation: MERGE (layout {lay})",
         f"  boxes in          {f['boxes']} ({f['eligible']} of at least 0.025 YOLO, {f['dust']} dust)",
         f"  total in          {coins(f['total_in'])}",
         f"  merged box        {coins(f['merged'])} to {node.address_of(tree)} (output 0; no tokens, no registers)",
         f"  miner fee         {coins(f['fee'])} to the miner fee script (one output, no tokens)",
         f"  taken from fund   {coins(f['taken'])}; the contract's ceiling here is {coins(f['ceiling'])}"
         + (f" ({f['eligible'] - 1} x 0.0005)" if f["eligible"] > 1 else " (fewer than two boxes of at least 0.025 YOLO)")]
    if f["keeper_in"] is not None:
        L.append(f"  keeper box        {coins(f['keeper_in'])} from {node.address_of(f['keeper_tree'])} "
                 f"(box {f['keeper_id']}): pays "
                 f"{coins(f['keeper_pays'])}, gets back {coins(f['keeper_change'])} (output 1)")
        if phrase_tree_of(a) is not None:
            L.append(f"  signer            {phrase_note(node, a)}")
    else:
        L.append("  keeper box        none")
    L.append(f"  size              {f['size']:,} bytes, computed (relay limit {SIZE_LIMIT:,})"
             + ("; the keeper's signature counted at 56 bytes" if f["keeper_in"] is not None else ""))
    L.append(f"  cost              {cost_line(f['boxes'], 'B' if f['keeper_in'] is not None else 'A')}")
    L.append(f"  built at height   {f['height']}; every output dated {f['height']}; it can be mined at heights "
             f"{f['height'] + 1} to {f['last_height']}")
    if sel["eligible"] < a.min_boxes:
        why = (f"the oldest box (created at {oldest}) is within {a.rent_margin:,} blocks of the storage rent age"
               if near_rent else "--allow-small")
        L.append(f"  small merge       {sel['eligible']} box(es) of at least 0.025 YOLO, below --min-boxes "
                 f"{a.min_boxes}: built because of {why}")
    return L


def same_merge(p, q):
    return ([i["boxId"] for i in p["tx"]["inputs"]] == [i["boxId"] for i in q["tx"]["inputs"]]
            and [(o["value"], o["ergoTree"]) for o in p["tx"]["outputs"]]
            == [(o["value"], o["ergoTree"]) for o in q["tx"]["outputs"]])


def unsigned_for_send(tx):
    """Layout A as POST /transactions takes it: every input with an empty proof."""
    return {"inputs": [{"boxId": i["boxId"], "spendingProof": {"proofBytes": "", "extension": {}}} for i in tx["inputs"]],
            "dataInputs": [], "outputs": [dict(o) for o in tx["outputs"]]}


def same_transaction(built, signed):
    """The signed transaction must be the one built: same inputs in the same order, no data
    inputs, identical outputs."""
    if not isinstance(signed, dict):
        raise Fail("the wallet returned no transaction")
    if [i.get("boxId") for i in signed.get("inputs") or []] != [i["boxId"] for i in built["inputs"]]:
        raise Fail("the signed transaction has different inputs from the one built; not sent")
    if signed.get("dataInputs"):
        raise Fail("the signed transaction has data inputs; not sent")
    so, bo = signed.get("outputs") or [], built["outputs"]
    keys = ("value", "ergoTree", "creationHeight", "assets", "additionalRegisters")
    if len(so) != len(bo) or any({k: s.get(k) for k in keys} != {k: b[k] for k in keys} for s, b in zip(so, bo)):
        raise Fail("the signed transaction has different outputs from the one built; not sent")


def confirm(lines, a, verb):
    print("\n".join(lines))
    if a.yes:
        return
    if not sys.stdin.isatty():
        raise Fail(f"refusing to {verb} without confirmation; rerun with --yes after reading the summary")
    if input(f"\nType YES to {verb}: ").strip() != "YES":
        raise Fail("stopped")


def run(node, a):
    """One run. With a state file, PATH.lock is held (flock, exclusive) from before the state is
    read until the run returns: two runs sharing one state file would erase each other's record."""
    lock = None
    if a.state_file:
        lock = os.open(a.state_file + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        if lock is not None:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Fail("another keeper run holds the state file; nothing done")
        run_locked(node, a)
    finally:
        if lock is not None:
            os.close(lock)


def run_locked(node, a):
    st = load_state(a.state_file) if a.state_file else None
    tree = accumulation_tree(node, a.fund)
    if st is not None:
        chain = genesis_id(node)
        if st["chain"] is None:
            st["chain"] = chain
        elif st["chain"] != chain:
            raise Fail(f"the state file {a.state_file} belongs to another chain (genesis box {st['chain'][:12]}..., "
                       f"this node's {chain[:12]}...); it is left as it is")
    phrase = phrase_tree_of(a) is not None
    if phrase:
        note = phrase_note(node, a)        # refuses an expected address of another network, before anything is built
        if a.phrase_expected is None:
            print(f"keeper: {note}.")
    p = plan(node, a.fund, tree, a, st, start=True)
    if "stop" in p:
        print("\n".join(p["stop"]))
        return
    if p["keeper"] is None:
        # Layout A: the node's own check of the unsigned merge (scripts, relay cost). It returns
        # only the id and does not apply the node's minimum fee, which audit() checks.
        txid = node.call("/transactions/check", unsigned_for_send(p["tx"]))
        p["lines"].append(f"  node check        accepted by this node's check (id {txid})")
    elif phrase:
        p["lines"].append("  node check        after signing (the keeper box is signed from the phrase file first)")
    else:
        p["lines"].append("  node check        after signing (the wallet must sign the keeper box first)")
    if not a.send:
        print("\n".join(p["lines"]))
        print("\ndry run: nothing sent. Add --send to send it.")
        return
    confirm(p["lines"], a, "send this merge")
    for _ in range(3):
        tip = node.build_height()
        left = p["fig"]["last_height"] - tip
        if left >= 2:
            break
        print(f"\nonly {max(left, 0)} block(s) of the merge's window left (chain at {tip}); building it again")
        q = plan(node, a.fund, tree, a, st)
        if "stop" in q:
            print("\n".join(q["stop"]))
            return
        if not same_merge(p, q):
            confirm(q["lines"], a, "send this rebuilt merge")
        p = q
    else:
        raise Fail("the chain moved too fast to send the merge within its window; run again")
    tx = p["tx"]
    local_id = None
    if p["keeper"] is None:
        signed = unsigned_for_send(tx)
    else:
        if [i["boxId"] for i in tx["inputs"]] != [b["boxId"] for b in p["inputs"]]:
            raise Fail("the inputs do not match the boxes checked; nothing signed")
        raws = [node.raw(i["boxId"]) for i in tx["inputs"]]
        for b, r in zip(p["inputs"], raws):
            check_raw(b, r)
        if phrase:
            signed, local_id = sign_from_phrase(tx, p["inputs"], a)
        else:
            signed = node.call("/wallet/transaction/sign", {"tx": tx, "inputsRaw": raws, "dataInputsRaw": []})
        same_transaction(tx, signed)
        audit({"inputs": signed["inputs"], "dataInputs": signed.get("dataInputs") or [],
               "outputs": [{k: o[k] for k in ("value", "ergoTree", "creationHeight", "assets", "additionalRegisters")}
                           for o in signed["outputs"]]}, p["inputs"], tree)
    checked = node.call("/transactions/check", signed)
    if local_id is not None and checked != local_id:
        raise Fail(f"the node's check gives the id {checked}, but this tool computed {local_id} for the transaction it "
                   "signed; not sent")
    f = p["fig"]
    fs = st["funds"][a.fund] if st is not None else None
    acc_ids = [b["boxId"] for b in p["inputs"] if b["ergoTree"] == tree]
    kid = p["keeper"]["boxId"] if p["keeper"] else None
    if fs is not None:
        # the record is written before the send: a send whose record is lost is sent again
        fs["last"] = {
            "txid": str(checked), "inputs": acc_ids, "keeper_box": kid,
            "built_height": f["height"], "last_height": f["last_height"]}
        try:
            save_state(a.state_file, st)
        except (OSError, Fail) as e:
            raise Fail(f"merge {checked}: the state file {a.state_file} could not be written ({e}); nothing sent")
    try:
        sent = node.call("/transactions", signed)
    except Declined as e:
        text = str(e)
        refused = REFUSED_MARK in text
        count = re.search(r"it spends (\d+) box\(es\) refused", text)
        # in layout B the keeper box is signed plain P2PK, so a refusal proves the keeper box is refused;
        # with a count of 1 no accumulation box is
        only_keeper = refused and kid is not None and count is not None and int(count.group(1)) == 1
        saved, save_err, last_height = True, None, None
        if fs is not None:
            last_height = fs["last"]["last_height"]
            if refused:
                # the node refused these boxes before: mark them as a merge not mined would be
                if not only_keeper:
                    fs["suspect"] += [x for x in acc_ids if x not in fs["suspect"]]
                if kid and kid not in fs["bad_sponsors"]:
                    fs["bad_sponsors"].append(kid)
            fs["last"] = None
            try:
                save_state(a.state_file, st)
            except (OSError, Fail) as err:
                saved, save_err = False, err
        if not refused:
            raise
        if fs is None:
            more = ("Run again with --own-box-id BOXID naming a different box of your own" if kid else
                    "Run again with --own-box --phrase-file FILE (or --api-key-file FILE)")
        elif not saved:
            more = (f"The state file {a.state_file} could not be written ({save_err}): its record of this merge "
                    f"stays, so the next run waits until height {last_height} and then marks these boxes")
        elif only_keeper:
            more = (f"The keeper box is now marked in {a.state_file}; run again with --own-box-id BOXID naming a "
                    "different box of your own")
        elif kid:
            more = (f"These boxes and the keeper box are now marked in {a.state_file}; run again with --own-box-id "
                    "BOXID naming a different box of your own")
        else:
            more = (f"These boxes are now marked in {a.state_file}; run again with --own-box --phrase-file FILE "
                    "(or --api-key-file FILE)")
        raise Declined(text + ("" if text.endswith(".") else ".") + " " + more) from e
    except Fail as e:
        raise Fail(f"{e}. The outcome of the send is unknown"
                   + (f"; the record of merge {checked} was kept in {a.state_file}" if fs is not None else "") + ".")
    print(f"\nsent: {sent}")
    if checked != sent:
        print(f"keeper: WARNING: the node's check gave id {checked} and the send gave {sent}", file=sys.stderr)
        if fs is not None:
            fs["last"]["txid"] = str(sent)
            try:
                save_state(a.state_file, st)
            except (OSError, Fail):
                pass
    print(f"it must be mined by height {f['last_height']} (outputs dated {f['height']}).")
    if p["keeper"] is None:
        print("If it is not in a block by then, treat it as refused somewhere: its boxes may be refused by the miner "
              "that met it. Once it has left the pool, rebuild it with a signed box of your own: "
              f"keeper.py {a.fund} --own-box --send --phrase-file FILE (or --api-key-file FILE)")
    else:
        kid = p["keeper"]["boxId"]
        how = "--phrase-file FILE" if phrase else "--api-key-file FILE"
        print(f"If it is not in a block by then, treat it as refused somewhere: its boxes and its keeper box {kid} "
              "may be refused by the miner that met it. Once it has left the pool, rebuild it with a different box "
              f"of your own: keeper.py {a.fund} --own-box-id BOXID --send {how} (BOXID not {kid})")


def parser():
    ap = argparse.ArgumentParser(prog="keeper.py", description=__doc__.split("\n\n")[0],
                                 epilog="The --fee default is decided (operator, 4 Dec 2026): 0.001 YOLO flat, the "
                                        "node's minimum; it goes to the block's miner out of the merged value, up to "
                                        "the contract's ceiling (0.0005 YOLO for each box of at least 0.025 YOLO "
                                        "beyond the first); with --own-box the keeper box pays any rest. The "
                                        "--own-box default (off) is still the operator's open decision. See the "
                                        "module docstring for the whole rule.")
    ap.add_argument("fund", choices=["treasury", "lp"], help="which fund's accumulation boxes to merge")
    ap.add_argument("--node", default="http://127.0.0.1:9153", help="the node's API address (default %(default)s)")
    ap.add_argument("--api-key-file", help="file holding the node API key: with --own-box, the keeper box is a box "
                    "of the node wallet, signed by it. Not with --phrase-file")
    ap.add_argument("--phrase-file", metavar="FILE", help="with --own-box, sign the keeper box here from the wallet "
                    "phrase in FILE, with no node wallet and no API key; the keeper box is a box at the phrase's first "
                    "address (m/44'/429'/0'/0/0). FILE is owner-only (chmod 600), with the line KEEPER_MNEMONIC=<the "
                    "words> and optional lines KEEPER_EXPECTED_ADDRESS=<address> (checked: nothing is built if the "
                    "phrase gives another key or the address is written for another network; without it the "
                    "address is printed, not checked) and "
                    "KEEPER_MNEMONIC_PASSWORD=<BIP39 passphrase, default none>. An export prefix is accepted; any "
                    "other KEEPER_ key is refused; comments go on their own lines; quote a passphrase that has "
                    "leading or trailing spaces or a #. The phrase is checked against the "
                    "BIP39 English word list and its checksum. Not with --api-key-file")
    ap.add_argument("--fee", default="0.001", help="the whole miner fee in YOLO (default 0.001, the node's minimum). "
                    "The merge gives at most the contract's ceiling; a keeper box pays the rest")
    ap.add_argument("--own-box", action="store_true", help="add a box of the keeper's own (plain key, no tokens, "
                    "no registers), signed from --phrase-file or by the node wallet with --api-key-file (layout B; "
                    "exactly one of the two). Off by default (layout A, unsigned)")
    ap.add_argument("--own-box-id", metavar="BOXID", help="the keeper box to add (implies --own-box; default: the "
                    "smallest usable one)")
    ap.add_argument("--max-boxes", type=int, default=50, help="most accumulation boxes in one merge (default 50, "
                    f"at most {MAX_BOXES_LIMIT}: the cost grows faster than the box count (about 2.8 times from 100 "
                    f"to 200 boxes), and 50 boxes cost "
                    f"about 153,000 of the {RELAY_COST_LIMIT:,} limit)")
    ap.add_argument("--min-boxes", type=int, default=3, help="build only when at least this many boxes of at least "
                    "0.025 YOLO qualify (default 3: the fewest that pay the 0.001 fee; below 3 needs --allow-small). "
                    "Qualifying: no tokens, no registers, created at least 20,161 blocks before the current height")
    ap.add_argument("--allow-small", action="store_true", help="merge even when fewer than --min-boxes qualify "
                    "(needs --own-box when the merge cannot pay the fee)")
    ap.add_argument("--rent-margin", type=int, default=20160, help="build a small merge anyway when the oldest box "
                    "chosen is within this many blocks of the one-year rent age (default 20160, one week)")
    ap.add_argument("--reserve", type=int, default=FUNDSIGN_MAX_BOXES, help="leave the first this many boxes that "
                    "`fundsign.py forward` would take (default 50, its --max-boxes); a reserved box within "
                    "--rent-margin blocks of the storage rent age still counts toward the reserve but may be merged")
    ap.add_argument("--reserve-min-box", default=FUNDSIGN_MIN_BOX, help="the --min-box the signers forward with "
                    "(default 0.01, fundsign.py's default)")
    ap.add_argument("--scan-limit", type=int, default=100000, help="hard cap on the boxes read at the script "
                    "(default 100000). The scan normally stops once a full batch is found, or at the end of the "
                    "index; reaching this cap with no merge built is an error (exit 1)")
    ap.add_argument("--send", action="store_true", help="send after a typed YES (default: dry run)")
    ap.add_argument("--yes", action="store_true", help="with --send: do not ask (unattended runs; needs --state-file)")
    ap.add_argument("--state-file", metavar="PATH", help="JSON file (written owner-only) where the tool remembers the "
                    "merge it sent, so a merge that was not mined is not sent again blindly; needed with --yes")
    return ap


def check_args(a):
    """Validate the options before any node call; fills fee_nano, reserve_min_nano, and phrase_pub and
    phrase_expected (None without --phrase-file, whose file is read and checked here)."""
    a.fee_nano = to_nano(a.fee)
    a.reserve_min_nano = to_nano(a.reserve_min_box)
    if a.fee_nano < NODE_MIN_FEE:
        raise Fail(f"--fee must be at least the node's minimum, {coins(NODE_MIN_FEE)}")
    if a.fee_nano > FEE_CAP:
        raise Fail(f"--fee must be at most {coins(FEE_CAP)}")
    for name in ("max_boxes", "min_boxes", "scan_limit"):
        if getattr(a, name) < 1:
            raise Fail(f"--{name.replace('_', '-')} must be at least 1")
    for name in ("reserve", "rent_margin"):
        if getattr(a, name) < 0:
            raise Fail(f"--{name.replace('_', '-')} must not be negative")
    if a.min_boxes < 3 and not a.allow_small:
        raise Fail("--min-boxes below 3 needs --allow-small: a merge of fewer than three boxes of at least 0.025 YOLO "
                   "cannot pay the node's minimum fee from the fund, so the keeper box pays for it")
    if a.max_boxes > MAX_BOXES_LIMIT:
        raise Fail(f"--max-boxes must be at most {MAX_BOXES_LIMIT}: the node refuses a merge of 197 boxes on cost "
                   f"(relay limit {RELAY_COST_LIMIT:,})")
    if a.max_boxes < a.min_boxes and not a.allow_small:
        raise Fail("--max-boxes is below --min-boxes, so nothing could ever be merged")
    if a.own_box_id:
        check_id(a.own_box_id)
        a.own_box = True
    if a.api_key_file and a.phrase_file:
        raise Fail("--api-key-file and --phrase-file are two ways to sign the keeper box; give one, not both")
    if a.phrase_file and not a.own_box:
        raise Fail("--phrase-file signs a keeper box: it needs --own-box or --own-box-id")
    if a.own_box and not a.api_key_file and not a.phrase_file:
        raise Fail("--own-box needs a way to sign the keeper box: --phrase-file FILE (a wallet phrase kept in a file) "
                   "or --api-key-file FILE (the node wallet)")
    if a.yes and not a.send:
        raise Fail("--yes is for --send only")
    if a.yes and not a.state_file:
        raise Fail("--yes needs --state-file: unattended runs need a state file so a merge that was not mined is "
                   "not sent again blindly")
    if a.phrase_file:
        no_core_dumps()
    a.phrase_pub, a.phrase_expected = phrase_public(a.phrase_file) if a.phrase_file else (None, None)
    return a


def no_core_dumps():
    """With --phrase-file, before the file is first read: no core file (it would hold the phrase, the
    seed and the key if the process crashed). Where the platform has no such limit, or setting it
    fails, the run goes on."""
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except Exception:
        pass


def main(argv=None):
    a = parser().parse_args(argv)
    try:
        check_args(a)
        run(Node(a.node, a.api_key_file), a)
    except Fail as e:
        print(f"keeper: {e}", file=sys.stderr)
        return 1
    except FileNotFoundError as e:
        print(f"keeper: file not found: {e.filename}", file=sys.stderr)
        return 1
    except (ValueError, KeyError, TypeError, IndexError, AttributeError) as e:
        print(f"keeper: malformed node reply ({type(e).__name__}: {e})", file=sys.stderr)
        return 1
    except EOFError:
        print("keeper: no answer (end of input); nothing sent", file=sys.stderr)
        return 1
    except (OSError, http.client.HTTPException) as e:
        print(f"keeper: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


# The BIP39 English word list, copied from sigma-rust (ergo-lib 0.28.0, src/wallet/wordlist/english.txt,
# sha256 2f5eed53a4727b4bf8880d8f3f199efc90e58503646d9ff8eff3a2ed3b24dbda over the file); the bip39 2.2.2
# crate's list (src/language/english.rs) is the same 2,048 words. The tests check the copy.
BIP39_WORDS = tuple("""
abandon ability able about above absent absorb abstract absurd abuse access accident account accuse achieve
acid acoustic acquire across act action actor actress actual adapt add addict address adjust admit adult
advance advice aerobic affair afford afraid again age agent agree ahead aim air airport aisle alarm album
alcohol alert alien all alley allow almost alone alpha already also alter always amateur amazing among
amount amused analyst anchor ancient anger angle angry animal ankle announce annual another answer antenna
antique anxiety any apart apology appear apple approve april arch arctic area arena argue arm armed armor
army around arrange arrest arrive arrow art artefact artist artwork ask aspect assault asset assist assume
asthma athlete atom attack attend attitude attract auction audit august aunt author auto autumn average
avocado avoid awake aware away awesome awful awkward axis baby bachelor bacon badge bag balance balcony
ball bamboo banana banner bar barely bargain barrel base basic basket battle beach bean beauty because
become beef before begin behave behind believe below belt bench benefit best betray better between beyond
bicycle bid bike bind biology bird birth bitter black blade blame blanket blast bleak bless blind blood
blossom blouse blue blur blush board boat body boil bomb bone bonus book boost border boring borrow boss
bottom bounce box boy bracket brain brand brass brave bread breeze brick bridge brief bright bring brisk
broccoli broken bronze broom brother brown brush bubble buddy budget buffalo build bulb bulk bullet bundle
bunker burden burger burst bus business busy butter buyer buzz cabbage cabin cable cactus cage cake call
calm camera camp can canal cancel candy cannon canoe canvas canyon capable capital captain car carbon card
cargo carpet carry cart case cash casino castle casual cat catalog catch category cattle caught cause
caution cave ceiling celery cement census century cereal certain chair chalk champion change chaos chapter
charge chase chat cheap check cheese chef cherry chest chicken chief child chimney choice choose chronic
chuckle chunk churn cigar cinnamon circle citizen city civil claim clap clarify claw clay clean clerk
clever click client cliff climb clinic clip clock clog close cloth cloud clown club clump cluster clutch
coach coast coconut code coffee coil coin collect color column combine come comfort comic common company
concert conduct confirm congress connect consider control convince cook cool copper copy coral core corn
correct cost cotton couch country couple course cousin cover coyote crack cradle craft cram crane crash
crater crawl crazy cream credit creek crew cricket crime crisp critic crop cross crouch crowd crucial cruel
cruise crumble crunch crush cry crystal cube culture cup cupboard curious current curtain curve cushion
custom cute cycle dad damage damp dance danger daring dash daughter dawn day deal debate debris decade
december decide decline decorate decrease deer defense define defy degree delay deliver demand demise
denial dentist deny depart depend deposit depth deputy derive describe desert design desk despair destroy
detail detect develop device devote diagram dial diamond diary dice diesel diet differ digital dignity
dilemma dinner dinosaur direct dirt disagree discover disease dish dismiss disorder display distance divert
divide divorce dizzy doctor document dog doll dolphin domain donate donkey donor door dose double dove
draft dragon drama drastic draw dream dress drift drill drink drip drive drop drum dry duck dumb dune
during dust dutch duty dwarf dynamic eager eagle early earn earth easily east easy echo ecology economy
edge edit educate effort egg eight either elbow elder electric elegant element elephant elevator elite else
embark embody embrace emerge emotion employ empower empty enable enact end endless endorse enemy energy
enforce engage engine enhance enjoy enlist enough enrich enroll ensure enter entire entry envelope episode
equal equip era erase erode erosion error erupt escape essay essence estate eternal ethics evidence evil
evoke evolve exact example excess exchange excite exclude excuse execute exercise exhaust exhibit exile
exist exit exotic expand expect expire explain expose express extend extra eye eyebrow fabric face faculty
fade faint faith fall false fame family famous fan fancy fantasy farm fashion fat fatal father fatigue
fault favorite feature february federal fee feed feel female fence festival fetch fever few fiber fiction
field figure file film filter final find fine finger finish fire firm first fiscal fish fit fitness fix
flag flame flash flat flavor flee flight flip float flock floor flower fluid flush fly foam focus fog foil
fold follow food foot force forest forget fork fortune forum forward fossil foster found fox fragile frame
frequent fresh friend fringe frog front frost frown frozen fruit fuel fun funny furnace fury future gadget
gain galaxy gallery game gap garage garbage garden garlic garment gas gasp gate gather gauge gaze general
genius genre gentle genuine gesture ghost giant gift giggle ginger giraffe girl give glad glance glare
glass glide glimpse globe gloom glory glove glow glue goat goddess gold good goose gorilla gospel gossip
govern gown grab grace grain grant grape grass gravity great green grid grief grit grocery group grow grunt
guard guess guide guilt guitar gun gym habit hair half hammer hamster hand happy harbor hard harsh harvest
hat have hawk hazard head health heart heavy hedgehog height hello helmet help hen hero hidden high hill
hint hip hire history hobby hockey hold hole holiday hollow home honey hood hope horn horror horse hospital
host hotel hour hover hub huge human humble humor hundred hungry hunt hurdle hurry hurt husband hybrid ice
icon idea identify idle ignore ill illegal illness image imitate immense immune impact impose improve
impulse inch include income increase index indicate indoor industry infant inflict inform inhale inherit
initial inject injury inmate inner innocent input inquiry insane insect inside inspire install intact
interest into invest invite involve iron island isolate issue item ivory jacket jaguar jar jazz jealous
jeans jelly jewel job join joke journey joy judge juice jump jungle junior junk just kangaroo keen keep
ketchup key kick kid kidney kind kingdom kiss kit kitchen kite kitten kiwi knee knife knock know lab label
labor ladder lady lake lamp language laptop large later latin laugh laundry lava law lawn lawsuit layer
lazy leader leaf learn leave lecture left leg legal legend leisure lemon lend length lens leopard lesson
letter level liar liberty library license life lift light like limb limit link lion liquid list little live
lizard load loan lobster local lock logic lonely long loop lottery loud lounge love loyal lucky luggage
lumber lunar lunch luxury lyrics machine mad magic magnet maid mail main major make mammal man manage
mandate mango mansion manual maple marble march margin marine market marriage mask mass master match
material math matrix matter maximum maze meadow mean measure meat mechanic medal media melody melt member
memory mention menu mercy merge merit merry mesh message metal method middle midnight milk million mimic
mind minimum minor minute miracle mirror misery miss mistake mix mixed mixture mobile model modify mom
moment monitor monkey monster month moon moral more morning mosquito mother motion motor mountain mouse
move movie much muffin mule multiply muscle museum mushroom music must mutual myself mystery myth naive
name napkin narrow nasty nation nature near neck need negative neglect neither nephew nerve nest net
network neutral never news next nice night noble noise nominee noodle normal north nose notable note
nothing notice novel now nuclear number nurse nut oak obey object oblige obscure observe obtain obvious
occur ocean october odor off offer office often oil okay old olive olympic omit once one onion online only
open opera opinion oppose option orange orbit orchard order ordinary organ orient original orphan ostrich
other outdoor outer output outside oval oven over own owner oxygen oyster ozone pact paddle page pair
palace palm panda panel panic panther paper parade parent park parrot party pass patch path patient patrol
pattern pause pave payment peace peanut pear peasant pelican pen penalty pencil people pepper perfect
permit person pet phone photo phrase physical piano picnic picture piece pig pigeon pill pilot pink pioneer
pipe pistol pitch pizza place planet plastic plate play please pledge pluck plug plunge poem poet point
polar pole police pond pony pool popular portion position possible post potato pottery poverty powder power
practice praise predict prefer prepare present pretty prevent price pride primary print priority prison
private prize problem process produce profit program project promote proof property prosper protect proud
provide public pudding pull pulp pulse pumpkin punch pupil puppy purchase purity purpose purse push put
puzzle pyramid quality quantum quarter question quick quit quiz quote rabbit raccoon race rack radar radio
rail rain raise rally ramp ranch random range rapid rare rate rather raven raw razor ready real reason
rebel rebuild recall receive recipe record recycle reduce reflect reform refuse region regret regular
reject relax release relief rely remain remember remind remove render renew rent reopen repair repeat
replace report require rescue resemble resist resource response result retire retreat return reunion reveal
review reward rhythm rib ribbon rice rich ride ridge rifle right rigid ring riot ripple risk ritual rival
river road roast robot robust rocket romance roof rookie room rose rotate rough round route royal rubber
rude rug rule run runway rural sad saddle sadness safe sail salad salmon salon salt salute same sample sand
satisfy satoshi sauce sausage save say scale scan scare scatter scene scheme school science scissors
scorpion scout scrap screen script scrub sea search season seat second secret section security seed seek
segment select sell seminar senior sense sentence series service session settle setup seven shadow shaft
shallow share shed shell sheriff shield shift shine ship shiver shock shoe shoot shop short shoulder shove
shrimp shrug shuffle shy sibling sick side siege sight sign silent silk silly silver similar simple since
sing siren sister situate six size skate sketch ski skill skin skirt skull slab slam sleep slender slice
slide slight slim slogan slot slow slush small smart smile smoke smooth snack snake snap sniff snow soap
soccer social sock soda soft solar soldier solid solution solve someone song soon sorry sort soul sound
soup source south space spare spatial spawn speak special speed spell spend sphere spice spider spike spin
spirit split spoil sponsor spoon sport spot spray spread spring spy square squeeze squirrel stable stadium
staff stage stairs stamp stand start state stay steak steel stem step stereo stick still sting stock
stomach stone stool story stove strategy street strike strong struggle student stuff stumble style subject
submit subway success such sudden suffer sugar suggest suit summer sun sunny sunset super supply supreme
sure surface surge surprise surround survey suspect sustain swallow swamp swap swarm swear sweet swift swim
swing switch sword symbol symptom syrup system table tackle tag tail talent talk tank tape target task
taste tattoo taxi teach team tell ten tenant tennis tent term test text thank that theme then theory there
they thing this thought three thrive throw thumb thunder ticket tide tiger tilt timber time tiny tip tired
tissue title toast tobacco today toddler toe together toilet token tomato tomorrow tone tongue tonight tool
tooth top topic topple torch tornado tortoise toss total tourist toward tower town toy track trade traffic
tragic train transfer trap trash travel tray treat tree trend trial tribe trick trigger trim trip trophy
trouble truck true truly trumpet trust truth try tube tuition tumble tuna tunnel turkey turn turtle twelve
twenty twice twin twist two type typical ugly umbrella unable unaware uncle uncover under undo unfair
unfold unhappy uniform unique unit universe unknown unlock until unusual unveil update upgrade uphold upon
upper upset urban urge usage use used useful useless usual utility vacant vacuum vague valid valley valve
van vanish vapor various vast vault vehicle velvet vendor venture venue verb verify version very vessel
veteran viable vibrant vicious victory video view village vintage violin virtual virus visa visit visual
vital vivid vocal voice void volcano volume vote voyage wage wagon wait walk wall walnut want warfare warm
warrior wash wasp waste water wave way wealth weapon wear weasel weather web wedding weekend weird welcome
west wet whale what wheat wheel when where whip whisper wide width wife wild will win window wine wing wink
winner winter wire wisdom wise wish witness wolf woman wonder wood wool word work world worry worth wrap
wreck wrestle wrist write wrong yard year yellow you young youth zebra zero zone zoo
""".split())
BIP39_INDEX = {w: i for i, w in enumerate(BIP39_WORDS)}


if __name__ == "__main__":
    sys.exit(main())
