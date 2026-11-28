{
  //////////////////////////////////////////////////////////
  // treasury_accumulation.es — where the treasury's share of each block waits
  //////////////////////////////////////////////////////////
  // Author: cannonQ (2026)
  //
  // emission.es pays the treasury's share of every block into a new box at this
  // script, one box per block. The boxes wait here until they are forwarded into the
  // treasury fund: the box holding the one-unit treasury NFT, which runs
  // treasury_governance.es. No signature is needed on this script. Anyone may merge
  // old boxes here into one, and any spend of the fund box may sweep them into it.
  //
  // Box:
  //   value      nanoYOLO, the waiting treasury share (or several merged together).
  //   tokens     none. emission.es creates each box without tokens; a merge requires
  //              both the box spent and the merged box to hold none.
  //   registers  none. emission.es creates each box with no registers, and a merged
  //              box must have R4 empty, which means it has no registers at all.
  //
  // Every path: OUTPUTS(0) is the box the value goes to. accSum below is the sum of the
  // values of all inputs at this script. Each input here runs this same check.
  //
  // Merge (no signature):
  //   inputs       any number of boxes at this script, each with no tokens and created
  //                more than cooldownBlocks before HEIGHT; plus any other inputs.
  //   outputs      OUTPUTS(0) at this script, with no tokens, no registers, a creation
  //                height from HEIGHT - 10 to HEIGHT, and a value of at least accSum
  //                less mergeFee; outputs at the miner fee script together holding at
  //                least what OUTPUTS(0) is short of accSum. Other outputs are free.
  //   data inputs  none.
  //   Checked here: mergeFee is mergeFeePerBox for each input here of at least
  //   feeEligibleMin beyond the first such input, and 0 if there are fewer than two.
  //
  // Forward into the treasury fund (no signature here):
  //   inputs       INPUTS(0) the fund box, holding the treasury NFT at tokens(0) with
  //                amount 1 and not at this script; boxes at this script; whatever
  //                else pays the fee.
  //   outputs      OUTPUTS(0) holding the treasury NFT at tokens(0) with amount 1, and
  //                a value no lower than the sum of every input at this script or at
  //                INPUTS(0)'s script, INPUTS(0) included. Other outputs are free.
  //   data inputs  none.
  //   Checked here: only the above. INPUTS(0)'s own script decides the rest;
  //   treasury_governance.es needs two of its three signers on every path.
  //
  // Nuance: the forward follows the NFT, not a script, so a fund moved to a new script
  // with the NFT still receives the boxes, as long as that script lets them in. The
  // NFT holder must not be at this script, and a merge needs a box with no tokens, so
  // a treasury NFT sent here can never be spent again. OUTPUTS(0) of a merge may be
  // dated up to 10 blocks back, so a merged box can be merged again cooldownBlocks
  // less 10 blocks after the merge.
  //////////////////////////////////////////////////////////

  // Placeholder. The real value must be the id of the one-unit treasury NFT that the
  // treasury_governance.es box holds at tokens(0).
  val treasuryNftId: Coll[Byte] = fromBase16("TREASURY_NFT_ID_PLACEHOLDER")
  // Blocks a box here must wait after its creation height before it can be merged.
  val cooldownBlocks: Int = 20160
  // nanoYOLO (0.0005 YOLO) allowed as merge fee for each box merged beyond the first.
  val mergeFeePerBox: Long = 500000L
  // nanoYOLO (0.025 YOLO). A box here below this earns no merge fee, so sending dust
  // here to raise the count of boxes merged raises nothing.
  val feeEligibleMin: Long = 25000000L
  // The standard miner fee script, the same bytes treasury_governance.es uses.
  val minerFeeScript: Coll[Byte] = fromBase16("1005040004000e36100204a00b08cd0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798ea02d192a39a8cc7a701730073011001020402d19683030193a38cc7b2a57300000193c2b2a57301007473027303830108cdeeac93b1a57304")

  val out0 = OUTPUTS(0)

  // Holder test: the NFT at tokens(0) with amount 1. The size test comes
  // first, so a box without tokens gives false, not an error.
  val holdsNft = { (b: Box) =>
    b.tokens.size > 0 && b.tokens(0) == (treasuryNftId, 1L)
  }

  // ---- Merge ----
  // Everything this path reads sits inside the branch taken only when O0 is at this
  // script. Whatever O0 holds below accSum must be matched by outputs at the miner fee
  // script. The test is on the amount, not on where it came from: whoever builds the
  // merge may pay the fee from an input of their own and take the shortfall as change,
  // which leaves them no better off than if they had paid it. Only the block's miner
  // gains, by at most mergeFee.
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
    HEIGHT > SELF.creationInfo._1 + cooldownBlocks &&
    out0.creationInfo._1 >= HEIGHT - 10 &&
    out0.creationInfo._1 <= HEIGHT &&
    out0.R4[Coll[Byte]].isEmpty
  } else { false }

  // ---- Forward into the treasury fund ----
  // The sum counts every input at INPUTS(0)'s own script as well as those here, so
  // OUTPUTS(0) must hold all of both: a box at the fund's script spent beside these
  // cannot be counted for them. O0's script and the tokens of the boxes here are not
  // checked.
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
