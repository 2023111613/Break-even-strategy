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

# 设置日志文件路径
LOG_FILE = 'backtest_log.txt'

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(LOG_FILE, mode='w'),
        logging.StreamHandler()
    ]
)

UQER_TOKEN = ""
EXCEL_FILE_PATH = r""

# --- 自定义数据源 ---
class PandasDataWithIssuePrice(bt.feeds.PandasData):
    lines = ('issue_price',)
    params = (('issue_price', -1),)

# --- 性能分析工具类 ---
class PerformanceAnalyzer:
    @staticmethod
    def calculate_returns(values):
        """计算收益率序列"""
        return pd.Series(values).pct_change().fillna(0)
    
    @staticmethod
    def calculate_max_drawdown(values):
        """计算最大回撤"""
        cumulative = pd.Series(values).cummax()
        drawdown = (pd.Series(values) - cumulative) / cumulative
        return abs(drawdown.min())
    
    @staticmethod
    def calculate_annual_return(start_value, end_value, days):
        """计算年化收益率"""
        if days == 0:
            return 0
        total_return = (end_value / start_value) - 1
        annual_return = (1 + total_return) ** (365.0 / days) - 1
        return annual_return
    
    @staticmethod
    def calculate_win_rate(returns):
        """计算胜率"""
        positive_days = sum(1 for r in returns if r > 0)
        total_days = len([r for r in returns if r != 0])
        return positive_days / total_days if total_days > 0 else 0

# --- 改进的核心策略 ---
class PrivatePlacementBreakStrategy(bt.Strategy):
    params = (
        ('initial_capital', 1000000.0),
        ('buy_rules', { -0.15: 0.003, -0.25: 0.001, -0.35: 0.002, -0.45: 0.002, -0.55: 0.002,-0.65:0.000,-0.75:0.000 }),
        ('sell_rules', { 0.05: 0.30, 0.10: 0.30, 0.20: 0.30, 0.30: 0.10 }),
        ('benchmark_data', None),
    )

    def __init__(self):
        self.holdings = defaultdict(lambda: {
            'positions': [], 'triggered_buy_thresholds': set(), 'triggered_sell_thresholds': {}
        })
        self.reset_count = 0
        self.buy_count = 0
        self.sell_count = 0
        self.win_trades = 0
        self.total_trades = 0
        
        # 净值记录
        self.portfolio_history = []
        self.dates_history = []
        self.benchmark_history = []
        
        # 基准数据预处理
        self.benchmark_dict = {}
        if self.p.benchmark_data is not None:
            for idx, row in self.p.benchmark_data.iterrows():
                self.benchmark_dict[idx.date()] = row['close']
        
        logging.info("=== 策略初始化完成 ===")

    def log(self, txt, dt=None):
        dt = dt or self.datas[0].datetime.date(0)
        logging.info(f'{dt.isoformat()} | {txt}')

    def next(self):
        current_date = self.datas[0].datetime.date(0)
        current_portfolio_value = self.broker.getvalue()
        
        # 记录净值
        self.dates_history.append(current_date)
        self.portfolio_history.append(current_portfolio_value)
        
        # 记录基准值
        if current_date in self.benchmark_dict:
            if not self.benchmark_history:  # 第一天
                initial_benchmark = self.benchmark_dict[current_date]
                # 正确初始化基准曲线的起点
                benchmark_start_val = self.benchmark_dict[list(self.benchmark_dict.keys())[0]]
                self.benchmark_history.append(self.p.initial_capital * (self.benchmark_dict[current_date] / benchmark_start_val))
            else:
                benchmark_start_val = self.benchmark_dict[list(self.benchmark_dict.keys())[0]]
                benchmark_return_ratio = self.benchmark_dict[current_date] / benchmark_start_val
                self.benchmark_history.append(self.p.initial_capital * benchmark_return_ratio)
        elif self.benchmark_history:
            self.benchmark_history.append(self.benchmark_history[-1])  # 保持上一个值
        # 如果benchmark_history为空，且当天不在dict中，则不添加，等待第一个有效值

        # 交易逻辑
        for d in self.datas:
            # 跳过无效数据点 (由于reindex产生的NaN)
            if not np.isfinite(d.close[0]) or not np.isfinite(d.issue_price[0]):
                continue

            ticker = d._name
            current_price = d.close[0]
            issue_price = d.issue_price[0]
            
            if issue_price <= 0:
                continue
                
            return_from_start = (current_price - issue_price) / issue_price
            
            # Reset Logic
            thresholds_to_reset = [t for t in self.holdings[ticker]['triggered_buy_thresholds'] if return_from_start > t]
            for threshold in thresholds_to_reset:
                self.holdings[ticker]['triggered_buy_thresholds'].remove(threshold)
                self.reset_count += 1
            
            # Buy Logic
            for threshold, buy_ratio in self.p.buy_rules.items():
                if (return_from_start <= threshold and 
                    threshold not in self.holdings[ticker]['triggered_buy_thresholds'] and 
                    self.broker.get_cash() > 0):
                    
                    buy_amount = self.p.initial_capital * buy_ratio
                    if buy_amount <= 0:
                        continue
                    
                    size = buy_amount / current_price
                    self.buy(data=d, size=size)
                    self.holdings[ticker]['positions'].append((current_price, size, current_date))
                    self.holdings[ticker]['triggered_buy_thresholds'].add(threshold)
                    self.buy_count += 1
                    self.log(f"买入 {ticker}: {size:.0f}股 @ ¥{current_price:.2f} | 触发: 跌幅{threshold*100:.0f}%")

            # Sell Logic
            current_position = self.getposition(d)
            if current_position and current_position.size > 0:
                for i, (buy_price, shares, buy_date) in enumerate(self.holdings[ticker]['positions'][:]):
                    if shares < 1:
                        continue
                    
                    profit_rate = (current_price - buy_price) / buy_price
                    
                    for threshold, sell_ratio in self.p.sell_rules.items():
                        position_key = (i, threshold)
                        if (profit_rate >= threshold and 
                            position_key not in self.holdings[ticker]['triggered_sell_thresholds']):
                            
                            sell_shares = shares * sell_ratio
                            if sell_shares < 1:
                                continue
                            
                            self.sell(data=d, size=sell_shares)
                            self.holdings[ticker]['positions'][i] = (buy_price, shares - sell_shares, buy_date)
                            self.holdings[ticker]['triggered_sell_thresholds'][position_key] = True
                            self.sell_count += 1
                            self.total_trades += 1
                            
                            if profit_rate > 0:
                                self.win_trades += 1
                            
                            self.log(f"卖出 {ticker}: {sell_shares:.0f}股 @ ¥{current_price:.2f} | 触发: 涨幅{threshold*100:.0f}%, 收益率: {profit_rate:.2%}")
                            break
                    else:
                        continue
                    break

    def stop(self):
        self.log(f"=== 回测结束 ===")
        
        # 确保历史记录不为空
        if not self.dates_history:
            logging.error("回测期间无任何交易日数据，无法生成报告。")
            return
            
        # 计算详细指标
        final_value = self.broker.getvalue()
        strategy_total_return = (final_value / self.p.initial_capital) - 1.0
        
        # 计算交易日数
        total_days = (self.dates_history[-1] - self.dates_history[0]).days
        strategy_annual_return = PerformanceAnalyzer.calculate_annual_return(
            self.p.initial_capital, final_value, total_days
        )
        
        # 计算最大回撤
        max_drawdown = PerformanceAnalyzer.calculate_max_drawdown(self.portfolio_history)
        
        # 计算胜率
        returns = PerformanceAnalyzer.calculate_returns(self.portfolio_history)
        win_rate = PerformanceAnalyzer.calculate_win_rate(returns)
        
        # 基准指标
        benchmark_final_return = 0
        benchmark_annual_return = 0
        if self.benchmark_history:
            benchmark_final_return = (self.benchmark_history[-1] / self.p.initial_capital) - 1.0
            benchmark_annual_return = PerformanceAnalyzer.calculate_annual_return(
                self.p.initial_capital, self.benchmark_history[-1], total_days
            )
        
        # 超额收益
        excess_return = strategy_total_return - benchmark_final_return
        
        # 持仓股票数
        holdings_count = sum(1 for ticker_data in self.holdings.values() 
                           if any(pos[1] > 0 for pos in ticker_data['positions']))
        
        # 输出详细结果
        print("\n" + "="*60)
        print("                    策略回测结果详细报告")
        print("="*60)
        print(f"回测期间: {self.dates_history[0]} 至 {self.dates_history[-1]}")
        print(f"总时长: {total_days}天")
        print(f"初始资金: ¥{self.p.initial_capital:,.2f}")
        print(f"最终资产: ¥{final_value:,.2f}")
        print("-"*60)
        
        print(f"\n=== 策略 vs 基准详细对比 ===")
        print(f"策略总收益率: {strategy_total_return:.2%}")
        print(f"策略年化收益率: {strategy_annual_return:.2%}")
        print(f"中证500总收益率: {benchmark_final_return:.2%}")
        print(f"中证500年化收益率: {benchmark_annual_return:.2%}")
        print(f"超额收益率: {excess_return:.2%}")
        print(f"最大回撤: {max_drawdown:.2%}")
        print(f"胜率 (按日): {win_rate:.1%}")
        print(f"持仓股票数 (期末): {holdings_count}")
        print(f"阈值重置次数: {self.reset_count}")
        print(f"交易次数: {self.buy_count}买/{self.sell_count}卖")
        print("="*60 + "\n")

        # 绘制图表
        self.plot_performance()
        
        # 保存详细结果到文件
        self.save_detailed_results({
            'strategy_total_return': strategy_total_return,
            'strategy_annual_return': strategy_annual_return,
            'benchmark_total_return': benchmark_final_return,
            'benchmark_annual_return': benchmark_annual_return,
            'excess_return': excess_return,
            'max_drawdown': max_drawdown,
            'win_rate': win_rate,
            'holdings_count': holdings_count,
            'reset_count': self.reset_count,
            'buy_count': self.buy_count,
            'sell_count': self.sell_count,
            'total_days': total_days
        })

    def plot_performance(self):
        """改进的绘图函数"""
        try:
            plt.rcParams['font.sans-serif'] = ['SimHei', 'DejaVu Sans']
            plt.rcParams['axes.unicode_minus'] = False
        except:
            logging.warning("警告: 未找到中文字体 'SimHei'。")

        try:
            fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(18, 12), gridspec_kw={'height_ratios': [3, 1]})
            
            # 净值曲线图
            ax1.plot(self.dates_history, self.portfolio_history, 
                    label='策略净值', color='blue', linewidth=2)
            
            if self.benchmark_history and len(self.benchmark_history) == len(self.dates_history):
                ax1.plot(self.dates_history, self.benchmark_history, 
                        label='中证500基准', color='red', linewidth=1.5, linestyle='--')
            
            ax1.set_title('策略净值 vs 中证500基准', fontsize=16)
            ax1.set_ylabel('净值', fontsize=12)
            ax1.legend(fontsize=12)
            ax1.grid(True, alpha=0.3)
            
            # 添加性能标注
            final_return = (self.portfolio_history[-1] / self.p.initial_capital - 1) * 100
            benchmark_return = (self.benchmark_history[-1] / self.p.initial_capital - 1) * 100 if self.benchmark_history else 0
            
            ax1.text(0.02, 0.98, f'策略收益: {final_return:.1f}%\n基准收益: {benchmark_return:.1f}%', 
                    transform=ax1.transAxes, fontsize=11, verticalalignment='top',
                    bbox=dict(boxstyle='round', facecolor='lightblue', alpha=0.7))
            
            # 回撤图
            portfolio_series = pd.Series(self.portfolio_history, index=self.dates_history)
            cummax = portfolio_series.cummax()
            drawdown = (portfolio_series - cummax) / cummax * 100
            
            ax2.fill_between(drawdown.index, drawdown, 0, color='red', alpha=0.3)
            ax2.plot(drawdown.index, drawdown, color='red', linewidth=1)
            ax2.set_title('策略回撤', fontsize=14)
            ax2.set_xlabel('日期', fontsize=12)
            ax2.set_ylabel('回撤 (%)', fontsize=12)
            ax2.grid(True, alpha=0.3)
            
            # 添加最大回撤标注
            if not drawdown.empty:
                max_dd_date = drawdown.idxmin()
                max_dd_value = drawdown.min()
                ax2.annotate(f'最大回撤: {max_dd_value:.1f}%', 
                            xy=(max_dd_date, max_dd_value), xytext=(max_dd_date, max_dd_value - 5),
                            textcoords='data', fontsize=10,
                            bbox=dict(boxstyle='round,pad=0.3', facecolor='yellow', alpha=0.7),
                            arrowprops=dict(arrowstyle='->', connectionstyle='arc3,rad=0'))

            plt.tight_layout()
            save_path = '策略回测图2.0.png'
            fig.savefig(save_path, dpi=300, bbox_inches='tight')
            logging.info(f"详细图表已保存到: {save_path}")
            
        except Exception as e:
            logging.error(f"【错误】生成图表时发生错误: {e}")

    def save_detailed_results(self, results):
        """保存详细结果到文件"""
        try:
            with open('detailed_backtest_results.txt', 'w', encoding='utf-8') as f:
                f.write("="*60 + "\n")
                f.write("           定增破发策略详细回测结果\n")
                f.write("="*60 + "\n")
                f.write(f"回测日期: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write(f"回测区间: {self.dates_history[0]} 至 {self.dates_history[-1]}\n")
                f.write(f"总时长: {results['total_days']}天\n\n")
                
                f.write("收益指标:\n")
                f.write(f"  策略总收益率: {results['strategy_total_return']:.2%}\n")
                f.write(f"  策略年化收益率: {results['strategy_annual_return']:.2%}\n")
                f.write(f"  基准总收益率: {results['benchmark_total_return']:.2%}\n")
                f.write(f"  基准年化收益率: {results['benchmark_annual_return']:.2%}\n")
                f.write(f"  超额收益率: {results['excess_return']:.2%}\n\n")
                
                f.write("风险指标:\n")
                f.write(f"  最大回撤: {results['max_drawdown']:.2%}\n")
                f.write(f"  胜率 (按日): {results['win_rate']:.1%}\n\n")
                
                f.write("交易统计:\n")
                f.write(f"  买入次数: {results['buy_count']}\n")
                f.write(f"  卖出次数: {results['sell_count']}\n")
                f.write(f"  阈值重置次数: {results['reset_count']}\n")
                f.write(f"  持仓股票数 (期末): {results['holdings_count']}\n")
                
            logging.info("详细结果已保存到: detailed_backtest_results.txt")
        except Exception as e:
            logging.error(f"保存详细结果时出错: {e}")

# --- 数据获取函数（修改版，解决回测周期问题） ---
def get_stock_data(ticker, issue_price, api_start_date, api_end_date, global_date_index):
    """
    获取股票数据，并将其重新索引到全局日期范围，用NaN填充缺失值。
    然后向前填充价格列，以确保估值不因非交易日而NaN。
    """
    try:
        # 1. 从API获取尽可能多的数据
        df = DataAPI.MktEqudAdjGet(ticker=ticker, 
                                   beginDate=api_start_date.strftime('%Y%m%d'), 
                                   endDate=api_end_date.strftime('%Y%m%d'), 
                                   field=['tradeDate', 'openPrice', 'highestPrice', 
                                          'lowestPrice', 'closePrice', 'turnoverVol'])
        if df.empty:
            logging.warning(f"获取股票 {ticker} 数据为空，跳过。")
            return None
            
        df.rename(columns={
            'tradeDate': 'datetime', 'openPrice': 'open', 'highestPrice': 'high', 
            'lowestPrice': 'low', 'closePrice': 'close', 'turnoverVol': 'volume'
        }, inplace=True)
        
        df['datetime'] = pd.to_datetime(df['datetime'])
        df.set_index('datetime', inplace=True)
        
        # 2. 重新索引到全局日期索引
        df_reindexed = df.reindex(global_date_index)
        
        # 3. 向前填充价格列（close, open, high, low），以处理非交易日
        price_columns = ['open', 'high', 'low', 'close']
        df_reindexed[price_columns] = df_reindexed[price_columns].ffill()
        
        # 4. volume 在缺失日填充为 0
        df_reindexed['volume'] = df_reindexed['volume'].fillna(0)
        
        # 5. issue_price 是一个静态值，只在股票实际交易的日期范围内填充，然后 ffill 以覆盖后续缺失
        start_valid_date = df.index.min()
        end_valid_date = df.index.max()
        df_reindexed.loc[start_valid_date:end_valid_date, 'issue_price'] = issue_price
        df_reindexed['issue_price'] = df_reindexed['issue_price'].ffill()  # 填充后续（如果有退市等）
        
        return df_reindexed
        
    except Exception as e:
        logging.error(f"处理股票 {ticker} 数据时发生严重错误: {e}")
        return None

def get_benchmark_data(ticker, start_date, end_date):
    """获取基准数据"""
    try:
        df = DataAPI.MktIdxdGet(ticker=ticker, 
                               beginDate=start_date.strftime('%Y%m%d'), 
                               endDate=end_date.strftime('%Y%m%d'), 
                               field=['tradeDate', 'openIndex', 'highestIndex', 
                                     'lowestIndex', 'closeIndex', 'turnoverVol'])
        if df.empty:
            return None
        
        df.rename(columns={
            'tradeDate': 'datetime', 'openIndex': 'open', 'highestIndex': 'high', 
            'lowestIndex': 'low', 'closeIndex': 'close', 'turnoverVol': 'volume'
        }, inplace=True)
        
        df['datetime'] = pd.to_datetime(df['datetime'])
        df.set_index('datetime', inplace=True)
        return df
        
    except Exception as e:
        logging.error(f"获取基准数据失败: {e}")
        return None

# --- 主函数：完整版回测（修改版） ---
def run_backtest(excel_file=EXCEL_FILE_PATH):
    # 读取Excel数据
    try:
        full_df = pd.read_excel(excel_file, 'Sheet1')
    except FileNotFoundError:
        logging.error(f"错误：无法找到Excel文件 '{excel_file}'。请检查路径是否正确。")
        return
        
    broken_stocks_df = full_df[(full_df['限售期内是否破发'] == True) | (full_df['限售期内是否破发'] == '是')].copy()
    
    if broken_stocks_df.empty:
        logging.error("Excel文件中没有找到满足'限售期内是否破发'条件的股票。")
        return

    logging.info(f"原始破发股票数量: {len(broken_stocks_df)}")
    
    # ------------------- 核心修改点 1: 确定全局日期范围 -------------------
    # 设置回测日期范围 - 从最早的发行日到今天
    # 确保我们有一个固定的、最长的回测周期
    global_start_date = broken_stocks_df['发行日期'].min() 
    global_end_date = datetime.now()
    
    logging.info(f"全局回测日期范围: {global_start_date.date()} 到 {global_end_date.date()}")
    
    # 创建一个包含所有交易日的全局日期索引
    # 注意：更稳健的方式是获取此期间的交易日历，但为了简化，直接用date_range也可以
    global_date_index = pd.date_range(start=global_start_date, end=global_end_date, freq='B') # 'B' = Business day

    # 获取基准数据 (使用全局日期)
    logging.info("获取中证500基准数据...")
    benchmark_data = get_benchmark_data('000905', global_start_date, global_end_date)
    if benchmark_data is not None:
        # 基准数据也需要重新索引，以防有交易日缺失，并向前填充缺失值
        benchmark_data = benchmark_data.reindex(global_date_index).ffill()
        logging.info(f"基准数据准备完成，覆盖周期: {benchmark_data.index.min().date()} 到 {benchmark_data.index.max().date()}")
    else:
        logging.warning("警告: 基准数据获取失败")

    # 初始化回测引擎
    cerebro = bt.Cerebro(stdstats=False) # 关闭默认绘图，使用自定义的
    cerebro.broker.setcash(1000000.0)

    # 添加股票数据
    valid_stocks = 0
    failed_stocks = 0
    
    logging.info("开始添加已重新索引的股票数据...")
    for i, (_, row) in enumerate(broken_stocks_df.iterrows()):
        if i % 50 == 0 and i > 0:
            logging.info(f"处理进度: {i}/{len(broken_stocks_df)}")
        
        ticker = str(row['代码'])[:6]
        issue_price = row['发行价格']
        
        # ------------------- 核心修改点 2: 调用新的数据函数 -------------------
        # 使用全局日期索引来“填充”数据
        df_stock = get_stock_data(ticker, issue_price, global_start_date, global_end_date, global_date_index)
        
        if df_stock is not None and not df_stock.dropna(subset=['close']).empty:
            # 确保即使填充后，股票本身还是有有效数据的
            # plot=False 在股票数量多时至关重要，否则会消耗大量内存和时间
            data_feed = PandasDataWithIssuePrice(dataname=df_stock, name=ticker, plot=False)
            cerebro.adddata(data_feed)
            valid_stocks += 1
        else:
            logging.warning(f"股票 {ticker} 数据处理后无效，已跳过。")
            failed_stocks += 1
    
    if valid_stocks == 0:
        logging.error("没有成功加载任何股票数据，回测无法进行。")
        return

    logging.info(f"数据加载完成:")
    logging.info(f"  成功加载股票: {valid_stocks}只")
    logging.info(f"  加载失败股票: {failed_stocks}只")


    # 添加策略
    cerebro.addstrategy(PrivatePlacementBreakStrategy, 
                       initial_capital=1000000.0,
                       benchmark_data=benchmark_data)

    # 运行回测
    logging.info("="*50)
    logging.info("开始运行回测... (这可能需要几分钟)")
    logging.info("="*50)
    
    results = cerebro.run()
    
    logging.info("回测运行完成!")

if __name__ == "__main__":
    try:
        client = Client(token=UQER_TOKEN)
        logging.info("Uqer客户端初始化成功")
    except Exception as e:
        logging.error(f"Uqer初始化失败: {e}")
        exit()

    run_backtest()
