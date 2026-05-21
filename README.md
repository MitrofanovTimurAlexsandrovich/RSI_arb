# RSI Arbitrage / DCA backtest

Бэктест стратегии накопления позиции по уровням RSI.

## Идея
- На начале каждой свечи signal-таймфрейма (по умолчанию 15m) считается:
  - `P_short` — цена, при достижении которой RSI ровно 70 (лимит на SELL)
  - `P_long`  — цена, при которой RSI ровно 30 (лимит на BUY)
- Если RSI уже ≥ 70 — `P_short` не выставляется. Если ≤ 30 — `P_long` не выставляется.
- На каждый уровень вешается лимит-ордер размером `contract_usd` (по умолчанию $6).
- В течение TF-свечи лимит может сработать максимум 1 раз (одно касание = 1 контракт).
- TP на каждой стороне = средняя цена входа ± `tp_pct`:
  - LONG: `TP = avg_buy * (1 + tp_pct)` — закрытие всей лонг-позиции
  - SHORT: `TP = avg_sell * (1 - tp_pct)` — закрытие всей шорт-позиции
- TP пересчитывается при каждом новом исполнении.
- Long и Short полностью независимы; статистика для них считается отдельно.

## Формула обратного RSI
RSI Wilder: `RSI = 100 - 100/(1 + RS)`, где `RS = avg_gain / avg_loss`.
При смене цены на новой свече:
- `change > 0`: `avg_gain_new = ((p-1)·ag + change)/p`, `avg_loss_new = (p-1)·al/p`
- `change < 0`: `avg_loss_new = ((p-1)·al - change)/p`, `avg_gain_new = (p-1)·ag/p`

Для target ≥ 50 (рост к 70): `change = (p-1) · (rs_target · al - ag)`.
Для target < 50 (падение к 30): `drop = (p-1) · (ag/rs_target - al)`.
`rs_target = target_rsi / (100 - target_rsi)`.

Если получается отрицательный change/drop — значит уровень недостижим в одной свече
по правилам Wilder (надо менять направление цены), и лимит не выставляется.

## Параметры (CONFIG)
| Поле | По умолчанию | Что |
|---|---|---|
| `csv_path` | путь к CSV | 1-минутные свечи `timestamp,open,high,low,close,volume,turnover` |
| `tf_signal_min` | 15 | ТФ для расчёта RSI и уровней |
| `rsi_period` | 14 | период Wilder RSI |
| `rsi_top` / `rsi_bottom` | 70 / 30 | пороги для лимитов |
| `contract_usd` | 6.0 | размер 1 контракта в долларах |
| `tp_pct` | 0.01 | take-profit в долях от средней цены входа (1%) |
| `max_contracts_per_side` | 0 | 0 = без ограничения |
| `commission` | 0.0018 | комиссия за вход/выход (0.18%) |
| `max_1m_bars` | 0 | 0 = весь CSV; иначе обрезать до последних N |

## Метрики (на каждую сторону отдельно)
- `cycles_completed` — количество завершённых циклов (накопление → TP)
- `fills_total` — общее количество fill-событий (включая закрытия)
- `max_contracts_in_cycle` — максимум одновременных контрактов в одном цикле
- `max_notional_in_cycle` — максимум $$ в позиции в одном цикле
- `max_trade_duration` / `avg_trade_duration` — длительность цикла
- `pnl_total` — суммарный реализованный PnL по всем циклам (USD)
- `pnl_pct_of_max_notional` — PnL в % от наибольшей суммы в сделке
- `max_drawdown_usd` / `max_drawdown_pct` — настоящий MaxDD по equity-кривой
  (`realized + floating`), проверяется на каждом 1m баре по low/high.
  В % считается от max_notional.
- `max_floating_loss_usd` — наибольшая плавающая просадка (только unrealized)

## Excel-отчёт
- `summary` — итог по long и short
- `config` — все параметры прогона
- `cycles_LONG` / `cycles_SHORT` — журнал циклов (open_time, close_time,
  duration, n_contracts, max_notional, pnl)
- `fills_LONG` / `fills_SHORT` — каждое отдельное исполнение
  (OPEN при добавлении контракта, CLOSE_TP при срабатывании TP)

## Запуск
1. Положи 1-минутный CSV в эту папку (`BYBIT_DOGEUSDT_SPOT_2021_2026.csv`
   или другой) и пропиши путь в `CONFIG["csv_path"]`.
2. Поправь `tf_signal_min`, `tp_pct`, `contract_usd` под нужный сценарий.
3. `python rsi_arbitrage.py` → отчёт в `rsi_arbitrage_report.xlsx`.

## Замечания
- Стратегия не имеет SL — позиция накапливается до TP. Это значит max_notional
  может расти неограниченно при сильном направленном движении. Для контроля
  риска используйте `max_contracts_per_side`.
- Если в момент истечения данных есть открытая позиция, её PnL **не** включается
  в `pnl_total` (мы фиксируем только закрытые TP-циклы).
- Симуляция использует high/low 1m свечей: лимит срабатывает при касании,
  TP — при касании в обратную сторону. Внутри одной 1m свечи последовательность
  «fill → TP» проверяется в одном проходе, поэтому возможно срабатывание
  fill и TP в одной минуте.
