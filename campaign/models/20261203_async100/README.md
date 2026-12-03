# Async100: 20 synthetic systems where every inter-function call is asynchronous

FGCS 2026 revision, reviewer comment R5.2 (a fourth class next to 20250522_synch, 20250526_asynch, 20250528_par).
Generated 2026-12-03 with the existing jLQN generator (`random-LQN-generator/`), same parameters as the 2025 classes
except the share of asynchronous calls (100%) and no AND-forks.

## Generator command and seed

```
cd <fresh empty dir>
~/git/jLQN/random-LQN-generator/env/bin/python -B ~/git/jLQN/random-LQN-generator/lqn_generator_jinja2.py \
    --num-lqns 20 --min-functions 4 --max-functions 19 --prob-edge 1.0 --call-avg 1 --call-var 0 \
    --prob-async 1.0 --prob-parallel 0 --seed 20261203
cp LQNs/20261203/*.lqn ~/git/jLQN/results/lqnmodel/20261203_async100/
```

- Seed **20261203** (today's date; the first and only seed tried, no selection over seeds).
- Reproducible: three runs in three fresh folders gave byte-identical files (SHA256 below).
- Environment: `random-LQN-generator/env` (Python 3.12.8, Jinja2 3.1.5, numpy 2.2.2). Generator files as last committed
  in c19dbe5 (2025-05-28, unchanged on branch `fgcs-campaign`), plus the uncommitted `--seed` change below.

## Change to the generator (only one)

The generator had no seed. Added a `--seed` flag (9 added lines, nothing removed; default `None` = unseeded, the old
behaviour):

- `utils.py`, `get_cli()`: `parser.add_argument("-seed", "--seed", type=int, default=None, ...)`
- `lqn_generator_jinja2.py`: `import numpy as np`; in `__main__`, if `args.seed` is set, `random.seed(seed)` and
  `np.random.seed(seed)` before any draw.

No change was needed for the async share: `--prob-async` already exists. With 1.0, every task that is not called by
the client (Task2..TaskN-1) receives only `z` calls. Task1 is called only by the client Task0 (DAG edges go i -> j
with 1 <= i < j), and that call stays `y`, as in all 2025 classes (the client waits for the entry function).

## Parameters and their match with the 2025 classes

| parameter | value | 2025 classes (audit 2026-11-28, inferred from the models) |
|---|---|---|
| tasks per model (incl. client) | U{4..19} | same (`--min-functions 4 --max-functions 19`) |
| DAG edge probability | 1.0 (complete DAG on Task1..TaskN-1) | same |
| calls per edge | 1 | same |
| own demand of each activity `acti<i>` | U[0.02, 3.0] s, 2 decimals (hard-coded in `utils.random_service_time`) | same |
| OR probabilities | equal split, 2 decimals, first branch takes the remainder (`utils.get_probability`) | same |
| async share (`--prob-async`) | 1.0 | Synch 0.1, Async 0.4, Paral 0 |
| AND-forks (`--prob-parallel`) | 0 | Synch 0, Async 0, Paral 0.4 |

Same static parser on the four classes (own demand = `s acti<i>` of Task1..TaskN-1):

| class | Nf range, mean | own demand min / max / mean (s) | OR branch probabilities | models with `&` |
|---|---|---|---|---|
| 20250522_synch | 4-19, 10.60 | 0.06 / 2.99 / 1.495 | 0.02-0.5 | 0 |
| 20250526_asynch | 5-19, 9.30 | 0.04 / 3.00 / 1.633 | 0.02-0.5 | 0 |
| 20250528_par | 4-18, 10.70 | 0.03 / 3.00 / 1.500 | 0.02-0.5 | 18 |
| **20261203_async100** | 4-18, 9.95 | 0.05 / 2.97 / 1.532 | 0.02-0.5 | 0 |

**Naming.** `lqnXX-Nf.lqn`: Nf is the number of tasks **including the client Task0**, as in 2025 (e.g.
`20250522_synch/lqn05-4f.lqn` has Task0..Task3 = 3 functions). Functions to deploy = Nf - 1.

## Order (ORDER.txt) and the balanced first 10

The campaign may run only the first 10 lines of `ORDER.txt`. Rule (deterministic, by size only):
size bins on Nf: small 4-8, medium 9-13, large 14-19. Within each bin, sort by (Nf, name) and take 3 / 4 / 3 models
at evenly spaced positions (`round(j (m-1) / (k-1))`, j = 0..k-1, m = bin size, k = picks; Python `round`). The other
10 follow in name order.

| subset | Nf range, mean | small / medium / large | functions | CPU-s per request | functions per request |
|---|---|---|---|---|---|
| first 10 | 4-18, 10.90 | 3 / 4 / 3 | 99 | 2.49-8.41 (median 6.01) | 2.50-4.42 |
| all 20 | 4-18, 9.95 | 7 / 9 / 4 | 179 | 2.49-8.41 (median 5.64) | 2.50-4.42 |

## Size table (ORDER.txt order)

"functions/request" and "CPU-s/request" are visits and CPU demand per client request (all functions, sync or async),
from the closed form (`analytic_delay.py`). "fluid b\* max" is the largest NTLqn/ncopt over the system's functions.

| # | model | size | Nf (tasks incl. client) | functions | z calls | OR forks | client think Z (s) | own demand min-max (s) | functions/request | CPU-s/request | fluid b* max |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | lqn10-4f.lqn | small | 4 | 3 | 3 | 1 | 1.96 | 0.79-1.18 | 2.50 | 2.49 | 1.000013 |
| 2 | lqn18-5f.lqn | small | 5 | 4 | 6 | 2 | 0.25 | 1.27-2.84 | 2.84 | 5.33 | 1.000008 |
| 3 | lqn01-8f.lqn | small | 8 | 7 | 21 | 5 | 0.84 | 0.23-2.56 | 3.44 | 5.39 | 1.000042 |
| 4 | lqn06-9f.lqn | medium | 9 | 8 | 28 | 6 | 0.21 | 0.06-2.83 | 3.61 | 5.89 | 1.000168 |
| 5 | lqn09-10f.lqn | medium | 10 | 9 | 36 | 7 | 1.53 | 0.11-2.94 | 3.75 | 5.08 | 1.000091 |
| 6 | lqn07-11f.lqn | medium | 11 | 10 | 45 | 8 | 0.42 | 0.59-2.97 | 3.84 | 8.41 | 1.000016 |
| 7 | lqn12-13f.lqn | medium | 13 | 12 | 66 | 10 | 2.63 | 0.25-2.70 | 4.04 | 8.14 | 1.000041 |
| 8 | lqn02-14f.lqn | large | 14 | 13 | 78 | 11 | 0.94 | 0.05-2.47 | 4.15 | 6.12 | 1.000208 |
| 9 | lqn20-17f.lqn | large | 17 | 16 | 120 | 14 | 0.28 | 0.36-2.91 | 4.28 | 6.29 | 1.000028 |
| 10 | lqn16-18f.lqn | large | 18 | 17 | 136 | 15 | 1.15 | 0.21-2.81 | 4.42 | 7.32 | 1.000041 |
| 11 | lqn03-12f.lqn | medium | 12 | 11 | 55 | 9 | 2.37 | 0.05-2.86 | 3.94 | 6.58 | 1.000199 |
| 12 | lqn04-7f.lqn | small | 7 | 6 | 15 | 4 | 0.04 | 0.31-2.36 | 3.29 | 3.63 | 1.000032 |
| 13 | lqn05-5f.lqn | small | 5 | 4 | 6 | 2 | 2.21 | 0.12-2.01 | 2.84 | 2.87 | 1.000084 |
| 14 | lqn08-9f.lqn | medium | 9 | 8 | 28 | 6 | 0.32 | 0.19-2.63 | 3.61 | 5.42 | 1.000052 |
| 15 | lqn11-10f.lqn | medium | 10 | 9 | 36 | 7 | 2.41 | 0.43-2.62 | 3.75 | 6.07 | 1.000024 |
| 16 | lqn13-16f.lqn | large | 16 | 15 | 105 | 13 | 2.77 | 0.13-2.94 | 4.28 | 5.83 | 1.000080 |
| 17 | lqn14-7f.lqn | small | 7 | 6 | 15 | 4 | 0.85 | 0.96-2.83 | 3.28 | 7.72 | 1.000010 |
| 18 | lqn15-9f.lqn | medium | 9 | 8 | 28 | 6 | 1.99 | 0.30-2.48 | 3.61 | 2.82 | 1.000033 |
| 19 | lqn17-4f.lqn | small | 4 | 3 | 3 | 1 | 1.66 | 1.03-2.90 | 2.50 | 4.98 | 1.000010 |
| 20 | lqn19-11f.lqn | medium | 11 | 10 | 45 | 8 | 0.05 | 0.28-2.65 | 3.84 | 5.44 | 1.000036 |

## Checks (all 20 pass)

| check | tool | result |
|---|---|---|
| (a) parses | MPP4Lqn parser `parser.lqn_parser.parse_lqn_file` (~/git/MPP4Lqn @ 1c4c1b0, `.venv`) | 20/20; parsed tasks = Nf, 1 reference task; parsed AsynchCall = number of `z` lines, SynchCall = 1, AndFork = 0 |
| (b) all inter-function calls `z` | static parse of the call lines per `A Task<i>` block | 0 `y` between functions; the only `y` is Task0 -> Entr1; no `&`; OR probabilities sum to 1; all call counts 1 |
| (c) fluid model, unbounded resources | `lqn2opt.py MODEL --nt inf --nc inf --delta 1e5 --users 20`, b\* = NTLqn/ncopt | b\* in [1.0000030, 1.0002076] over 179 functions |
| (d) closed form | `audit/2026-11-28/mpp4lqn/scripts/analytic_delay.py MODEL 20` | JSON for 20/20, no flags, Nf-1 entries each; b\* = 1.0 exactly on 179/179 functions |

Negative control of the checker: on 20250526_asynch the same script flags all 20 models (inter-function `y` calls)
and finds b\* up to 88.45 (closed form) / 88.67 (fluid), so it can fail.

Note: `lqn2opt.py` writes `ntopt = 2` for every function here, because it takes `ceil(m*/c*)` of a ratio that is 1 plus
ODE residual (3e-6 to 2e-4). The campaign configurations do not use `ntopt`; they use the closed form,
k = max(1, round(U_t b\*)) = 1 (Wless `audit/2026-12-03/campaign/async100_configs.py`).

## SHA256

```
8353e424a9507504975a63f71937165237edd58c62e62b5601a9de58c7a0c578  lqn01-8f.lqn
54d165a736fead534c9cb13a28084a1e7a9b72b19b806bf15fe22b2d1a18dba6  lqn02-14f.lqn
06f3304c72e34b5a861508789ee1e7de0fcff333d4b709ea8becda873255d2b8  lqn03-12f.lqn
2e0e5a94d5a691ddbf86a65656aa2af706968100c5f3b782fea5d14e87558dbf  lqn04-7f.lqn
dc2f0b611c83b810833e8d731e6bdf2033128e952374ea29a8708a0ca9658b3a  lqn05-5f.lqn
01f011ebbe2b5c926007005a4f7de684e70ff7692c601d6f69fca5e0845a3a2f  lqn06-9f.lqn
18d2f7b2b0b2af3fbddb1994cf1c2544935a5ee79ae69251049cb961a594c2ac  lqn07-11f.lqn
b418cf8036c9f06cf21c1a454f059acdc4972aaca95d8cf034392dfb96397e5c  lqn08-9f.lqn
fa23fc5d777c34fa13af931d4e098cd7ed5af732301fc4818dacfb4ed9071394  lqn09-10f.lqn
a003ce5cdae3c9456719e37dfb0be6bac8fcd1254df40705d1034ffc367cc1a4  lqn10-4f.lqn
9b82ae04636685582e4468d3a81abbcdc4ae1945c6fb3166cf860bd7779e793d  lqn11-10f.lqn
8f28ef7f5ce082a9ae50ce02e0c4c64373b997c4293bec4d85eb64d95dacbdeb  lqn12-13f.lqn
ab029dcf1a77e486afb36baecf68dbad7779edd13eb92c03fa9b516e5739a3d0  lqn13-16f.lqn
a2cb30ccd3a825019ef826607b5232723da0c7c8e8d04f4cd4c76caef89f150b  lqn14-7f.lqn
7fdb6871bf46a3f4ae58bf6d6e571fac25100e6d5ac14adf9ea4111c9afef26f  lqn15-9f.lqn
5f07ab7e0e93383e3dc26d1cbaf6490ed61dc02077704ac49d24564301428214  lqn16-18f.lqn
a94b2a66adfc8a9dbb8f1b420415bcda86fd9ac5f100de2777dbca92e315c937  lqn17-4f.lqn
e482a11be8b7adb4e99dc42c1a58f854b92a495b4ac0341630fd1b18e0a70131  lqn18-5f.lqn
8fe591357ef6e4342b28c2faf17df35885112a5151d4b73d8e79110cb7422a16  lqn19-11f.lqn
5eeb8515b17e678f60481a1c58f405e09e1f351aa6c99f0ed18078fc5ab8e67c  lqn20-17f.lqn
```
