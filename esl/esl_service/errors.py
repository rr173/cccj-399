"""领域错误类型（独立模块，避免 domain / transport 之间的循环导入）。"""
from __future__ import annotations


class DomainError(Exception):
    """业务校验失败。code 供 API 层映射 HTTP 状态码。"""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
