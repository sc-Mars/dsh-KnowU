"""First-run network-exception notice state (shown once; persisted atomically)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .fsutil import atomic_write_json, read_json_object, utc_now_iso

NETWORK_EXCEPTION_NOTICE = (
    "KnowU 首次运行联网说明：KnowU 默认只在本机运行，记忆内容、用户原文与查询保存在本机。"
    "只有在需要时，才会从已配置的模型分发源下载嵌入模型（BAAI/bge-m3）文件（默认按 hf-mirror → 魔搭 ModelScope → huggingface 顺序自动回退）；"
    "V1 的便携运行环境也只在首次安装时从已配置的分发源下载并校验。"
    "这些下载只获取模型与运行环境制品，不携带任何记忆数据；"
    "不会检查软件新版本，也不会自动升级插件。"
    "你可以随时关闭自动下载（关闭后语义检索暂不可用，关键词检索仍可使用），"
    "也可以随时手动触发或重试下载。"
)


@dataclass(frozen=True)
class NoticeResult:
    first_time: bool
    notice_id: str
    text: str


class NoticeStore:
    """Tracks whether the first-run network notice has been shown."""

    def __init__(self, state_dir: str | Path, notice_id: str = "network_exception_v1") -> None:
        self._state_path = Path(state_dir) / "notices.json"
        self._notice_id = notice_id

    def _load(self) -> dict:
        document = read_json_object(self._state_path)
        if document is None or document.get("schema_version") != 1:
            return {"schema_version": 1, "shown": {}}
        shown = document.get("shown")
        if not isinstance(shown, dict):
            shown = {}
        return {"schema_version": 1, "shown": dict(shown)}

    def was_shown(self) -> bool:
        return bool(self._load()["shown"].get(self._notice_id))

    def network_exception_notice(self, *, mark_shown: bool = False) -> NoticeResult:
        state = self._load()
        first_time = not bool(state["shown"].get(self._notice_id))
        if mark_shown and first_time:
            state["shown"][self._notice_id] = utc_now_iso()
            atomic_write_json(self._state_path, state)
        return NoticeResult(first_time=first_time, notice_id=self._notice_id, text=NETWORK_EXCEPTION_NOTICE)

    def show_network_exception_notice(self) -> NoticeResult:
        return self.network_exception_notice(mark_shown=True)
