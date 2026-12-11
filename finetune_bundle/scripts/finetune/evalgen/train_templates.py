"""训练数据指标模板。

每个指标提供两套 SQL：无维度聚合与按维度拆分，占位符由构建器填充：
  {TIME}      主表时间条件，带主表别名 o
  {TIME_RAW}  不带别名的时间条件，用于子查询
  {DIM_SELECT} {DIM_JOIN} {DIM_WHERE} {DIM_GROUP}  维度相关片段

focus 标注该模板针对基线暴露的哪类失败模式，训练数据按此配比。
"""

from __future__ import annotations

from dataclasses import dataclass, field

# 失败模式标签
FINAL_STATUS = "final_status"  # 状态事件表取最终状态
DIM_OWNER = "dim_owner"  # 维表与事实表字段归属
SCD_CURRENT = "scd_current"  # 拉链表过滤当前版本
DUAL_SUBJECT = "dual_subject"  # 登录与游客双主体去重
BASIC = "basic"  # 基础聚合，用于保证覆盖面

# 维度定义：select / join / where / group
# join 里的 {A} 是主表别名，统一为 o
DIMENSIONS: dict[str, dict[str, str]] = {
    "渠道": {
        "select": "c.channel_name",
        "join": "JOIN dim_channel_info c ON o.channel_code = c.channel_code",
        "where": "",
        "group": "c.channel_name",
        "question": "各渠道",
        "terms": ["渠道"],
    },
    "一级类目": {
        "select": "cat.root_category_name",
        "join": "JOIN dim_category_info_zip cat ON o.category_id = cat.category_id",
        "where": "cat.is_current = 1",
        "group": "cat.root_category_name",
        "question": "各一级类目",
        "terms": ["一级类目", "类目"],
    },
    "品牌": {
        "select": "b.brand_name",
        "join": "JOIN dim_brand_info b ON o.brand_id = b.brand_id",
        "where": "",
        "group": "b.brand_name",
        "question": "各品牌",
        "terms": ["品牌"],
    },
    "省份": {
        "select": "g.province_name",
        "join": "JOIN dim_geo_region_zip g ON o.receiver_region_code = g.region_code",
        "where": "g.is_current = 1",
        "group": "g.province_name",
        "question": "各省份",
        "terms": ["省份", "地区"],
    },
    "店铺": {
        "select": "sh.shop_name",
        "join": "JOIN dim_shop_info_zip sh ON o.shop_id = sh.shop_id",
        "where": "sh.is_current = 1",
        "group": "sh.shop_name",
        "question": "各店铺",
        "terms": ["店铺"],
    },
}


@dataclass(frozen=True)
class Metric:
    name: str
    focus: str
    terms: list[str]
    plain_sql: str
    dim_sql: str | None = None
    dims: list[str] = field(default_factory=list)
    notes: str = ""


def _final_status(table: str, key: str, status: str, seq: str) -> str:
    """构造「按业务键取 event_seq_no 最大的一条」的子查询。"""
    return f"""(SELECT {key}, {status} FROM (
  SELECT {key}, {status},
         ROW_NUMBER() OVER (PARTITION BY {key} ORDER BY {seq} DESC) AS rn
  FROM {table} WHERE {{TIME_RAW}}
) t WHERE rn = 1)"""


ORDER_FINAL = _final_status(
    "dwd_trade_order_status_event_di", "order_id", "after_order_status", "event_seq_no"
)
PAY_FINAL = _final_status(
    "dwd_trade_pay_status_event_di", "pay_detail_id", "after_pay_status", "event_seq_no"
)
DELIVERY_FINAL = _final_status(
    "dwd_trade_delivery_status_event_di",
    "delivery_id",
    "after_delivery_status",
    "event_seq_no",
)
REFUND_AUDIT_FINAL = _final_status(
    "dwd_trade_refund_status_event_di",
    "refund_detail_id",
    "after_refund_status",
    "event_seq_no",
)
REFUND_PAY_FINAL = _final_status(
    "dwd_trade_refund_pay_status_event_di",
    "refund_pay_detail_id",
    "after_refund_pay_status",
    "event_seq_no",
)

ORDER_DIMS = ["渠道", "一级类目", "品牌", "省份", "店铺"]
PV_DIMS = ["渠道", "一级类目", "店铺"]
SESSION_DIMS = ["渠道"]


METRICS: list[Metric] = [
    # ------------------------------------------------------------------
    # 状态事件表取最终状态 —— 基线最大失败模式
    # ------------------------------------------------------------------
    Metric(
        name="有效GMV",
        focus=FINAL_STATUS,
        terms=["有效GMV", "GMV"],
        plain_sql=(
            f"SELECT SUM(o.receivable_amount) AS valid_gmv "
            f"FROM dwd_trade_order_detail_di o JOIN {ORDER_FINAL} s ON o.order_id = s.order_id "
            f"WHERE {{TIME}} AND s.after_order_status <> 'CANCELLED'"
        ),
        dim_sql=(
            f"SELECT {{DIM_SELECT}}, SUM(o.receivable_amount) AS valid_gmv "
            f"FROM dwd_trade_order_detail_di o JOIN {ORDER_FINAL} s ON o.order_id = s.order_id "
            f"{{DIM_JOIN}} WHERE {{TIME}} AND s.after_order_status <> 'CANCELLED' "
            f"{{DIM_WHERE}} GROUP BY {{DIM_GROUP}}"
        ),
        dims=ORDER_DIMS,
    ),
    Metric(
        name="客单价",
        focus=FINAL_STATUS,
        terms=["客单价"],
        plain_sql=(
            f"SELECT SUM(o.receivable_amount) / COUNT(DISTINCT o.order_id) AS aov "
            f"FROM dwd_trade_order_detail_di o JOIN {ORDER_FINAL} s ON o.order_id = s.order_id "
            f"WHERE {{TIME}} AND s.after_order_status <> 'CANCELLED'"
        ),
        dim_sql=(
            f"SELECT {{DIM_SELECT}}, SUM(o.receivable_amount) / COUNT(DISTINCT o.order_id) AS aov "
            f"FROM dwd_trade_order_detail_di o JOIN {ORDER_FINAL} s ON o.order_id = s.order_id "
            f"{{DIM_JOIN}} WHERE {{TIME}} AND s.after_order_status <> 'CANCELLED' "
            f"{{DIM_WHERE}} GROUP BY {{DIM_GROUP}}"
        ),
        dims=ORDER_DIMS,
    ),
    Metric(
        name="件单价",
        focus=FINAL_STATUS,
        terms=["件单价"],
        plain_sql=(
            f"SELECT SUM(o.receivable_amount) / SUM(o.sku_qty) AS unit_price "
            f"FROM dwd_trade_order_detail_di o JOIN {ORDER_FINAL} s ON o.order_id = s.order_id "
            f"WHERE {{TIME}} AND s.after_order_status <> 'CANCELLED'"
        ),
        dim_sql=(
            f"SELECT {{DIM_SELECT}}, SUM(o.receivable_amount) / SUM(o.sku_qty) AS unit_price "
            f"FROM dwd_trade_order_detail_di o JOIN {ORDER_FINAL} s ON o.order_id = s.order_id "
            f"{{DIM_JOIN}} WHERE {{TIME}} AND s.after_order_status <> 'CANCELLED' "
            f"{{DIM_WHERE}} GROUP BY {{DIM_GROUP}}"
        ),
        dims=ORDER_DIMS,
    ),
    Metric(
        name="毛利额",
        focus=FINAL_STATUS,
        terms=["毛利额"],
        plain_sql=(
            f"SELECT SUM(o.receivable_amount) - SUM(o.cost_amount) AS gross_profit "
            f"FROM dwd_trade_order_detail_di o JOIN {ORDER_FINAL} s ON o.order_id = s.order_id "
            f"WHERE {{TIME}} AND s.after_order_status <> 'CANCELLED'"
        ),
        dim_sql=(
            f"SELECT {{DIM_SELECT}}, SUM(o.receivable_amount) - SUM(o.cost_amount) AS gross_profit "
            f"FROM dwd_trade_order_detail_di o JOIN {ORDER_FINAL} s ON o.order_id = s.order_id "
            f"{{DIM_JOIN}} WHERE {{TIME}} AND s.after_order_status <> 'CANCELLED' "
            f"{{DIM_WHERE}} GROUP BY {{DIM_GROUP}}"
        ),
        dims=ORDER_DIMS,
    ),
    Metric(
        name="毛利率",
        focus=FINAL_STATUS,
        terms=["毛利率", "毛利额", "有效GMV"],
        plain_sql=(
            f"SELECT (SUM(o.receivable_amount) - SUM(o.cost_amount)) / SUM(o.receivable_amount) "
            f"AS gross_margin FROM dwd_trade_order_detail_di o "
            f"JOIN {ORDER_FINAL} s ON o.order_id = s.order_id "
            f"WHERE {{TIME}} AND s.after_order_status <> 'CANCELLED'"
        ),
    ),
    Metric(
        name="订单取消数",
        focus=FINAL_STATUS,
        terms=["订单取消数", "取消订单"],
        plain_sql=(
            f"SELECT COUNT(DISTINCT order_id) AS cancelled_orders FROM {ORDER_FINAL} s "
            f"WHERE s.after_order_status = 'CANCELLED'"
        ),
    ),
    Metric(
        name="订单取消率",
        focus=FINAL_STATUS,
        terms=["订单取消率", "取消订单"],
        plain_sql=(
            f"SELECT (SELECT COUNT(DISTINCT order_id) FROM {ORDER_FINAL} s "
            f"WHERE s.after_order_status = 'CANCELLED') "
            f"/ (SELECT COUNT(DISTINCT order_id) FROM dwd_trade_order_detail_di o WHERE {{TIME}}) "
            f"AS cancel_rate"
        ),
    ),
    Metric(
        name="实付金额",
        focus=FINAL_STATUS,
        terms=["实付金额"],
        plain_sql=(
            f"SELECT SUM(o.allocated_pay_amount) AS paid_amount "
            f"FROM dwd_trade_pay_order_detail_di o JOIN {PAY_FINAL} s "
            f"ON o.pay_detail_id = s.pay_detail_id "
            f"WHERE {{TIME}} AND s.after_pay_status = 'SUCCESS'"
        ),
    ),
    Metric(
        name="支付订单数",
        focus=FINAL_STATUS,
        terms=["支付订单数"],
        plain_sql=(
            f"SELECT COUNT(DISTINCT o.order_id) AS paid_orders "
            f"FROM dwd_trade_pay_order_detail_di o JOIN {PAY_FINAL} s "
            f"ON o.pay_detail_id = s.pay_detail_id "
            f"WHERE {{TIME}} AND s.after_pay_status = 'SUCCESS'"
        ),
    ),
    Metric(
        name="支付用户数",
        focus=FINAL_STATUS,
        terms=["支付用户数"],
        plain_sql=(
            f"SELECT COUNT(DISTINCT o.user_id) AS paid_users "
            f"FROM dwd_trade_pay_detail_di o JOIN {PAY_FINAL} s "
            f"ON o.pay_detail_id = s.pay_detail_id "
            f"WHERE {{TIME}} AND s.after_pay_status = 'SUCCESS'"
        ),
        notes="user_id 在 dwd_trade_pay_detail_di，不在 dwd_trade_pay_order_detail_di",
    ),
    Metric(
        name="支付转化率",
        focus=FINAL_STATUS,
        terms=["支付转化率", "支付"],
        plain_sql=(
            f"SELECT (SELECT COUNT(DISTINCT o.order_id) FROM dwd_trade_pay_order_detail_di o "
            f"JOIN {PAY_FINAL} s ON o.pay_detail_id = s.pay_detail_id "
            f"WHERE {{TIME}} AND s.after_pay_status = 'SUCCESS') "
            f"/ (SELECT COUNT(DISTINCT order_id) FROM dwd_trade_order_detail_di WHERE {{TIME_RAW}}) "
            f"AS pay_conv_rate"
        ),
    ),
    Metric(
        name="净支付金额",
        focus=FINAL_STATUS,
        terms=["净支付金额", "实付金额", "退款"],
        plain_sql=(
            f"SELECT (SELECT SUM(o.allocated_pay_amount) FROM dwd_trade_pay_order_detail_di o "
            f"JOIN {PAY_FINAL} s ON o.pay_detail_id = s.pay_detail_id "
            f"WHERE {{TIME}} AND s.after_pay_status = 'SUCCESS') "
            f"- (SELECT SUM(o.refund_amount) FROM dwd_trade_refund_pay_detail_di o "
            f"JOIN {REFUND_PAY_FINAL} s ON o.refund_pay_detail_id = s.refund_pay_detail_id "
            f"WHERE {{TIME}} AND s.after_refund_pay_status = 'SUCCESS') AS net_paid"
        ),
    ),
    Metric(
        name="发货订单数",
        focus=FINAL_STATUS,
        terms=["发货订单数", "发货", "物流状态"],
        plain_sql=(
            f"SELECT COUNT(DISTINCT o.order_id) AS shipped_orders "
            f"FROM dwd_trade_delivery_di o JOIN {DELIVERY_FINAL} s "
            f"ON o.delivery_id = s.delivery_id "
            f"WHERE {{TIME}} AND s.after_delivery_status = 'SHIPPED'"
        ),
        dim_sql=(
            f"SELECT {{DIM_SELECT}}, COUNT(DISTINCT o.order_id) AS shipped_orders "
            f"FROM dwd_trade_delivery_di o JOIN {DELIVERY_FINAL} s "
            f"ON o.delivery_id = s.delivery_id {{DIM_JOIN}} "
            f"WHERE {{TIME}} AND s.after_delivery_status = 'SHIPPED' "
            f"{{DIM_WHERE}} GROUP BY {{DIM_GROUP}}"
        ),
        dims=["省份", "店铺"],
    ),
    Metric(
        name="签收订单数",
        focus=FINAL_STATUS,
        terms=["签收订单数", "签收", "物流状态"],
        plain_sql=(
            f"SELECT COUNT(DISTINCT o.order_id) AS signed_orders "
            f"FROM dwd_trade_delivery_di o JOIN {DELIVERY_FINAL} s "
            f"ON o.delivery_id = s.delivery_id "
            f"WHERE {{TIME}} AND s.after_delivery_status = 'SIGNED'"
        ),
    ),
    Metric(
        name="订单履约率",
        focus=FINAL_STATUS,
        terms=["订单履约率", "签收", "支付"],
        plain_sql=(
            f"SELECT (SELECT COUNT(DISTINCT o.order_id) FROM dwd_trade_delivery_di o "
            f"JOIN {DELIVERY_FINAL} s ON o.delivery_id = s.delivery_id "
            f"WHERE {{TIME}} AND s.after_delivery_status = 'SIGNED') "
            f"/ (SELECT COUNT(DISTINCT o.order_id) FROM dwd_trade_pay_order_detail_di o "
            f"JOIN {PAY_FINAL} s ON o.pay_detail_id = s.pay_detail_id "
            f"WHERE {{TIME}} AND s.after_pay_status = 'SUCCESS') AS fulfill_rate"
        ),
    ),
    Metric(
        name="动销SKU数",
        focus=FINAL_STATUS,
        terms=["动销SKU数", "动销"],
        plain_sql=(
            f"SELECT COUNT(DISTINCT o.sku_id) AS active_sku "
            f"FROM dwd_trade_order_detail_di o JOIN {ORDER_FINAL} s ON o.order_id = s.order_id "
            f"WHERE {{TIME}} AND s.after_order_status <> 'CANCELLED' AND o.sku_qty > 0"
        ),
    ),
    Metric(
        name="退款成功金额",
        focus=FINAL_STATUS,
        terms=["退款成功金额", "退款"],
        plain_sql=(
            f"SELECT SUM(o.refund_amount) AS refund_success_amount "
            f"FROM dwd_trade_refund_pay_detail_di o JOIN {REFUND_PAY_FINAL} s "
            f"ON o.refund_pay_detail_id = s.refund_pay_detail_id "
            f"WHERE {{TIME}} AND s.after_refund_pay_status = 'SUCCESS'"
        ),
    ),
    Metric(
        name="退款审核通过率",
        focus=FINAL_STATUS,
        terms=["退款审核通过率", "退款审核"],
        plain_sql=(
            f"SELECT (SELECT COUNT(DISTINCT refund_detail_id) FROM {REFUND_AUDIT_FINAL} s "
            f"WHERE s.after_refund_status = 'APPROVED') "
            f"/ (SELECT COUNT(refund_detail_id) FROM dwd_trade_refund_detail_di "
            f"WHERE {{TIME_RAW}}) AS approve_rate"
        ),
    ),
    # ------------------------------------------------------------------
    # 拉链表过滤当前版本
    # ------------------------------------------------------------------
    Metric(
        name="在售SKU数",
        focus=SCD_CURRENT,
        terms=["在售SKU数", "在售", "SKU"],
        plain_sql=(
            "SELECT COUNT(DISTINCT sku_id) AS on_sale_sku FROM dim_sku_info_zip "
            "WHERE is_current = 1 AND is_deleted = 0 AND sku_status = '在售'"
        ),
    ),
    Metric(
        name="在售SPU数",
        focus=SCD_CURRENT,
        terms=["在售SPU数", "在售", "SPU"],
        plain_sql=(
            "SELECT COUNT(DISTINCT spu_id) AS on_sale_spu FROM dim_spu_info_zip "
            "WHERE is_current = 1 AND is_deleted = 0 AND spu_status = '在售'"
        ),
    ),
    Metric(
        name="VIP用户数",
        focus=SCD_CURRENT,
        terms=["VIP用户数", "VIP"],
        plain_sql=(
            "SELECT COUNT(DISTINCT user_id) AS vip_users FROM dim_user_info_zip "
            "WHERE is_current = 1 AND is_deleted = 0 AND is_vip = 1"
        ),
    ),
    Metric(
        name="注册用户数",
        focus=SCD_CURRENT,
        terms=["注册用户数", "注册"],
        plain_sql=(
            "SELECT COUNT(DISTINCT user_id) AS registered_users FROM dim_user_info_zip "
            "WHERE is_current = 1 AND is_deleted = 0 AND user_id > 0"
        ),
    ),
    Metric(
        name="沉默流失用户数",
        focus=SCD_CURRENT,
        terms=["沉默流失用户数", "用户状态"],
        plain_sql=(
            "SELECT COUNT(DISTINCT user_id) AS silent_users FROM dim_user_info_zip "
            "WHERE is_current = 1 AND is_deleted = 0 AND user_status = '沉默'"
        ),
        notes="指标描述写「沉默或流失」，但实际枚举只有 正常/沉默/召回，不存在「流失」",
    ),
    Metric(
        name="新增SPU数",
        focus=SCD_CURRENT,
        terms=["新增SPU数", "上架", "SPU"],
        plain_sql=(
            "SELECT COUNT(DISTINCT spu_id) AS new_spu FROM dim_spu_info_zip "
            "WHERE is_current = 1 AND is_deleted = 0 "
            "AND on_shelf_time >= '{START}' AND on_shelf_time < '{END_EXCL}'"
        ),
    ),
    Metric(
        name="新增注册用户数",
        focus=SCD_CURRENT,
        terms=["新增注册用户数", "注册"],
        plain_sql=(
            "SELECT COUNT(DISTINCT user_id) AS new_users FROM dim_user_info_zip "
            "WHERE is_current = 1 AND is_deleted = 0 "
            "AND register_time >= '{START}' AND register_time < '{END_EXCL}'"
        ),
    ),
    Metric(
        name="SKU动销率",
        focus=SCD_CURRENT,
        terms=["SKU动销率", "动销SKU数", "在售SKU数"],
        plain_sql=(
            f"SELECT (SELECT COUNT(DISTINCT o.sku_id) FROM dwd_trade_order_detail_di o "
            f"JOIN {ORDER_FINAL} s ON o.order_id = s.order_id "
            f"WHERE {{TIME}} AND s.after_order_status <> 'CANCELLED' AND o.sku_qty > 0) "
            f"/ (SELECT COUNT(DISTINCT sku_id) FROM dim_sku_info_zip "
            f"WHERE is_current = 1 AND is_deleted = 0 AND sku_status = '在售') AS active_rate"
        ),
    ),
    # ------------------------------------------------------------------
    # 登录与游客双主体去重
    # ------------------------------------------------------------------
    Metric(
        name="访客数",
        focus=DUAL_SUBJECT,
        terms=["访客数", "UV"],
        plain_sql=(
            "SELECT COUNT(DISTINCT CASE WHEN o.user_id IS NOT NULL "
            "THEN CONCAT('u:', CAST(o.user_id AS VARCHAR)) "
            "ELSE CONCAT('d:', o.device_id) END) AS uv "
            "FROM dwd_traffic_page_view_di o WHERE {TIME}"
        ),
        dim_sql=(
            "SELECT {DIM_SELECT}, COUNT(DISTINCT CASE WHEN o.user_id IS NOT NULL "
            "THEN CONCAT('u:', CAST(o.user_id AS VARCHAR)) "
            "ELSE CONCAT('d:', o.device_id) END) AS uv "
            "FROM dwd_traffic_page_view_di o {DIM_JOIN} WHERE {TIME} {DIM_WHERE} "
            "GROUP BY {DIM_GROUP}"
        ),
        dims=PV_DIMS,
    ),
    Metric(
        name="人均浏览量",
        focus=DUAL_SUBJECT,
        terms=["人均浏览量", "页面浏览量", "访客数"],
        plain_sql=(
            "SELECT COUNT(o.page_view_id) / COUNT(DISTINCT CASE WHEN o.user_id IS NOT NULL "
            "THEN CONCAT('u:', CAST(o.user_id AS VARCHAR)) "
            "ELSE CONCAT('d:', o.device_id) END) AS pv_per_uv "
            "FROM dwd_traffic_page_view_di o WHERE {TIME}"
        ),
    ),
    # ------------------------------------------------------------------
    # 基础聚合 —— 保证覆盖面
    # ------------------------------------------------------------------
    Metric(
        name="下单GMV",
        focus=BASIC,
        terms=["下单GMV", "GMV"],
        plain_sql=(
            "SELECT SUM(o.receivable_amount) AS gmv "
            "FROM dwd_trade_order_detail_di o WHERE {TIME}"
        ),
        dim_sql=(
            "SELECT {DIM_SELECT}, SUM(o.receivable_amount) AS gmv "
            "FROM dwd_trade_order_detail_di o {DIM_JOIN} WHERE {TIME} {DIM_WHERE} "
            "GROUP BY {DIM_GROUP}"
        ),
        dims=ORDER_DIMS,
    ),
    Metric(
        name="销量",
        focus=BASIC,
        terms=["销量", "件数"],
        plain_sql="SELECT SUM(o.sku_qty) AS qty FROM dwd_trade_order_detail_di o WHERE {TIME}",
        dim_sql=(
            "SELECT {DIM_SELECT}, SUM(o.sku_qty) AS qty "
            "FROM dwd_trade_order_detail_di o {DIM_JOIN} WHERE {TIME} {DIM_WHERE} "
            "GROUP BY {DIM_GROUP}"
        ),
        dims=ORDER_DIMS,
    ),
    Metric(
        name="下单用户数",
        focus=BASIC,
        terms=["下单用户数"],
        plain_sql=(
            "SELECT COUNT(DISTINCT o.user_id) AS uv "
            "FROM dwd_trade_order_detail_di o WHERE {TIME}"
        ),
    ),
    Metric(
        name="下单订单数",
        focus=BASIC,
        terms=["下单订单数", "订单数"],
        plain_sql=(
            "SELECT COUNT(DISTINCT o.order_id) AS cnt "
            "FROM dwd_trade_order_detail_di o WHERE {TIME}"
        ),
    ),
    Metric(
        name="商品销售额",
        focus=BASIC,
        terms=["商品销售额", "销售额"],
        plain_sql=(
            "SELECT SUM(o.sale_amount) AS sale_amount "
            "FROM dwd_trade_order_detail_di o WHERE {TIME}"
        ),
    ),
    Metric(
        name="页面浏览量",
        focus=BASIC,
        terms=["页面浏览量", "PV", "浏览量"],
        plain_sql=(
            "SELECT COUNT(o.page_view_id) AS pv "
            "FROM dwd_traffic_page_view_di o WHERE {TIME}"
        ),
        dim_sql=(
            "SELECT {DIM_SELECT}, COUNT(o.page_view_id) AS pv "
            "FROM dwd_traffic_page_view_di o {DIM_JOIN} WHERE {TIME} {DIM_WHERE} "
            "GROUP BY {DIM_GROUP}"
        ),
        dims=PV_DIMS,
    ),
    Metric(
        name="会话数",
        focus=BASIC,
        terms=["会话数"],
        plain_sql=(
            "SELECT COUNT(DISTINCT o.session_id) AS sessions "
            "FROM dwd_traffic_session_di o WHERE {TIME}"
        ),
    ),
    Metric(
        name="跳出率",
        focus=BASIC,
        terms=["跳出率", "跳出会话"],
        plain_sql=(
            "SELECT SUM(o.is_bounce) / COUNT(*) AS bounce_rate "
            "FROM dwd_traffic_session_di o WHERE {TIME}"
        ),
    ),
    Metric(
        name="搜索次数",
        focus=BASIC,
        terms=["搜索次数"],
        plain_sql=(
            "SELECT COUNT(o.search_detail_id) AS cnt "
            "FROM dwd_traffic_search_di o WHERE {TIME}"
        ),
    ),
    Metric(
        name="搜索无结果率",
        focus=BASIC,
        terms=["搜索无结果率", "无结果搜索"],
        plain_sql=(
            "SELECT SUM(CASE WHEN o.is_no_result = 1 THEN 1 ELSE 0 END) "
            "/ COUNT(o.search_detail_id) AS no_result_rate "
            "FROM dwd_traffic_search_di o WHERE {TIME}"
        ),
    ),
    Metric(
        name="加购次数",
        focus=BASIC,
        terms=["加购次数", "购物车"],
        plain_sql=(
            "SELECT COUNT(o.cart_event_id) AS cnt FROM dwd_interaction_cart_event_di o "
            "WHERE {TIME} AND o.cart_event_type = '加入'"
        ),
    ),
    Metric(
        name="收藏次数",
        focus=BASIC,
        terms=["收藏次数", "收藏"],
        plain_sql=(
            "SELECT COUNT(o.favor_event_id) AS cnt FROM dwd_interaction_favor_event_di o "
            "WHERE {TIME} AND o.favor_event_type = '收藏'"
        ),
    ),
    Metric(
        name="好评率",
        focus=BASIC,
        terms=["好评率", "评分", "评价"],
        plain_sql=(
            "SELECT SUM(CASE WHEN o.comment_level IN (4, 5) THEN 1 ELSE 0 END) "
            "/ SUM(CASE WHEN o.comment_level IS NOT NULL THEN 1 ELSE 0 END) AS good_rate "
            "FROM dwd_service_comment_detail_di o WHERE {TIME} AND o.comment_type = '初评'"
        ),
    ),
    Metric(
        name="退款申请数",
        focus=BASIC,
        terms=["退款申请数", "退款"],
        plain_sql=(
            "SELECT COUNT(o.refund_detail_id) AS cnt "
            "FROM dwd_trade_refund_detail_di o WHERE {TIME}"
        ),
    ),
    Metric(
        name="期末可用库存",
        focus=BASIC,
        terms=["期末可用库存", "库存"],
        plain_sql=(
            "SELECT SUM(available_qty) AS end_available FROM dwd_inventory_daily_snapshot_df "
            "WHERE biz_date = '{END}'"
        ),
    ),
    Metric(
        name="复购率",
        focus=BASIC,
        terms=["复购率", "复购用户数", "下单用户数"],
        plain_sql=(
            "SELECT (SELECT COUNT(*) FROM (SELECT o.user_id FROM dwd_trade_order_detail_di o "
            "WHERE {TIME} GROUP BY o.user_id HAVING COUNT(DISTINCT o.order_id) >= 2) x) "
            "/ (SELECT COUNT(DISTINCT user_id) FROM dwd_trade_order_detail_di "
            "WHERE {TIME_RAW}) AS repurchase_rate"
        ),
    ),
]
