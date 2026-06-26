#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import argparse
import json
import math
import os
import warnings
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import backtrader as bt
import numpy as np
import pandas as pd

try:
    import optuna
except Exception as exc:  # pragma: no cover
    optuna = None

try:
    from numba import njit
except Exception:  # pragma: no cover
    def njit(*args, **kwargs):
        def wrapper(func):
            return func
        return wrapper

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt


# =========================
# 默认参数
# =========================

DEFAULT_ETF_CODE = "511090"
DEFAULT_DATA_DIR = "/data/hxf/bigmodel/my_agent_team/new/test/merged_data"
DEFAULT_FUTURES_FILE = (
    "/data/hxf/bigmodel/my_agent_team/new/test/"
    "╣·╒о╞┌╗ї║╧╘╝╩¤╛▌/┐ь╒╒/30─ъTL║╧╘╝/TL_main_snapshot.csv"
)

DEFAULT_CASH = 10_000_000.0
DEFAULT_MAX_FUTURES_POSITION = 8

# 每 1 单位价差对应的收益金额。具体需要按 ETF 数量和期货乘数校准。
DEFAULT_SPREAD_MULTIPLIER = 10_000.0


# =========================
# numba 加速函数
# =========================

@njit(cache=True)
def nb_clean_price(close_arr: np.ndarray, last_arr: np.ndarray) -> np.ndarray:
    """
    用 last 修正 close 中的 0/NaN。
    """
    n = close_arr.shape[0]
    out = np.empty(n, dtype=np.float64)

    for i in range(n):
        c = close_arr[i]
        l = last_arr[i]

        if np.isnan(c) or c <= 0:
            if not np.isnan(l) and l > 0:
                out[i] = l
            else:
                out[i] = np.nan
        else:
            out[i] = c

    return out


@njit(cache=True)
def nb_calc_spread(etf_close: np.ndarray, futures_close: np.ndarray) -> np.ndarray:
    """
    价差 = ETF价格 - 期货价格
    """
    n = etf_close.shape[0]
    out = np.empty(n, dtype=np.float64)

    for i in range(n):
        if np.isnan(etf_close[i]) or np.isnan(futures_close[i]):
            out[i] = np.nan
        else:
            out[i] = etf_close[i] - futures_close[i]

    return out


@njit(cache=True)
def nb_rolling_zscore(spread: np.ndarray, window: int) -> np.ndarray:
    """
    预计算滚动 z-score。
    策略中也会动态计算，本函数用于敏感性分析/调试快速预览。
    """
    n = spread.shape[0]
    out = np.empty(n, dtype=np.float64)

    for i in range(n):
        out[i] = np.nan

    if window <= 1 or n < window:
        return out

    for i in range(window - 1, n):
        total = 0.0
        total2 = 0.0
        count = 0

        for j in range(i - window + 1, i + 1):
            v = spread[j]
            if not np.isnan(v):
                total += v
                total2 += v * v
                count += 1

        if count < max(5, window // 3):
            continue

        mean = total / count
        var = total2 / count - mean * mean

        if var <= 1e-12:
            out[i] = 0.0
        else:
            out[i] = (spread[i] - mean) / math.sqrt(var)

    return out


# =========================
# 数据读取与准备
# =========================

def _normalize_columns(df: pd.DataFrame) -> pd.DataFrame:
    """
    将字段名统一为小写，去除空格。
    """
    df = df.copy()
    df.columns = [str(c).strip().lower() for c in df.columns]
    return df


def _find_col(columns: Iterable[str], candidates: Iterable[str]) -> Optional[str]:
    cols = list(columns)
    for cand in candidates:
        cand_lower = cand.lower()
        for col in cols:
            if col == cand_lower:
                return col
    for cand in candidates:
        cand_lower = cand.lower()
        for col in cols:
            if cand_lower in col:
                return col
    return None


def _fast_read_csv(path: str, required_cols: Optional[List[str]] = None) -> pd.DataFrame:
    """
    尽量用较快方式读取 CSV。
    真正的数据清洗与价差计算交给 numba。
    """
    if not os.path.exists(path):
        raise FileNotFoundError(path)

    read_kwargs: Dict[str, Any] = {
        "low_memory": False,
        "memory_map": True,
    }

    try:
        return pd.read_csv(path, **read_kwargs)
    except UnicodeDecodeError:
        for enc in ["utf-8-sig", "gbk", "gb18030"]:
            try:
                return pd.read_csv(path, encoding=enc, **read_kwargs)
            except Exception:
                continue
        raise


def _standardize_market_df(df: pd.DataFrame, source_name: str) -> pd.DataFrame:
    """
    标准化行情字段：
    datetime, close, last, volume
    """
    df = _normalize_columns(df)

    time_col = _find_col(df.columns, ["trade_time", "datetime", "date_time", "time", "timestamp", "时间", "交易时间"])
    close_col = _find_col(df.columns, ["close", "收盘价", "close_price", "last_price"])
    last_col = _find_col(df.columns, ["last", "last_price", "最新价", "最新成交价", "price"])
    volume_col = _find_col(df.columns, ["volume", "vol", "成交量"])

    if time_col is None:
        raise ValueError(f"{source_name} 缺少时间字段，现有字段：{list(df.columns)}")

    if close_col is None and last_col is None:
        raise ValueError(f"{source_name} 缺少 close/last 价格字段，现有字段：{list(df.columns)}")

    out = pd.DataFrame()
    out["trade_time"] = pd.to_datetime(df[time_col], errors="coerce")

    if close_col is not None:
        out["close"] = pd.to_numeric(df[close_col], errors="coerce")
    else:
        out["close"] = np.nan

    if last_col is not None:
        out["last"] = pd.to_numeric(df[last_col], errors="coerce")
    else:
        out["last"] = out["close"]

    if volume_col is not None:
        out["volume"] = pd.to_numeric(df[volume_col], errors="coerce").fillna(0.0)
    else:
        out["volume"] = 0.0

    close_np = out["close"].to_numpy(dtype=np.float64)
    last_np = out["last"].to_numpy(dtype=np.float64)
    out["price"] = nb_clean_price(close_np, last_np)

    out = out.dropna(subset=["trade_time", "price"])
    out = out.sort_values("trade_time")
    out = out.drop_duplicates(subset=["trade_time"], keep="last")
    out = out.reset_index(drop=True)

    return out[["trade_time", "price", "volume"]]


def load_etf_data(etf_code: str, data_dir: str) -> pd.DataFrame:
    """
    读取任务 1 生成的 ETF 数据。
    默认匹配：
    - {code}*_merged.csv
    - 文件名中包含 code 的 csv
    """
    p = Path(data_dir)
    if not p.exists():
        raise FileNotFoundError(f"ETF 数据目录不存在: {data_dir}")

    files = []
    for f in p.rglob("*.csv"):
        name = f.name
        if name.startswith(etf_code) and name.endswith("_merged.csv"):
            files.append(str(f))
        elif etf_code in name and "merged" in name:
            files.append(str(f))

    if not files:
        for f in p.rglob("*.csv"):
            if etf_code in f.name:
                files.append(str(f))

    if not files:
        raise FileNotFoundError(f"未在 {data_dir} 下找到 ETF {etf_code} 的 CSV 文件")

    dfs = []
    for file in sorted(files):
        raw = _fast_read_csv(file)
        df = _standardize_market_df(raw, f"ETF {file}")
        dfs.append(df)

    out = pd.concat(dfs, ignore_index=True)
    out = out.sort_values("trade_time")
    out = out.drop_duplicates(subset=["trade_time"], keep="last")
    out = out.reset_index(drop=True)

    return out


def load_futures_data(futures_file: str) -> pd.DataFrame:
    raw = _fast_read_csv(futures_file)
    return _standardize_market_df(raw, f"期货 {futures_file}")


def prepare_spread_data(
    etf_df: pd.DataFrame,
    futures_df: pd.DataFrame,
    merge_tolerance: Optional[str] = None,
) -> pd.DataFrame:
    """
    合并 ETF 与期货数据，并计算价差。
    """
    etf = etf_df.rename(columns={"price": "etf_close", "volume": "etf_volume"}).copy()
    fut = futures_df.rename(columns={"price": "futures_close", "volume": "futures_volume"}).copy()

    tolerance = pd.Timedelta(merge_tolerance) if merge_tolerance else None

    merged = pd.merge_asof(
        etf.sort_values("trade_time"),
        fut.sort_values("trade_time"),
        on="trade_time",
        direction="nearest",
        tolerance=tolerance,
    )

    merged = merged.dropna(subset=["etf_close", "futures_close"]).reset_index(drop=True)

    etf_np = merged["etf_close"].to_numpy(dtype=np.float64)
    fut_np = merged["futures_close"].to_numpy(dtype=np.float64)
    merged["spread"] = nb_calc_spread(etf_np, fut_np)

    merged = merged.dropna(subset=["spread"]).reset_index(drop=True)

    # backtrader PandasData 需要 OHLC
    merged["open"] = merged["spread"]
    merged["high"] = merged["spread"]
    merged["low"] = merged["spread"]
    merged["close"] = merged["spread"]
    merged["volume"] = merged.get("etf_volume", 0.0)
    merged["openinterest"] = 0.0

    return merged[
        [
            "trade_time",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "openinterest",
            "etf_close",
            "futures_close",
            "spread",
        ]
    ]


# =========================
# backtrader 数据 Feed
# =========================

class SpreadPandasData(bt.feeds.PandasData):
    """
    单一数据源中包含 ETF、期货与 spread。
    """
    lines = ("etf_close", "futures_close", "spread",)
    params = (
        ("datetime", None),
        ("open", "open"),
        ("high", "high"),
        ("low", "low"),
        ("close", "close"),
        ("volume", "volume"),
        ("openinterest", "openinterest"),
        ("etf_close", "etf_close"),
        ("futures_close", "futures_close"),
        ("spread", "spread"),
    )


# =========================
# 回测策略
# =========================

@dataclass
class TradeRecord:
    entry_time: str
    exit_time: str
    direction: int
    size: int
    entry_spread: float
    exit_spread: float
    pnl: float
    reason: str


class PairsTradingStrategy(bt.Strategy):
    params = (
        ("entry_threshold", 2.0),
        ("exit_threshold", 0.5),
        ("rolling_window", 240),
        ("max_futures_position", DEFAULT_MAX_FUTURES_POSITION),
        ("max_trade_loss", 20_000.0),
        ("daily_max_loss", 50_000.0),
        ("spread_multiplier", DEFAULT_SPREAD_MULTIPLIER),
        ("initial_cash", DEFAULT_CASH),
        ("printlog", False),
    )

    def __init__(self):
        self.spreads: List[float] = []
        self.zscores: List[float] = []
        self.position_history: List[int] = []
        self.equity_curve: List[Dict[str, Any]] = []
        self.daily_risk_log: List[Dict[str, Any]] = []

        self.position_units = 0
        self.entry_spread: Optional[float] = None
        self.entry_time: Optional[pd.Timestamp] = None

        self.realized_pnl = 0.0
        self.trade_records: List[TradeRecord] = []

        self.current_day = None
        self.day_start_equity = float(self.p.initial_cash)
        self.daily_stopped = False

        self.total_trade_actions = 0

    def log(self, txt: str):
        if self.p.printlog:
            dt = self.data.datetime.datetime(0)
            print(f"[{dt}] {txt}")

    def _now(self) -> pd.Timestamp:
        return pd.Timestamp(self.data.datetime.datetime(0))

    def _spread(self) -> float:
        return float(self.data.spread[0])

    def _unrealized_pnl(self, spread: Optional[float] = None) -> float:
        if self.position_units == 0 or self.entry_spread is None:
            return 0.0

        if spread is None:
            spread = self._spread()

        return (
            (spread - self.entry_spread)
            * self.position_units
            * float(self.p.spread_multiplier)
        )

    def _equity(self, spread: Optional[float] = None) -> float:
        return float(self.p.initial_cash) + self.realized_pnl + self._unrealized_pnl(spread)

    def _calc_zscore(self) -> float:
        window = int(self.p.rolling_window)

        if len(self.spreads) < max(20, window):
            return 0.0

        arr = np.asarray(self.spreads[-window:], dtype=np.float64)
        mean = float(np.nanmean(arr))
        std = float(np.nanstd(arr))

        if not np.isfinite(std) or std <= 1e-12:
            return 0.0

        return (arr[-1] - mean) / std

    def _reset_daily_if_needed(self):
        now = self._now()
        day = now.date()

        if self.current_day is None:
            self.current_day = day
            self.day_start_equity = self._equity()
            self.daily_stopped = False
            return

        if day != self.current_day:
            self.current_day = day
            self.day_start_equity = self._equity()
            self.daily_stopped = False

    def _close_position(self, reason: str):
        if self.position_units == 0 or self.entry_spread is None:
            return

        now = self._now()
        exit_spread = self._spread()
        pnl = self._unrealized_pnl(exit_spread)

        self.realized_pnl += pnl

        self.trade_records.append(
            TradeRecord(
                entry_time=str(self.entry_time),
                exit_time=str(now),
                direction=int(np.sign(self.position_units)),
                size=abs(int(self.position_units)),
                entry_spread=float(self.entry_spread),
                exit_spread=float(exit_spread),
                pnl=float(pnl),
                reason=reason,
            )
        )

        self.log(
            f"平仓 reason={reason}, units={self.position_units}, "
            f"entry={self.entry_spread:.6f}, exit={exit_spread:.6f}, pnl={pnl:.2f}"
        )

        self.position_units = 0
        self.entry_spread = None
        self.entry_time = None
        self.total_trade_actions += 1

    def _open_position(self, target_units: int):
        if target_units == 0:
            return

        now = self._now()
        self.position_units = int(target_units)
        self.entry_spread = self._spread()
        self.entry_time = now
        self.total_trade_actions += 1

        self.log(
            f"开仓 units={target_units}, spread={self.entry_spread:.6f}"
        )

    def _set_target_position(self, target_units: int, reason: str):
        target_units = int(target_units)

        if target_units == self.position_units:
            return

        if self.position_units != 0:
            self._close_position(reason=f"{reason}_rebalance")

        if target_units != 0:
            self._open_position(target_units)

    def _check_risk(self) -> bool:
        """
        返回 True 表示触发风控并停止本 bar 后续交易逻辑。
        """
        spread = self._spread()
        unrealized = self._unrealized_pnl(spread)

        # 单笔交易止损
        if self.position_units != 0 and unrealized <= -abs(float(self.p.max_trade_loss)):
            self._close_position(reason="single_trade_stop")
            return True

        # 每日最大亏损止损：日内权益损失
        equity = self._equity(spread)
        daily_pnl = equity - self.day_start_equity

        if daily_pnl <= -abs(float(self.p.daily_max_loss)):
            if self.position_units != 0:
                self._close_position(reason="daily_max_loss_stop")
            self.daily_stopped = True
            return True

        return False

    def next(self):
        self._reset_daily_if_needed()

        spread = self._spread()
        if not np.isfinite(spread):
            return

        self.spreads.append(spread)
        z = self._calc_zscore()
        self.zscores.append(z)

        risk_triggered = self._check_risk()

        if not risk_triggered:
            if self.position_units != 0:
                # 出场条件：价差回归
                if abs(z) <= float(self.p.exit_threshold):
                    self._close_position(reason="zscore_exit")
            elif not self.daily_stopped:
                # 开仓条件
                entry = float(self.p.entry_threshold)
                max_pos = int(self.p.max_futures_position)

                if z >= entry:
                    size = min(max_pos, max(1, int(abs(z))))
                    self._open_position(-size)  # z 高：做空价差
                elif z <= -entry:
                    size = min(max_pos, max(1, int(abs(z))))
                    self._open_position(size)   # z 低：做多价差

        equity = self._equity(spread)
        daily_pnl = equity - self.day_start_equity

        self.position_history.append(int(self.position_units))
        self.equity_curve.append(
            {
                "datetime": str(self._now()),
                "spread": float(spread),
                "zscore": float(z),
                "position": int(self.position_units),
                "realized_pnl": float(self.realized_pnl),
                "unrealized_pnl": float(self._unrealized_pnl(spread)),
                "equity": float(equity),
                "daily_pnl": float(daily_pnl),
                "daily_stopped": bool(self.daily_stopped),
            }
        )

        self.daily_risk_log.append(
            {
                "datetime": str(self._now()),
                "day": str(self.current_day),
                "day_start_equity": float(self.day_start_equity),
                "equity": float(equity),
                "daily_pnl": float(daily_pnl),
                "daily_stopped": bool(self.daily_stopped),
            }
        )

    def stop(self):
        if self.position_units != 0:
            self._close_position(reason="end_of_backtest")

        self.metrics = calc_metrics_from_records(
            equity_curve=pd.DataFrame(self.equity_curve),
            trades=[asdict(t) for t in self.trade_records],
            initial_cash=float(self.p.initial_cash),
        )


# =========================
# 回测与绩效指标
# =========================

def calc_metrics_from_records(
    equity_curve: pd.DataFrame,
    trades: List[Dict[str, Any]],
    initial_cash: float,
) -> Dict[str, Any]:
    if equity_curve.empty:
        return {
            "final_value": initial_cash,
            "total_return": 0.0,
            "max_drawdown": 0.0,
            "sharpe": 0.0,
            "trade_count": 0,
            "win_rate": 0.0,
            "total_pnl": 0.0,
            "objective": -1e9,
        }

    equity = equity_curve["equity"].astype(float)
    final_value = float(equity.iloc[-1])
    total_return = final_value / initial_cash - 1.0

    running_max = equity.cummax()
    drawdown = equity / running_max - 1.0
    max_drawdown = float(drawdown.min())

    rets = equity.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
    if len(rets) > 2 and rets.std() > 1e-12:
        # 高频数据不做年化，直接用 sqrt(N) 形式供参数比较。
        sharpe = float(rets.mean() / rets.std() * np.sqrt(len(rets)))
    else:
        sharpe = 0.0

    trade_count = len(trades)
    pnls = [float(t["pnl"]) for t in trades]
    win_count = sum(1 for p in pnls if p > 0)
    win_rate = win_count / trade_count if trade_count > 0 else 0.0
    total_pnl = float(np.sum(pnls)) if pnls else 0.0

    # optuna 目标：收益越大越好，回撤越小越好；交易太少加惩罚。
    objective = total_return * 100.0 + sharpe * 0.2 + max_drawdown * 20.0
    if trade_count < 3:
        objective -= 5.0

    return {
        "final_value": final_value,
        "total_return": float(total_return),
        "max_drawdown": float(max_drawdown),
        "sharpe": float(sharpe),
        "trade_count": int(trade_count),
        "win_rate": float(win_rate),
        "total_pnl": float(total_pnl),
        "objective": float(objective),
    }


def make_data_feed(spread_df: pd.DataFrame) -> SpreadPandasData:
    df = spread_df.copy()
    df["datetime"] = pd.to_datetime(df["trade_time"])
    df = df.set_index("datetime")
    df = df.sort_index()

    return SpreadPandasData(dataname=df)


def run_single_backtest(
    spread_df: pd.DataFrame,
    params: Dict[str, Any],
    cash: float,
    max_futures_position: int,
    max_trade_loss: float,
    daily_max_loss: float,
    spread_multiplier: float,
    printlog: bool = False,
) -> Tuple[Dict[str, Any], pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """
    返回：
    metrics, equity_curve, trade_log, daily_risk_log
    """
    cerebro = bt.Cerebro(stdstats=False)
    cerebro.broker.setcash(cash)
    cerebro.broker.setcommission(commission=0.0)

    data = make_data_feed(spread_df)
    cerebro.adddata(data, name="spread")

    strategy_params = dict(
        entry_threshold=float(params["entry_threshold"]),
        exit_threshold=float(params["exit_threshold"]),
        rolling_window=int(params["rolling_window"]),
        max_futures_position=int(max_futures_position),
        max_trade_loss=float(max_trade_loss),
        daily_max_loss=float(daily_max_loss),
        spread_multiplier=float(spread_multiplier),
        initial_cash=float(cash),
        printlog=bool(printlog),
    )

    cerebro.addstrategy(PairsTradingStrategy, **strategy_params)

    results = cerebro.run(runonce=True, stdstats=False)
    strat: PairsTradingStrategy = results[0]

    equity_curve = pd.DataFrame(strat.equity_curve)
    trade_log = pd.DataFrame([asdict(t) for t in strat.trade_records])
    daily_risk_log = pd.DataFrame(strat.daily_risk_log)

    metrics = dict(strat.metrics)
    metrics.update(
        {
            "entry_threshold": float(params["entry_threshold"]),
            "exit_threshold": float(params["exit_threshold"]),
            "rolling_window": int(params["rolling_window"]),
            "max_trade_loss": float(max_trade_loss),
            "daily_max_loss": float(daily_max_loss),
            "spread_multiplier": float(spread_multiplier),
        }
    )

    return metrics, equity_curve, trade_log, daily_risk_log


# =========================
# optuna 参数优化
# =========================

def optimize_parameters(
    train_df: pd.DataFrame,
    args: argparse.Namespace,
) -> Tuple[Dict[str, Any], pd.DataFrame]:
    if optuna is None:
        raise RuntimeError("未安装 optuna，请先执行：pip install optuna")

    def objective(trial: "optuna.Trial") -> float:
        entry = trial.suggest_float("entry_threshold", 1.0, 3.5, step=0.1)
        exit_upper = max(0.15, min(1.5, entry - 0.1))
        exit_th = trial.suggest_float("exit_threshold", 0.1, exit_upper, step=0.1)
        rolling_window = trial.suggest_int("rolling_window", 60, 720, step=30)

        params = {
            "entry_threshold": entry,
            "exit_threshold": exit_th,
            "rolling_window": rolling_window,
        }

        metrics, _, _, _ = run_single_backtest(
            spread_df=train_df,
            params=params,
            cash=args.cash,
            max_futures_position=args.max_futures_position,
            max_trade_loss=args.max_trade_loss,
            daily_max_loss=args.daily_max_loss,
            spread_multiplier=args.spread_multiplier,
            printlog=False,
        )

        for k, v in metrics.items():
            if isinstance(v, (int, float, np.integer, np.floating)) and np.isfinite(v):
                trial.set_user_attr(k, float(v))

        return float(metrics["objective"])

    study = optuna.create_study(direction="maximize")
    study.optimize(objective, n_trials=args.n_trials, show_progress_bar=False)

    trials_df = study.trials_dataframe(attrs=("number", "value", "params", "user_attrs", "state"))

    best_params = {
        "entry_threshold": float(study.best_params["entry_threshold"]),
        "exit_threshold": float(study.best_params["exit_threshold"]),
        "rolling_window": int(study.best_params["rolling_window"]),
        "best_objective": float(study.best_value),
    }

    return best_params, trials_df


# =========================
# 参数敏感性分析
# =========================

def run_sensitivity_analysis(
    spread_df: pd.DataFrame,
    best_params: Dict[str, Any],
    args: argparse.Namespace,
) -> pd.DataFrame:
    """
    对 entry、exit、rolling_window 做简单敏感性分析。
    """
    entry_center = float(best_params["entry_threshold"])
    exit_center = float(best_params["exit_threshold"])
    window_center = int(best_params["rolling_window"])

    entry_values = sorted(set([
        round(max(0.8, entry_center - 0.6), 2),
        round(max(0.8, entry_center - 0.3), 2),
        round(entry_center, 2),
        round(min(4.0, entry_center + 0.3), 2),
        round(min(4.0, entry_center + 0.6), 2),
    ]))

    exit_values = sorted(set([
        round(max(0.05, exit_center - 0.3), 2),
        round(max(0.05, exit_center - 0.15), 2),
        round(exit_center, 2),
        round(exit_center + 0.15, 2),
        round(exit_center + 0.3, 2),
    ]))

    window_values = sorted(set([
        max(30, window_center - 240),
        max(30, window_center - 120),
        window_center,
        window_center + 120,
        window_center + 240,
    ]))

    rows = []

    # entry / exit 二维敏感性
    for entry in entry_values:
        for exit_th in exit_values:
            if exit_th >= entry:
                continue

            params = {
                "entry_threshold": entry,
                "exit_threshold": exit_th,
                "rolling_window": window_center,
            }

            metrics, _, _, _ = run_single_backtest(
                spread_df=spread_df,
                params=params,
                cash=args.cash,
                max_futures_position=args.max_futures_position,
                max_trade_loss=args.max_trade_loss,
                daily_max_loss=args.daily_max_loss,
                spread_multiplier=args.spread_multiplier,
            )
            metrics["sensitivity_type"] = "entry_exit_grid"
            rows.append(metrics)

    # window 单变量敏感性
    for window in window_values:
        params = {
            "entry_threshold": entry_center,
            "exit_threshold": exit_center,
            "rolling_window": int(window),
        }

        metrics, _, _, _ = run_single_backtest(
            spread_df=spread_df,
            params=params,
            cash=args.cash,
            max_futures_position=args.max_futures_position,
            max_trade_loss=args.max_trade_loss,
            daily_max_loss=args.daily_max_loss,
            spread_multiplier=args.spread_multiplier,
        )
        metrics["sensitivity_type"] = "window_grid"
        rows.append(metrics)

    return pd.DataFrame(rows)


def plot_backtest_results(
    equity_curve: pd.DataFrame,
    trade_log: pd.DataFrame,
    output_dir: str,
):
    if equity_curve.empty:
        return

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    df = equity_curve.copy()
    df["datetime"] = pd.to_datetime(df["datetime"])

    plt.figure(figsize=(14, 7))
    plt.plot(df["datetime"], df["equity"], label="Equity")
    plt.title("Pairs Trading Equity Curve")
    plt.xlabel("Time")
    plt.ylabel("Equity")
    plt.grid(True)
    plt.legend()
    plt.tight_layout()
    plt.savefig(out / "pairs_equity_curve.png", dpi=150)
    plt.close()

    plt.figure(figsize=(14, 7))
    plt.plot(df["datetime"], df["spread"], label="Spread")
    plt.plot(df["datetime"], df["zscore"], label="Z-score", alpha=0.7)
    plt.title("Spread and Z-score")
    plt.xlabel("Time")
    plt.grid(True)
    plt.legend()
    plt.tight_layout()
    plt.savefig(out / "pairs_spread_zscore.png", dpi=150)
    plt.close()

    plt.figure(figsize=(14, 5))
    plt.step(df["datetime"], df["position"], where="post", label="Position")
    plt.title("Position")
    plt.xlabel("Time")
    plt.ylabel("Units")
    plt.grid(True)
    plt.legend()
    plt.tight_layout()
    plt.savefig(out / "pairs_position.png", dpi=150)
    plt.close()

    if not trade_log.empty and "pnl" in trade_log.columns:
        tl = trade_log.copy()
        tl["cum_pnl"] = tl["pnl"].astype(float).cumsum()

        plt.figure(figsize=(12, 6))
        plt.plot(range(1, len(tl) + 1), tl["cum_pnl"], marker="o")
        plt.title("Cumulative Trade PnL")
        plt.xlabel("Trade Number")
        plt.ylabel("Cumulative PnL")
        plt.grid(True)
        plt.tight_layout()
        plt.savefig(out / "pairs_trade_cum_pnl.png", dpi=150)
        plt.close()


def plot_sensitivity(sensitivity_df: pd.DataFrame, output_dir: str):
    if sensitivity_df.empty:
        return

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    grid = sensitivity_df[sensitivity_df["sensitivity_type"] == "entry_exit_grid"].copy()
    if not grid.empty:
        pivot = grid.pivot_table(
            index="entry_threshold",
            columns="exit_threshold",
            values="total_return",
            aggfunc="mean",
        )

        plt.figure(figsize=(10, 7))
        plt.imshow(pivot.values, aspect="auto", origin="lower")
        plt.xticks(range(len(pivot.columns)), [str(c) for c in pivot.columns])
        plt.yticks(range(len(pivot.index)), [str(i) for i in pivot.index])
        plt.colorbar(label="Total Return")
        plt.xlabel("Exit Threshold")
        plt.ylabel("Entry Threshold")
        plt.title("Sensitivity: Entry / Exit Threshold")
        plt.tight_layout()
        plt.savefig(out / "pairs_sensitivity_entry_exit.png", dpi=150)
        plt.close()

    win = sensitivity_df[sensitivity_df["sensitivity_type"] == "window_grid"].copy()
    if not win.empty:
        win = win.sort_values("rolling_window")

        plt.figure(figsize=(10, 6))
        plt.plot(win["rolling_window"], win["total_return"], marker="o", label="Total Return")
        plt.plot(win["rolling_window"], win["max_drawdown"], marker="x", label="Max Drawdown")
        plt.xlabel("Rolling Window")
        plt.title("Sensitivity: Rolling Window")
        plt.grid(True)
        plt.legend()
        plt.tight_layout()
        plt.savefig(out / "pairs_sensitivity_window.png", dpi=150)
        plt.close()


# =========================
# 主流程
# =========================

def save_json(path: str | Path, data: Dict[str, Any]):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def split_train_test(df: pd.DataFrame, train_ratio: float) -> Tuple[pd.DataFrame, pd.DataFrame]:
    train_ratio = min(max(train_ratio, 0.1), 0.95)
    split = int(len(df) * train_ratio)

    train_df = df.iloc[:split].copy()
    test_df = df.iloc[split:].copy()

    if test_df.empty:
        test_df = df.copy()

    return train_df, test_df


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()

    parser.add_argument("--etf-code", default=DEFAULT_ETF_CODE)
    parser.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    parser.add_argument("--futures-file", default=DEFAULT_FUTURES_FILE)
    parser.add_argument("--output-dir", default="/data/hxf/bigmodel/my_agent_team/new/test/output_pairs_optimization")

    parser.add_argument("--cash", type=float, default=DEFAULT_CASH)
    parser.add_argument("--max-futures-position", type=int, default=DEFAULT_MAX_FUTURES_POSITION)
    parser.add_argument("--spread-multiplier", type=float, default=DEFAULT_SPREAD_MULTIPLIER)

    parser.add_argument("--n-trials", type=int, default=50)
    parser.add_argument("--train-ratio", type=float, default=0.7)
    parser.add_argument("--merge-tolerance", default=None, help="例如 5s、30s、1min；默认不限制")

    parser.add_argument("--max-trade-loss", type=float, default=20_000.0)
    parser.add_argument("--daily-max-loss", type=float, default=50_000.0)

    parser.add_argument("--skip-optuna", action="store_true")
    parser.add_argument("--entry-threshold", type=float, default=2.0)
    parser.add_argument("--exit-threshold", type=float, default=0.5)
    parser.add_argument("--rolling-window", type=int, default=240)

    parser.add_argument("--printlog", action="store_true")
    parser.add_argument("--no-sensitivity", action="store_true")

    return parser.parse_args()


def main():
    warnings.filterwarnings("ignore")

    args = parse_args()
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 80)
    print("加载数据")
    print("=" * 80)

    etf_df = load_etf_data(args.etf_code, args.data_dir)
    futures_df = load_futures_data(args.futures_file)

    print(f"ETF数据: {len(etf_df)} 条")
    print(f"期货数据: {len(futures_df)} 条")

    spread_df = prepare_spread_data(
        etf_df=etf_df,
        futures_df=futures_df,
        merge_tolerance=args.merge_tolerance,
    )
    # spread_df = pd.read_csv(output_dir / "pairs_spread_data.csv", encoding="utf-8-sig")

    if spread_df.empty:
        raise RuntimeError("合并后价差数据为空，请检查 ETF/期货时间戳和字段。")

    print(f"合并价差数据: {len(spread_df)} 条")
    # spread_df.to_csv(output_dir / "pairs_spread_data.csv", index=False, encoding="utf-8-sig")

    train_df, test_df = split_train_test(spread_df, args.train_ratio)
    print(f"训练集: {len(train_df)} 条")
    print(f"测试集: {len(test_df)} 条")

    # 触发 numba 预编译，避免 optuna 第一轮计入过多编译耗时。
    _ = nb_rolling_zscore(train_df["spread"].to_numpy(dtype=np.float64), max(30, min(args.rolling_window, len(train_df))))

    print("\n" + "=" * 80)
    print("参数优化")
    print("=" * 80)

    if args.skip_optuna:
        best_params = {
            "entry_threshold": float(args.entry_threshold),
            "exit_threshold": float(args.exit_threshold),
            "rolling_window": int(args.rolling_window),
            "best_objective": None,
        }
        trials_df = pd.DataFrame()
        print(f"跳过 optuna，使用手动参数: {best_params}")
    else:
        best_params, trials_df = optimize_parameters(train_df, args)
        trials_df.to_csv(output_dir / "pairs_optimization_trials.csv", index=False, encoding="utf-8-sig")
        print(f"最优参数: {best_params}")

    save_json(output_dir / "pairs_best_params.json", best_params)

    print("\n" + "=" * 80)
    print("使用最优参数回测测试集")
    print("=" * 80)

    metrics, equity_curve, trade_log, daily_risk_log = run_single_backtest(
        spread_df=test_df,
        params=best_params,
        cash=args.cash,
        max_futures_position=args.max_futures_position,
        max_trade_loss=args.max_trade_loss,
        daily_max_loss=args.daily_max_loss,
        spread_multiplier=args.spread_multiplier,
        printlog=args.printlog,
    )

    print(json.dumps(metrics, ensure_ascii=False, indent=2))

    save_json(output_dir / "pairs_backtest_summary.json", metrics)
    equity_curve.to_csv(output_dir / "pairs_equity_curve.csv", index=False, encoding="utf-8-sig")
    trade_log.to_csv(output_dir / "pairs_trade_log.csv", index=False, encoding="utf-8-sig")
    daily_risk_log.to_csv(output_dir / "pairs_daily_risk_log.csv", index=False, encoding="utf-8-sig")

    plot_backtest_results(equity_curve, trade_log, str(output_dir))

    if not args.no_sensitivity:
        print("\n" + "=" * 80)
        print("参数敏感性分析")
        print("=" * 80)

        sensitivity_df = run_sensitivity_analysis(
            spread_df=test_df,
            best_params=best_params,
            args=args,
        )

        sensitivity_df.to_csv(output_dir / "pairs_sensitivity.csv", index=False, encoding="utf-8-sig")
        plot_sensitivity(sensitivity_df, str(output_dir))

        print(f"敏感性分析完成，共 {len(sensitivity_df)} 组参数。")

    print("\n" + "=" * 80)
    print("完成")
    print("=" * 80)
    print(f"输出目录: {output_dir}")


if __name__ == "__main__":
    main()
    """
python pairs_trading_optimization.py \
  --etf-code 511090 \
  --data-dir /data/hxf/bigmodel/my_agent_team/new/test/merged_data \
  --futures-file "/data/hxf/bigmodel/my_agent_team/new/test/╣·╒о╞┌╗ї║╧╘╝╩¤╛▌/┐ь╒╒/30─ъTL║╧╘╝/TL_main_snapshot.csv" \
  --output-dir /data/hxf/bigmodel/my_agent_team/new/test/output_pairs_optimization \
  --cash 10000000 \
  --n-trials 50 \
  --max-trade-loss 20000 \
  --daily-max-loss 50000

#使用最优参数回测
python pairs_trading_optimization.py \
  --etf-code 511090 \
  --data-dir /data/hxf/bigmodel/my_agent_team/new/test/merged_data \
  --futures-file "/data/hxf/bigmodel/my_agent_team/new/test/╣·╒о╞┌╗ї║╧╘╝╩¤╛▌/┐ь╒╒/30─ъTL║╧╘╝/TL_main_snapshot.csv" \
  --output-dir /data/hxf/bigmodel/my_agent_team/new/test/output_pairs_optimization \
  --cash 10000000 \
  --n-trials 50 \
  --skip-optuna \
  --entry-threshold 1.7 \
  --exit-threshold 1.2 \
  --rolling-window 90 \
  --max-trade-loss 20000 \
  --daily-max-loss 50000
"""


'''
[I 2026-06-26 16:31:48,714] Trial 1 finished with value: 14.11520317250059 and parameters: {'entry_threshold': 2.3, 'exit_threshold': 0.2, 'rolling_window': 300}. Best is trial 0 with value: 20.311919619933338.
[I 2026-06-26 16:34:53,507] Trial 2 finished with value: 46.294165560237765 and parameters: {'entry_threshold': 1.7000000000000002, 'exit_threshold': 1.2000000000000002, 'rolling_window': 90}. Best is trial 2 with value: 46.294165560237765.
[I 2026-06-26 16:37:58,175] Trial 3 finished with value: 38.99160632853582 and parameters: {'entry_threshold': 2.0, 'exit_threshold': 1.3000000000000003, 'rolling_window': 120}. Best is trial 2 with value: 46.294165560237765.
[I 2026-06-26 16:41:06,883] Trial 4 finished with value: 17.916715909743886 and parameters: {'entry_threshold': 2.5, 'exit_threshold': 1.5, 'rolling_window': 300}. Best is trial 2 with value: 46.294165560237765.
[I 2026-06-26 16:44:12,959] Trial 5 finished with value: 15.322826218726801 and parameters: {'entry_threshold': 2.6, 'exit_threshold': 1.2000000000000002, 'rolling_window': 240}. Best is trial 2 with value: 46.294165560237765.
'''