import pandas as pd
from datetime import timedelta, datetime
from uqer import Client, DataAPI
import matplotlib
import matplotlib.pyplot as plt
import numpy as np
from collections import defaultdict
import warnings
import seaborn as sns
warnings.filterwarnings('ignore')


try:
    matplotlib.use('Agg')  # 使用非交互式后端
    import matplotlib.pyplot as plt
    matplotlib.rcParams['font.sans-serif'] = ['SimHei']  
    matplotlib.rcParams['axes.unicode_minus'] = False
    PLOT_ENABLED = True
except:
    PLOT_ENABLED = False
    print("警告：matplotlib配置失败将跳过图表生成")

def get_hs500_data(start_date, end_date):
    """获取沪深500指数数据"""
    try:
        hs500_data = DataAPI.MktIdxdGet(
            ticker="000905",  # 沪深500指数代码
            beginDate=start_date.strftime('%Y%m%d'),
            endDate=end_date.strftime('%Y%m%d'),
            field=['tradeDate', 'closeIndex']
        )
        hs500_data['tradeDate'] = pd.to_datetime(hs500_data['tradeDate'])
        return hs500_data
    except Exception as e:
        print(f"获取沪深500数据失败: {e}")
        return pd.DataFrame()

def backtest_new_strategy(df):
    """
    定增破发策略回测：
    买入规则：基于跌幅分批买入
    卖出规则：基于涨幅分批卖出
    持仓逻辑：长期持有，只要没卖完就一直持有
    新增：阈值更新/重置逻辑，当价格回升超过已触发买入阈值时，重置该阈值以允许重新触发
    """
    
    print("=== 执行定增破发策略回测（支持阈值更新） ===")
    
    # 初始参数
    initial_capital = 1000000.0  # 100万初始资金
    cash = initial_capital
    
    # 买入规则：跌幅 -> 买入比例（相对于发行价的跌幅）
    buy_rules = {
        -0.15: 0.003,  # 跌幅15%买入0.3%仓位
        -0.25: 0.001,  # 跌幅25%买入0.1%仓位
        -0.35: 0.002,  # 跌幅35%买入0.2%仓位
        -0.45: 0.002,  # 跌幅45%买入0.2%仓位
        -0.55: 0.002,  # 跌幅55%买入0.1%仓位
        -0.65: 0.000,  # 跌幅65%买入0.0%仓位
        -0.75: 0.000   # 跌幅75%买入0.0%仓位
    }
    
    # 卖出规则：涨幅 -> 卖出比例（相对于买入价的涨幅）
    sell_rules = {
        0.05: 0.30,   # 涨幅5%卖出30%仓位
        0.10: 0.30,   # 涨幅10%卖出30%仓位
        0.20: 0.30,   # 涨幅20%卖出30%仓位
        0.30: 0.10    # 涨幅30%卖出10%仓位
    }
    
    # 持仓记录
    holdings = defaultdict(lambda: {
        'positions': [],  # [(buy_price, shares, buy_date), ...]
        'total_shares': 0,
        'triggered_buy_thresholds': set(),  # 记录已触发的买入阈值
        'triggered_sell_thresholds': {}     # 记录每个持仓位已触发的卖出阈值
    })
    
    # 记录交易历史
    all_transactions = []
    daily_nav = {}  # 每日净值记录
    
    # 新增：阈值重置计数
    reset_count = 0
    
    # 获取所有股票的数据
    all_stock_data = []
    current_date = datetime.now()
    
    print(f"开始处理 {len(df)} 只破发股票...")
    
    for index, row in df.iterrows():
        try:
            ticker = str(row['代码'])[:6]
            issue_date = pd.to_datetime(str(row['发行日期']))
            
            # 获取从发行日到现在的所有价格数据
            prices = DataAPI.MktEqudAdjGet(
                ticker=ticker,
                beginDate=issue_date.strftime('%Y%m%d'),
                endDate=current_date.strftime('%Y%m%d'),
                field=['tradeDate', 'closePrice']
            )
            
            if prices.empty:
                continue
                
            prices['tradeDate'] = pd.to_datetime(prices['tradeDate'])
            prices['ticker'] = ticker
            first_price = prices.iloc[0]['closePrice']
            prices['return_from_start'] = (prices['closePrice'] - first_price) / first_price
            
            all_stock_data.append(prices)
            
        except Exception as e:
            print(f"处理股票 {ticker} 时出错: {e}")
            continue
    
    if not all_stock_data:
        print("没有获取到有效的股票数据")
        return None
    
    # 合并所有股票数据并按日期排序
    combined_data = pd.concat(all_stock_data, ignore_index=True)
    combined_data = combined_data.sort_values(['tradeDate', 'ticker'])
    
    # 获取交易日期范围
    start_date = combined_data['tradeDate'].min()
    end_date = combined_data['tradeDate'].max()
    
    print(f"回测期间: {start_date.strftime('%Y-%m-%d')} 至 {end_date.strftime('%Y-%m-%d')}")
    print(f"回测天数: {(end_date - start_date).days} 天")
    
    # 获取沪深500数据作为基准
    hs500_data = get_hs500_data(start_date, end_date)
    hs500_nav = {}
    if not hs500_data.empty:
        hs500_start = hs500_data.iloc[0]['closeIndex']
        for _, row in hs500_data.iterrows():
            hs500_nav[row['tradeDate']] = row['closeIndex'] / hs500_start
    
    # 按日期处理交易
    all_dates = sorted(combined_data['tradeDate'].unique())
    
    for trade_date in all_dates:
        daily_data = combined_data[combined_data['tradeDate'] == trade_date]
        
        # 处理每只股票的当日数据
        for _, stock_row in daily_data.iterrows():
            ticker = stock_row['ticker']
            current_price = stock_row['closePrice']
            return_from_start = stock_row['return_from_start']
            
            # 新增：阈值重置逻辑 - 当价格回升超过已触发阈值时，重置该阈值
            thresholds_to_reset = [t for t in holdings[ticker]['triggered_buy_thresholds'] if return_from_start > t]
            for threshold in thresholds_to_reset:
                holdings[ticker]['triggered_buy_thresholds'].remove(threshold)
                reset_count += 1
                print(f"{trade_date.strftime('%Y-%m-%d')} 重置 {ticker} 买入阈值: {threshold*100:.0f}%")
            
            # 检查买入信号（基于相对发行价的跌幅）
            for threshold, buy_ratio in buy_rules.items():
                if (threshold not in holdings[ticker]['triggered_buy_thresholds'] and 
                    return_from_start <= threshold and cash > 0):
                    
                    # 计算买入金额
                    buy_amount = initial_capital * buy_ratio
                    if buy_amount > cash:
                        buy_amount = cash
                    
                    if buy_amount > 1000:  # 最小买入金额1000元
                        shares = buy_amount / current_price
                        
                        # 记录持仓
                        holdings[ticker]['positions'].append((current_price, shares, trade_date))
                        holdings[ticker]['total_shares'] += shares
                        holdings[ticker]['triggered_buy_thresholds'].add(threshold)
                        
                        cash -= buy_amount
                        
                        # 记录交易
                        all_transactions.append({
                            'date': trade_date,
                            'ticker': ticker,
                            'action': 'BUY',
                            'price': current_price,
                            'shares': shares,
                            'amount': buy_amount,
                            'trigger': f'跌幅{threshold*100:.0f}%',
                            'return_from_start': return_from_start,
                            'cash_after': cash
                        })
                        
                        print(f"{trade_date.strftime('%Y-%m-%d')} 买入 {ticker} "
                              f"{shares:.0f}股 @¥{current_price:.2f} "
                              f"触发:{threshold*100:.0f}%跌幅")
            
            # 卖出逻辑（基于相对买入价的涨幅）
            if ticker in holdings and holdings[ticker]['total_shares'] > 0:
                positions = holdings[ticker]['positions']
                
                for threshold, sell_ratio in sell_rules.items():
                    # 检查每个持仓位是否达到卖出条件
                    for i, (buy_price, shares, buy_date) in enumerate(positions):
                        if shares > 1:  # 只有持股大于1股才考虑卖出，避免0股问题
                            profit_rate = (current_price - buy_price) / buy_price
                            
                            # 创建持仓位的唯一标识符
                            position_key = f"{i}_{threshold}"
                            
                            if (profit_rate >= threshold and 
                                position_key not in holdings[ticker]['triggered_sell_thresholds']):
                                
                                # 卖出部分仓位
                                sell_shares = shares * sell_ratio
                                
                                # 确保卖出股数至少为1股，避免0股交易
                                if sell_shares >= 1:
                                    sell_shares = max(1, int(sell_shares))  # 向上取整到至少1股
                                    sell_shares = min(sell_shares, int(shares))  # 不能超过持有股数
                                    
                                    sell_amount = sell_shares * current_price
                                    
                                    # 更新持仓
                                    holdings[ticker]['positions'][i] = (buy_price, shares - sell_shares, buy_date)
                                    holdings[ticker]['total_shares'] -= sell_shares
                                    cash += sell_amount
                                    
                                    # 记录已触发的卖出条件
                                    holdings[ticker]['triggered_sell_thresholds'][position_key] = True
                                    
                                    # 记录交易
                                    all_transactions.append({
                                        'date': trade_date,
                                        'ticker': ticker,
                                        'action': 'SELL',
                                        'price': current_price,
                                        'shares': sell_shares,
                                        'amount': sell_amount,
                                        'trigger': f'涨幅{threshold*100:.0f}%',
                                        'profit_rate': profit_rate,
                                        'return_from_start': return_from_start,
                                        'cash_after': cash
                                    })
                                    
                                    print(f"{trade_date.strftime('%Y-%m-%d')} 卖出 {ticker} "
                                          f"{sell_shares:.0f}股 @¥{current_price:.2f} "
                                          f"收益:{profit_rate:.1%}")
                                    
                                    break  # 每天每只股票最多触发一次卖出
        
        # 计算当日净值
        total_position_value = 0
        for ticker, holding in holdings.items():
            if holding['total_shares'] > 0:
                # 获取当日价格
                current_stock_data = daily_data[daily_data['ticker'] == ticker]
                if not current_stock_data.empty:
                    current_price = current_stock_data.iloc[0]['closePrice']
                    total_position_value += holding['total_shares'] * current_price
        
        total_value = cash + total_position_value
        daily_nav[trade_date] = total_value / initial_capital
    
    # 计算最终结果
    final_nav = list(daily_nav.values())[-1] if daily_nav else 1.0
    total_return = final_nav - 1.0
    
    # 统计交易情况
    buy_trades = [t for t in all_transactions if t['action'] == 'BUY']
    sell_trades = [t for t in all_transactions if t['action'] == 'SELL']
    
    # 计算胜率（基于已完成的交易对）
    profitable_trades = sum(1 for t in sell_trades if t['profit_rate'] > 0)
    win_rate = profitable_trades / len(sell_trades) if sell_trades else 0
    
    # 计算持仓统计
    total_holdings_count = sum(1 for h in holdings.values() if h['total_shares'] > 0)
    
    print(f"\n=== 回测结果 ===")
    print(f"初始资金: ¥{initial_capital:,.0f}")
    print(f"最终净值: {final_nav:.4f}")
    print(f"总收益率: {total_return:.2%}")
    print(f"买入交易次数: {len(buy_trades)}")
    print(f"卖出交易次数: {len(sell_trades)}")
    print(f"阈值重置次数: {reset_count}")
    print(f"胜率: {win_rate:.2%}")
    print(f"剩余现金: ¥{cash:,.0f}")
    print(f"当前持仓股票数: {total_holdings_count}")
    
    # 计算持仓市值
    final_position_value = (final_nav * initial_capital) - cash
    print(f"持仓市值: ¥{final_position_value:,.0f}")
    print(f"资金利用率: {(initial_capital - cash) / initial_capital:.2%}")
    
    return {
        'daily_nav': daily_nav,
        'hs500_nav': hs500_nav,
        'transactions': all_transactions,
        'final_nav': final_nav,
        'total_return': total_return,
        'win_rate': win_rate,
        'buy_count': len(buy_trades),
        'sell_count': len(sell_trades),
        'reset_count': reset_count,
        'holdings': holdings,
        'cash': cash,
        'holdings_count': total_holdings_count
    }

def visualize_strategy_vs_benchmark(results):
    """可视化策略净值与沪深500对比"""
    
    if not results:
        print("没有回测结果可以可视化")
        return
    
    if not PLOT_ENABLED:
        print("跳过图表生成（matplotlib未正确配置）")
        print_performance_summary(results)
        return
    
    try:
        # 创建图形
        plt.figure(figsize=(14, 8))
        
        # 策略净值
        strategy_dates = list(results['daily_nav'].keys())
        strategy_navs = list(results['daily_nav'].values())
        
        plt.plot(strategy_dates, strategy_navs, label='定增破发策略', 
                 color='red', linewidth=2.5)
        
        # 沪深500净值
        if results['hs500_nav']:
            hs500_dates = list(results['hs500_nav'].keys())
            hs500_navs = list(results['hs500_nav'].values())
            plt.plot(hs500_dates, hs500_navs, label='沪深500指数', 
                     color='blue', linewidth=2, alpha=0.8)
        
        plt.xlabel('日期', fontsize=12)
        plt.ylabel('累计净值', fontsize=12)
        plt.title('策略 vs 沪深500指数表现对比', fontsize=16, fontweight='bold', pad=20)
        plt.legend(fontsize=12)
        plt.grid(True, alpha=0.3)
        plt.axhline(y=1, color='black', linestyle='--', alpha=0.5)
        
        # 计算并显示关键指标
        strategy_final_return = results['total_return']
        hs500_final_return = 0
        if results['hs500_nav']:
            hs500_navs = list(results['hs500_nav'].values())
            hs500_final_return = hs500_navs[-1] - 1
        
        excess_return = strategy_final_return - hs500_final_return
        
        # 计算年化收益率
        if strategy_dates:
            days = (strategy_dates[-1] - strategy_dates[0]).days
            years = days / 365.25
            annual_return = (results['final_nav'] ** (1/years)) - 1 if years > 0 else 0
            hs500_annual = (hs500_navs[-1] ** (1/years)) - 1 if years > 0 and results['hs500_nav'] else 0
        else:
            annual_return = 0
            hs500_annual = 0
        
        # 计算最大回撤
        max_nav = 0
        max_drawdown = 0
        for nav in strategy_navs:
            if nav > max_nav:
                max_nav = nav
            drawdown = (max_nav - nav) / max_nav
            if drawdown > max_drawdown:
                max_drawdown = drawdown
        
        # 在图上添加文本框显示关键指标
        textstr = f'''策略总收益: {strategy_final_return:.2%}
策略年化收益: {annual_return:.2%}
沪深500总收益: {hs500_final_return:.2%}
沪深500年化: {hs500_annual:.2%}
超额收益: {excess_return:.2%}
最大回撤: {max_drawdown:.2%}
持仓股票数: {results["holdings_count"]}
阈值重置次数: {results["reset_count"]}
交易次数: {results["buy_count"]}买/{results["sell_count"]}卖'''
        
        props = dict(boxstyle='round', facecolor='lightblue', alpha=0.8)
        plt.gca().text(0.02, 0.98, textstr, transform=plt.gca().transAxes, fontsize=9,
                       verticalalignment='top', bbox=props)
        
        plt.tight_layout()
        plt.savefig('多次买回测结果.2.0.png', dpi=300, bbox_inches='tight')
        print("图表已保存为:一次买回测结果.png")
        
        
        # 尝试显示图表
        try:
            plt.show()
        except:
            print("无法显示图表，但已保存到文件")
            
        print_performance_summary(results)
        
    except Exception as e:
        print(f"生成图表时出错: {e}")
        print("将输出文字版本的性能总结")
        print_performance_summary(results)

def print_performance_summary(results):
    """打印性能总结（无图表版本）"""
    
    strategy_dates = list(results['daily_nav'].keys())
    strategy_navs = list(results['daily_nav'].values())
    strategy_final_return = results['total_return']
    
    hs500_final_return = 0
    if results['hs500_nav']:
        hs500_navs = list(results['hs500_nav'].values())
        hs500_final_return = hs500_navs[-1] - 1
    
    excess_return = strategy_final_return - hs500_final_return
    
    # 计算年化收益率
    if strategy_dates:
        days = (strategy_dates[-1] - strategy_dates[0]).days
        years = days / 365.25
        annual_return = (results['final_nav'] ** (1/years)) - 1 if years > 0 else 0
        hs500_annual = (hs500_navs[-1] ** (1/years)) - 1 if years > 0 and results['hs500_nav'] else 0
    else:
        annual_return = 0
        hs500_annual = 0
    
    # 计算最大回撤
    max_nav = 0
    max_drawdown = 0
    for nav in strategy_navs:
        if nav > max_nav:
            max_nav = nav
        drawdown = (max_nav - nav) / max_nav
        if drawdown > max_drawdown:
            max_drawdown = drawdown
    
    print(f"\n=== 策略 vs 基准详细对比 ===")
    print(f"策略总收益率: {strategy_final_return:.2%}")
    print(f"策略年化收益率: {annual_return:.2%}")
    print(f"沪深500总收益率: {hs500_final_return:.2%}")
    print(f"沪深500年化收益率: {hs500_annual:.2%}")
    print(f"超额收益率: {excess_return:.2%}")
    print(f"最大回撤: {max_drawdown:.2%}")
    print(f"胜率: {results['win_rate']:.1%}")
    print(f"持仓股票数: {results['holdings_count']}")
    print(f"阈值重置次数: {results['reset_count']}")
    print(f"交易次数: {results['buy_count']}买/{results['sell_count']}卖")

# === 主程序执行 ===
if __name__ == "__main__":
    
    # 初始化客户端
    try:
        client = Client(token="")  
        print("Uqer客户端初始化成功")
    except Exception as e:
        print(f"初始化失败: {e}")
        exit()
    
    # 读取数据
    excel_file_path = r""
    full_df = pd.read_excel(excel_file_path)
    broken_stocks_df = full_df[
        (full_df['限售期内是否破发'] == True) | (full_df['限售期内是否破发'] == '是')
    ].copy()
    
    print(f"共找到 {len(broken_stocks_df)} 只破发股票")
    
    # 执行策略回测
    results = backtest_new_strategy(broken_stocks_df)
    
    if results:
        # 可视化结果
        visualize_strategy_vs_benchmark(results)
        
        # 打印详细交易记录统计
        print(f"\n=== 交易记录统计 ===")
        transactions = results['transactions']
        print(f"总交易次数: {len(transactions)}")
        
        if len(transactions) > 0:
            print(f"首次交易: {transactions[0]['date'].strftime('%Y-%m-%d')}")
            print(f"最后交易: {transactions[-1]['date'].strftime('%Y-%m-%d')}")
            
            # 按触发条件统计
            trigger_stats = {}
            for t in transactions:
                trigger = t['trigger']
                action = t['action']
                if trigger not in trigger_stats:
                    trigger_stats[trigger] = {'BUY': 0, 'SELL': 0}
                trigger_stats[trigger][action] += 1
            
            print(f"\n各触发条件交易统计:")
            for trigger, stats in sorted(trigger_stats.items()):
                print(f"  {trigger}: 买入{stats['BUY']}次, 卖出{stats['SELL']}次")
        
        # 显示前10条和后10条交易记录
        print(f"\n=== 交易记录样例 ===")
        print("前10条交易:")
        for i, trade in enumerate(transactions[:10]):
            action = "买入" if trade['action'] == 'BUY' else "卖出"
            profit_info = f" 收益:{trade.get('profit_rate', 0):.1%}" if trade['action'] == 'SELL' else ""
            print(f"{i+1:2d}. {trade['date'].strftime('%Y-%m-%d')} {action} {trade['ticker']} "
                  f"{trade['shares']:.0f}股 @¥{trade['price']:.2f} {trade['trigger']}{profit_info}")
        
        if len(transactions) > 20:
            print(f"\n... 省略 {len(transactions)-20} 条交易记录 ...\n")
            
            print("后10条交易:")
            for i, trade in enumerate(transactions[-10:], len(transactions)-9):
                action = "买入" if trade['action'] == 'BUY' else "卖出"
                profit_info = f" 收益:{trade.get('profit_rate', 0):.1%}" if trade['action'] == 'SELL' else ""
                print(f"{i:2d}. {trade['date'].strftime('%Y-%m-%d')} {action} {trade['ticker']} "
                      f"{trade['shares']:.0f}股 @¥{trade['price']:.2f} {trade['trigger']}{profit_info}")
    
    else:
        print("回测失败，请检查数据和参数设置")
