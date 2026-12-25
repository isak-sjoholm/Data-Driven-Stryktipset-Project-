"""
fit_payout_curves.py
--------------------
Fits the payout correction curves on rounds from FROM_OMG onwards. For each level (13, 12, 11, 10 correct): the mean
of real / predicted payout for the real outcome of each round (ratio capped at 10, zero payouts below the 10 kr limit
included), as a function of the predicted payout, in percentile groups. Predicted payout = pot_j / (expected crowd
winners + 1) with the fixed median turnover (for 13: pot * (1 - exp(-lambda)) / lambda). Real payout =
utd * ant / (ant + 1), the share a row would have got as one more winner. Prints Python lines to paste into the code.

Usage:
    python fit_payout_curves.py
"""

import os

import numpy as np
import pandas as pd

from ANALYSIS.baseline_analysis import RAW_DIR
from AUTOMATION.compute_method_stats import SHARE, TURNOVER, exact_chances

DETALJER = "TipsXtra_Stryk_Euro_Statistik_Detaljer_1.csv"
SUMMERING = "TipsXtra_Stryk_Euro_Statistik_Summering (1).csv"
SV_COLS = ["svenska_folket1", "svenska_folketx", "svenska_folket2"]
LEVELS = [13, 12, 11, 10]
FROM_OMG = 202000
PCTS = [0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 95, 100]

det = pd.read_csv(os.path.join(RAW_DIR, DETALJER), sep=";", dtype=str)
det = det[det["produktnamn"] == "Stryktipset"].drop_duplicates(subset=["omg", "matchnummer"], keep="last")
det["omg"] = det["omg"].astype(int)
det["matchnummer"] = det["matchnummer"].astype(int)
for c in SV_COLS:
    det[c] = pd.to_numeric(det[c].str.replace(",", "."), errors="coerce")
det = det[det["utfall"].isin(["1", "X", "2"])]
n_matches = det.groupby("omg")["matchnummer"].nunique()
det = det[det["omg"].isin(n_matches[n_matches == 13].index)].sort_values(["omg", "matchnummer"])

omgs = det["omg"].to_numpy()[::13]
raw = det[SV_COLS].to_numpy(dtype=float).reshape(-1, 13, 3)
outcome = det["utfall"].map({"1": 0, "X": 1, "2": 2}).to_numpy().reshape(-1, 13)
ok = ~np.isnan(raw).any(axis=(1, 2)) & (raw.sum(axis=2) > 0).all(axis=1) & (omgs >= FROM_OMG)
omgs, raw, outcome = omgs[ok], raw[ok], outcome[ok]
share = np.maximum(raw / raw.sum(axis=2, keepdims=True), 1e-6)

summ = pd.read_csv(os.path.join(RAW_DIR, SUMMERING), sep=";", dtype=str)
summ = summ[summ["produktnamn"] == "Stryktipset"].drop_duplicates(subset="omg", keep="last")
summ["omg"] = summ["omg"].astype(int)
num_cols = ["turnover"] + [f"utd{n}" for n in LEVELS] + [f"ant{n}" for n in LEVELS]
for c in num_cols:
    summ[c] = pd.to_numeric(summ[c].str.replace(",", ".").str.replace(r"\s", "", regex=True), errors="coerce")
summ = summ.set_index("omg")
have = np.isin(omgs, summ.index)
omgs, share, outcome = omgs[have], share[have], outcome[have]
summ = summ.loc[omgs]
ok = (summ["turnover"] > 0).to_numpy() & summ[num_cols].notna().all(axis=1).to_numpy()
omgs, share, outcome, summ = omgs[ok], share[ok], outcome[ok], summ[ok]
n = len(omgs)
print(f"# {n} omgångar från {omgs.min()} till {omgs.max()}")

crowd = np.array([exact_chances(outcome[i][None, :], share[i])[0] for i in range(n)])
lam = TURNOVER * crowd[:, 0]
pred = np.zeros((n, 4))
pred[:, 0] = 0.65 * SHARE[0] * TURNOVER * (-np.expm1(-lam)) / lam
for j in (1, 2, 3):
    pred[:, j] = 0.65 * SHARE[j] / (crowd[:, j] + 1 / TURNOVER)
act = np.zeros((n, 4))
for k, level in enumerate(LEVELS):
    utd, ant = summ[f"utd{level}"].to_numpy(), summ[f"ant{level}"].to_numpy()
    act[:, k] = np.where(ant > 0, utd * ant / (ant + 1), 0.65 * SHARE[k] * summ["turnover"].to_numpy())
ratio = np.minimum(act / pred, 10)

for k, level in enumerate(LEVELS):
    group = np.digitize(pred[:, k], np.percentile(pred[:, k], PCTS[1:-1]))
    centers = [np.log(pred[group == g, k]).mean() for g in range(len(PCTS) - 1)]
    means = [ratio[group == g, k].mean() for g in range(len(PCTS) - 1)]
    print(f"CURVE_LOG_PAYOUT_{level} = {[round(float(c), 4) for c in centers]}")
    print(f"CURVE_RATIO_{level} = {[round(float(m), 4) for m in means]}")
    print(f"# {level} rätt: förutspådd utdelning per grupp: " + ", ".join(f"{np.exp(c):,.0f}" for c in centers))