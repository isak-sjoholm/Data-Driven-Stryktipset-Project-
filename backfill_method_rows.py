import sys
import time
import os
import numpy as np
import pandas as pd
import gspread
from google.oauth2.service_account import Credentials

from AUTOMATION.automation_checker import SERVICE_ACCOUNT_FILE, SHEET_ID
from AUTOMATION.automated_runner import (
    _normalize_pick_symbols,
    compute_agreement_rank,
    compute_payout_rank,
    compute_value_rank,
)
from PREPROCESSING.prior_elicitation import (
    convert_picks_to_priors,
    compute_consensus_prior_and_k,
    apply_bayesian_update,
)
from ANALYSIS.baseline_analysis import (
    parse_kupong,
    compute_features_vectorized,
    get_historical_intervals,
    filter_combinations_by_intervals,
    PROCESSED_DIR,
    RAW_DIR,
)

omgang = sys.argv[1]
SAVE = "--save" in sys.argv
POOL_ONLY = "--pool-only" in sys.argv
game_type = "Stryktipset"
MIN_PAYOUT = 10000.0
MIN_PROBABILITY = 0.00002
t_start = time.time()

sheet = gspread.authorize(Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=["https://www.googleapis.com/auth/spreadsheets"])).open_by_key(SHEET_ID)

# Kupong for this round
kupong_rows = sheet.worksheet("Historical Kuponger").get_all_values()
raw_kupong = [r[1] for r in kupong_rows[1:] if r[0].strip() == omgang][0]
baseline_df = parse_kupong(raw_kupong)

# Pool (same as prepare_pool.py: built from the raw kupong, before experts). Cached per round.
pool_dir = os.path.join(PROCESSED_DIR, "pools", omgang)
pool_path = os.path.join(pool_dir, f"filtered_combinations_{game_type.lower()}.csv")
if os.path.exists(pool_path):
    pool = pd.read_csv(pool_path, dtype=str, low_memory=False)
    print(f"Pool laddad från cache: {len(pool):,} rader")
else:
    combos = pd.read_csv(os.path.join(RAW_DIR, f"all_combinations_{game_type.lower()}.csv"), dtype=str, low_memory=False)
    combo_features = compute_features_vectorized(combos, baseline_df)
    thresholds, historical_features = get_historical_intervals(
        os.path.join(PROCESSED_DIR, f"kuponger_{game_type.lower()}"), baseline_df, combo_features, target_retention=0.90)
    pool = pd.read_csv(filter_combinations_by_intervals(game_type, baseline_df, thresholds, out_dir=pool_dir), dtype=str, low_memory=False)
print(f"Pool: {len(pool):,} rader efter {time.time() - t_start:.0f} s")
if POOL_ONLY:
    sys.exit()

# Experts' picks for this round (latest row per player, names trimmed)
values = sheet.worksheet("Historical Rounds").get_all_values()
headers = [h.strip() for h in values[0]]
df = pd.DataFrame(values[1:], columns=headers)
df = df[df["Omgång"].str.strip() == omgang]
df["player_name"] = df["player_name"].str.strip()
df = df[df["player_name"] != ""]
print("game_type i raderna:", df["game_type"].unique())
sheet_df = df.sort_values("timestamp").drop_duplicates(subset="player_name", keep="last").reset_index(drop=True)
TOP_N = 100 * sheet_df["player_name"].nunique()
print(f"Omgång {omgang}: {sheet_df['player_name'].nunique()} experter ({', '.join(sheet_df['player_name'])}), TOP_N={TOP_N}")

# Priors -> consensus -> Bayesian update
priors = convert_picks_to_priors(sheet_df, baseline_df)
consensus = compute_consensus_prior_and_k(priors)
baseline_updated = apply_bayesian_update(baseline_df, consensus)

# Expert panel
expert_panel = pd.DataFrame([
    {"match_nr": m, "pick": row[f"game_{m}"], "player": player_id}
    for player_id, (_, row) in enumerate(sheet_df.iterrows(), start=1) for m in range(1, 14)
])


def agreement_scores(rows):
    inc = np.zeros(len(rows), dtype=int)
    comp = np.zeros(len(rows), dtype=int)
    prob = np.ones(len(rows))
    for m in range(1, 14):
        picks = rows[f"m{m}"].astype(str).str.strip()
        exp_syms = [_normalize_pick_symbols(p) for p in expert_panel.loc[expert_panel["match_nr"] == m, "pick"]]
        inc += picks.map({s: sum(s in e for e in exp_syms) for s in "1X2"}).fillna(0).astype(int).values
        comp += picks.map({s: sum(len(e) - 1 for e in exp_syms if s in e) for s in "1X2"}).fillna(0).astype(int).values
        row_b = baseline_updated[baseline_updated["match_nr"].astype(int) == m].iloc[0]
        prob *= picks.map({"1": row_b["imp1"], "X": row_b["impx"], "2": row_b["imp2"]}).fillna(1e-9).values
    ranked = rows.copy()
    ranked["agreement_inclusion"] = inc
    ranked["agreement_complements"] = comp
    ranked["row_probability"] = prob
    return ranked.sort_values(
        by=["agreement_inclusion", "agreement_complements", "row_probability"],
        ascending=[False, True, False]
    ).reset_index(drop=True)


def probs_and_payouts(rows):
    prob = np.ones(len(rows))
    sv_prod = np.ones(len(rows))
    for m in range(1, 14):
        picks = rows[f"m{m}"].astype(str).str.strip()
        b = baseline_updated[baseline_updated["match_nr"].astype(int) == m].iloc[0]
        prob *= picks.map({"1": b["imp1"], "X": b["impx"], "2": b["imp2"]}).fillna(1e-9).astype(float).values
        sv_prod *= picks.map({"1": b["sv1"], "X": b["svx"], "2": b["sv2"]}).fillna(1e-6).astype(float).values / 100.0
    payout = np.where(sv_prod <= 0, 0.0, (0.65 * 0.4) / np.where(sv_prod <= 0, 1.0, sv_prod))
    return prob, payout


def payout_rank_fast(rows, prob, payout, min_payout):
    ranked = rows.copy()
    ranked["expected_payout"] = payout
    ranked["row_probability"] = prob
    ranked = ranked[ranked["expected_payout"] >= min_payout].reset_index(drop=True)
    return ranked.sort_values(by="row_probability", ascending=False).reset_index(drop=True)


def value_rank_fast(rows, prob, payout, min_probability):
    ranked = rows.copy()
    ranked["row_probability"] = prob
    ranked["expected_payout"] = payout
    ranked["expected_value"] = ranked["row_probability"] * (ranked["expected_payout"] + 1)
    ranked = ranked[ranked["row_probability"] >= min_probability].reset_index(drop=True)
    return ranked.sort_values(by="expected_value", ascending=False).reset_index(drop=True)


# Verify the fast versions against the originals on a random sample
sample = pool.sample(10000, random_state=0)
p, q = probs_and_payouts(sample)
pd.testing.assert_frame_equal(agreement_scores(sample), compute_agreement_rank(sample, expert_panel, baseline_updated))
pd.testing.assert_frame_equal(payout_rank_fast(sample, p, q, MIN_PAYOUT), compute_payout_rank(sample, baseline_updated, min_payout=MIN_PAYOUT))
pd.testing.assert_frame_equal(value_rank_fast(sample, p, q, MIN_PROBABILITY), compute_value_rank(sample, baseline_updated, min_probability=MIN_PROBABILITY))
print(f"Test: alla tre identiska på {len(sample)} slumpade rader (value-rader i urvalet: {len(value_rank_fast(sample, p, q, MIN_PROBABILITY))})")

t = time.time()
agreement_ranked = agreement_scores(pool)
prob_all, payout_all = probs_and_payouts(pool)
payout_ranked = payout_rank_fast(pool, prob_all, payout_all, MIN_PAYOUT)
value_ranked = value_rank_fast(pool, prob_all, payout_all, MIN_PROBABILITY)
print(f"Alla tre rankningar: {time.time() - t:.0f} s")

print(f"Agreement: {len(agreement_ranked):,} | Payout: {len(payout_ranked):,} | Value: {len(value_ranked):,} rader")

match_cols = [f"m{i}" for i in range(1, 14)]
method_cells = [" ".join("".join(str(v).strip() for v in r) for r in ranked[match_cols].head(TOP_N).values)
                for ranked in (agreement_ranked, payout_ranked, value_ranked)]
values_row = [omgang, int(sheet_df["player_name"].nunique()), TOP_N, *method_cells]
print("Första value-rad:", method_cells[2][:13], "| Totalt", f"{time.time() - t_start:.0f} s")

if SAVE:
    tab, header = "Historical Method Rows", ["Omgång", "members", "top_n", "agreement", "payout", "value"]
    try:
        ws = sheet.worksheet(tab)
    except gspread.WorksheetNotFound:
        ws = sheet.add_worksheet(title=tab, rows=200, cols=len(header))
        ws.update(values=[header], range_name="A1", value_input_option="RAW")
    existing = ws.col_values(1)
    if omgang in existing:
        ws.update(values=[values_row], range_name=f"A{existing.index(omgang) + 1}", value_input_option="RAW")
    else:
        ws.append_row(values_row, value_input_option="RAW", table_range="A1")
    print(f"Sparat {omgang}")