"""
视频帧提取器（Phase G）— 从视频/截图流中提取帧，供多模态 LLM 观察。

这是"看视频"能力的核心：把视频/截图流变成 Agent 能理解的一帧帧图片。

支持三种来源：
  1. 视频文件（.mp4/.avi/.mkv）→ 用 OpenCV 或 ffmpeg 按间隔抽帧
  2. 截图目录（一堆 .png/.jpg）→ 按文件名排序逐帧读取
  3. 屏幕截取（实时模式）→ 用 Pillow 截屏

设计原则：
  - 不依赖特定平台：任何能产出图片的东西都能当输入。
  - 优雅降级：没装 OpenCV 就退到 ffmpeg，没 ffmpeg 就退到截图目录。
  - 流式产出：不需要一次性把所有帧加载到内存。
  - 帧号 ↔ 时间戳对应：Agent 能知道"这是第几帧/第几秒"。
"""

from __future__ import annotations

import logging
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

logger = logging.getLogger(__name__)


@dataclass
class Frame:
    """一帧视频画面。"""
    index: int               # 帧序号（从 0 开始）
    timestamp: float = 0.0   # 对应的视频时间戳（秒）
    image_path: str = ""     # 图片文件路径（或 base64 data，取决于来源）
    image_bytes: bytes = b"" # 原始图片字节（如果从内存读取）
    width: int = 0
    height: int = 0
    source: str = ""         # 来源标识

    def is_available(self) -> bool:
        """帧是否可读。"""
        return bool(self.image_path and Path(self.image_path).exists()) or bool(self.image_bytes)


class VideoExtractor:
    """从视频/截图流提取帧。

    用法：
        vx = VideoExtractor.from_video("match.mp4", interval=2.0)
        for frame in vx.extract():
            print(f"帧 {frame.index} @ {frame.timestamp:.1f}s")

        vx = VideoExtractor.from_dir("screenshots/")
        for frame in vx.extract():
            ...

        vx = VideoExtractor.from_screenshot()  # 实时截屏
        frame = vx.capture_once()
    """

    def __init__(self, source: str = "dir", path: str = "",
                 interval: float = 1.0, max_frames: int = 100,
                 resize: tuple[int, int] | None = None):
        self.source = source   # "video" | "dir" | "screen"
        self.path = path
        self.interval = interval  # 视频抽帧间隔(秒) 或目录读取间隔
        self.max_frames = max_frames
        self.resize = resize      # (width, height) 或 None
        self._frame_idx = 0
        self._files: list[Path] = []
        self._cap = None          # cv2.VideoCapture（如果用 OpenCV）

    @classmethod
    def from_video(cls, path: str, interval: float = 1.0, **kw) -> "VideoExtractor":
        return cls(source="video", path=path, interval=interval, **kw)

    @classmethod
    def from_dir(cls, path: str, **kw) -> "VideoExtractor":
        return cls(source="dir", path=path, **kw)

    @classmethod
    def from_screenshot(cls, **kw) -> "VideoExtractor":
        return cls(source="screen", **kw)

    def extract(self) -> Iterator[Frame]:
        """迭代产出帧。"""
        if self.source == "video":
            yield from self._extract_from_video()
        elif self.source == "dir":
            yield from self._extract_from_dir()
        elif self.source == "screen":
            yield from self._extract_from_screen()

    def capture_once(self) -> Frame | None:
        """截取一帧（主要用于 screen 模式）。"""
        if self.source == "screen":
            return self._capture_screen(self._frame_idx)
        # 非 screen 模式：取下一帧
        try:
            gen = self.extract()
            return next(gen)
        except StopIteration:
            return None

    # ───────────── 视频文件抽帧 ─────────────

    def _extract_from_video(self) -> Iterator[Frame]:
        """从视频文件按间隔抽帧。优先 OpenCV，退回 ffmpeg。"""
        vpath = Path(self.path)
        if not vpath.exists():
            logger.error(f"[VideoExtractor] 视频文件不存在: {vpath}")
            return

        # 尝试 OpenCV
        try:
            yield from self._extract_with_opencv(vpath)
            return
        except ImportError:
            logger.info("[VideoExtractor] OpenCV 不可用，尝试 ffmpeg")
        except Exception as e:
            logger.warning(f"[VideoExtractor] OpenCV 抽帧失败: {e}，尝试 ffmpeg")

        # 退回 ffmpeg
        yield from self._extract_with_ffmpeg(vpath)

    def _extract_with_opencv(self, vpath: Path) -> Iterator[Frame]:
        import cv2
        cap = cv2.VideoCapture(str(vpath))
        if not cap.isOpened():
            raise RuntimeError(f"无法打开视频: {vpath}")
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        frame_step = max(1, int(fps * self.interval))
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        max_n = min(self.max_frames, total // frame_step if total > 0 else self.max_frames)

        idx = 0
        count = 0
        while count < max_n:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ret, frame_img = cap.read()
            if not ret:
                break
            if self.resize:
                frame_img = cv2.resize(frame_img, self.resize)
            # 编码为 PNG 字节
            ok, buf = cv2.imencode(".png", frame_img)
            if not ok:
                idx += frame_step
                continue
            yield Frame(
                index=count,
                timestamp=idx / fps,
                image_bytes=buf.tobytes(),
                width=frame_img.shape[1],
                height=frame_img.shape[0],
                source=str(vpath),
            )
            count += 1
            idx += frame_step
        cap.release()

    def _extract_with_ffmpeg(self, vpath: Path) -> Iterator[Frame]:
        """用 ffmpeg 抽帧到临时目录再读取。"""
        import tempfile
        tmpdir = tempfile.mkdtemp(prefix="simagent_frames_")
        try:
            cmd = [
                "ffmpeg", "-i", str(vpath),
                "-vf", f"fps=1/{self.interval}",
                "-frames:v", str(self.max_frames),
                "-f", "image2",
                f"{tmpdir}/frame_%04d.png",
            ]
            if self.resize:
                w, h = self.resize
                cmd[4] = f"fps=1/{self.interval},scale={w}:{h}"
            r = subprocess.run(cmd, capture_output=True, timeout=60)
            if r.returncode != 0:
                logger.error(f"[VideoExtractor] ffmpeg 失败: {r.stderr.decode()[:200]}")
                return
            for i, fp in enumerate(sorted(Path(tmpdir).glob("*.png"))):
                yield Frame(
                    index=i,
                    timestamp=i * self.interval,
                    image_path=str(fp),
                    source=str(vpath),
                )
        finally:
            # 清理临时文件
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)

    # ───────────── 截图目录 ─────────────

    def _extract_from_dir(self) -> Iterator[Frame]:
        """从目录中按文件名排序读取图片。"""
        d = Path(self.path)
        if not d.exists() or not d.is_dir():
            logger.error(f"[VideoExtractor] 截图目录不存在: {d}")
            return
        exts = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}
        files = sorted(f for f in d.iterdir() if f.suffix.lower() in exts)
        for i, fp in enumerate(files[:self.max_frames]):
            yield Frame(
                index=i,
                timestamp=float(i),
                image_path=str(fp),
                source=str(d),
            )

    # ───────────── 实时截屏 ─────────────

    def _extract_from_screen(self) -> Iterator[Frame]:
        """持续截屏。"""
        for i in range(self.max_frames):
            frame = self._capture_screen(i)
            if frame:
                yield frame
            time.sleep(self.interval)

    def _capture_screen(self, idx: int) -> Frame | None:
        """截取一帧屏幕画面。"""
        try:
            from PIL import ImageGrab
        except ImportError:
            logger.error("[VideoExtractor] Pillow 不可用，无法截屏")
            return None
        img = ImageGrab.grab()
        if self.resize:
            img = img.resize(self.resize)
        import io
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return Frame(
            index=idx,
            timestamp=time.time(),
            image_bytes=buf.getvalue(),
            width=img.width,
            height=img.height,
            source="screen",
        )

    def available(self) -> bool:
        """检查提取器是否可用（依赖是否安装）。"""
        if self.source == "video":
            try:
                import cv2
                return True
            except ImportError:
                # 检查 ffmpeg
                r = subprocess.run(["ffmpeg", "-version"], capture_output=True, timeout=5)
                return r.returncode == 0
        elif self.source == "dir":
            return Path(self.path).exists() if self.path else False
        elif self.source == "screen":
            try:
                from PIL import ImageGrab
                return True
            except ImportError:
                return False
        return False
