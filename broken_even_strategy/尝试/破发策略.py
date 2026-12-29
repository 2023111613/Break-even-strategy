import matplotlib
matplotlib.use('Agg')

import backtrader as bt
import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from collections import defaultdict
import warnings
import os


warnings.filterwarnings('ignore')

from uqer import Client, DataAPI
import matplotlib.pyplot as plt

# --- 常量 ---
UQER_TOKEN = ""
EXCEL_FILE_PATH = r""

# --- 包含发行价的自定义数据馈送 ---
class PandasDataWithIssuePrice(bt.feeds.PandasData):
    """自定义数据馈送，为每个K线数据包含issue_price"""
    lines = ('issue_price',)
    params = (('issue_price', -1),)

# --- 性能分析工具类 ---
class PerformanceAnalyzer:
    @staticmethod
    def calculate_returns(values):
        """计算数值序列的百分比变化率"""
        try:
            return pd.Series(values).pct_change().fillna(0)
        except:
            return pd.Series([0] * len(values))
    
    @staticmethod
    def calculate_max_drawdown(values):
        """根据一系列数值计算最大回撤"""
        try:
            values_series = pd.Series(values)
            if len(values_series) == 0:
                return 0.0
            
            cumulative = values_series.cummax()
            drawdown = (values_series - cumulative) / cumulative
            max_dd = abs(drawdown.min())
            
            if np.iscomplex(max_dd) or np.isnan(max_dd) or np.isinf(max_dd):
                return 0.0
            return float(max_dd.real) if hasattr(max_dd, 'real') else float(max_dd)
        except:
            return 0.0
    
    @staticmethod
    def calculate_annual_return(start_value, end_value, days):
        """计算年化回报率"""
        try:
            if days <= 0 or start_value <= 0 or end_value <= 0:
                return 0.0
            
            total_return = (end_value / start_value) - 1
            if days == 0:
                return 0.0
                
            annual_return = (1 + total_return) ** (365.0 / days) - 1
            
            if np.iscomplex(annual_return) or np.isnan(annual_return) or np.isinf(annual_return):
                return 0.0
            return float(annual_return.real) if hasattr(annual_return, 'real') else float(annual_return)
        except:
            return 0.0
    
    @staticmethod
    def calculate_win_rate(returns):
        """计算胜率（回报为正的天数百分比）"""
        try:
            positive_days = sum(1 for r in returns if r > 0)
            total_days = len([r for r in returns if r != 0])
            if total_days == 0:
                return 0.0
            return float(positive_days / total_days)
        except:
            return 0.0


class ImprovedBreakoutStrategy(bt.Strategy):
    params = (
        ('initial_capital', 1000000000.0),  # 10亿初始资金
        ('max_position_per_stock', 1),   # 单股最大仓位比例：3%
        # 买入规则：基于较破发价的跌幅
        ('buy_rules', {
            -0.15: 0.001, -0.25: 0.002, -0.35: 0.002, 
            -0.45: 0.002, -0.55: 0.002, -0.65: 0.003, -0.75: 0.004
        }),
        # 卖出规则：基于浮盈的阈值，分批卖出比例
        ('sell_rules', {
            0.05: 0.3, 0.10: 0.3, 0.20: 0.3, 0.30: 0.4
        }),
        ('benchmark_data', None),
        ('profit_months_limit', 6),  # 相对破发时间盈利6个月后直接清仓
        ('loss_months_limit', 9)     # 相对破发时间最长9个月后直接清仓
    )

    def __init__(self):
        # 持仓和破发时间追踪
        self.holdings = defaultdict(lambda: {
            'used_buy_thresholds': set(),     # 已使用的买入阈值
            'pending_sell_thresholds': set(), # 等待触发的卖出阈值
            'total_cost': 0.0,               # 总成本
            'total_shares': 0.0,             # 总股数
            'first_buy_date': None,          # 首次买入日期
            'breakout_date': None,           # 破发日期
            'breakout_price': None,          # 破发价格（数据开始时的价格）
            'current_cycle': 1,              # 当前交易周期数
            'buy_batches': [],               # 买入批次记录：[(threshold, shares, price, date)]
            'last_trade_date': None,         # 最后一次交易日期
            'last_sell_date': None,          # 最后一次卖出日期
        })
        
        # 统计数据
        self.buy_count = 0
        self.sell_count = 0
        self.cycle_count = defaultdict(int)
        
        # 用于性能分析的历史记录
        self.portfolio_history = []
        self.dates_history = []
        self.benchmark_history = []
        
        # 预处理基准数据
        self.benchmark_dict = {}
        if self.p.benchmark_data is not None:
            self.benchmark_start_val = self.p.benchmark_data['close'].dropna().iloc[0]
            for idx, row in self.p.benchmark_data.iterrows():
                self.benchmark_dict[idx.date()] = row['close']

    def get_current_position_value(self, ticker, current_price):
        """获取当前股票的市值"""
        return self.holdings[ticker]['total_shares'] * current_price

    def get_max_allowed_position_value(self):
        """获取单股最大允许仓位价值"""
        return self.broker.getvalue() * self.p.max_position_per_stock

    def calculate_position_size_with_limit(self, ticker, target_amount, current_price):
        """计算考虑仓位限制后的实际买入数量"""
        current_position_value = self.get_current_position_value(ticker, current_price)
        max_allowed_value = self.get_max_allowed_position_value()
        remaining_allowed_value = max_allowed_value - current_position_value
        
        if remaining_allowed_value <= 0:
            return 0
        
        actual_amount = min(target_amount, remaining_allowed_value)
        
        if actual_amount < 1000:
            return 0
            
        return actual_amount / current_price

    def get_months_diff(self, date1, date2):
        """计算两个日期之间的月份差"""
        return (date2.year - date1.year) * 12 + date2.month - date1.month

    def set_initial_breakout_data(self, ticker, current_price, current_date):
        """设置初始破发日期和破发价格"""
        if self.holdings[ticker]['breakout_date'] is None:
            self.holdings[ticker]['breakout_date'] = current_date
            self.holdings[ticker]['breakout_price'] = current_price

    def add_position(self, ticker, price, shares, threshold, buy_date):
        """添加新仓位"""
        self.holdings[ticker]['total_cost'] += price * shares
        self.holdings[ticker]['total_shares'] += shares
        self.holdings[ticker]['used_buy_thresholds'].add(threshold)
        self.holdings[ticker]['last_trade_date'] = buy_date
        
        self.holdings[ticker]['buy_batches'].append((threshold, shares, price, buy_date))
        
        if self.holdings[ticker]['first_buy_date'] is None:
            self.holdings[ticker]['first_buy_date'] = buy_date

    def start_new_cycle(self, ticker):
        """开始新的交易周期"""
        self.cycle_count[ticker] += 1
        old_breakout_date = self.holdings[ticker]['breakout_date']
        old_breakout_price = self.holdings[ticker]['breakout_price']
        
        self.holdings[ticker] = {
            'used_buy_thresholds': set(),
            'pending_sell_thresholds': set(),
            'total_cost': 0.0,
            'total_shares': 0.0,
            'first_buy_date': None,
            'breakout_date': old_breakout_date,
            'breakout_price': old_breakout_price,
            'current_cycle': self.cycle_count[ticker],
            'buy_batches': [],
            'last_trade_date': None,
            'last_sell_date': None,
        }

    def reduce_position(self, ticker, sell_shares, current_price, current_date):
        """减少仓位"""
        if sell_shares >= self.holdings[ticker]['total_shares']:
            # 只有在6、9个月止盈止损清仓时才会触发新的交易周期，6、9个月内的交易除非清仓否则不会触发新的交易周期
            self.start_new_cycle(ticker)
        else:
            sell_ratio = sell_shares / self.holdings[ticker]['total_shares']
            
            new_batches = []
            reduced_cost = 0.0
            
            for threshold, shares, price, date in self.holdings[ticker]['buy_batches']:
                batch_sell_shares = shares * sell_ratio
                remaining_shares = shares - batch_sell_shares
                reduced_cost += batch_sell_shares * price
                
                if remaining_shares > 0.1:
                    new_batches.append((threshold, remaining_shares, price, date))
            
            self.holdings[ticker]['buy_batches'] = new_batches
            self.holdings[ticker]['total_cost'] -= reduced_cost
            self.holdings[ticker]['total_shares'] -= sell_shares
            self.holdings[ticker]['last_sell_date'] = current_date

    def should_allow_new_buy(self, ticker, current_date):
        """判断是否允许新的买入操作"""
        if self.holdings[ticker]['total_shares'] == 0:
            return True
            
        if self.holdings[ticker]['last_sell_date'] is None:
            return False
            
        return True

    def calculate_profit_ratio(self, ticker, current_price):
        """计算当前浮盈比例（基于平均成本）"""
        if self.holdings[ticker]['total_shares'] == 0 or self.holdings[ticker]['total_cost'] == 0:
            return 0.0
        
        avg_cost = self.holdings[ticker]['total_cost'] / self.holdings[ticker]['total_shares']
        return (current_price - avg_cost) / avg_cost

    def next(self):
        current_date = self.datas[0].datetime.date(0)
        
        self.dates_history.append(current_date)
        self.portfolio_history.append(self.broker.getvalue())
        
        if self.benchmark_dict:
            benchmark_val_today = self.benchmark_dict.get(current_date)
            if benchmark_val_today is not None:
                normalized_benchmark = self.p.initial_capital * (benchmark_val_today / self.benchmark_start_val)
                self.benchmark_history.append(normalized_benchmark)
            elif self.benchmark_history:
                self.benchmark_history.append(self.benchmark_history[-1])

        for d in self.datas:
            if not np.isfinite(d.close[0]) or not np.isfinite(d.issue_price[0]):
                continue

            ticker = d._name
            current_price = d.close[0]
            issue_price = d.issue_price[0]
            
            if issue_price <= 0:
                continue
            
            current_shares = self.holdings[ticker]['total_shares']
            
            self.set_initial_breakout_data(ticker, current_price, current_date)
            
            breakout_price = self.holdings[ticker]['breakout_price']
            if breakout_price is None or breakout_price <= 0:
                continue
                
            return_from_breakout = (current_price - breakout_price) / breakout_price
            
            # 时间止盈止损检查
            if (current_shares > 0 and 
                self.holdings[ticker]['breakout_date'] is not None):
                
                months_since_breakout = self.get_months_diff(
                    self.holdings[ticker]['breakout_date'], current_date
                )
                
                time_to_sell = False
                
                if return_from_breakout > 0 and months_since_breakout >= self.p.profit_months_limit:
                    time_to_sell = True
                elif months_since_breakout >= self.p.loss_months_limit:
                    time_to_sell = True
                
                if time_to_sell:
                    actual_position = self.getposition(d).size
                    if actual_position > 0:
                        self.sell(data=d, size=actual_position)
                        self.sell_count += 1
                        self.reduce_position(ticker, actual_position, current_price, current_date)
                    continue


                        # 分批卖出逻辑（基于浮盈的阈值）
            if current_shares > 0:
                        # 买卖的详细规则是这样的：当开始买入时，买过的阈值就从待买列表中弹出进入已买列表，
                        # 当触发卖出操作时，将已买列表里面的阈值全部释放，起到更新待买阈值的作用
                profit_ratio = self.calculate_profit_ratio(ticker, current_price)
    
                for threshold in sorted(self.p.sell_rules.keys()):
                         # 卖出的阈值是对于浮盈的阈值，即当浮盈达到某个阈值时，卖出对应比例的仓位
                    if profit_ratio >= threshold and threshold not in self.holdings[ticker]['pending_sell_thresholds']:
                        sell_ratio = self.p.sell_rules[threshold]
                        sell_shares = int(current_shares * sell_ratio)
            
                        if sell_shares > 0:
                            self.sell(data=d, size=sell_shares)
                            self.sell_count += 1
                            self.holdings[ticker]['pending_sell_thresholds'].add(threshold)
                
                            # 当触发卖出操作时，将所有已使用的买入阈值全部释放到可用状态
                            self.holdings[ticker]['used_buy_thresholds'].clear()
                
                            self.reduce_position(ticker, sell_shares, current_price, current_date)
                            break


            # 买入逻辑：基于破发价格的跌幅，加入仓位限制
            if (self.broker.get_cash() > 0 and 
                self.holdings[ticker]['breakout_date'] is not None and
                self.should_allow_new_buy(ticker, current_date)):
                
                for threshold in sorted(self.p.buy_rules.keys(), reverse=True):
                    if (threshold not in self.holdings[ticker]['used_buy_thresholds'] and 
                        return_from_breakout <= threshold):
                        
                        buy_ratio = self.p.buy_rules[threshold]
                        target_buy_amount = self.p.initial_capital * buy_ratio
                        
                        actual_size = self.calculate_position_size_with_limit(
                            ticker, target_buy_amount, current_price
                        )
                        
                        if actual_size > 0:
                            self.buy(data=d, size=actual_size)
                            self.add_position(ticker, current_price, actual_size, threshold, current_date)
                            self.buy_count += 1
                            break

    def stop(self):
        """在回测结束时调用"""
        if not self.dates_history:
            return
            
        final_value = self.broker.getvalue()
        
        if not isinstance(final_value, (int, float)) or np.isnan(final_value) or np.isinf(final_value):
            final_value = self.p.initial_capital
        
        strategy_total_return = (final_value / self.p.initial_capital) - 1.0
        
        if np.iscomplex(strategy_total_return) or np.isnan(strategy_total_return):
            strategy_total_return = 0.0
        
        total_days = (self.dates_history[-1] - self.dates_history[0]).days
        strategy_annual_return = PerformanceAnalyzer.calculate_annual_return(
            self.p.initial_capital, final_value, total_days
        )
        
        max_drawdown = PerformanceAnalyzer.calculate_max_drawdown(self.portfolio_history)
        daily_returns = PerformanceAnalyzer.calculate_returns(self.portfolio_history)
        win_rate = PerformanceAnalyzer.calculate_win_rate(daily_returns)
        
        benchmark_final_return = 0.0
        benchmark_annual_return = 0.0
        if self.benchmark_history:
            try:
                benchmark_final_return = (self.benchmark_history[-1] / self.p.initial_capital) - 1.0
                benchmark_annual_return = PerformanceAnalyzer.calculate_annual_return(
                    self.p.initial_capital, self.benchmark_history[-1], total_days
                )
                if np.iscomplex(benchmark_final_return) or np.isnan(benchmark_final_return):
                    benchmark_final_return = 0.0
                if np.iscomplex(benchmark_annual_return) or np.isnan(benchmark_annual_return):
                    benchmark_annual_return = 0.0
            except:
                benchmark_final_return = 0.0
                benchmark_annual_return = 0.0
        
        excess_return = strategy_total_return - benchmark_final_return
        
        holdings_count = sum(1 for ticker_data in self.holdings.values() 
                           if ticker_data['total_shares'] > 0)
        
        total_cycles = sum(self.cycle_count.values())
        
        report = f"""
============================================================
       破发时间基准策略回测结果报告
============================================================
回测期间: {self.dates_history[0]} 至 {self.dates_history[-1]}
持续时间: {total_days} 天
初始资金: ¥{self.p.initial_capital:,.2f}
最终投资组合价值: ¥{final_value:,.2f}
------------------------------------------------------------

=== 表现 vs. 基准 (沪深300) ===
策略总回报率: {strategy_total_return:.2%}
策略年化回报率: {strategy_annual_return:.2%}
基准总回报率: {benchmark_final_return:.2%}
基准年化回报率: {benchmark_annual_return:.2%}
超额回报率: {excess_return:.2%}

=== 风险与交易统计 ===
最大回撤: {max_drawdown:.2%}
胜率 (按日): {win_rate:.1%}
期末持仓股票数: {holdings_count} 支
总买入次数: {self.buy_count}
总卖出次数: {self.sell_count}
总交易周期数: {total_cycles}
单股最大仓位限制: {self.p.max_position_per_stock*100:.1f}%

"""
        print(report)

        self.plot_performance()
        self.save_results_summary(report)

    def plot_performance(self):
        """绘制投资组合价值 vs 基准以及回撤图"""
        try:
            plt.rcParams['font.sans-serif'] = ['SimHei', 'DejaVu Sans']
            plt.rcParams['axes.unicode_minus'] = False
        except:
            pass

        try:
            fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(18, 12), gridspec_kw={'height_ratios': [3, 1]}, sharex=True)
            
            ax1.set_title('策略 vs. 基准指数', fontsize=16)
            ax1.plot(self.dates_history, self.portfolio_history, 
                     label='策略净值', color='red', linewidth=2)
            
            if self.benchmark_history and len(self.benchmark_history) == len(self.dates_history):
                ax1.plot(self.dates_history, self.benchmark_history, 
                         label='中证500基准', color='blue', linewidth=1.5, linestyle='--')
            
            ax1.set_ylabel('投资组合价值', fontsize=12)
            ax1.legend(loc='upper left', fontsize=12)
            ax1.grid(True, alpha=0.4)
            
            ax2.set_title('策略回撤', fontsize=14)
            portfolio_series = pd.Series(self.portfolio_history, index=self.dates_history)
            cummax = portfolio_series.cummax()
            drawdown = (portfolio_series - cummax) / cummax * 100
            
            ax2.fill_between(drawdown.index, drawdown, 0, color='orange', alpha=0.3)
            ax2.plot(drawdown.index, drawdown, color='orange', linewidth=1)
            ax2.set_xlabel('日期', fontsize=12)
            ax2.set_ylabel('回撤 (%)', fontsize=12)
            ax2.grid(True, alpha=0.4)
            
            plt.tight_layout()
            save_path = '破发时间基准策略回测图.png'
            fig.savefig(save_path, dpi=300, bbox_inches='tight')
        except:
            pass

    def save_results_summary(self, report):
        """将最终报告保存到文本文件"""
        try:
            with open('破发时间基准策略回测报告.txt', 'w', encoding='utf-8') as f:
                f.write(report)
        except:
            pass

# --- 数据获取函数 ---
def get_stock_data(ticker, issue_price, api_start_date, api_end_date, global_date_index):
    """获取股票数据并将其对齐到全局日期索引"""
    try:
        df = DataAPI.MktEqudAdjGet(ticker=ticker, 
                                   beginDate=api_start_date.strftime('%Y%m%d'), 
                                   endDate=api_end_date.strftime('%Y%m%d'), 
                                   field=['tradeDate', 'openPrice', 'highestPrice', 
                                          'lowestPrice', 'closePrice', 'turnoverVol'])
        if df.empty:
            return None
            
        df.rename(columns={
            'tradeDate': 'datetime', 'openPrice': 'open', 'highestPrice': 'high', 
            'lowestPrice': 'low', 'closePrice': 'close', 'turnoverVol': 'volume'
        }, inplace=True)
        
        df['datetime'] = pd.to_datetime(df['datetime'])
        df.set_index('datetime', inplace=True)
        
        df_reindexed = df.reindex(global_date_index)
        
        price_cols = ['open', 'high', 'low', 'close']
        df_reindexed[price_cols] = df_reindexed[price_cols].ffill()
        
        df_reindexed['volume'] = df_reindexed['volume'].fillna(0)
        
        df_reindexed['issue_price'] = issue_price
        df_reindexed['issue_price'] = df_reindexed['issue_price'].ffill()
        
        return df_reindexed
        
    except:
        return None

def get_benchmark_data(ticker, start_date, end_date):
    """获取基准指数数据"""
    try:
        df = DataAPI.MktIdxdGet(ticker=ticker, 
                               beginDate=start_date.strftime('%Y%m%d'), 
                               endDate=end_date.strftime('%Y%m%d'), 
                               field=['tradeDate', 'closeIndex'])
        if df.empty:
            return None
        
        df.rename(columns={'tradeDate': 'datetime', 'closeIndex': 'close'}, inplace=True)
        df['datetime'] = pd.to_datetime(df['datetime'])
        df.set_index('datetime', inplace=True)
        return df
        
    except:
        return None

# --- 主回测执行函数 ---
def run_backtest(excel_file=EXCEL_FILE_PATH):
    try:
        full_df = pd.read_excel(excel_file, 'Sheet1')
    except FileNotFoundError:
        print(f"错误: 在 '{excel_file}' 未找到Excel文件。请检查路径。")
        return
        
    broken_stocks_df = full_df[(full_df['限售期内是否破发'] == True) | (full_df['限售期内是否破发'] == '是')].copy()
    
    if broken_stocks_df.empty:
        print("Excel文件中未找到符合 '破发' 标准的股票。")
        return

    print(f"找到 {len(broken_stocks_df)} 支破发的股票。")
    
    global_start_date = broken_stocks_df['发行日期'].min()
    global_end_date = datetime.now()
    print(f"全局回测期间设置为 {global_start_date.date()} 至 {global_end_date.date()}。")
    
    global_date_index = pd.date_range(start=global_start_date, end=global_end_date, freq='B')

    print("正在获取中证500指数数据作为基准...")
    benchmark_data = get_benchmark_data('000905', global_start_date, global_end_date)
    if benchmark_data is not None:
        benchmark_data = benchmark_data.reindex(global_date_index).ffill()
        print("基准数据准备成功。")
    else:
        print("未能获取基准数据，回测将在无基准比较的情况下运行。")

    cerebro = bt.Cerebro(stdstats=False)
    cerebro.broker.setcash(1000000000.0)

    valid_stocks_count = 0
    print("正在准备股票数据并添加至回测引擎...")
    for i, row in broken_stocks_df.iterrows():
        ticker = str(row['代码'])[:6]
        issue_price = row['发行价格']
        
        df_stock = get_stock_data(ticker, issue_price, global_start_date, global_end_date, global_date_index)
        
        if df_stock is not None and not df_stock['close'].dropna().empty:
            data_feed = PandasDataWithIssuePrice(dataname=df_stock, name=ticker, plot=False)
            cerebro.adddata(data_feed)
            valid_stocks_count += 1
    
    if valid_stocks_count == 0:
        print("未能加载任何有效的股票数据，中止回测。")
        return

    print(f"成功向引擎中添加 {valid_stocks_count} 支股票。")

    cerebro.addstrategy(ImprovedBreakoutStrategy, 
                       initial_capital=1000000000.0,
                       benchmark_data=benchmark_data)

    print("开始执行回测...")
    
    results = cerebro.run()
    
    print("回测运行完成！")

if __name__ == "__main__":
    try:
        client = Client(token=UQER_TOKEN)
        print("Uqer客户端初始化成功。")
    
        run_backtest()
    except Exception as e:
        print(f"发生错误: {e}")