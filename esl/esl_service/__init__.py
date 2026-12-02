"""电子价签（ESL）跨门店调拨后台服务。

模块：
- clock      Lamport 逻辑时钟
- events     事件类型常量
- store      SQLite 事件日志（持久化，重启可重放）
- domain     领域核心：换价、写入确认（补票）、调拨、纠正、理赔、
             门店清退/付款、检修许可与门店可用下限
- simulator  确定性的模拟手持终端 / 门店节点（供前端与测试使用）
- terminal_agent  可独立运行的维修终端模拟端（本地 SQLite + 发件箱，离线作业/重启补发）
- api        纯标准库 HTTP API + 静态前端
"""

__all__ = ["clock", "events", "store", "domain", "simulator", "terminal_agent", "api"]
