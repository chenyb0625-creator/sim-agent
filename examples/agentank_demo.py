"""
AgenTank demo — 端到端可跑的演示。

用 mock 数据模拟 AgenTank 比赛，展示 sim-agent 完整闭环：
  采集状态 → 压缩简报 → 战术推理 → 生成代码 → 校验 → 快照 → (mock 提交)

运行：
  cd sim-agent
  python examples/agentank_demo.py

或带真实后端（需先建 SSH 隧道或配置 API key）：
  python examples/agentank_demo.py --backend tsinghua_madmodel
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

# 让包内 import 在直接运行时也能工作
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.llm_client import make_client, make_backend
from core.state_briefer import StateBriefer
from core.strategist import Strategist
from core.code_writer import CodeWriter
from core.runner import Runner, RunnerConfig
from core.replay_learner import ReplayLearner
from adapters.agentank import (
    AgenTankCollector,
    AgenTankSubmitter,
    AGENTANK_API_DOCS,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("demo")


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--backend", default="tsinghua_madmodel",
                   choices=["tsinghua_madmodel", "ollama_local", "openai_compat"],
                   help="LLM 后端")
    p.add_argument("--mock", action="store_true", default=True,
                   help="用 mock 数据（不连真实平台）")
    p.add_argument("--no-codegen", action="store_true",
                   help="只推理不生成代码")
    p.add_argument("--max-ticks", type=int, default=20,
                   help="最大 tick 数（mock 模式建议 20）")
    return p.parse_args()


def main():
    args = parse_args()

    # ── 1. 搭 LLM 客户端 ──
    #   清华 madmodel：直接用配置
    #   ollama_local：需先在另一个终端跑 ssh -L 11435:localhost:11434 cyber
    if args.backend == "openai_compat":
        logger.error("openai_compat 需在 config/models.yaml 中配置 base_url/api_key/model")
        sys.exit(1)

    try:
        client = make_client(args.backend)
        logger.info(f"LLM 后端: {args.backend} model={client.backend.model}")
    except Exception as e:
        logger.error(f"创建 LLM 客户端失败: {e}")
        sys.exit(1)

    # ── 2. 搭 adapter（mock 模式不连真实平台）──
    collector = AgenTankCollector(
        api_base="https://agentank.ai/api",
        token="demo-token",
        my_tank_id="my_tank",
        mock=args.mock,
    )
    submitter = AgenTankSubmitter(
        api_base="https://agentank.ai/api",
        token="demo-token",
        mock=args.mock,
        snapshot_dir=ROOT / "runtime" / "snapshots",
    )

    # ── 3. 搭大脑 ──
    briefer = StateBriefer(max_events=5)
    strategist = Strategist(client, domain="agentank")
    code_writer = CodeWriter(
        client,
        language="javascript",
        template="",
        api_docs=AGENTANK_API_DOCS,
    )
    learner = ReplayLearner(
        client,
        experience_db=ROOT / "runtime" / "experience.jsonl",
    )

    # ── 4. 注入历史经验 ──
    lessons = learner.load_lessons("agentank")
    if lessons:
        logger.info(f"加载历史经验 {len(lessons)} 条")
        strategist.knowledge += "\n\n== 历史经验 ==\n" + "\n".join(f"- {l}" for l in lessons)

    # ── 5. 跑主循环 ──
    config = RunnerConfig(
        tick_interval=0.5,        # mock 模式快一点
        decide_interval=5,
        max_ticks=args.max_ticks,
        enable_code_gen=not args.no_codegen,
        enable_submit=args.mock,  # mock 模式允许提交（反正不真连）
    )

    runner = Runner(
        collector=collector,
        briefer=briefer,
        strategist=strategist,
        code_writer=code_writer,
        submitter=submitter,
        learner=learner,
        submit_fn=submitter.submit,
        config=config,
    )

    logger.info("=== sim-agent 启动 ===")
    record = runner.run()

    logger.info(f"=== 比赛结束 | 结果: {record.result} | 比分: {record.score} | "
                f"时长: {record.duration:.1f}s | tick数: {len(record.timeline)} ===")

    # ── 6. 赛后复盘 ──
    try:
        review = learner.review(record)
        logger.info(f"=== 复盘 ===")
        logger.info(f"总评: {review.get('verdict', '?')}")
        for l in review.get("lessons", []):
            logger.info(f"  经验: {l}")
    except Exception as e:
        logger.warning(f"复盘失败（不影响比赛）: {e}")

    # 打印快照列表
    snaps = list((ROOT / "runtime" / "snapshots").glob("*.js"))
    if snaps:
        logger.info(f"=== 代码快照 ({len(snaps)} 个) ===")
        for s in sorted(snaps):
            logger.info(f"  {s.name}")


if __name__ == "__main__":
    main()
