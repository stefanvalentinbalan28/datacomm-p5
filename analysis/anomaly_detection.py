"""
Extension A (project statement): anomaly detection on gateway / chain statistics, with seeded anomalies,
evaluated on runs that were not used for training.

    python analysis/anomaly_detection.py results/final_matrix [output folder]

What is done, in four steps:
  1. Base data: the 10 anchoring runs (50 and 200 devices, seeds 1-5) of the final matrix. They are clean:
     no duplicate message, no timestamp going backwards, no failed batch.
  2. Seeded anomalies are put into a COPY of each run (the original logs stay untouched), with a random
     generator that is seeded, so the same anomalies appear every time the script runs:
         duplicate     the same record (same device_id and seq, so the same hash) arrives again
         backwards     a message carries a device timestamp that is older than the previous one of that device
         failstreak    several batches in a row that are not confirmed on the chain
     Every run gets 9 episodes (3 kinds x 3 strengths), in separate time slots: 5 seconds for duplicates and
     backwards timestamps, as long as the failed batches last for a failed streak.
     Besides, every run gets harmless single events (one isolated duplicate, one isolated backwards
     timestamp, one isolated failed batch). They are NOT anomalies: a good detector must stay quiet.
  3. One statistic per kind and per second is computed from the log (what the gateway could compute live):
         duplicate    number of duplicate messages in the last 3 seconds
         backwards    number of backwards timestamps in the last 3 seconds
         failstreak   the longest run of consecutive failed batches seen in the last 3 seconds
     The detector raises an alarm when a statistic reaches a threshold. The threshold is learned
     on the TRAINING runs (seeds 1-3): the value with the best F1 score.
  4. The detector is evaluated on the TEST runs (seeds 4 and 5), which have their own seeded anomalies and
     were not used to learn anything: precision, recall, F1 per kind, episodes found per strength,
     time until the first alarm, and false alarms.

Limit (also written in the report): the anomalies are inserted into recorded logs, they are not produced live
by the sensors. The statistics are the same ones the gateway writes, so the detector could run live.
"""
import os
import sys
import json
import numpy as np
import pandas as pd

TRAIN_SEEDS = [1, 2, 3]
TEST_SEEDS = [4, 5]
KINDS = ["duplicate", "backwards", "failstreak"]
STRENGTHS = {"duplicate": [1, 3, 10], "backwards": [1, 3, 10], "failstreak": [2, 3, 5]}   # per second / batches in a row
EPISODE_SECONDS = 5
SLOT_SECONDS = 10
FIRST_SLOT_START = 15            # seconds after the first message
ROLLING = 3                      # seconds that the statistics look back
TAIL = ROLLING - 1               # an alarm shortly after an episode still belongs to it


def load_run(folder, name):
    messages = pd.read_csv(f"{folder}/{name}.csv.gz")
    messages = messages[messages["status"] == "ok"].copy()
    batches = pd.read_csv(f"{folder}/{name}_batches.csv.gz")
    return messages.sort_values("t_gw").reset_index(drop=True), batches.sort_values("t_batch_close").reset_index(drop=True)


def seed_anomalies(messages, batches, run_seed, rng):
    """Returns the changed copies and the list of episodes (kind, strength, first second, last second)."""
    start = messages["t_gw"].min()
    messages = messages.copy()
    batches = batches.copy()
    batches["failed"] = (batches["status"] != "confirmed").astype(int)
    messages["second"] = ((messages["t_gw"] - start) // 1).astype(int)
    batches["second"] = ((batches["t_batch_close"] - start) // 1).astype(int)
    new_rows = []

    def add_duplicates(second, how_many):
        rows = messages[messages["second"] == second]
        if len(rows) == 0:
            return
        for index in rng.choice(rows.index.values, size=min(how_many, len(rows)), replace=False):
            copy = messages.loc[index].copy()
            copy["t_gw"] = messages.loc[index, "t_gw"] + rng.uniform(0.02, 0.5)   # always after the original
            new_rows.append(copy)

    def add_backwards(second, how_many):
        rows = messages[(messages["second"] == second) & (messages["type"] != "alert")]
        if len(rows) == 0:
            return
        for index in rng.choice(rows.index.values, size=min(how_many, len(rows)), replace=False):
            messages.loc[index, "t_pub"] -= rng.uniform(3, 6)

    def add_failures(second, streak):
        rows = batches[batches["second"] >= second]
        batches.loc[rows.index[:streak], "failed"] = 1

    slots = list(range(9))
    rng.shuffle(slots)
    plan = [(kind, strength) for kind in KINDS for strength in STRENGTHS[kind]]
    episodes = []
    for slot, (kind, strength) in zip(slots, plan):
        first = FIRST_SLOT_START + slot * SLOT_SECONDS + int(rng.integers(0, SLOT_SECONDS - EPISODE_SECONDS))
        last = first + EPISODE_SECONDS - 1
        if kind == "failstreak":
            last = first + (strength + 1) // 2        # batches close every 0.5 s: the failures cover only this long
        episodes.append({"kind": kind, "strength": strength, "first": first, "last": last})
        if kind == "failstreak":
            add_failures(first, strength)
        else:
            for second in range(first, last + 1):
                (add_duplicates if kind == "duplicate" else add_backwards)(second, strength)
    # harmless single events, in the free seconds at the start of each slot
    for slot in range(9):
        second = FIRST_SLOT_START + slot * SLOT_SECONDS
        busy = any(e["first"] - 1 <= second <= e["last"] + TAIL + 1 for e in episodes)
        if busy:
            continue
        kind = KINDS[slot % 3]
        {"duplicate": add_duplicates, "backwards": add_backwards}.get(kind, lambda s, n: add_failures(s, 1))(second, 1)

    if new_rows:
        messages = pd.concat([messages, pd.DataFrame(new_rows)], ignore_index=True)
    messages = messages.sort_values("t_gw").reset_index(drop=True)
    return messages, batches, episodes, start


def statistics_per_second(messages, batches, start, seconds):
    """The three statistics, one value per second."""
    messages = messages.copy()
    messages["second"] = ((messages["t_gw"] - start) // 1).astype(int)
    messages["duplicate"] = messages.duplicated(["device_id", "seq"]).astype(int)
    # a duplicate is also "older" than the messages that came after the original; it is counted as a duplicate only
    first_copies = messages[messages["duplicate"] == 0]
    previous = first_copies.groupby("device_id")["t_pub"].shift()
    messages["backwards"] = 0
    messages.loc[first_copies.index, "backwards"] = (first_copies["t_pub"] < previous).astype(int)
    per_second = messages.groupby("second")[["duplicate", "backwards"]].sum().reindex(range(seconds), fill_value=0)

    batches = batches.copy()
    batches["second"] = ((batches["t_batch_close"] - start) // 1).astype(int)
    streak, longest = 0, []
    for failed in batches["failed"]:
        streak = streak + 1 if failed else 0
        longest.append(streak)
    batches["streak"] = longest
    streak_per_second = batches.groupby("second")["streak"].max().reindex(range(seconds), fill_value=0)

    stats = pd.DataFrame({
        "duplicate": per_second["duplicate"].rolling(ROLLING, min_periods=1).sum(),
        "backwards": per_second["backwards"].rolling(ROLLING, min_periods=1).sum(),
        "failstreak": streak_per_second.rolling(ROLLING, min_periods=1).max()})
    return stats


def labels_for(kind, episodes, seconds):
    """A second belongs to an anomaly while an episode of this kind runs (plus the tail of the rolling window)."""
    label = np.zeros(seconds, dtype=bool)
    for e in episodes:
        if e["kind"] == kind:
            label[e["first"]: e["last"] + TAIL + 1] = True
    return label


def build_dataset(folder, seeds):
    runs = []
    for seed in seeds:
        for devices in (50, 200):
            name = [f[:-len(".csv.gz")] for f in os.listdir(folder)
                    if f.startswith("anchoring_") and f.endswith(f"_d{devices}_s{seed}.csv.gz")][0]
            messages, batches = load_run(folder, name)
            rng = np.random.default_rng(100 * seed + devices)
            messages, batches, episodes, start = seed_anomalies(messages, batches, seed, rng)
            seconds = int((messages["t_gw"].max() - start) // 1) + 1
            stats = statistics_per_second(messages, batches, start, seconds)
            runs.append({"name": f"d{devices}_s{seed}", "stats": stats, "episodes": episodes, "seconds": seconds})
    return runs


def f1_score(true, flagged):
    tp = int((true & flagged).sum())
    fp = int((~true & flagged).sum())
    fn = int((true & ~flagged).sum())
    precision = tp / (tp + fp) if tp + fp else 1.0
    recall = tp / (tp + fn) if tp + fn else 1.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return precision, recall, f1, tp, fp, fn


def learn_threshold(train_runs, kind):
    """The smallest value of the statistic that gives the best F1 over all training seconds."""
    values = np.concatenate([r["stats"][kind].values for r in train_runs])
    true = np.concatenate([labels_for(kind, r["episodes"], r["seconds"]) for r in train_runs])
    best_threshold, best_f1 = 1, -1.0
    for threshold in range(1, int(values.max()) + 1):
        f1 = f1_score(true, values >= threshold)[2]
        if f1 > best_f1 + 1e-9:
            best_threshold, best_f1 = threshold, f1
    return best_threshold, best_f1


def main():
    folder = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) > 2 else "results/extension_a"
    os.makedirs(out, exist_ok=True)
    train = build_dataset(folder, TRAIN_SEEDS)
    test = build_dataset(folder, TEST_SEEDS)

    thresholds = {}
    report = {"train_runs": [r["name"] for r in train], "test_runs": [r["name"] for r in test], "kinds": {}}
    lines = [f"Training runs (threshold learned here): {', '.join(report['train_runs'])}",
             f"Test runs (never used for learning): {', '.join(report['test_runs'])}", "",
             "| Kind | Learned threshold | Precision | Recall | F1 | False alarm seconds | Mean delay to first alarm [s] |",
             "|---|---|---|---|---|---|---|"]
    strength_lines = ["", "Episodes found on the test runs, by strength (an episode is found if there is an alarm "
                      "during it or in the 2 seconds after):", "",
                      "| Kind | Strength | Episodes | Found |", "|---|---|---|---|"]
    for kind in KINDS:
        threshold, train_f1 = learn_threshold(train, kind)
        thresholds[kind] = threshold
        true_all, flag_all, delays = [], [], []
        found = {s: [0, 0] for s in STRENGTHS[kind]}
        for run in test:
            flagged = (run["stats"][kind].values >= threshold)
            true = labels_for(kind, run["episodes"], run["seconds"])
            true_all.append(true)
            flag_all.append(flagged)
            for e in run["episodes"]:
                if e["kind"] != kind:
                    continue
                window = flagged[e["first"]: e["last"] + TAIL + 1]
                found[e["strength"]][1] += 1
                if window.any():
                    found[e["strength"]][0] += 1
                    delays.append(float(np.argmax(window)))
        precision, recall, f1, tp, fp, fn = f1_score(np.concatenate(true_all), np.concatenate(flag_all))
        mean_delay = float(np.mean(delays)) if delays else float("nan")
        report["kinds"][kind] = {"threshold": threshold, "train_f1": train_f1, "precision": precision, "recall": recall,
                                 "f1": f1, "false_alarm_seconds": fp, "mean_delay_s": mean_delay,
                                 "found_by_strength": {str(s): found[s] for s in found}}
        lines.append(f"| {kind} | {threshold} | {precision:.2f} | {recall:.2f} | {f1:.2f} | {fp} | {mean_delay:.1f} |")
        for strength, (hit, total) in found.items():
            strength_lines.append(f"| {kind} | {strength} | {total} | {hit} |")
    text = "\n".join(lines + strength_lines) + "\n"
    with open(f"{out}/anomaly_report.md", "w") as f:
        f.write(text)
    # the rows of the table of the report (the closing rule is part of the file: LaTeX loses the row end otherwise)
    rows = []
    for kind in KINDS:
        k = report["kinds"][kind]
        found = sum(v[0] for v in k["found_by_strength"].values())
        total = sum(v[1] for v in k["found_by_strength"].values())
        rows.append(f"{kind} & {k['threshold']} & {k['precision']:.2f} & {k['recall']:.2f} & {k['f1']:.2f} & "
                    f"{found} of {total} & {k['false_alarm_seconds']} & {k['mean_delay_s']:.1f} \\\\")
    with open(f"{out}/anomaly_rows.tex", "w") as f:
        f.write("\n".join(rows) + "\n\\bottomrule\n")
    with open(f"{out}/anomaly_report.json", "w") as f:
        json.dump(report, f, indent=1)
    print(text)


main()
