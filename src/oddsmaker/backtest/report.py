"""Score the walk-forward predictions against results and the closing line; write the report.

Run: python -m oddsmaker.backtest.report [--predictions data/backtest/predictions.csv]

Writes reports/backtest.md, reports/backtest_calibration.png and
reports/backtest_rps_by_season.png. Reads the database; writes nothing to it.
If reports/backtest_audit_note.md exists it is included verbatim (leakage-audit outcome).
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import text

from oddsmaker.backtest import metrics
from oddsmaker.backtest.benchmark import load_closing_benchmark
from oddsmaker.backtest.walk_forward import DEFAULT_OUT, MODELS
from oddsmaker.config import LEAGUES, REPO_ROOT
from oddsmaker.db.session import get_engine
from oddsmaker.models import dixon_coles as dc
from oddsmaker.models import elo

REPORTS_DIR = REPO_ROOT / "reports"
AUDIT_NOTE = REPORTS_DIR / "backtest_audit_note.md"
BENCH = "closing"
LABELS = {
    "dc_goals": "Dixon-Coles (goals)",
    "dc_shots": "Dixon-Coles (shots)",
    "elo": "Elo",
    BENCH: "Closing line",
}
# Fixed categorical order (validated default palette, light surface).
COLORS = {"dc_goals": "#2a78d6", "dc_shots": "#eb6834", "elo": "#1baf7a", BENCH: "#eda100"}
SURFACE, INK, MUTED, GRID = "#fcfcfb", "#0b0b0b", "#898781", "#e1e0d9"
# A model this far ahead of the closing line (RPS) is treated as a leakage alarm.
LEAK_ALARM_RPS = 0.001
PROB_COLS = ["p_home", "p_draw", "p_away"]


def build_eval_frame(preds: pd.DataFrame, engine) -> tuple[pd.DataFrame, dict]:
    """One row per match with every model's probabilities, the benchmark and the result.

    Keeps only matches that have a result, all models and a benchmark, so every row of every
    table is scored on the same matches.
    """
    wide = preds.pivot(index="match_id", columns="model", values=PROB_COLS)
    wide.columns = [f"{model}_{col[2:]}" for col, model in wide.columns]  # dc_goals_home ...
    info = preds.drop_duplicates("match_id").set_index("match_id")[
        ["league", "season", "kickoff_utc"]
    ]
    new_team = preds.groupby("match_id")["new_team"].any().rename("new_team")
    with engine.connect() as conn:
        results = pd.read_sql(
            text("SELECT id AS match_id, home_goals, away_goals FROM matches"), conn
        ).set_index("match_id")
    bench = load_closing_benchmark(engine).set_index("match_id").rename(
        columns={"bench_h": f"{BENCH}_home", "bench_d": f"{BENCH}_draw", "bench_a": f"{BENCH}_away"}
    )
    df = info.join(new_team).join(wide).join(results).join(bench)
    counts = {"predicted": len(df)}
    df = df.dropna(subset=["home_goals", "away_goals"])
    counts["with_result"] = len(df)
    df = df.dropna(subset=[f"{m}_home" for m in MODELS])
    counts["all_models"] = len(df)
    df = df.dropna(subset=[f"{BENCH}_home"])
    counts["with_benchmark"] = len(df)
    df["y"] = metrics.outcome_index(df["home_goals"], df["away_goals"])
    df["season"] = df["season"].astype(int).map(lambda s: f"{s:04d}")
    return df.reset_index(), counts


def probs(df: pd.DataFrame, name: str) -> np.ndarray:
    return df[[f"{name}_home", f"{name}_draw", f"{name}_away"]].to_numpy()


def score_table(df: pd.DataFrame) -> pd.DataFrame:
    y = df["y"].to_numpy()
    bench_rps = metrics.rps(probs(df, BENCH), y)
    rows = []
    for name in (*MODELS, BENCH):
        p = probs(df, name)
        r = metrics.rps(p, y)
        row = {
            "model": name, "n": len(df), "rps": r.mean(),
            "log_loss": metrics.log_loss(p, y).mean(), "brier": metrics.brier(p, y).mean(),
            "ece": metrics.expected_calibration_error(metrics.calibration_table(p, y)),
        }
        if name != BENCH:
            lo, hi = metrics.paired_bootstrap_ci(r - bench_rps)
            row.update(d_rps=(r - bench_rps).mean(), ci_lo=lo, ci_hi=hi)
        rows.append(row)
    return pd.DataFrame(rows)


def rps_by(df: pd.DataFrame, key: str) -> pd.DataFrame:
    out = {}
    for value, grp in df.groupby(key, sort=True):
        y = grp["y"].to_numpy()
        out[value] = {"n": len(grp)} | {
            name: metrics.rps(probs(grp, name), y).mean() for name in (*MODELS, BENCH)
        }
    return pd.DataFrame(out).T


def season_label(code: str) -> str:
    return f"20{code[:2]}/{code[2:]}"


# --- plots -----------------------------------------------------------------------------------


def _style(ax):
    ax.set_facecolor(SURFACE)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color("#c3c2b7")
    ax.tick_params(colors=MUTED, labelsize=9)
    ax.grid(True, color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)


def plot_calibration(df: pd.DataFrame, path: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    y = df["y"].to_numpy()
    fig, axes = plt.subplots(2, 2, figsize=(9, 9), sharex=True, sharey=True, facecolor=SURFACE)
    for ax, name in zip(axes.ravel(), (*MODELS, BENCH), strict=True):
        table = metrics.calibration_table(probs(df, name), y)
        table = table[table["n"] >= 30]
        _style(ax)
        ax.plot([0, 1], [0, 1], color=MUTED, linewidth=1, linestyle=(0, (4, 3)))
        ax.plot(table["mean_pred"], table["observed"], color=COLORS[name], linewidth=2,
                marker="o", markersize=6, markeredgecolor=SURFACE, markeredgewidth=1.5)
        ece = metrics.expected_calibration_error(table)
        ax.set_title(f"{LABELS[name]}  (ECE {ece:.3f})", fontsize=11, color=INK, loc="left")
        ax.set_xlim(0, 1)
        ax.set_ylim(0, 1)
        ax.set_aspect("equal")
    for ax in axes[1]:
        ax.set_xlabel("Predicted probability", color=INK, fontsize=10)
    for ax in axes[:, 0]:
        ax.set_ylabel("Observed frequency", color=INK, fontsize=10)
    fig.suptitle(
        f"Calibration, {len(df):,} matches, home/draw/away pooled (dashed = perfect)",
        fontsize=12, color=INK, x=0.02, ha="left",
    )
    fig.tight_layout(rect=(0, 0, 1, 0.97))
    fig.savefig(path, dpi=150, facecolor=SURFACE)
    plt.close(fig)


def plot_rps_by_season(by_season: pd.DataFrame, path: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(9, 5), facecolor=SURFACE)
    _style(ax)
    x = np.arange(len(by_season))
    for name in (*MODELS, BENCH):
        ax.plot(x, by_season[name], color=COLORS[name], linewidth=2, marker="o", markersize=6,
                markeredgecolor=SURFACE, markeredgewidth=1.5, label=LABELS[name])
    ax.set_xticks(x, [season_label(s) for s in by_season.index])
    ax.set_ylabel("RPS (lower is better)", color=INK, fontsize=10)
    ax.set_title("RPS by season, same matches for every line", fontsize=12, color=INK, loc="left")
    ax.legend(frameon=False, fontsize=9, labelcolor=INK, ncols=4, loc="upper left",
              bbox_to_anchor=(0, -0.1))
    fig.tight_layout()
    fig.savefig(path, dpi=150, facecolor=SURFACE)
    plt.close(fig)


# --- markdown --------------------------------------------------------------------------------


def _md_table(headers: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(lines)


def _rps_table(table: pd.DataFrame, label) -> str:
    headers = ["", "Matches", *[LABELS[m] for m in (*MODELS, BENCH)]]
    rows = [[label(idx), f"{int(r['n']):,}", *[f"{r[m]:.4f}" for m in (*MODELS, BENCH)]]
            for idx, r in table.iterrows()]
    return _md_table(headers, rows)


def render(df: pd.DataFrame, counts: dict, preds: pd.DataFrame) -> str:
    scores = score_table(df)
    by_season = rps_by(df, "season")
    by_league = rps_by(df, "league")
    by_source = rps_by(df, "bench_source")
    y = df["y"].to_numpy()
    bench_row = scores[scores["model"] == BENCH].iloc[0]
    models = scores[scores["model"] != BENCH]
    best = models.sort_values("rps").iloc[0]
    # Judge the alarm on the Pinnacle-benchmarked slice too: the fallback line is a softer target.
    pinn = df[df["bench_source"] == "pinnacle"]
    pinn_scores = score_table(pinn) if len(pinn) else scores
    pinn_models = pinn_scores[pinn_scores["model"] != BENCH]
    alarm_names = sorted(set(models.loc[models["d_rps"] < -LEAK_ALARM_RPS, "model"])
                         | set(pinn_models.loc[pinn_models["d_rps"] < -LEAK_ALARM_RPS, "model"]))
    alarm = models[models["model"].isin(alarm_names)]
    pinn_rows = [[LABELS[r["model"]], f"{r['rps']:.4f}",
                  f"{r['d_rps']:+.4f} ({r['ci_lo']:+.4f} to {r['ci_hi']:+.4f})"]
                 for _, r in pinn_models.iterrows()]
    pinn_close = pinn_scores[pinn_scores["model"] == BENCH].iloc[0]

    head_rows = []
    for _, r in scores.iterrows():
        gap = "–" if r["model"] == BENCH else (
            f"{r['d_rps']:+.4f} ({r['ci_lo']:+.4f} to {r['ci_hi']:+.4f})")
        head_rows.append([LABELS[r["model"]], f"{r['rps']:.4f}", f"{r['log_loss']:.4f}",
                          f"{r['brier']:.4f}", f"{r['ece']:.4f}", gap])

    cal_rows = []
    tables = {m: metrics.calibration_table(probs(df, m), y) for m in (*MODELS, BENCH)}
    for i in range(10):
        row = [f"{i * 10}–{(i + 1) * 10}%"]
        for m in (*MODELS, BENCH):
            t = tables[m].iloc[i]
            row.append("–" if t["n"] == 0 else
                       f"{t['mean_pred']:.3f} / {t['observed']:.3f} ({int(t['n']):,})")
        cal_rows.append(row)

    shots = preds[preds["model"] == "dc_shots"]
    not_converged = int((~preds["converged"].astype(bool)).sum())
    new_team_n = int(df["new_team"].sum())
    src_names = {"pinnacle": "Pinnacle closing", "market_avg": "Market-average closing (fallback)"}
    first, last = df["kickoff_utc"].min()[:10], df["kickoff_utc"].max()[:10]

    if len(alarm):
        verdict = ("**LEAKAGE ALARM:** " + ", ".join(LABELS[m] for m in alarm["model"])
                   + " beats the closing line by more than "
                   f"{LEAK_ALARM_RPS} RPS. Do not trust these numbers until this is explained.")
    else:
        verdict = (
            f"No model beats the closing line. The best model, {LABELS[best['model']]}, is "
            f"{best['d_rps']:+.4f} RPS behind it (95% CI {best['ci_lo']:+.4f} to "
            f"{best['ci_hi']:+.4f}). That is the expected result for baselines built only on "
            "past scores and shots, and it is consistent with a backtest that has no look-ahead."
        )

    parts = [
        "# Phase 2 backtest — baseline models vs the closing line",
        "",
        "Generated by `python -m oddsmaker.backtest.report` from the walk-forward predictions in "
        "`data/backtest/predictions.csv` (`python -m oddsmaker.backtest.walk_forward`).",
        "",
        "## Headline",
        "",
        verdict,
        "",
        f"Scored on {len(df):,} matches from {first} to {last} (2020/21 onward, five leagues). "
        "Every row uses the same matches. Lower is better for every metric.",
        "",
        _md_table(["Model", "RPS", "Log loss", "Brier", "Calibration error (ECE)",
                   "RPS gap to closing line (95% CI)"], head_rows),
        "",
        f"For scale: the closing line scores {bench_row['rps']:.4f}. A positive gap means the "
        "model is worse than the closing line. The confidence interval is a paired bootstrap "
        "over matches (2,000 resamples).",
        "",
        "## RPS by season",
        "",
        _rps_table(by_season, season_label),
        "",
        "![RPS by season](backtest_rps_by_season.png)",
        "",
        "## RPS by league",
        "",
        _rps_table(by_league, lambda code: LEAGUES[code].name),
        "",
        "## RPS by benchmark source",
        "",
        "Pinnacle closing odds end in January 2026; later matches are benchmarked against the "
        "devigged market-average closing line.",
        "",
        _rps_table(by_source, lambda s: src_names.get(s, s)),
        "",
        f"On the {len(pinn):,} matches benchmarked against Pinnacle only (the stricter test; "
        f"Pinnacle closing scores {pinn_close['rps']:.4f}):",
        "",
        _md_table(["Model", "RPS", "RPS gap to Pinnacle closing (95% CI)"], pinn_rows),
        "",
        "## Calibration",
        "",
        "All three outcome probabilities of every match are pooled into 10% bins. Each cell is "
        "mean predicted / observed frequency (count).",
        "",
        _md_table(["Bin", *[LABELS[m] for m in (*MODELS, BENCH)]], cal_rows),
        "",
        "![Calibration](backtest_calibration.png)",
        "",
        "## How the backtest works",
        "",
        "- **Rounds.** The data has no matchday number, so a round is a league's matches in one "
        "Fri–Mon or Tue–Thu window. Before each round every model is refit from scratch.",
        "- **Training cutoff.** 00:00 UTC on the date of the round's first kickoff. Only "
        "finished matches that kicked off before the cutoff are used, so matches in the same "
        "round never inform each other.",
        f"- **Dixon-Coles (goals).** penaltyblog `DixonColesGoalModel`, per league, time-decay "
        f"weight exp(−{dc.DEFAULT_XI} × days before the cutoff), training window "
        f"{dc.MAX_TRAIN_DAYS} days.",
        "- **Dixon-Coles (shots).** Same model, but each past match's goals are replaced by a "
        "shots-based expected-goals proxy: (goals per shot on target) × shots on target + "
        "(goals per other shot) × other shots, with both rates fit on the training window only. "
        f"Across refits the rates averaged {shots_meta(preds)}. The proxy enters penaltyblog as "
        "probability-weighted integer scorelines. Rho is taken from the goals model of the same "
        "window, because the proxy says nothing about scoreline dependence. This stands in for "
        "the xG version until Understat is back.",
        f"- **Elo.** Per league, K = {elo.K_FACTOR:g} with a margin-of-victory multiplier, "
        f"{elo.HOME_ADV:g} points of home advantage in the update, and an ordered-logit map from "
        "rating gap to home/draw/away refit on the training matches each round.",
        "- **Teams with no history** (a promoted side's first match) get the average strength of "
        f"the three weakest active teams. This applies to {new_team_n:,} of the {len(df):,} "
        "scored matches.",
        "- **Benchmark.** Devigged (multiplicative) Pinnacle closing odds, falling back to the "
        "market-average closing odds. Snapshots outside the validator's overround bounds are "
        "dropped first. Closing odds are used for scoring only and are never read by "
        "`walk_forward.py` or any model.",
        "- **Hyperparameters** (decay rate, Elo K, home advantage) are conventional defaults and "
        "were not tuned on the backtest seasons.",
        "",
        "## Coverage",
        "",
        _md_table(["Step", "Matches"], [
            ["Predicted (2020/21 onward)", f"{counts['predicted']:,}"],
            ["With a result", f"{counts['with_result']:,}"],
            ["With all three models", f"{counts['all_models']:,}"],
            ["With a closing-line benchmark (scored)", f"{counts['with_benchmark']:,}"],
        ]),
        "",
        f"Refits that the optimiser did not flag as converged: {not_converged:,} of "
        f"{len(preds):,} prediction rows. Shots model training rows per refit: "
        f"{int(shots['n_train'].min()):,}–{int(shots['n_train'].max()):,} matches.",
        "",
        "## Not done yet",
        "",
        "- **xG model.** Understat is still down, so there is no xG-based Dixon-Coles yet. The "
        "shots model uses the same code path the xG version will use.",
        "- **clubelo.com** was not used as a seed or comparison; the Elo baseline is "
        "self-contained.",
        "- **No tuning.** The decay rate and Elo settings are untuned, and no blend with the "
        "market exists yet (Phase 3).",
    ]
    if AUDIT_NOTE.exists():
        parts += ["", AUDIT_NOTE.read_text(encoding="utf-8").strip()]
    return "\n".join(parts) + "\n"


def shots_meta(preds: pd.DataFrame) -> str:
    """Mean shot-conversion rates, if the walk-forward recorded them."""
    cols = {"goals_per_sot", "goals_per_other_shot"}
    if not cols <= set(preds.columns):
        return "not recorded"
    s = preds[preds["model"] == "dc_shots"]
    return (f"{s['goals_per_sot'].mean():.3f} goals per shot on target and "
            f"{s['goals_per_other_shot'].mean():.3f} per other shot")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--predictions", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--database-url", default=None)
    parser.add_argument("--out-dir", type=Path, default=REPORTS_DIR)
    args = parser.parse_args(argv)

    preds = pd.read_csv(args.predictions)
    df, counts = build_eval_frame(preds, get_engine(args.database_url))
    args.out_dir.mkdir(parents=True, exist_ok=True)
    plot_calibration(df, args.out_dir / "backtest_calibration.png")
    plot_rps_by_season(rps_by(df, "season"), args.out_dir / "backtest_rps_by_season.png")
    (args.out_dir / "backtest.md").write_text(render(df, counts, preds), encoding="utf-8")
    print(score_table(df).to_string(index=False))
    print(f"wrote {args.out_dir / 'backtest.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
