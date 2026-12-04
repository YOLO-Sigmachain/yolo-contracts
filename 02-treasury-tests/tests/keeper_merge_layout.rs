//! keeper_merge_layout.rs: the keeper's merge transaction, as a tool would build
//! it, checked against both accumulation trees (treasury and LP, v2.3).
//!
//! The contract tests in `treasury_test.rs` and `lp_fund_test.rs` check the merge
//! rule one condition at a time. This file checks whole transaction layouts: the
//! unsigned merge that pays its own fee, and the merge that carries a plain box
//! of the keeper's own, with change and one fee output. Every accumulation input
//! is evaluated as SELF, since each one runs the whole check.
//!
//! Layout A (no keeper box, sent unsigned):
//!   inputs   accumulation boxes 1..n
//!   outputs  O0 merged box (sum less the fee taken), O1 miner fee
//! Layout B (with a keeper box, signed by the keeper's wallet):
//!   inputs   accumulation boxes 1..n, keeper box (plain key, no tokens)
//!   outputs  O0 merged box, O1 keeper change, O2 miner fee
//! Every output is created at the build height; the transaction is then mined
//! at some later height.

use std::collections::HashMap;
use ergo_lib::ergo_chain_types::{Digest32, Header, PreHeader};
use ergo_lib::ergotree_interpreter::{
    eval::{context::Context, reduce_to_crypto},
    sigma_protocol::prover::ContextExtension,
};
use ergo_lib::ergotree_ir::{
    chain::{
        ergo_box::{
            box_value::BoxValue, ErgoBox, ErgoBoxCandidate, NonMandatoryRegisterId as R,
            NonMandatoryRegisters,
        },
        token::{Token, TokenAmount, TokenId},
        tx_id::TxId,
    },
    ergo_tree::ErgoTree,
    mir::constant::Constant,
    serialization::SigmaSerializable,
    sigma_protocol::sigma_boolean::SigmaBoolean,
};
use sigma_test_util::force_any_val;

const TREASURY_ACCUM_HEX: &str = include_str!("../trees/treasury_accumulation.hex");
const LP_ACCUM_HEX: &str = include_str!("../../03-lp-fund-tests/trees/lp_accumulation.hex");
/// ErgoTreePredef.feeProposition(720): the standard miner fee script.
const MINER_FEE_HEX: &str = "1005040004000e36100204a00b08cd0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798ea02d192a39a8cc7a701730073011001020402d19683030193a38cc7b2a57300000193c2b2a57301007473027303830108cdeeac93b1a57304";
/// The keeper's own box: P2PK of k*G, k = 1.
const KEEPER_HEX: &str = "0008cd0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798";

const NANO: u64 = 1_000_000_000;
const COOLDOWN: u32 = 20_160;
const PER_BOX: u64 = 500_000; // mergeFeePerBox, 0.0005 YOLO
const ELIGIBLE_MIN: u64 = 25_000_000; // feeEligibleMin, 0.025 YOLO
const NODE_MIN_FEE: u64 = 1_000_000; // 0.001 YOLO
/// The height the keeper builds at (the node's full height); every output is
/// dated with it.
const BUILD_H: u32 = 60_000;
/// A share box old enough at every mining height used here.
const OLD: u32 = 1_000;

#[derive(Debug, PartialEq, Eq, Clone, Copy)]
enum Outcome { True, False, Signed, Error }

fn hex_to_bytes(hex: &str) -> Vec<u8> {
    let hex = hex.trim();
    (0..hex.len()).step_by(2).map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap()).collect()
}

fn load_tree(hex: &str) -> ErgoTree {
    ErgoTree::sigma_parse_bytes(&hex_to_bytes(hex)).expect("valid ErgoTree")
}

fn both_trees() -> Vec<(&'static str, ErgoTree)> {
    vec![("treasury", load_tree(TREASURY_ACCUM_HEX)), ("lp", load_tree(LP_ACCUM_HEX))]
}

fn make_box(tree: &ErgoTree, value: u64, tokens: Vec<Token>, regs: HashMap<R, Constant>, ch: u32) -> ErgoBox {
    ErgoBox::from_box_candidate(
        &ErgoBoxCandidate {
            value: BoxValue::try_from(value).unwrap(),
            ergo_tree: tree.clone(),
            tokens: if tokens.is_empty() { None } else { Some(tokens.try_into().unwrap()) },
            additional_registers: NonMandatoryRegisters::new(regs).unwrap(),
            creation_height: ch,
        },
        TxId::zero(), 0,
    ).unwrap()
}

fn plain(tree: &ErgoTree, value: u64, ch: u32) -> ErgoBox { make_box(tree, value, vec![], HashMap::new(), ch) }
fn fee_out(value: u64) -> ErgoBox { plain(&load_tree(MINER_FEE_HEX), value, BUILD_H) }
fn keeper_box(value: u64, ch: u32) -> ErgoBox { plain(&load_tree(KEEPER_HEX), value, ch) }

fn outcome_at(tree: &ErgoTree, inputs: &[ErgoBox], self_idx: usize, outputs: &[ErgoBox], height: u32) -> Outcome {
    let ins: Vec<&'static ErgoBox> = inputs.iter().cloned().map(|b| &*Box::leak(Box::new(b))).collect();
    let ctx = Context {
        height,
        self_box: ins[self_idx],
        outputs: Vec::leak(outputs.to_vec()),
        data_inputs: None,
        inputs: ins.try_into().unwrap(),
        pre_header: force_any_val::<PreHeader>(),
        headers: force_any_val::<[Header; 10]>(),
        extension: ContextExtension::empty(),
    };
    match reduce_to_crypto(&tree.proposition().expect("tree parses"), &ctx) {
        Ok(r) => match r.sigma_prop {
            SigmaBoolean::TrivialProp(true) => Outcome::True,
            SigmaBoolean::TrivialProp(false) => Outcome::False,
            _ => Outcome::Signed,
        },
        Err(_) => Outcome::Error,
    }
}

/// The outcome of every input at `tree`, in input order. A transaction is valid
/// only if all of them are True (the keeper box needs its signature besides).
fn outcomes(tree: &ErgoTree, inputs: &[ErgoBox], outputs: &[ErgoBox], height: u32) -> Vec<Outcome> {
    (0..inputs.len())
        .filter(|&i| inputs[i].ergo_tree == *tree)
        .map(|i| outcome_at(tree, inputs, i, outputs, height))
        .collect()
}

fn all_true(tree: &ErgoTree, inputs: &[ErgoBox], outputs: &[ErgoBox], height: u32) -> bool {
    let o = outcomes(tree, inputs, outputs, height);
    !o.is_empty() && o.iter().all(|x| *x == Outcome::True)
}

fn any_refused(tree: &ErgoTree, inputs: &[ErgoBox], outputs: &[ErgoBox], height: u32) -> bool {
    outcomes(tree, inputs, outputs, height).iter().any(|x| *x != Outcome::True)
}

/// What a keeper builds. `fund_fee` is what the merged box is short of the sum;
/// `fee` is the whole miner fee; a keeper box, when present, pays the difference
/// and takes the rest back as change.
fn build(tree: &ErgoTree, acc: &[ErgoBox], keeper: Option<&ErgoBox>, fund_fee: u64, fee: u64) -> (Vec<ErgoBox>, Vec<ErgoBox>) {
    let sum: u64 = acc.iter().map(|b| *b.value.as_u64()).sum();
    let mut inputs = acc.to_vec();
    let mut outputs = vec![plain(tree, sum - fund_fee, BUILD_H)];
    match keeper {
        Some(k) => {
            inputs.push(k.clone());
            let change = *k.value.as_u64() + fund_fee - fee;
            outputs.push(plain(&k.ergo_tree, change, BUILD_H));
        }
        None => assert_eq!(fund_fee, fee, "without a keeper box the fund pays the whole fee"),
    }
    outputs.push(fee_out(fee));
    let total_in: u64 = inputs.iter().map(|b| *b.value.as_u64()).sum();
    let total_out: u64 = outputs.iter().map(|b| *b.value.as_u64()).sum();
    assert_eq!(total_in, total_out, "the builder balances");
    (inputs, outputs)
}

fn shares(tree: &ErgoTree, values: &[u64]) -> Vec<ErgoBox> {
    values.iter().enumerate().map(|(i, v)| plain(tree, *v, OLD + i as u32)).collect()
}

/// Layout A: three share boxes, the fund pays the node's minimum fee, no keeper
/// box. The ceiling for three boxes is exactly that minimum.
#[test]
fn layout_a_three_boxes_pay_their_own_fee() {
    for (name, tree) in both_trees() {
        let acc = shares(&tree, &[3 * NANO, 3 * NANO, 3 * NANO]);
        let (ins, outs) = build(&tree, &acc, None, NODE_MIN_FEE, NODE_MIN_FEE);
        assert_eq!(outs.len(), 2);
        assert!(all_true(&tree, &ins, &outs, BUILD_H + 1), "{name}: three boxes, 0.001 from the fund");
        let (ins, outs) = build(&tree, &acc, None, NODE_MIN_FEE + 1, NODE_MIN_FEE + 1);
        assert!(any_refused(&tree, &ins, &outs, BUILD_H + 1), "{name}: one nano over the ceiling");
        // Fifty boxes at the minimum fee: far under the ceiling of 49 * 0.0005.
        let fifty = shares(&tree, &[2 * NANO; 50]);
        let (ins, outs) = build(&tree, &fifty, None, NODE_MIN_FEE, NODE_MIN_FEE);
        assert!(all_true(&tree, &ins, &outs, BUILD_H + 1), "{name}: fifty boxes, 0.001 from the fund");
        let (ins, outs) = build(&tree, &fifty, None, 49 * PER_BOX, 49 * PER_BOX);
        assert!(all_true(&tree, &ins, &outs, BUILD_H + 1), "{name}: fifty boxes at the ceiling");
        let (ins, outs) = build(&tree, &fifty, None, 49 * PER_BOX + 1, 49 * PER_BOX + 1);
        assert!(any_refused(&tree, &ins, &outs, BUILD_H + 1), "{name}: fifty boxes, one nano over");
    }
}

/// Layout B: the keeper's own box rides along. With three or more share boxes
/// it pays nothing and comes back whole; with two it pays half the fee; with
/// one it pays all of it. Where the keeper box sits among the inputs is free.
#[test]
fn layout_b_with_a_keeper_box() {
    for (name, tree) in both_trees() {
        let k = keeper_box(NANO, BUILD_H - 5);
        // Three boxes: the keeper box is there for its signature only.
        let acc = shares(&tree, &[3 * NANO, 3 * NANO, 3 * NANO]);
        let (ins, outs) = build(&tree, &acc, Some(&k), NODE_MIN_FEE, NODE_MIN_FEE);
        assert_eq!(outs.len(), 3);
        assert_eq!(*outs[1].value.as_u64(), NANO, "keeper change equals the keeper box");
        assert!(all_true(&tree, &ins, &outs, BUILD_H + 1), "{name}: three boxes and a keeper box");
        // The keeper box first, the share boxes after it.
        let mut first = vec![k.clone()];
        first.extend(acc.iter().cloned());
        assert!(all_true(&tree, &first, &outs, BUILD_H + 1), "{name}: keeper box as input 0");
        // The keeper may also pay the whole fee and leave the fund whole.
        let (ins, outs) = build(&tree, &acc, Some(&k), 0, NODE_MIN_FEE);
        assert!(all_true(&tree, &ins, &outs, BUILD_H + 1), "{name}: keeper pays everything");

        // Two boxes: the fund may give 0.0005, the keeper adds 0.0005.
        let two = shares(&tree, &[3 * NANO, 3 * NANO]);
        let (ins, outs) = build(&tree, &two, Some(&k), PER_BOX, NODE_MIN_FEE);
        assert_eq!(*outs[1].value.as_u64(), NANO - PER_BOX);
        assert!(all_true(&tree, &ins, &outs, BUILD_H + 1), "{name}: two boxes, half from each");
        let (ins, outs) = build(&tree, &two, Some(&k), NODE_MIN_FEE, NODE_MIN_FEE);
        assert!(any_refused(&tree, &ins, &outs, BUILD_H + 1), "{name}: two boxes cannot give 0.001");

        // One box: the fund gives nothing; the merge only re-dates the box.
        let one = shares(&tree, &[3 * NANO]);
        let (ins, outs) = build(&tree, &one, Some(&k), 0, NODE_MIN_FEE);
        assert_eq!(*outs[0].value.as_u64(), 3 * NANO);
        assert!(all_true(&tree, &ins, &outs, BUILD_H + 1), "{name}: one box, keeper pays");
        let (ins, outs) = build(&tree, &one, Some(&k), 1, NODE_MIN_FEE);
        assert!(any_refused(&tree, &ins, &outs, BUILD_H + 1), "{name}: one box gives nothing");
    }
}

/// Dust does not raise the ceiling: three boxes of which one is below 0.025
/// YOLO allow 0.0005, not 0.001. The dust box's own value is still merged.
#[test]
fn dust_does_not_count_towards_the_fee() {
    for (name, tree) in both_trees() {
        let k = keeper_box(NANO, BUILD_H - 5);
        let acc = shares(&tree, &[3 * NANO, 3 * NANO, ELIGIBLE_MIN - 1]);
        let (ins, outs) = build(&tree, &acc, None, NODE_MIN_FEE, NODE_MIN_FEE);
        assert!(any_refused(&tree, &ins, &outs, BUILD_H + 1), "{name}: two eligible and one dust, 0.001");
        let (ins, outs) = build(&tree, &acc, Some(&k), PER_BOX, NODE_MIN_FEE);
        assert!(all_true(&tree, &ins, &outs, BUILD_H + 1), "{name}: two eligible and one dust, 0.0005");
        assert_eq!(*outs[0].value.as_u64(), 6 * NANO + ELIGIBLE_MIN - 1 - PER_BOX, "dust value is merged");
        // Exactly 0.025 counts.
        let edge = shares(&tree, &[3 * NANO, 3 * NANO, ELIGIBLE_MIN]);
        let (ins, outs) = build(&tree, &edge, None, NODE_MIN_FEE, NODE_MIN_FEE);
        assert!(all_true(&tree, &ins, &outs, BUILD_H + 1), "{name}: a box of exactly 0.025 counts");
    }
}

/// Outputs dated at the build height: the merge is good for the ten blocks
/// after the next one, and dead from the eleventh.
#[test]
fn the_ten_block_window() {
    for (name, tree) in both_trees() {
        let acc = shares(&tree, &[3 * NANO, 3 * NANO, 3 * NANO]);
        let (ins, outs) = build(&tree, &acc, None, NODE_MIN_FEE, NODE_MIN_FEE);
        for mined in BUILD_H + 1..=BUILD_H + 10 {
            assert!(all_true(&tree, &ins, &outs, mined), "{name}: mined {} after the build", mined - BUILD_H);
        }
        assert!(any_refused(&tree, &ins, &outs, BUILD_H + 11), "{name}: mined 11 after the build");
        // An output dated ahead of the mining height is refused by the script too.
        assert!(any_refused(&tree, &ins, &outs, BUILD_H - 1), "{name}: output dated ahead");
    }
}

/// Age is counted at the mining height from the creation height: more than
/// 20,160 blocks. One young box makes its own check fail; the others pass, and
/// the transaction is invalid.
#[test]
fn age_at_the_mining_height() {
    for (name, tree) in both_trees() {
        let mined = BUILD_H + 1;
        let just_old = plain(&tree, 3 * NANO, mined - COOLDOWN - 1);
        let too_young = plain(&tree, 3 * NANO, mined - COOLDOWN);
        let old = shares(&tree, &[3 * NANO, 3 * NANO]);
        let acc = vec![old[0].clone(), old[1].clone(), just_old];
        let (ins, outs) = build(&tree, &acc, None, NODE_MIN_FEE, NODE_MIN_FEE);
        assert!(all_true(&tree, &ins, &outs, mined), "{name}: 20,161 blocks old");
        let acc = vec![old[0].clone(), old[1].clone(), too_young];
        let (ins, outs) = build(&tree, &acc, None, NODE_MIN_FEE, NODE_MIN_FEE);
        assert_eq!(outcomes(&tree, &ins, &outs, mined), vec![Outcome::True, Outcome::True, Outcome::False],
            "{name}: 20,160 blocks old");
        // One block later the same transaction is valid.
        assert!(all_true(&tree, &ins, &outs, mined + 1), "{name}: the young box one block on");
    }
}

/// What may not be in the batch, and what the contract does not look at.
#[test]
fn boxes_the_keeper_must_or_need_not_skip() {
    for (name, tree) in both_trees() {
        let mined = BUILD_H + 1;
        let old = shares(&tree, &[3 * NANO, 3 * NANO, 3 * NANO]);
        // A token on an input: that input refuses (the others do not look at it).
        let tok = Token { token_id: TokenId::from(Digest32::from([0x55u8; 32])), amount: TokenAmount::try_from(9u64).unwrap() };
        let with_tok = make_box(&tree, 3 * NANO, vec![tok], HashMap::new(), OLD);
        let acc = vec![old[0].clone(), old[1].clone(), old[2].clone(), with_tok];
        let sum: u64 = acc.iter().map(|b| *b.value.as_u64()).sum();
        let outs = vec![plain(&tree, sum - NODE_MIN_FEE, BUILD_H), fee_out(NODE_MIN_FEE)];
        assert_eq!(outcomes(&tree, &acc, &outs, mined),
            vec![Outcome::True, Outcome::True, Outcome::True, Outcome::False], "{name}: token on an input");
        // Registers on an INPUT are not read by the contract: a padded box can be
        // merged. Skipping such boxes is the tool's choice, not the contract's rule.
        let padded = make_box(&tree, 3 * NANO, vec![], HashMap::from([(R::R4, Constant::from(vec![0u8; 100]))]), OLD);
        let acc = vec![old[0].clone(), old[1].clone(), padded];
        let (ins, outs) = build(&tree, &acc, None, NODE_MIN_FEE, NODE_MIN_FEE);
        assert!(all_true(&tree, &ins, &outs, mined), "{name}: an input with registers merges");
        // Registers or a token on the merged box: refused.
        let (ins, mut outs) = build(&tree, &old, None, NODE_MIN_FEE, NODE_MIN_FEE);
        let v = *outs[0].value.as_u64();
        outs[0] = make_box(&tree, v, vec![], HashMap::from([(R::R4, Constant::from(vec![0u8; 1]))]), BUILD_H);
        assert!(any_refused(&tree, &ins, &outs, mined), "{name}: R4 on the merged box");
        // The merged box must be output 0: with the fee output first, every input refuses.
        let (ins, outs) = build(&tree, &old, None, NODE_MIN_FEE, NODE_MIN_FEE);
        let swapped = vec![outs[1].clone(), outs[0].clone()];
        assert_eq!(outcomes(&tree, &ins, &swapped, mined), vec![Outcome::False; 3], "{name}: merged box not output 0");
        // The shortfall paid to the keeper in place of the fee script: refused.
        let k = keeper_box(NANO, BUILD_H - 5);
        let mut ins = old.clone();
        ins.push(k.clone());
        let outs = vec![plain(&tree, 9 * NANO - NODE_MIN_FEE, BUILD_H), plain(&k.ergo_tree, NANO + NODE_MIN_FEE, BUILD_H)];
        assert!(any_refused(&tree, &ins, &outs, mined), "{name}: shortfall to the keeper");
    }
}

/// The two funds cannot be mixed in one merge: a box of the other fund counts
/// as an outside input for this fund, and its own check fails, because output 0
/// is not at its script and input 0 holds no NFT.
#[test]
fn one_fund_per_merge() {
    let t = load_tree(TREASURY_ACCUM_HEX);
    let l = load_tree(LP_ACCUM_HEX);
    assert_ne!(t.sigma_serialize_bytes().unwrap(), l.sigma_serialize_bytes().unwrap());
    let mut ins = shares(&t, &[3 * NANO, 3 * NANO, 3 * NANO]);
    ins.push(plain(&l, 2 * NANO, OLD));
    let outs = vec![plain(&t, 9 * NANO - NODE_MIN_FEE, BUILD_H), plain(&l, 2 * NANO, BUILD_H), fee_out(NODE_MIN_FEE)];
    assert!(all_true(&t, &ins, &outs, BUILD_H + 1), "the treasury boxes accept");
    assert_eq!(outcomes(&l, &ins, &outs, BUILD_H + 1), vec![Outcome::False], "the LP box refuses");
}

/// Cross-check of the tool itself: every merge `10-keeper/keeper.py` built in its
/// own tests, evaluated here against the real trees. The fixtures are line files
/// (`H fund build_height name`, then `I value creationHeight ergoTree n_assets
/// n_registers` per input and the same with `O` per output) written by the
/// tool's tests, and run here with:
///   KEEPER_FIXTURE_DIR=<dir> python3 -I test_keeper.py      (in 10-keeper)
///   KEEPER_FIXTURE_TXT=<dir> cargo test --test keeper_merge_layout -- --ignored
/// Only `.txt` files are read; every box must hold no token and no register.
/// Each merge is evaluated at its build height (where the wallet signs), the next
/// block, and the last block of its window.
#[test]
#[ignore = "needs KEEPER_FIXTURE_TXT: line fixtures written by 10-keeper/test_keeper.py"]
fn merges_built_by_the_tool_satisfy_the_contract() {
    let dir = match std::env::var("KEEPER_FIXTURE_TXT") {
        Ok(d) => d,
        Err(_) => panic!("KEEPER_FIXTURE_TXT not set: run KEEPER_FIXTURE_DIR=<dir> python3 -I test_keeper.py in 10-keeper first"),
    };
    let fee_tree = load_tree(MINER_FEE_HEX);
    let mut checked = 0;
    let mut names: Vec<_> = std::fs::read_dir(&dir).expect("fixture folder").map(|e| e.unwrap().path())
        .filter(|p| p.extension().map_or(false, |e| e == "txt")).collect();
    names.sort();
    for path in names {
        let text = std::fs::read_to_string(&path).unwrap();
        let mut lines = text.lines();
        let head: Vec<&str> = lines.next().unwrap().split(' ').collect();
        assert_eq!(head[0], "H");
        let tree = match head[1] { "treasury" => load_tree(TREASURY_ACCUM_HEX), "lp" => load_tree(LP_ACCUM_HEX), f => panic!("fund {f}") };
        let h: u32 = head[2].parse().unwrap();
        let name = head[3];
        let (mut ins, mut outs) = (vec![], vec![]);
        for l in lines {
            let p: Vec<&str> = l.split(' ').collect();
            assert_eq!(p.len(), 6, "{name}: line {l:?} is not `tag value height tree n_assets n_registers`");
            let n_assets: usize = p[4].parse().unwrap();
            let n_regs: usize = p[5].parse().unwrap();
            assert_eq!(n_assets, 0, "{name}: a box with tokens ({l:?})");
            assert_eq!(n_regs, 0, "{name}: a box with registers ({l:?})");
            let b = plain(&load_tree(p[3]), p[1].parse().unwrap(), p[2].parse().unwrap());
            match p[0] { "I" => ins.push(b), "O" => outs.push(b), t => panic!("line tag {t}") }
        }
        let v = |b: &ErgoBox| *b.value.as_u64();
        let acc: Vec<&ErgoBox> = ins.iter().filter(|b| b.ergo_tree == tree).collect();
        let others: Vec<&ErgoBox> = ins.iter().filter(|b| b.ergo_tree != tree).collect();
        assert!(!acc.is_empty(), "{name}: no accumulation input");
        assert!(others.len() <= 1, "{name}: more than one outside input");
        // Figures worked out here, not taken from the tool.
        let sum: u64 = acc.iter().map(|b| v(b)).sum();
        let eligible = acc.iter().filter(|b| v(b) >= ELIGIBLE_MIN).count() as u64;
        let ceiling = if eligible > 1 { (eligible - 1) * PER_BOX } else { 0 };
        assert_eq!(ins.iter().map(v).sum::<u64>(), outs.iter().map(v).sum::<u64>(), "{name}: value in = value out");
        assert!(outs[0].ergo_tree == tree, "{name}: O0 at the accumulation script");
        let taken = sum - v(&outs[0]);
        assert!(taken <= ceiling, "{name}: fund pays {taken}, ceiling {ceiling}");
        let fees: Vec<&ErgoBox> = outs.iter().filter(|b| b.ergo_tree == fee_tree).collect();
        assert_eq!(fees.len(), 1, "{name}: one fee output");
        assert!(outs.last().unwrap().ergo_tree == fee_tree, "{name}: fee output last");
        assert!(v(fees[0]) >= NODE_MIN_FEE, "{name}: fee at least the node minimum");
        assert_eq!(outs.len(), 2 + others.len(), "{name}: merged box, change only with a keeper box, fee");
        if let Some(k) = others.first() {
            assert!(outs[1].ergo_tree == k.ergo_tree, "{name}: change to the keeper's own script");
            assert_eq!(v(&outs[1]), v(k) + taken - v(fees[0]), "{name}: keeper pays only what the fund does not");
        } else {
            assert_eq!(taken, v(fees[0]), "{name}: without a keeper box the fund pays the whole fee");
        }
        assert!(outs.iter().all(|b| b.creation_height == h), "{name}: every output dated at the build height");
        // The contract itself, on every accumulation input, across the window.
        for mined in [h, h + 1, h + 10] {
            assert!(all_true(&tree, &ins, &outs, mined), "{name}: evaluated at build height + {}", mined - h);
        }
        assert!(any_refused(&tree, &ins, &outs, h + 11), "{name}: refused past the window");
        checked += 1;
    }
    assert!(checked > 0, "KEEPER_FIXTURE_TXT is set but holds no fixture");
    eprintln!("{checked} tool-built merges checked against the contract");
}
