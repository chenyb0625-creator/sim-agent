"""
统一入口 — 用 adapter + fallback LLM 跑任意平台。

用法：
  python run.py --platform agentank --mock
  python run.py --platform cfield --mock
  python run.py --platform werewolf --mock
  python run.py --platform agentank --backend 671b  (真实后端)
  python run.py --list  (列出所有已注册平台)

  # Phase G：视频+日志多模态观测模式（不绑定特定比赛平台）
  python run.py --source log:match.log --source video:match.mp4
  python run.py --source log:state.jsonl --source dir:frames/
  python run.py --source screen --source log:live.log
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from core.llm_client import (
    make_client, make_fallback_client, make_default_client,
    FallbackClient, LLMClient, BackendConfig,
)
from core.state_briefer import StateBriefer
from core.strategist import Strategist
from core.code_writer import CodeWriter
from core.runner import Runner, RunnerConfig
from core.replay_learner import ReplayLearner
from core.opponent_model import OpponentModel
from core.registry import registry

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("run")


def _load_tsinghua_token(args) -> str:
    """解析清华 madmodel token 的优先级：
    1. 命令行 --api-key
    2. config/models.yaml 的 tsinghua_token（gitignore，不在源码里硬编码）
    不再把 token 写死在源码中。
    """
    if args.api_key:
        return args.api_key
    cfg_path = ROOT / "config" / "models.yaml"
    try:
        import yaml
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        tok = cfg.get("tsinghua_token", "")
        if tok:
            return tok
    except Exception as e:
        logger.warning(f"读取 {cfg_path} 的 tsinghua_token 失败: {e}")
    return ""


def build_llm_client(args) -> LLMClient | FallbackClient:
    """根据参数构建 LLM 客户端。"""
    token = _load_tsinghua_token(args)

    if args.backend == "fallback":
        # 默认 fallback 链：671B → 32B → ollama
        return FallbackClient([
            BackendConfig(name="tsinghua_671b",
                base_url="https://madmodel.cs.tsinghua.edu.cn/v1", api_key=token,
                model="DeepSeek-R1-671B", temperature=0.6, top_p=0.9,
                repetition_penalty=1.2, max_tokens=8192, timeout=300, force_stream=True),
            BackendConfig(name="tsinghua_32b",
                base_url="https://madmodel.cs.tsinghua.edu.cn/v1", api_key=token,
                model="DeepSeek-R1-Distill-32B", temperature=0.6, top_p=0.9,
                repetition_penalty=1.2, max_tokens=8192, timeout=300, force_stream=True),
            BackendConfig(name="ollama",
                base_url="http://127.0.0.1:11435/v1", api_key="ollama",
                model="qwen3-uncensored:14b", temperature=0.9, top_p=0.9,
                repetition_penalty=1.2, max_tokens=4096, timeout=180, use_options=True),
        ])
    elif args.backend == "671b":
        return make_client("tsinghua_madmodel_671b", api_key=token)
    elif args.backend == "32b":
        return make_client("tsinghua_madmodel_32b", api_key=token)
    elif args.backend == "ollama":
        return make_client("ollama_local")
    else:
        raise ValueError(f"未知 backend: {args.backend}")


def run(args):
    # ── 1. 检查平台 ──
    # --source 模式：自动切换到 video_log adapter
    if args.source:
        args.platform = "video_log"
        logger.info(f"[video_log] 多模态观测模式: sources={args.source}")

    if not registry.is_registered(args.platform):
        logger.error(f"平台 '{args.platform}' 未注册。可用: {registry.list_platforms()}")
        sys.exit(1)

    # ── 2. 构建 adapter ──
    platform_config = {
        "api_base": args.api_base or "",
        "token": args.platform_token or "",
        "my_tank_id": args.my_id or "my_tank",
        "my_id": args.my_id or "player_1",
        "mock": args.mock,
    }

    # video_log 模式：注入 source 配置
    if args.platform == "video_log":
        sources = args.source or []
        log_src = ""
        video_src = ""
        screen_cap = False
        for s in sources:
            if s.startswith("log:"):
                log_src = s[4:]
            elif s.startswith("video:"):
                video_src = s[6:]
            elif s.startswith("dir:"):
                video_src = s[4:]
            elif s == "screen":
                screen_cap = True
        platform_config.update({
            "log_source": log_src,
            "video_source": video_src,
            "screen_capture": screen_cap,
            "frame_interval": args.frame_interval,
        })
        # video_log 默认 mock（不提交到真实平台）
        if not sources:
            platform_config["mock"] = True
    adapter = registry.create(args.platform, platform_config)
    meta = adapter.meta
    logger.info(f"平台: {meta.name} | 领域: {meta.domain} | 语言: {meta.language} | mock={meta.mock}")

    # ── 3. 构建 LLM ──
    client = build_llm_client(args)
    if isinstance(client, FallbackClient):
        names = [c.backend.name for c in client.clients]
        logger.info(f"LLM: fallback 链 {names}")
    else:
        logger.info(f"LLM: {client.backend.name} model={client.backend.model}")

    # ── 4. 构建核心组件 ──
    collector = adapter.create_collector()
    submitter = adapter.create_submitter(snapshot_dir=ROOT / "runtime" / "snapshots")
    opponent_model = OpponentModel()  # Phase F：跨 tick 对手行为统计
    enable_vision = args.platform == "video_log"  # Phase G：video_log 模式启用多模态
    briefer = StateBriefer(max_events=5, spatial_renderer=adapter.spatial_renderer,
                           opponent_model=opponent_model, enable_vision=enable_vision)
    strategist = Strategist(client, domain=meta.domain, safe_policy=adapter.safe_tactic)
    code_writer = CodeWriter(client, language=meta.language, api_docs=meta.api_docs)
    learner = ReplayLearner(client, experience_db=ROOT / "runtime" / "experience.jsonl")

    # ── 5. 注入历史经验 ──
    lessons = learner.load_lessons(meta.name)
    if lessons:
        logger.info(f"加载历史经验 {len(lessons)} 条")
        strategist.knowledge += "\n\n== 历史经验 ==\n" + "\n".join(f"- {l}" for l in lessons)

    # ── 6. 跑主循环 ──
    config = RunnerConfig(
        tick_interval=meta.tick_interval,
        decide_interval=meta.decide_interval,
        max_ticks=args.max_ticks,
        enable_code_gen=not args.no_codegen,
        enable_submit=args.mock or bool(args.platform_token),
    )
    adapter.customize_runner_config(config)

    runner = Runner(
        collector=collector, briefer=briefer, strategist=strategist,
        code_writer=code_writer, submitter=submitter, learner=learner,
        submit_fn=adapter.create_submit_fn(submitter), config=config,
        opponent_model=opponent_model,
    )

    logger.info(f"=== sim-agent 启动 [{meta.name}] ===")
    record = asyncio.run(runner.run())

    logger.info(f"=== 比赛结束 | 结果: {record.result} | 比分: {record.score} | "
                f"时长: {record.duration:.1f}s | ticks: {len(record.timeline)} ===")

    # ── 7. 赛后复盘 ──
    try:
        review = learner.review(record)
        logger.info(f"=== 复盘 ===")
        logger.info(f"总评: {review.get('verdict', '?')}")
        for l in review.get("lessons", []):
            logger.info(f"  经验: {l}")
    except Exception as e:
        logger.warning(f"复盘失败（不影响比赛）: {e}")


def main():
    p = argparse.ArgumentParser(description="sim-agent — 仿真比赛实时 Agent")
    p.add_argument("--platform", default="agentank", help="比赛平台名")
    p.add_argument("--list", action="store_true", help="列出所有已注册平台")
    p.add_argument("--backend", default="fallback",
                   choices=["fallback", "671b", "32b", "ollama"],
                   help="LLM 后端 (fallback=671B→32B→ollama 自动切换)")
    p.add_argument("--mock", action="store_true", default=True,
                   help="mock 模式（不连真实平台）")
    p.add_argument("--no-mock", dest="mock", action="store_false",
                   help="关闭 mock，连真实平台")
    p.add_argument("--api-base", default="", help="平台 API 地址")
    p.add_argument("--platform-token", default="", help="平台 token")
    p.add_argument("--api-key", default="", help="LLM API key (默认读 config/models.yaml 的 tsinghua_token)")
    p.add_argument("--my-id", default="", help="我的 ID")
    p.add_argument("--max-ticks", type=int, default=20, help="最大 tick 数")
    p.add_argument("--no-codegen", action="store_true", help="只推理不生成代码")
    p.add_argument("--source", action="append", default=None,
                   help="多模态观测来源（可多次指定）：log:<path> | video:<path> | dir:<path> | screen")
    p.add_argument("--frame-interval", type=float, default=1.0,
                   help="视频抽帧间隔(秒)（仅 --source 模式）")
    args = p.parse_args()

    if args.list:
        print("已注册平台:")
        for name in registry.list_platforms():
            print(f"  - {name}")
        return

    run(args)


if __name__ == "__main__":
    main()
