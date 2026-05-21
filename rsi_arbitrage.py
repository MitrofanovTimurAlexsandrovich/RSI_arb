"""rsi_arbitrage.py
Бэктест grid/DCA-стратегии «RSI averaging».

Идея:
  • На начале каждой свечи signal-таймфрейма (по умолчанию 15m) считаем
    цену P_short, при достижении которой RSI станет = rsi_top (70).
    Симметрично — P_long для rsi_bottom (30).
  • Если RSI_prev уже >= rsi_top, P_short не ставим (мы уже над уровнем).
    Если RSI_prev уже <= rsi_bottom, P_long не ставим.
  • На уровни вешаем лимит-ордер размером contract_usd ($6 по умолчанию):
      P_short — SELL (накапливает шорт), P_long — BUY (накапливает лонг).
    Один лимит = один контракт; внутри одной TF-свечи срабатывает
    максимум один раз на сторону. На следующей TF-свече уровни и лимиты
    пересчитываются заново.
  • Take-profit на каждой стороне = avg_entry_price ± tp_pct:
      LONG  TP = avg_buy_price  * (1 + tp_pct)
      SHORT TP = avg_sell_price * (1 - tp_pct)
    TP пересчитывается на каждом новом исполнении (новой средней).
  • Long и Short ведутся независимо — закрытие одной стороны не влияет
    на другую.

Симуляция исполнения — по 1-минутным барам исходного CSV. Расчёт RSI и
выставление уровней — на свечах signal-таймфрейма.

Запуск:
    python rsi_arbitrage.py
"""
from __future__ import annotations
import os, sys, time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import numpy as np
import pandas as pd


CONFIG: Dict = {
    "csv_path": str(Path(__file__).resolve().parent / "BYBIT_DOGEUSDT_SPOT_2021_2026.csv"),
    "out_xlsx": str(Path(__file__).resolve().parent / "DOGE_long_10_5ptc_60min_rsi_arbitrage_report.xlsx"),

    # ТФ для расчёта RSI и уровней (минут). Лимиты пересчитываются на старте
    # каждой такой свечи. Симуляция исполнения — на 1m из CSV.
    "tf_signal_min": 60,

    # RSI
    "rsi_period": 14,
    "rsi_top":    80.0,
    "rsi_bottom": 10.0,

    # Размер одного контракта в USD (на сколько вешается лимит)
    "contract_usd": 6.0,

    # Take-profit, доля от средней цены входа.
    # Например 0.01 → TP лонга = avg_buy * 1.01, TP шорта = avg_sell * 0.99
    "tp_pct": 0.05,

    # Опционально — ограничение на максимальное количество контрактов
    # одновременно на стороне. 0 = без ограничения.
    "max_contracts_per_side": 0,

    # Комиссия за вход и за выход (доля от notional). 0 = без комиссии.
    "commission": 0.0018,

    # Обрезать данные до последних N 1-минутных свечей. 0 = весь CSV.
    "max_1m_bars": 0,
}


# ============================================================================
# helpers
# ============================================================================
def custom_TF_prepair(table: pd.DataFrame, tf: int) -> pd.DataFrame:
    """Ресемпл 1m → tf-минуты. Только полные свечи."""
    if "timestamp" not in table.columns:
        raise ValueError("Нет столбца timestamp")
    table = table.copy()
    table["timestamp"] = pd.to_datetime(table["timestamp"])
    table = table.sort_values("timestamp").set_index("timestamp")
    if tf == 1:
        return table.reset_index()
    rule = f"{tf}min"
    start = table.index[0].ceil(rule); end = table.index[-1].floor(rule)
    table = table.loc[start:end]
    counts = table["open"].resample(rule, label="left", closed="left").count()
    valid = counts[counts == tf].index
    if valid.empty:
        raise ValueError(f"Нет полных свечей TF={tf}")
    table = table.loc[valid.min(): valid.max()]
    agg = {"open": "first", "high": "max", "low": "min", "close": "last"}
    if "volume" in table.columns: agg["volume"] = "sum"
    if "turnover" in table.columns: agg["turnover"] = "sum"
    return table.resample(rule, label="left", closed="left").agg(agg).dropna(how="any").reset_index()


def compute_rsi_wilder(close: np.ndarray, period: int = 14) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Стандартный Wilder RSI. Возвращает (rsi, avg_gain, avg_loss).
    Для индексов < period значения = NaN."""
    n = len(close)
    rsi = np.full(n, np.nan)
    ag = np.full(n, np.nan)
    al = np.full(n, np.nan)
    if n <= period:
        return rsi, ag, al
    delta = np.diff(close)  # длина n-1
    gains = np.where(delta > 0, delta, 0.0)
    losses = np.where(delta < 0, -delta, 0.0)
    # Первые period значений: simple average
    ag[period] = gains[:period].mean()
    al[period] = losses[:period].mean()
    if al[period] == 0:
        rsi[period] = 100.0
    else:
        rs = ag[period] / al[period]
        rsi[period] = 100.0 - 100.0 / (1.0 + rs)
    # Wilder smoothing для остальных
    for i in range(period + 1, n):
        g = gains[i - 1]; l = losses[i - 1]
        ag[i] = (ag[i - 1] * (period - 1) + g) / period
        al[i] = (al[i - 1] * (period - 1) + l) / period
        if al[i] == 0:
            rsi[i] = 100.0
        else:
            rs = ag[i] / al[i]
            rsi[i] = 100.0 - 100.0 / (1.0 + rs)
    return rsi, ag, al


def realtime_rsi(current_price: float, prev_close: float,
                 ag_prev: float, al_prev: float, period: int) -> float:
    """RSI «как если бы текущий 1m close был close TF-свечи».

    Эмулирует то что трейдер видит по WebSocket: на каждом тике RSI пересчитан
    с использованием текущей цены и avg_gain/avg_loss с предыдущей закрытой
    TF-свечи.
    """
    change = current_price - prev_close
    if change > 0:
        ag_now = ((period - 1) * ag_prev + change) / period
        al_now = (period - 1) * al_prev / period
    else:
        ag_now = (period - 1) * ag_prev / period
        al_now = ((period - 1) * al_prev + (-change)) / period
    if al_now <= 0:
        return 100.0 if ag_now > 0 else 50.0
    rs = ag_now / al_now
    return 100.0 - 100.0 / (1.0 + rs)


def price_for_target_rsi(target_rsi: float, prev_close: float,
                         ag_prev: float, al_prev: float, period: int) -> Optional[float]:
    """Возвращает цену P, при которой RSI новой свечи (с close=P) == target_rsi.

    Если такая цена недостижима в текущей свече (т.е. чтобы достичь target_rsi,
    нужно поменять направление, а текущая свеча задаёт другое направление) —
    возвращает None.
    """
    if target_rsi >= 100 or target_rsi <= 0:
        return None
    rs_target = target_rsi / (100.0 - target_rsi)
    if target_rsi >= 50:
        # цена должна вырасти (positive change)
        # rs = ((p-1)*ag + change) / ((p-1)*al)
        # change = rs_target * (p-1) * al - (p-1) * ag
        change = (period - 1) * (rs_target * al_prev - ag_prev)
        if change <= 0:
            return None
        return prev_close + change
    else:
        # цена должна упасть (negative change)
        # rs = (p-1)*ag / ((p-1)*al + drop)
        # drop = (p-1)*ag/rs_target - (p-1)*al
        if rs_target <= 0:
            return None
        drop = (period - 1) * (ag_prev / rs_target - al_prev)
        if drop <= 0:
            return None
        return prev_close - drop


# ============================================================================
# модели
# ============================================================================
@dataclass
class FillEvent:
    time: pd.Timestamp
    side: str       # "LONG" / "SHORT"
    kind: str       # "OPEN" (контракт добавлен) / "CLOSE_TP" (TP, вся позиция закрыта)
    price: float
    qty: float
    notional: float
    contracts_after: int
    avg_price_after: float
    pnl_realized: float = 0.0  # на CLOSE_TP — суммарный PnL по закрытию
    commission: float = 0.0


@dataclass
class CycleStats:
    """Цикл = от первого OPEN до CLOSE_TP. Если is_open=True — цикл не
    закрылся до конца данных (PnL не учитывается, но статистика по
    сумме/контрактам/времени учитывается)."""
    side: str
    open_time: Optional[pd.Timestamp] = None
    close_time: Optional[pd.Timestamp] = None
    n_contracts: int = 0           # количество добавлений до TP
    max_notional_usd: float = 0.0  # пиковая сумма позиции в долларах
    pnl_net: float = 0.0
    pnl_pct_of_peak: float = 0.0   # PnL / max_notional * 100
    is_open: bool = False          # True = ещё открыт на конце данных


@dataclass
class SideResult:
    side: str
    fills: List[FillEvent] = field(default_factory=list)
    cycles: List[CycleStats] = field(default_factory=list)


@dataclass
class BacktestResult:
    long: SideResult
    short: SideResult
    tf_signal_min: int = 0
    bars_processed: int = 0
    period_start: Optional[pd.Timestamp] = None
    period_end: Optional[pd.Timestamp] = None


# ============================================================================
# движок
# ============================================================================
def backtest_rsi(raw_1m: pd.DataFrame, cfg: Dict) -> BacktestResult:
    tf = int(cfg["tf_signal_min"])
    period = int(cfg["rsi_period"])
    rsi_top = float(cfg["rsi_top"])
    rsi_bot = float(cfg["rsi_bottom"])
    contract_usd = float(cfg["contract_usd"])
    tp_pct = float(cfg["tp_pct"])
    fee = float(cfg.get("commission", 0.0))
    max_contracts = int(cfg.get("max_contracts_per_side", 0) or 0)

    # обрезка
    raw = raw_1m.copy()
    raw["timestamp"] = pd.to_datetime(raw["timestamp"])
    raw = raw.sort_values("timestamp").reset_index(drop=True)
    if int(cfg.get("max_1m_bars", 0) or 0) > 0:
        raw = raw.tail(int(cfg["max_1m_bars"])).reset_index(drop=True)

    # Сборка TF
    df_tf = custom_TF_prepair(raw, tf).reset_index(drop=True)
    rsi_tf, ag_tf, al_tf = compute_rsi_wilder(df_tf["close"].values, period=period)

    res = BacktestResult(
        long=SideResult(side="LONG"),
        short=SideResult(side="SHORT"),
        tf_signal_min=tf,
    )

    # state по обеим сторонам
    long_state = {"contracts": 0, "total_qty": 0.0, "total_cost": 0.0,
                  "open_time": None, "max_notional": 0.0,
                  "filled_this_tf": False,
                  # equity tracking по floating
                  "realized_pnl": 0.0, "equity_peak": 0.0, "max_dd_usd": 0.0,
                  "max_floating_loss_usd": 0.0}
    short_state = {"contracts": 0, "total_qty": 0.0, "total_revenue": 0.0,
                   "open_time": None, "max_notional": 0.0,
                   "filled_this_tf": False,
                   "realized_pnl": 0.0, "equity_peak": 0.0, "max_dd_usd": 0.0,
                   "max_floating_loss_usd": 0.0}

    # быстрый доступ к 1m данным
    times_1m = raw["timestamp"].values
    open_1m  = raw["open"].values
    high_1m  = raw["high"].values
    low_1m   = raw["low"].values
    close_1m = raw["close"].values
    n_1m = len(raw)

    # Маппинг: для каждой 1m свечи знаем, какая TF-свеча активна сейчас.
    # TF-свеча активна с её tf_open до начала следующей. Для расчёта уровней
    # используется RSI/avg_gain/avg_loss с предыдущей закрытой TF-свечи.
    tf_starts = pd.to_datetime(df_tf["timestamp"]).values  # это open-time свечи
    n_tf = len(df_tf)
    if n_tf <= period + 1:
        return res

    # Для скорости: каждой 1m-свече присваиваем tf_idx через searchsorted
    tf_idx_for_1m = np.searchsorted(tf_starts, times_1m, side="right") - 1
    # tf_idx_for_1m[i] = индекс TF-свечи, в которую попадает 1m свеча i.
    # Если 1m-свеча раньше первой TF-свечи — будет -1, такие пропускаем.

    # Уровни для каждой TF-свечи (доступны начиная с TF i, где есть RSI[i-1])
    # Используется RSI на закрытии TF-свечи i-1 (т.е. предыдущей закрытой).
    p_short_arr = np.full(n_tf, np.nan)
    p_long_arr  = np.full(n_tf, np.nan)
    rsi_prev_arr = np.full(n_tf, np.nan)
    for i in range(period + 1, n_tf):
        ag = ag_tf[i - 1]; al = al_tf[i - 1]
        prev_close = df_tf["close"].iloc[i - 1]
        rsi_prev = rsi_tf[i - 1]
        if np.isnan(ag) or np.isnan(al) or np.isnan(rsi_prev):
            continue
        rsi_prev_arr[i] = rsi_prev
        # SHORT-лимит (sell): не ставим если RSI_prev уже >= rsi_top.
        # Дополнительно — лимит должен быть ВЫШЕ текущей цены (иначе это stop-market,
        # не лимит). Если получившийся p оказался ниже prev_close, пропускаем.
        if rsi_prev < rsi_top:
            p = price_for_target_rsi(rsi_top, prev_close, ag, al, period)
            if p is not None and p > prev_close:
                p_short_arr[i] = p
        # LONG-лимит (buy): не ставим если RSI_prev уже <= rsi_bot.
        # Лимит должен быть НИЖЕ текущей цены.
        if rsi_prev > rsi_bot:
            p = price_for_target_rsi(rsi_bot, prev_close, ag, al, period)
            if p is not None and p < prev_close:
                p_long_arr[i] = p

    last_tf_idx_seen = -1

    for k in range(n_1m):
        tf_idx = int(tf_idx_for_1m[k])
        if tf_idx < 0:
            continue
        # Если перешли на новую TF-свечу — сбрасываем filled_this_tf
        if tf_idx != last_tf_idx_seen:
            long_state["filled_this_tf"] = False
            short_state["filled_this_tf"] = False
            last_tf_idx_seen = tf_idx

        bar_open  = float(open_1m[k])
        bar_high  = float(high_1m[k])
        bar_low   = float(low_1m[k])
        bar_close = float(close_1m[k])
        bar_time  = pd.Timestamp(times_1m[k])

        p_short = p_short_arr[tf_idx]
        p_long  = p_long_arr[tf_idx]

        # === TP/SL ПРОВЕРЯЕМ ПЕРВЫМИ (до входов этой свечи) ===
        # Это устраняет lookahead: позиция, открытая на ЭТОЙ свече по
        # market/лимиту, не может закрыться по её же экстремуму (high/low
        # свечи входа произошли раньше цены входа). Свежая позиция начнёт
        # проверяться на TP только со следующей свечи → min длительность = 1 бар.
        # 3) Take-profit для LONG: high >= avg_buy * (1 + tp_pct)
        if long_state["contracts"] > 0:
            avg_buy = long_state["total_cost"] / long_state["total_qty"]
            tp_long = avg_buy * (1.0 + tp_pct)
            if bar_high >= tp_long:
                fill_price = tp_long
                # Закрываем всю позицию по tp_long
                qty = long_state["total_qty"]
                gross_revenue = qty * fill_price
                fee_out = gross_revenue * fee
                # Считаем все накопленные комиссии входов (приближённо)
                fee_in_total = long_state["contracts"] * contract_usd * fee
                pnl = gross_revenue - long_state["total_cost"] - fee_out - fee_in_total
                cycle = CycleStats(
                    side="LONG",
                    open_time=long_state["open_time"],
                    close_time=bar_time,
                    n_contracts=long_state["contracts"],
                    max_notional_usd=long_state["max_notional"],
                    pnl_net=pnl,
                    pnl_pct_of_peak=(pnl / long_state["max_notional"] * 100.0)
                                    if long_state["max_notional"] > 0 else 0.0,
                )
                res.long.cycles.append(cycle)
                res.long.fills.append(FillEvent(
                    time=bar_time, side="LONG", kind="CLOSE_TP",
                    price=fill_price, qty=qty, notional=gross_revenue,
                    contracts_after=0, avg_price_after=0.0,
                    pnl_realized=pnl, commission=fee_out))
                long_state["realized_pnl"] += pnl
                # сброс позиционной части (но НЕ realized/peak/dd)
                long_state.update({"contracts": 0, "total_qty": 0.0,
                                   "total_cost": 0.0, "open_time": None,
                                   "max_notional": 0.0})

        # 4) Take-profit для SHORT: low <= avg_sell * (1 - tp_pct)
        if short_state["contracts"] > 0:
            avg_sell = short_state["total_revenue"] / short_state["total_qty"]
            tp_short = avg_sell * (1.0 - tp_pct)
            if bar_low <= tp_short:
                fill_price = tp_short
                qty = short_state["total_qty"]
                gross_buyback = qty * fill_price
                fee_out = gross_buyback * fee
                fee_in_total = short_state["contracts"] * contract_usd * fee
                pnl = short_state["total_revenue"] - gross_buyback - fee_out - fee_in_total
                cycle = CycleStats(
                    side="SHORT",
                    open_time=short_state["open_time"],
                    close_time=bar_time,
                    n_contracts=short_state["contracts"],
                    max_notional_usd=short_state["max_notional"],
                    pnl_net=pnl,
                    pnl_pct_of_peak=(pnl / short_state["max_notional"] * 100.0)
                                    if short_state["max_notional"] > 0 else 0.0,
                )
                res.short.cycles.append(cycle)
                res.short.fills.append(FillEvent(
                    time=bar_time, side="SHORT", kind="CLOSE_TP",
                    price=fill_price, qty=qty, notional=gross_buyback,
                    contracts_after=0, avg_price_after=0.0,
                    pnl_realized=pnl, commission=fee_out))
                short_state["realized_pnl"] += pnl
                short_state.update({"contracts": 0, "total_qty": 0.0,
                                    "total_revenue": 0.0, "open_time": None,
                                    "max_notional": 0.0})


        # 0) MARKET ENTRY (первый контракт): пересчитываем RSI в реальном
        #    времени для current bar_close и сравниваем с порогами.
        #    Срабатывает только если позиция пустая (contracts == 0).
        if tf_idx >= period + 1:
            ag_p_rt = ag_tf[tf_idx - 1]
            al_p_rt = al_tf[tf_idx - 1]
            pc_rt   = df_tf["close"].iloc[tf_idx - 1]
            if not (np.isnan(ag_p_rt) or np.isnan(al_p_rt)):
                rt_rsi = realtime_rsi(bar_close, pc_rt, ag_p_rt, al_p_rt, period)
                # SHORT market entry — RSI достиг верхнего порога
                if short_state["contracts"] == 0 and rt_rsi >= rsi_top:
                    if max_contracts == 0 or short_state["contracts"] < max_contracts:
                        fp = bar_close
                        qty = contract_usd / fp
                        short_state["contracts"] = 1
                        short_state["total_qty"] = qty
                        short_state["total_revenue"] = contract_usd
                        short_state["open_time"] = bar_time
                        notional = short_state["contracts"] * contract_usd
                        if notional > short_state["max_notional"]:
                            short_state["max_notional"] = notional
                        avg_sell = short_state["total_revenue"] / short_state["total_qty"]
                        fee_in = contract_usd * fee
                        res.short.fills.append(FillEvent(
                            time=bar_time, side="SHORT", kind="OPEN",
                            price=fp, qty=qty, notional=contract_usd,
                            contracts_after=short_state["contracts"],
                            avg_price_after=avg_sell, commission=fee_in))
                        short_state["filled_this_tf"] = True  # чтобы лимит не сработал в эту же TF
                # LONG market entry — RSI достиг нижнего порога
                if long_state["contracts"] == 0 and rt_rsi <= rsi_bot:
                    if max_contracts == 0 or long_state["contracts"] < max_contracts:
                        fp = bar_close
                        qty = contract_usd / fp
                        long_state["contracts"] = 1
                        long_state["total_qty"] = qty
                        long_state["total_cost"] = contract_usd
                        long_state["open_time"] = bar_time
                        notional = long_state["contracts"] * contract_usd
                        if notional > long_state["max_notional"]:
                            long_state["max_notional"] = notional
                        avg_buy = long_state["total_cost"] / long_state["total_qty"]
                        fee_in = contract_usd * fee
                        res.long.fills.append(FillEvent(
                            time=bar_time, side="LONG", kind="OPEN",
                            price=fp, qty=qty, notional=contract_usd,
                            contracts_after=long_state["contracts"],
                            avg_price_after=avg_buy, commission=fee_in))
                        long_state["filled_this_tf"] = True

        # 1) проверка SHORT-fill (sell-limit на P_short, активируется когда high >= p_short)
        # Лимит только для ADD (когда позиция уже открыта). Первый вход — market.
        if (short_state["contracts"] > 0
            and not short_state["filled_this_tf"]
            and not np.isnan(p_short)):
            if bar_high >= p_short and bar_open <= p_short:
                # лимит активирован — SELL по p_short
                if max_contracts == 0 or short_state["contracts"] < max_contracts:
                    qty = contract_usd / p_short
                    short_state["contracts"] += 1
                    short_state["total_qty"] += qty
                    short_state["total_revenue"] += contract_usd
                    if short_state["open_time"] is None:
                        short_state["open_time"] = bar_time
                    notional = short_state["contracts"] * contract_usd
                    if notional > short_state["max_notional"]:
                        short_state["max_notional"] = notional
                    avg_sell = short_state["total_revenue"] / short_state["total_qty"]
                    fee_in = contract_usd * fee
                    res.short.fills.append(FillEvent(
                        time=bar_time, side="SHORT", kind="OPEN",
                        price=p_short, qty=qty, notional=contract_usd,
                        contracts_after=short_state["contracts"],
                        avg_price_after=avg_sell, commission=fee_in))
                short_state["filled_this_tf"] = True
            elif bar_open > p_short:
                # цена открылась уже выше уровня — fill по open
                if max_contracts == 0 or short_state["contracts"] < max_contracts:
                    fill_price = bar_open
                    qty = contract_usd / fill_price
                    short_state["contracts"] += 1
                    short_state["total_qty"] += qty
                    short_state["total_revenue"] += contract_usd
                    if short_state["open_time"] is None:
                        short_state["open_time"] = bar_time
                    notional = short_state["contracts"] * contract_usd
                    if notional > short_state["max_notional"]:
                        short_state["max_notional"] = notional
                    avg_sell = short_state["total_revenue"] / short_state["total_qty"]
                    fee_in = contract_usd * fee
                    res.short.fills.append(FillEvent(
                        time=bar_time, side="SHORT", kind="OPEN",
                        price=fill_price, qty=qty, notional=contract_usd,
                        contracts_after=short_state["contracts"],
                        avg_price_after=avg_sell, commission=fee_in))
                short_state["filled_this_tf"] = True

        # 2) проверка LONG-fill (buy-limit на p_long, активируется когда low <= p_long)
        # Лимит только для ADD (когда позиция уже открыта).
        if (long_state["contracts"] > 0
            and not long_state["filled_this_tf"]
            and not np.isnan(p_long)):
            if bar_low <= p_long and bar_open >= p_long:
                if max_contracts == 0 or long_state["contracts"] < max_contracts:
                    qty = contract_usd / p_long
                    long_state["contracts"] += 1
                    long_state["total_qty"] += qty
                    long_state["total_cost"] += contract_usd
                    if long_state["open_time"] is None:
                        long_state["open_time"] = bar_time
                    notional = long_state["contracts"] * contract_usd
                    if notional > long_state["max_notional"]:
                        long_state["max_notional"] = notional
                    avg_buy = long_state["total_cost"] / long_state["total_qty"]
                    fee_in = contract_usd * fee
                    res.long.fills.append(FillEvent(
                        time=bar_time, side="LONG", kind="OPEN",
                        price=p_long, qty=qty, notional=contract_usd,
                        contracts_after=long_state["contracts"],
                        avg_price_after=avg_buy, commission=fee_in))
                long_state["filled_this_tf"] = True
            elif bar_open < p_long:
                if max_contracts == 0 or long_state["contracts"] < max_contracts:
                    fill_price = bar_open
                    qty = contract_usd / fill_price
                    long_state["contracts"] += 1
                    long_state["total_qty"] += qty
                    long_state["total_cost"] += contract_usd
                    if long_state["open_time"] is None:
                        long_state["open_time"] = bar_time
                    notional = long_state["contracts"] * contract_usd
                    if notional > long_state["max_notional"]:
                        long_state["max_notional"] = notional
                    avg_buy = long_state["total_cost"] / long_state["total_qty"]
                    fee_in = contract_usd * fee
                    res.long.fills.append(FillEvent(
                        time=bar_time, side="LONG", kind="OPEN",
                        price=fill_price, qty=qty, notional=contract_usd,
                        contracts_after=long_state["contracts"],
                        avg_price_after=avg_buy, commission=fee_in))
                long_state["filled_this_tf"] = True

        # Floating equity tracking ---------------------------------------
        # LONG: unrealized = qty*price - total_cost, для просадки берём low
        if long_state["contracts"] > 0:
            floating_low = long_state["total_qty"] * bar_low - long_state["total_cost"]
            equity_low = long_state["realized_pnl"] + floating_low
            if floating_low < long_state["max_floating_loss_usd"]:
                long_state["max_floating_loss_usd"] = floating_low
        else:
            equity_low = long_state["realized_pnl"]
        if equity_low > long_state["equity_peak"]:
            long_state["equity_peak"] = equity_low
        dd = long_state["equity_peak"] - equity_low
        if dd > long_state["max_dd_usd"]:
            long_state["max_dd_usd"] = dd

        # SHORT: unrealized = total_revenue - qty*price, для просадки берём high
        if short_state["contracts"] > 0:
            floating_low = short_state["total_revenue"] - short_state["total_qty"] * bar_high
            equity_low = short_state["realized_pnl"] + floating_low
            if floating_low < short_state["max_floating_loss_usd"]:
                short_state["max_floating_loss_usd"] = floating_low
        else:
            equity_low = short_state["realized_pnl"]
        if equity_low > short_state["equity_peak"]:
            short_state["equity_peak"] = equity_low
        dd = short_state["equity_peak"] - equity_low
        if dd > short_state["max_dd_usd"]:
            short_state["max_dd_usd"] = dd

        res.bars_processed += 1

    # Если на конце данных есть открытая позиция — добавляем её как
    # «незакрытый» цикл. PnL не учитываем, но max_contracts / max_notional /
    # duration попадут в статистику.
    last_time = pd.Timestamp(times_1m[-1]) if n_1m > 0 else None
    if long_state["contracts"] > 0:
        res.long.cycles.append(CycleStats(
            side="LONG",
            open_time=long_state["open_time"],
            close_time=last_time,
            n_contracts=long_state["contracts"],
            max_notional_usd=long_state["max_notional"],
            pnl_net=0.0,
            pnl_pct_of_peak=0.0,
            is_open=True,
        ))
    if short_state["contracts"] > 0:
        res.short.cycles.append(CycleStats(
            side="SHORT",
            open_time=short_state["open_time"],
            close_time=last_time,
            n_contracts=short_state["contracts"],
            max_notional_usd=short_state["max_notional"],
            pnl_net=0.0,
            pnl_pct_of_peak=0.0,
            is_open=True,
        ))

    # Сохраняем итоговые equity-метрики на res (через атрибуты sidres-обектов)
    res.long._dd_info = {
        "max_dd_usd": long_state["max_dd_usd"],
        "max_floating_loss_usd": -long_state["max_floating_loss_usd"],
        "realized_pnl": long_state["realized_pnl"],
    }
    res.short._dd_info = {
        "max_dd_usd": short_state["max_dd_usd"],
        "max_floating_loss_usd": -short_state["max_floating_loss_usd"],
        "realized_pnl": short_state["realized_pnl"],
    }
    # Период данных — нужен для time_in_market и экстраполяции
    if n_1m > 0:
        res.period_start = pd.Timestamp(times_1m[0])
        res.period_end = pd.Timestamp(times_1m[-1])
    return res


# ============================================================================
# статистика
# ============================================================================
def side_summary(side: SideResult, cfg: Dict,
                 period_hours: float = 0.0) -> Dict:
    """period_hours — общее время данных в часах. Нужно для экстраполяции."""
    cycles = side.cycles
    n_cycles = len(cycles)
    closed_cycles = [c for c in cycles if not c.is_open]
    open_cycles = [c for c in cycles if c.is_open]
    n_closed = len(closed_cycles)
    has_open = len(open_cycles) > 0

    dd_info = getattr(side, "_dd_info", None) or {}
    max_dd_usd = float(dd_info.get("max_dd_usd", 0.0))
    max_float_loss = float(dd_info.get("max_floating_loss_usd", 0.0))

    if n_cycles == 0:
        return {
            "side": side.side,
            "cycles_completed": 0,
            "cycles_total": 0,
            "open_cycle_at_end": False,
            "fills_total": len(side.fills),
            "max_contracts_in_cycle": 0,
            "max_notional_in_cycle": 0.0,
            "max_trade_duration_hours": 0.0,
            "avg_trade_duration_hours": 0.0,
            "pnl_total": 0.0,
            "pnl_pct_of_max_notional": 0.0,
            "max_drawdown_usd": round(max_dd_usd, 6),
            "max_drawdown_pct": 0.0,
            "max_floating_loss_usd": round(max_float_loss, 6),
            "active_hours_realized": 0.0,
            "active_hours_total": 0.0,
            "time_in_market_pct": 0.0,
            "period_hours": round(period_hours, 4),
            "pnl_per_hour_usd": 0.0,
            "annual_pnl_pct_extrap": 0.0,
        }

    pnl_total = sum(c.pnl_net for c in closed_cycles)
    # max берётся по ВСЕМ циклам (включая открытый — он часть истории)
    max_contracts = max(c.n_contracts for c in cycles)
    max_notional = max(c.max_notional_usd for c in cycles)

    # длительности по всем циклам (есть close_time у всех — у open cycle = last_time)
    durations_all = [(c.close_time - c.open_time) for c in cycles
                     if c.close_time is not None and c.open_time is not None]
    durations_realized = [(c.close_time - c.open_time) for c in closed_cycles
                          if c.close_time is not None and c.open_time is not None]
    if durations_all:
        max_dur_h = max(d.total_seconds() for d in durations_all) / 3600.0
        avg_dur_h = (sum(d.total_seconds() for d in durations_all)
                     / len(durations_all)) / 3600.0
        active_hours_total = sum(d.total_seconds() for d in durations_all) / 3600.0
    else:
        max_dur_h = avg_dur_h = active_hours_total = 0.0

    active_hours_realized = (sum(d.total_seconds() for d in durations_realized) / 3600.0
                             if durations_realized else 0.0)

    pnl_pct = (pnl_total / max_notional * 100.0) if max_notional > 0 else 0.0
    max_dd_pct = (max_dd_usd / max_notional * 100.0) if max_notional > 0 else 0.0

    # Экстраполяция: pnl на час реализованных сделок * 8760 / max_notional * 100
    # Логика: если бы стратегия была загружена 100% времени (на других монетах
    # параллельно), эта метрика показывает сколько % годовых она бы дала.
    if active_hours_realized > 0:
        pnl_per_hour = pnl_total / active_hours_realized
    else:
        pnl_per_hour = 0.0
    annual_pnl_usd = pnl_per_hour * 8760.0
    annual_pnl_pct = (annual_pnl_usd / max_notional * 100.0) if max_notional > 0 else 0.0

    time_in_market_pct = (active_hours_total / period_hours * 100.0
                          if period_hours > 0 else 0.0)

    return {
        "side": side.side,
        "cycles_completed": n_closed,
        "cycles_total": n_cycles,
        "open_cycle_at_end": has_open,
        "fills_total": len(side.fills),
        "max_contracts_in_cycle": max_contracts,
        "max_notional_in_cycle": round(max_notional, 6),
        "max_trade_duration_hours": round(max_dur_h, 4),
        "avg_trade_duration_hours": round(avg_dur_h, 4),
        "pnl_total": round(pnl_total, 6),
        "pnl_pct_of_max_notional": round(pnl_pct, 4),
        "max_drawdown_usd": round(max_dd_usd, 6),
        "max_drawdown_pct": round(max_dd_pct, 4),
        "max_floating_loss_usd": round(max_float_loss, 6),
        "active_hours_realized": round(active_hours_realized, 4),
        "active_hours_total": round(active_hours_total, 4),
        "time_in_market_pct": round(time_in_market_pct, 4),
        "period_hours": round(period_hours, 4),
        "pnl_per_hour_usd": round(pnl_per_hour, 6),
        "annual_pnl_pct_extrap": round(annual_pnl_pct, 4),
    }


def fills_to_df(fills: List[FillEvent]) -> pd.DataFrame:
    return pd.DataFrame([{
        "time": f.time, "side": f.side, "kind": f.kind,
        "price": f.price, "qty": f.qty, "notional": f.notional,
        "contracts_after": f.contracts_after,
        "avg_price_after": f.avg_price_after,
        "pnl_realized": f.pnl_realized, "commission": f.commission,
    } for f in fills])


def cycles_to_df(cycles: List[CycleStats]) -> pd.DataFrame:
    return pd.DataFrame([{
        "side": c.side,
        "open_time": c.open_time, "close_time": c.close_time,
        "duration": (c.close_time - c.open_time) if (c.close_time and c.open_time) else None,
        "n_contracts": c.n_contracts,
        "max_notional_usd": c.max_notional_usd,
        "pnl_net": c.pnl_net,
        "pnl_pct_of_peak": c.pnl_pct_of_peak,
        "is_open": c.is_open,
    } for c in cycles])


def write_excel(res: BacktestResult, cfg: Dict):
    from openpyxl.styles import Font, PatternFill
    if res.period_start is not None and res.period_end is not None:
        period_h = (res.period_end - res.period_start).total_seconds() / 3600.0
    else:
        period_h = 0.0
    summaries = [
        side_summary(res.long,  cfg, period_hours=period_h),
        side_summary(res.short, cfg, period_hours=period_h),
    ]
    out_path = cfg["out_xlsx"]
    with pd.ExcelWriter(out_path, engine="openpyxl") as xw:
        # summary
        df_sum = pd.DataFrame(summaries)
        df_sum.to_excel(xw, sheet_name="summary", index=False)
        ws = xw.sheets["summary"]
        for c_idx in range(1, len(df_sum.columns) + 1):
            ws.cell(row=1, column=c_idx).font = Font(bold=True)
            ws.cell(row=1, column=c_idx).fill = PatternFill("solid", fgColor="E2EFDA")
            ws.column_dimensions[ws.cell(row=1, column=c_idx).column_letter].width = 22

        # config-лист
        cfg_df = pd.DataFrame([(k, str(v)) for k, v in cfg.items()
                               if k not in ("csv_path", "out_xlsx")],
                              columns=["param", "value"])
        cfg_df.to_excel(xw, sheet_name="config", index=False)

        # циклы long / short
        for side_res in (res.long, res.short):
            df = cycles_to_df(side_res.cycles)
            df.to_excel(xw, sheet_name=f"cycles_{side_res.side}", index=False)
            ws = xw.sheets[f"cycles_{side_res.side}"]
            for c_idx in range(1, max(2, len(df.columns)) + 1):
                ws.cell(row=1, column=c_idx).font = Font(bold=True)
                ws.cell(row=1, column=c_idx).fill = PatternFill("solid", fgColor="D5E8F0")
                ws.column_dimensions[ws.cell(row=1, column=c_idx).column_letter].width = 22

        # fills long / short (могут быть большие — пишем как есть)
        for side_res in (res.long, res.short):
            df = fills_to_df(side_res.fills)
            df.to_excel(xw, sheet_name=f"fills_{side_res.side}", index=False)
            ws = xw.sheets[f"fills_{side_res.side}"]
            for c_idx in range(1, max(2, len(df.columns)) + 1):
                ws.cell(row=1, column=c_idx).font = Font(bold=True)
                ws.cell(row=1, column=c_idx).fill = PatternFill("solid", fgColor="FCE4D6")
                ws.column_dimensions[ws.cell(row=1, column=c_idx).column_letter].width = 18


# ============================================================================
# main
# ============================================================================
def main(cfg: Dict = CONFIG):
    print(f"[RSI-arb] CSV: {cfg['csv_path']}")
    if not os.path.exists(cfg["csv_path"]):
        raise FileNotFoundError(cfg["csv_path"])
    t0 = time.time()
    raw = pd.read_csv(cfg["csv_path"])
    print(f"  записей: {len(raw):,}, период {raw['timestamp'].min()} .. {raw['timestamp'].max()}")
    print(f"  signal TF = {cfg['tf_signal_min']} мин, RSI={cfg['rsi_period']} "
          f"({cfg['rsi_bottom']}..{cfg['rsi_top']}), "
          f"contract=${cfg['contract_usd']}, TP={cfg['tp_pct']*100:.2f}%")
    res = backtest_rsi(raw, cfg)
    if res.period_start is not None and res.period_end is not None:
        period_h = (res.period_end - res.period_start).total_seconds() / 3600.0
    else:
        period_h = 0.0
    summ = [side_summary(res.long, cfg, period_hours=period_h),
            side_summary(res.short, cfg, period_hours=period_h)]
    for s in summ:
        print(f"\n=== {s['side']} ===")
        for k, v in s.items():
            if k == "side": continue
            print(f"  {k}: {v}")
    print(f"\nЗаписываю отчёт: {cfg['out_xlsx']}")
    write_excel(res, cfg)
    print(f"Готово. Время: {time.time() - t0:.1f} сек.")


if __name__ == "__main__":
    main()
