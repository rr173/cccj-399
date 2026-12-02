"""Lamport 逻辑时钟。

每个节点（总部、门店、手持终端）各持有一份时钟：
- tick()    本地发生事件时自增并返回时间戳
- observe() 收到携带逻辑时间的消息时合并（取最大值）

LTime 之间用 (counter, node) 字典序比较，得到确定性的全序，
用于：显示区间排序、离线改价单的有效性窗口判断。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class LTime:
    counter: int
    node: str

    def key(self) -> tuple:
        return (self.counter, self.node)

    def __le__(self, other: "LTime") -> bool:
        return self.key() <= other.key()

    def __lt__(self, other: "LTime") -> bool:
        return self.key() < other.key()

    def __str__(self) -> str:
        return f"{self.counter}@{self.node}"

    def to_dict(self) -> dict:
        return {"counter": self.counter, "node": self.node}

    @staticmethod
    def parse(value) -> "LTime":
        if isinstance(value, LTime):
            return value
        if isinstance(value, dict):
            return LTime(int(value["counter"]), str(value["node"]))
        if isinstance(value, (list, tuple)) and len(value) == 2:
            return LTime(int(value[0]), str(value[1]))
        if isinstance(value, str) and "@" in value:
            counter, node = value.split("@", 1)
            return LTime(int(counter), node)
        raise ValueError(f"无法解析逻辑时间: {value!r}")


class LamportClock:
    """确定性逻辑时钟：同样的操作序列产生同样的时间戳序列。"""

    def __init__(self, node: str, counter: int = 0):
        self.node = node
        self.counter = counter

    def tick(self) -> LTime:
        self.counter += 1
        return LTime(self.counter, self.node)

    def observe(self, t: LTime) -> LTime:
        self.counter = max(self.counter, LTime.parse(t).counter)
        return LTime(self.counter, self.node)

    def now(self) -> LTime:
        return LTime(self.counter, self.node)
