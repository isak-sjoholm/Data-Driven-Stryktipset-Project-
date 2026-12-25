"""
payout_model.py
---------------
Corrected payout model. The base payout of a row that wins at a level is the level's pot divided by the expected
number of crowd winners plus our own row (13 rätt: pot * (1 - exp(-lambda)) / lambda with lambda = expected crowd
winners). The base payout is then multiplied by the mean ratio real / predicted payout, measured on rounds from
2020 onwards as a function of the predicted payout (zero payouts below the 10 kr limit included), so the result is an
expected payout. Curves fitted with fit_payout_curves.py (348 rounds, 202001-202651); the 13 curve is noisy in
the middle groups. The turnover is fixed at the median over all rounds, since it cancels out for 13 rätt rows.

Usage:
    from AUTOMATION.payout_model import payout13, corrected
"""

import numpy as np

TURNOVER = 22170156.0
POT_SHARE_13 = 0.65 * 0.40

CURVES = {
    13: ([8.384, 9.6495, 10.4935, 11.108, 11.6911, 12.2478, 12.8068, 13.3661, 14.082, 14.8798, 15.3521],
         [1.1661, 1.6504, 1.9712, 1.8459, 1.7812, 1.516, 1.4377, 1.9584, 1.2544, 1.2646, 0.9552]),
    12: ([4.5595, 5.6032, 6.3324, 6.8718, 7.376, 7.877, 8.3524, 8.8662, 9.5178, 10.4067, 11.6601],
         [0.8053, 1.0516, 1.176, 1.3738, 1.1189, 1.1406, 1.0711, 1.0466, 0.9519, 1.0552, 0.5931]),
    11: ([2.3199, 3.1613, 3.7737, 4.2261, 4.6511, 5.0866, 5.5007, 5.9573, 6.5312, 7.3235, 8.4636],
         [0.0283, 0.8861, 1.0581, 1.3102, 1.0681, 1.0854, 1.0904, 1.0493, 0.9602, 0.9365, 0.6609]),
    10: ([1.5877, 2.2302, 2.7277, 3.0857, 3.4401, 3.7937, 4.1597, 4.541, 5.0405, 5.7215, 6.7111],
         [0.0, 0.0, 0.5874, 1.2532, 1.0134, 1.044, 1.056, 1.056, 0.9891, 0.9741, 0.7523]),
}


def corrected(level, base_payout):
    """Base payout (kr) times the mean ratio real / predicted for the level (13, 12, 11 or 10)."""
    log_payout, ratio = CURVES[level]
    base = np.asarray(base_payout, dtype=float)
    return base * np.interp(np.log(np.maximum(base, 1e-9)), log_payout, ratio)


def payout13(sv_prod):
    """Expected payout (kr) for 13 rätt for rows with the given product of Svenska Folket shares (fractions)."""
    sv_prod = np.asarray(sv_prod, dtype=float)
    lam = np.maximum(TURNOVER * sv_prod, 1e-12)
    base = POT_SHARE_13 * TURNOVER * (-np.expm1(-lam)) / lam
    return np.where(sv_prod <= 0, 0.0, corrected(13, base))