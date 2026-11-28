{
  //////////////////////////////////////////////////////////
  // lp_accumulation.es — holding box for the LP fund's share of each block
  //////////////////////////////////////////////////////////
  // Author: cannonQ (2026)
  //
  // emission.es pays part of every block reward into a new box whose script hashes to
  // the emission box's R5; these are those boxes. They wait here until they are
  // forwarded into the LP fund, the box that holds the LP fund NFT (lp_fund.es). No one
  // signs for a box here. It can be spent in only two ways: merged with other boxes at
  // this script into one box at this script, or forwarded into whichever box holds the
  // LP fund NFT.
  //
  // Box:
  //   value      nanoYOLO: one share as emission.es paid it, or the total of several
  //              merged ones.
  //   tokens     none. emission.es creates these boxes without tokens, and a merge may
  //              spend only boxes without tokens and must create one without.
  //   registers  none. emission.es writes none, and a merge's new box must have an
  //              empty R4. No register of this box is read here.
  //   The creation height matters: a box can be merged only once it is old enough.
  //
  // Merge (no signature), when OUTPUTS(0) is at this script:
  //   inputs       any number of boxes at this script, plus any others (one that pays
  //                the fee, for example); the others are not read.
  //   outputs      OUTPUTS(0) at this script, holding the merged value less at most the
  //                merge fee; outputs at the miner fee script; any others are free.
  //   data inputs  none.
  //   Checked here, by every box at this script that is spent: OUTPUTS(0) holds at
  //   least accSum (the total value of the inputs at this script) less mergeFee, which
  //   is mergeFeePerBox for each input here of at least feeEligibleMin beyond the
  //   first; the outputs at the miner fee script hold at least whatever OUTPUTS(0) is
  //   short of accSum; this box and OUTPUTS(0) hold no tokens; HEIGHT is more than
  //   cooldownBlocks past this box's creation height; OUTPUTS(0) was created at HEIGHT
  //   or up to 10 blocks before it; OUTPUTS(0) has no registers.
  //
  // Forward into the LP fund (no signature asked by this script):
  //   inputs       INPUTS(0) the box holding the LP fund NFT, not at this script; any
  //                number of boxes at this script; others free (a fee input).
  //   outputs      OUTPUTS(0) holding the LP fund NFT; others free (change, fee).
  //   data inputs  none.
  //   Checked here: INPUTS(0) and OUTPUTS(0) both hold the NFT at tokens(0) with amount
  //   1; INPUTS(0) is not at this script; OUTPUTS(0) holds at least the total value of
  //   every input at this script or at INPUTS(0)'s script. Everything else, OUTPUTS(0)'s
  //   script included, is left to INPUTS(0)'s own script. lp_fund.es needs 2 of its 3
  //   signers on every spend, and its consolidation path is the one that takes these
  //   boxes in.
  //
  // Nuance: the destination is whatever box holds the NFT, not a fixed script, so if
  // lp_fund.es migrates the NFT to another script, forwards follow it there. If the
  // NFT's one unit ever sits in a box at this script, that box can never be spent (it
  // holds a token, and a holder may not be at this script) and nothing here can be
  // forwarded again. A merge of n eligible boxes pays n - 1 fees and leaves n - 1
  // fewer boxes, so the fees over the life of the stream come to at most
  // mergeFeePerBox per box.
  //////////////////////////////////////////////////////////

  // Placeholder; the real value must be the id of the NFT lp_fund.es holds at
  // tokens(0). It is the only value here that names the LP fund, so a copy of this
  // script built around another fund's NFT compiles to a different tree.
  val lpNftId: Coll[Byte] = fromBase16("LP_NFT_ID_PLACEHOLDER")
  // A box may be merged only once HEIGHT is more than this many blocks past its
  // creation height.
  val cooldownBlocks: Int = 20160
  // 0.0005 YOLO for each box merged beyond the first.
  val mergeFeePerBox: Long = 500000L
  // 0.025 YOLO. Only boxes of at least this value count towards the merge fee, so
  // sending dust here to raise the count gains nothing.
  val feeEligibleMin: Long = 25000000L
  // The miner fee script, the tree a transaction's fee output is paid to. lp_fund.es
  // pins the same bytes.
  val minerFeeScript: Coll[Byte] = fromBase16("1005040004000e36100204a00b08cd0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798ea02d192a39a8cc7a701730073011001020402d19683030193a38cc7b2a57300000193c2b2a57301007473027303830108cdeeac93b1a57304")

  val out0 = OUTPUTS(0)

  // Holder test: the NFT at tokens(0) with amount 1. The size test comes
  // first, so a box without tokens gives false, not an error.
  val holdsNft = { (b: Box) =>
    b.tokens.size > 0 && b.tokens(0) == (lpNftId, 1L)
  }

  // ---- Merge ----
  // Everything this path needs is computed inside this branch, which is only entered
  // when OUTPUTS(0) is at this script.
  // The shortfall test is on amounts: whoever builds the merge and funds the fee from
  // an input of their own may take the shortfall back as change, but then gets back
  // no more than that input held. Only the block's miner gains, by at most mergeFee.
  val isConsolidation: Boolean = if (out0.propositionBytes == SELF.propositionBytes) {
    val accBoxes = INPUTS.filter { (b: Box) =>
      b.propositionBytes == SELF.propositionBytes
    }
    val accSum: Long = accBoxes.fold(0L, { (a: Long, b: Box) => a + b.value })
    val eligible = accBoxes.filter { (b: Box) => b.value >= feeEligibleMin }.size
    val mergeFee: Long = if (eligible > 1) (eligible - 1).toLong * mergeFeePerBox else 0L
    val feePaid: Long = OUTPUTS.fold(0L, { (a: Long, o: Box) =>
      if (o.propositionBytes == minerFeeScript) a + o.value else a
    })
    out0.value >= accSum - mergeFee &&
    feePaid >= accSum - out0.value &&
    SELF.tokens.size == 0 &&
    out0.tokens.size == 0 &&
    // OUTPUTS(0) may be dated up to 10 blocks back, so a merged box can be merged
    // again after cooldownBlocks - 10 blocks.
    HEIGHT > SELF.creationInfo._1 + cooldownBlocks &&
    out0.creationInfo._1 >= HEIGHT - 10 &&
    out0.creationInfo._1 <= HEIGHT &&
    // Registers are filled from R4 upward, so an empty R4 means no registers at all.
    out0.R4[Coll[Byte]].isEmpty
  } else { false }

  // ---- Forward into the LP fund NFT holder ----
  // INPUTS(0) may not be at this script, so a box here that holds the NFT can never
  // act as the holder. The value bound counts every input at the holder's own script
  // as well as those here, so OUTPUTS(0) must hold all of both: a box at the holder's
  // script spent beside these cannot be counted for them.
  val isTransfer: Boolean =
    holdsNft(INPUTS(0)) &&
    INPUTS(0).propositionBytes != SELF.propositionBytes &&
    holdsNft(out0) &&
    out0.value >= INPUTS.fold(0L, { (a: Long, b: Box) =>
      if (b.propositionBytes == SELF.propositionBytes ||
          b.propositionBytes == INPUTS(0).propositionBytes) a + b.value else a
    })

  sigmaProp(isConsolidation || isTransfer)
}
