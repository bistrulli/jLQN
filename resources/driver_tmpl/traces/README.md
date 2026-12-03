# Public serverless load traces for `traceShape.py`

Two public production traces, prepared so that `../traceShape.py` plays them exactly like the 2025
Twitter trace (`../twitter_20210101_730-24_freq120sec.mat`).

| file | dataset | rows |
|---|---|---|
| `azure2019.csv` | Azure Functions 2019, day `d01` | 494 + header |
| `huawei2023.csv` | Huawei Cloud Public 2023, `day_00` | 494 + header |

Each CSV has one column, `requests`: **raw** invocation counts summed over all functions, one value
per 120-s bin. The CSVs are not rescaled; `traceShape.py` min-max rescales every trace to
`[shift, shift+mod] = [10, 510]` users.

## How a trace is played (unchanged from 2025)

`traceShape.py` loads the series, rescales it, and every 30 s of run time sets
`users = data[int(run_time) % len(data)]` until `duration = 600` s. A run therefore plays
21 set-points at stride 30. Each step of 30 indices is 30 × 120 s = 1 h of trace time:
indices 0, 30, ..., 480, then it wraps to 16, 46, 76, 106 (with `len = 494`).

Select the trace with the environment variable `WL_TRACE`:

```
WL_TRACE=azure2019   # -> traces/azure2019.csv, resolved next to traceShape.py
WL_TRACE=huawei2023  # -> traces/huawei2023.csv
WL_TRACE=twitter     # -> twitter_20210101_730-24_freq120sec.mat
WL_TRACE=/some/path.csv   # any .csv (first column, header skipped) or .mat (key "tweets")
```

If `WL_TRACE` is unset or empty, the behaviour is the 2025 one: the constructor default
`twitter_20210101_730-24_freq120sec.mat`, opened relative to Locust's working directory. A set
`WL_TRACE` takes precedence over the `traceFile` argument. An unknown name is treated as a path and
fails with `FileNotFoundError`; it never falls back to Twitter silently.

## Layout: why 494 points, 07:30 onwards

The Twitter `.mat` holds **494** samples (keys `tweets` and `step = 0..493`), not 730. Its name
`20210101_730-24_freq120sec` reads as 2021-01-01, 07:30 to 24:00, 120-s bins. That window has
16.5 h = 495 bins, so the 494 samples fit it. This reading of the window is **inferred from the
file name**; the `.mat` itself carries no timestamps.

To give the same playback positions, both new traces use the same layout (`--layout twitter-window`,
the default): 494 bins of 120 s (two consecutive per-minute totals summed), starting at minute 450
(07:30) of the chosen day, i.e. minutes 450..1437 (07:30 to 23:58). No interpolation is involved.
None of the three datasets documents its time zone in the material used here, so "07:30" is the same
minute index of each dataset's own day, not an aligned wall-clock time.

The alternative `--layout fullday730` sums the whole day into 720 bins of 120 s and linearly
resamples them to 730 points (`np.interp` at 730 evenly spaced positions over bins 0..719). With 730
points the 600-s run plays indices 0..600 at stride 30, i.e. about 00:00 to 19:43 of the day, with
no wrap. That is a different part of the day from the Twitter run. It is not the committed default.

## Provenance

### Azure Functions 2019 (`azure2019.csv`)

- Paper: M. Shahrad, R. Fonseca, I. Goiri, G. Chaudhry, P. Batum, J. Cooke, E. Laureano,
  C. Tresness, M. Russinovich, R. Bianchini. *Serverless in the Wild: Characterizing and Optimizing
  the Serverless Workload at a Large Cloud Provider*. USENIX ATC 2020.
- Dataset description: https://github.com/Azure/AzurePublicDataset/blob/master/AzureFunctionsDataset2019.md
  (license: CC-BY, per that page).
- Download: https://github.com/Azure/AzurePublicDataset/releases/download/dataset-functions-2019/azurefunctions_dataset2019_azurefunctions-dataset2019.tar.xz
  (142,968,140 bytes, downloaded 2026-12-03).
- Archive sha256: `aff8b3ca7240a41a109e4ee598e0a96e45fcb92e7b8395ac19cb3748cd260d89`
- File used: `invocations_per_function_md.anon.d01.csv`, day `d01`, the first of the 14 days.
  It has 46,412 function rows and minute columns `1..1440`.
  sha256: `f9613ae91224d87b201ce8c7c618e80c94d6bf041992effb34c5aa710b3c20fa`
- Steps:
  1. Sum the 1440 minute columns over all rows (all functions and triggers) to get 1440 per-minute
     totals. Minimum 501,568, maximum 801,572, no zero minute.
  2. Take minutes 450..1437 and sum consecutive pairs to get 494 bins of 120 s.
- `azure2019.csv` sha256: `3a82a061f6e9bd0e8066a759a21277a4e0e3fccefdea1371bca4ee7b5ae3c6ec`

### Huawei Cloud 2023 (`huawei2023.csv`)

- Paper: A. Joosen, A. Hassan, M. Asenov, R. Singh, L. Darlow, J. Wang, A. Barker. *How Does It
  Function? Characterizing Long-term Trends in Production Serverless Workloads*. ACM SoCC 2023.
  DOI 10.1145/3620678.3624783, arXiv 2312.10127.
- Release: https://github.com/sir-lab/data-release, see `README_data_release_2023.md` (license
  CC BY 4.0). That release has two datasets. This trace uses **Huawei Public**: 5093 functions,
  26 days, one availability zone, requests per minute. The public-cloud FaaS setting is the closest
  analog of Azure Functions and GCF. **Huawei Private** (200 functions, 141 days) was not used.
- Download: Google Drive file `1RfkSxt9TddpOHiybEJFwUXfWqpsJyqSK` ("Requests per minute",
  Huawei Public), fetched as
  https://drive.usercontent.google.com/download?id=1RfkSxt9TddpOHiybEJFwUXfWqpsJyqSK&export=download&confirm=t
  (`public_dataset.zip`, 9,738,517 bytes, downloaded 2026-12-03).
- Archive sha256: `3806661b87d9f855336b8cdf2c5fc0a6595fa8ffaa2da792708826a7affe0f93`
- File used: `public_dataset/csv_files/requests_minute/day_00.csv`, day `day_00`. This is the first
  complete day: 1440 rows, timestamps 0..86340 s every 60 s, and every minute has data for at least
  one function. It has columns `day,time,0..5092`.
  sha256: `f9edb251ec856e0a921686225e2fcba4319d0d8303ea6cd40767ef0249586b59`
- Steps:
  1. Sum over the 5093 function columns per minute; an empty cell (no data) counts as 0, as
     `np.nansum` does in the official `src/demo_public.ipynb`. This gives 1440 per-minute totals.
     Minimum 11,241, maximum 131,636.
  2. Take minutes 450..1437 and sum consecutive pairs to get 494 bins of 120 s.
- `huawei2023.csv` sha256: `d62785c38165d988f43125609866911ebac95c42c8e39e0be92bfe82cd4f4e0a`

### Twitter 2021 (existing, for comparison)

- `../twitter_20210101_730-24_freq120sec.mat`, key `tweets`, 494 values.
  sha256: `56de47fd83f7f5120c864c1446e02fe5ad831577e1ae9b430fc0d62bea5c0c03`

## Shape of the three traces

Metric definitions, all on the stored series `x`:

- **peak/trough**: `max(x) / min(x)`.
- **burst per 120-s bin**: `max |x[i+1] - x[i]| / mean(x)`.
- **burst per minute**: the same, computed on the per-minute totals of the window. This is n/a for
  Twitter, which only exists at 120 s.
- **played users**: the min and max of the 21 user counts `traceShape.py` actually sets in a 600-s
  run (after rescaling to [10, 510]).

| trace | points | peak/trough | burst per 120-s bin | burst per minute | played users (600-s run) |
|---|---|---|---|---|---|
| twitter (2025) | 494 | 1.88 | 0.179 | n/a | 41-380 |
| azure2019 | 494 | 1.45 | 0.177 | 0.207 | 111-391 |
| huawei2023 | 494 | 4.68 | 1.035 | 1.186 | 28-422 |

One line per trace:

- **Twitter**: a smooth diurnal curve (peak/trough 1.9) with small 2-minute steps (max 18% of mean).
- **Azure 2019**: the flattest of the three (peak/trough 1.45); its 2-minute steps are as small as
  Twitter's (max 18% of mean).
- **Huawei 2023**: strongly bursty (peak/trough 4.7). A single 2-minute step can exceed the mean
  (max 104% of mean, at 08:50; similar steps occur at 08:42, 18:50 and 20:24).

## Regenerate

```
python3 make_traces.py --raw-dir /path/outside/the/repo            # default twitter-window layout
python3 make_traces.py --raw-dir /path/outside/the/repo --layout fullday730 --out-dir /tmp/x
```

`make_traces.py` needs `numpy`; it also needs `scipy` for the Twitter row of the table. It
downloads each archive once into `--raw-dir`, checks the archive against the pinned sha256 above,
caches the extracted Azure day under `--raw-dir/azure/extracted/`, writes the CSVs, and prints the
sha256 values and the shape table. Never put the raw data in the repo: this directory is copied into
every generated driver by `LqnToGcf.copyTmpFun`.
