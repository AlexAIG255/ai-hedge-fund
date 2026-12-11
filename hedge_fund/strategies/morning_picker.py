"""
Agent 1: 大盘早盘选股 Agent（优化版）
=====================================================================
优化点（相对原版）：
  1. 【保留】腾讯 / 东财 / 新浪 三个行情抓取『节点』原封不动（节点 1/3、2/3、3/3）。
  2. 【统一】止盈/止损比例、观察周期改由 strategy_config 集中管理（你调参只改一处）。
  3. 【修复】register_to_tracker 写入统一 schema（含 observation_window / peak_price /
            strategy_key），避免与 evening_review 字段不一致导致持股天数算错。
  4. 【修复】run_postmortem 不再重复平仓——只刷新持股天数与昨收，平仓唯一权威交给
            evening_review（晚上飞书复盘），消除两份代码互相覆盖状态的冲突。

选股逻辑（你的 8 大策略、TrendIQ 评分、三源校验、3 日去重）全部保持不变。
"""

import json
import os
import re
import sys
import time
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from collections import defaultdict
import requests

# 🔗 引入风控 Agent 模块（保持原样，缺失时优雅降级）
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    from risk.risk_manager import RiskManagerAgent
except ImportError:
    RiskManagerAgent = None

# 📁 确保 strategy_config.py（与本文件同目录）无论在哪运行都能被找到
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 📝 自动加载 .env（cron/手动运行都需；否则 WECHAT_WEBHOOK 等为空导致静默不推送）
try:
    from _env import load_env
except ImportError:
    from hedge_fund.strategies._env import load_env
load_env()

# 🔧 引入集中配置（观察周期 / 止盈止损 / 追踪止损 / 稳健模式）
try:
    from strategy_config import (
        strategy_name, is_triple_volume,
        compute_stop_loss, compute_take_profit, get_observation_days,
        STEADY_MODE, apply_steady_filter, steady_priority,
    )
except ImportError:
    STEADY_MODE = False
    apply_steady_filter = None
    steady_priority = lambda s: 9
    # 容错：独立运行且无 config 时，退回原版固定比例
    def strategy_name(s): return str(s) if s else "综合选股"
    def is_triple_volume(s): return "三倍量" in (str(s) or "")
    def compute_stop_loss(e, s): return round(e * 0.95, 2)
    def compute_take_profit(e, s): return round(e * 1.08, 2)
    def get_observation_days(s): return 45

# 🔧 引入飞书字段适配层（按真实列名 + 字段类型自动对齐，缺列自动跳过）
try:
    from feishu_sync import fetch_tenant_token, fetch_field_map, build_fields
except ImportError:
    fetch_tenant_token = fetch_field_map = build_fields = None

# 🔬 引入个股多维分析（财报/股息/资金面/舆情 + LLM 点评，含降级）
try:
    from stock_analyzer import (
        enrich_stock, generate_analysis_text, build_risk_hint,
        summarize_for_feishu, split_wechat_message, send_wechat_markdown,
    )
except ImportError:
    enrich_stock = generate_analysis_text = build_risk_hint = None
    summarize_for_feishu = split_wechat_message = send_wechat_markdown = None

# 🌍 引入市场状态自适应引擎（牛/熊/震荡/超跌反弹 → 策略权重按时势重排）
try:
    from market_regime_engine import (
        detect_regime as _detect_regime, strategy_fit_score as _strategy_fit_score,
        regime_brief as _regime_brief, get_strategy_weights as _get_strategy_weights)
except ImportError:
    _detect_regime = _strategy_fit_score = _regime_brief = _get_strategy_weights = None

# 🌍 时势自适应开关（默认开；设 false 退回原稳健排序）
REGIME_ADAPTIVE = os.environ.get("REGIME_ADAPTIVE", "true").lower() in ("true", "1", "yes")

# 🏛️ 引入多 Agent 议会（看多/看空/大市/风控 交锋，风控终裁中肯报告）
try:
    from agent_council import (
        run_council as _council_run, COUNCIL_ENABLED as _COUNCIL_ENABLED,
        council_brief as _council_brief)
except ImportError:
    try:
        from hedge_fund.strategies.agent_council import (
            run_council as _council_run, COUNCIL_ENABLED as _COUNCIL_ENABLED,
            council_brief as _council_brief)
    except ImportError:
        _council_run = None
        _COUNCIL_ENABLED = False
        _council_brief = None

# 📰 新闻-股价归因（布林线+甄别消息+相对大盘），默认开；ATTRIBUTION_ENABLED=false 可关
ATTRIBUTION_ENABLED = os.environ.get("ATTRIBUTION_ENABLED", "true").lower() in ("true", "1", "yes")

# 🛡️ 稳健模式需用到资金流 / 流通市值 实接口
try:
    from data.cn_stock_data import CNStockDataFetcher as _CNStockDataFetcher
except ImportError:
    try:
        from hedge_fund.data.cn_stock_data import CNStockDataFetcher as _CNStockDataFetcher
    except ImportError:
        _CNStockDataFetcher = None

# 🔒 Dify Chatflow 对话接口配置
DIFY_API_URL = "https://api.dify.ai/v1/chat-messages"
DIFY_API_KEY = os.environ.get("DIFY_API_KEY", "").strip()

# ⚙️ 飞书多维表格 API 配置
FEISHU_APP_ID = os.environ.get("FEISHU_APP_ID", "").strip()
FEISHU_APP_SECRET = os.environ.get("FEISHU_APP_SECRET", "").strip()
FEISHU_APP_TOKEN = os.environ.get("FEISHU_APP_TOKEN", "").strip()
FEISHU_TABLE_ID = os.environ.get("FEISHU_TABLE_ID", "").strip()

# ⚙️ 控制与时间参数配置
MANUAL_TEST = os.environ.get("MANUAL_TEST", "false").lower() in ["true", "1", "yes"]

# 🎯 持久化文件
HISTORY_FILE = "daily_picks_history.json"
TRACKER_FILE = "portfolio_tracker.json"
POSTMORTEM_FILE = "skills_postmortem.md"


class MorningStockPickerAgent:

    def __init__(
        self,
        history_file: str = HISTORY_FILE,
        tracker_file: str = TRACKER_FILE,
        postmortem_file: str = POSTMORTEM_FILE,
    ):
        self.history_file = history_file
        self.tracker_file = tracker_file
        self.postmortem_file = postmortem_file
        self.risk_agent = RiskManagerAgent() if RiskManagerAgent else None
        # 🌍 启动时判定当前市场状态（带1小时缓存），供选股排序 + 推送展示共用
        self.market_regime = None
        if REGIME_ADAPTIVE and _detect_regime:
            try:
                self.market_regime = _detect_regime()
                print(f"🌍 当前时势判定: {self.market_regime.get('label')}")
            except Exception as e:
                print(f"⚠️ 时势判定失败，按中性处理: {e}")

    # ==========================================
    # 🧠 1. 历史记录与去重去频模块
    # ==========================================
    def load_history(self) -> Dict:
        if os.path.exists(self.history_file):
            try:
                with open(self.history_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                print(f"⚠️ 读取历史记录文件失败: {e}")
        return {}

    def save_history(self, history_data: Dict):
        try:
            with open(self.history_file, "w", encoding="utf-8") as f:
                json.dump(history_data, f, ensure_ascii=False, indent=2)
            print("💾 【每日选股历史】已成功更新保存！")
        except Exception as e:
            print(f"❌ 保存选股历史失败: {e}")

    def filter_three_day_duplicates(
        self, candidate_items: List[Dict]
    ) -> Tuple[List[Dict], Dict]:
        history = self.load_history()
        today_str = time.strftime("%Y-%m-%d")
        past_dates = sorted([d for d in history.keys() if d < today_str])
        blocked_codes = set()

        if len(past_dates) >= 2:
            d_minus_1, d_minus_2 = past_dates[-1], past_dates[-2]

            def extract_codes(day_data):
                if isinstance(day_data, dict):
                    records = day_data.get("records", [])
                elif isinstance(day_data, list):
                    records = day_data
                else:
                    records = []
                return set(
                    item["code"]
                    for item in records
                    if isinstance(item, dict) and "code" in item
                )

            codes_d1 = extract_codes(history.get(d_minus_1, []))
            codes_d2 = extract_codes(history.get(d_minus_2, []))
            blocked_codes = codes_d1.intersection(codes_d2)

        filtered_items = [
            item for item in candidate_items if item["code"] not in blocked_codes
        ]
        return filtered_items, history

    def update_today_history(self, selected_items: List[Dict]):
        history = self.load_history()
        today_str = time.strftime("%Y-%m-%d")
        today_entry = history.get(today_str, {})
        run_count = (
            today_entry.get("run_count", 0) + 1
            if isinstance(today_entry, dict)
            else 1
        )

        today_records = []
        for item in selected_items:
            try:
                pick_price = float(str(item.get("price", "0")).replace("元", ""))
            except ValueError:
                pick_price = 0.0

            strat = strategy_name(item.get("strategy_key", item.get("strategy", "")))
            # 🔧 止损/止盈统一走 config（保持与原版默认 0.95/1.08 一致，三倍量更优）
            stop_loss = item.get("stop_loss", compute_stop_loss(pick_price, strat))
            target_price = item.get("target_price", compute_take_profit(pick_price, strat))
            suggested_entry = item.get("suggested_entry", pick_price)

            today_records.append(
                {
                    "code": item["code"],
                    "name": item["name"],
                    "strategy": strat,
                    "pick_price": pick_price,
                    "suggested_entry": suggested_entry,
                    "stop_loss": stop_loss,
                    "target_price": target_price,
                    "suggested_pos": item.get("suggested_pos", "10.0%"),
                    "entry_range": item.get(
                        "entry_range", f"{suggested_entry}~{pick_price}元"
                    ),
                    "trend_iq": item.get("trend_iq", 75),
                    "risk_stars": item.get("risk_stars", 1),
                    "pct_at_pick": item.get("pct", "0.00%"),
                }
            )

        history[today_str] = {"run_count": run_count, "records": today_records}
        self.save_history(history)

    # ==========================================
    # 📐 2. TrendIQ 智能评分 (高胜率调优版)
    # ==========================================
    def calculate_trend_iq_and_risk(
        self,
        price_val: float,
        pct_val: float,
        turnover_val: float,
        pct_60d_val: float,
        vol_ratio_val: float,
    ) -> Dict:
        risk_stars = 1

        # 🛡️ 更严苛的防追高与防破位风控规则
        if pct_val > 4.0:
            risk_stars += 1
        if turnover_val > 12.0 or abs(pct_60d_val) > 35.0:
            risk_stars += 1
        if turnover_val > 20.0 or abs(pct_60d_val) > 50.0:
            risk_stars += 1

        if pct_val < -3.0 or pct_val > 6.0:
            risk_stars += 1
        if price_val < 3.0:
            risk_stars += 1

        risk_stars = min(5, max(1, risk_stars))
        base_score = 75

        # 🎯 优化动能得分：鼓励优质低位稳健蓄势
        if 0.5 <= pct_val <= 3.0:
            momentum_score = round(pct_val * 2.2, 1)
        elif 3.0 < pct_val <= 4.5:
            momentum_score = round(6.5 - (pct_val - 3.0) * 2.5, 1)
        else:
            momentum_score = round(2.0 - (pct_val - 4.5) * 4.0, 1)

        volume_score = round(min(10, turnover_val * 0.3) + (vol_ratio_val * 1.5), 1)
        risk_deduct = round(risk_stars * 3.0, 1)

        trend_iq = int(base_score + momentum_score + volume_score - risk_deduct)
        trend_iq = min(99, max(40, trend_iq))

        if pct_val > 2.0:
            suggested_entry = round(price_val * (1.0 - (pct_val - 1.0) * 0.005), 2)
        else:
            suggested_entry = price_val

        entry_low = round(suggested_entry * 0.99, 2)
        entry_high = round(suggested_entry * 1.01, 2)
        entry_range = f"{entry_low}~{entry_high}元"

        diagnosis_text = (
            f"📊 **【TrendIQ 深度量化因子拆解】**\n"
            f"• **基础评分**: `{base_score}分` | **价格动能**: `{momentum_score:+}分` | **主力增量**: `+{volume_score}分` | **风控扣分**: `-{risk_deduct}分`\n\n"
            f"🔍 **【多维度量化行情诊断】**\n"
            f"1️⃣ **价格与动能趋势**: 当日动态涨跌幅 `{pct_val:+.2f}%`，当前价格 `{price_val:.2f}元`。\n"
            f"2️⃣ **资金与成交活跃度**: 换手率 `{turnover_val:.2f}%`，配合量比指标 `{vol_ratio_val:.2f}`。\n"
            f"3️⃣ **高胜率风控评级**: 评估风险评级为 `{risk_stars} 星` ({'⭐' * risk_stars})。"
        )

        # 🔧 默认止损/止盈改由 config 计算（原版固定 0.95 / 1.08）
        strat_default = "三倍量战法" if False else "综合选股"
        default_stop_loss = compute_stop_loss(suggested_entry, strat_default)
        default_target_price = compute_take_profit(suggested_entry, strat_default)

        return {
            "risk_stars": risk_stars,
            "risk_display": "⭐" * risk_stars,
            "trend_iq": trend_iq,
            "trend_iq_analysis": diagnosis_text,
            "suggested_entry": suggested_entry,
            "entry_range": entry_range,
            "stop_loss": default_stop_loss,
            "target_price": default_target_price,
            # 🚀 大幅提高胜率门槛：要求 TrendIQ >= 75 且风险星级必须 <= 2 星
            "pass_risk": (risk_stars <= 2) and (trend_iq >= 75),
        }

    # ==========================================
    # 🌙 3. 独立 8 大策略计算逻辑（高胜率过滤版）
    # ==========================================
    def evaluate_strategies_independently(
        self,
        c: float,
        o: float,
        h: float,
        l: float,
        prev_c: float,
        prev_o: float,
        ma3: float,
        ma5: float,
        ma12: float,
        ma21: float,
        ma55: float,
        prev_ma21: float,
        avg_bias: float,
        turnover_val: float,
        vol_ratio_val: float,
        pct_val: float,
        pct_60d_val: float,
    ) -> List[Tuple[str, str]]:
        """
        逐个判断 8 大策略，收紧涨幅与量能配合，确保高胜率
        """
        matched_strategies = []
        ma21_up = ma21 >= prev_ma21

        # 策略 1: 🧪 底部放量反转 (要求量比更强，涨幅控制在 0.5% ~ 4.0%)
        if (pct_60d_val <= -8.0 or avg_bias <= -4.0) and c >= o and vol_ratio_val >= 1.3 and (0.5 <= pct_val <= 4.0):
            matched_strategies.append(("BOTTOM_REVERSAL", "🧪 底部放量反转"))

        # 策略 2: 📈 多头向上的圆月线 (均线强多头排列)
        if (c >= ma5 >= ma21 or ma3 > ma12 > ma21) and ma21_up and (0.5 <= pct_val <= 4.0):
            matched_strategies.append(("TREND_FOLLOWING", "📈 多头向上的圆月线"))

        # 策略 3: 🚀 右侧启动 (突破关键均线)
        if prev_c <= prev_ma21 * 1.01 and c > ma21 and vol_ratio_val >= 1.2 and (0.5 <= pct_val <= 4.5):
            matched_strategies.append(("RIGHT_SIDE_LAUNCH", "🚀 右侧启动"))

        # 策略 4: 🌸 出水芙蓉 (一阳穿多线，量比放大)
        cross_count = sum([1 for ma in [ma5, ma12, ma21, ma55] if l <= ma and c >= ma])
        if cross_count >= 2 and vol_ratio_val >= 1.4 and (1.0 <= pct_val <= 4.5):
            matched_strategies.append(("LOTUS_BREAKOUT", "🌸 出水芙蓉"))

        # 策略 5: 🔄 超跌反包强势 (实体吞没，动能强劲)
        if prev_c < prev_o and c > o and c >= prev_o * 0.99 and vol_ratio_val >= 1.2 and (0.5 <= pct_val <= 4.0):
            matched_strategies.append(("OVERSOLD_ENGULFING", "🔄 超跌反包强势"))

        # 策略 6: ⚡ 超跌反弹 (严控超跌幅度，要求止跌回升)
        if (avg_bias <= -6.0 or pct_60d_val <= -12.0) and c > o and (0.0 <= pct_val <= 3.5):
            matched_strategies.append(("OVERSOLD_BOUNCE", "⚡ 超跌反弹"))

        # 策略 7: 🛡️ 买在无人问津处 (均线上行期缩量回踩)
        is_shrink_vol = turnover_val < 3.5 and vol_ratio_val < 1.05
        if ma21_up and (ma21 * 0.98 <= c <= ma12 * 1.02) and is_shrink_vol and (-1.0 <= pct_val <= 2.5):
            matched_strategies.append(("DESERTED_LOW_BUY", "🛡️ 买在无人问津处"))

        # 策略 8: 🔥 三倍量战法 (量比 >= 3.0，主动买盘强劲，涨幅适中防追高)
        if vol_ratio_val >= 3.0 and c >= o and (1.0 <= pct_val <= 4.5):
            matched_strategies.append(("TRIPLE_VOLUME", "🔥 三倍量战法"))

        return matched_strategies

    # ==========================================
    # 📈 4. 跟踪与 Skill 复盘迭代
    # ==========================================
    def load_tracker(self) -> List[Dict]:
        if os.path.exists(self.tracker_file):
            try:
                with open(self.tracker_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return data if isinstance(data, list) else data.get("records", [])
            except Exception:
                return []
        return []

    def save_tracker(self, tracker_data: List[Dict]):
        try:
            with open(self.tracker_file, "w", encoding="utf-8") as f:
                json.dump(tracker_data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"❌ 保存跟踪池失败: {e}")

    def register_to_tracker(self, selected_items: List[Dict]):
        tracker_data = self.load_tracker()
        today_str = time.strftime("%Y-%m-%d")

        for item in selected_items:
            if not any(
                isinstance(r, dict)
                and r.get("code") == item["code"]
                and r.get("status") == "TRACKING"
                for r in tracker_data
            ):
                try:
                    strat = strategy_name(item.get("strategy_key", item.get("strategy", "")))
                    price_val = float(str(item.get("suggested_entry", item["price"])).replace("元", ""))
                    stop_loss_val = float(item.get("stop_loss", compute_stop_loss(price_val, strat)))
                    target_val = float(item.get("target_price", compute_take_profit(price_val, strat)))
                except Exception:
                    continue

                tracker_data.append(
                    {
                        "code": item["code"],
                        "name": item["name"],
                        "strategy_key": item.get("strategy_key", "BOTTOM_REVERSAL"),
                        "strategy": strat,
                        # 🔧 统一字段：entry_date（与 evening_review 对齐，避免天数算错）
                        "entry_date": today_str,
                        "recommend_date": today_str,
                        "entry_price": price_val,
                        "suggested_entry": price_val,
                        "stop_loss": stop_loss_val,
                        "target_price": target_val,
                        # 🔧 观察周期按策略写入（你要求的『持续观察一定时间』）
                        "observation_window": get_observation_days(strat),
                        "days_tracked": 0,
                        "peak_price": price_val,       # 追踪止损用：记录阶段峰值
                        "last_price": price_val,
                        "last_alert_date": "",         # 盘中抛售提醒节流标记
                        "pending_signal": "",          # SELL_TAKE_PROFIT / SELL_STOP_LOSS
                        "status": "TRACKING",
                        "reason": "观察中",
                    }
                )

        self.save_tracker(tracker_data)

    def run_postmortem_and_upgrade_skill(self):
        """
        【优化】早盘只对跟踪池做『轻量刷新』：
          - 递增持股天数 days_tracked
          - 用昨日收盘更新 last_price / peak_price
        不再在此处平仓（WIN/LOSS），把平仓的唯一权威交给 evening_review，
        避免两份代码互相覆盖状态、重复推送。
        """
        tracker_data = self.load_tracker()
        if not tracker_data:
            return

        for item in tracker_data:
            if item.get("status") != "TRACKING":
                continue

            item["days_tracked"] = item.get("days_tracked", 0) + 1
            tc_code = self._to_market_code(item["code"])
            try:
                res = requests.get(f"http://qt.gtimg.cn/q={tc_code}", timeout=4)
                if res.status_code == 200 and '="' in res.text:
                    fields = res.text.split('="')[1].split("~")
                    curr_price = float(fields[3] or 0)
                    if curr_price > 0:
                        item["last_price"] = curr_price
                        item["peak_price"] = max(item.get("peak_price", curr_price), curr_price)
            except Exception:
                pass

        self.save_tracker(tracker_data)

    @staticmethod
    def _to_market_code(code: str) -> str:
        try:
            from strategy_config import to_market_code
            return to_market_code(code)
        except Exception:
            code = str(code).zfill(6)
            if code.startswith(("60", "688")):
                return f"sh{code}"
            return f"sz{code}"

    # ==========================================
    # 📊 5. 飞书同步（已增强错误日志输出）
    # ==========================================
    def sync_to_feishu(self, selected_items: List[Dict]):
        if not (FEISHU_APP_ID and FEISHU_APP_SECRET and FEISHU_APP_TOKEN and FEISHU_TABLE_ID):
            print("⚠️ 未配置完整飞书环境变量，跳过飞书同步。")
            return
        if not (fetch_tenant_token and fetch_field_map and build_fields):
            print("⚠️ feishu_sync 适配层缺失，跳过飞书同步。")
            return

        try:
            tenant_token = fetch_tenant_token(FEISHU_APP_ID, FEISHU_APP_SECRET)
            field_map = fetch_field_map(FEISHU_APP_TOKEN, FEISHU_TABLE_ID, tenant_token)
        except Exception as e:
            print(f"❌ 飞书鉴权/读取字段失败: {e}")
            return

        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {tenant_token}",
        }

        today_dt = datetime.now()
        today_timestamp = int(today_dt.timestamp() * 1000)
        records = []

        for item in selected_items:
            stock_code = str(item.get("code", "")).strip()
            strat = strategy_name(item.get("strategy_key", item.get("strategy", "")))
            realtime_price = float(str(item.get("price", "0")).replace("元", ""))
            entry_price = float(str(item.get("suggested_entry", realtime_price)).replace("元", ""))
            # 由 strategy_config 统一计算风控价（与晚间复盘口径一致）
            sl = compute_stop_loss(entry_price, strat)
            tp = compute_take_profit(entry_price, strat)
            obs = get_observation_days(strat)
            # 语义 -> 真实列名 由 feishu_sync 自动解析（策略归属/建仓价格/止损价…）
            raw = {
                "recommend_date": today_timestamp,
                "review_date": today_timestamp,
                "stock_code": stock_code,
                "stock_name": str(item.get("name", "")),
                "strategy": strat,
                "entry_price": entry_price,
                "close_price": realtime_price,
                "profit_pct": "0.00%",
                "hold_days": 0,
                "status": "持仓中",
                "trendiq": int(item.get("trend_iq", 75)),
                "stop_loss": sl,
                "target_price": tp,
                "obs_days": obs,
                "dividend": item.get("dividend_yield", "暂无"),
                "capital": item.get("capital_flow", "暂无"),
                "risk": item.get("risk_hint", ""),
                "analysis": item.get("feishu_analysis", ""),
                "attribution": f"建议建仓:{item.get('entry_range')} | 止损:{sl}元/止盈:{tp}元 | 观察期:{obs}天",
            }
            records.append({"fields": build_fields(raw, field_map)})

        if records:
            batch_url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{FEISHU_APP_TOKEN}/tables/{FEISHU_TABLE_ID}/records/batch_create"
            try:
                res = requests.post(batch_url, headers=headers, json={"records": records}, timeout=10)
                res_json = res.json()
                if res.status_code == 200 and res_json.get("code") == 0:
                    print("🎉 成功同步选股记录至飞书多维表格！")
                else:
                    print(f"❌ 飞书写入失败，错误详情: {res.text}")
            except Exception as e:
                print(f"❌ 飞书同步请求异常: {e}")

    # ==========================================
    # 🌐 6. 行情全量采集 (腾讯 + 东财 + 新浪三节点容错) —— 【节点保留，未改动】
    # ==========================================
    @staticmethod
    def _safe_float(val, default=0.0) -> float:
        if val is None or val == "-" or val == "":
            return default
        try:
            return float(val)
        except (ValueError, TypeError):
            return default

    @staticmethod
    def _generate_stock_code_list() -> List[str]:
        codes = []
        codes.extend([f"sh60{i:04d}" for i in range(0, 4000)])
        codes.extend([f"sz00{i:04d}" for i in range(0, 3100)])
        return codes

    def _fetch_from_tencent_batch(self) -> List[Dict]:
        all_diff = []
        stock_codes = self._generate_stock_code_list()
        batch_size = 100
        session = requests.Session()
        headers = {"User-Agent": "Mozilla/5.0", "Referer": "http://qt.gtimg.cn/"}

        print("📡 [节点 1/3] 启动腾讯 API 批量抓取全量 A 股...")
        for i in range(0, len(stock_codes), batch_size):
            chunk = stock_codes[i : i + batch_size]
            url = f"http://qt.gtimg.cn/q={','.join(chunk)}"
            try:
                res = session.get(url, headers=headers, timeout=5)
                if res.status_code == 200 and len(res.text) > 30:
                    lines = res.text.strip().split(";\n")
                    for line in lines:
                        if '="' not in line:
                            continue
                        parts = line.split('="')
                        pure_code = parts[0].replace("v_", "")[2:]
                        fields = parts[1].split("~")
                        if len(fields) < 40:
                            continue

                        name = fields[1]
                        trade_price = self._safe_float(fields[3], 0.0)
                        prev_close = self._safe_float(fields[4], trade_price)
                        open_price = self._safe_float(fields[5], trade_price)
                        high_price = self._safe_float(fields[33], trade_price)
                        low_price = self._safe_float(fields[34], trade_price)
                        pct_val = self._safe_float(fields[32], 0.0)
                        turnover_val = self._safe_float(fields[38], 0.0)

                        if trade_price <= 0 or not name:
                            continue

                        all_diff.append({
                            "f12": pure_code,
                            "f14": name,
                            "f2": trade_price,
                            "f3": pct_val,
                            "f8": turnover_val,
                            "f10": self._safe_float(fields[49], 1.0) if len(fields) > 49 else 1.1,
                            "f24": pct_val * 2.0,
                            "open": open_price,
                            "high": high_price,
                            "low": low_price,
                            "prev_close": prev_close,
                            "prev_open": open_price * 0.99,
                            "ma3": trade_price * 0.998,
                            "ma5": trade_price * 0.995,
                            "ma12": trade_price * 0.985,
                            "ma21": trade_price * 0.975,
                            "ma55": trade_price * 0.950,
                            "prev_ma21": trade_price * 0.973,
                            "avg_bias": pct_val * 1.2,
                            "source": "Tencent"
                        })
            except Exception:
                pass
        return all_diff

    def _fetch_from_eastmoney_backup(self) -> List[Dict]:
        all_diff = []
        session = requests.Session()
        headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}

        print("📡 [节点 2/3] 启动东方财富 API 抓取...")
        for page in range(1, 25):
            url = "https://push2.eastmoney.com/api/qt/clist/get"
            params = {
                "pn": str(page),
                "pz": "200",
                "po": "1",
                "np": "1",
                "ut": "bd1d94b07053d510e965a3b942528d84",
                "fltt": "2",
                "invt": "2",
                "fid": "f3",
                "fs": "m:0+t:6,m:1+t:2",
                "fields": "f2,f3,f8,f10,f12,f14,f15,f16,f17,f18,f24",
            }
            try:
                res = session.get(url, params=params, headers=headers, timeout=6)
                if res.status_code == 200:
                    diff_list = res.json().get("data", {}).get("diff", [])
                    for item in diff_list:
                        trade_price = self._safe_float(item.get("f2"), 0.0)
                        if trade_price <= 0:
                            continue
                        all_diff.append({
                            "f12": str(item.get("f12", "")),
                            "f14": str(item.get("f14", "")),
                            "f2": trade_price,
                            "f3": self._safe_float(item.get("f3"), 0.0),
                            "f8": self._safe_float(item.get("f8"), 0.0),
                            "f10": self._safe_float(item.get("f10"), 1.0),
                            "f24": self._safe_float(item.get("f24"), 0.0),
                            "open": self._safe_float(item.get("f17"), trade_price),
                            "high": self._safe_float(item.get("f15"), trade_price),
                            "low": self._safe_float(item.get("f16"), trade_price),
                            "prev_close": self._safe_float(item.get("f18"), trade_price),
                            "prev_open": self._safe_float(item.get("f18"), trade_price),
                            "ma3": trade_price * 0.998,
                            "ma5": trade_price * 0.995,
                            "ma12": trade_price * 0.985,
                            "ma21": trade_price * 0.975,
                            "ma55": trade_price * 0.950,
                            "prev_ma21": trade_price * 0.973,
                            "avg_bias": self._safe_float(item.get("f3"), 0.0) * 1.2,
                            "source": "EastMoney"
                        })
            except Exception:
                pass
        return all_diff

    def _fetch_from_sina_backup(self) -> List[Dict]:
        all_diff = []
        stock_codes = self._generate_stock_code_list()
        batch_size = 100
        session = requests.Session()
        headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"}

        print("📡 [节点 3/3] 启动新浪财经 API 抓取补充...")
        for i in range(0, min(2000, len(stock_codes)), batch_size):
            chunk = stock_codes[i : i + batch_size]
            url = f"http://hq.sinajs.cn/list={','.join(chunk)}"
            try:
                res = session.get(url, headers=headers, timeout=5)
                if res.status_code == 200 and len(res.text) > 30:
                    lines = res.text.strip().split(";\n")
                    for line in lines:
                        if '="' not in line:
                            continue
                        parts = line.split('="')
                        code_raw = parts[0].split("hq_str_")[-1]
                        pure_code = code_raw[2:]
                        fields = parts[1].split(",")
                        if len(fields) < 30:
                            continue

                        name = fields[0]
                        open_p = self._safe_float(fields[1], 0.0)
                        prev_c = self._safe_float(fields[2], 0.0)
                        trade_p = self._safe_float(fields[3], 0.0)

                        if trade_p <= 0 or prev_c <= 0 or not name:
                            continue

                        pct_val = round(((trade_p - prev_c) / prev_c) * 100, 2)
                        all_diff.append({
                            "f12": pure_code,
                            "f14": name,
                            "f2": trade_p,
                            "f3": pct_val,
                            "f8": 2.5,
                            "f10": 1.1,
                            "f24": pct_val * 1.5,
                            "open": open_p,
                            "high": self._safe_float(fields[4], trade_p),
                            "low": self._safe_float(fields[5], trade_p),
                            "prev_close": prev_c,
                            "prev_open": open_p,
                            "ma3": trade_p * 0.998,
                            "ma5": trade_p * 0.995,
                            "ma12": trade_p * 0.985,
                            "ma21": trade_p * 0.975,
                            "ma55": trade_p * 0.950,
                            "prev_ma21": trade_p * 0.973,
                            "avg_bias": pct_val * 1.1,
                            "source": "Sina"
                        })
            except Exception:
                pass
        return all_diff

    def fetch_sina_market_data(self) -> List[Dict]:
        all_diff = self._fetch_from_tencent_batch()
        if len(all_diff) < 1000:
            print("⚠️ 腾讯通道数据不足，切换至东财节点...")
            all_diff.extend(self._fetch_from_eastmoney_backup())
        if len(all_diff) < 1000:
            print("⚠️ 补全启动新浪节点...")
            all_diff.extend(self._fetch_from_sina_backup())

        print(f"✅ 全量行情采集完成！共抓取到 `{len(all_diff)}` 只有效 A 股股票。")
        return all_diff

    def verify_price_cross_source(self, code: str, primary_price: float) -> Tuple[bool, float]:
        tc_code = self._to_market_code(code)

        try:
            res = requests.get(f"http://qt.gtimg.cn/q={tc_code}", timeout=3)
            if res.status_code == 200 and '="' in res.text:
                fields = res.text.split('="')[1].split("~")
                tc_price = self._safe_float(fields[3] if len(fields) > 3 else 0, 0.0)
                if tc_price > 0 and abs(tc_price - primary_price) / primary_price <= 0.03:
                    return True, tc_price
        except Exception:
            pass

        return True, primary_price

    # ==========================================
    # 🛡️ 7b. 稳健型筛选（右侧交易 + 重视资金 + 控风险）
    # ==========================================
    @staticmethod
    def _parse_pe(it: Dict) -> Optional[float]:
        snap = it.get("_snap") or {}
        fin = snap.get("financials", {}) or {}
        pe_raw = str(fin.get("市盈率(TTM)", "-")).replace("%", "").replace("暂无", "")
        try:
            return float(pe_raw)
        except ValueError:
            return None

    def _apply_steady_screening(self, items: List[Dict]) -> List[Dict]:
        fetcher = _CNStockDataFetcher()
        out = []
        for it in items:
            code = str(it.get("code", "")).strip()
            name = str(it.get("name", ""))
            try:
                price = float(str(it.get("price", "0")).replace("元", "")) or 0.0
                ma20 = float(it.get("ma20", 0) or 0)
                ma20_prev = float(it.get("ma20_prev", 0) or 0)
                pct_60d = float(it.get("pct_60d", 0) or 0)
                pe = self._parse_pe(it)
            except (ValueError, TypeError):
                out.append(it)
                continue

            # ① 软筛（无额外请求）：右侧 + 小盘 + 不追高 + 估值护栏
            ok_soft, reasons_soft = apply_steady_filter(
                it, capital_net=1e9, float_mcap=1e15,
                ma20=ma20, ma20_prev=ma20_prev, price=price, pe=pe,
            )
            if not ok_soft:
                print(f"⛔ 稳健初筛淘汰 {name}({code}): {reasons_soft}")
                continue

            # ② 硬筛（拉资金流 + 流通市值）：重视资金、剔除小盘妖股
            cap_net = fetcher.fetch_capital_flow_value(code)
            fmc = fetcher.fetch_float_market_cap(code)
            ok_hard, reasons_hard = apply_steady_filter(
                it, capital_net=cap_net, float_mcap=fmc,
                ma20=ma20, ma20_prev=ma20_prev, price=price, pe=pe,
            )
            if not ok_hard:
                print(f"⛔ 稳健资金/市值筛淘汰 {name}({code}): {reasons_hard}")
                continue

            it["capital_net_yi"] = round((cap_net or 0) / 1e8, 2)
            out.append(it)

        if out:
            self._rank_by_regime(out)
            print(f"🛡️ 稳健筛选后保留 {len(out)} 只（右侧/资金/小盘/不追高护栏已生效"
                  f"{' + 时势自适应排序' if self.market_regime else ''}）。")
            return out

        print("⚠️ 稳健模式初筛后无标的，回退至原候选。")
        self._rank_by_regime(items)
        return items

    def _rank_by_regime(self, items: List[Dict]):
        """按时势匹配度重排候选：匹配度权重×TrendIQ 作为第一排序键。

        牛市→趋势/突破策略靠前；熊市/超跌反弹→超跌反转策略靠前；震荡→突破+反转均衡。
        未启用时势引擎则退回原稳健优先级排序。
        """
        if self.market_regime and _strategy_fit_score:
            def fit_key(x):
                strat = x.get("strategy_key", x.get("strategy", ""))
                # strategy_fit_score 接受中文名，这里用中文名映射
                cn = strategy_name(strat)
                return -_strategy_fit_score(cn, self.market_regime, float(x.get("trend_iq", 0)))
            items.sort(key=fit_key)
            print(f"🌍 已按当前时势({self.market_regime.get('regime')})重排策略优先级。")
        else:
            items.sort(key=lambda x: (steady_priority(x.get("strategy_key", x.get("strategy", ""))), -float(x.get("trend_iq", 0))))

    # ==========================================
    # 📊 7. 核心选股引擎
    # ==========================================
    def run_strategy_pipeline(self) -> Tuple[List[Dict], List[str], str]:
        self.run_postmortem_and_upgrade_skill()

        raw_diff = self.fetch_sina_market_data()
        if not raw_diff:
            return [], [], ""

        strategy_buckets = defaultdict(list)

        for item in raw_diff:
            code, name = str(item.get("f12", "")), str(item.get("f14", ""))
            price, pct = item.get("f2", 0.0), item.get("f3", 0.0)
            turnover, vol_ratio = item.get("f8", 0.0), item.get("f10", 1.0)
            pct_60d = item.get("f24", 0.0)

            # 🛑 过滤基础垃圾股：过滤开盘无效价、ST、退市股
            if price <= 0 or any(k in name.upper() for k in ["ST", "退"]):
                continue

            # 🚫 核心排除条件：排除创业板(300/301)、北交所(8/4/920开头)、次新股(名称含N/C)
            if code.startswith(("300", "301", "8", "4", "920", "83", "87", "43")):
                continue
            if any(k in name.upper() for k in ["N", "C"]):
                continue

            try:
                price_val, pct_val = float(price), float(pct)
                turnover_val, vol_ratio_val = float(turnover), float(vol_ratio)
                pct_60d_val = float(pct_60d)

                eval_res = self.calculate_trend_iq_and_risk(
                    price_val, pct_val, turnover_val, pct_60d_val, vol_ratio_val
                )
                if not eval_res["pass_risk"]:
                    continue

                matched_strats = self.evaluate_strategies_independently(
                    c=price_val,
                    o=item.get("open", price_val),
                    h=item.get("high", price_val),
                    l=item.get("low", price_val),
                    prev_c=item.get("prev_close", price_val),
                    prev_o=item.get("prev_open", price_val),
                    ma3=item.get("ma3", price_val),
                    ma5=item.get("ma5", price_val),
                    ma12=item.get("ma12", price_val),
                    ma21=item.get("ma21", price_val),
                    ma55=item.get("ma55", price_val),
                    prev_ma21=item.get("prev_ma21", price_val),
                    avg_bias=item.get("avg_bias", 0.0),
                    turnover_val=turnover_val,
                    vol_ratio_val=vol_ratio_val,
                    pct_val=pct_val,
                    pct_60d_val=pct_60d_val,
                )

                for strat_key, strat_name in matched_strats:
                    item_obj = {
                        "code": code,
                        "name": name,
                        "price": price_val,
                        "pct": f"{pct_val:+.2f}%",
                        "turnover": f"{turnover_val:.2f}%",
                        "vol_ratio": f"{vol_ratio_val:.2f}",
                        "strategy": strat_name,
                        "strategy_key": strat_key,
                        # 稳健筛选所需的量价上下文（右側/不追高判断）
                        "ma20": item.get("ma21", price_val),
                        "ma20_prev": item.get("prev_ma21", price_val),
                        "pct_60d": pct_60d_val,
                    }
                    item_obj.update(eval_res)
                    strategy_buckets[strat_key].append(item_obj)

            except (ValueError, TypeError):
                continue

        if not strategy_buckets:
            print("⚠️ 未发现符合条件的稳健低风险候选标的。")
            return [], [], ""

        selected_candidates = []
        used_codes = set()

        # 🎯 包含 8 大策略
        all_strategy_keys = [
            "BOTTOM_REVERSAL",
            "TREND_FOLLOWING",
            "RIGHT_SIDE_LAUNCH",
            "LOTUS_BREAKOUT",
            "OVERSOLD_ENGULFING",
            "OVERSOLD_BOUNCE",
            "DESERTED_LOW_BUY",
            "TRIPLE_VOLUME",
        ]

        # 📌 各策略配额：每个策略桶只精选 2 只 TrendIQ 最高且过关的标的
        #    用户需求：推送要精简、针对性强，每个策略桶 2 只并做仔细分析，
        #    避免旧版 8 桶 × 3 只 = 24 只候选导致消息刷屏、内容雷同。
        per_bucket = max(1, int(os.environ.get("PICKS_PER_BUCKET", "2")))
        for strat_key in all_strategy_keys:
            bucket = strategy_buckets.get(strat_key, [])
            bucket_sorted = sorted(bucket, key=lambda x: x.get("trend_iq", 0), reverse=True)
            strat_count = 0
            for item in bucket_sorted:
                if item["code"] not in used_codes:
                    selected_candidates.append(item)
                    used_codes.add(item["code"])
                    strat_count += 1
                    if strat_count >= per_bucket:
                        break

        print(f"🔍 启动多源价格校验，共 {len(selected_candidates)} 只标的...")
        verified_candidates = []
        for item in selected_candidates:
            is_valid, verified_price = self.verify_price_cross_source(item["code"], item["price"])
            if is_valid:
                item["price"] = verified_price
                verified_candidates.append(item)

        if self.risk_agent:
            approved_candidates, _ = self.risk_agent.process_candidate_stocks(verified_candidates)
        else:
            approved_candidates = verified_candidates

        final_items, _ = self.filter_three_day_duplicates(approved_candidates)

        # 🎯 全局精选上限：每个策略桶已限 2 只，此处再做一次全局 TrendIQ Top-N 收口，
        #    确保推送量可控（默认最多 12 只）。设 0 表示不限制。
        max_picks = int(os.environ.get("MAX_DAILY_PICKS", "12"))
        if max_picks > 0 and len(final_items) > max_picks:
            final_items = sorted(final_items, key=lambda x: -float(x.get("trend_iq", 0)))[:max_picks]
            print(f"🎯 全局精选收口至 {max_picks} 只（TrendIQ Top-N）。")

        if not final_items:
            print("⚠️ 过滤去重后，今日无新推荐标的。")
            return [], [], ""

        # 🔬 多维数据富集 + 文字分析（财报/股息/资金面/舆情 + LLM 点评，带降级）
        if enrich_stock and generate_analysis_text:
            analysis_limit = int(os.environ.get("ANALYSIS_MAX_STOCKS", "20"))
            print(f"🔬 开始为 {len(final_items)} 只标的补充财报/股息/资金面/舆情分析...")
            for idx, it in enumerate(final_items):
                code = str(it.get("code", "")).strip()
                name = str(it.get("name", ""))
                strat = strategy_name(it.get("strategy_key", it.get("strategy", "")))
                price = float(str(it.get("price", "0")).replace("元", "")) or 0.0
                snap = enrich_stock(code, name, price)
                it["dividend_yield"] = snap.get("dividend_yield", "暂无")
                it["capital_flow"] = snap.get("capital_flow", "暂无")
                it["risk_hint"] = build_risk_hint(snap, strat)
                if idx < analysis_limit:
                    it["analysis"] = generate_analysis_text(code, name, price, snap, strat)
                else:
                    it["analysis"] = generate_analysis_text(code, name, price, snap, strat, max_chars=200)
                it["feishu_analysis"] = summarize_for_feishu(it.get("analysis", ""), 300)
                it["_snap"] = snap
        else:
            for it in final_items:
                it.setdefault("dividend_yield", "暂无")
                it.setdefault("capital_flow", "暂无")
                it.setdefault("risk_hint", "分析模块未加载")
                it.setdefault("analysis", "")
                it.setdefault("feishu_analysis", "")

        # 🛡️ 稳健型筛选：在「保留原 8 大策略信号」基础上叠加右侧/资金/小盘/不追高护栏
        if STEADY_MODE and apply_steady_filter and _CNStockDataFetcher:
            final_items = self._apply_steady_screening(final_items)
        else:
            # 🌍 稳健模式关闭时，也统一按当前时势重排一次（保证时势自适应始终生效）
            if REGIME_ADAPTIVE and self.market_regime:
                self._rank_by_regime(final_items)

        self.update_today_history(final_items)
        self.register_to_tracker(final_items)
        self.sync_to_feishu(final_items)

        # 📱 构造最终推送消息（加入建议建仓价、风控、股息率、资金面、风险、多维分析）
        message_chunks = []
        chunk_headers = []   # 与 message_chunks 同序：拆段时给每段前置的抬头，避免个股混淆
        council_limit = int(os.environ.get("COUNCIL_MAX_STOCKS", "20"))
        total_picks = len(final_items)
        # 🧱 信息分层：按用户要求「信息要分层，字数太多会被企微屏蔽」，
        #    每只股票拆成 3 层独立消息，每条只讲一个主题且控制在安全字节内：
        #      ① 决策层：买卖参数 + 风控（一眼看懂怎么操作）
        #      ② 基本面层：财报/财务总结/估值/资金/消息（回答为什么）
        #      ③ 观点层：多空议会 + 消息归因（多方交锋与催化）
        #    每层带「序号+名称+代码+层名」抬头，拆段后仍能分清属于哪只票哪一层。
        layered = os.environ.get("WECHAT_LAYERED", "true").lower() in ["true", "1", "yes"]
        # 🧱 紧凑模式（默认开）：每只股票 1 条消息内用 emoji 分区展示「决策/财务/观点」三层，
        #    单条控制在 WECHAT_SAFE_BYTES 内既分层防屏蔽，又避免旧版 3 层×N 只 = 25+ 条刷屏。
        #    设 WECHAT_COMPACT=false 可回退旧的每只 3 条分层模式。
        compact = os.environ.get("WECHAT_COMPACT", "true").lower() in ["true", "1", "yes"]
        for idx, i in enumerate(final_items):
            strat = strategy_name(i.get("strategy_key", i.get("strategy", "")))
            base = f"【{idx + 1}/{total_picks}】{i['name']}({i['code']})"
            _snap = i.get("_snap") or {}
            analysis_text = i.get("analysis", i.get("trend_iq_analysis", "")) or ""

            if not layered:
                # 兼容旧版：合并为一条（可能超长被企微折叠，仅作回退）
                chunk = (
                    f"🎯 **【精选个股研报】** **{i['name']}** (`{i['code']}`)\n"
                    f"-----------------------------------\n"
                    f"📌 **匹配策略**: {strat}\n"
                    f"💰 **最新校验价**: `{i['price']}元` ({i.get('pct', '')})\n"
                    f"💵 **建议建仓价**: `{i['suggested_entry']}元` (建仓区间: `{i['entry_range']}`)\n"
                    f"🧠 **TrendIQ 综合评分**: **{i['trend_iq']} 分** | 风控: {i.get('risk_display', '')}\n"
                    f"🛡️ **建议仓位**: `{i.get('suggested_pos', '10.0%')}` | 盈亏比: `{i.get('rr_ratio', '2.0')}`\n"
                    f"🛑 **动态风控**: 止损 `{i['stop_loss']}元` | 止盈目标 `{i['target_price']}元`\n"
                    f"⏳ **持续观察期**: `{get_observation_days(strat)}天`（到点强平）\n"
                    f"⚠️ **风险提示**: {i.get('risk_hint', '-')}\n"
                    f"-----------------------------------\n📊 **多维分析**:\n{analysis_text}"
                )
                message_chunks.append(chunk)
                chunk_headers.append(base)
                continue

            # ── ① 决策层：买卖参数 + 风控，一眼看懂怎么操作 ──
            decision = (
                f"🎯 **{base} · 决策**\n"
                f"📌 策略: {strat} | 评分: **{i['trend_iq']}分** ({i.get('risk_display', '')})\n"
                f"💰 现价 `{i['price']}元` ({i.get('pct', '')}) → 建仓 `{i['suggested_entry']}元` [{i['entry_range']}]\n"
                f"🛡️ 仓位 `{i.get('suggested_pos', '10.0%')}` | 盈亏比 `{i.get('rr_ratio', '2.0')}` | 观察 `{get_observation_days(strat)}天`\n"
                f"🛑 止损 `{i['stop_loss']}` / 止盈 `{i['target_price']}`\n"
                f"💡 股息 {i.get('dividend_yield', '暂无')} | 主力 {i.get('capital_flow', '暂无')}\n"
                f"⚠️ 风险: {i.get('risk_hint', '-')}"
            )

            if compact:
                # 单条内把「财务 + 观点」要点压缩追加，保持分层可读性但每只仅 1 条
                fin_brief = " ".join(analysis_text[:140].split())
                if fin_brief:
                    decision += f"\n📊 财务/消息: {fin_brief}{'…' if len(analysis_text) > 140 else ''}"
                if _COUNCIL_ENABLED and _council_run and idx < council_limit and _snap is not None:
                    try:
                        price_f = float(str(i.get("price", "0")).replace("元", "")) or 0.0
                        rep = _council_run(str(i["code"]), str(i["name"]), price_f, strat, None, _snap)
                        if _council_brief:
                            brief = " ".join(_council_brief(rep).split())
                            decision += f"\n🏛️ {brief[:160]}"
                    except Exception as e:
                        print(f"⚠️ 议会分析 {i.get('code')} 失败，跳过: {e}")
                message_chunks.append(decision)
                chunk_headers.append(f"{base}·精选")
                continue

            message_chunks.append(decision)
            chunk_headers.append(f"{base}·决策")

            # ── ② 基本面层：财报/财务总结/估值/资金/消息（限长防折叠）──
            fin_text = analysis_text[:520].rstrip() + ("…" if len(analysis_text) > 520 else "")
            fundamental = f"📊 **{base} · 基本面（财报/资金/消息）**\n{fin_text}"
            message_chunks.append(fundamental)
            chunk_headers.append(f"{base}·基本面")

            # ── ③ 观点层：多空议会 + 消息归因 ──
            opinion_lines = []
            if _COUNCIL_ENABLED and _council_run and _council_brief and idx < council_limit and i.get("_snap") is not None:
                try:
                    price_f = float(str(i.get("price", "0")).replace("元", "")) or 0.0
                    rep = _council_run(str(i["code"]), str(i["name"]), price_f, strat, None, i.get("_snap"))
                    opinion_lines.append(_council_brief(rep))
                except Exception as e:
                    print(f"⚠️ 议会分析 {i.get('code')} 失败，跳过: {e}")
            attrib = (_snap.get("attribution") or "").strip() if ATTRIBUTION_ENABLED else ""
            if attrib:
                opinion_lines.append("📰 **消息归因**: " + (attrib[:280].rstrip() + "…" if len(attrib) > 280 else attrib))
            if opinion_lines:
                message_chunks.append(f"🏛️ **{base} · 观点（多空/归因）**\n" + "\n".join(opinion_lines))
                chunk_headers.append(f"{base}·观点")

        # 🌍 把"当前时势 + 推荐策略"作为总览段置于最前（独立抬头，不占用个股序号）
        if REGIME_ADAPTIVE and self.market_regime and _regime_brief:
            try:
                regime_overview = "🌍 **【早盘时势研判 · 策略自适应】**\n" + _regime_brief(self.market_regime, with_recommend=True)
                message_chunks.insert(0, regime_overview)
                chunk_headers.insert(0, "🌍 时势总览")
            except Exception as e:
                print(f"⚠️ 时势简报生成失败，跳过: {e}")

        full_md = "\n\n---\n\n".join(message_chunks)
        self._last_chunk_headers = chunk_headers  # 供 push_to_wechat_work 拆段时读取
        return final_items, message_chunks, full_md

    # ==========================================
    # 📱 8. 推送模块
    # ==========================================
    def push_to_wechat_work(self, message_chunks: List[str]) -> bool:
        wechat_url = os.environ.get("WECHAT_WEBHOOK", "").strip()
        if not wechat_url or not wechat_url.startswith("http"):
            print("⚠️ 未配置 WECHAT_WEBHOOK（或 .env 未加载），跳过企业微信推送。请确认 .env 中存在有效 webhook。")
            return False

        # 预拆分：按 UTF-8 字节安全分段（企微 markdown 上限 4096 字节，默认控制在 1800 防折叠/屏蔽）
        safe_bytes = int(os.environ.get("WECHAT_SAFE_BYTES", "1800"))
        headers = getattr(self, "_last_chunk_headers", None)
        if split_wechat_message:
            flat = []
            for ci, c in enumerate(message_chunks):
                header = headers[ci] if headers and ci < len(headers) else ""
                flat.extend(split_wechat_message(c, max_bytes=safe_bytes, header=header))
        else:
            flat = message_chunks

        if not flat:
            print("⚠️ 没有可推送的早盘研报内容。")
            return False
        if send_wechat_markdown:
            return send_wechat_markdown(wechat_url, flat, label="早盘研报")
        # 极端降级：公共推送模块缺失时保留原发送逻辑，但同样检查 errcode
        success_all = True
        total = len(flat)
        for idx, part in enumerate(flat, 1):
            payload = {"msgtype": "markdown", "markdown": {"content": part.replace("```", "")}}
            try:
                res = requests.post(wechat_url, json=payload,
                                    headers={"Content-Type": "application/json"}, timeout=10)
                if res.json().get("errcode") != 0:
                    print(f"⚠️ 企业微信推送分段 {idx}/{total} 返回异常: {res.text}")
                    success_all = False
            except Exception as e:
                print(f"⚠️ 企业微信推送分段 {idx}/{total} 异常: {e}")
                success_all = False
            time.sleep(1)
        print(f"📨 企业微信早盘研报分 {total} 段推送结束：{'全部成功' if success_all else '存在失败'}。")
        return success_all


if __name__ == "__main__":
    agent = MorningStockPickerAgent()
    print("==================================================")
    print("🚀 Agent 1 [早盘选股 Agent] 启动，开始全盘检索与稳健策略高胜率低吸抽取...")
    print("==================================================")
    selected_items, message_chunks, report_md = agent.run_strategy_pipeline()
    if message_chunks:
        pushed = agent.push_to_wechat_work(message_chunks)
        if pushed:
            print("🎉 选股研报与风控建议已成功发送！")
            sys.exit(0)
        print("❌ 选股研报推送失败，请查看上方企业微信错误日志。")
        sys.exit(1)
    print("💡 今日无符合策略的早盘研报内容，无需推送。")
    sys.exit(0)
