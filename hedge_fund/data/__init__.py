"""v2 data pipeline — data provider protocol, FD client, and response models.

⚠️ 懒加载改造（线上财务/资金/消息面整段"暂无"的根因修复）：
  旧版在包 __init__ 顶层直接 import cached/client/models，这些模块依赖 pydantic
  等第三方库。而早盘/晚间 Actions 只 `pip install requests`，未装 pydantic，
  导致 `from hedge_fund.data.cn_stock_data import CNStockDataFetcher` 会先执行
  本 __init__ 并抛 ImportError，CNStockDataFetcher 变成 None，财务/资金/舆情
  全部走"暂无"降级模板，多空分数也随之每次固定 30/70。

  改为 PEP 562 模块级 __getattr__ 懒加载：只有真正访问下列名字时才 import 对应
  模块；单纯 import cn_stock_data（只依赖 requests + 标准库）不再被无关依赖拖垮。
"""

# 名字 -> (模块路径, 属性名)，按需加载
_LAZY = {
    "CachedDataClient": ("hedge_fund.data.cached", "CachedDataClient"),
    "FDClient": ("hedge_fund.data.client", "FDClient"),
    "FDClientError": ("hedge_fund.data.client", "FDClientError"),
    "CompanyFacts": ("hedge_fund.data.models", "CompanyFacts"),
    "CompanyNews": ("hedge_fund.data.models", "CompanyNews"),
    "Earnings": ("hedge_fund.data.models", "Earnings"),
    "EarningsData": ("hedge_fund.data.models", "EarningsData"),
    "EarningsRecord": ("hedge_fund.data.models", "EarningsRecord"),
    "Filing": ("hedge_fund.data.models", "Filing"),
    "FinancialMetrics": ("hedge_fund.data.models", "FinancialMetrics"),
    "InsiderTrade": ("hedge_fund.data.models", "InsiderTrade"),
    "Price": ("hedge_fund.data.models", "Price"),
    "DataClient": ("hedge_fund.data.protocol", "DataClient"),
}

__all__ = list(_LAZY)


def __getattr__(name):
    spec = _LAZY.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_path, attr = spec
    import importlib
    module = importlib.import_module(module_path)
    value = getattr(module, attr)
    globals()[name] = value  # 缓存，后续访问不再触发 __getattr__
    return value


def __dir__():
    return sorted(set(globals()) | set(_LAZY))
