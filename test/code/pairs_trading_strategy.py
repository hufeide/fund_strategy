import backtrader as bt
import pandas as pd
import numpy as np
import os
import matplotlib.pyplot as plt
from scipy import optimize
import warnings

warnings.filterwarnings('ignore')

ETF_CODE = '511090'
FUTURES_FILE = '/data/hxf/bigmodel/my_agent_team/new/test/╣·╒о╞┌╗ї║╧╘╝╩¤╛▌/┐ь╒╒/30─ъTL║╧╘╝/TL_main_snapshot.csv'

MAX_CAPITAL = 10000000.0
MAX_FUTURES_POSITION = 8
ENTRY_THRESHOLD = 2.0
EXIT_THRESHOLD = 0.5
UPDATE_INTERVAL_MINUTES = 180
SAMPLE_INTERVAL = '1T'

def estimate_ou_parameters(spread_series):
    spread = np.array(spread_series.dropna())
    if len(spread) < 50:
        mu = np.mean(spread) if len(spread) > 0 else 0.0
        sigma = np.std(spread) if len(spread) > 1 else 1.0
        sigma = max(sigma, 0.01)
        return {'theta': 0.01, 'mu': mu, 'sigma': sigma}
    
    delta_t = 1.0
    n = len(spread) - 1
    
    s_t = spread[:-1]
    s_t1 = spread[1:]
    
    mu_est = np.mean(spread)
    
    dx = s_t1 - s_t
    x_bar = s_t - mu_est
    
    denominator = np.sum(x_bar ** 2)
    if denominator > 0:
        theta_est = -np.sum(dx * x_bar) / denominator
    else:
        theta_est = 0.01
    
    residuals = dx + theta_est * x_bar
    sigma_est = np.sqrt(np.sum(residuals ** 2) / (n - 1))
    
    theta_est = max(1e-6, min(theta_est, 10.0))
    sigma_est = max(0.01, sigma_est)
    
    return {'theta': theta_est, 'mu': mu_est, 'sigma': sigma_est}

class OUParams:
    def __init__(self):
        self.theta = 0.01
        self.mu = 0.0
        self.sigma = 0.01
        self.last_update_time = None
    
    def update(self, spread_series, current_time):
        params = estimate_ou_parameters(spread_series)
        self.theta = params['theta']
        self.mu = params['mu']
        self.sigma = params['sigma']
        self.last_update_time = current_time
        return params
    
    def should_update(self, current_time):
        if self.last_update_time is None:
            return True
        delta_minutes = (current_time - self.last_update_time).total_seconds() / 60
        return delta_minutes >= UPDATE_INTERVAL_MINUTES

class PairsTradingStrategy(bt.Strategy):
    params = (
        ('entry_threshold', ENTRY_THRESHOLD),
        ('exit_threshold', EXIT_THRESHOLD),
        ('max_capital', MAX_CAPITAL),
        ('max_futures_position', MAX_FUTURES_POSITION),
    )
    
    def __init__(self):
        self.etf_data = self.getdatabyname('etf')
        self.futures_data = self.getdatabyname('futures')
        self.ou_params = OUParams()
        
        self.spread_history = []
        self.z_score_history = []
        self.position_history = []
        self.params_history = []
        
        self.current_spread = 0.0
        self.current_z_score = 0.0
        self.current_position = 0
        self.trade_count = 0
        self.win_count = 0
        self.total_pnl = 0.0
        self.last_z_score = 0.0
        
        print('策略初始化完成')
    
    def calculate_spread(self):
        etf_price = self.etf_data.close[0]
        futures_price = self.futures_data.close[0]
        
        if etf_price <= 0 or futures_price <= 0:
            return None
        
        return etf_price - futures_price
    
    def next(self):
        spread = self.calculate_spread()
        if spread is None:
            return
        
        self.current_spread = spread
        self.spread_history.append(spread)
        
        current_datetime = self.data.datetime.datetime(0)
        
        if self.ou_params.should_update(current_datetime):
            params = self.ou_params.update(pd.Series(self.spread_history), current_datetime)
            self.params_history.append({
                'time': current_datetime,
                'theta': params['theta'],
                'mu': params['mu'],
                'sigma': params['sigma']
            })
            print(f"[{current_datetime.strftime('%Y-%m-%d %H:%M:%S')}] OU参数更新: theta={params['theta']:.6f}, mu={params['mu']:.4f}, sigma={params['sigma']:.4f}")
        
        if self.ou_params.sigma > 0 and not np.isnan(spread):
            self.current_z_score = (spread - self.ou_params.mu) / self.ou_params.sigma
        else:
            self.current_z_score = 0.0
        
        self.z_score_history.append(self.current_z_score)
        
        target_position = 0
        
        if np.isnan(self.current_z_score):
            return
        
        if abs(self.current_z_score - self.last_z_score) < 0.1:
            self.last_z_score = self.current_z_score
            return
        
        self.last_z_score = self.current_z_score
        
        if self.current_z_score > self.params.entry_threshold:
            target_position = -1
        elif self.current_z_score < -self.params.entry_threshold:
            target_position = 1
        elif abs(self.current_z_score) < self.params.exit_threshold:
            target_position = 0
        
        position_size = max(1, int(abs(self.current_z_score)))
        position_size = max(1, min(position_size, self.params.max_futures_position))
        
        if target_position != 0:
            target_position *= position_size
        
        if target_position != self.current_position:
            self.execute_trade(target_position)
    
    def execute_trade(self, target_position):
        change = target_position - self.current_position
        
        if change > 0:
            for _ in range(change):
                self.sell(data=self.etf_data, size=100)
                self.buy(data=self.futures_data, size=1)
        elif change < 0:
            for _ in range(-change):
                self.buy(data=self.etf_data, size=100)
                self.sell(data=self.futures_data, size=1)
        
        self.current_position = target_position
        self.position_history.append(target_position)
        self.trade_count += 1
        
        direction = '买入价差(买ETF卖期货)' if target_position > 0 else '卖空价差(卖ETF买期货)' if target_position < 0 else '平仓'
        print(f"交易 #{self.trade_count}: {direction}, 仓位={target_position}, z_score={self.current_z_score:.2f}")
    
    def notify_trade(self, trade):
        if trade.isclosed:
            pnl = trade.pnlcomm
            if not np.isnan(pnl):
                self.total_pnl += pnl
                if pnl > 0:
                    self.win_count += 1
                print(f"交易平仓: 盈亏={pnl:.2f}元, 累计盈亏={self.total_pnl:.2f}元")
    
    def stop(self):
        print('\n' + '='*60)
        print('ETF-期货配对交易策略回测结果')
        print('='*60)
        print(f'交易次数: {self.trade_count}')
        print(f'盈利次数: {self.win_count}')
        print(f'胜率: {self.win_count/self.trade_count*100:.2f}%' if self.trade_count > 0 else '胜率: N/A')
        print(f'总盈亏: {self.total_pnl:.2f}元')
        print(f'最终OU参数: theta={self.ou_params.theta:.6f}, mu={self.ou_params.mu:.4f}, sigma={self.ou_params.sigma:.4f}')
        print(f'参数更新次数: {len(self.params_history)}')
        print('='*60)
        
        self.plot_results()
    
    def plot_results(self):
        fig, axes = plt.subplots(3, 1, figsize=(16, 12))
        
        if len(self.spread_history) > 10000:
            indices = np.linspace(0, len(self.spread_history)-1, 10000, dtype=int)
        else:
            indices = np.arange(len(self.spread_history))
        
        timestamps = pd.date_range(start='2025-07-01', periods=len(indices), freq=SAMPLE_INTERVAL)
        
        spread_plot = [self.spread_history[i] for i in indices]
        z_plot = [self.z_score_history[i] for i in indices]
        pos_plot = [self.position_history[i] for i in indices] if len(self.position_history) == len(self.spread_history) else []
        
        axes[0].plot(timestamps, spread_plot, label='价差', color='blue')
        axes[0].axhline(y=self.ou_params.mu, color='red', linestyle='--', label=f'μ={self.ou_params.mu:.4f}')
        axes[0].axhline(y=self.ou_params.mu + self.ou_params.sigma * ENTRY_THRESHOLD, color='orange', linestyle=':', label='入场上限')
        axes[0].axhline(y=self.ou_params.mu - self.ou_params.sigma * ENTRY_THRESHOLD, color='orange', linestyle=':', label='入场下限')
        axes[0].axhline(y=self.ou_params.mu + self.ou_params.sigma * EXIT_THRESHOLD, color='green', linestyle=':', label='出场上限')
        axes[0].axhline(y=self.ou_params.mu - self.ou_params.sigma * EXIT_THRESHOLD, color='green', linestyle=':', label='出场下限')
        axes[0].set_title('价差序列')
        axes[0].legend()
        axes[0].grid(True)
        
        axes[1].plot(timestamps, z_plot, label='z_score', color='purple')
        axes[1].axhline(y=ENTRY_THRESHOLD, color='red', linestyle='--')
        axes[1].axhline(y=-ENTRY_THRESHOLD, color='red', linestyle='--')
        axes[1].axhline(y=EXIT_THRESHOLD, color='green', linestyle='--')
        axes[1].axhline(y=-EXIT_THRESHOLD, color='green', linestyle='--')
        axes[1].set_title('z_score 序列')
        axes[1].legend()
        axes[1].grid(True)
        
        if pos_plot:
            axes[2].plot(timestamps, pos_plot, label='仓位', color='brown', drawstyle='steps-post')
            axes[2].axhline(y=MAX_FUTURES_POSITION, color='red', linestyle=':', label='最大多头仓位')
            axes[2].axhline(y=-MAX_FUTURES_POSITION, color='red', linestyle=':', label='最大空头仓位')
            axes[2].set_title('仓位变动')
            axes[2].legend()
            axes[2].grid(True)
        
        plt.tight_layout()
        plt.savefig('/data/hxf/bigmodel/my_agent_team/new/test/pairs_trading_results.png', dpi=100)
        print('图表已保存: /data/hxf/bigmodel/my_agent_team/new/test/pairs_trading_results.png')
        
        plt.close()
        
        if self.params_history:
            print('\nOU参数估计历史:')
            print('='*60)
            for p in self.params_history:
                print(f"{p['time'].strftime('%Y-%m-%d %H:%M:%S')}: theta={p['theta']:.6f}, mu={p['mu']:.4f}, sigma={p['sigma']:.4f}")

def load_etf_data(code, data_dir):
    files = []
    for f in os.listdir(data_dir):
        if f.startswith(code) and f.endswith('_merged.csv'):
            files.append(os.path.join(data_dir, f))
    
    if not files:
        print(f'未找到 {code} 的数据文件')
        return pd.DataFrame()
    
    dfs = []
    for f in files:
        df = pd.read_csv(f)
        dfs.append(df)
    
    if dfs:
        df = pd.concat(dfs, ignore_index=True)
        df['trade_time'] = pd.to_datetime(df['trade_time'])
        df = df.sort_values('trade_time').reset_index(drop=True)
        
        df['close'] = df['last']
        
        df = df.set_index('trade_time')
        df = df.resample(SAMPLE_INTERVAL).last().reset_index()
        
        return df
    return pd.DataFrame()

def load_futures_data(filepath):
    if not os.path.exists(filepath):
        print(f'未找到期货数据文件: {filepath}')
        return pd.DataFrame()
    
    df = pd.read_csv(filepath)
    df['trade_time'] = pd.to_datetime(df['trade_time'], format='mixed')
    df = df.sort_values('trade_time').reset_index(drop=True)
    
    df['close'] = df['last']
    
    df = df.set_index('trade_time')
    df = df.resample(SAMPLE_INTERVAL).last().reset_index()
    
    return df

def prepare_spread_data(etf_df, futures_df):
    etf_df = etf_df[['trade_time', 'close']].copy()
    futures_df = futures_df[['trade_time', 'close']].copy()
    
    merged_df = pd.merge_asof(etf_df.sort_values('trade_time'), 
                              futures_df.sort_values('trade_time'),
                              on='trade_time',
                              direction='nearest',
                              suffixes=('_etf', '_futures'))
    
    merged_df['spread'] = merged_df['close_etf'] - merged_df['close_futures']
    
    return merged_df

def create_bt_datafeed(df, name):
    if df.empty:
        return None
    
    df = df.rename(columns={
        'trade_time': 'datetime',
        'close': 'close'
    })
    
    if 'open' not in df.columns:
        df['open'] = df['close']
    if 'high' not in df.columns:
        df['high'] = df['close']
    if 'low' not in df.columns:
        df['low'] = df['close']
    if 'volume' not in df.columns:
        df['volume'] = 0
    if 'openinterest' not in df.columns:
        df['openinterest'] = 0
    
    df = df.set_index('datetime')
    data = bt.feeds.PandasData(dataname=df, name=name)
    return data

def run_backtest():
    data_dir = '/data/hxf/bigmodel/my_agent_team/new/test/merged_data'
    
    print('加载ETF数据...')
    etf_df = load_etf_data(ETF_CODE, data_dir)
    if etf_df.empty:
        print('无法加载ETF数据')
        return
    
    print('加载期货数据...')
    futures_df = load_futures_data(FUTURES_FILE)
    if futures_df.empty:
        print('无法加载期货数据')
        return
    
    print(f'采样后ETF数据: {len(etf_df)} 条记录')
    print(f'采样后期货数据: {len(futures_df)} 条记录')
    
    spread_df = prepare_spread_data(etf_df, futures_df)
    print(f'合并后数据: {len(spread_df)} 条记录')
    
    train_size = int(len(spread_df) * 0.5)
    train_spread = spread_df.iloc[:train_size]['spread'].dropna()
    initial_params = estimate_ou_parameters(train_spread)
    
    print(f'\n训练阶段OU参数估计结果:')
    print(f'θ (均值回归速度): {initial_params["theta"]:.6f}')
    print(f'μ (长期均值): {initial_params["mu"]:.4f}')
    print(f'σ (波动率): {initial_params["sigma"]:.4f}')
    
    etf_feed = create_bt_datafeed(etf_df, 'etf')
    futures_feed = create_bt_datafeed(futures_df, 'futures')
    
    cerebro = bt.Cerebro()
    cerebro.adddata(etf_feed)
    cerebro.adddata(futures_feed)
    cerebro.addstrategy(PairsTradingStrategy)
    
    cerebro.broker.setcash(MAX_CAPITAL)
    cerebro.broker.setcommission(commission=0.0)
    
    print('\n开始回测...')
    cerebro.run()
    
    print(f'\n最终账户价值: {cerebro.broker.getvalue():.2f} 元')

if __name__ == '__main__':
    run_backtest()
