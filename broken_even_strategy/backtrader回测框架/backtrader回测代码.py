import matplotlib
matplotlib.use('Agg')

import backtrader as bt
import pandas as pd
from datetime import datetime, timedelta
from collections import defaultdict
import warnings
import logging
import os
import numpy as np

warnings.filterwarnings('ignore')

from uqer import Client, DataAPI
import matplotlib.pyplot as plt

# 设置日志文件路径
LOG_FILE = 'backtest_log.txt'

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(message)s',
    handlers=[
        logging.FileHandler(LOG_FILE, mode='w'),
        logging.StreamHandler()
    ]
)

UQER_TOKEN = ""
EXCEL_FILE_PATH = r"C:"

# --- 自定义数据源 ---
class PandasDataWithIssuePrice(bt.feeds.PandasData):
    lines = ('issue_price',)
    params = (('issue_price', -1),)

# --- 改进的策略：每日记录净值 ---
class PrivatePlacementBreakStrategy(bt.Strategy):
    params = (
        ('initial_capital', 1000000.0),
        ('buy_rules', { -0.15: 0.001, -0.25: 0.002, -0.35: 0.002, -0.45: 0.002, -0.55: 0.002,-0.65:0.003,-0.75:0.004 }),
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
        
        # 每日净值记录
        self.daily_records = []
        self.start_date = None
        self.benchmark_start_value = None
        
        logging.info("=== 策略初始化完成 ===")

    def log(self, txt, dt=None):
        dt = dt or self.datas[0].datetime.date(0)
        logging.info(f'{dt.isoformat()} | {txt}')

    def next(self):
        current_date = self.datas[0].datetime.date(0)
        current_portfolio_value = self.broker.getvalue()
        
        if self.start_date is None:
            self.start_date = current_date
        
        # 获取基准数据
        benchmark_value = None
        if self.p.benchmark_data is not None:
            try:
                benchmark_close = None
                # 查找最接近当前日期的基准数据
                available_dates = self.p.benchmark_data.index
                matching_dates = [d for d in available_dates if d.date() <= current_date]
                if matching_dates:
                    latest_date = max(matching_dates)
                    benchmark_close = self.p.benchmark_data.loc[latest_date, 'close']
                    
                if benchmark_close is not None:
                    if self.benchmark_start_value is None:
                        self.benchmark_start_value = benchmark_close
                    benchmark_value = (benchmark_close / self.benchmark_start_value) * self.p.initial_capital
            except:
                benchmark_value = None
        
        # 记录每日数据
        daily_record = {
            'date': current_date,
            'portfolio_value': current_portfolio_value,
            'benchmark_value': benchmark_value,
            'total_cash': self.broker.get_cash(),
            'total_positions': len([d for d in self.datas if self.getposition(d).size > 0 and d._name != 'benchmark']),
            'buy_count_cumulative': self.buy_count,
            'sell_count_cumulative': self.sell_count,
            'reset_count_cumulative': self.reset_count
        }
        self.daily_records.append(daily_record)
        
        # 交易逻辑（保持不变）
        for d in self.datas:
            if d._name == 'benchmark': continue
            ticker, current_price, issue_price = d._name, d.close[0], d.issue_price[0]
            if issue_price <= 0: continue
            return_from_start = (current_price - issue_price) / issue_price
            
            # Reset Logic
            thresholds_to_reset = [t for t in self.holdings[ticker]['triggered_buy_thresholds'] if return_from_start > t]
            for threshold in thresholds_to_reset:
                self.holdings[ticker]['triggered_buy_thresholds'].remove(threshold)
                self.reset_count += 1
            
            # Buy Logic
            for threshold, buy_ratio in self.p.buy_rules.items():
                if (return_from_start <= threshold and threshold not in self.holdings[ticker]['triggered_buy_thresholds'] and self.broker.get_cash() > 0):
                    buy_amount = self.p.initial_capital * buy_ratio
                    if buy_amount <= 0: continue
                    size = buy_amount / current_price
                    self.buy(data=d, size=size)
                    self.holdings[ticker]['positions'].append((current_price, size, current_date))
                    self.holdings[ticker]['triggered_buy_thresholds'].add(threshold)
                    self.buy_count += 1
                    self.log(f"买入 {ticker}: {size:.0f}股 @ ¥{current_price:.2f} | 触发: 跌幅{threshold*100:.0f}%")

            # Sell Logic
            if self.getposition(d).size > 0:
                for i, (buy_price, shares, buy_date) in enumerate(self.holdings[ticker]['positions'][:]):
                    if shares < 1: continue
                    profit_rate = (current_price - buy_price) / buy_price
                    for threshold, sell_ratio in self.p.sell_rules.items():
                        position_key = (i, threshold)
                        if profit_rate >= threshold and position_key not in self.holdings[ticker]['triggered_sell_thresholds']:
                            sell_shares = shares * sell_ratio
                            if sell_shares < 1: continue
                            self.sell(data=d, size=sell_shares)
                            self.holdings[ticker]['positions'][i] = (buy_price, shares - sell_shares, buy_date)
                            self.holdings[ticker]['triggered_sell_thresholds'][position_key] = True
                            self.sell_count += 1
                            self.log(f"卖出 {ticker}: {sell_shares:.0f}股 @ ¥{current_price:.2f} | 触发: 涨幅{threshold*100:.0f}%, 收益率: {profit_rate:.2%}")
                            break
                    else: continue
                    break

    def stop(self):
        self.log(f"=== 回测结束 ===")
        
        # 保存每日净值到Excel
        self.save_daily_records_to_excel()
        
        # 计算详细指标
        self.calculate_and_print_detailed_results()
        
        # 绘图
        self.plot_performance()

    def save_daily_records_to_excel(self):
        """保存每日净值记录到Excel"""
        try:
            df_daily = pd.DataFrame(self.daily_records)
            df_daily['portfolio_return'] = (df_daily['portfolio_value'] / df_daily['portfolio_value'].iloc[0] - 1) * 100
            
            if df_daily['benchmark_value'].notna().any():
                df_daily['benchmark_return'] = (df_daily['benchmark_value'] / df_daily['benchmark_value'].dropna().iloc[0] - 1) * 100
                df_daily['excess_return'] = df_daily['portfolio_return'] - df_daily['benchmark_return']
            
            # 保存到Excel
            excel_path = '每日净值记录.xlsx'
            with pd.ExcelWriter(excel_path, engine='openpyxl') as writer:
                df_daily.to_excel(writer, sheet_name='每日净值', index=False)
                
                # 添加汇总统计
                summary_data = {
                    '指标': ['开始日期', '结束日期', '总交易日', '策略总收益率', '基准总收益率', '最终净值', '最大回撤', 
                            '买入次数', '卖出次数', '重置次数', '最终持仓数'],
                    '值': [
                        df_daily['date'].iloc[0].strftime('%Y-%m-%d'),
                        df_daily['date'].iloc[-1].strftime('%Y-%m-%d'),
                        len(df_daily),
                        f"{df_daily['portfolio_return'].iloc[-1]:.2f}%",
                        f"{df_daily['benchmark_return'].iloc[-1]:.2f}%" if 'benchmark_return' in df_daily.columns else 'N/A',
                        f"¥{df_daily['portfolio_value'].iloc[-1]:,.2f}",
                        f"{self.calculate_max_drawdown(df_daily['portfolio_value']):.2f}%",
                        self.buy_count,
                        self.sell_count,
                        self.reset_count,
                        df_daily['total_positions'].iloc[-1]
                    ]
                }
                pd.DataFrame(summary_data).to_excel(writer, sheet_name='汇总统计', index=False)
            
            logging.info(f"每日净值记录已保存到: {excel_path}")
            return df_daily
            
        except Exception as e:
            logging.info(f"保存每日记录失败: {e}")
            return pd.DataFrame(self.daily_records)

    def calculate_max_drawdown(self, values):
        """计算最大回撤"""
        peak = values.expanding(min_periods=1).max()
        drawdown = (values - peak) / peak * 100
        return abs(drawdown.min())

    def calculate_and_print_detailed_results(self):
        """计算并打印详细结果"""
        df_records = pd.DataFrame(self.daily_records)
        
        # 基本指标
        initial_value = self.p.initial_capital
        final_value = df_records['portfolio_value'].iloc[-1]
        total_return = (final_value / initial_value - 1)
        
        # 计算年化收益率
        start_date = df_records['date'].iloc[0]
        end_date = df_records['date'].iloc[-1]
        days = (end_date - start_date).days
        years = days / 365.25
        annual_return = (final_value / initial_value) ** (1/years) - 1 if years > 0 else 0
        
        # 基准指标
        benchmark_return = 0
        benchmark_annual = 0
        if df_records['benchmark_value'].notna().any():
            benchmark_initial = df_records['benchmark_value'].dropna().iloc[0]
            benchmark_final = df_records['benchmark_value'].dropna().iloc[-1]
            benchmark_return = (benchmark_final / benchmark_initial - 1)
            benchmark_annual = (benchmark_final / benchmark_initial) ** (1/years) - 1 if years > 0 else 0
        
        # 风险指标
        max_drawdown = self.calculate_max_drawdown(df_records['portfolio_value']) / 100
        
        # 胜率（这里简化处理，可以根据实际需求调整）
        daily_returns = df_records['portfolio_value'].pct_change().dropna()
        win_rate = (daily_returns > 0).sum() / len(daily_returns) if len(daily_returns) > 0 else 0
        
        # 打印详细结果
        print("\n" + "="*60)
        print("           定增破发策略详细回测结果")
        print("="*60)
        print(f"回测日期: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"回测区间: {start_date.strftime('%Y-%m-%d')} 至 {end_date.strftime('%Y-%m-%d')}")
        print(f"总交易日: {len(df_records)}天")
        print(f"实际年数: {years:.2f}年")
        print()
        
        print("收益指标:")
        print(f"  策略总收益率: {total_return:.2%}")
        print(f"  策略年化收益率: {annual_return:.2%}")
        print(f"  基准总收益率: {benchmark_return:.2%}")
        print(f"  基准年化收益率: {benchmark_annual:.2%}")
        print(f"  超额收益率: {(total_return - benchmark_return):.2%}")
        print()
        
        print("风险指标:")
        print(f"  最大回撤: {max_drawdown:.2%}")
        print(f"  胜率: {win_rate:.1%}")
        print()
        
        print("交易统计:")
        print(f"  买入次数: {self.buy_count}")
        print(f"  卖出次数: {self.sell_count}")
        print(f"  阈值重置次数: {self.reset_count}")
        print(f"  最终持仓股票数: {df_records['total_positions'].iloc[-1]}")
        print("="*60)

    def plot_performance(self):
        """绘制表现图"""
        try:
            plt.rcParams['font.sans-serif'] = ['SimHei']
            plt.rcParams['axes.unicode_minus'] = False
        except:
            logging.info("警告: 未找到中文字体")

        try:
            df_records = pd.DataFrame(self.daily_records)
            
            fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(15, 12))
            
            # 净值走势图
            dates = df_records['date']
            portfolio_values = df_records['portfolio_value']
            
            ax1.plot(dates, portfolio_values, label='策略净值', color='blue', linewidth=2)
            
            if df_records['benchmark_value'].notna().any():
                benchmark_values = df_records['benchmark_value'].fillna(method='ffill')
                ax1.plot(dates, benchmark_values, label='基准 (中证500)', color='red', linewidth=1)
            
            ax1.set_title('策略净值 vs. 基准', fontsize=14)
            ax1.set_ylabel('净值', fontsize=12)
            ax1.legend()
            ax1.grid(True, alpha=0.3)
            
            # 收益率对比图
            portfolio_returns = (df_records['portfolio_value'] / df_records['portfolio_value'].iloc[0] - 1) * 100
            ax2.plot(dates, portfolio_returns, label='策略收益率', color='blue', linewidth=2)
            
            if df_records['benchmark_value'].notna().any():
                benchmark_initial = df_records['benchmark_value'].dropna().iloc[0]
                benchmark_returns = (df_records['benchmark_value'] / benchmark_initial - 1) * 100
                ax2.plot(dates, benchmark_returns, label='基准收益率', color='red', linewidth=1)
            
            ax2.set_title('累计收益率对比', fontsize=14)
            ax2.set_xlabel('日期', fontsize=12)
            ax2.set_ylabel('收益率 (%)', fontsize=12)
            ax2.legend()
            ax2.grid(True, alpha=0.3)
            
            plt.tight_layout()
            save_path = '策略回测表现图——完整版2.0.png'
            fig.savefig(save_path, dpi=300, bbox_inches='tight')
            logging.info(f"图表已保存到: {save_path}")
            
        except Exception as e:
            logging.info(f"绘图错误: {e}")

# --- 数据获取函数（移除过滤）---
def get_stock_data(ticker, issue_price, start_date, end_date):
    """获取股票数据，不进行过滤"""
    try:
        df = DataAPI.MktEqudAdjGet(
            ticker=ticker, 
            beginDate=start_date.strftime('%Y%m%d'), 
            endDate=end_date.strftime('%Y%m%d'), 
            field=['tradeDate', 'openPrice', 'highestPrice', 'lowestPrice', 'closePrice', 'turnoverVol']
        )
        
        if df.empty: 
            return None
            
        df.rename(columns={
            'tradeDate': 'datetime', 'openPrice': 'open', 'highestPrice': 'high', 
            'lowestPrice': 'low', 'closePrice': 'close', 'turnoverVol': 'volume'
        }, inplace=True)
        
        df['datetime'] = pd.to_datetime(df['datetime'])
        df.set_index('datetime', inplace=True)
        df['issue_price'] = issue_price
        df.dropna(inplace=True)
        
        return df
        
    except Exception as e:
        logging.info(f"获取股票 {ticker} 数据失败: {e}")
        return None

def get_benchmark_data(ticker, start_date, end_date):
    """获取基准数据"""
    try:
        df = DataAPI.MktIdxdGet(
            ticker=ticker, 
            beginDate=start_date.strftime('%Y%m%d'), 
            endDate=end_date.strftime('%Y%m%d'), 
            field=['tradeDate', 'openIndex', 'highestIndex', 'lowestIndex', 'closeIndex', 'turnoverVol']
        )
        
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
        logging.info(f"获取基准数据失败: {e}")
        return None

# --- 主函数：确保从2020年开始 ---
def run_backtest(excel_file=EXCEL_FILE_PATH):
    # 读取Excel
    print("正在读取Excel文件...")
    full_df = pd.read_excel(excel_file, 'Sheet5')  # 先尝试Sheet1，如果没有再试其他
    broken_stocks_df = full_df[(full_df['限售期内是否破发'] == True) | (full_df['限售期内是否破发'] == '是')].copy()
    
    # 确保发行日期列是datetime类型
    if '发行日期' in broken_stocks_df.columns:
        broken_stocks_df['发行日期'] = pd.to_datetime(broken_stocks_df['发行日期'])
    else:
        print("错误：未找到'发行日期'列")
        return
    
    # 检查数据质量
    print(f"总股票数量: {len(broken_stocks_df)}")
    print("发行日期分布:")
    print(broken_stocks_df['发行日期'].describe())
    
    # 确定回测日期范围 - 确保从最早的发行日开始
    earliest_issue_date = broken_stocks_df['发行日期'].min()
    latest_issue_date = broken_stocks_df['发行日期'].max()
    
    # 转换为datetime对象（如果需要）
    if pd.isna(earliest_issue_date):
        print("错误：发行日期数据存在问题")
        return
    
    # 确保是datetime类型
    if not isinstance(earliest_issue_date, pd.Timestamp):
        earliest_issue_date = pd.to_datetime(earliest_issue_date)
    
    start_date = earliest_issue_date - timedelta(days=5)  # 往前推5天确保有数据
    end_date = datetime.now()
    
    print(f"\n=== 数据准备 ===")
    print(f"Excel文件路径: {excel_file}")
    print(f"破发股票数量: {len(broken_stocks_df)}")
    print(f"最早发行日期: {earliest_issue_date.strftime('%Y-%m-%d')}")
    print(f"最晚发行日期: {latest_issue_date.strftime('%Y-%m-%d')}")
    print(f"回测开始日期: {start_date.strftime('%Y-%m-%d')}")
    print(f"回测结束日期: {end_date.strftime('%Y-%m-%d')}")
    print(f"回测总天数: {(end_date - start_date).days}天")
    
    # 获取基准数据
    print("正在获取中证500基准数据...")
    benchmark_data = get_benchmark_data('000905', start_date, end_date)
    if benchmark_data is not None:
        print(f"基准数据获取成功，范围: {benchmark_data.index[0].date()} 到 {benchmark_data.index[-1].date()}")
        print(f"基准数据交易日数: {len(benchmark_data)}")
    else:
        print("警告: 基准数据获取失败，将无法绘制基准对比")

    cerebro = bt.Cerebro()
    cerebro.broker.setcash(1000000)

    # 添加所有股票数据（不过滤）
    print("\n正在加载股票数据...")
    valid_count = 0
    failed_count = 0
    
    for idx, row in broken_stocks_df.iterrows():
        ticker = str(row['代码'])[:6]
        issue_price = row['发行价格']
        
        df_stock = get_stock_data(ticker, issue_price, start_date, end_date)
        if df_stock is not None and not df_stock.empty:
            cerebro.adddata(PandasDataWithIssuePrice(dataname=df_stock, name=ticker, plot=False))
            valid_count += 1
            if valid_count % 50 == 0:  # 每50只股票打印一次进度
                print(f"已加载 {valid_count} 只股票...")
        else:
            failed_count += 1

    print(f"数据加载完成: 成功 {valid_count} 只, 失败 {failed_count} 只")

    if valid_count == 0:
        print("错误：没有成功加载任何股票数据，请检查数据源或日期范围")
        return

    # 添加策略
    cerebro.addstrategy(
        PrivatePlacementBreakStrategy, 
        initial_capital=1000000.0,
        benchmark_data=benchmark_data
    )

    # 运行回测
    print("\n开始执行回测...")
    results = cerebro.run()
    print("回测执行完成！")

if __name__ == "__main__":
    try:
        client = Client(token=UQER_TOKEN)
        print("Uqer客户端初始化成功")
    except Exception as e:
        print(f"Uqer初始化失败: {e}")
        exit()

    run_backtest()
