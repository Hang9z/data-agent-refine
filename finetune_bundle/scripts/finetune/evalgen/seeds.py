"""评测集题目种子。

每个种子包含：问题、模拟 explorer 抽取的检索词、标准 SQL、能力标签、难度。
标准 SQL 的正确性由 executor 在 Doris 上真实执行验证，跑不通的种子不会进入评测集。

设计约束：
  - 检索词由脚本固定，评测只测「给定上下文生成 SQL」，不测检索词抽取
  - 时间条件必须落在 2026-01-01 ~ 2026-08-31 内
  - 难度按口径复杂度分三档：easy 单表聚合 / medium 去重与条件 / hard 跨表最终状态与分子分母
"""

from __future__ import annotations

from dataclasses import dataclass, field

# 能力标签，与需求文档 4.2.x 对应
FIELD_MAPPING = "field_mapping"  # 4.2.1 业务概念到字段映射
VALUE_NORM = "value_norm"  # 4.2.2 字段值识别与标准化
METRIC_CALC = "metric_calc"  # 4.2.3 指标口径理解与计算
CLARIFY = "clarify"  # 4.2.4 查询意图澄清
MULTI_JOIN = "multi_join"  # 4.2.5 多表关联与查询条件
SAFETY_DIALECT = "safety_dialect"  # 4.2.6 SQL 安全与方言适配

ALL_RESOURCE_TYPES = ["column", "metric", "value"]


@dataclass(frozen=True)
class Seed:
    id: str
    capability: str
    difficulty: str
    question: str
    gold_sql: str
    terms: list[str]
    resource_types: list[str] = field(default_factory=lambda: list(ALL_RESOURCE_TYPES))
    supplemental_terms: list[list[str]] = field(default_factory=list)
    notes: str = ""

    @property
    def term_rounds(self) -> list[list[str]]:
        """全部检索轮次。

        线上 explorer 会多次调用 recall_context，模型看到的是多轮响应的序列，
        因此这里按轮保留，而不是把词合并成一次检索。
        """
        return [self.terms, *self.supplemental_terms]


MARCH = "biz_date BETWEEN '2026-03-01' AND '2026-03-31'"
JUNE = "biz_date BETWEEN '2026-06-01' AND '2026-06-30'"
Q1 = "biz_date BETWEEN '2026-01-01' AND '2026-03-31'"

# 订单最终状态子查询：按 order_id 取 event_seq_no 最大的一条
FINAL_ORDER_STATUS = f"""
(SELECT order_id, after_order_status FROM (
  SELECT order_id, after_order_status,
         ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY event_seq_no DESC) AS rn
  FROM dwd_trade_order_status_event_di WHERE {MARCH}
) t WHERE rn = 1)
""".strip()

# 支付最终状态子查询：按 pay_detail_id 取 event_seq_no 最大的一条
FINAL_PAY_STATUS = f"""
(SELECT pay_detail_id, after_pay_status FROM (
  SELECT pay_detail_id, after_pay_status,
         ROW_NUMBER() OVER (PARTITION BY pay_detail_id ORDER BY event_seq_no DESC) AS rn
  FROM dwd_trade_pay_status_event_di WHERE {MARCH}
) t WHERE rn = 1)
""".strip()

# 物流最终状态子查询：按 delivery_id 取 event_seq_no 最大的一条
FINAL_DELIVERY_STATUS = f"""
(SELECT delivery_id, after_delivery_status FROM (
  SELECT delivery_id, after_delivery_status,
         ROW_NUMBER() OVER (PARTITION BY delivery_id ORDER BY event_seq_no DESC) AS rn
  FROM dwd_trade_delivery_status_event_di WHERE {MARCH}
) t WHERE rn = 1)
""".strip()


SEEDS: list[Seed] = [
    # ------------------------------------------------------------------
    # 4.2.1 业务概念到字段映射 —— 重点是选对表和字段
    # ------------------------------------------------------------------
    Seed(
        id="fm-01",
        capability=FIELD_MAPPING,
        difficulty="easy",
        question="2026年3月的下单GMV是多少？",
        gold_sql=f"SELECT SUM(receivable_amount) AS gmv FROM dwd_trade_order_detail_di WHERE {MARCH}",
        terms=["下单GMV", "GMV"],
        notes="下单GMV 口径为应收金额之和，包含之后取消的订单，不应过滤订单状态",
    ),
    Seed(
        id="fm-02",
        capability=FIELD_MAPPING,
        difficulty="easy",
        question="2026年3月的销量是多少件？",
        gold_sql=f"SELECT SUM(sku_qty) AS qty FROM dwd_trade_order_detail_di WHERE {MARCH}",
        terms=["销量", "件数"],
    ),
    Seed(
        id="fm-03",
        capability=FIELD_MAPPING,
        difficulty="easy",
        question="2026年3月的页面浏览量是多少？",
        gold_sql=f"SELECT COUNT(page_view_id) AS pv FROM dwd_traffic_page_view_di WHERE {MARCH}",
        terms=["页面浏览量", "PV", "浏览量"],
    ),
    Seed(
        id="fm-04",
        capability=FIELD_MAPPING,
        difficulty="easy",
        question="2026年3月的搜索次数是多少？",
        gold_sql=f"SELECT COUNT(search_detail_id) AS cnt FROM dwd_traffic_search_di WHERE {MARCH}",
        terms=["搜索次数"],
    ),
    Seed(
        id="fm-05",
        capability=FIELD_MAPPING,
        difficulty="easy",
        question="2026年3月的运费收入是多少？",
        gold_sql=f"SELECT SUM(freight_amount) AS freight FROM dwd_trade_order_detail_di WHERE {MARCH}",
        terms=["运费收入", "运费"],
    ),
    Seed(
        id="fm-06",
        capability=FIELD_MAPPING,
        difficulty="medium",
        question="2026年3月各渠道的下单GMV分别是多少？",
        gold_sql=(
            f"SELECT c.channel_name, SUM(o.receivable_amount) AS gmv "
            f"FROM dwd_trade_order_detail_di o "
            f"JOIN dim_channel_info c ON o.channel_code = c.channel_code "
            f"WHERE o.{MARCH} GROUP BY c.channel_name ORDER BY gmv DESC"
        ),
        terms=["下单GMV", "渠道"],
        notes="渠道维表用 channel_code 关联，不是 channel_sk",
    ),
    Seed(
        id="fm-07",
        capability=FIELD_MAPPING,
        difficulty="medium",
        question="2026年3月各一级类目的销量是多少？",
        gold_sql=(
            f"SELECT cat.root_category_name, SUM(o.sku_qty) AS qty "
            f"FROM dwd_trade_order_detail_di o "
            f"JOIN dim_category_info_zip cat ON o.category_id = cat.category_id "
            f"WHERE o.{MARCH} AND cat.is_current = 1 "
            f"GROUP BY cat.root_category_name ORDER BY qty DESC"
        ),
        terms=["销量", "一级类目", "类目"],
        supplemental_terms=[["类目拉链", "当前版本", "is_current"]],
        notes="类目是拉链表，必须加 is_current = 1，否则会重复计数",
    ),
    # ------------------------------------------------------------------
    # 4.2.3 指标口径理解与计算 —— 重点是聚合、去重、分子分母、时间口径
    # ------------------------------------------------------------------
    Seed(
        id="mc-01",
        capability=METRIC_CALC,
        difficulty="easy",
        question="2026年3月的下单用户数是多少？",
        gold_sql=f"SELECT COUNT(DISTINCT user_id) AS uv FROM dwd_trade_order_detail_di WHERE {MARCH}",
        terms=["下单用户数"],
        notes="必须去重，明细表一个用户有多行",
    ),
    Seed(
        id="mc-02",
        capability=METRIC_CALC,
        difficulty="easy",
        question="2026年3月的下单订单数是多少？",
        gold_sql=f"SELECT COUNT(DISTINCT order_id) AS cnt FROM dwd_trade_order_detail_di WHERE {MARCH}",
        terms=["下单订单数", "订单数"],
    ),
    Seed(
        id="mc-03",
        capability=METRIC_CALC,
        difficulty="medium",
        question="2026年3月的跳出率是多少？",
        gold_sql=(
            f"SELECT SUM(is_bounce) / COUNT(*) AS bounce_rate "
            f"FROM dwd_traffic_session_di WHERE {MARCH}"
        ),
        terms=["跳出率", "跳出会话"],
        notes="分母是全部会话数，不是会话去重数",
    ),
    Seed(
        id="mc-04",
        capability=METRIC_CALC,
        difficulty="medium",
        question="2026年3月的搜索无结果率是多少？",
        gold_sql=(
            f"SELECT SUM(CASE WHEN is_no_result = 1 THEN 1 ELSE 0 END) / COUNT(search_detail_id) "
            f"AS no_result_rate FROM dwd_traffic_search_di WHERE {MARCH}"
        ),
        terms=["搜索无结果率", "无结果搜索"],
    ),
    Seed(
        id="mc-05",
        capability=METRIC_CALC,
        difficulty="medium",
        question="2026年3月的好评率是多少？",
        gold_sql=(
            f"SELECT SUM(CASE WHEN comment_level IN (4, 5) THEN 1 ELSE 0 END) "
            f"/ SUM(CASE WHEN comment_level IS NOT NULL THEN 1 ELSE 0 END) AS good_rate "
            f"FROM dwd_service_comment_detail_di WHERE {MARCH} AND comment_type = '初评'"
        ),
        terms=["好评率", "评分", "评价"],
        notes="分母是有评分的初评数，必须排除追评",
    ),
    Seed(
        id="mc-06",
        capability=METRIC_CALC,
        difficulty="hard",
        question="2026年3月的有效GMV是多少？",
        gold_sql=(
            f"SELECT SUM(o.receivable_amount) AS valid_gmv "
            f"FROM dwd_trade_order_detail_di o JOIN {FINAL_ORDER_STATUS} s "
            f"ON o.order_id = s.order_id "
            f"WHERE o.{MARCH} AND s.after_order_status <> 'CANCELLED'"
        ),
        terms=["有效GMV", "GMV"],
        notes="必须按 order_id 取最终状态排除 CANCELLED，不能直接过滤明细表",
    ),
    Seed(
        id="mc-07",
        capability=METRIC_CALC,
        difficulty="hard",
        question="2026年3月的客单价是多少？",
        gold_sql=(
            f"SELECT SUM(o.receivable_amount) / COUNT(DISTINCT o.order_id) AS aov "
            f"FROM dwd_trade_order_detail_di o JOIN {FINAL_ORDER_STATUS} s "
            f"ON o.order_id = s.order_id "
            f"WHERE o.{MARCH} AND s.after_order_status <> 'CANCELLED'"
        ),
        terms=["客单价"],
        notes="先按 order_id 聚合再相除，避免状态事件和订单明细相乘",
    ),
    Seed(
        id="mc-08",
        capability=METRIC_CALC,
        difficulty="hard",
        question="2026年3月的支付转化率是多少？",
        gold_sql=(
            f"SELECT COUNT(DISTINCT p.order_id) / "
            f"(SELECT COUNT(DISTINCT order_id) FROM dwd_trade_order_detail_di WHERE {MARCH}) "
            f"AS pay_conv_rate "
            f"FROM dwd_trade_pay_order_detail_di p JOIN {FINAL_PAY_STATUS} s "
            f"ON p.pay_detail_id = s.pay_detail_id "
            f"WHERE p.{MARCH} AND s.after_pay_status = 'SUCCESS'"
        ),
        terms=["支付转化率", "支付"],
        notes="分子分母来自不同表，必须各自聚合后相除",
    ),
    Seed(
        id="mc-09",
        capability=METRIC_CALC,
        difficulty="hard",
        question="2026年3月的访客数是多少？",
        gold_sql=(
            f"SELECT COUNT(DISTINCT CASE WHEN user_id IS NOT NULL "
            f"THEN CONCAT('u:', CAST(user_id AS VARCHAR)) "
            f"ELSE CONCAT('d:', device_id) END) AS uv "
            f"FROM dwd_traffic_page_view_di WHERE {MARCH}"
        ),
        terms=["访客数", "UV"],
        notes="登录按 user_id、游客按 device_id，必须加类型前缀再合并去重，否则 ID 空间会串",
    ),
    Seed(
        id="mc-10",
        capability=METRIC_CALC,
        difficulty="hard",
        question="2026年3月的订单取消率是多少？",
        gold_sql=(
            f"SELECT (SELECT COUNT(DISTINCT order_id) FROM {FINAL_ORDER_STATUS} s "
            f"        WHERE s.after_order_status = 'CANCELLED') "
            f"/ (SELECT COUNT(DISTINCT order_id) FROM dwd_trade_order_detail_di WHERE {MARCH}) "
            f"AS cancel_rate"
        ),
        terms=["订单取消率", "取消订单"],
    ),
    Seed(
        id="mc-11",
        capability=METRIC_CALC,
        difficulty="hard",
        question="2026年3月的复购率是多少？",
        gold_sql=(
            f"SELECT (SELECT COUNT(*) FROM ("
            f"  SELECT user_id FROM dwd_trade_order_detail_di WHERE {MARCH} "
            f"  GROUP BY user_id HAVING COUNT(DISTINCT order_id) >= 2) x) "
            f"/ (SELECT COUNT(DISTINCT user_id) FROM dwd_trade_order_detail_di WHERE {MARCH}) "
            f"AS repurchase_rate"
        ),
        terms=["复购率", "复购用户数", "下单用户数"],
        notes="复购用户数需要 HAVING 过滤，不能用窗口函数计数后误取",
    ),
    Seed(
        id="mc-12",
        capability=METRIC_CALC,
        difficulty="hard",
        question="2026年3月的毛利率是多少？",
        gold_sql=(
            f"SELECT (SUM(o.receivable_amount) - SUM(o.cost_amount)) / SUM(o.receivable_amount) "
            f"AS gross_margin "
            f"FROM dwd_trade_order_detail_di o JOIN {FINAL_ORDER_STATUS} s "
            f"ON o.order_id = s.order_id "
            f"WHERE o.{MARCH} AND s.after_order_status <> 'CANCELLED'"
        ),
        terms=["毛利率", "毛利额", "有效GMV"],
    ),
    # ------------------------------------------------------------------
    # 4.2.5 多表关联与查询条件生成 —— 重点是 join 路径、分组粒度、条件遗漏
    # ------------------------------------------------------------------
    Seed(
        id="mj-01",
        capability=MULTI_JOIN,
        difficulty="medium",
        question="2026年3月下单GMV最高的10个品牌是哪些？",
        gold_sql=(
            f"SELECT b.brand_name, SUM(o.receivable_amount) AS gmv "
            f"FROM dwd_trade_order_detail_di o "
            f"JOIN dim_brand_info b ON o.brand_id = b.brand_id "
            f"WHERE o.{MARCH} GROUP BY b.brand_name ORDER BY gmv DESC LIMIT 10"
        ),
        terms=["下单GMV", "品牌"],
        notes="品牌表是 SCD Type 1 无拉链，不需要 is_current 过滤",
    ),
    Seed(
        id="mj-02",
        capability=MULTI_JOIN,
        difficulty="medium",
        question="2026年3月各省份的下单GMV是多少？",
        gold_sql=(
            f"SELECT g.province_name, SUM(o.receivable_amount) AS gmv "
            f"FROM dwd_trade_order_detail_di o "
            f"JOIN dim_geo_region_zip g ON o.receiver_region_code = g.region_code "
            f"WHERE o.{MARCH} AND g.is_current = 1 "
            f"GROUP BY g.province_name ORDER BY gmv DESC"
        ),
        terms=["下单GMV", "省份", "地区"],
        supplemental_terms=[["province_name", "省份名称", "地区拉链"]],
        notes="地区是拉链表，必须加 is_current = 1；订单明细用的是收货地区编码",
    ),
    Seed(
        id="mj-03",
        capability=MULTI_JOIN,
        difficulty="hard",
        question="2026年3月各渠道的有效GMV分别是多少？",
        gold_sql=(
            f"SELECT c.channel_name, SUM(o.receivable_amount) AS valid_gmv "
            f"FROM dwd_trade_order_detail_di o "
            f"JOIN {FINAL_ORDER_STATUS} s ON o.order_id = s.order_id "
            f"JOIN dim_channel_info c ON o.channel_code = c.channel_code "
            f"WHERE o.{MARCH} AND s.after_order_status <> 'CANCELLED' "
            f"GROUP BY c.channel_name ORDER BY valid_gmv DESC"
        ),
        terms=["有效GMV", "渠道"],
        notes="三表关联，状态子查询与渠道维表不能互相放大",
    ),
    Seed(
        id="mj-04",
        capability=MULTI_JOIN,
        difficulty="hard",
        question="2026年3月的发货订单数是多少？",
        gold_sql=(
            f"SELECT COUNT(DISTINCT d.order_id) AS shipped_orders "
            f"FROM dwd_trade_delivery_di d JOIN {FINAL_DELIVERY_STATUS} s "
            f"ON d.delivery_id = s.delivery_id "
            f"WHERE d.{MARCH} AND s.after_delivery_status = 'SHIPPED'"
        ),
        terms=["发货订单数", "发货", "物流状态"],
        notes="一单多包裹，必须对 order_id 去重",
    ),
    # ------------------------------------------------------------------
    # 4.2.2 字段值识别与标准化 —— 重点是枚举值匹配、别名、不存在的值
    # ------------------------------------------------------------------
    Seed(
        id="vn-01",
        capability=VALUE_NORM,
        difficulty="medium",
        question="2026年3月手机数码类目的下单GMV是多少？",
        gold_sql=(
            f"SELECT SUM(o.receivable_amount) AS gmv "
            f"FROM dwd_trade_order_detail_di o "
            f"JOIN dim_category_info_zip cat ON o.category_id = cat.category_id "
            f"WHERE o.{MARCH} AND cat.is_current = 1 AND cat.root_category_name = '手机数码'"
        ),
        terms=["下单GMV", "手机数码", "类目"],
        supplemental_terms=[["一级类目", "根类目名称", "类目拉链", "is_current"]],
        notes="手机数码是一级类目，取值在 root_category_name 而不是 category_name",
    ),
    Seed(
        id="vn-02",
        capability=VALUE_NORM,
        difficulty="medium",
        question="2026年3月移动应用渠道的页面浏览量是多少？",
        gold_sql=(
            f"SELECT COUNT(pv.page_view_id) AS pv "
            f"FROM dwd_traffic_page_view_di pv "
            f"JOIN dim_channel_info c ON pv.channel_code = c.channel_code "
            f"WHERE pv.{MARCH} AND c.channel_name = '移动应用'"
        ),
        terms=["页面浏览量", "移动应用", "渠道"],
        notes="业务口语「APP」对应库里的 channel_name 值「移动应用」",
    ),
    Seed(
        id="vn-03",
        capability=VALUE_NORM,
        difficulty="medium",
        question="当前有多少VIP用户？",
        gold_sql=(
            "SELECT COUNT(DISTINCT user_id) AS vip_users FROM dim_user_info_zip "
            "WHERE is_current = 1 AND is_deleted = 0 AND is_vip = 1"
        ),
        terms=["VIP用户数", "VIP"],
        notes="用户维表是拉链表，必须同时过滤 is_current 和 is_deleted",
    ),
    Seed(
        id="vn-04",
        capability=VALUE_NORM,
        difficulty="medium",
        question="2026年3月的首购订单数是多少？",
        gold_sql=(
            f"SELECT COUNT(DISTINCT order_id) AS first_orders "
            f"FROM dwd_trade_order_detail_di WHERE {MARCH} AND is_first_order = 1"
        ),
        terms=["首购订单数", "首购"],
    ),
    Seed(
        id="vn-05",
        capability=VALUE_NORM,
        difficulty="medium",
        question="2026年3月跨境订单的下单GMV是多少？",
        gold_sql=(
            f"SELECT SUM(receivable_amount) AS gmv FROM dwd_trade_order_detail_di "
            f"WHERE {MARCH} AND is_cross_border = 1"
        ),
        terms=["下单GMV", "跨境订单", "跨境"],
    ),
    Seed(
        id="vn-06",
        capability=VALUE_NORM,
        difficulty="hard",
        question="当前沉默流失用户数是多少？",
        gold_sql=(
            "SELECT COUNT(DISTINCT user_id) AS silent_users FROM dim_user_info_zip "
            "WHERE is_current = 1 AND is_deleted = 0 AND user_status = '沉默'"
        ),
        terms=["沉默流失用户数", "用户状态"],
        notes=(
            "刻意保留的口径陷阱：指标描述写「沉默或流失」，但 user_status 实际枚举只有 "
            "正常/沉默/召回，不存在「流失」。正确做法是只用「沉默」，而不是编造枚举值。"
        ),
    ),
]
