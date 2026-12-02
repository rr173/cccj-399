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
