"""
Computes every KPI of the final experiment matrix from the CSV logs and draws all the figures.

    python analysis/analyze_matrix.py results/matrix_20261116_210000

Input:  the folder written by run_experiments.py (three CSV logs per run, see gateway/gateway.py).
Output, in the same folder:
    summary_runs.csv        one row per run, every KPI
    summary_config.csv      one row per configuration: mean and 95 % confidence interval over the seeds
    results_table.md        the main table (also results_table.tex for the report)
    fig_latency.png         L1, L2, L3 and end to end, p50 and p95, per mode and scale
    fig_e2e_cdf.png        distribution of the end-to-end latency
    fig_chain_load.png      messages stored per second vs. messages protected on the chain per second
    fig_backlog.png         full-record mode: chain backlog over time (the saturation curve)
    fig_sweeps.png          block period and batch window, anchoring at 200 devices
    fig_gateway.png         gateway backlog and CPU

KPI definitions (the same as in the report):
    L1  = t_gw - t_pub            L2 = t_db - t_gw          L3 = t_confirmed - t_batch_close
    end to end: no-chain  t_db - t_pub      chain modes  t_confirmed - t_pub
The first 20 s of every run are ignored (warm-up). p99 is reported only with at least 1000 samples.
Messages whose root was not confirmed (full-record mode under overload) are not in the latency numbers;
they are counted in "anchored share" instead.
"""
import os
import re
import sys
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

WARMUP_SECONDS = 20
DEFAULT_BLOCK_PERIOD = 2
DEFAULT_BATCH_MS = 500

MODE_ORDER = ["nochain", "anchoring", "fullrecord"]
MODE_LABEL = {"nochain": "no-chain", "anchoring": "anchoring", "fullrecord": "full-record"}
MODE_COLOR = {"nochain": "#2a78d6", "anchoring": "#eb6834", "fullrecord": "#1baf7a"}
TEXT_COLOR = "#3d3d3a"
GRID_COLOR = "#e4e3dd"

# Student t value for a 95 % confidence interval, by (number of runs - 1)
T_95 = {1: 12.71, 2: 4.30, 3: 3.18, 4: 2.78, 5: 2.57, 6: 2.45, 7: 2.36, 8: 2.31, 9: 2.26}

RUN_FILE = re.compile(r"^(nochain|anchoring|fullrecord)_\d{8}_\d{6}_d(\d+)_s(\d+)(?:_bp(\d+))?(?:_bw(\d+))?\.csv(?:\.gz)?$")

plt.rcParams.update({"font.size": 12, "axes.titlesize": 13, "axes.labelsize": 12,
                     "legend.fontsize": 11, "xtick.labelsize": 11, "ytick.labelsize": 11})


# ---------- Reading and computing one run ----------

def percentiles(values, with_p99=True):
    values = pd.Series(values).dropna()
    if len(values) == 0:
        return {"mean": np.nan, "p50": np.nan, "p95": np.nan, "p99": np.nan}
    result = {"mean": values.mean(), "p50": np.percentile(values, 50), "p95": np.percentile(values, 95),
              "p99": np.nan}
    if with_p99 and len(values) >= 1000:           # the statement: p99 only with at least 1000 samples
        result["p99"] = np.percentile(values, 99)
    return result


def count_lost(data):
    """Missing messages: gaps in each sensor's own sequence numbers."""
    lost = 0
    for device, group in data.groupby("device_id"):
        seq = group["seq"]
        lost += (seq.max() - seq.min() + 1) - seq.nunique()
    return int(lost)


def read_log(folder, file_name, suffix="", columns=None):
    """Read one of the three logs of a run, plain (.csv) or compressed (.csv.gz).
    suffix: "" = message log, "_batches" = batch log, "_gateway" = per-second gateway log."""
    base = re.sub(r"\.csv(\.gz)?$", "", file_name)
    for ending in [".csv", ".csv.gz"]:
        path = f"{folder}/{base}{suffix}{ending}"
        if os.path.exists(path):
            return pd.read_csv(path, usecols=columns)
    raise FileNotFoundError(f"{folder}/{base}{suffix}.csv")


def analyze_run(folder, file_name, mode, devices, seed, block_period, batch_ms):
    data = read_log(folder, file_name)
    start = data["t_gw"].min()
    window_start = start + WARMUP_SECONDS
    data = data[data["t_gw"] >= window_start].copy()
    ok = data[data["status"] == "ok"].copy()
    duration = data["t_gw"].max() - data["t_gw"].min()

    row = {"mode": mode, "devices": devices, "seed": seed, "block_period": block_period, "batch_ms": batch_ms,
           "file": file_name, "duration_s": duration, "samples": len(ok),
           "throughput_msg_s": len(ok) / duration, "rejected": len(data) - len(ok), "lost": count_lost(data),
           "verify_us": ok["verify_us"].mean(), "load_kbps": data["msg_bytes"].sum() * 8 / 1000 / duration}

    ok["L1"] = (ok["t_gw"] - ok["t_pub"]) * 1000
    ok["L2"] = (ok["t_db"] - ok["t_gw"]) * 1000
    for name in ["L1", "L2"]:
        for key, value in percentiles(ok[name]).items():
            row[f"{name}_{key}"] = value

    if mode == "nochain":
        ok["E2E"] = (ok["t_db"] - ok["t_pub"]) * 1000
        for key, value in percentiles(ok["E2E"]).items():
            row[f"E2E_{key}"] = value
        for key in ["mean", "p50", "p95", "p99"]:
            row[f"L3_{key}"] = np.nan
        row.update({"tx_per_s": np.nan, "anchored_msg_s": np.nan, "anchored_share": np.nan,
                    "batches": 0, "tx_failed": 0, "tx_unconfirmed": 0, "batch_size_mean": np.nan,
                    "proof_bytes_max": np.nan})
    else:
        all_batches = read_log(folder, file_name, "_batches")
        end_of_sensors = data["t_gw"].max()
        batches = all_batches[all_batches["t_batch_close"] >= window_start]       # batches closed in the measured window
        confirmed = batches[batches["status"] == "confirmed"].copy()
        batch_times = confirmed[["batch_id", "t_batch_close", "t_confirmed"]]
        joined = ok.merge(batch_times, on="batch_id", how="left")
        joined["E2E"] = (joined["t_confirmed"] - joined["t_pub"]) * 1000
        for key, value in percentiles(joined["E2E"]).items():
            row[f"E2E_{key}"] = value
        confirmed["L3"] = (confirmed["t_confirmed"] - confirmed["t_batch_close"]) * 1000
        for key, value in percentiles(confirmed["L3"]).items():
            row[f"L3_{key}"] = value
        # What the chain did during the window: confirmations that HAPPENED in it (in an overloaded run these
        # are mostly older messages, because the queue is first in, first out)
        done = all_batches[all_batches["status"] == "confirmed"]
        in_window = done[(done["t_confirmed"] >= window_start) & (done["t_confirmed"] <= end_of_sensors)]
        row["tx_per_s"] = len(in_window) / duration
        row["anchored_msg_s"] = in_window["count"].sum() / duration
        # What happened to the messages stored in the window: how many got their root confirmed
        row["anchored_share"] = min(1.0, confirmed["count"].sum() / max(1, len(ok)))
        row["batches"] = len(batches)
        row["tx_failed"] = int(batches["status"].isin(["send_error", "failed", "timeout"]).sum())
        row["tx_unconfirmed"] = int((batches["status"] == "unconfirmed").sum())
        row["batch_size_mean"] = confirmed["count"].mean()
        row["proof_bytes_max"] = confirmed["proof_bytes"].max()

    stats = read_log(folder, file_name, "_gateway")
    stats = stats[(stats["t"] >= window_start) & (stats["t"] <= data["t_gw"].max())]
    row["backlog_mean"] = stats["backlog"].mean()
    row["backlog_max"] = stats["backlog"].max()
    row["cpu_percent"] = stats["cpu_percent"].mean()
    row["chain_pending_mean"] = stats["anchor_pending"].mean()
    row["chain_pending_max"] = stats["anchor_pending"].max()
    row["chain_pending_end"] = stats["anchor_pending"].iloc[-1]
    # how long a message stored at the end of the run would wait for the chain, at the rate the chain works
    if mode != "nochain" and row["tx_per_s"] > 0:
        row["queue_delay_end_s"] = row["chain_pending_end"] / row["tx_per_s"]
    else:
        row["queue_delay_end_s"] = np.nan
    return row, joined["E2E"].dropna().values if mode != "nochain" else ok["E2E"].values


def confidence_interval(values):
    values = pd.Series(values).dropna()
    n = len(values)
    if n < 2:
        return np.nan
    return T_95.get(n - 1, 2.0) * values.std(ddof=1) / np.sqrt(n)


# ---------- Whole matrix ----------

def load_all(folder):
    rows = []
    e2e_samples = {}
    for file_name in sorted(os.listdir(folder)):
        match = RUN_FILE.match(file_name)
        if match is None:
            continue
        mode = match.group(1)
        devices = int(match.group(2))
        seed = int(match.group(3))
        block_period = int(match.group(4)) if match.group(4) else DEFAULT_BLOCK_PERIOD
        batch_ms = int(match.group(5)) if match.group(5) else DEFAULT_BATCH_MS
        try:
            row, e2e = analyze_run(folder, file_name, mode, devices, seed, block_period, batch_ms)
        except Exception as error:
            print(f"skipped {file_name}: {error}")
            continue
        rows.append(row)
        key = (mode, devices, block_period, batch_ms)
        e2e_samples.setdefault(key, []).append(e2e)
    runs = pd.DataFrame(rows)
    return runs, e2e_samples


METRICS = ["throughput_msg_s", "load_kbps", "L1_p50", "L1_p95", "L1_p99", "L2_p50", "L2_p95", "L2_p99",
           "L3_mean", "L3_p50", "L3_p95", "L3_p99", "E2E_mean", "E2E_p50", "E2E_p95", "E2E_p99",
           "tx_per_s", "anchored_msg_s", "anchored_share", "backlog_mean", "backlog_max", "cpu_percent",
           "chain_pending_mean", "chain_pending_max", "chain_pending_end", "queue_delay_end_s", "verify_us", "samples",
           "rejected", "lost", "tx_failed", "tx_unconfirmed",
           "batch_size_mean", "proof_bytes_max"]


def summarize(runs):
    """One row per configuration: mean over the seeds and the 95 % confidence interval."""
    rows = []
    for key, group in runs.groupby(["mode", "devices", "block_period", "batch_ms"]):
        row = {"mode": key[0], "devices": key[1], "block_period": key[2], "batch_ms": key[3], "runs": len(group)}
        for metric in METRICS:
            row[metric] = group[metric].mean()
            row[metric + "_ci"] = confidence_interval(group[metric])
        rows.append(row)
    summary = pd.DataFrame(rows)
    summary["mode_order"] = summary["mode"].map({m: i for i, m in enumerate(MODE_ORDER)})
    summary = summary.sort_values(["devices", "block_period", "batch_ms", "mode_order"]).drop(columns="mode_order")
    return summary


def get(summary, mode, devices, block_period=DEFAULT_BLOCK_PERIOD, batch_ms=DEFAULT_BATCH_MS):
    found = summary[(summary["mode"] == mode) & (summary["devices"] == devices) &
                    (summary["block_period"] == block_period) & (summary["batch_ms"] == batch_ms)]
    if len(found) == 0:
        return None
    return found.iloc[0]


# ---------- Tables ----------

def pm(row, metric, digits=1):
    """'mean ± ci' (or only the mean if there is a single run)."""
    value = row[metric]
    ci = row[metric + "_ci"]
    if pd.isna(value):
        return "–"
    if pd.isna(ci):
        return f"{value:.{digits}f}"
    return f"{value:.{digits}f} ± {ci:.{digits}f}"


def write_tables(summary, folder):
    core = summary[(summary["block_period"] == DEFAULT_BLOCK_PERIOD) & (summary["batch_ms"] == DEFAULT_BATCH_MS)]
    lines = ["| Mode | Devices | Runs | Stored msg/s | L2 p50 [ms] | L3 p50 [ms] | End to end p50 [ms] | End to end p95 [ms] "
             "| Anchored share | tx/s on chain | Backlog mean / max | CPU [%] |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    tex = []
    for _, row in core.iterrows():
        share = "–" if pd.isna(row["anchored_share"]) else f"{100 * row['anchored_share']:.0f} %"
        backlog = f"{row['backlog_mean']:.1f} / {row['backlog_max']:.0f}"
        if row["mode"] == "fullrecord":
            backlog += f" (chain queue at end {row['chain_pending_end']:.0f})"
        cells = [MODE_LABEL[row["mode"]], str(row["devices"]), str(row["runs"]), pm(row, "throughput_msg_s", 0),
                 pm(row, "L2_p50", 1), pm(row, "L3_p50", 0), pm(row, "E2E_p50", 0), pm(row, "E2E_p95", 0),
                 share, pm(row, "tx_per_s", 1), backlog, pm(row, "cpu_percent", 0)]
        lines.append("| " + " | ".join(cells) + " |")
        tex.append(" & ".join(c.replace("±", "$\\pm$").replace("%", "\\%").replace("–", "--") for c in cells) + " \\\\")
    with open(f"{folder}/results_table.md", "w") as f:
        f.write("\n".join(lines) + "\n")
    with open(f"{folder}/results_table.tex", "w") as f:
        f.write("\n".join(tex) + "\n")

    sweeps = summary[(summary["mode"] == "anchoring") & (summary["devices"] == 200)]
    lines = ["| Block period [s] | Batch window [ms] | Runs | L3 p50 [ms] | End to end p50 [ms] | End to end p95 [ms] | tx/s | Messages per batch |",
             "|---|---|---|---|---|---|---|---|"]
    for _, row in sweeps.sort_values(["block_period", "batch_ms"]).iterrows():
        lines.append(f"| {row['block_period']} | {row['batch_ms']} | {row['runs']} | {pm(row, 'L3_p50', 0)} | "
                     f"{pm(row, 'E2E_p50', 0)} | {pm(row, 'E2E_p95', 0)} | {pm(row, 'tx_per_s', 2)} | "
                     f"{row['batch_size_mean']:.0f} |")
    with open(f"{folder}/sweeps_table.md", "w") as f:
        f.write("\n".join(lines) + "\n")


# ---------- Figures ----------

def style(ax):
    ax.grid(axis="y", color=GRID_COLOR, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ["top", "right"]:
        ax.spines[side].set_visible(False)


def figure_latency(summary, folder):
    figure, axes = plt.subplots(2, 2, figsize=(13, 9))
    segments = [("L1", "L1\ndevice →\ngateway"), ("L2", "L2\ngateway →\nInfluxDB"),
                ("L3", "L3\nbatch →\non chain"), ("E2E", "end to end\n(stored and\nanchored)")]
    for row_index, percentile in enumerate(["p50", "p95"]):
        for col_index, devices in enumerate([50, 200]):
            ax = axes[row_index][col_index]
            width = 0.26
            for mode_index, mode in enumerate(MODE_ORDER):
                row = get(summary, mode, devices)
                if row is None:
                    continue
                if mode != "nochain" and pd.isna(row["E2E_p50"]):
                    ax.text(3 + (mode_index - 1) * width, ax.get_ylim()[0] * 3, "no message\nconfirmed\nin time", rotation=90,
                            ha="center", va="bottom", color=MODE_COLOR[mode], fontsize=10)
                positions = []
                heights = []
                errors = []
                for segment_index, (segment, _) in enumerate(segments):
                    value = row[f"{segment}_{percentile}"]
                    if pd.isna(value):
                        continue
                    positions.append(segment_index + (mode_index - 1) * width)
                    heights.append(value)
                    ci = row[f"{segment}_{percentile}_ci"]
                    errors.append(0 if pd.isna(ci) else ci)
                ax.bar(positions, heights, width, yerr=errors, color=MODE_COLOR[mode], label=MODE_LABEL[mode],
                       error_kw={"ecolor": TEXT_COLOR, "capsize": 3, "linewidth": 1})
            ax.set_yscale("log")
            ax.set_xticks(range(4))
            ax.set_xticklabels([name for _, name in segments])
            ax.set_ylabel(f"latency {percentile} [ms, log scale]")
            ax.set_title(f"{devices} devices, {percentile}", loc="left")
            style(ax)
            if row_index == 0 and col_index == 0:
                ax.legend(loc="upper left")
    figure.tight_layout()
    figure.savefig(f"{folder}/fig_latency.png", dpi=150)
    plt.close(figure)


def figure_cdf(e2e_samples, folder):
    figure, axes = plt.subplots(1, 2, figsize=(13, 5))
    for col_index, devices in enumerate([50, 200]):
        ax = axes[col_index]
        for mode in MODE_ORDER:
            key = (mode, devices, DEFAULT_BLOCK_PERIOD, DEFAULT_BATCH_MS)
            if key not in e2e_samples:
                continue
            values = np.sort(np.concatenate(e2e_samples[key]))
            if len(values) == 0:
                continue
            fraction = np.arange(1, len(values) + 1) / len(values)
            step = max(1, len(values) // 2000)
            ax.plot(values[::step], fraction[::step], color=MODE_COLOR[mode], linewidth=2.2, label=MODE_LABEL[mode])
        ax.set_xscale("log")
        ax.set_xlabel("end-to-end latency [ms, log scale]")
        ax.set_ylabel("fraction of messages")
        ax.set_title(f"{devices} devices (all seeds together)", loc="left")
        style(ax)
        ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.2), ncol=3)   # below the plot: it never covers a curve
    figure.tight_layout()
    figure.savefig(f"{folder}/fig_e2e_cdf.png", dpi=150)
    plt.close(figure)


def figure_chain_load(summary, folder):
    figure, axes = plt.subplots(1, 2, figsize=(13, 5))
    ax = axes[0]
    positions = np.arange(2)
    width = 0.2
    for index, (mode, devices) in enumerate([("anchoring", 50), ("fullrecord", 50), ("anchoring", 200),
                                             ("fullrecord", 200)]):
        row = get(summary, mode, devices)
        if row is None:
            continue
        x = index
        ax.bar(x - 0.2, row["throughput_msg_s"], 0.38, color="#9aa0a6",
               label="stored in InfluxDB" if index == 0 else None)
        ax.bar(x + 0.2, row["anchored_msg_s"], 0.38, color=MODE_COLOR[mode],
               label="protected on the chain" if index == 0 else None)
    ax.set_xticks(range(4))
    ax.set_xticklabels(["anchoring\n50 dev.", "full-record\n50 dev.", "anchoring\n200 dev.", "full-record\n200 dev."])
    ax.set_ylabel("messages per second")
    ax.set_title("Stored vs. protected on the chain", loc="left")
    style(ax)
    ax.legend(loc="upper left")

    ax = axes[1]
    labels = []
    for index, (mode, devices) in enumerate([("anchoring", 50), ("fullrecord", 50), ("anchoring", 200),
                                             ("fullrecord", 200)]):
        row = get(summary, mode, devices)
        if row is None:
            continue
        ax.bar(index, row["tx_per_s"], 0.6, color=MODE_COLOR[mode])
        ax.text(index, row["tx_per_s"], f"{row['tx_per_s']:.0f}", ha="center", va="bottom")
    ax.set_xticks(range(4))
    ax.set_xticklabels(["anchoring\n50 dev.", "full-record\n50 dev.", "anchoring\n200 dev.", "full-record\n200 dev."])
    ax.set_ylabel("confirmed transactions per second")
    ax.set_title("Transactions on the chain", loc="left")
    style(ax)
    figure.tight_layout()
    figure.savefig(f"{folder}/fig_chain_load.png", dpi=150)
    plt.close(figure)


def figure_backlog(runs, folder):
    figure, axes = plt.subplots(1, 2, figsize=(13, 5))
    for col_index, devices in enumerate([50, 200]):
        ax = axes[col_index]
        for mode in ["anchoring", "fullrecord"]:
            files = runs[(runs["mode"] == mode) & (runs["devices"] == devices) &
                         (runs["block_period"] == DEFAULT_BLOCK_PERIOD) & (runs["batch_ms"] == DEFAULT_BATCH_MS)]["file"]
            curves = []
            for file_name in files:
                stats = read_log(folder, file_name, "_gateway")
                arrivals = read_log(folder, file_name, "", ["t_gw"])["t_gw"]
                data_start = arrivals.min()
                # only while the sensors ran: after that the gateway gives up what is left (a fake drop)
                stats = stats[(stats["t"] >= data_start - 5) & (stats["t"] <= arrivals.max() + 3)]
                seconds = (stats["t"] - data_start).round().astype(int)
                curve = pd.Series(stats["anchor_pending"].values, index=seconds.values)
                curve = curve[~curve.index.duplicated()]
                curves.append(curve)
                ax.plot(curve.index, curve.values, color=MODE_COLOR[mode], alpha=0.25, linewidth=1)
            if len(curves) > 0:
                mean_curve = pd.concat(curves, axis=1).mean(axis=1)
                ax.plot(mean_curve.index, mean_curve.values, color=MODE_COLOR[mode], linewidth=2.8,
                        label=f"{MODE_LABEL[mode]} (mean of {len(curves)} runs)")
                if mode == "anchoring":
                    # the anchoring line is a few transactions, so on this scale it lies on the zero line: say it in words
                    ax.text(0.33, 0.07, f"anchoring: only about {mean_curve.mean():.0f} transactions wait\n"
                            "(one root per batch), so its line lies on zero", transform=ax.transAxes,
                            color=MODE_COLOR[mode], fontsize=10, va="bottom", ha="left")
        ax.set_xlabel("time since the first message [s]")
        ax.set_ylabel("transactions waiting for the chain\n(full-record: 1 message = 1 transaction)")
        ax.set_title(f"Chain backlog, {devices} devices", loc="left")
        ax.axvline(WARMUP_SECONDS, color=TEXT_COLOR, linestyle=":", linewidth=1)
        style(ax)
        ax.legend(loc="upper left")
    figure.tight_layout()
    figure.savefig(f"{folder}/fig_backlog.png", dpi=150)
    plt.close(figure)


def figure_sweeps(summary, folder):
    figure, axes = plt.subplots(1, 3, figsize=(16, 5))
    sweep = summary[(summary["mode"] == "anchoring") & (summary["devices"] == 200)]

    def lines(ax, rows, xcolumn, xlabel):
        rows = rows.sort_values(xcolumn)
        for metric, label, color in [("L3_p50", "L3 p50", "#eb6834"), ("E2E_p50", "end to end p50", "#7a3b8f")]:
            ax.errorbar(rows[xcolumn], rows[metric], yerr=rows[metric + "_ci"].fillna(0), marker="o", linewidth=2.2,
                        capsize=4, color=color, label=label)
        ax.set_xlabel(xlabel)
        ax.set_ylabel("latency [ms]")
        ax.set_xticks(list(rows[xcolumn]))
        style(ax)
        ax.legend(loc="upper left")

    by_period = sweep[sweep["batch_ms"] == DEFAULT_BATCH_MS]
    lines(axes[0], by_period, "block_period", "block period [s]")
    axes[0].set_title("Block period (batch window 500 ms)", loc="left")
    by_window = sweep[sweep["block_period"] == DEFAULT_BLOCK_PERIOD]
    lines(axes[1], by_window, "batch_ms", "batch window [ms]")
    axes[1].set_title("Batch window (block period 2 s)", loc="left")

    ax = axes[2]
    rows = by_window.sort_values("batch_ms")
    ax.errorbar(rows["batch_ms"], rows["tx_per_s"], yerr=rows["tx_per_s_ci"].fillna(0), marker="s", linewidth=2.2,
                capsize=4, color="#1baf7a")
    ax.set_xlabel("batch window [ms]")
    ax.set_ylabel("transactions per second")
    ax.set_xticks(list(rows["batch_ms"]))
    ax.set_title("Transactions on the chain", loc="left")
    style(ax)
    figure.tight_layout()
    figure.savefig(f"{folder}/fig_sweeps.png", dpi=150)
    plt.close(figure)


def figure_gateway(summary, folder):
    figure, axes = plt.subplots(1, 2, figsize=(13, 5))
    for ax, metric, label in [(axes[0], "backlog_max", "gateway backlog, maximum [messages]"),
                              (axes[1], "cpu_percent", "gateway CPU [% of one core]")]:
        for mode_index, mode in enumerate(MODE_ORDER):
            for device_index, devices in enumerate([50, 200]):
                row = get(summary, mode, devices)
                if row is None:
                    continue
                x = device_index + (mode_index - 1) * 0.26
                ci = row[metric + "_ci"]
                ax.bar(x, row[metric], 0.24, color=MODE_COLOR[mode], yerr=0 if pd.isna(ci) else ci,
                       label=MODE_LABEL[mode] if device_index == 0 else None,
                       error_kw={"ecolor": TEXT_COLOR, "capsize": 3})
        ax.set_xticks([0, 1])
        ax.set_xticklabels(["50 devices", "200 devices"])
        ax.set_ylabel(label)
        style(ax)
    axes[0].legend(loc="upper left")
    figure.tight_layout()
    figure.savefig(f"{folder}/fig_gateway.png", dpi=150)
    plt.close(figure)


def main():
    if len(sys.argv) < 2:
        print("Usage: python analysis/analyze_matrix.py results/matrix_<date>_<time>")
        sys.exit(1)
    folder = sys.argv[1].rstrip("/")
    runs, e2e_samples = load_all(folder)
    if len(runs) == 0:
        print("No run files found in", folder)
        sys.exit(1)
    runs.to_csv(f"{folder}/summary_runs.csv", index=False)
    summary = summarize(runs)
    summary.to_csv(f"{folder}/summary_config.csv", index=False)
    write_tables(summary, folder)
    figure_latency(summary, folder)
    figure_cdf(e2e_samples, folder)
    figure_chain_load(summary, folder)
    figure_backlog(runs, folder)
    figure_sweeps(summary, folder)
    figure_gateway(summary, folder)
    print(f"{len(runs)} runs analysed. Tables and figures are in {folder}/")
    print(open(f"{folder}/results_table.md").read())


main()
