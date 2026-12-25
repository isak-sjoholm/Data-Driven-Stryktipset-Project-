"""
compute_method_stats.py
-----------------------
Reads each method's delivered rows from "Historical Method Rows", the kupongs from
"Historical Kuponger" and the actual outcomes plus payouts from "Historical Results",
scores every method for every finished round, and writes two tabs:

  Method Stats   one row per method: best week, average correct, expected average correct, ROI with its standard
                 error, and for 13 / 12+ / 11+ / 10+ correct how often it happened (fraction of weeks), the
                 theoretical chance (average over weeks) and the average payout per member in the weeks it
                 happened (N/A if never), the share of weeks as best method, then the theoretical payout per
                 winning row for 13 / 12 / 11 / 10 correct and the average expected ROI
  Method Rounds  one row per method and round (rows per correct count, payout, ROI, theoretical chances,
                 expected number of rows and expected payout per correct count, expected best correct,
                 expected ROI)

A method's rows cost 1 kr each. The payout is the number of rows with 13/12/11/10
correct times the round's payout per row (utd_13 ... utd_10). ROI per member is
(payout - rows) / members, since the stake is split between the members that week.
A round is only scored once all 13 outcomes and all four payouts are filled in, and
rounds with more than MAX_MEMBERS members are skipped.

Standard error of the ROI = standard deviation of the weekly ROI per member divided by the square root of the
number of weeks.

Theoretical chance of at least N correct = probability that at least one of the method's rows has N or more
correct, computed exactly: all outcomes within 13 - N matches of any delivered row are collected once
(no double counting) and their probabilities are summed. Probabilities are the odds-implied ones from the
kupong (1/odds, normalised) with independent matches, without the experts.

Expected best correct (compared with "Bästa rätt", the number of correct on the method's best row) =
13 - sum over all 3^13 outcomes of P(outcome) * (number of matches where the outcome differs from the nearest
delivered row). The nearest-row distance is computed for all outcomes at once, one match at a time.

Expected number of rows with exactly k correct = sum over the delivered rows of the odds-implied chance of
exactly k correct.
Expected payout of a row r = P(outcome = r) * payout13(r)
  + sum over j = 1, 2, 3 (12, 11, 10 correct) of the sum over all outcomes x that differ from r in exactly j
    matches of P(x) * payout_j(x).
Payout13(r) and the corrected payout for 12 / 11 / 10 correct come from AUTOMATION/payout_model.py (curves fitted on
rounds from 2020 onwards; they include the pot limit, the 10 kr minimum payout and zero payouts as averages).
Payout_j(x) = corrected(13 - j, 0.65 * share_j / (P_folk(exactly j wrong vs x) + 1 / turnover)), the model payout
if x is the outcome, where share_k is 40 / 15 / 12 / 25 % of the turnover for 13 / 12 / 11 / 10 correct. The sums
over outcomes at distance j are computed for all 3^13 rows at once, one match at a time. The turnover is fixed at
the median over all rounds (TURNOVER), since it cancels out for the rows our methods deliver.
Expected ROI per member = (expected payout - rows) / members. Theoretical payout per winning row in
Method Stats = total expected payout / total expected number of rows, over all weeks.

Average payout at N+ = the week's total payout per member, averaged over the weeks where the method
reached at least N correct.

Best method of the week: highest ROI per member, then most correct, then the lowest
product of Svenska Folket % over the 13 picks of its best row.

Usage:
    python -m AUTOMATION.compute_method_stats
    python -m AUTOMATION.compute_method_stats --dry-run
"""

import sys
from itertools import combinations, product

import gspread
import numpy as np
import pandas as pd
from google.oauth2.service_account import Credentials

from ANALYSIS.baseline_analysis import parse_kupong
from AUTOMATION.compute_expert_stats import SERVICE_ACCOUNT_FILE, SHEET_ID, GAMES, PAYOUTS, read_tab, write_tab
from AUTOMATION.payout_model import corrected, payout13

METHODS = ["agreement", "payout", "value"]
MAX_MEMBERS = 5
ROI = "Snitt ROI (kr) per vecka och medlem"
ROI_SE = "Std.fel ROI (kr) per vecka och medlem"
RATT = "Snitt antal rätt"
EXP_ROI = "Snitt förväntad ROI (kr) per vecka och medlem"
EXP_RATT = "Snitt förväntat antal rätt"
LEVELS = [13, 12, 11, 10]
SHARE = np.array([0.40, 0.15, 0.12, 0.25])
POW3 = (3 ** np.arange(13)).astype(np.int32)
SHAPE = (3,) * 13
TURNOVER = 22170156.0

# All 3^13 rows in code order: row number = sum of sign index (0 = '1', 1 = 'X', 2 = '2') * 3^match
ALL_IDX = ((np.arange(3 ** 13)[:, None] // POW3) % 3).astype(np.uint8)

# All ways to change 0-3 signs of a row: shift 1 or 2 (mod 3) on up to 3 of the 13 matches
PATTERNS, PATTERN_WEIGHT = [np.zeros(13, dtype=np.uint8)], [0]
for d in (1, 2, 3):
    for positions in combinations(range(13), d):
        for shifts in product((1, 2), repeat=d):
            pattern = np.zeros(13, dtype=np.uint8)
            pattern[list(positions)] = shifts
            PATTERNS.append(pattern)
            PATTERN_WEIGHT.append(d)
PATTERNS, PATTERN_WEIGHT = np.array(PATTERNS), np.array(PATTERN_WEIGHT)


def chance_at_least(picks, imp):
    """Chance that at least one row in picks (n x 13 sign indices) gets N+ correct, for N = 13..10."""
    if len(picks) == 0:
        return {n: 0.0 for n in LEVELS}
    codes = (((picks[:, None, :] + PATTERNS[None, :, :]) % 3).astype(np.int32) * POW3).sum(axis=2)
    chances = {}
    for n in LEVELS:
        unique = np.unique(codes[:, PATTERN_WEIGHT <= 13 - n])
        digits = (unique[:, None] // POW3) % 3
        chances[n] = float(np.prod(imp[np.arange(13), digits], axis=1).sum())
    return chances


def exact_chances(picks, probs):
    """Per row (n x 4): chance of exactly 13, 12, 11 and 10 correct if the matches follow probs (13 x 3)."""
    dist = np.zeros((len(picks), 4))
    dist[:, 0] = 1.0
    for m in range(13):
        p = probs[m][picks[:, m]]
        for j in (3, 2, 1):
            dist[:, j] = dist[:, j] * p + dist[:, j - 1] * (1 - p)
        dist[:, 0] *= p
    return dist


def compute_method_stats(method_rows, results, kuponger):
    """Returns (summary per method, details per method and round)."""
    method_rows = method_rows.copy()
    method_rows["Omgång"] = pd.to_datetime(method_rows["Omgång"], errors="coerce").dt.strftime("%Y-%m-%d")

    kuponger = kuponger.copy()
    kuponger["Omgång"] = pd.to_datetime(kuponger["Omgång"], errors="coerce").dt.strftime("%Y-%m-%d")
    kupong_by_round = dict(zip(kuponger["Omgång"], kuponger["kupong_raw_stryktipset"]))

    results = results.copy()
    results["Omgång"] = pd.to_datetime(results["Omgång"], errors="coerce").dt.strftime("%Y-%m-%d")
    results[GAMES] = results[GAMES].apply(lambda col: col.str.strip().str.upper())
    for col in PAYOUTS.values():
        results[col] = pd.to_numeric(results[col].str.replace(r"\s", "", regex=True), errors="coerce")
    results = results[results[GAMES].isin(["1", "X", "2"]).all(axis=1)
                      & results[list(PAYOUTS.values())].notna().all(axis=1)]

    df = method_rows.merge(results, on="Omgång")
    df = df[df["members"].astype(int) <= MAX_MEMBERS]
    rows = []
    max_utd13 = 0.0
    for _, r in df.iterrows():
        facit = np.array([r[g] for g in GAMES])
        members = int(r["members"])
        kupong = parse_kupong(kupong_by_round[r["Omgång"]])
        sv = kupong[["sv1", "svx", "sv2"]].to_numpy(dtype=float)
        sv_share = np.maximum(sv / sv.sum(axis=1, keepdims=True), 1e-6)
        imp = kupong[["imp1", "impx", "imp2"]].to_numpy(dtype=float)

        # Expected payout per level for every one of the 3^13 rows (see the docstring)
        all_odds = exact_chances(ALL_IDX, imp)
        all_folk = exact_chances(ALL_IDX, sv_share)
        pay13 = payout13(all_folk[:, 0])
        exp_level = np.zeros((len(ALL_IDX), 4))
        exp_level[:, 0] = all_odds[:, 0] * pay13
        for j in (1, 2, 3):
            pay_j = corrected(13 - j, 0.65 * SHARE[j] / (all_folk[:, j] + 1 / TURNOVER))
            f = all_odds[:, 0] * pay_j
            s = [f.reshape(SHAPE)] + [np.zeros(SHAPE) for _ in range(j)]
            for axis in range(13):
                other = [x.sum(axis=axis, keepdims=True) - x for x in s]
                for d in range(j, 0, -1):
                    s[d] = s[d] + other[d - 1]
            exp_level[:, j] = s[j].reshape(-1)

        for method in METHODS:
            tokens = str(r[method]).split()
            picks = np.array([list(t) for t in tokens]) if tokens else np.empty((0, 13), dtype=str)
            hits = (picks == facit).sum(axis=1)
            counts = {k: int((hits == k).sum()) for k in PAYOUTS}
            payout = sum(counts[k] * r[col] for k, col in PAYOUTS.items())
            best = int(hits.max()) if len(hits) else 0
            idx = np.where(picks == "1", 0, np.where(picks == "X", 1, 2))
            if len(hits):
                sv_product = np.prod(sv[np.arange(13), idx], axis=1)[hits == best].min()
            else:
                sv_product = np.inf
            chances = chance_at_least(idx.astype(np.uint8), imp)

            # Expected number of rows and expected payout for exactly 13, 12, 11 and 10 correct
            row_codes = (idx.astype(np.int64) * POW3).sum(axis=1)
            if len(idx):
                max_utd13 = max(max_utd13, float(pay13[row_codes].max()))
            expected_n = all_odds[row_codes].sum(axis=0)
            expected_payout = exp_level[row_codes].sum(axis=0)

            # Expected correct on the best row: 13 - expected distance from the outcome to the nearest delivered row
            nearest = np.full(SHAPE, 13, dtype=np.int8)
            nearest.reshape(-1)[row_codes] = 0
            for axis in range(13):
                nearest = np.minimum(nearest, nearest.min(axis=axis, keepdims=True) + 1)
            expected_best = 13 - float((all_odds[:, 0] * nearest.reshape(-1)).sum()) if len(idx) else 0.0

            row = {"Omgång": r["Omgång"], "Metod": method, "Medlemmar": members, "Rader": len(tokens),
                   "Bästa rätt": best, "Förväntat bästa rätt": expected_best,
                   "13 rätt": counts[13], "12 rätt": counts[12], "11 rätt": counts[11], "10 rätt": counts[10],
                   "Utdelning": payout, "ROI per medlem": (payout - len(tokens)) / members,
                   "Teoretiskt minst 13 rätt": chances[13], "Teoretiskt minst 12 rätt": chances[12],
                   "Teoretiskt minst 11 rätt": chances[11], "Teoretiskt minst 10 rätt": chances[10],
                   "Streckprodukt": sv_product}
            for i, n in enumerate(LEVELS):
                row[f"Förväntat antal {n} rätt"] = expected_n[i]
                row[f"Förväntad utdelning {n} rätt (kr)"] = expected_payout[i]
            row["Förväntad ROI per medlem"] = (expected_payout.sum() - len(tokens)) / members
            rows.append(row)
    print(f"[INFO] Högsta kalibrerade 13-utdelning på en enskild rad: {max_utd13:,.0f} kr")

    details = pd.DataFrame(rows).sort_values(["Omgång", "Metod"])
    # Best method per week: highest ROI, then most correct, then lowest product of Svenska Folket %
    order = details.sort_values(["Omgång", "ROI per medlem", "Bästa rätt", "Streckprodukt"],
                                ascending=[True, False, False, True])
    details["Bäst den veckan"] = (order.groupby("Omgång").cumcount() == 0).reindex(details.index).astype(int)
    details = details.drop(columns="Streckprodukt")
    details["Utdelning per medlem"] = details["Utdelning"] / details["Medlemmar"]

    summary_rows = []
    for method, g in details.groupby("Metod"):
        row = {"Metod": method, "Bästa vecka": g["Utdelning per medlem"].max(), RATT: g["Bästa rätt"].mean(),
               EXP_RATT: g["Förväntat bästa rätt"].mean(),
               ROI: g["ROI per medlem"].mean(), ROI_SE: g["ROI per medlem"].std() / np.sqrt(len(g)),
               "Total ROI (kr) per medlem": g["ROI per medlem"].sum()}
        for n in LEVELS:
            label = "13 rätt" if n == 13 else f"minst {n} rätt"
            reached = g[g["Bästa rätt"] >= n]
            row[f"Hur ofta {label}?"] = len(reached) / len(g)
            row[f"Teoretiskt {label}?"] = g[f"Teoretiskt minst {n} rätt"].mean()
            row[f"Snitt utdelning {label} (kr)"] = round(reached["Utdelning per medlem"].mean()) if len(reached) else "N/A"
        row["Veckor som bäst (%)"] = g["Bäst den veckan"].mean()
        for n in LEVELS:
            row[f"Teoretisk utdelning {n} rätt (kr)"] = (g[f"Förväntad utdelning {n} rätt (kr)"].sum()
                                                         / g[f"Förväntat antal {n} rätt"].sum())
        row[EXP_ROI] = g["Förväntad ROI per medlem"].mean()
        summary_rows.append(row)
    summary = pd.DataFrame(summary_rows)

    rounding = {"Bästa vecka": 0, RATT: 2, EXP_RATT: 2, ROI: 0, ROI_SE: 1, "Total ROI (kr) per medlem": 0, "Veckor som bäst (%)": 3, EXP_ROI: 0}
    for n in LEVELS:
        label = "13 rätt" if n == 13 else f"minst {n} rätt"
        rounding[f"Hur ofta {label}?"] = 3
        rounding[f"Teoretiskt {label}?"] = 5
        rounding[f"Teoretisk utdelning {n} rätt (kr)"] = 0
    summary = summary.round(rounding)
    details["ROI per medlem"] = details["ROI per medlem"].round(1)
    details["Förväntad ROI per medlem"] = details["Förväntad ROI per medlem"].round(1)
    details["Förväntat bästa rätt"] = details["Förväntat bästa rätt"].round(2)
    details = details.drop(columns="Utdelning per medlem")
    for n in LEVELS:
        details[f"Teoretiskt minst {n} rätt"] = details[f"Teoretiskt minst {n} rätt"].round(5)
        details[f"Förväntat antal {n} rätt"] = details[f"Förväntat antal {n} rätt"].round(5)
        details[f"Förväntad utdelning {n} rätt (kr)"] = details[f"Förväntad utdelning {n} rätt (kr)"].round(0)
    return summary, details


def main():
    creds = Credentials.from_service_account_file(
        SERVICE_ACCOUNT_FILE, scopes=["https://www.googleapis.com/auth/spreadsheets"])
    sheet = gspread.authorize(creds).open_by_key(SHEET_ID)

    summary, details = compute_method_stats(
        read_tab(sheet, "Historical Method Rows"), read_tab(sheet, "Historical Results"), read_tab(sheet, "Historical Kuponger"))
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", None)
    print(summary.T.to_string(header=False))
    print(details.to_string(index=False))

    if "--dry-run" in sys.argv:
        print("[DRY RUN] Nothing written.")
        return
    write_tab(sheet, "Method Stats", summary)
    write_tab(sheet, "Method Rounds", details)
    print(f"[INFO] Wrote {len(summary)} rows to Method Stats and {len(details)} rows to Method Rounds")


if __name__ == "__main__":
    main()