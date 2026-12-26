"""Statistics with their sample sizes, assumptions and plain-language evidence."""

from __future__ import annotations

import re

import numpy as np
import pandas as pd
from scipy import stats

MIN_CONTROL, MIN_TREND, MIN_GROUP = 20, 10, 5
MAX_COLUMNS = 12
_PLOT_POINTS = 600


def describe(values: np.ndarray) -> dict:
    n = len(values)
    out = {"n": n}
    if not n:
        return out
    q1, median, q3, p90, p95 = np.percentile(values, [25, 50, 75, 90, 95])
    out.update(mean=values.mean(), median=median, minimum=values.min(), maximum=values.max(), q1=q1, q3=q3,
               p90=p90, p95=p95, outliers=int(((values < q1 - 1.5 * (q3 - q1)) | (values > q3 + 1.5 * (q3 - q1))).sum())
               if n >= 4 else None)
    if n >= 2:
        std = values.std(ddof=1)
        half = stats.t.ppf(0.975, n - 1) * std / np.sqrt(n)
        out.update(std=std, cv_pct=std / abs(values.mean()) * 100 if values.mean() else None,
                   mean_ci_low=values.mean() - half, mean_ci_high=values.mean() + half)
    return out


def control_chart(values: np.ndarray) -> dict | None:
    """Individuals chart: limits from the average moving range (sigma = MR / 1.128)."""
    if len(values) < MIN_CONTROL:
        return None
    centre = values.mean()
    sigma = np.abs(np.diff(values)).mean() / 1.128
    lower, upper = centre - 3 * sigma, centre + 3 * sigma
    outside = np.flatnonzero((values < lower) | (values > upper))
    keep = np.union1d(np.linspace(0, len(values) - 1, min(len(values), _PLOT_POINTS)).astype(int), outside[:200])
    return {"centre": centre, "lower": lower, "upper": upper, "sigma": sigma, "out_of_control": int(len(outside)),
            "points": [{"i": int(i), "value": values[i], "out": bool(values[i] < lower or values[i] > upper)}
                       for i in keep]}


def series(name: str, values: np.ndarray) -> dict:
    """Everything that can be said about one column of measurements, in order."""
    result = {"name": name, "summary": describe(values), "chart": control_chart(values), "findings": [], "caveats": []}
    n = len(values)
    if n < 2 or np.ptp(values) == 0:
        result["caveats"].append("Too few or identical values: no variation can be assessed.")
        return result
    counts, edges = np.histogram(values, bins=min(20, max(5, int(np.sqrt(n)))))
    result["histogram"] = [{"low": edges[i], "high": edges[i + 1], "count": int(c)} for i, c in enumerate(counts)]
    s = result["summary"]
    result["findings"].append(
        f"Mean {s['mean']:.4g} (95% CI {s['mean_ci_low']:.4g} to {s['mean_ci_high']:.4g}, n = {n}); median {s['median']:.4g}.")
    if 8 <= n <= 5000:
        p = stats.shapiro(values).pvalue
        result["normality_p"] = p
        if p < 0.05:
            result["findings"].append(f"The values are not normally distributed (Shapiro-Wilk p = {p:.3g}).")
    lag = np.corrcoef(values[:-1], values[1:])[0, 1] if n > 2 and np.ptp(values[:-1]) and np.ptp(values[1:]) else 0.0
    result["autocorrelation"] = lag
    dependent = abs(lag) > 0.5
    if dependent:
        result["caveats"].append(
            f"Neighbouring values are strongly related (lag-1 correlation {lag:.2f}). The confidence interval "
            "and p-values assume independent values, so they look more certain than they are.")
    if result["chart"]:
        chart = result["chart"]
        chart["reliable"] = not dependent
        if dependent:
            result["findings"].append(
                "No control limits are reported: they assume independent values, and these readings follow "
                "each other closely. A time-series model would be needed.")
        else:
            result["findings"].append(
                f"{chart['out_of_control']} of {n} points are outside the control limits "
                f"{chart['lower']:.4g} to {chart['upper']:.4g}." if chart["out_of_control"]
                else f"All {n} points are inside the control limits.")
            result["caveats"].append("Control limits describe observed variation. They are not specification limits.")
    else:
        result["caveats"].append(f"A control chart needs at least {MIN_CONTROL} values.")
    if n >= MIN_TREND:
        rho, p = stats.spearmanr(np.arange(n), values)
        result["trend"] = {"rho": rho, "p": p}
        if p < 0.05 and abs(rho) >= 0.3:
            result["findings"].append(
                f"The values tend to {'rise' if rho > 0 else 'fall'} over the sequence (Spearman rho = {rho:.2f}, p = {p:.3g}).")
    return result


def measurements(frame: pd.DataFrame, time_column: str | None = None) -> dict:
    """Analysis of a file of readings (not an event log)."""
    caveats = []
    if time_column:
        from src.column_intelligence import date_order
        day_first, ambiguous = date_order(frame[time_column].head(3000))
        order = pd.to_datetime(frame[time_column].astype(str), errors="coerce", dayfirst=bool(day_first),
                               format="mixed", utc=True)
        if order.notna().mean() >= 0.9:
            frame = frame.assign(_order=order).sort_values("_order", kind="stable").drop(columns="_order")
        else:
            time_column = None
        if ambiguous:
            caveats.append(f"Dates could be read two ways; they were read as {'day' if day_first else 'month'} first.")
    if not time_column:
        caveats.append("No time column was used, so rows are taken in file order.")
    numeric = {}
    for name in frame.columns:
        if name == time_column:
            continue
        values = pd.to_numeric(frame[name], errors="coerce")
        if values.notna().sum() >= 2 and values.notna().mean() >= 0.8:
            numeric[str(name)] = values.replace([np.inf, -np.inf], np.nan)
    # A counter (1, 2, 3, ...) orders the readings; it is not a reading itself.
    for name in list(numeric):
        steps = np.diff(numeric[name].to_numpy(float))
        if (len(numeric) > 1 and len(steps) and steps[0] > 0 and np.allclose(steps, steps[0])
                and re.search(r"time|index|sample|reading|row|step|seq|\bs(r|l)?\b|\bno\b|^id$", name.lower())):
            del numeric[name]
            time_column = time_column or name
            caveats = [c for c in caveats if not c.startswith("No time column")]
            caveats.append(f"'{name}' only counts the rows, so it is used as their order and not analysed.")
    if not numeric:
        raise ValueError("No numeric column was found to analyse.")
    if len(numeric) > MAX_COLUMNS:
        caveats.append(f"Only the first {MAX_COLUMNS} of {len(numeric)} numeric columns are analysed.")
    for name in frame.columns:
        if str(name) != time_column and str(name) not in numeric:
            groups = frame[name].nunique()
            if 2 <= groups <= 50 and groups < len(frame) / 5:
                caveats.append(f"The rows cover {groups} different values of '{name}'. "
                               "The figures below mix them together.")
                break
    columns = []
    for name, values in list(numeric.items())[:MAX_COLUMNS]:
        item = series(name, values.dropna().to_numpy(float))
        missing = int(values.isna().sum())
        if missing:
            item["caveats"].append(f"{missing} rows have no number in this column.")
        columns.append(item)
    pairs = []
    names = list(numeric)[:MAX_COLUMNS]
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            both = pd.concat([numeric[a], numeric[b]], axis=1).dropna()
            if len(both) >= MIN_TREND and both.iloc[:, 0].nunique() > 1 and both.iloc[:, 1].nunique() > 1:
                pearson = stats.pearsonr(both.iloc[:, 0], both.iloc[:, 1])
                spearman = stats.spearmanr(both.iloc[:, 0], both.iloc[:, 1])
                pairs.append({"first": a, "second": b, "n": len(both), "pearson_r": pearson.statistic,
                              "pearson_p": pearson.pvalue, "spearman_rho": spearman.statistic,
                              "spearman_p": spearman.pvalue})
    if pairs:
        caveats.append("A correlation shows that two values move together, not that one causes the other.")
    return {"rows": len(frame), "time_column": time_column, "columns": columns, "correlations": pairs, "caveats": caveats}


def log_statistics(events: pd.DataFrame) -> dict:
    """Per-operation statistics, time Pareto and a test of whether operations differ."""
    valid = events[events["duration_minutes"].notna()]
    groups = {str(a): g.to_numpy(float) for a, g in valid.groupby("activity", sort=False)["duration_minutes"]}
    total = sum(v.sum() for v in groups.values())
    activities, running = [], 0.0
    for name, values in sorted(groups.items(), key=lambda item: -item[1].sum()):
        running += values.sum()
        activities.append({"activity": name, **describe(values), "total_minutes": values.sum(),
                           "share_pct": values.sum() / total * 100 if total else 0,
                           "cumulative_pct": running / total * 100 if total else 0})
    findings, test = [], None
    large = {k: v for k, v in groups.items() if len(v) >= MIN_GROUP}
    if len(large) >= 2 and np.ptp(np.concatenate(list(large.values()))) > 0:
        h, p = stats.kruskal(*large.values())
        n = sum(len(v) for v in large.values())
        effect = max(0.0, (h - len(large) + 1) / (n - len(large)))
        test = {"test": "Kruskal-Wallis (does not assume normal data)", "null_hypothesis":
                "All operations have the same duration distribution.", "alternative": "At least one differs.",
                "statistic": h, "p_value": p, "epsilon_squared": effect, "groups": len(large), "n": n}
        findings.append(
            f"Operation durations differ (H = {h:.1f}, p = {p:.3g}); operation explains about {effect:.0%} of the rank variation."
            if p < 0.05 else f"No clear difference in duration between operations (H = {h:.1f}, p = {p:.3g}).")
    if activities and total:
        top, covered = [], 0.0
        for item in activities:
            top.append(item["activity"])
            covered = item["cumulative_pct"]
            if covered >= 80 or len(top) == 5:
                break
        findings.append(f"{', '.join(top)} account{'s' if len(top) == 1 else ''} for {covered:.0f}% of recorded processing time.")
    variable = [a for a in activities if a["n"] >= MIN_CONTROL and (a.get("cv_pct") or 0) >= 50]
    for item in variable[:5]:
        findings.append(f"{item['activity']} varies widely (CV {item['cv_pct']:.0f}%, n = {item['n']}). "
                        "Check mixed products, machines or interruptions before changing its standard time.")
    # A control chart per operation, in time order, for those that take the most time.
    charts = []
    ordered = valid.sort_values("start_time", kind="stable") if "start_time" in valid else valid
    for item in activities:
        values = ordered.loc[ordered["activity"].astype(str) == item["activity"], "duration_minutes"].to_numpy(float)
        if len(values) < MIN_CONTROL or np.ptp(values) == 0:
            continue
        chart = control_chart(values)
        lag = np.corrcoef(values[:-1], values[1:])[0, 1] if np.ptp(values[:-1]) and np.ptp(values[1:]) else 0.0
        chart["reliable"] = not abs(lag) > 0.5
        charts.append({"activity": item["activity"], "n": len(values), "chart": chart})
        if len(charts) == 6:
            break
    return {"charts": charts, "activities": activities, "test": test, "findings": findings,
            "caveats": ["These describe the recorded data. A difference or a large share is not proof of a cause."]}
