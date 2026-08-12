"""
Phase G 测试 — 多模态观测：视频帧提取 + 日志解析 + video_log adapter + vision brief。

覆盖：
  Message 多模态：
    - 纯文本消息保持原样
    - 带图片的消息序列化为 content parts
    - 文件路径自动编码为 data URI
  VideoExtractor：
    - 从截图目录提取帧
    - 帧序号/路径正确
  LogParser：
    - JSON 格式解析
    - key=value 格式解析
    - agentank 风格 dict 解析
    - 兜底解析
  VideoLogAdapter：
    - mock 模式端到端
    - brief 含 FRAME 段
    - brief 含结构化状态
  Runner 集成：
    - video_log adapter 能跑通主循环
    - _extract_frame_images 正确提取
"""

import sys
import asyncio
import tempfile
import json
import struct
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.llm_client import Message, LLMClient, LLMResponse, BackendConfig
from core.state_briefer import StateBriefer
from core.strategist import Strategist
from core.code_writer import CodeWriter
from core.runner import Runner, RunnerConfig
from core.replay_learner import ReplayLearner
from core.state_collector import GameState, Entity
from core.video_extractor import VideoExtractor, Frame
from core.log_parser import LogParser
from core.opponent_model import OpponentModel
import adapters  # 触发注册
from core.registry import registry


# ───────────── Mock 基础设施 ─────────────

class MockLLMClient(LLMClient):
    def __init__(self):
        self.backend = BackendConfig(name="mock", base_url="", model="mock")
        self.call_count = 0
        self.last_images = None

    def chat(self, messages, *, stream=False, temperature=None, max_tokens=None, retries=1):
        self.call_count += 1
        # 记录是否传了图片
        for m in messages:
            if hasattr(m, "images") and m.images:
                self.last_images = m.images
                break
        return LLMResponse(
            text='{"intent":"engage","target":"enemy","urgency":0.7,"risk":0.3,"reason":"test"}',
            backend="mock",
        )


def make_png_bytes(width=4, height=4, r=255, g=0, b=0):
    """生成一个最小 PNG。"""
    sig = b'\x89PNG\r\n\x1a\n'
    def chunk(t, d):
        return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xffffffff)
    ihdr = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    raw = b''
    for _ in range(height):
        raw += b'\x00' + bytes([r, g, b]) * width
    idat = zlib.compress(raw)
    return sig + chunk(b'IHDR', ihdr) + chunk(b'IDAT', idat) + chunk(b'IEND', b'')


def gs(tick, my_id="me", score=None, entities=None, events=None, phase="running"):
    return GameState(tick=tick, my_id=my_id, score=score or {},
                     entities=entities or [], events=events or [], phase=phase)


# ───────────── Message 多模态测试 ─────────────

def test_message_plain_text():
    m = Message("user", "hello")
    d = m.to_dict()
    assert d["content"] == "hello"
    assert d["role"] == "user"


def test_message_with_image_file():
    """文件路径 → data URI"""
    png = make_png_bytes()
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False, mode="wb") as f:
        f.write(png)
        path = f.name
    try:
        m = Message("user", "看这帧", images=[path])
        d = m.to_dict()
        assert isinstance(d["content"], list)
        assert len(d["content"]) == 2  # text + image
        assert d["content"][0]["type"] == "text"
        assert d["content"][1]["type"] == "image_url"
        url = d["content"][1]["image_url"]["url"]
        assert url.startswith("data:image/png;base64,")
    finally:
        Path(path).unlink(missing_ok=True)


def test_message_with_base64_bytes():
    """base64 bytes → data URI"""
    png = make_png_bytes()
    m = Message("user", "分析", images=[("base64", png)])
    d = m.to_dict()
    assert len(d["content"]) == 2
    assert d["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_message_with_url():
    """远程 URL 直接传递"""
    m = Message("user", "看", images=[("url", "https://example.com/img.png")])
    d = m.to_dict()
    assert d["content"][1]["image_url"]["url"] == "https://example.com/img.png"


# ───────────── VideoExtractor 测试 ─────────────

def test_video_extractor_from_dir():
    """从截图目录提取帧"""
    tmpdir = tempfile.mkdtemp(prefix="test_frames_")
    try:
        for i in range(5):
            (Path(tmpdir) / f"frame_{i:03d}.png").write_bytes(make_png_bytes())
        vx = VideoExtractor.from_dir(tmpdir, max_frames=10)
        frames = list(vx.extract())
        assert len(frames) == 5
        assert frames[0].index == 0
        assert frames[4].index == 4
        assert Path(frames[0].image_path).exists()
    finally:
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_video_extractor_available():
    """from_dir 可用性检查"""
    tmpdir = tempfile.mkdtemp(prefix="test_avail_")
    try:
        vx = VideoExtractor.from_dir(tmpdir)
        assert vx.available() is True
        vx2 = VideoExtractor.from_dir("/nonexistent/path")
        assert vx2.available() is False
    finally:
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)


# ───────────── LogParser 测试 ─────────────

def test_log_parser_json():
    """JSON 格式日志解析"""
    parser = LogParser()
    raw = json.dumps({
        "tick": 5,
        "my_id": "player1",
        "score": {"player1": 10, "player2": 7},
        "entities": [
            {"id": "player1", "kind": "self", "hp": 80, "x": 3, "y": 4},
            {"id": "enemy1", "kind": "enemy", "hp": 50, "x": 10, "y": 12},
        ],
        "events": ["hit by enemy1"],
    })
    result = parser.parse(raw, tick=5)
    assert result.mode == "structured"
    assert result.state.tick == 5
    assert result.state.my_id == "player1"
    assert result.state.score["player1"] == 10
    assert len(result.state.entities) == 2
    me = result.state.my_entity()
    assert me.hp == 80 and me.pos == (3.0, 4.0)


def test_log_parser_agentank_style():
    """agentank 风格 dict 解析"""
    parser = LogParser(my_id="my_tank")
    raw = {
        "tick": 3,
        "myTank": {"id": "my_tank", "hp": 90, "x": 10, "y": 5, "ammo": 3},
        "enemies": [{"id": "e1", "hp": 60, "x": 15, "y": 8}],
        "resources": [{"type": "star", "x": 18, "y": 10}],
        "events": ["tick"],
        "score": {"my_tank": 5, "e1": 0},
    }
    result = parser.parse(raw, tick=3)
    assert result.mode == "structured"
    assert len(result.state.entities) == 3  # self + enemy + resource
    me = result.state.my_entity()
    assert me is not None and me.hp == 90
    assert me.extra.get("ammo") == 3


def test_log_parser_keyval():
    """key=value 格式解析"""
    parser = LogParser()
    raw = "tick=10 hp=80 x=5 y=3 score_me=10 score_enemy=5 events=hit|pickup"
    result = parser.parse(raw, tick=10)
    assert result.mode == "regex"
    assert result.state.tick == 10
    assert result.state.score.get("me") == 10
    me = result.state.my_entity()
    assert me.hp == 80 and me.pos == (5.0, 3.0)
    assert "hit" in result.state.events


def test_log_parser_fallback():
    """无法解析时兜底"""
    parser = LogParser()
    result = parser.parse("完全无法理解的随机文本", tick=1)
    assert result.mode == "fallback"
    assert result.confidence < 0.5
    assert result.state.tick == 1


def test_log_parser_incremental():
    """增量解析"""
    tmpfile = tempfile.NamedTemporaryFile(
        mode="w", suffix=".jsonl", delete=False, encoding="utf-8"
    )
    tmpfile.write('{"tick": 1, "score": {"me": 1}}\n')
    tmpfile.write('{"tick": 2, "score": {"me": 2}}\n')
    tmpfile.close()
    try:
        parser = LogParser()
        results = parser.parse_incremental(tmpfile.name)
        assert len(results) == 2
        assert results[0].state.tick == 1
        assert results[1].state.tick == 2
        # 再调一次，应该没有新行
        results2 = parser.parse_incremental(tmpfile.name)
        assert len(results2) == 0
        # 追加一行
        with open(tmpfile.name, "a", encoding="utf-8") as f:
            f.write('{"tick": 3, "score": {"me": 3}}\n')
        results3 = parser.parse_incremental(tmpfile.name)
        assert len(results3) == 1
        assert results3[0].state.tick == 3
    finally:
        Path(tmpfile.name).unlink(missing_ok=True)


# ───────────── StateBriefer vision 测试 ─────────────

def test_briefer_frame_annotation():
    """brief 在有帧时标注 FRAME"""
    briefer = StateBriefer(enable_vision=True)
    frame = Frame(index=5, timestamp=1.0, image_path="/tmp/fake.png",
                  width=800, height=600)
    state = gs(5, entities=[Entity(id="me", kind="self", pos=(1, 1), hp=80)])
    state.raw = {"frame": frame}
    brief = briefer.brief(state)
    assert "FRAME" in brief
    assert "800x600" in brief


def test_briefer_no_frame_when_vision_off():
    """enable_vision=False 时 brief 不含 FRAME"""
    briefer = StateBriefer(enable_vision=False)
    frame = Frame(index=5, image_path="/tmp/fake.png")
    state = gs(5, entities=[Entity(id="me", kind="self", pos=(1, 1), hp=80)])
    state.raw = {"frame": frame}
    brief = briefer.brief(state)
    assert "FRAME" not in brief


# ───────────── VideoLogAdapter 集成测试 ─────────────

def test_video_log_adapter_registered():
    assert "video_log" in registry.list_platforms()


def test_video_log_adapter_mock():
    """mock 模式端到端"""
    from adapters.video_log_adapter import VideoLogAdapter
    adapter = VideoLogAdapter({"mock": True})
    collector = adapter.create_collector()
    state = collector.collect()
    assert state.tick == 1
    assert len(state.entities) >= 1
    # 第二次
    state2 = collector.collect()
    assert state2.tick == 2


def test_runner_with_video_log_mock():
    """Runner 集成：video_log adapter mock 模式"""
    from adapters.video_log_adapter import VideoLogAdapter
    adapter = VideoLogAdapter({"mock": True})
    meta = adapter.meta

    client = MockLLMClient()
    collector = adapter.create_collector()
    submitter = adapter.create_submitter(snapshot_dir=ROOT / "runtime" / "snapshots")
    om = OpponentModel()
    briefer = StateBriefer(enable_vision=True, opponent_model=om)
    strategist = Strategist(client, domain="generic", safe_policy=adapter.safe_tactic)
    code_writer = CodeWriter(client, language="python")
    learner = ReplayLearner(client, experience_db=ROOT / "runtime" / "test_g_exp.jsonl")

    config = RunnerConfig(tick_interval=0.01, decide_interval=1, max_ticks=5,
                          enable_code_gen=False, enable_submit=False)
    runner = Runner(collector=collector, briefer=briefer, strategist=strategist,
                    code_writer=code_writer, learner=learner, config=config,
                    opponent_model=om)

    record = asyncio.run(runner.run())

    assert len(record.timeline) > 0
    # mock 模式没有真实帧（raw 是 dict 不是 Frame 对象），所以 FRAME 不一定出现
    # 但 brief 结构应正常
    for rec in record.timeline:
        assert "brief" in rec
        assert "T=" in rec["brief"]


def test_runner_extract_frame_images():
    """_extract_frame_images 正确提取帧图片"""
    from adapters.video_log_adapter import VideoLogAdapter
    adapter = VideoLogAdapter({"mock": True})
    client = MockLLMClient()
    collector = adapter.create_collector()
    strategist = Strategist(client, domain="generic")
    code_writer = CodeWriter(client, language="python")
    learner = ReplayLearner(client, experience_db=ROOT / "runtime" / "test_g_exp2.jsonl")
    config = RunnerConfig(tick_interval=0.01, decide_interval=1, max_ticks=3,
                          enable_code_gen=False, enable_submit=False)
    runner = Runner(collector=collector, briefer=StateBriefer(),
                    strategist=strategist, code_writer=code_writer,
                    learner=learner, config=config)

    # 测试无帧时返回 None
    state = gs(0, entities=[Entity(id="me", kind="self", pos=(1, 1), hp=100)])
    state.raw = None
    assert runner._extract_frame_images(state) is None

    # 测试有帧（bytes）时返回 base64 格式
    png = make_png_bytes()
    frame = Frame(index=0, image_bytes=png, width=4, height=4)
    state.raw = {"frame": frame}
    images = runner._extract_frame_images(state)
    assert images is not None
    assert len(images) == 1
    assert images[0][0] == "base64"

    # 测试有帧（path）时返回路径
    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False, mode="wb")
    tmp.write(png); tmp.close()
    try:
        frame2 = Frame(index=0, image_path=tmp.name)
        state.raw = {"frame": frame2}
        images2 = runner._extract_frame_images(state)
        assert images2 is not None
        assert images2[0] == tmp.name
    finally:
        Path(tmp.name).unlink(missing_ok=True)


# ───────────── main ─────────────

def main():
    tests = [
        test_message_plain_text, test_message_with_image_file,
        test_message_with_base64_bytes, test_message_with_url,
        test_video_extractor_from_dir, test_video_extractor_available,
        test_log_parser_json, test_log_parser_agentank_style,
        test_log_parser_keyval, test_log_parser_fallback,
        test_log_parser_incremental,
        test_briefer_frame_annotation, test_briefer_no_frame_when_vision_off,
        test_video_log_adapter_registered, test_video_log_adapter_mock,
        test_runner_with_video_log_mock, test_runner_extract_frame_images,
    ]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"[PASS] {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"[FAIL] {t.__name__}: {e}")
        except Exception as e:
            failed += 1
            print(f"[ERR ] {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n=== Phase G 测试: {len(tests)-failed}/{len(tests)} 通过 ===")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
