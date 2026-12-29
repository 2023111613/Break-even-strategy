
import matplotlib

matplotlib.use('Agg')

import backtrader as bt
import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from collections import defaultdict
import warnings
import logging
import os

warnings.filterwarnings('ignore')

from uqer import Client, DataAPI
import matplotlib.pyplot as plt

# --- 日志设置 ---
LOG_FILE = '改进版破发策略回测日志.txt'

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(LOG_FILE, mode='w', encoding='utf-8'),
        logging.StreamHandler()
    ]
)

# --- 常量 ---
UQER_TOKEN = ""
EXCEL_FILE_PATH = r""

# --- 包含发行价的自定义数据馈送 ---
class PandasDataWithIssuePrice(bt.feeds.PandasData):
    """自定义数据馈送，为每个K线数据包含issue_price"""
    lines = ('issue_price',)
    params = (('issue_price', -1),)

# --- 修复后的性能分析工具类 ---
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
            
            # 确保返回实数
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
            
            # 确保返回实数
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

# --- 改进版破发时间基准策略 ---
class ImprovedBreakoutStrategy(bt.Strategy):
    params = (
        ('initial_capital', 10000000000.0),  # 100亿初始资金
        # 买入规则：基于较发行价的跌幅
        ('buy_rules', {
            -0.15: 0.001, -0.25: 0.002, -0.35: 0.002, 
            -0.45: 0.002, -0.55: 0.002, -0.65: 0.003, -0.75: 0.004
        }),
        # 卖出规则：基于较买入价的涨幅，分批卖出比例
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
            'used_buy_thresholds': set(),  # 已使用的买入阈值
            'total_cost': 0.0,            # 总成本
            'total_shares': 0.0,          # 总股数
            'first_buy_date': None,       # 首次买入日期
            'breakout_date': None,        # 破发日期（首次跌破发行价的日期）
            'current_cycle': 1,           # 当前交易周期数
        })
        
        # 记录每只股票是否已经破发过（用于检测破发时刻）
        self.breakout_detected = defaultdict(bool)
        
        # 统计数据
        self.buy_count = 0
        self.sell_count = 0
        self.cycle_count = defaultdict(int)  # 每只股票的交易周期计数
        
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
        
        logging.info("=== 改进版破发时间基准策略初始化完成 ===")

    def log(self, txt, dt=None):
        """策略的日志记录函数"""
        dt = dt or self.datas[0].datetime.date(0)
        logging.info(f'{dt.isoformat()} | {txt}')

    def get_months_diff(self, date1, date2):
        """计算两个日期之间的月份差"""
        return (date2.year - date1.year) * 12 + date2.month - date1.month

    def get_avg_cost(self, ticker):
        """获取加权平均成本"""
        if self.holdings[ticker]['total_shares'] > 0:
            return self.holdings[ticker]['total_cost'] / self.holdings[ticker]['total_shares']
        return 0.0

    def detect_and_set_breakout(self, ticker, current_price, issue_price, current_date):
        """检测并设置破发时间"""
        # 如果价格跌破发行价且之前没有检测到破发
        if current_price < issue_price and not self.breakout_detected[ticker]:
            self.holdings[ticker]['breakout_date'] = current_date
            self.breakout_detected[ticker] = True
            self.log(f"{ticker} 检测到破发: 当前价格 ¥{current_price:.2f} < 发行价格 ¥{issue_price:.2f}")
            return True
        return False

    def add_position(self, ticker, price, shares, threshold, buy_date):
        """添加新仓位"""
        self.holdings[ticker]['total_cost'] += price * shares
        self.holdings[ticker]['total_shares'] += shares
        self.holdings[ticker]['used_buy_thresholds'].add(threshold)
        
        if self.holdings[ticker]['first_buy_date'] is None:
            self.holdings[ticker]['first_buy_date'] = buy_date

    def start_new_cycle(self, ticker):
        """开始新的交易周期"""
        self.cycle_count[ticker] += 1
        self.holdings[ticker] = {
            'used_buy_thresholds': set(),
            'total_cost': 0.0,
            'total_shares': 0.0,
            'first_buy_date': None,
            'breakout_date': None,
            'current_cycle': self.cycle_count[ticker],
        }
        # 重置破发检测状态，允许检测新的破发
        self.breakout_detected[ticker] = False
        self.log(f"{ticker} 开始第 {self.cycle_count[ticker]} 个交易周期")

    def reduce_position(self, ticker, sell_shares):
        """减少仓位"""
        if sell_shares >= self.holdings[ticker]['total_shares']:
            # 全部卖出，准备开始新周期
            self.log(f"{ticker} 第 {self.holdings[ticker]['current_cycle']} 个周期完全清仓")
            self.start_new_cycle(ticker)
        else:
            # 部分卖出，按比例减少成本
            avg_cost = self.get_avg_cost(ticker)
            self.holdings[ticker]['total_cost'] -= avg_cost * sell_shares
            self.holdings[ticker]['total_shares'] -= sell_shares

    def next(self):
        current_date = self.datas[0].datetime.date(0)
        
        # 记录每日投资组合和基准价值
        self.dates_history.append(current_date)
        self.portfolio_history.append(self.broker.getvalue())
        
        if self.benchmark_dict:
            benchmark_val_today = self.benchmark_dict.get(current_date)
            if benchmark_val_today is not None:
                normalized_benchmark = self.p.initial_capital * (benchmark_val_today / self.benchmark_start_val)
                self.benchmark_history.append(normalized_benchmark)
            elif self.benchmark_history:
                self.benchmark_history.append(self.benchmark_history[-1])

        # --- 主要交易逻辑 ---
        for d in self.datas:
            if not np.isfinite(d.close[0]) or not np.isfinite(d.issue_price[0]):
                continue

            ticker = d._name
            current_price = d.close[0]
            issue_price = d.issue_price[0]
            
            if issue_price <= 0:
                continue
            
            return_from_issue = (current_price - issue_price) / issue_price
            current_shares = self.holdings[ticker]['total_shares']
            
            # 检测破发时刻
            self.detect_and_set_breakout(ticker, current_price, issue_price, current_date)
            
            # --- 时间止盈止损检查（基于破发时间） ---
            if (current_shares > 0 and 
                self.holdings[ticker]['breakout_date'] is not None):
                
                avg_cost = self.get_avg_cost(ticker)
                months_since_breakout = self.get_months_diff(
                    self.holdings[ticker]['breakout_date'], current_date
                )
                profit_rate = (current_price - avg_cost) / avg_cost
                
                time_to_sell = False
                sell_reason = ""
                
                # 基于破发时间的止盈止损
                if profit_rate > 0 and months_since_breakout >= self.p.profit_months_limit:
                    time_to_sell = True
                    sell_reason = f"破发后盈利{self.p.profit_months_limit}个月时间止盈"
                elif months_since_breakout >= self.p.loss_months_limit:
                    time_to_sell = True
                    sell_reason = f"破发后{self.p.loss_months_limit}个月时间止损"
                
                if time_to_sell:
                    # 全部卖出
                    actual_position = self.getposition(d).size
                    if actual_position > 0:
                        self.sell(data=d, size=actual_position)
                        self.sell_count += 1
                        profit = (current_price - avg_cost) * actual_position
                        self.log(f"卖出 {ticker}[周期{self.holdings[ticker]['current_cycle']}]: {actual_position:.0f} 股 @ ¥{current_price:.2f} | "
                                f"{sell_reason}, 盈亏: ¥{profit:,.0f} ({profit_rate:.2%})")
                        
                        self.reduce_position(ticker, actual_position)
                    continue

            # --- 分批卖出逻辑（价格触发） ---
            if current_shares > 0:
                avg_cost = self.get_avg_cost(ticker)
                profit_rate = (current_price - avg_cost) / avg_cost
                
                for threshold in sorted(self.p.sell_rules.keys()):
                    if profit_rate >= threshold:
                        sell_ratio = self.p.sell_rules[threshold]
                        sell_shares = int(current_shares * sell_ratio)
                        
                        if sell_shares > 0:
                            self.sell(data=d, size=sell_shares)
                            self.sell_count += 1
                            
                            profit = (current_price - avg_cost) * sell_shares
                            self.log(f"分批卖出 {ticker}[周期{self.holdings[ticker]['current_cycle']}]: {sell_shares:.0f} 股 @ ¥{current_price:.2f} | "
                                    f"触发: 较平均成本上涨 {threshold*100:.0f}%, 卖出{sell_ratio*100:.0f}%, "
                                    f"盈亏: ¥{profit:,.0f}")
                            
                            self.reduce_position(ticker, sell_shares)
                        break  # 只触发一个卖出阈值

            # --- 买入逻辑：基于破发后的阈值买入 ---
            if (self.broker.get_cash() > 0 and 
                self.holdings[ticker]['breakout_date'] is not None):  # 只在破发后才能买入
                
                # 找到可以买入的最高阈值（跌幅最小的）
                available_thresholds = []
                for threshold in sorted(self.p.buy_rules.keys(), reverse=True):
                    if (threshold not in self.holdings[ticker]['used_buy_thresholds'] and 
                        return_from_issue <= threshold):
                        available_thresholds.append(threshold)
                
                if available_thresholds:
                    target_threshold = available_thresholds[0]
                    buy_ratio = self.p.buy_rules[target_threshold]
                    buy_amount = self.p.initial_capital * buy_ratio
                    
                    if buy_amount > 1000:
                        size = buy_amount / current_price
                        self.buy(data=d, size=size)
                        
                        self.add_position(ticker, current_price, size, target_threshold, current_date)
                        
                        self.buy_count += 1
                        self.log(f"买入 {ticker}[周期{self.holdings[ticker]['current_cycle']}]: {size:.0f} 股 @ ¥{current_price:.2f} | "
                                f"触发阈值: 较发行价下跌 {abs(target_threshold)*100:.0f}% | "
                                f"破发后 {self.get_months_diff(self.holdings[ticker]['breakout_date'], current_date)} 个月")

    def stop(self):
        """在回测结束时调用"""
        self.log(f"=== 改进版破发时间基准策略回测结束 ===")
        
        if not self.dates_history:
            logging.error("回测期间无交易数据，无法生成报告。")
            return
            
        # --- 最终性能计算 ---
        final_value = self.broker.getvalue()
        
        # 数据验证和清理
        if not isinstance(final_value, (int, float)) or np.isnan(final_value) or np.isinf(final_value):
            final_value = self.p.initial_capital
            logging.warning("最终价值数据异常，使用初始资金作为默认值")
        
        strategy_total_return = (final_value / self.p.initial_capital) - 1.0
        
        # 确保返回值为实数
        if np.iscomplex(strategy_total_return) or np.isnan(strategy_total_return):
            strategy_total_return = 0.0
        
        total_days = (self.dates_history[-1] - self.dates_history[0]).days
        strategy_annual_return = PerformanceAnalyzer.calculate_annual_return(
            self.p.initial_capital, final_value, total_days
        )
        
        max_drawdown = PerformanceAnalyzer.calculate_max_drawdown(self.portfolio_history)
        daily_returns = PerformanceAnalyzer.calculate_returns(self.portfolio_history)
        win_rate = PerformanceAnalyzer.calculate_win_rate(daily_returns)
        
        # 基准指标
        benchmark_final_return = 0.0
        benchmark_annual_return = 0.0
        if self.benchmark_history:
            try:
                benchmark_final_return = (self.benchmark_history[-1] / self.p.initial_capital) - 1.0
                benchmark_annual_return = PerformanceAnalyzer.calculate_annual_return(
                    self.p.initial_capital, self.benchmark_history[-1], total_days
                )
                # 确保为实数
                if np.iscomplex(benchmark_final_return) or np.isnan(benchmark_final_return):
                    benchmark_final_return = 0.0
                if np.iscomplex(benchmark_annual_return) or np.isnan(benchmark_annual_return):
                    benchmark_annual_return = 0.0
            except:
                benchmark_final_return = 0.0
                benchmark_annual_return = 0.0
        
        excess_return = strategy_total_return - benchmark_final_return
        
        # 计算持仓股票数量和交易周期统计
        holdings_count = sum(1 for ticker_data in self.holdings.values() 
                           if ticker_data['total_shares'] > 0)
        
        total_cycles = sum(self.cycle_count.values())
        
        # --- 打印最终报告 ---
        report = f"""
============================================================
            改进版破发时间基准策略回测结果报告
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

=== 改进版策略特点 ===
✓ 破发时间基准: 以首次跌破发行价时间为基准计算持有期限
✓ 多轮交易支持: 清仓后可开启新的交易周期
✓ 周期独立性: 每个周期独立计算6个月止盈/9个月止损
✓ 分批买卖: 同一阈值只买一次，不同涨幅按比例卖出

时间止盈: 破发后盈利{self.p.profit_months_limit}个月自动清仓
时间止损: 破发后最长{self.p.loss_months_limit}个月自动清仓
============================================================
"""
        print(report)
        logging.info(report)

        # 绘制并保存结果
        self.plot_performance()
        self.save_results_summary(report)

    def plot_performance(self):
        """绘制投资组合价值 vs 基准以及回撤图"""
        try:
            plt.rcParams['font.sans-serif'] = ['SimHei', 'DejaVu Sans']
            plt.rcParams['axes.unicode_minus'] = False
        except Exception as e:
            logging.warning(f"无法设置中文字体。错误: {e}")

        try:
            fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(18, 12), gridspec_kw={'height_ratios': [3, 1]}, sharex=True)
            
            # --- 资金曲线图 ---
            ax1.set_title('改进版破发时间基准策略净值 vs. 基准指数', fontsize=16)
            ax1.plot(self.dates_history, self.portfolio_history, 
                     label='策略净值', color='red', linewidth=2)
            
            if self.benchmark_history and len(self.benchmark_history) == len(self.dates_history):
                ax1.plot(self.dates_history, self.benchmark_history, 
                         label='沪深300基准', color='blue', linewidth=1.5, linestyle='--')
            
            ax1.set_ylabel('投资组合价值', fontsize=12)
            ax1.legend(loc='upper left', fontsize=12)
            ax1.grid(True, alpha=0.4)
            
            # --- 回撤图 ---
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
            save_path = '改进版破发时间基准策略回测图.png'
            fig.savefig(save_path, dpi=300, bbox_inches='tight')
            logging.info(f"业绩表现图已保存至: {save_path}")
            
        except Exception as e:
            logging.error(f"生成业绩表现图时出错: {e}")

    def save_results_summary(self, report):
        """将最终报告保存到文本文件"""
        try:
            with open('改进版破发时间基准策略回测报告.txt', 'w', encoding='utf-8') as f:
                f.write(report)
            logging.info("摘要报告已保存至: 改进版破发时间基准策略回测报告.txt")
        except Exception as e:
            logging.error(f"保存摘要报告时出错: {e}")

# --- 数据获取函数保持不变 ---
def get_stock_data(ticker, issue_price, api_start_date, api_end_date, global_date_index):
    """获取股票数据并将其对齐到全局日期索引"""
    try:
        df = DataAPI.MktEqudAdjGet(ticker=ticker, 
                                   beginDate=api_start_date.strftime('%Y%m%d'), 
                                   endDate=api_end_date.strftime('%Y%m%d'), 
                                   field=['tradeDate', 'openPrice', 'highestPrice', 
                                          'lowestPrice', 'closePrice', 'turnoverVol'])
        if df.empty:
            logging.warning(f"在给定期间内未找到股票 {ticker} 的数据。")
            return None
            
        df.rename(columns={
            'tradeDate': 'datetime', 'openPrice': 'open', 'highestPrice': 'high', 
            'lowestPrice': 'low', 'closePrice': 'close', 'turnoverVol': 'volume'
        }, inplace=True)
        
        df['datetime'] = pd.to_datetime(df['datetime'])
        df.set_index('datetime', inplace=True)
        
        # 对齐到全局日期索引
        df_reindexed = df.reindex(global_date_index)
        
        # 向前填充价格数据以处理非交易日
        price_cols = ['open', 'high', 'low', 'close']
        df_reindexed[price_cols] = df_reindexed[price_cols].ffill()
        
        # 用0填充缺失的交易量
        df_reindexed['volume'] = df_reindexed['volume'].fillna(0)
        
        # 添加并向前填充静态的发行价
        df_reindexed['issue_price'] = issue_price
        df_reindexed['issue_price'] = df_reindexed['issue_price'].ffill()
        
        return df_reindexed
        
    except Exception as e:
        logging.error(f"处理股票 {ticker} 数据时出错: {e}")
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
        
    except Exception as e:
        logging.error(f"获取基准数据失败: {e}")
        return None

# --- 主回测执行函数 ---
def run_backtest(excel_file=EXCEL_FILE_PATH):
    try:
        full_df = pd.read_excel(excel_file, 'Sheet1')
    except FileNotFoundError:
        logging.error(f"错误: 在 '{excel_file}' 未找到Excel文件。请检查路径。")
        return
        
    broken_stocks_df = full_df[(full_df['限售期内是否破发'] == True) | (full_df['限售期内是否破发'] == '是')].copy()
    
    if broken_stocks_df.empty:
        logging.error("Excel文件中未找到符合 '破发' 标准的股票。")
        return

    logging.info(f"找到 {len(broken_stocks_df)} 支破发的股票。")
    
    # 定义全局回测周期
    global_start_date = broken_stocks_df['发行日期'].min()
    global_end_date = datetime.now()
    logging.info(f"全局回测期间设置为 {global_start_date.date()} 至 {global_end_date.date()}。")
    
    # 创建全局工作日日期索引
    global_date_index = pd.date_range(start=global_start_date, end=global_end_date, freq='B')

    # 获取并准备基准数据
    logging.info("正在获取沪深300指数数据作为基准...")
    benchmark_data = get_benchmark_data('000300', global_start_date, global_end_date)
    if benchmark_data is not None:
        benchmark_data = benchmark_data.reindex(global_date_index).ffill()
        logging.info("基准数据准备成功。")
    else:
        logging.warning("未能获取基准数据，回测将在无基准比较的情况下运行。")

    # 初始化backtrader引擎
    cerebro = bt.Cerebro(stdstats=False)
    cerebro.broker.setcash(10000000000.0)  # 设置为100亿初始资金


    # 向Cerebro添加股票数据
    valid_stocks_count = 0
    logging.info("正在准备股票数据并添加至回测引擎...")
    for i, row in broken_stocks_df.iterrows():
        ticker = str(row['代码'])[:6]
        issue_price = row['发行价格']
        
        df_stock = get_stock_data(ticker, issue_price, global_start_date, global_end_date, global_date_index)
        
        if df_stock is not None and not df_stock['close'].dropna().empty:
            data_feed = PandasDataWithIssuePrice(dataname=df_stock, name=ticker, plot=False)
            cerebro.adddata(data_feed)
            valid_stocks_count += 1
    
    if valid_stocks_count == 0:
        logging.error("未能加载任何有效的股票数据，中止回测。")
        return

    logging.info(f"成功向引擎中添加 {valid_stocks_count} 支股票。")

    # 向Cerebro添加策略
    cerebro.addstrategy(ImprovedBreakoutStrategy, 
                       initial_capital=1000000.0,
                       benchmark_data=benchmark_data)

    # 运行回测
    logging.info("="*50)
    logging.info("开始执行回测... 这可能需要几分钟时间。")
    logging.info("="*50)
    
    results = cerebro.run()
    
    logging.info("回测运行完成！")

if __name__ == "__main__":
    try:
        client = Client(token=UQER_TOKEN)
        logging.info("Uqer客户端初始化成功。")
    except Exception as e:
        logging.error(f"Uqer客户端初始化失败: {e}")
        exit()

    run_backtest()
#加入时间上的止盈止损，6个月盈利直接清仓，损失宽限3个月
#交易规则改变，一次买对应一次卖，卖后再进行下一次的操作
#10亿初始金额