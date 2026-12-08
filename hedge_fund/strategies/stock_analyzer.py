"""
个股多维分析模块（财报 / 盘面 / 资金面 / 消息面 / 风险提示）
=====================================================================
供 morning_picker（早盘研报）与 evening_review（晚间复盘）共用。

数据来源：
  - hedge_fund/data/cn_stock_data.py 的 CNStockDataFetcher（东财财报 / 股息率 / 主力净流入 / 舆情）
文字分析：
  - 优先调用 LLM（hedge_fund/llm/client.make_llm）生成多维度点评；
  - LLM 不可用 / 超时 / 无 key 时，自动降级为「财报数据拼装」模板，保证主流程不中断。

设计原则：分析尽量精简（默认 WeChat 完整版 ≤ 400 字，飞书摘要 ≤ 300 字），
因为企业微信单条字数过多会被风控封锁，需配合分段推送。
"""

import os
import re
import sys
import time
import importlib.util

try:
    import requests
except ImportError:  #  pragma: no cover
    requests = None


def _ensure_repo_root_on_path():
    """
    把仓库根（含 hedge_fund 包）加入 sys.path。

    无论脚本以何种方式启动（cron / python3 xxx.py / python3 -m / 其它入口），
    都保证 `hedge_fund.data.cn_stock_data.CNStockDataFetcher` 一定可被导入，
    避免因路径未就绪导致 CNStockDataFetcher 变成 None、多维分析整段变空。
    """
    here = os.path.dirname(os.path.abspath(__file__))          # .../hedge_fund/strategies
    for c in (here, os.path.dirname(here), os.path.dirname(os.path.dirname(here))):
        if c and c not in sys.path:
            sys.path.insert(0, c)


_ensure_repo_root_on_path()

# 🔧 数据源（多源兜底导入，确保 CNStockDataFetcher 一定可用）
def _load_cn_stock_data_by_path():
    """按文件路径直接加载 cn_stock_data.py，绕开 hedge_fund/data/__init__.py。

    ⚠️ 关键修复（线上财务/资金/消息面整段"暂无"的根因）：
      `hedge_fund/data/__init__.py` 顶层 import 了 cached/client/models，
      它们依赖 pydantic 等第三方库。Actions 环境只 `pip install requests`，
      未装 pydantic → 任何 `from hedge_fund.data.cn_stock_data import ...`
      都会先执行 __init__.py 抛 ImportError，导致 CNStockDataFetcher=None，
      财务/资金/舆情全走"暂无"降级模板（多空分数也随之每次固定 30/70）。
      cn_stock_data.py 本身只依赖 requests + 标准库，故按文件路径加载可彻底绕开包级依赖。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(os.path.dirname(here), "data", "cn_stock_data.py"),      # hedge_fund/data/
        os.path.join(here, "cn_stock_data.py"),                               # 同目录
        os.path.join(here, "data", "cn_stock_data.py"),                       # strategies/data/
    ]
    for fp in candidates:
        if not os.path.isfile(fp):
            continue
        try:
            spec = importlib.util.spec_from_file_location("_cn_stock_data_direct", fp)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return getattr(mod, "CNStockDataFetcher", None), getattr(mod, "get_market_snapshot", None)
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ 按路径加载 cn_stock_data 失败({fp}): {e}")
    return None, None


CNStockDataFetcher = None
get_market_snapshot = None
try:
    _Fetcher, _Snap = _load_cn_stock_data_by_path()
    if _Fetcher is not None:
        CNStockDataFetcher = _Fetcher
        get_market_snapshot = _Snap
except Exception as e:  # noqa: BLE001
    print(f"⚠️ 数据源直接加载异常: {e}")

# 最后兜底：常规包导入（本地有完整依赖时可用）
if CNStockDataFetcher is None:
    try:
        from hedge_fund.data.cn_stock_data import CNStockDataFetcher, get_market_snapshot
    except ImportError:
        try:
            from data.cn_stock_data import CNStockDataFetcher, get_market_snapshot
        except ImportError:
            CNStockDataFetcher = None
            get_market_snapshot = None

# 🔧 LLM（可选，缺失/无 key 时降级为模板）
try:
    from llm.client import make_llm
except ImportError:
    try:
        from hedge_fund.llm.client import make_llm
    except ImportError:
        make_llm = None

_LLM_TIMEOUT = float(os.environ.get("ANALYSIS_LLM_TIMEOUT", "45"))


def _get_fetcher() -> "CNStockDataFetcher":
    if CNStockDataFetcher is None:
        raise RuntimeError("CNStockDataFetcher 不可用（data 模块缺失）")
    return CNStockDataFetcher()


# ──────────────────────────────────────────────────────────────
# 1. 数据富集：财报 + 股息 + 资金面 + 舆情
# ──────────────────────────────────────────────────────────────
# 🔧 财报字段数值合理性阈值：东财 push2 的 f182/f183（营收/净利同比）偶发返回
# 天文数字原始值（如 133283652508.95），直接格式化会污染多空打分。这里在
# 下游所有消费点之前统一兜底过滤：超出合理区间一律归「暂无」（诚实优于假数据）。
_FIN_SANE_LIMITS = {
    "营收同比": 10000.0,        # |%| 超过 10000% 视为脏值
    "净利润同比": 10000.0,      # |%| 同上
    "市盈率(TTM)": 1000.0,      # 正常 PE 多在 -1000~1000（负值为亏损股，放行）
    "市净率(PB)": 1000.0,       # PB 正常 <= 1000
    "ROE(净资产收益率)": 1000.0,  # |%| 正常 <= 1000%
    "股息率(TTM)": 100.0,       # |%| 正常 <= 100
}


def _sanitize_financials(fin: dict) -> dict:
    """就地过滤财报字段的脏值：超出合理区间的百分比/倍数归「暂无」。"""
    if not isinstance(fin, dict):
        return fin
    for key, limit in _FIN_SANE_LIMITS.items():
        val = fin.get(key, "暂无")
        if val in ("暂无", "", None):
            continue
        try:
            num = float(str(val).replace("%", "").replace(",", "").strip())
        except (ValueError, TypeError):
            fin[key] = "暂无"
            continue
        if abs(num) > limit:
            fin[key] = "暂无"
    return fin


def enrich_stock(code: str, name: str, price: float = 0.0, news_limit: int = 3) -> dict:
    """拉取单只标的的多维数据快照（带容错，单只失败不影响整体）。"""
    try:
        snap = _get_fetcher().fetch_full_snapshot(code, name, news_limit=news_limit)
        snap["price"] = price
        _sanitize_financials(snap.get("financials", {}))  # 🔧 过滤脏值，下游统一干净
        # 📰 技术指标 + 新闻股价归因（布林线 + 甄别消息 + 相对大盘超额），失败不影响主流程
        try:
            tech = compute_technicals(snap.get("kline") or [], price)
            snap["technicals"] = tech
            mkt = None
            if get_market_snapshot is not None:
                try:
                    mkt = get_market_snapshot()  # {'pct':..., 'summary':...}
                except Exception:
                    mkt = None
            snap["attribution"] = attribute_news_impact(
                snap.get("news_digest") or {}, tech, mkt, price)
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ 技术/归因计算 {name}({code}) 跳过: {str(e)[:50]}")
            snap.setdefault("technicals", {})
            snap.setdefault("attribution", "")
        return snap
    except Exception as e:
        print(f"⚠️ 富集 {name}({code}) 数据失败: {e}")
        return {
            "code": str(code).replace("sh", "").replace("sz", "").replace("bj", "").strip(),
            "name": name, "price": price,
            "financials": {"市盈率(TTM)": "暂无", "市净率(PB)": "暂无",
                           "ROE(净资产收益率)": "暂无", "营收同比": "暂无",
                           "净利润同比": "暂无", "股息率(TTM)": "暂无"},
            "dividend_yield": "暂无", "capital_flow": "暂无",
            "news": [], "news_digest": {}, "industry_news": [],
            "kline": [], "technicals": {}, "attribution": "",
        }


# ──────────────────────────────────────────────────────────────
# 1.5 技术指标（布林线 BOLL 20,2 / MA20 / 位置），纯标准库计算
# ──────────────────────────────────────────────────────────────
def compute_technicals(kline: list, price: float = 0.0) -> dict:
    """由日K算布林线与位置。返回空 dict 表示数据不足（调用方降级跳过）。
    kline: [{'close':..., 'volume':...}, ...] 按日期升序。
    """
    if not kline or len(kline) < 10:
        return {}
    try:
        closes = [float(b.get("close", 0)) for b in kline if float(b.get("close", 0)) > 0]
    except (ValueError, TypeError, AttributeError):
        return {}
    if len(closes) < 10:
        return {}
    n = min(20, len(closes))
    win = closes[-n:]
    ma = sum(win) / n
    var = sum((x - ma) ** 2 for x in win) / n
    sd = var ** 0.5
    upper, lower = ma + 2 * sd, ma - 2 * sd
    cur = float(price) if price and price > 0 else closes[-1]
    bandwidth = (upper - lower) / ma * 100 if ma else 0.0
    if upper != lower:
        pct_b = (cur - lower) / (upper - lower)  # 0=下轨, 1=上轨, 可越界
    else:
        pct_b = 0.5
    if cur > upper:
        pos = "突破上轨"
    elif cur < lower:
        pos = "跌破下轨"
    elif pct_b >= 0.8:
        pos = "接近上轨"
    elif pct_b <= 0.2:
        pos = "接近下轨"
    elif pct_b >= 0.55:
        pos = "中上轨"
    else:
        pos = "中下轨"
    # 近5日/当日涨跌
    day_chg = 0.0
    if len(closes) >= 2 and closes[-2]:
        day_chg = (closes[-1] - closes[-2]) / closes[-2] * 100
    week_chg = 0.0
    if len(closes) >= 6 and closes[-6]:
        week_chg = (closes[-1] - closes[-6]) / closes[-6] * 100
    # 量能：最新量 / 前5日均量
    vol_ratio = 1.0
    try:
        vols = [float(b.get("volume", 0)) for b in kline[-6:]]
        if len(vols) >= 6 and sum(vols[:5]) > 0:
            vol_ratio = vols[-1] / (sum(vols[:5]) / 5)
    except (ValueError, TypeError, AttributeError, ZeroDivisionError):
        pass
    return {
        "ma20": round(ma, 3), "upper": round(upper, 3), "lower": round(lower, 3),
        "pct_b": round(pct_b, 3), "bandwidth": round(bandwidth, 2), "position": pos,
        "day_chg": round(day_chg, 2), "week_chg": round(week_chg, 2),
        "vol_ratio": round(vol_ratio, 2),
    }


def attribute_news_impact(news_digest: dict, tech: dict, market: dict = None,
                          price: float = 0.0) -> str:
    """新闻-股价归因：判断当前涨跌主要是【消息驱动 / 大市波动 / 技术性波动 / 无明显催化】。
    证据链 = 新闻情绪(已甄别) + 布林线位置 + 个股相对大盘的超额收益。
    LLM 不可用时这套规则也能给出中肯归因，三个 agent 共用。
    """
    market = market or {}
    if not tech:
        digest = news_digest or {}
        st = digest.get("stats", {}) or {}
        nb = len(digest.get("bull_points", []) or [])
        nr = len(digest.get("bear_points", []) or [])
        if nb or nr:
            tone = f"甄别后有 {nb} 条利多 / {nr} 条利空消息"
            return f"📰 归因：{tone}，但缺历史K线无法校验价格位置，暂判【消息面偏{'多' if nb > nr else '空'}，待技术确认】。"
        return "📰 归因：暂无有效消息与技术数据，维持中性观察。"

    digest = news_digest or {}
    nb = len(digest.get("bull_points", []) or [])
    nr = len(digest.get("bear_points", []) or [])
    day_chg = tech.get("day_chg", 0.0)
    # 大盘当日涨跌：优先用结构化 pct 字段，其次从 summary 文本解析
    mkt_chg = 0.0
    if isinstance(market.get("pct"), (int, float)):
        mkt_chg = float(market["pct"])
    else:
        m = re.search(r"([+-]?\d+\.?\d*)%", str(market.get("summary", "")))
        if m:
            try:
                mkt_chg = float(m.group(1))
            except ValueError:
                mkt_chg = 0.0
    excess = day_chg - mkt_chg  # 相对大盘超额
    pos = tech.get("position", "")
    pb = tech.get("pct_b", 0.5)
    vr = tech.get("vol_ratio", 1.0)
    pos_word = f"股价处布林{pos}（%B={pb:.2f}）"

    # 判定主因
    reasons = []
    verdict = ""
    up_move = day_chg > 0
    news_bull = nb > nr
    news_bear = nr > nb
    # 只要有至少一条明确方向的甄别消息即纳入消息驱动判定（超额达标才成立）
    strong_news = (nb + nr) >= 1

    if strong_news and news_bull and excess >= 1.0:
        verdict = "消息驱动（利多）"
        lead = (digest.get("bull_points") or [""])[0]
        reasons.append(f"个股涨 {day_chg:+.1f}% 跑赢大盘 {mkt_chg:+.1f}%（超额 {excess:+.1f}%），与甄别利多同向")
        reasons.append(f"催化：{str(lead)[:34]}")
    elif strong_news and news_bear and excess <= -1.0:
        verdict = "消息驱动（利空）"
        lead = (digest.get("bear_points") or [""])[0]
        reasons.append(f"个股跌 {day_chg:+.1f}% 弱于大盘 {mkt_chg:+.1f}%（超额 {excess:+.1f}%），与甄别利空同向")
        reasons.append(f"压制：{str(lead)[:34]}")
    elif abs(excess) < 1.0 and abs(mkt_chg) >= 0.5:
        verdict = "大市波动主导"
        reasons.append(f"个股 {day_chg:+.1f}% 基本跟随大盘 {mkt_chg:+.1f}%（超额仅 {excess:+.1f}%），非个股独立行情")
    elif pos in ("突破上轨", "跌破下轨", "接近上轨", "接近下轨") and not strong_news:
        verdict = "技术性波动"
        reasons.append(f"无明显个股消息，但{pos_word}、量比 {vr:.1f}，属技术位波动")
    else:
        verdict = "多因素交织" if (nb or nr) else "无明显催化"
        if nb or nr:
            reasons.append(f"甄别消息 {nb} 多/{nr} 空，涨跌 {day_chg:+.1f}% 与消息方向{'部分吻合' if (news_bull == up_move) else '不一致'}")
        else:
            reasons.append(f"无有效个股消息，{pos_word}，当日 {day_chg:+.1f}%")

    reasons.append(f"技术面：{pos_word}，带宽 {tech.get('bandwidth', 0):.1f}%，近5日 {tech.get('week_chg', 0):+.1f}%")
    return f"📰 归因【{verdict}】：" + "；".join(reasons) + "。"


# ──────────────────────────────────────────────────────────────
# 2. 风险提示（规则，不依赖 LLM）
# ──────────────────────────────────────────────────────────────
def build_risk_hint(snap: dict, strategy: str = "") -> str:
    """根据财报/估值/策略生成风险提示要点。"""
    hints = []
    fin = snap.get("financials", {}) or {}
    pe = fin.get("市盈率(TTM)", "-")
    roe = fin.get("ROE(净资产收益率)", "-")
    net_yoy = fin.get("净利润同比", "-")
    div = snap.get("dividend_yield", "暂无")

    try:
        pe_v = float(str(pe).replace("%", ""))
        if pe_v > 60:
            hints.append(f"估值偏高（PE {pe}），注意追高风险")
        elif pe_v <= 0:
            hints.append("当前亏损（PE 为负），基本面承压")
    except (ValueError, TypeError):
        pass

    if "负值" in str(net_yoy) or str(net_yoy).startswith("-"):
        hints.append(f"净利润同比下滑（{net_yoy}），盈利质量需警惕")

    if "三倍量" in strategy:
        hints.append("动量短线策略，波动大、止损纪律要严格执行")

    if div not in ("暂无", "", None) and div != "暂无":
        hints.append(f"股息率 {div}，具备一定红利防守属性")

    if not hints:
        hints.append("暂无显著基本面风险信号，但仍需关注大盘与板块系统性风险")
    return "；".join(hints)


# ──────────────────────────────────────────────────────────────
# 3. 多维度文字分析（LLM 优先，模板降级）
# ──────────────────────────────────────────────────────────────
def _snapshot_to_text(snap: dict, strategy: str, price: float) -> str:
    fin = snap.get("financials", {}) or {}
    fin_str = "、".join(f"{k}:{v}" for k, v in fin.items() if v not in ("暂无", "", None)) or "财务数据暂无"
    news = snap.get("news", []) or []
    news_str = "；".join(n.get("title", "") for n in news[:4]) or "暂无重大舆情"
    # 📰 甄别后的结构化要点（利多/利空/行业），优先喂给 LLM，确保"关键新闻"被重点解读
    digest = snap.get("news_digest", {}) or {}
    key_points = []
    if digest.get("bull_points"):
        key_points.append("【利多】" + "；".join(digest["bull_points"][:3]))
    if digest.get("bear_points"):
        key_points.append("【利空】" + "；".join(digest["bear_points"][:3]))
    if digest.get("industry_points"):
        key_points.append("【行业】" + "；".join(digest["industry_points"][:2]))
    industry_news = snap.get("industry_news", []) or []
    ind_titles = "；".join(n.get("title", "") for n in industry_news[:2])
    digest_str = ("\n".join(key_points) + (f"\n【板块消息】{ind_titles}" if ind_titles else "")) if key_points else ""
    tech = snap.get("technicals", {}) or {}
    tech_str = ""
    if tech:
        tech_str = (f"\n技术面：布林位置{tech.get('position', '-')} "
                    f"日涨跌{tech.get('day_chg', '-')}% 量比{tech.get('vol_ratio', '-')}")
    return (
        f"标的：{snap.get('name')}({snap.get('code')}) 现价约{price}元 策略:{strategy}\n"
        f"财报估值：{fin_str}\n"
        f"股息率：{snap.get('dividend_yield')} 主力净流入：{snap.get('capital_flow')}\n"
        f"{digest_str or ('当日舆情：' + news_str)}\n"
        f"原始舆情：{news_str}{tech_str}"
    )


def _template_analysis(snap: dict, strategy: str, price: float) -> str:
    fin = snap.get("financials", {}) or {}
    pe = fin.get("市盈率(TTM)", "暂无")
    roe = fin.get("ROE(净资产收益率)", "暂无")
    rev_yoy = fin.get("营收同比", "暂无")
    net_yoy = fin.get("净利润同比", "暂无")
    div = snap.get("dividend_yield", "暂无")
    cap = snap.get("capital_flow", "暂无")
    news = snap.get("news", []) or []
    digest = snap.get("news_digest", {}) or {}

    # 📰 消息面优先用甄别后的关键要点（利多/利空/行业），确保"重要新闻"真正出现在推送里
    msg_bits = []
    bull = digest.get("bull_points") or []
    bear = digest.get("bear_points") or []
    ind = digest.get("industry_points") or []
    if bull:
        msg_bits.append("利多:" + "；".join(bull[:2]))
    if bear:
        msg_bits.append("利空:" + "；".join(bear[:2]))
    if ind:
        msg_bits.append("行业:" + "；".join(ind[:2]))
    if msg_bits:
        msg = "｜".join(msg_bits)
    elif news:
        msg = "；".join(n.get("title", "") for n in news[:2])
    else:
        msg = "暂无重大舆情"

    net_ok = str(net_yoy) not in ("暂无", "-", "", "None") and not str(net_yoy).startswith("-")
    pe_num = None
    try:
        pe_num = float(str(pe).replace("%", "").replace(",", ""))
    except (ValueError, TypeError):
        pass
    val_level = "偏高" if (pe_num is not None and pe_num > 60) else ("偏低" if (pe_num is not None and 0 < pe_num < 15) else "中性")

    # 💰 资金流向判断：解析数值符号，避免"净流入-1794万"被误判为流入
    cap_s = str(cap)
    cap_flow_desc = "数据暂无"
    if cap_s not in ("暂无", "-", "", "None"):
        try:
            cap_val = float(cap_s.replace(",", "").replace("亿", "").replace("万", "").strip())
            if "亿" in cap_s:
                cap_val *= 100000000
            elif "万" in cap_s:
                cap_val *= 10000
            if cap_val > 0:
                cap_flow_desc = "呈净流入态势"
            elif cap_val < 0:
                cap_flow_desc = "呈净流出态势（资金撤离，谨慎）"
            else:
                cap_flow_desc = "基本持平"
        except (ValueError, TypeError):
            cap_flow_desc = "数据暂无"

    # 📉 财务整体是否可得（用于给出明确的降级原因，而不是笼统「暂无」）
    _fin_keys = ("市盈率(TTM)", "ROE(净资产收益率)", "营收同比", "净利润同比")
    fin_empty = all(str(fin.get(k, "暂无")) in ("暂无", "-", "", "None") for k in _fin_keys)

    if fin_empty:
        return (
            "【财报面】⚠️ 财务数据源暂不可用（估值/财务多节点均未命中，腾讯兜底节点亦未返回有效字段）。\n"
            "  📊 财务面总结：暂无法评估（建议在部署机运行 `python3 hedge_fund/strategies/data_source_doctor.py "
            f"{snap.get('code', '')} {snap.get('name', '')}` 自检节点连通性）。\n"
            f"【资金面】当日主力净流入 {cap}，资金{cap_flow_desc}。\n"
            f"【消息面】{msg}。\n"
            f"【盘面/策略】按「{strategy}」信号入选，现价约 {price}元，注意止损纪律。"
        )

    # 盈利 / 成长 定性（让财务面不止罗列数字，而有判断）
    def _num_of(x):
        try:
            return float(str(x).replace("%", "").replace(",", ""))
        except (ValueError, TypeError):
            return None

    roe_n, rev_n, net_n = _num_of(roe), _num_of(rev_yoy), _num_of(net_yoy)
    if roe_n is None:
        profit_desc = "盈利能力待披露"
    elif roe_n >= 10:
        profit_desc = "盈利能力优秀"
    elif roe_n >= 5:
        profit_desc = "盈利能力一般"
    else:
        profit_desc = "盈利能力偏弱"

    if rev_n is not None and net_n is not None:
        if rev_n > 0 and net_n > 0:
            grow_desc = "营收净利双增，成长性较好"
        elif rev_n < 0 and net_n < 0:
            grow_desc = "营收净利双降，基本面承压"
        elif rev_n > 0 and net_n < 0:
            grow_desc = "增收不增利，成本/费用压制利润"
        else:
            grow_desc = "增利不增收，增长质量待观察"
    else:
        grow_desc = "成长性待观察"

    mcap = str(fin.get("总市值(亿)", "暂无"))
    mcap_str = f"{mcap}亿" if mcap not in ("暂无", "-", "") else "暂无"
    pb = fin.get("市净率(PB)", "暂无")

    # 📊 财务面综合总结：估值 / 盈利 / 成长三因子合成一句结论
    fin_score = 0
    if pe_num is not None:
        if pe_num <= 0:
            fin_score -= 1
        elif pe_num < 15:
            fin_score += 1
        elif pe_num > 60:
            fin_score -= 1
    if roe_n is not None:
        fin_score += 1 if roe_n >= 10 else (-1 if roe_n < 5 else 0)
    if rev_n is not None and net_n is not None:
        if rev_n > 0 and net_n > 0:
            fin_score += 1
        elif rev_n < 0 and net_n < 0:
            fin_score -= 1
    fin_verdict = "良好" if fin_score >= 2 else ("承压" if fin_score <= -1 else "中性")
    # 成长描述里可能带"，基本面承压"尾巴，与判定词重复，拼接时剥离
    grow_brief = grow_desc.split("，")[0]

    return (
        f"【财报面】PE {pe} / PB {pb} / 总市值 {mcap_str}；ROE {roe}，营收同比 {rev_yoy}，净利同比 {net_yoy}。\n"
        f"  盈利：{profit_desc}；成长：{grow_desc}。\n"
        f"  📊 财务面总结：基本面{fin_verdict}（估值{val_level}＋{profit_desc}＋{grow_brief}）。\n"
        f"【估值/红利】估值{val_level}，"
        f"股息率 {div}（{'有红利防守' if div not in ('暂无','') else '无'}）。\n"
        f"【资金面】当日主力净流入 {cap}，资金{cap_flow_desc}。\n"
        f"【消息面】{msg}。\n"
        f"【盘面/策略】按「{strategy}」信号入选，现价约 {price}元，注意止损纪律。"
    )


def generate_analysis_text(code: str, name: str, price: float, snap: dict, strategy: str,
                           max_chars: int = 400) -> str:
    """生成个股多维度分析文字。LLM 可用则优先，否则模板降级。"""
    if make_llm is not None:
        try:
            llm = make_llm(timeout=_LLM_TIMEOUT, max_tokens=600)
            system = (
                "你是A股资深分析师。基于给定数据，输出简洁的多维度个股分析，"
                "必须涵盖：财报面（盈利/估值，并给出一句基本面总结：良好/中性/承压）、"
                "资金面（主力流向）、消息面（舆情）、"
                "盘面与策略，并给出一句风险提示。用中文分点，克制在350字以内，不要寒暄。"
            )
            user = _snapshot_to_text(snap, strategy, price)
            out = llm.complete(system, user).strip()
            if out:
                # 清理可能的代码围栏
                out = out.replace("```", "").strip()
                return out[:max_chars]
        except Exception as e:
            print(f"⚠️ LLM 分析 {name}({code}) 失败，降级模板: {e}")

    return _template_analysis(snap, strategy, price)[:max_chars]


def summarize_for_feishu(analysis_text: str, limit: int = 300) -> str:
    """飞书单元格对长度敏感，截断为摘要。"""
    if not analysis_text:
        return ""
    return analysis_text[:limit] + ("…" if len(analysis_text) > limit else "")


# ──────────────────────────────────────────────────────────────
# 4. 企业微信分段推送工具（防封锁）
# ──────────────────────────────────────────────────────────────
# 企业微信群机器人 markdown.content 上限为 4096【字节】（不是字符）。
# 中文 utf8 通常 3 字节、emoji 4 字节。实测逼近 4096 的长消息在移动端会被折叠/屏蔽，
# 因此默认单条控制在 1800 字节（约 600 汉字），留出充足余量，配合「信息分层」每条只讲一个主题。
WECHAT_MARKDOWN_MAX_BYTES = 4096
WECHAT_SAFE_BYTES = max(512, int(os.environ.get("WECHAT_SAFE_BYTES", "1800")))


def _utf8_prefix_by_bytes(text: str, max_bytes: int) -> str:
    """按 utf8 字节截取前缀，绝不截断多字节字符。"""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    cut = raw[:max_bytes]
    while cut:
        try:
            return cut.decode("utf-8")
        except UnicodeDecodeError:
            cut = cut[:-1]
    return ""


def split_wechat_message(text: str, max_bytes: int = WECHAT_SAFE_BYTES, header: str = "") -> list:
    """按【UTF-8 字节】安全分段，确保企业微信 markdown.content 不超过 4096 字节。

    优先按换行自然边界切，单行超长则硬切；header 提供时每一段都前置抬头和段号，
    且抬头占用也计入字节预算，避免多只个股拆段后混淆或再次超限。
    """
    if not text:
        return []
    max_bytes = min(int(max_bytes), WECHAT_MARKDOWN_MAX_BYTES)
    header = _utf8_prefix_by_bytes(header, max(0, max_bytes - 64)) if header else ""
    # 为段号/换行预留 32 字节
    body_max = max(128, max_bytes - len(header.encode("utf-8")) - 32)

    chunks = []
    cur = ""
    for line in text.split("\n"):
        candidate = (cur + "\n" + line) if cur else line
        if len(candidate.encode("utf-8")) <= body_max:
            cur = candidate
            continue
        if cur:
            chunks.append(cur)
        # 单行超长：按字节硬切，保证每段都是合法 utf8
        while len(line.encode("utf-8")) > body_max:
            piece = _utf8_prefix_by_bytes(line, body_max)
            if not piece:
                break
            chunks.append(piece)
            line = line[len(piece):]
        cur = line
    if cur:
        chunks.append(cur)

    if header and len(chunks) > 1:
        total = len(chunks)
        return [f"{header}（{i}/{total}）\n{p}" for i, p in enumerate(chunks, 1)]
    if header:
        return [f"{header}\n{chunks[0]}"]
    return chunks


def send_wechat_markdown(webhook: str, parts: list, label: str = "企业微信", max_retries: int = 2) -> bool:
    """统一发送企业微信 markdown 分段：字节校验 + HTTP/errcode 检查 + 失败重试 + 明确日志。

    返回 True 仅表示所有分段均发送成功；任一分段失败返回 False，供入口以非零码退出，
    让 GitHub Actions 显示失败，避免『日志绿色但群里没消息』。
    """
    if not webhook or not webhook.startswith("http"):
        print(f"⚠️ [{label}] 未配置有效 WECHAT_WEBHOOK，跳过推送。")
        return False
    if requests is None:
        print(f"❌ [{label}] requests 未安装，无法推送。")
        return False
    if not parts:
        print(f"⚠️ [{label}] 没有可推送的内容。")
        return False

    ok = True
    total = len(parts)
    for idx, part in enumerate(parts, 1):
        size = len(part.encode("utf-8"))
        if size > WECHAT_MARKDOWN_MAX_BYTES:
            print(f"❌ [{label}] 分段 {idx}/{total} 为 {size} 字节，超过 4096 字节上限，跳过。")
            ok = False
            continue
        payload = {"msgtype": "markdown", "markdown": {"content": part.replace("```", "")}}
        sent = False
        last_err = ""
        for attempt in range(1, max_retries + 1):
            try:
                res = requests.post(webhook, json=payload,
                                    headers={"Content-Type": "application/json"}, timeout=10)
                try:
                    data = res.json()
                except ValueError:
                    data = {}
                if res.status_code == 200 and data.get("errcode") == 0:
                    print(f"✅ [{label}] 分段 {idx}/{total} 推送成功（{size} 字节）。")
                    sent = True
                    break
                last_err = f"HTTP {res.status_code}, errcode={data.get('errcode')}, errmsg={data.get('errmsg')}"
            except Exception as e:  # noqa: BLE001
                last_err = f"{type(e).__name__}: {e}"
            if attempt < max_retries:
                print(f"⚠️ [{label}] 分段 {idx}/{total} 第 {attempt} 次失败：{last_err}；重试...")
                time.sleep(2)
        if not sent:
            print(f"❌ [{label}] 分段 {idx}/{total} 推送失败：{last_err}")
            ok = False
        time.sleep(1)  # 节流，避免触发频率限制
    print(f"📨 [{label}] 推送结束：{total} 段，{'全部成功' if ok else '存在失败'}。")
    return ok


if __name__ == "__main__":
    # 简单自测（不联网）：验证降级模板与分段逻辑
    demo = enrich_stock("600000", "浦发银行", 10.0)
    print("快照:", demo)
    print("风险:", build_risk_hint(demo, "右侧启动"))
    print("模板分析:", generate_analysis_text("600000", "浦发银行", 10.0, demo, "右侧启动"))
    long = "段落\n" * 200
    print("分段数:", len(split_wechat_message(long, 1800)))
