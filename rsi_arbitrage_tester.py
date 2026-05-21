"""rsi_arbitrage_tester.py
Многопоточный (multiprocess) перебор сетки параметров:
  TF × tp_pct × rsi_top × rsi_bottom

Параметры можно задавать в одном из двух режимов:
  • Список (grid) — точные значения, например [1, 5, 15, 60].
  • Range [min, max, step] — равномерный диапазон с указанным шагом.
    Если задан *_range — он перекрывает соответствующий *_grid.

Для каждой комбинации запускается backtest, собирается статистика отдельно
по long и short. Главная метрика оптимизации:

    annual_pnl_pct_extrap = (pnl_total / active_hours) * 8760 / max_notional * 100

Топ-N (по умолчанию 20) для long и short пишется в Excel + полный лист all_*.

Запуск:
    python rsi_arbitrage_tester.py
"""
from __future__ import annotations
import os, sys, time
from pathlib import Path
from typing import Dict, List, Tuple, Optional
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import timedelta
import multiprocessing as mp
import pandas as pd
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rsi_arbitrage as ra


CONFIG: Dict = {
    "csv_path": str(Path(__file__).resolve().parent / "BYBIT_BTCUSDT_SPOT_2021_2026.csv"),
    "out_xlsx": str(Path(__file__).resolve().parent / "BTC_rsi_tester_report.xlsx"),

    # --- Сетки параметров ---------------------------------------------------
    # TF (стандартные таймфреймы Bybit, минут)
    "tf_signal_grid": [15, 30, 60, 120, 240, 480, 720, 1440],
    "tf_signal_range": None,  # пример: (1, 60, 1) — все TF от 1 до 60 минут с шагом 1

    # TP-percent. Можно задать grid (список) ИЛИ range (min, max, step).
    # Если *_range != None, он используется и перекрывает grid.
    "tp_pct_grid":  [0.005, 0.0075, 0.01, 0.015, 0.02, 0.025, 0.03, 0.04, 0.05],
    "tp_pct_range": (0.01, 0.1, 0.01),   # пример: (0.005, 0.05, 0.005) → 0.5%, 1%, 1.5%, ..., 5%

    # RSI top (для SHORT-входа). По умолчанию одно значение.
    "rsi_top_grid":  [70.0],
    "rsi_top_range": (70,95,5),  # пример: (60, 90, 1) → 60, 61, 62, ..., 90

    # RSI bottom (для LONG-входа).
    "rsi_bottom_grid":  [30.0],
    "rsi_bottom_range": (5,30,5),  # пример: (10, 40, 1) → 10, 11, 12, ..., 40

    # --- Базовые параметры стратегии (одинаковые для всех прогонов) ---------
    "rsi_period": 14,
    "contract_usd": 6.0,
    "max_contracts_per_side": 0,
    "commission": 0.0018,

    # 0 = весь CSV; иначе — последние N 1-минутных баров.
    "max_1m_bars": 0,

    # Параллелизм. 0 = auto (cpu_count).
    "n_workers": 6,
    # Сколько топ-N сохранить в Excel
    "top_n": 100,

    # Если True и итоговое число комбинаций > этого порога — печатает warning.
    # Установи 0 чтобы не выводить.
    "warn_combos_threshold": 5000,
}


# ============================================================================
# helpers
# ============================================================================
def _expand(grid_list: Optional[list], range_tuple: Optional[tuple]) -> list:
    """Возвращает финальный список значений: range перекрывает grid."""
    if range_tuple is not None:
        lo, hi, step = float(range_tuple[0]), float(range_tuple[1]), float(range_tuple[2])
        if step <= 0:
            raise ValueError(f"step must be > 0, got {step}")
        n = int(round((hi - lo) / step)) + 1
        vals = [round(lo + i * step, 10) for i in range(n)
                if lo + i * step <= hi + 1e-9]
        return vals
    return list(grid_list or [])


def _expand_int(grid_list: Optional[list], range_tuple: Optional[tuple]) -> list:
    """То же что _expand, но возвращает int (для TF)."""
    vals = _expand(grid_list, range_tuple)
    return [int(round(v)) for v in vals]


# ============================================================================
# Worker (initializer + run)
# ============================================================================
_RAW: pd.DataFrame | None = None
_BASE_CFG: Dict | None = None


def _init_worker(csv_path: str, max_bars: int, base_cfg: Dict):
    """Один раз на процесс: грузим CSV в глобал, чтобы не повторять."""
    global _RAW, _BASE_CFG
    raw = pd.read_csv(csv_path)
    raw["timestamp"] = pd.to_datetime(raw["timestamp"])
    raw = raw.sort_values("timestamp").reset_index(drop=True)
    if max_bars > 0 and len(raw) > max_bars:
        raw = raw.tail(max_bars).reset_index(drop=True)
    _RAW = raw
    _BASE_CFG = base_cfg


def _run_one(params: Tuple[int, float, float, float]) -> Dict:
    """params = (tf_min, tp_pct, rsi_top, rsi_bot)"""
    tf_min, tp_pct, rsi_top, rsi_bot = params
    cfg = dict(_BASE_CFG)
    cfg["tf_signal_min"] = int(tf_min)
    cfg["tp_pct"] = float(tp_pct)
    cfg["rsi_top"] = float(rsi_top)
    cfg["rsi_bottom"] = float(rsi_bot)
    t0 = time.time()
    try:
        res = ra.backtest_rsi(_RAW, cfg)
        if res.period_start is not None and res.period_end is not None:
            ph = (res.period_end - res.period_start).total_seconds() / 3600.0
        else:
            ph = 0.0
        sl = ra.side_summary(res.long, cfg, period_hours=ph)
        ss = ra.side_summary(res.short, cfg, period_hours=ph)
        return {
            "tf_min": int(tf_min), "tp_pct": float(tp_pct),
            "rsi_top": float(rsi_top), "rsi_bot": float(rsi_bot),
            "elapsed_sec": round(time.time() - t0, 2),
            "long": sl, "short": ss, "ok": True, "error": "",
        }
    except Exception as e:
        return {
            "tf_min": int(tf_min), "tp_pct": float(tp_pct),
            "rsi_top": float(rsi_top), "rsi_bot": float(rsi_bot),
            "elapsed_sec": round(time.time() - t0, 2),
            "long": None, "short": None, "ok": False, "error": str(e),
        }


# ============================================================================
# main runner
# ============================================================================
def run_grid(cfg: Dict = CONFIG) -> List[Dict]:
    if not os.path.exists(cfg["csv_path"]):
        raise FileNotFoundError(cfg["csv_path"])

    grid_tf  = _expand_int(cfg.get("tf_signal_grid"),  cfg.get("tf_signal_range"))
    grid_tp  = _expand    (cfg.get("tp_pct_grid"),     cfg.get("tp_pct_range"))
    grid_top = _expand    (cfg.get("rsi_top_grid"),    cfg.get("rsi_top_range"))
    grid_bot = _expand    (cfg.get("rsi_bottom_grid"), cfg.get("rsi_bottom_range"))

    if not grid_tf or not grid_tp or not grid_top or not grid_bot:
        raise ValueError("Все 4 сетки должны быть непусты")

    # Декартово произведение, фильтруем где rsi_top <= rsi_bot (бессмысленно)
    combos = []
    for tf in grid_tf:
        for tp in grid_tp:
            for rt in grid_top:
                for rb in grid_bot:
                    if rt <= rb:
                        continue
                    combos.append((tf, tp, rt, rb))

    n_workers = int(cfg.get("n_workers", 0) or 0) or (mp.cpu_count() or 1)

    print(f"[tester] CSV: {cfg['csv_path']}")
    print(f"[tester] TF: {len(grid_tf)} ({grid_tf})")
    print(f"[tester] TP: {len(grid_tp)} значений")
    print(f"[tester] RSI top: {len(grid_top)} значений ({grid_top[0]}..{grid_top[-1]})")
    print(f"[tester] RSI bot: {len(grid_bot)} значений ({grid_bot[0]}..{grid_bot[-1]})")
    print(f"[tester] Combos: {len(combos)}, workers: {n_workers}, "
          f"max_1m_bars: {cfg.get('max_1m_bars', 0)}")

    threshold = int(cfg.get("warn_combos_threshold", 0) or 0)
    if threshold > 0 and len(combos) > threshold:
        print(f"[tester] ВНИМАНИЕ: {len(combos)} комбинаций > порога {threshold}. "
              "Прогон может быть долгим. Уменьши шаг сеток или max_1m_bars.")

    base = {
        "rsi_period": cfg["rsi_period"],
        "contract_usd": cfg["contract_usd"],
        "max_contracts_per_side": cfg["max_contracts_per_side"],
        "commission": cfg["commission"],
        "max_1m_bars": 0,  # уже обрезано в _init_worker
    }

    t0 = time.time()
    last_print_t = t0
    last_print_n = 0
    n_total = len(combos)
    # обновлять прогресс не реже чем раз в `update_every_n` комбинаций
    # ИЛИ раз в `update_every_sec` сек — что наступит раньше.
    update_every_n = max(1, n_total // 200)   # около 200 апдейтов за прогон
    update_every_sec = 5.0
    results: List[Dict] = []
    with ProcessPoolExecutor(max_workers=n_workers,
                             initializer=_init_worker,
                             initargs=(cfg["csv_path"],
                                       int(cfg.get("max_1m_bars", 0) or 0),
                                       base)) as ex:
        futs = {ex.submit(_run_one, p): p for p in combos}
        done_n = 0
        for f in as_completed(futs):
            r = f.result()
            done_n += 1
            results.append(r)
            now = time.time()
            should_print = (
                done_n == n_total
                or (done_n - last_print_n) >= update_every_n
                or (now - last_print_t) >= update_every_sec
            )
            if not should_print:
                continue
            elapsed = now - t0
            rate = done_n / elapsed if elapsed > 0 else 0.0
            remaining = n_total - done_n
            eta_sec = remaining / rate if rate > 0 else 0
            eta_str = str(timedelta(seconds=int(eta_sec)))
            elapsed_str = str(timedelta(seconds=int(elapsed)))
            pct = 100.0 * done_n / n_total
            mark = "OK " if r["ok"] else "ERR"
            ann_l = (r["long"] or {}).get("annual_pnl_pct_extrap", 0.0)
            ann_s = (r["short"] or {}).get("annual_pnl_pct_extrap", 0.0)
            print(f"[{done_n:6d}/{n_total} {pct:5.1f}%] {mark} "
                  f"TF={r['tf_min']:>4d}m TP={r['tp_pct']*100:>5.2f}% "
                  f"RSI={r['rsi_top']:>4.1f}/{r['rsi_bot']:>4.1f}  "
                  f"L={ann_l:>9.1f}%  S={ann_s:>9.1f}%  "
                  f"| rate {rate:5.1f}/s  elapsed {elapsed_str}  ETA {eta_str}",
                  flush=True)
            last_print_t = now
            last_print_n = done_n
    total_elapsed = time.time() - t0
    rate = n_total / total_elapsed if total_elapsed > 0 else 0
    print(f"\nГотово. Всего: {timedelta(seconds=int(total_elapsed))} "
          f"({total_elapsed:.1f} сек), скорость {rate:.1f} комбинаций/сек.")
    return results


# ============================================================================
# Сборка топа и Excel
# ============================================================================
def _flatten(side_dict: Dict, tf_min: int, tp_pct: float,
             rsi_top: float, rsi_bot: float) -> Dict:
    if side_dict is None:
        return {"tf_min": tf_min, "tp_pct": tp_pct,
                "rsi_top": rsi_top, "rsi_bot": rsi_bot,
                "side": "?", "annual_pnl_pct_extrap": 0.0}
    out = {"tf_min": tf_min, "tp_pct": tp_pct,
           "rsi_top": rsi_top, "rsi_bot": rsi_bot}
    out.update(side_dict)
    return out


def write_top(results: List[Dict], cfg: Dict) -> None:
    from openpyxl.styles import Font, PatternFill
    long_rows  = [_flatten(r["long"],  r["tf_min"], r["tp_pct"], r["rsi_top"], r["rsi_bot"])
                  for r in results if r["ok"] and r["long"]]
    short_rows = [_flatten(r["short"], r["tf_min"], r["tp_pct"], r["rsi_top"], r["rsi_bot"])
                  for r in results if r["ok"] and r["short"]]
    df_long_all  = pd.DataFrame(long_rows)
    df_short_all = pd.DataFrame(short_rows)
    df_long_all  = df_long_all.sort_values("annual_pnl_pct_extrap",
                                           ascending=False).reset_index(drop=True)
    df_short_all = df_short_all.sort_values("annual_pnl_pct_extrap",
                                            ascending=False).reset_index(drop=True)
    top_n = int(cfg.get("top_n", 20))
    df_long_top  = df_long_all.head(top_n)
    df_short_top = df_short_all.head(top_n)

    cols_pretty = [
        "tf_min", "tp_pct", "rsi_top", "rsi_bot",
        "annual_pnl_pct_extrap", "pnl_pct_of_max_notional",
        "pnl_total", "max_notional_in_cycle", "max_contracts_in_cycle",
        "cycles_completed", "cycles_total", "open_cycle_at_end",
        "max_drawdown_usd", "max_drawdown_pct",
        "max_trade_duration_hours", "avg_trade_duration_hours",
        "active_hours_realized", "time_in_market_pct",
        "pnl_per_hour_usd", "fills_total",
    ]
    cols_present = [c for c in cols_pretty if c in df_long_top.columns]

    out_path = cfg["out_xlsx"]
    with pd.ExcelWriter(out_path, engine="openpyxl") as xw:
        df_long_top[cols_present].to_excel(xw, sheet_name="top_long",  index=False)
        df_short_top[cols_present].to_excel(xw, sheet_name="top_short", index=False)
        df_long_all[cols_present].to_excel(xw, sheet_name="all_long",  index=False)
        df_short_all[cols_present].to_excel(xw, sheet_name="all_short", index=False)

        cfg_rows = [(k, str(v)) for k, v in cfg.items()
                    if k not in ("csv_path", "out_xlsx")]
        pd.DataFrame(cfg_rows, columns=["param", "value"]).to_excel(
            xw, sheet_name="config", index=False)

        for sheet in ("top_long", "top_short", "all_long", "all_short", "config"):
            ws = xw.sheets[sheet]
            for c_idx in range(1, ws.max_column + 1):
                ws.cell(row=1, column=c_idx).font = Font(bold=True)
                ws.cell(row=1, column=c_idx).fill = PatternFill(
                    "solid", fgColor=("D5E8F0" if sheet.startswith("top") else "E2EFDA"))
                letter = ws.cell(row=1, column=c_idx).column_letter
                ws.column_dimensions[letter].width = 22

    print(f"\n=== TOP-{top_n} LONG (по annual_pnl_pct_extrap) ===")
    print(df_long_top[["tf_min", "tp_pct", "rsi_top", "rsi_bot",
                       "annual_pnl_pct_extrap", "pnl_pct_of_max_notional",
                       "max_drawdown_pct", "cycles_total"]].to_string(index=False))
    print(f"\n=== TOP-{top_n} SHORT (по annual_pnl_pct_extrap) ===")
    print(df_short_top[["tf_min", "tp_pct", "rsi_top", "rsi_bot",
                        "annual_pnl_pct_extrap", "pnl_pct_of_max_notional",
                        "max_drawdown_pct", "cycles_total"]].to_string(index=False))


def main(cfg: Dict = CONFIG):
    results = run_grid(cfg)
    write_top(results, cfg)
    print(f"\nОтчёт: {cfg['out_xlsx']}")


if __name__ == "__main__":
    main()
