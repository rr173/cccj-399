"""确定性的模拟终端与门店节点。

- SimulatedTerminal：手持机模拟器。终端号固定、本地序号递增、
  Lamport 逻辑时钟，同样的操作序列产生完全相同的确认消息（便于测试与前端演示）。
- StoreNode：门店本地节点。可离线生成改价单（携带门店逻辑时间），
  事后再同步到总部 —— 对应"门店当天能离线改本店价格"。
"""
from __future__ import annotations

from .clock import LamportClock


class SimulatedTerminal:
    def __init__(self, terminal_id: str, store_id: str, clock: LamportClock):
        self.terminal_id = terminal_id
        self.store_id = store_id
        self.clock = clock
        self.seq = 0

    def write(self, label_id: str, change_id: str, price_cents: int,
              change_ltime=None) -> dict:
        """生成一条确定性的写入确认消息（尚未发送给总部）。"""
        if change_ltime is not None:
            self.clock.observe(change_ltime)
        self.seq += 1
        return {
            "confirmation_id": f"{self.terminal_id}-W{self.seq:04d}",
            "terminal_id": self.terminal_id,
            "terminal_seq": self.seq,
            "store_id": self.store_id,
            "label_id": label_id,
            "change_id": change_id,
            "price_cents": price_cents,
            "write_ltime": self.clock.tick().to_dict(),
            "change_ltime": change_ltime.to_dict() if change_ltime else None,
        }


class StoreNode:
    """门店本地节点：离线开改价单，之后统一同步。"""

    def __init__(self, store_id: str, clock: LamportClock | None = None):
        self.store_id = store_id
        self.clock = clock or LamportClock(f"store:{store_id}")
        self.seq = 0

    def new_change(self, label_id: str, price_cents: int) -> dict:
        self.seq += 1
        return {
            "change_id": f"{self.store_id}-PC{self.seq:04d}",
            "store_id": self.store_id,
            "label_id": label_id,
            "price_cents": price_cents,
            "change_ltime": self.clock.tick().to_dict(),
        }
