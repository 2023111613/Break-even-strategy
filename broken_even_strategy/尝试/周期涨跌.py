import pandas as pd

# 请确保你已经安装了 uqer
import uqer 
from uqer import DataAPI, Client

# 使用你的 token 初始化客户端
token = ""
client = Client(token)

# 定义指数代码
indices = {
    '沪深300': '000300',
    '中证500': '000905',
    '中证1000': '000852',
    '中证2000': '932000'
}

# 经济周期定义保持不变
cycles = [
    ('2013-03-30', '2016-08-31'),
    ('2016-09-30', '2018-07-31'),
    ('2018-08-31', '2018-11-30'),
    ('2018-12-31', '2020-04-30'),
    ('2020-05-31', '2020-12-31'),
    ('2021-01-31', '2021-10-31'),
    ('2021-11-30', '2022-05-31'),
    ('2022-06-30', '2023-08-31'),
    ('2023-09-30', '2025-08-31') # 注意：结束日期是未来，数据将截止到当前最新交易日
]

for cycle in cycles:
    start_date, end_date = cycle
    # uqer 需要日期格式为 'YYYYMMDD'
    start_uq = start_date.replace('-', '')
    end_uq = end_date.replace('-', '')
    
    print(f"\n经济周期: {start_date} 到 {end_date}")
    for name, code in indices.items():
        try:
            # 【关键修正】: 使用 ticker 参数而不是 secID
            df = DataAPI.MktIdxdGet(ticker=code, beginDate=start_uq, endDate=end_uq, field=['tradeDate', 'closeIndex'])
            
            if not df.empty:
                # 按日期排序，确保最早到最晚
                df = df.sort_values(by='tradeDate')
                # 使用第一个交易日的收盘价作为起始价
                start_price = df.iloc[0]['closeIndex']
                # 使用最后一个交易日的收盘价作为结束价
                end_price = df.iloc[-1]['closeIndex']
                # 计算涨跌幅
                change_pct = (end_price - start_price) / start_price * 100
                print(f"{name}: {change_pct:.2f}%")
            else:
                print(f"{name}: 在该周期内无数据")
        except Exception as e:
            print(f"{name}: 数据获取失败 - {str(e)}")
