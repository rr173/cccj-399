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

# ---- 运输交割（跨店调拨的运单 / 交接记录）----
# SHIPMENT_REGISTERED        总部登记运单：整批签离开发货店挂牌进入在途
# SHIPMENT_CARRIER_DELIVERED 承运人逐签登记已交给收货方
# SHIPMENT_RECEIVED          收货店逐签接受（在收货店新建挂牌）
# SHIPMENT_REJECTED          收货店逐签拒收（签转待退回）
# SHIPMENT_RETURN_CONFIRMED  承运人 / 发货店确认拒收签的退回交接（双方到齐才重新挂牌）
SHIPMENT_REGISTERED = "ShipmentRegistered"
SHIPMENT_CARRIER_DELIVERED = "ShipmentCarrierDelivered"
SHIPMENT_RECEIVED = "ShipmentReceived"
SHIPMENT_REJECTED = "ShipmentRejected"
SHIPMENT_RETURN_CONFIRMED = "ShipmentReturnConfirmed"
SHIPMENT_REDIRECTED = "ShipmentRedirected"

SCHEDULED_STORE_REGISTERED = "ScheduledStoreRegistered"

# 运输交割事件描述物理签在运单中的去向，属于物理签生命周期事实：
# 门店清退把它们当作**交接资料**清除，但清除前后都会据重放结果做改向裁定。
SHIPMENT_EVENT_TYPES = frozenset({
    SHIPMENT_REGISTERED,
    SHIPMENT_CARRIER_DELIVERED,
    SHIPMENT_RECEIVED,
    SHIPMENT_REJECTED,
    SHIPMENT_RETURN_CONFIRMED,
    SHIPMENT_REDIRECTED,
})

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
