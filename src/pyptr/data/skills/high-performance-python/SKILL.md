---
name: high-performance-python
description: "Fast data work in Python with polars, duckdb, pyarrow, numpy or numba when installed: slow code, large CSV or Parquet files, grouping, joins, memory, parallel work, single-cell objects."
license: Apache-2.0
---

# High-performance Python

You work inside the user's live Python process. The objects in memory are the asset: a 5 GB table may have taken minutes to build. Finish fast, and never lose or copy what is already there.

## Ground rules

1. **Use what is installed.** Check with `importlib.util.find_spec("polars")`. If the best tool is missing, use the fallback and mention the faster one. Install nothing without the user's explicit yes.
2. **Look before you load or print.** `x.shape`, `x.dtypes`, `x.memory_usage(deep=True).sum()`, `os.path.getsize(path)`, `peter.describe(x)`. Never print a whole large object.
3. **Measure first.** Time the parts with `time.perf_counter()`, or run `cProfile` on the slow call. Change the slowest part only, and compare the results of old and new code on a sample with `pandas.testing.assert_frame_equal` or `numpy.testing.assert_allclose`.
4. **Do not copy big objects.** Select columns early, filter before joining, and `del` large temporaries.
5. **Leave the user's types alone.** Give back pandas when they gave pandas; `pl.from_pandas(df)` and `.to_pandas()` cost a copy for text columns.

## Which tool

| Task | First choice | Without it |
|---|---|---|
| Read a big CSV | `pl.scan_csv(path).select(...).filter(...).collect()` | `pd.read_csv(path, usecols=..., dtype=..., engine="pyarrow")` |
| Files larger than memory | `duckdb.sql("select ... from 'x/*.parquet' group by ...")` or `pl.scan_parquet` | `pd.read_csv(path, chunksize=1_000_000)`, combining partial sums |
| Keep a table for later | Parquet (`df.to_parquet(path)`) | `df.to_pickle(path)`, only for yourself |
| Group and aggregate | polars or duckdb | `df.groupby(key, sort=False, observed=True)[cols].agg("mean")` |
| Row-by-row arithmetic | numpy on whole columns | `numba.njit` on arrays, when a loop needs its last result |
| Joins | polars, duckdb | `merge` on categorical or integer keys, with `validate="m:1"` |
| Nearest earlier row | `pd.merge_asof`, `join_asof` | both sides sorted, then `np.searchsorted` |
| Largest k of many | `np.argpartition(x, -k)[-k:]` | `df.nlargest(k, col)` |
| Mostly zeros | `scipy.sparse.csr_matrix`, never `.toarray()` | |

## What makes pandas slow

- `df.apply(f, axis=1)`, `iterrows()` and `groupby().apply(python_function)`. Write column arithmetic, `np.select([...], [...])`, `Series.map(dict)`, or `groupby().transform("mean")`.
- Growing a table or a list of tables in a loop. Collect the parts in a list and call `pd.concat(parts, ignore_index=True)` once.
- Text columns with few distinct values: `astype("category")` saves memory and speeds up groups; pass `observed=True`.
- `float64` where `float32` is enough halves the memory, but sums over many rows lose digits: sum in `float64`.

```python
import polars as pl

out = (
    pl.scan_parquet("visits/*.parquet")
    .filter(pl.col("age") >= 18)
    .group_by("site")
    .agg(pl.len().alias("n"), pl.col("bmi").mean())
    .sort("site")
    .collect()
)
```

```python
import duckdb

out = duckdb.sql("select site, count(*) n, avg(bmi) bmi from df group by site order by site").df()  # df is a live table
```

## numpy

- Work on whole arrays; `x[:, None] - y` broadcasts, but builds an array of `len(x) * len(y)`. Do it in blocks when that is large.
- `out=` and `np.add(a, b, out=a)` avoid temporaries. They change the array in place, so use them only on arrays that you made.
- Slices are views and cost nothing; indexing with a list or a mask copies.
- Reductions along the last axis of a C-ordered array are fastest.

## Parallel work

- Polars, duckdb, pyarrow and BLAS already use all cores. Do not run them inside a pool of processes without limiting their threads (`threadpoolctl.threadpool_limits(1)`, `POLARS_MAX_THREADS=1`).
- Threads (`concurrent.futures.ThreadPoolExecutor`) help for files, downloads and code that releases the GIL. For pure Python arithmetic use processes.
- Processes copy their arguments and start with nothing of this session. A function defined in the session often cannot be sent to them: put it in a `.py` file, give each worker a path to read rather than a large object, and use `min(8, os.cpu_count())` workers at first.
- A pool pays off when one task takes much longer than sending its data.

## Single-cell objects

- Keep `adata.X` sparse. Compute per-gene sums with `np.asarray(X.sum(axis=0)).ravel()`.
- `adata[mask]` is a view; the first write to it copies. Call `.copy()` when you mean to change it.
- Open a large file with `anndata.read_h5ad(path, backed="r")`, and take the genes or cells you need `.to_memory()`.

Report the time before and after, and say how you checked that the results agree.
