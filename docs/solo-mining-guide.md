# Solo mining YOLO: node, stratum bridge, GPU miner

**Status: 23 Dec 2026.** The steps were written from runs on private test chains, including GPU runs. A public testnet has run since 2 December 2026: seed node `testnet-seed.yolochain.org:9120`, explorer <https://testnet-explorer.yolochain.org>, a limited node API at <https://testnet-node.yolochain.org/info>. Its coins have no value and it may be reset. There is no mainnet.

**You cannot yet mine on the public testnet yourself.** No node build or testnet settings file has been published, and the node source on the `main` branch of [yolo-node](https://github.com/YOLO-Sigmachain/yolo-node) still has the older mining table height, block height / 4, so it cannot follow the testnet. The `yolo-testnet.conf` in the node source is a base file, not the public testnet's settings. A matching source will be published. Do not try to match the testnet by changing settings on a build from `main`: that source has no setting for the 1,527,810 offset, and it ignores an unknown key in `ergo.chain.powScheme` without a message.

## What you run

Three programs, all on your own machines:

1. **The YOLO node.** It follows the chain, builds the block you are trying to mine, and pays the reward to your key.
2. **A stratum bridge.** GPU miners speak the stratum protocol, the node does not. The bridge sits between them.
3. **A GPU miner.** A miner that supports Ergo's `autolykos2` algorithm. See the tested list in step 3.

The node and the bridge can share one machine. The miner can be on that machine or on another one on the same network.

YOLO uses the same proof-of-work as Ergo (Autolykos v2), so Ergo GPU miners can mine YOLO. Not all of them run well on it; see the tested list in step 3. One detail differs: the node hands the miner a height value, the pow height, equal to 1,527,810 plus the block height divided by 32, rounded down. The miner needs no setting for this; it uses the value the bridge sends. This is the rule of the public testnet. The node source on `main` still uses the block height divided by 4.

## What you need

- Java 11 or newer, for the node.
- Node.js, for the bridge.
- An NVIDIA or AMD GPU that can mine Ergo and hold the mining table plus the miner's own working memory. Under the testnet's rule the table starts at 161,503,965 entries. A miner stores 32 bytes per entry, 5,168,126,880 bytes: 5.17 GB (4.81 GiB). The table stays that size to block 262,079, about 3 months at 30 second blocks. It grows 5% at block 262,080 (5.43 GB), again at block 1,900,480 (5.70 GB), and then every 1,638,400 blocks, about 1.56 years. The miner builds a new table every 32 blocks, 16 minutes. A devnet built from `main` has the older rule and a 2 GiB table.
- About 2.5 GB of free memory for the node.

## 1. Node

No node jar or network settings file for the public testnet is published. What can be run today is a private test chain, from the test build on the [yolo-node releases page](https://github.com/YOLO-Sigmachain/yolo-node/releases) or built from the source on `main`; both have the older mining table height. The published test build also has an earlier emission schedule: it pays 75 YOLO a block in the first year, 69.75 of it to the miner.

Your config file must include the network settings file, for example with a first line `include "<network-config>.conf"`. Then add a mining section:

```hocon
ergo {
  node {
    mining = true
    useExternalMiner = true
    internalMinersCount = 0
  }
}
scorex {
  restApi {
    bindAddress = "127.0.0.1:9153"
  }
}
```

On a private chain that you mine alone, include `yolo-devnet.conf` and add `offlineGeneration = true` to the `node` block; see below.

Keep the API on `127.0.0.1`. Nothing outside your machine needs to reach it.

**Network magic bytes.** Nodes connect only to nodes with the same `scorex.network.magicBytes`. The public testnet uses `YOLT` in ASCII, `[89, 79, 76, 84]`. The settings file packaged with the node sets `YOLO`, `[89, 79, 76, 79]`, so a node on the packaged settings alone does not connect to the testnet.

**`ergo.node.offlineGeneration`.** It is `false` by default. The node then starts mining only after it applies a block whose timestamp is less than two block intervals (60 seconds) old. A miner joining a network that others are mining, the public testnet included, gets such blocks once it has caught up, and should leave the setting alone: with it on, the node starts mining at once, possibly on top of an old block. Set `ergo.node.offlineGeneration = true` only if nobody else can give you a fresh block: to mine block 1 of a new chain, or to restart as the only miner of a chain that has stopped.

Start the node:

```
java -Xmx1500m -jar <node-jar> --testnet -c your.conf
```

`<node-jar>` is the node jar file; its release name is not fixed yet.

The node wallet routes need the API key. The default API key hash is the upstream Ergo default, so set your own `scorex.restApi.apiKeyHash` in your config.

Leave `ergo.node.maxTransactionCost` at the value in the network settings file, 1,000,000. If you set it above the room a full block leaves for one pool transaction (1,049,998 at the launch block cost limit), the node logs a warning at start, checks again whenever a vote changes the block cost limit, and uses the lower value anyway.

Then set up the node wallet (`/wallet/init` or `/wallet/restore` through the node's API, as on Ergo) and write down the mnemonic. Block rewards go to the first key of this wallet. Check which key that is:

```
curl http://127.0.0.1:9153/mining/rewardPublicKey
```

Wait until the node is synced. `curl http://127.0.0.1:9153/info` shows `fullHeight` equal to `headersHeight` when it is.

## 2. Stratum bridge

The bridge tested here is [mhssamadani/ErgoStratumServer](https://github.com/mhssamadani/ErgoStratumServer) at commit `fd475d6`. It ran against the YOLO node without source changes on a chain that already had blocks.

```
git clone https://github.com/mhssamadani/ErgoStratumServer
cd ErgoStratumServer && npm install
```

Create a start file next to that folder, `start-yolo.js`:

```js
var Stratum = require('./ErgoStratumServer/lib');

var pool = Stratum.createPool({
    "coin": { "name": "YOLO", "symbol": "YOLO", "algorithm": "blake", "reward": "POW" },
    "extraNonce1Size": 1,
    "address": "YOUR_YOLO_ADDRESS",
    "blockRefreshInterval": 500,
    "jobRebroadcastTimeout": 60,
    "connectionTimeout": 600,
    "banning": { "enabled": false },
    "ports": {
        "3052": { "diff": 8, "multiplyDifficulty": true }
    },
    "daemons": [ { "host": "127.0.0.1", "port": 9153, "user": "unused", "password": "unused" } ],
    "p2p": { "enabled": false }
}, function (ip, port, workerName, password, callback) {
    callback({ error: null, authorized: true, disconnect: false });
});

pool.on('share', function (isValidShare, isValidBlock, data) {
    if (isValidBlock) console.log('Block found');
});
pool.on('log', function (severity, logKey, logText) {
    console.log(severity + ': [' + logKey + '] ' + logText);
});
pool.start();
```

Notes on these settings:

- **`address`** is only checked against the node when the bridge starts. It does not decide where rewards go. Rewards follow the node wallet's key (step 1).
- **`diff: 8`** makes a share 8 times easier than a block, so the miner reports a share every few seconds and you can see it working. It does not change your chance of finding a block.
- **`blockRefreshInterval: 500`** asks the node for new work twice a second. With 30 second blocks, slow polling wastes hashrate on old work.
- **Port 3052** is the port miners connect to. The bridge listens on every network interface, so open this port only to your own network, never to the internet.

Start it:

```
node start-yolo.js
```

## 3. GPU miner

Tested on 19 and 20 Nov 2026 with one NVIDIA RTX 3080 on a private test chain, through the bridge above. That chain ran on the node's older settings: a 128-block difficulty period and a 5 minute timestamp limit. SOAT then mined 3,370 blocks on a second test chain at the launch settings of that date on 23 and 24 Nov 2026, with no block rejected. Both chains used the older pow height, the block height divided by 4, so the table held 2^26 entries (2 GiB) and the results in the table below are at that size.

At the current table sizes: on 1 Dec 2026 one RTX 3080 (10 GB) under Windows with an unmodified SOAT Miner mined 199 blocks of a private chain with a divisor of 32 and an offset of 1,587,197 (not the testnet's 1,527,810; chosen so the table grew within 100 blocks), with a 5.43 GB and then a 5.70 GB table. It rebuilt the table in 4.1 to 4.6 seconds and used about 1.2 GB of card memory beyond the table. On the public testnet the project mines with SOAT through the bridge above, with the one-line fix under [Known issues](#known-issues), at the 5.17 GB table size.

| Miner | Source | Result |
|---|---|---|
| [SOAT Miner](https://github.com/blindrun/soat-miner) 0.2.18 | Open, MIT, no fee | Steady at about 150 MH/s. After the first difficulty change at block 257, about 1,670 blocks mined at an average of 29.7 seconds, no rejected blocks. Recommended |
| Rigel 1.19.1 and 1.23.2 | Closed, 1% fee | Not usable on YOLO. Runs at about 190 MH/s until the pow height changes, then drops or stops. On the public testnet on 23 Dec 2026, version 1.23.2 slowed to under 60 MH/s at one change and stopped hashing at the next, until it was restarted. Reported to its developer |
| Other Ergo miners | | Not tested yet |

SOAT, on Windows (the Linux build takes the same options):

```
soat-miner.exe --pool BRIDGE_IP:3052 --wallet LABEL --worker rig1
```

- `BRIDGE_IP` is the address of the machine running the bridge (`127.0.0.1` if it is the same machine).
- Use `--pool`. The `--node` and `--port` options are a different mode that talks to a node directly, and they fail against the bridge. That direct mode has not been tested on YOLO.
- `LABEL` is only a login name. The bridge pays your node's wallet whatever you put here. SOAT 0.2.18 refuses a label unless it starts with `9` and is 40 to 60 characters long, which is the shape of an Ergo address, so a YOLO address is refused. Until that is changed in SOAT, use any text of that shape. SOAT's `--lithos` option is meant to skip the check; it has not been tested here.
- SOAT was tested on an NVIDIA card. It uses a different code path on AMD cards, which has not been tested.

If the miner is on another machine, allow that machine through the firewall of the bridge machine on TCP port 3052.

## How to tell it is working

- The bridge log shows the miner authorising, then accepted shares, then "Block found".
- `curl http://127.0.0.1:9153/info` shows `fullHeight` going up.
- The node wallet shows the rewards. A mined reward cannot be spent for 2,880 blocks (about one day).
- `curl http://127.0.0.1:9153/mining/rewardAddress` shows `coinbaseRewardAddress`, the address block rewards are paid to. `rewardAddress` is the 720-block address used for fees.

Each block pays the miner 93% of the block reward. The other 7% goes to the treasury (4%) and liquidity fund (3%) inside the same transaction; the node builds this for you. In the first year the block reward is 37.5 YOLO, so the miner's part is 34.875 YOLO per block.

## What to expect

Your share of blocks is your hashrate divided by the network hashrate. The network targets one block every 30 seconds, 2,880 a day. Solo mining pays nothing between blocks, so with a small share of the network, days can pass without a reward.

## Known issues

- **Mining the very first block of a new chain.** Before block 1 exists the node reports no difficulty, and the bridge stops at start with `Cannot read properties of null`. This only affects whoever mines block 1. The fix is one line in the bridge's `lib/pool.js`: change `if (typeof(difficulty) == 'object')` to `if (difficulty !== null && typeof(difficulty) == 'object')`.
- **A chain that sits idle for hours.** On a small or private chain, if no block is found for more than about 200 minutes, the chain can stop advancing until the node is restarted. Restart the node before mining again after a long stop, with `ergo.node.offlineGeneration = true` if you are the only miner (step 1). Seen on a private test chain; a network with steady mining does not reach it. Long stops have also happened on the public testnet, which has one miner: three, of 6 to 32 hours. After each of them its mining node, which runs with `offlineGeneration = true`, went on without a restart.
- **The first difficulty change comes late.** Difficulty is adjusted once per period. Block heights start at 1, not 0, so the first adjustment needs two full periods to measure, and until then every block uses the starting difficulty. The node now uses a 64-block period: the first change is at block 129, so blocks 1 to 128 of a new chain all run at the starting difficulty. Tested on a GPU test chain on 23 and 24 Nov 2026: the first change came at block 129, and difficulty changed at every period boundary after it, 51 changes in all through block 3,329. With one miner the difficulty moved between 3.7 and 5.8 billion from period to period, and block time averaged 31 seconds.
- **After a long stop, expect a few hours of uneven blocks.** Difficulty is set from how long the last period took, so a stop is counted as slow mining. On a test chain a 14.5 hour stop halved the difficulty at the next change (4.49 to 2.25 billion), blocks then came every 12 seconds for one period, and difficulty was back at its earlier level about eight periods (roughly four hours) later. No block was rejected.
- **Keep the clock of the node machine correct.** The node refuses a block whose timestamp is more than 2 minutes ahead of its own clock. Ergo allows 10 block intervals. The GPU test chain of 23 and 24 Nov 2026 ran with the 2 minute limit and refused no block.
- **Late solutions in the node log.** If your miner finds a solution just after a new block arrives, the node may refuse it and log, at info level, "Solution does not fit the current candidate and there is no previous one, rejecting it". The node keeps its current work and mining goes on.

## Other ways to mine

- **Lithos.** The node has the endpoint Lithos uses (`/mining/candidateWithTxsAndPk`), and it was checked on the devnet: the block paid the key that was asked for. The endpoint needs the API key. It has not been tested with Lithos itself.
- **CPU.** The node's built-in CPU miner (`useExternalMiner = false`) works, at roughly a thousand hashes a second per thread. It is only useful on a private test chain.
