# YOLO SigmaChain contracts

YOLO SigmaChain is a planned proof-of-work blockchain forked from the Ergo node at v6.0.8. It uses Autolykos v2, the same proof-of-work as Ergo. Contracts are written in ErgoScript, with Sigma 6.0 active from the first block.

This repository holds the five contracts that exist from the first block, their tests, and the tool the fund signers use.

**Status, 1 January 2027: a public testnet is running. Testnet builds of the browser wallet and the Android wallet are published. There is no mainnet, and no node build for the testnet has been published.** The contracts and the node also run on private test chains. See [The public testnet](#the-public-testnet).

[Parameters](#parameters) · [Public testnet](#the-public-testnet) · [Launch contracts](#the-launch-contracts) · [Documents](#documents) · [Related repositories](#related-repositories)

## Parameters

| Parameter | Value |
|---|---|
| Proof-of-work | Autolykos v2 |
| Mining table height | 1,527,810 + block height / 32, rounded down, in place of the block height. The table starts at 5.17 GB. The node source on `main` still has an older rule; see [The public testnet](#the-public-testnet) |
| Block time | 30 seconds |
| Block reward | 37.5 YOLO for the first 1,051,200 blocks (one year), 18.75 in year 2, 9.375 in year 3. From block 3,153,600 it is 4.6875 YOLO per block |
| Last emission payout | Height 26,258,941, about 25 years. After that, miners are paid by transaction fees and storage rent |
| Total supply | 177,291,451 YOLO. The genesis emission box holds 177,291,250. The treasury and liquidity fund boxes hold 100 each. The no-premine proof box holds 1, which no one can spend |
| Reward split | 93% miner, 4% treasury, 3% liquidity fund, enforced by the emission contract |
| Miner reward lock | 2,880 blocks, about one day |
| Premine | None. No founders allocation |
| Storage rent | Boxes unmoved for 1,051,200 blocks (one year) can be charged. Fee factor 300,000 nano per byte per year at launch |
| Rent collection | A rent claim is valid in a block only if that block's miner attests it, from the first block. Nodes do not relay rent claims; a mining node builds its own |
| Treasury and liquidity fund custody | 2-of-3 multisig contracts. Every treasury payment, and every new liquidity fund destination, waits at least 72 hours (up to 78) on chain before money can move to it |

## The launch contracts

| Contract | File | What it guards |
|---|---|---|
| Emission | `01-emission-tests/emission.es` | The box that pays each block's reward and enforces the split |
| Treasury accumulation | `02-treasury-tests/treasury_accumulation.es` | Each block's 4%, until it is forwarded to the treasury |
| Treasury | `02-treasury-tests/treasury_governance.es` | The treasury: 2 of 3 signers, a wait of 72 to 78 hours on every payment |
| Liquidity accumulation | `03-lp-fund-tests/lp_accumulation.es` | Each block's 3%, until it is forwarded to the liquidity fund |
| Liquidity fund | `03-lp-fund-tests/lp_fund.es` | The liquidity fund: 2 of 3 signers, payments only to destinations listed at least 72 hours earlier |

How each transaction works, with a diagram per transaction: [docs/launch-contracts.md](docs/launch-contracts.md).

Three things to know before reading them:

- **The signer keys in the two fund contracts in this repository are public test keys.** Their secrets are in the test suites. The public testnet's genesis was built with three other keys, used on the testnet only. Mainnet needs keys of its own before genesis. The node refuses to start on a fund contract that holds the public test keys, unless the setting `allowTestSignerKeys` is true. Only the local devnet settings file turns it on.
- **The three NFT ids are placeholders in the source.** They are fixed when a genesis state is built.
- **The liquidity fund whitelist gives public notice, not control of use.** The same signers who spend can add destinations. Once funds reach an exchange or a bridge, no contract on YOLO controls them.

## What has been tested

- Each contract has its own test suite, and `05-integration-tests` runs them together.
- On private test chains the node paid the 93 / 4 / 3 split on every block, and the 2,880 block miner lock held.
- Forwards from the accumulation boxes into both funds were made at 30 second block times, up to 189 boxes in one transaction.
- Merges of accumulation boxes were made with the tool in `10-keeper`: on a private test chain up to 190 boxes in one transaction, and on the public testnet on 10 December 2026 twenty merges of 1 to 150 boxes, unsigned and signed. Each merge on the testnet cost what the same merge had cost on the private chain.
- A GPU mined 3,370 blocks of a private test chain through a stock Ergo stratum bridge: a 64-block difficulty period, a 2 minute limit on how far a block's timestamp may be ahead of a node's clock, a block cost limit of 1,500,000 and a relay limit of 1,000,000. Block time averaged 31 seconds and no block was rejected. That run used the older mining table height, block height / 4.
- The public testnet has been mined at the current mining table size since 2 December 2026, by one GPU, with three stops of 6 to 32 hours.

## The public testnet

A public test network has been running since 2 December 2026. Its coins have no value and it may be reset.

| | |
|---|---|
| Seed node | `testnet-seed.yolochain.org:9120` |
| Explorer | <https://testnet-explorer.yolochain.org> |
| Node API, a limited set of routes | <https://testnet-node.yolochain.org/info> (answers `"network": "testnet"`) |

The node API serves twelve calls: `/info`, `/blocks/at/{height}` (block ids), `/blocks/lastHeaders/{n}` (n up to 99), `/blockchain/indexedHeight`, `/blockchain/balance`, `/blockchain/transaction/byId` and `/byAddress`, `/blockchain/box/byId` and `/byTokenId`, `/blockchain/token/byId`, `/utxo/byId`, and transaction submission at `/transactions/bytes`. Full blocks and unspent boxes by address are not served; use the explorer for those. Wallet, peer and mining routes are not served.

**You cannot yet run your own node on this network.** No node build or testnet settings file has been published. The `yolo-testnet.conf` in the node source is a base file, not the public testnet's settings. The node source on the `main` branch of [yolo-node](https://github.com/YOLO-Sigmachain/yolo-node) still has the older mining table height, block height / 4, so it cannot follow the testnet. A matching source will be published. Do not try to match the testnet by changing settings on a build from `main`: that source has no setting for the 1,527,810 offset, and it ignores an unknown key in `ergo.chain.powScheme` without a message.

**Wallets for this network** are published as pre-releases: the browser wallet, for Firefox and Chrome, on the [yolo-wallet-web releases page](https://github.com/YOLO-Sigmachain/yolo-wallet-web/releases), and the Android wallet on the [yolo-wallet-mobile releases page](https://github.com/YOLO-Sigmachain/yolo-wallet-mobile/releases). They are test builds. Make a new recovery phrase in them, never one that holds real funds: YOLO uses the same kind of keys as Ergo.

The testnet's genesis holds all five contracts: emission v1.5, the two accumulation contracts v2.3, and the treasury and liquidity fund contracts v2.2. The fund contracts in this repository are now v2.3; [docs/launch-contracts.md](docs/launch-contracts.md#what-the-public-testnet-runs) lists the differences.

## What does not exist yet

- A node build, a settings file and matching node source for the public testnet. The one release of `yolo-node` is a test build for a private devnet on your own machine; it does not join the public testnet.
- A mainnet, and a mainnet starting difficulty.
- Final signer keys for the treasury and the liquidity fund.
- Wallet builds in an app store or extension store, and an iPhone build of the mobile wallet.

## Repository layout

| Directory | Contents |
|---|---|
| `01-emission-tests` | Emission contract, a reference model of the schedule, and tests |
| `02-treasury-tests` | Treasury accumulation and treasury contracts, with tests |
| `03-lp-fund-tests` | Liquidity accumulation and liquidity fund contracts, with tests |
| `05-integration-tests` | Tests across all five contracts, and the script that compiles them |
| `09-fund-signing` | The signing tool for the two funds, with its own instructions |
| `10-keeper` | The keeper: the tool that merges old accumulation boxes, with its tests. `python3 -I keeper.py --help` prints its instructions |
| `docs` | The guides listed below |

## Running the tests

| What | Where | Command |
|---|---|---|
| Emission model tests | `01-emission-tests` | `python3 test_emission_exhaustive.py` |
| Contract tests | `01-emission-tests`, `02-treasury-tests`, `03-lp-fund-tests`, `05-integration-tests` | `cargo test --release` |
| Signing tool tests | `09-fund-signing` | `python3 -I test_fundsign.py` |
| Keeper tests | `10-keeper` | `python3 -I test_keeper.py` |
| Check the compiled contracts match the source | `05-integration-tests/compile` | `python3 gen_trees.py --check` (needs scala-cli and a JVM) |

## Documents

- [docs/launch-contracts.md](docs/launch-contracts.md): what each contract does, one transaction at a time.
- [docs/developer-guide.md](docs/developer-guide.md): what differs from Ergo for people building on YOLO.
- [docs/solo-mining-guide.md](docs/solo-mining-guide.md): node, stratum bridge and GPU miner.
- [docs/node-changes.md](docs/node-changes.md): what the node changes from Ergo.

## Related repositories

All are forks, published so that every change from the original project can be seen.

| Repository | Fork of |
|---|---|
| `yolo-node` | ergoplatform/ergo |
| `yolo-wallet-web` | nautls/nautilus-wallet |
| `yolo-wallet-mobile` | minotaur-ergo/minotaur-wallet |
| `yolo-sigma-rust` | ergoplatform/sigma-rust |
| `yolo-explorer-backend` | ergoplatform/explorer-backend |
| `yolo-graphql` | nautls/ergo-graphql |
| `yolo-explorer` | arkadianet/kadia-explorer |

## Licence

MIT. See [LICENSE](LICENSE).
