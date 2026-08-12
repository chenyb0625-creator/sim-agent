"""
视频+日志 观测 adapter（Phase G）— 不绑定特定比赛平台的多模态观测层。

这是用户核心需求的直接实现：
  "看视频和日志然后理解状态做出决策，不限于某种形式的比赛"

它把 VideoExtractor（看视频）和 LogParser（看日志）组合在一起，
产出统一的 GameState + 可选的视频帧截图，供 Strategist 多模态推理。

两种工作模式：
  1. 实时模式：持续从屏幕/视频流截取帧 + 从日志文件增量读取
  2. 离线模式：从录制好的视频文件 + 日志文件回放

用法（run.py 集成后）：
  python run.py --source video:match.mp4 --source log:match.log
  python run.py --source screen --source log:live.log
  python run.py --source dir:frames/ --source log:state.jsonl
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Callable

from core.base_adapter import BaseAdapter, PlatformMeta
from core.registry import register_platform
from core.state_collector import StateCollector, GameState
from core.video_extractor import VideoExtractor, Frame
from core.log_parser import LogParser
from core.code_writer import CodeChange
from core.submitter import Submitter, SubmitResult
from core.strategist import Tactic

logger = logging.getLogger(__name__)


class VideoLogCollector(StateCollector):
    """组合视频帧 + 日志的状态采集器。

    每 tick：
      1. 从日志源读取最新状态（LogParser）
      2. 从视频源截取一帧（VideoExtractor）
      3. 把帧挂到 GameState.raw 供下游 brief 使用
    """

    def __init__(
        self,
        log_source: str = "",
        video_source: str = "",
        screen_capture: bool = False,
        frame_interval: float = 1.0,
        my_id: str = "me",
        llm_client=None,
        mock: bool = False,
    ):
        super().__init__("video_log")
        self.my_id = my_id
        self.mock = mock
        self._tick = 0

        # 日志解析器（如果有 LLM client 可以解析未知格式）
        self.log_parser = LogParser(llm=llm_client, my_id=my_id)

        # 日志源
        self.log_path = ""
        self.log_text = ""
        if log_source:
            if log_source.startswith("file:"):
                self.log_path = log_source[5:]
            elif Path(log_source).exists():
                self.log_path = log_source
            else:
                # 直接当作日志文本
                self.log_text = log_source

        # 视频源
        self.video_extractor: VideoExtractor | None = None
        self._frame_gen = None
        self._current_frame: Frame | None = None

        if screen_capture:
            self.video_extractor = VideoExtractor.from_screenshot(
                interval=frame_interval, max_frames=10000
            )
        elif video_source:
            vp = video_source
            if vp.startswith("file:"):
                vp = vp[5:]
            if Path(vp).is_dir():
                self.video_extractor = VideoExtractor.from_dir(vp, max_frames=10000)
            elif Path(vp).exists():
                self.video_extractor = VideoExtractor.from_video(
                    vp, interval=frame_interval, max_frames=10000
                )

        # mock 模式数据
        if mock:
            self._mock_tick = 0

    def fetch_raw_state(self) -> dict:
        """采集原始状态。"""
        if self.mock:
            return self._mock_state()

        raw = {}

        # 1. 日志
        if self.log_path:
            results = self.log_parser.parse_incremental(self.log_path)
            if results:
                last = results[-1]
                raw["log"] = last.state.to_summary() if hasattr(last.state, "to_summary") else {}
                raw["log_mode"] = last.mode
                raw["log_confidence"] = last.confidence
        elif self.log_text:
            result = self.log_parser.parse(self.log_text, self._tick)
            raw["log"] = result.state.to_summary() if hasattr(result.state, "to_summary") else {}
            raw["log_mode"] = result.mode
            raw["log_confidence"] = result.confidence

        # 2. 视频帧
        if self.video_extractor is not None:
            if self._frame_gen is None:
                self._frame_gen = self.video_extractor.extract()
            try:
                frame = next(self._frame_gen)
                self._current_frame = frame
                raw["frame"] = {
                    "index": frame.index,
                    "timestamp": frame.timestamp,
                    "width": frame.width,
                    "height": frame.height,
                }
            except StopIteration:
                raw["frame"] = None

        raw["tick"] = self._tick
        raw["phase"] = "running"
        return raw

    def parse_state(self, raw: dict) -> GameState:
        """把采集到的原始状态解析成 GameState。"""
        if self.mock:
            return self._parse_mock(raw)

        # 优先用日志解析出的状态
        log_data = raw.get("log")
        if log_data and isinstance(log_data, dict):
            gs = GameState(
                tick=raw.get("tick", self._tick),
                my_id=log_data.get("my_id", self.my_id),
                score=log_data.get("score", {}),
                phase=log_data.get("phase", "running"),
            )
            for e in log_data.get("entities", []):
                from core.state_collector import Entity
                gs.entities.append(Entity(
                    id=str(e.get("id", "?")),
                    kind=e.get("kind", "unit"),
                    hp=float(e.get("hp", 100)),
                    pos=(float(e.get("pos", [0, 0])[0]), float(e.get("pos", [0, 0])[1])),
                    extra=e.get("extra", {}),
                ))
            gs.events = log_data.get("recent_events", log_data.get("events", []))
        else:
            gs = GameState(tick=self._tick, my_id=self.my_id)

        # 挂载当前帧（供 brief 使用）
        if self._current_frame and self._current_frame.is_available():
            gs.raw = {
                "frame": self._current_frame,
                "log_mode": raw.get("log_mode", ""),
                "log_confidence": raw.get("log_confidence", 0.0),
            }
        else:
            gs.raw = raw

        return gs

    @property
    def current_frame(self) -> Frame | None:
        """当前帧（供 StateBriefer 获取截图）。"""
        return self._current_frame

    # ───────────── Mock ─────────────

    def _mock_state(self) -> dict:
        self._mock_tick += 1
        return {
            "tick": self._mock_tick,
            "phase": "running" if self._mock_tick < 20 else "ended",
            "log": {
                "tick": self._mock_tick,
                "my_id": self.my_id,
                "score": {self.my_id: self._mock_tick * 2, "opponent": self._mock_tick},
                "entities": [
                    {"id": self.my_id, "kind": "self", "hp": max(0, 100 - self._mock_tick * 3),
                     "pos": [10 + self._mock_tick, 5]},
                    {"id": "opponent", "kind": "enemy", "hp": 80, "pos": [15, 8]},
                ],
                "recent_events": [f"tick_{self._mock_tick}"],
            },
            "frame": {"index": self._mock_tick, "timestamp": self._mock_tick},
        }

    def _parse_mock(self, raw: dict) -> GameState:
        log_data = raw.get("log", {})
        gs = GameState(
            tick=raw.get("tick", self._mock_tick),
            my_id=log_data.get("my_id", self.my_id),
            score=log_data.get("score", {}),
            phase=raw.get("phase", "running"),
        )
        from core.state_collector import Entity
        for e in log_data.get("entities", []):
            pos = e.get("pos", [0, 0])
            gs.entities.append(Entity(
                id=str(e["id"]), kind=e.get("kind", "unit"),
                hp=float(e.get("hp", 100)),
                pos=(float(pos[0]), float(pos[1])),
            ))
        gs.events = log_data.get("recent_events", [])
        gs.raw = raw
        return gs


class VideoLogSubmitter(Submitter):
    """视频+日志模式的提交器。

    不绑定特定平台 API；默认 mock 模式下只记录决策不真提交。
    真实场景中由用户覆写 submit() 或通过 submit_fn 注入实际提交逻辑。
    """

    def __init__(self, mock: bool = True, snapshot_dir=None):
        super().__init__(snapshot_dir)
        self.mock = mock

    def submit(self, change: CodeChange) -> SubmitResult:
        if self.mock:
            return SubmitResult(success=True, accepted=True, version=f"mock_{int(time.time())}", timestamp=time.time())
        return SubmitResult(success=True, accepted=True, version="logged", timestamp=time.time())


@register_platform("video_log")
class VideoLogAdapter(BaseAdapter):
    """视频+日志观测 adapter。

    不假设特定比赛规则；核心能力是"看视频+看日志→理解状态→做决策"。
    通过 --source 参数指定视频和日志来源。

    空间渲染器：使用默认通用栅格（不假设地图大小）。
    安全策略：保守 hold。
    """

    META = PlatformMeta(
        name="video_log",
        domain="generic",
        language="python",     # 默认 Python 策略（不绑定 JS）
        tick_interval=1.0,
        decide_interval=5,
        api_docs="",
        mock=True,
    )

    def create_collector(self) -> StateCollector:
        return VideoLogCollector(
            log_source=self.config.get("log_source", ""),
            video_source=self.config.get("video_source", ""),
            screen_capture=self.config.get("screen_capture", False),
            frame_interval=self.config.get("frame_interval", 1.0),
            my_id=self.config.get("my_id", "me"),
            llm_client=self.config.get("llm_client"),
            mock=self.meta.mock,
        )

    def create_submitter(self, snapshot_dir: Path) -> Submitter:
        return VideoLogSubmitter(mock=self.meta.mock, snapshot_dir=snapshot_dir)

    def safe_tactic(self) -> Tactic:
        return Tactic(intent="observe", reason="video_log safe policy: observe and analyze", source="safe")
