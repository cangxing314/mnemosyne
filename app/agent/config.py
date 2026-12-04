"""网页、CLI 和评测共用的轮次配置。"""


def turn_config(overrides: dict | None = None) -> dict:
    """为一轮对话生成独立配置，评测可以覆盖其中的开关。"""
    return {
        "architecture": "full",
        "memory_source": "retrieve",
        "memory_limit": 5,
        "time_decay": True,
        "importance": True,
        "reflection": True,
        "investigation": "semantic",
        "cross_session_memory": True,
        **(overrides or {}),
    }
