"""事件类型常量。所有事件先写入 SQLite 事件日志，再应用到内存投影。"""

STORE_REGISTERED = "StoreRegistered"
LABEL_REGISTERED = "LabelRegistered"

# 展签移交：挂牌 / 退回 / （调拨 = 退回 + 挂牌）
LABEL_ASSIGNED = "LabelAssigned"
LABEL_RETURNED = "LabelReturned"

# 换价：改价单创建 / 被拒绝（旧门店越权开价）
PRICE_CHANGE_CREATED = "PriceChangeCreated"
PRICE_CHANGE_REJECTED = "PriceChangeRejected"

# 手持机写入确认（可迟到 = 补票）/ 确认被拒绝
WRITE_CONFIRMED = "WriteConfirmed"
CONFIRMATION_REJECTED = "ConfirmationRejected"

# 总部纠正历史展示批
INTERVAL_CORRECTED = "IntervalCorrected"

# 消费者凭据（理赔）登记
CLAIM_FILED = "ClaimFiled"

# 门店最少可用价签数下限（总部按店设置，默认 0）
MIN_AVAILABLE_SET = "MinAvailableSet"

# 检修许可（按物理签签发，随物理签走；门店清退时许可事实保留）
PERMIT_ISSUED = "PermitIssued"
PERMIT_REVOKE_REQUESTED = "PermitRevokeRequested"
# 终端回报：开工 / 完工 / 确认作废（撤销成功）/ 拒绝撤销（已先开工）
PERMIT_START_REPORTED = "PermitStartReported"
PERMIT_COMPLETE_REPORTED = "PermitCompleteReported"
PERMIT_REVOKE_CONFIRMED = "PermitRevokeConfirmed"
PERMIT_REVOKE_DENIED = "PermitRevokeDenied"

# 检修许可相关事件：它们描述物理签本身的检修生命周期，不属于任何门店的
# 可清理业务资料。门店清退清理该店事件时**保留**这些事件，使尚未解除的
# 许可在门店释放挂牌后继续有效（许可跟着物理签走）。
PERMIT_EVENT_TYPES = frozenset({
    PERMIT_ISSUED,
    PERMIT_REVOKE_REQUESTED,
    PERMIT_START_REPORTED,
    PERMIT_COMPLETE_REPORTED,
    PERMIT_REVOKE_CONFIRMED,
    PERMIT_REVOKE_DENIED,
})
