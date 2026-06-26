import os
import json
import argparse
from pathlib import Path
from dataclasses import dataclass, asdict
from typing import Dict, List, Optional, Tuple, Any

import backtrader as bt
import pandas as pd
import numpy as np


ETF_CODE = "511130"

DEFAULT_PCF_COMPONENTS = {
    "019742": {
        "name": "24特国",
        "quantity_hand": 200,
        "cash_substitution_flag": "允许",
        "subscription_premium": 0.05,
        "redemption_discount": 0.0,
        "substitution_amount": 0.0,
    },
    "019776": {
        "name": "25特国",
        "quantity_hand": 500,
        "cash_substitution_flag": "允许",
        "subscription_premium": 0.05,
        "redemption_discount": 0.0,
        "substitution_amount": 0.0,
    },
    "019789": {
        "name": "25特国",
        "quantity_hand": 400,
        "cash_substitution_flag": "允许",
        "subscription_premium": 0.05,
        "redemption_discount": 0.0,
        "substitution_amount": 0.0,
    },
}

ETF_TRADE_COST_RATE = 0.00005
BOND_TRADE_COST_RATE = 0.000005


@dataclass
class BondSnapshot:
    code: str
    clean_price: float
    accrued_interest: float
    full_price: float


@dataclass
class BasketValuation:
    basket_full_value: float
    cash_difference: float
    iopv: float
    component_details: List[Dict[str, Any]]


@dataclass
class TradeRecord:
    datetime: str
    direction: str
    creation_units: int
    etf_price: float
    iopv: float
    spread_per_share: float
    edge_per_share_after_cost: float
    basket_full_value: float
    cash_difference: float
    etf_notional: float
    bond_cost: float
    etf_cost: float
    total_cost: float
    profit_per_creation_unit: float
    total_profit: float
    cash_after: float


class ETFBondPandasData(bt.feeds.PandasData):
    lines = ("last", "accrued_interest",)
    params = (
        ("datetime", None),
        ("open", "open"),
        ("high", "high"),
        ("low", "low"),
        ("close", "close"),
        ("volume", "volume"),
        ("openinterest", "openinterest"),
        ("last", "last"),
        ("accrued_interest", "accrued_interest"),
    )


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        if isinstance(value, str):
            value = value.strip().replace(",", "")
            if value in {"", "-", "--", "nan", "NaN", "None"}:
                return default
            value = value.replace("%", "")
        result = float(value)
        if np.isnan(result) or np.isinf(result):
            return default
        return result
    except Exception:
        return default


def normalize_code(code: Any) -> str:
    if pd.isna(code):
        return ""
    s = str(code).strip()
    if s.endswith(".0"):
        s = s[:-2]
    return s.zfill(6)


def find_col(df: pd.DataFrame, candidates: List[str]) -> Optional[str]:
    lower_map = {str(c).lower(): c for c in df.columns}
    for c in candidates:
        if c in df.columns:
            return c
        if c.lower() in lower_map:
            return lower_map[c.lower()]
    return None


def ensure_numeric(df: pd.DataFrame, col: str, default: float = 0.0) -> None:
    if col not in df.columns:
        df[col] = default
    df[col] = pd.to_numeric(df[col], errors="coerce").fillna(default)


def parse_datetime_column(df: pd.DataFrame) -> pd.Series:
    dt_col = find_col(
        df,
        [
            "datetime",
            "trade_time",
            "time",
            "date",
            "交易时间",
            "时间",
            "日期",
            "成交时间",
        ],
    )
    if dt_col is None:
        raise ValueError("数据缺少时间字段")
    return pd.to_datetime(df[dt_col], errors="coerce")


def load_pcf_components(pcf_file: Optional[str]) -> Dict[str, Dict[str, Any]]:
    if not pcf_file:
        return dict(DEFAULT_PCF_COMPONENTS)

    path = Path(pcf_file)

    if not path.exists():
        print(f"[警告] PCF 文件不存在，使用默认 PCF: {pcf_file}")
        return dict(DEFAULT_PCF_COMPONENTS)

    try:
        if path.suffix.lower() in {".xlsx", ".xls"}:
            df = pd.read_excel(path)
        else:
            df = pd.read_csv(path)
    except Exception as e:
        print(f"[警告] PCF 文件读取失败，使用默认 PCF: {e}")
        return dict(DEFAULT_PCF_COMPONENTS)

    code_col = find_col(df, ["证券代码", "code", "bond_code", "成分券代码"])
    name_col = find_col(df, ["证券简称", "name", "简称"])
    qty_col = find_col(df, ["证券数量(手)", "证券数量", "quantity", "数量", "quantity_hand"])
    flag_col = find_col(df, ["现金替代标志", "cash_substitution_flag"])
    sub_premium_col = find_col(df, ["申购现金替代溢价比例", "申购现金替代溢价", "subscription_premium"])
    red_discount_col = find_col(df, ["赎回现金替代折价比例", "赎回现金替代折价", "redemption_discount"])
    amount_col = find_col(df, ["替代金额", "substitution_amount", "替代金额(单位：人民币元)"])

    if code_col is None or qty_col is None:
        print("[警告] PCF 文件缺少证券代码或证券数量字段，使用默认 PCF")
        return dict(DEFAULT_PCF_COMPONENTS)

    components: Dict[str, Dict[str, Any]] = {}

    for _, row in df.iterrows():
        code = normalize_code(row[code_col])

        if not code:
            continue

        sub_premium = safe_float(row[sub_premium_col], 0.0) if sub_premium_col else 0.0
        red_discount = safe_float(row[red_discount_col], 0.0) if red_discount_col else 0.0

        if sub_premium > 1:
            sub_premium = sub_premium / 100.0
        if red_discount > 1:
            red_discount = red_discount / 100.0

        components[code] = {
            "name": str(row[name_col]).strip() if name_col else "",
            "quantity_hand": safe_float(row[qty_col], 0.0),
            "cash_substitution_flag": str(row[flag_col]).strip() if flag_col else "允许",
            "subscription_premium": sub_premium,
            "redemption_discount": red_discount,
            "substitution_amount": safe_float(row[amount_col], 0.0) if amount_col else 0.0,
        }

    if not components:
        print("[警告] PCF 解析为空，使用默认 PCF")
        return dict(DEFAULT_PCF_COMPONENTS)

    return components


class BondAccruedInterest:
    def __init__(self):
        self.bond_info = {
            "019742": {"coupon_rate": 2.57, "issue_date": "2024-05-20", "frequency": 2},
            "019776": {"coupon_rate": 1.88, "issue_date": "2024-04-25", "frequency": 2},
            "019789": {"coupon_rate": 2.15, "issue_date": "2025-08-25", "frequency": 2},
        }

    def calculate(self, bond_code: str, trade_dt: Any) -> float:
        info = self.bond_info.get(bond_code)
        if not info:
            return 0.0

        coupon_rate = safe_float(info["coupon_rate"], 0.0)
        issue_date = pd.to_datetime(info["issue_date"])
        trade_date = pd.to_datetime(trade_dt)

        if pd.isna(trade_date) or trade_date < issue_date:
            return 0.0

        days_since_issue = (trade_date - issue_date).days
        period_days = int(365 / int(info.get("frequency", 1)))
        days_since_last_coupon = days_since_issue % period_days

        return (coupon_rate / 100.0) * 100.0 * (days_since_last_coupon / period_days)


class IOPVCalculator:
    def __init__(
        self,
        pcf_components: Dict[str, Dict[str, Any]],
        creation_unit_size: int,
        cash_difference: float = 0.0,
        require_all_components: bool = True,
    ):
        self.pcf_components = pcf_components
        self.creation_unit_size = int(creation_unit_size)
        self.cash_difference = float(cash_difference)
        self.require_all_components = require_all_components
        self.accrued_calculator = BondAccruedInterest()

        if self.creation_unit_size <= 0:
            raise ValueError("creation_unit_size 必须大于 0")

    @staticmethod
    def hand_to_bond_count(quantity_hand: float) -> float:
        return quantity_hand * 10.0

    def calculate(
        self,
        bond_snapshots: Dict[str, BondSnapshot],
        trade_dt: Any,
    ) -> BasketValuation:
        basket_full_value = 0.0
        details: List[Dict[str, Any]] = []
        missing_codes: List[str] = []

        for code, pcf in self.pcf_components.items():
            quantity_hand = safe_float(pcf.get("quantity_hand", 0.0), 0.0)
            bond_count = self.hand_to_bond_count(quantity_hand)

            snap = bond_snapshots.get(code)

            if snap is None or snap.clean_price <= 0:
                missing_codes.append(code)

                substitution_amount = safe_float(pcf.get("substitution_amount", 0.0), 0.0)

                if substitution_amount > 0 and not self.require_all_components:
                    value = substitution_amount
                    basket_full_value += value
                    details.append(
                        {
                            "code": code,
                            "quantity_hand": quantity_hand,
                            "bond_count": bond_count,
                            "clean_price": None,
                            "accrued_interest": None,
                            "full_price": None,
                            "component_value": value,
                            "used_substitution": True,
                        }
                    )
                continue

            value = snap.full_price * bond_count
            basket_full_value += value

            details.append(
                {
                    "code": code,
                    "quantity_hand": quantity_hand,
                    "bond_count": bond_count,
                    "clean_price": snap.clean_price,
                    "accrued_interest": snap.accrued_interest,
                    "full_price": snap.full_price,
                    "component_value": value,
                    "used_substitution": False,
                }
            )

        if missing_codes and self.require_all_components:
            return BasketValuation(
                basket_full_value=0.0,
                cash_difference=self.cash_difference,
                iopv=0.0,
                component_details=details,
            )

        iopv = (basket_full_value + self.cash_difference) / self.creation_unit_size

        return BasketValuation(
            basket_full_value=basket_full_value,
            cash_difference=self.cash_difference,
            iopv=iopv,
            component_details=details,
        )


class ETFArbitrageStrategy(bt.Strategy):
    params = (
        ("etf_code", ETF_CODE),
        ("bond_codes", list(DEFAULT_PCF_COMPONENTS.keys())),
        ("pcf_components", DEFAULT_PCF_COMPONENTS),
        ("creation_unit_size", 1_000_000),
        ("cash_difference", 0.0),
        ("threshold", 0.0),
        ("min_profit", 0.0),
        ("etf_cost_rate", ETF_TRADE_COST_RATE),
        ("bond_cost_rate", BOND_TRADE_COST_RATE),
        ("max_creation_units_per_trade", 1),
        ("require_aligned_datetime", True),
        ("require_all_components", True),
        ("print_log", True),
    )

    def __init__(self):
        self.etf_data = self.getdatabyname("etf")
        self.bond_data = {}

        for code in self.params.bond_codes:
            name = f"bond_{code}"
            try:
                self.bond_data[code] = self.getdatabyname(name)
            except Exception as e:
                raise ValueError(f"策略缺少债券数据源: {name}") from e

        self.iopv_calculator = IOPVCalculator(
            pcf_components=self.params.pcf_components,
            creation_unit_size=self.params.creation_unit_size,
            cash_difference=self.params.cash_difference,
            require_all_components=self.params.require_all_components,
        )

        self.trade_records: List[TradeRecord] = []
        self.profit_history: List[float] = []
        self.skipped_not_aligned = 0
        self.skipped_no_price = 0
        self.skipped_no_cash = 0

    def log(self, text: str) -> None:
        if not self.params.print_log:
            return
        dt = self.etf_data.datetime.datetime(0)
        print(f"[{dt}] {text}")

    def all_feeds_aligned(self) -> bool:
        if not self.params.require_aligned_datetime:
            return True

        etf_dt = self.etf_data.datetime.datetime(0)

        for _, data in self.bond_data.items():
            if data.datetime.datetime(0) != etf_dt:
                return False

        return True

    def get_bond_snapshots(self) -> Dict[str, BondSnapshot]:
        snapshots: Dict[str, BondSnapshot] = {}
        trade_dt = self.etf_data.datetime.datetime(0)

        for code, data in self.bond_data.items():
            clean_price = safe_float(data.close[0], 0.0)

            if clean_price <= 0:
                clean_price = safe_float(data.last[0], 0.0)

            if clean_price <= 0:
                continue

            accrued_interest = safe_float(data.accrued_interest[0], 0.0)

            if accrued_interest <= 0:
                accrued_interest = self.iopv_calculator.accrued_calculator.calculate(code, trade_dt)

            full_price = clean_price + accrued_interest

            snapshots[code] = BondSnapshot(
                code=code,
                clean_price=clean_price,
                accrued_interest=accrued_interest,
                full_price=full_price,
            )

        return snapshots

    def calculate_max_units(
        self,
        direction: str,
        basket: BasketValuation,
        etf_value: float,
        bond_cost: float,
        etf_cost: float,
    ) -> int:
        cash = self.broker.getcash()

        if direction == "premium":
            required_cash = basket.basket_full_value + max(basket.cash_difference, 0.0) + bond_cost
        else:
            required_cash = etf_value + etf_cost

        if required_cash <= 0:
            return 0

        affordable = int(cash // required_cash)
        return max(0, min(int(self.params.max_creation_units_per_trade), affordable))

    def add_realized_profit_to_broker(self, profit: float) -> None:
        if hasattr(self.broker, "add_cash"):
            self.broker.add_cash(profit)
        else:
            self.broker.setcash(self.broker.getcash() + profit)

    def next(self):
        if not self.all_feeds_aligned():
            self.skipped_not_aligned += 1
            return

        etf_price = safe_float(self.etf_data.close[0], 0.0)

        if etf_price <= 0:
            etf_price = safe_float(self.etf_data.last[0], 0.0)

        if etf_price <= 0:
            self.skipped_no_price += 1
            return

        bond_snapshots = self.get_bond_snapshots()

        if len(bond_snapshots) < len(self.params.bond_codes) and self.params.require_all_components:
            self.skipped_no_price += 1
            return

        trade_dt = self.etf_data.datetime.datetime(0)

        basket = self.iopv_calculator.calculate(bond_snapshots, trade_dt)

        if basket.iopv <= 0 or basket.basket_full_value <= 0:
            self.skipped_no_price += 1
            return

        creation_size = int(self.params.creation_unit_size)
        etf_notional = etf_price * creation_size

        premium_bond_cost = basket.basket_full_value * self.params.bond_cost_rate
        premium_etf_cost = etf_notional * self.params.etf_cost_rate
        premium_total_cost = premium_bond_cost + premium_etf_cost

        discount_etf_cost = etf_notional * self.params.etf_cost_rate
        discount_bond_cost = basket.basket_full_value * self.params.bond_cost_rate
        discount_total_cost = discount_etf_cost + discount_bond_cost

        premium_edge = etf_price - basket.iopv - premium_total_cost / creation_size
        discount_edge = basket.iopv - etf_price - discount_total_cost / creation_size

        premium_profit = (
            etf_notional
            - basket.basket_full_value
            - basket.cash_difference
            - premium_total_cost
        )

        discount_profit = (
            basket.basket_full_value
            + basket.cash_difference
            - etf_notional
            - discount_total_cost
        )

        if premium_edge > self.params.threshold and premium_profit > self.params.min_profit:
            units = self.calculate_max_units(
                direction="premium",
                basket=basket,
                etf_value=etf_notional,
                bond_cost=premium_bond_cost,
                etf_cost=premium_etf_cost,
            )

            if units <= 0:
                self.skipped_no_cash += 1
                return

            self.execute_arbitrage(
                direction="premium",
                creation_units=units,
                etf_price=etf_price,
                basket=basket,
                spread_per_share=etf_price - basket.iopv,
                edge_per_share_after_cost=premium_edge,
                etf_notional=etf_notional,
                bond_cost=premium_bond_cost,
                etf_cost=premium_etf_cost,
                total_cost=premium_total_cost,
                profit_per_creation_unit=premium_profit,
            )

        elif discount_edge > self.params.threshold and discount_profit > self.params.min_profit:
            units = self.calculate_max_units(
                direction="discount",
                basket=basket,
                etf_value=etf_notional,
                bond_cost=discount_bond_cost,
                etf_cost=discount_etf_cost,
            )

            if units <= 0:
                self.skipped_no_cash += 1
                return

            self.execute_arbitrage(
                direction="discount",
                creation_units=units,
                etf_price=etf_price,
                basket=basket,
                spread_per_share=basket.iopv - etf_price,
                edge_per_share_after_cost=discount_edge,
                etf_notional=etf_notional,
                bond_cost=discount_bond_cost,
                etf_cost=discount_etf_cost,
                total_cost=discount_total_cost,
                profit_per_creation_unit=discount_profit,
            )

    def execute_arbitrage(
        self,
        direction: str,
        creation_units: int,
        etf_price: float,
        basket: BasketValuation,
        spread_per_share: float,
        edge_per_share_after_cost: float,
        etf_notional: float,
        bond_cost: float,
        etf_cost: float,
        total_cost: float,
        profit_per_creation_unit: float,
    ) -> None:
        total_profit = profit_per_creation_unit * creation_units
        self.add_realized_profit_to_broker(total_profit)

        self.profit_history.append(total_profit)

        dt = self.etf_data.datetime.datetime(0).isoformat()

        record = TradeRecord(
            datetime=dt,
            direction="ETF溢价：买债申购卖ETF" if direction == "premium" else "ETF折价：买ETF赎回卖债",
            creation_units=creation_units,
            etf_price=etf_price,
            iopv=basket.iopv,
            spread_per_share=spread_per_share,
            edge_per_share_after_cost=edge_per_share_after_cost,
            basket_full_value=basket.basket_full_value,
            cash_difference=basket.cash_difference,
            etf_notional=etf_notional,
            bond_cost=bond_cost,
            etf_cost=etf_cost,
            total_cost=total_cost,
            profit_per_creation_unit=profit_per_creation_unit,
            total_profit=total_profit,
            cash_after=self.broker.getcash(),
        )

        self.trade_records.append(record)

        self.log(
            f"{record.direction} | units={creation_units} | "
            f"ETF={etf_price:.6f} | IOPV={basket.iopv:.6f} | "
            f"edge={edge_per_share_after_cost:.6f} | "
            f"profit={total_profit:.2f}"
        )

    def stop(self):
        total_profit = sum(self.profit_history)
        trade_count = len(self.trade_records)
        win_count = sum(1 for p in self.profit_history if p > 0)
        loss_count = sum(1 for p in self.profit_history if p < 0)
        avg_profit = total_profit / trade_count if trade_count else 0.0

        self.summary = {
            "etf_code": self.params.etf_code,
            "bond_codes": list(self.params.bond_codes),
            "creation_unit_size": int(self.params.creation_unit_size),
            "cash_difference": float(self.params.cash_difference),
            "threshold_per_share": float(self.params.threshold),
            "min_profit_per_creation_unit": float(self.params.min_profit),
            "trade_count": trade_count,
            "win_count": win_count,
            "loss_count": loss_count,
            "total_profit": total_profit,
            "avg_profit": avg_profit,
            "final_broker_value": self.broker.getvalue(),
            "final_cash": self.broker.getcash(),
            "skipped_not_aligned": self.skipped_not_aligned,
            "skipped_no_price": self.skipped_no_price,
            "skipped_no_cash": self.skipped_no_cash,
            "etf_cost_rate": float(self.params.etf_cost_rate),
            "bond_cost_rate": float(self.params.bond_cost_rate),
        }

        print("\n" + "=" * 80)
        print("ETF 申赎套利策略回测结果")
        print("=" * 80)
        for k, v in self.summary.items():
            print(f"{k}: {v}")
        print("=" * 80)


def load_dataframe(code: str, data_dir: str) -> pd.DataFrame:
    data_path = Path(data_dir)

    if not data_path.exists():
        print(f"[错误] 数据目录不存在: {data_dir}")
        return pd.DataFrame()

    files = []

    for f in data_path.iterdir():
        if f.is_file() and f.name.startswith(code) and f.name.endswith("_merged.csv"):
            files.append(f)

    if not files:
        for f in data_path.iterdir():
            if f.is_file() and f.name.startswith(code) and f.suffix.lower() == ".csv":
                files.append(f)

    if not files:
        print(f"[错误] 未找到 {code} 的数据文件")
        return pd.DataFrame()

    dfs = []

    for f in sorted(files):
        try:
            dfs.append(pd.read_csv(f))
        except Exception as e:
            print(f"[警告] 读取失败 {f}: {e}")

    if not dfs:
        return pd.DataFrame()

    df = pd.concat(dfs, ignore_index=True)

    try:
        df["datetime"] = parse_datetime_column(df)
    except Exception as e:
        print(f"[错误] {code} 时间字段解析失败: {e}")
        return pd.DataFrame()

    df = df.dropna(subset=["datetime"]).copy()

    close_col = find_col(df, ["close", "ETF_Close", "收盘价", "最新价", "成交价", "last", "净价"])
    last_col = find_col(df, ["last", "最新价", "成交价", "close", "收盘价", "净价"])
    open_col = find_col(df, ["open", "开盘价"])
    high_col = find_col(df, ["high", "最高价"])
    low_col = find_col(df, ["low", "最低价"])
    volume_col = find_col(df, ["volume", "成交量"])
    amount_col = find_col(df, ["amount", "成交额"])
    ai_col = find_col(df, ["accrued_interest", "应计利息", "AI"])

    if close_col is None and last_col is None:
        print(f"[错误] {code} 缺少 close/last/成交价/净价 字段")
        return pd.DataFrame()

    if close_col is None:
        df["close"] = df[last_col]
    else:
        df["close"] = df[close_col]

    if last_col is None:
        df["last"] = df["close"]
    else:
        df["last"] = df[last_col]

    df["open"] = df[open_col] if open_col else df["close"]
    df["high"] = df[high_col] if high_col else df["close"]
    df["low"] = df[low_col] if low_col else df["close"]
    df["volume"] = df[volume_col] if volume_col else 0.0
    df["openinterest"] = df[amount_col] if amount_col else 0.0
    df["accrued_interest"] = df[ai_col] if ai_col else 0.0

    for col in ["open", "high", "low", "close", "last", "volume", "openinterest", "accrued_interest"]:
        ensure_numeric(df, col, 0.0)

    if (df["close"] <= 0).all() and (df["last"] > 0).any():
        df["close"] = df["last"]

    df = df.sort_values("datetime").drop_duplicates(subset=["datetime"], keep="last")
    df = df.set_index("datetime")

    return df[
        [
            "open",
            "high",
            "low",
            "close",
            "volume",
            "openinterest",
            "last",
            "accrued_interest",
        ]
    ]


def create_bt_datafeed(df: pd.DataFrame, name: str) -> Optional[ETFBondPandasData]:
    if df.empty:
        return None
    return ETFBondPandasData(dataname=df, name=name)


def save_outputs(
    strategy: ETFArbitrageStrategy,
    output_dir: str,
    pcf_components: Dict[str, Dict[str, Any]],
) -> None:
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    trades = [asdict(r) for r in strategy.trade_records]
    trades_df = pd.DataFrame(trades)
    trades_path = out / "arbitrage_trades.csv"
    trades_df.to_csv(trades_path, index=False, encoding="utf-8-sig")

    summary_path = out / "backtest_summary.json"
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(strategy.summary, f, ensure_ascii=False, indent=2)

    pcf_path = out / "pcf_components_used.json"
    with open(pcf_path, "w", encoding="utf-8") as f:
        json.dump(pcf_components, f, ensure_ascii=False, indent=2)

    print("\n输出已保存：")
    print(f"- {trades_path}")
    print(f"- {summary_path}")
    print(f"- {pcf_path}")


def run_backtest(args: argparse.Namespace) -> None:
    pcf_components = load_pcf_components(args.pcf_file)
    bond_codes = list(pcf_components.keys())

    if args.bond_codes:
        requested = [normalize_code(x) for x in args.bond_codes.split(",") if x.strip()]
        pcf_components = {k: v for k, v in pcf_components.items() if k in requested}
        bond_codes = list(pcf_components.keys())

    if not bond_codes:
        raise ValueError("没有可用的成分债券，请检查 PCF 或 --bond-codes 参数")

    cerebro = bt.Cerebro()

    etf_df = load_dataframe(args.etf_code, args.data_dir)

    if etf_df.empty:
        raise RuntimeError(f"无法加载 ETF 数据: {args.etf_code}")

    cerebro.adddata(create_bt_datafeed(etf_df, "etf"))

    for code in bond_codes:
        bond_df = load_dataframe(code, args.data_dir)

        if bond_df.empty:
            raise RuntimeError(f"无法加载成分债券数据: {code}")

        cerebro.adddata(create_bt_datafeed(bond_df, f"bond_{code}"))

    cerebro.addstrategy(
        ETFArbitrageStrategy,
        etf_code=args.etf_code,
        bond_codes=bond_codes,
        pcf_components=pcf_components,
        creation_unit_size=args.creation_unit_size,
        cash_difference=args.cash_difference,
        threshold=args.threshold,
        min_profit=args.min_profit,
        etf_cost_rate=args.etf_cost_rate,
        bond_cost_rate=args.bond_cost_rate,
        max_creation_units_per_trade=args.max_creation_units_per_trade,
        require_aligned_datetime=not args.no_require_aligned_datetime,
        require_all_components=not args.no_require_all_components,
        print_log=not args.no_log,
    )

    cerebro.broker.setcash(args.cash)
    cerebro.broker.setcommission(commission=0.0)

    print("开始回测...")
    print(f"ETF: {args.etf_code}")
    print(f"成分债券: {bond_codes}")
    print(f"申赎单位份额: {args.creation_unit_size}")
    print(f"现金差额: {args.cash_difference}")
    print(f"初始资金: {args.cash}")

    results = cerebro.run()
    strategy = results[0]

    print(f"\n最终账户价值: {cerebro.broker.getvalue():.2f} 元")

    save_outputs(strategy, args.output_dir, pcf_components)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ETF 申赎套利 backtrader 回测")

    parser.add_argument(
        "--data-dir",
        default="/data/hxf/bigmodel/my_agent_team/new/test/merged_data",
        help="任务 1 生成的 merged 数据目录",
    )
    parser.add_argument(
        "--output-dir",
        default="./arbitrage_output",
        help="输出目录",
    )
    parser.add_argument(
        "--pcf-file",
        default=None,
        help="PCF 清单 csv/xlsx 文件；不传则使用默认 3 个成分债券",
    )
    parser.add_argument(
        "--etf-code",
        default=ETF_CODE,
        help="ETF 代码",
    )
    parser.add_argument(
        "--bond-codes",
        default=None,
        help="只使用指定债券，逗号分隔，如 019742,019776,019789",
    )
    parser.add_argument(
        "--cash",
        type=float,
        default=10_000_000.0,
        help="初始资金",
    )
    parser.add_argument(
        "--creation-unit-size",
        type=int,
        default=1_000_000,
        help="最小申赎单位 ETF 份额数",
    )
    parser.add_argument(
        "--cash-difference",
        type=float,
        default=0.0,
        help="PCF 现金差额，按单个申赎单位计",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=0.0,
        help="每份 ETF 扣成本后的最小套利价差",
    )
    parser.add_argument(
        "--min-profit",
        type=float,
        default=0.0,
        help="每个申赎单位最小套利收益",
    )
    parser.add_argument(
        "--etf-cost-rate",
        type=float,
        default=ETF_TRADE_COST_RATE,
        help="ETF 单边交易费率",
    )
    parser.add_argument(
        "--bond-cost-rate",
        type=float,
        default=BOND_TRADE_COST_RATE,
        help="债券单边交易费率",
    )
    parser.add_argument(
        "--max-creation-units-per-trade",
        type=int,
        default=1,
        help="单次最多申赎单位数",
    )
    parser.add_argument(
        "--no-require-aligned-datetime",
        action="store_true",
        help="不强制 ETF 和债券行情时间戳完全一致",
    )
    parser.add_argument(
        "--no-require-all-components",
        action="store_true",
        help="允许缺少部分成分券时用替代金额兜底",
    )
    parser.add_argument(
        "--no-log",
        action="store_true",
        help="不打印逐笔套利日志",
    )

    return parser


if __name__ == "__main__":
    parser = build_arg_parser()
    run_backtest(parser.parse_args())
#     python /data/hxf/bigmodel/my_agent_team/new/test/code/arbitrage_strategy.py \
#   --data-dir /data/hxf/bigmodel/my_agent_team/new/test/merged_data \
#   --output-dir /data/hxf/bigmodel/my_agent_team/new/test/output \
#   --cash 10000000 \
#   --creation-unit-size 1000000 \
#   --cash-difference 0