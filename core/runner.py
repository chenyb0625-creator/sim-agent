"""
主循环 — sim-agent 的心脏（P0.1 / P0.2 异步重构版）。

三大逻辑任务（遵循 AGENTS.md §6）：
  1. collector_loop  持续采集状态 → 生成不可变 StateSnapshot → 更新 StateStore
  2. decision_loop   固定间隔 / 关键事件触发时，调 LLM 推理战术 + 生成代码改动
  3. eval_loop       提交前做 stale 检查；过期则丢弃不提交并触发重规划

关键设计：
  - 采集与 LLM 推理解耦：collector_loop 永不等待 LLM。
  - 阻塞调用（collect / LLM / submit）一律用 asyncio.to_thread 包裹。
  - 每个决策绑定 source_snapshot_id，提交前校验新鲜度。
  - 不引入重型消息队列，只用 asyncio.Queue（轻量）。
"""

from __future__ import annotations

import asyncio
import logging
import time
import statistics
from dataclasses import dataclass, field
from typing import Callable

from .state_collector import StateCollector, GameState
from .state_briefer import StateBriefer
from .strategist import Strategist, Tactic
from .code_writer import CodeWriter, CodeChange
from .patch import PatchExecutor, PatchPlan
from .versioning import VersionManager
from .submitter import Submitter, SubmitResult
from .opponent_model import OpponentModel
from .replay_learner import ReplayLearner, ReplayRecord
from .snapshot import (
    StateSnapshot, StateStore, make_snapshot, is_critical_event,
)

logger = logging.getLogger(__name__)


@dataclass
class RunnerConfig:
    tick_interval: float = 1.0       # 采集间隔(秒)
    decide_interval: int = 5         # 每 N tick 决策一次
    hp_delta_threshold: float = 15.0 # HP 剧变触发立即决策
    score_delta_threshold: int = 1   # 比分变化触发
    max_ticks: int = 10000           # 安全上限
    enable_code_gen: bool = True     # 是否启用代码生成
    enable_submit: bool = True       # 是否真提交
    max_decision_age: float = 8.0    # 决策最大存活时间(秒)，超时视为 stale
    history_size: int = 500          # StateStore 环形历史长度
    max_events: int = 5              # 快照保留事件数
    evaluation_window: int = 5       # P0.5 软回归评估窗口（tick 数）
    soft_regression_tolerance: float = 0.1  # 软回归容忍阈值（带噪声）


@dataclass
class Decision:
    """一次决策（绑定产生它的快照）。"""
    snapshot_id: str
    snapshot: StateSnapshot
    tactic: Tactic
    change: CodeChange | None
    created_at: float
    status: str = "pending"          # pending|submitted|stale|rejected|accepted


class Runner:
    """异步主循环编排器。

    用 asyncio.run(runner.run()) 或直接 await run()。
    """

    def __init__(
        self,
        collector: StateCollector,
        briefer: StateBriefer,
        strategist: Strategist,
        code_writer: CodeWriter | None = None,
        submitter: Submitter | None = None,
        learner: ReplayLearner | None = None,
        submit_fn: Callable[[CodeChange], SubmitResult] | None = None,
        config: RunnerConfig | None = None,
        event_detector=None,
        opponent_model=None,
    ):
        self.collector = collector
        self.briefer = briefer
        self.strategist = strategist
        self.code_writer = code_writer
        self.submitter = submitter
        self.learner = learner
        self.submit_fn = submit_fn
        self.config = config or RunnerConfig()
        # 事件检测器（Phase E）：默认用内置 EventDetector
        from .event_detector import EventDetector
        self.event_detector = event_detector or EventDetector()
        # 对手模型（Phase F）：默认用内置 OpponentModel
        self.opponent_model = opponent_model or OpponentModel()

        self.current_code: str = ""
        self.store: StateStore = StateStore(history_size=self.config.history_size)
        self.records: dict[str, dict] = {}      # snapshot_id -> 记录
        self._prev_snap: StateSnapshot | None = None
        self._prev_state = None                 # 上一 tick 的 GameState（供事件 diff）
        self._last_decide_tick: int = -999
        self.patch_executor = PatchExecutor(language=code_writer.language if code_writer else "javascript")
        self.code_lang = code_writer.language if code_writer else "javascript"
        self.version_manager = VersionManager()
        self._pending_eval: list[str] = []     # 待软回归评估的版本 id

        # 指标（AGENTS.md §16）
        self.metrics: dict = {
            "observation_count": 0,
            "decision_count": 0,
            "stale_count": 0,
            "submitted_count": 0,
            "rejected_count": 0,
            "parse_failure_count": 0,
            "patch_deterministic_count": 0,    # P0.4 确定性 patch 次数
            "tactic_source": {},               # P0.3 fallback 来源分布
            "version_count": 0,                # P0.5 版本数
            "rollback_count": 0,               # P0.5 回滚次数
            "decision_latency": [],            # 秒：snapshot -> decision 完成
            "detected_event_count": 0,         # Phase E 结构事件数（kill/death/hit/...）
            "opponent_entities": 0,            # Phase F 已建模实体数
        }

    # ───────────── 公开入口 ─────────────

    def run_sync(self) -> ReplayRecord:
        """同步入口（兼容旧调用）。"""
        return asyncio.run(self.run())

    async def run(self) -> ReplayRecord:
        logger.info(f"[Runner] 启动(异步) | tick_interval={self.config.tick_interval}s "
                    f"decide_interval={self.config.decide_interval} max_decision_age={self.config.max_decision_age}s")
        t0 = time.time()
        self._start_scores: dict = {}

        new_q: asyncio.Queue = asyncio.Queue()
        pending_q: asyncio.Queue = asyncio.Queue()

        collector_task = asyncio.create_task(self._collector_loop(new_q))
        decision_task = asyncio.create_task(self._decision_loop(new_q, pending_q))
        eval_task = asyncio.create_task(self._eval_loop(pending_q))
        monitor_task = asyncio.create_task(self._eval_monitor())

        await collector_task
        # 收尾：依次通知下游协程退出。
        # ⚠️ sentinel 顺序关键：pending_q 的 None 必须在 decision_loop 把剩余决策都
        # 入队之后再放。否则 eval_loop 会先读到 None 直接退出，决策全部丢失 → version_count=0。
        await new_q.put(None)
        await decision_task
        await pending_q.put(None)
        await eval_task
        # 给 monitor 一个评估窗口，把挂起的版本评估完再取消（避免软回归漏判）
        deadline = time.time() + max(1.0, self.config.evaluation_window * self.config.tick_interval * 2)
        while self._pending_eval and time.time() < deadline:
            await asyncio.sleep(self.config.tick_interval)
        monitor_task.cancel()

        duration = time.time() - t0
        final_score = self.store.latest.state.score if self.store.latest else {}
        result = self._judge_result(self._start_scores, final_score)

        timeline = [self.records[k] for k in sorted(self.records, key=lambda k: self.records[k]["tick"])]
        record = ReplayRecord(
            result=result, score=final_score, timeline=timeline,
            duration=duration, competition=self.collector.name,
        )
        record.metrics = self._summarize_metrics()
        return record

    # ───────────── 三协程 ─────────────

    async def _collector_loop(self, new_q: asyncio.Queue) -> None:
        """持续采集，不被 LLM 阻塞。"""
        tick = 0
        while tick < self.config.max_ticks:
            try:
                state = await asyncio.to_thread(self.collector.collect)
            except Exception as e:
                logger.error(f"[collector] tick={tick} 采集失败: {e}")
                await asyncio.sleep(self.config.tick_interval)
                continue

            if state.phase == "ended":
                logger.info(f"[collector] tick={tick} 比赛结束")
                break

            snap = make_snapshot(state, max_events=self.config.max_events)
            self.store.add_snapshot(snap)
            self.metrics["observation_count"] += 1

            # ── 事件检测（Phase E）：对比前后状态，结构性检出事件 ──
            # 不依赖平台是否主动报事件，靠状态 diff 也能抓到 击杀/死亡/受击/低血/比分变化。
            detected: list = []
            if self._prev_state is not None:
                detected = self.event_detector.detect_transitions(self._prev_state, state)
                self.metrics["detected_event_count"] += len(detected)
                # 对手建模（Phase F）：同一对前后状态驱动行为统计
                self.opponent_model.observe(self._prev_state, state)
            self._prev_state = state
            self.metrics["opponent_entities"] = len(self.opponent_model.profiles)

            if not self._start_scores and state.score:
                self._start_scores.update(state.score)

            self.records[snap.snapshot_id] = {
                "tick": snap.tick,
                "snapshot_id": snap.snapshot_id,
                "brief": self.briefer.brief(state),
                "score": dict(state.score),
                "my_hp": snap.state.my_entity().hp if snap.state.my_entity() else 100.0,
                "tactic_intent": "",
                "tactic_target": "",
                "code_changed": False,
                "submitted": False,
                "detected_events": [e.to_dict() for e in detected],  # Phase E 结构事件
                "timestamp": snap.timestamp,
            }

            await new_q.put(snap)
            tick += 1
            await asyncio.sleep(self.config.tick_interval)

    async def _decision_loop(self, new_q: asyncio.Queue, pending_q: asyncio.Queue) -> None:
        """触发式决策：固定间隔 / HP 剧变 / 关键事件。"""
        while True:
            snap = await new_q.get()
            if snap is None:
                break
            if not self.should_decide(snap):
                continue
            try:
                brief = self.briefer.brief(snap.state)
                # Phase G：如果状态里挂了视频帧，提取图片给 Strategist 做多模态推理
                images = self._extract_frame_images(snap.state)
                tactic: Tactic = await asyncio.to_thread(
                    self.strategist.reason,
                    brief, self.current_code, snap.snapshot_id, images,
                )
                # 解析失败计数 + fallback 来源统计（P0.3）
                if tactic.source in ("coerced", "last", "safe", "hold"):
                    self.metrics["parse_failure_count"] += 1
                self.metrics["tactic_source"][tactic.source] = \
                    self.metrics["tactic_source"].get(tactic.source, 0) + 1

                change: CodeChange | None = None
                if self.config.enable_code_gen:
                    # P0.4：优先确定性 patch（参数级/模板级，不调 LLM）
                    plans = [
                        PatchPlan(kind=p.get("kind", "llm"),
                                  payload=p.get("payload", {}), reason=p.get("reason", ""))
                        for p in (tactic.patch_plan or [])
                    ]
                    if plans and self.patch_executor:
                        det = self.patch_executor.apply(plans, self.current_code)
                        if det is not None:
                            change = det
                            self.metrics["patch_deterministic_count"] += 1
                            logger.info(f"[decision] tick={snap.tick} 确定性 patch 应用 (source={tactic.source})")
                    # 否则走 LLM CodeWriter
                    if change is None and self.code_writer:
                        change = await asyncio.to_thread(
                            self.code_writer.generate, tactic, self.current_code, brief,
                        )

                created_at = time.time()
                self.metrics["decision_latency"].append(created_at - snap.timestamp)
                decision = Decision(
                    snapshot_id=snap.snapshot_id, snapshot=snap,
                    tactic=tactic, change=change, created_at=created_at,
                )
                self.metrics["decision_count"] += 1
                await pending_q.put(decision)
                self._last_decide_tick = snap.tick
                self._prev_snap = snap
            except Exception as e:
                logger.error(f"[decision] tick={snap.tick} 决策失败: {e}")

    async def _eval_loop(self, pending_q: asyncio.Queue) -> None:
        """提交前 stale 检查 + 守卫 + 提交。"""
        while True:
            decision = await pending_q.get()
            if decision is None:
                break

            # ── stale 检查：过期则丢弃，不提交 ──
            stale, reason = self.is_stale(decision)
            if stale:
                decision.status = "stale"
                self.metrics["stale_count"] += 1
                logger.warning(f"[eval] tick={decision.snapshot.tick} 决策 stale({reason})，丢弃，触发重规划")
                continue

            # ── 仅推理（无代码改动）或关闭 codegen ──
            if not self.config.enable_code_gen or decision.change is None:
                decision.status = "accepted"
                self._record_tactic(decision)
                continue

            # ── 安全守卫 ──
            ok, msg = self.submitter.guard(decision.change) if self.submitter else (True, "")
            if not ok:
                decision.status = "rejected"
                self.metrics["rejected_count"] += 1
                logger.warning(f"[eval] tick={decision.snapshot.tick} 守卫未过: {msg}")
                continue

            # ── 应用（先暂存旧代码，便于硬失败回退）──
            prev_code = self.current_code
            self.current_code = decision.change.full_code
            self._record_tactic(decision)
            if self.submitter:
                snap_path = self.submitter.snapshot(decision.change, str(decision.tactic.to_dict()))
                logger.info(f"[eval] tick={decision.snapshot.tick} 快照: {snap_path.name}")

            # ── 提交 ──
            submitted_ok = True
            if self.config.enable_submit and self.submit_fn:
                result = await asyncio.to_thread(self.submit_fn, decision.change)
                accepted = result.success and result.accepted
                decision.status = "submitted" if accepted else "rejected"
                if accepted:
                    self.metrics["submitted_count"] += 1
                else:
                    submitted_ok = False
                    self.metrics["rejected_count"] += 1
                logger.info(f"[eval] tick={decision.snapshot.tick} 提交: success={result.success} accepted={result.accepted}")

            if not submitted_ok:
                # 硬失败（提交被拒）：立即回退到上一版本代码，不创建版本
                logger.warning(f"[eval] tick={decision.snapshot.tick} 提交被拒，回退到上一代码")
                self.current_code = prev_code
                await asyncio.to_thread(self._rollback_submit, prev_code)
                continue

            # ── 创建可评估版本（P0.5）──
            # metrics_before 取自"决策产生时的快照"，而非当前 store.latest，
            # 否则在快节奏/延迟处理的场景下会被末态分数污染（见 Phase D 集成测试）。
            my_id = decision.snapshot.state.my_id
            metrics_before = {"score": float(decision.snapshot.state.score.get(my_id, 0.0))}
            version = self.version_manager.create_version(
                parent_version=self.version_manager.active_version or "",
                source_snapshot_id=decision.snapshot_id,
                source_tick=decision.snapshot.tick,
                tactic=decision.tactic,
                patch_summary=decision.change.diff_summary,
                code=decision.change.full_code,
                validation_result="ok",
                metrics_before=metrics_before,
                evaluation_window=self.config.evaluation_window,
            )
            decision.version_id = version.version_id
            self._pending_eval.append(version.version_id)
            self.metrics["version_count"] += 1
            logger.info(f"[eval] tick={decision.snapshot.tick} 版本 {version.version_id} 创建 (待评估)")

    # ───────────── 评估监控（P0.5）─────────────

    async def _eval_monitor(self) -> None:
        """周期性评估待评估版本：用"决策 tick 之后的历史分数窗口"判断软回归。

        关键改进：不再依赖"实时未来分数"（在快节奏/延迟处理时未来分数已不存在，
        或被末态污染），而是直接读取 StateStore 中已记录的、决策 tick 之后的分数窗口。
        这样无论决策是实时处理还是赛后补处理，软回归判定都基于真实观测到的轨迹。
        """
        try:
            while True:
                await asyncio.sleep(self.config.tick_interval)
                if not self._pending_eval:
                    continue
                latest = self.store.latest
                if latest is None:
                    continue
                my_id = latest.state.my_id
                hist = self.store.history()  # 升序
                for vid in list(self._pending_eval):
                    v = self.version_manager.versions.get(vid)
                    if v is None:
                        self._pending_eval.remove(vid)
                        continue
                    # 决策 tick 之后的历史分数（仅取评估窗口内的前 window 个）
                    post = [s for s in hist if s.tick > v.source_tick][: self.config.evaluation_window]
                    scores = [float(s.state.score.get(my_id, 0.0)) for s in post]
                    # 增量补充尚未记录的新样本
                    for sc in scores[len(v.metrics_after):]:
                        self.version_manager.record_metrics(vid, {"score": sc})
                    res = self.version_manager.evaluate_soft(
                        vid, window=self.config.evaluation_window,
                        tolerance=self.config.soft_regression_tolerance,
                    )
                    if res == "accepted":
                        self._pending_eval.remove(vid)
                        logger.info(f"[monitor] 版本 {vid} 评估接受")
                    elif res == "rolled_back":
                        self._pending_eval.remove(vid)
                        self.metrics["rollback_count"] += 1
                        parent_code = (
                            self.version_manager.versions[self.version_manager.active_version].code
                            if self.version_manager.active_version else self.current_code
                        )
                        self.current_code = parent_code
                        self._rollback_submit(parent_code)
                        logger.warning(f"[monitor] 版本 {vid} 软回归，已回滚到父版本")
        except asyncio.CancelledError:
            return

    def _current_score_metrics(self) -> dict:
        """当前分数指标（以 my_id 分数为准）。"""
        latest = self.store.latest
        if latest is None:
            return {"score": 0.0}
        my_id = latest.state.my_id
        return {"score": float(latest.state.score.get(my_id, 0.0))}

    def _rollback_submit(self, code: str) -> None:
        """回滚后重新提交父版本代码（best effort）。"""
        if not (self.config.enable_submit and self.submit_fn):
            return
        change = CodeChange(language=self.code_lang, full_code=code,
                            syntax_ok=True, dry_run_ok=True)
        try:
            self.submit_fn(change)
        except Exception as e:
            logger.warning(f"[rollback] 重新提交父版本失败: {e}")

    # ───────────── 决策触发 ─────────────

    def should_decide(self, snap: StateSnapshot) -> bool:
        """判断是否触发决策。"""
        # 定期
        if snap.tick - self._last_decide_tick >= self.config.decide_interval:
            return True
        # HP 剧变
        if self._prev_snap:
            me_prev = self._prev_snap.state.my_entity()
            me_now = snap.state.my_entity()
            if me_prev and me_now and abs(me_now.hp - me_prev.hp) >= self.config.hp_delta_threshold:
                return True
            # 比分变化
            for k, v in snap.state.score.items():
                if abs(v - self._prev_snap.state.score.get(k, v)) >= self.config.score_delta_threshold:
                    return True
        # 关键事件（双来源：原始事件文本 + 结构状态 diff）
        if any(self.event_detector.is_critical(e) for e in snap.recent_events):
            return True
        rec = self.records.get(snap.snapshot_id)
        if rec and any(ev.get("critical") for ev in rec.get("detected_events", [])):
            return True
        return False

    # ───────────── stale 控制 ─────────────

    def is_stale(self, decision: Decision) -> tuple[bool, str]:
        """提交前判定决策是否已过期（P0.2）。

        1. 决策年龄超过 max_decision_age
        2. 自决策快照后又出现 critical event
        3. tactic.target 指向的实体已消失（前置条件失效）
        """
        now = time.time()
        age = now - decision.created_at
        if age > self.config.max_decision_age:
            return True, f"age>{self.config.max_decision_age:.0f}s"

        latest = self.store.latest
        if latest is None:
            return False, ""

        # 自决策快照后的事件
        later = self.store.events_since(decision.snapshot_id)
        if any(is_critical_event(e) for e in later):
            return True, "critical_event_after"

        # 前置条件：target 实体是否还在
        if decision.tactic.target:
            if not self._target_present(decision, latest.state):
                return True, "target_gone"

        return False, ""

    @staticmethod
    def _target_present(decision: Decision, latest_state: GameState) -> bool:
        """判断 tactic.target 是否仍指向一个可见实体。

        关键：只有当 target 在"决策时的快照"里确实对应某个实体，
        且现在该实体消失，才算 stale。坐标/描述类 target 无法验证，视为有效。
        """
        target = decision.tactic.target.strip()
        if not target:
            return True
        ids_now = {e.id for e in latest_state.entities}
        ids_then = {e.id for e in decision.snapshot.state.entities}

        def matches(ids, t):
            return t in ids or any(eid and (eid == t or eid.startswith(t) or t.startswith(eid)) for eid in ids)

        # target 当时是否指向真实实体？
        if not matches(ids_then, target):
            return True  # 坐标/描述类，无法验证，假定仍有效
        # 是实体引用：现在还在吗？
        return matches(ids_now, target)

    # ───────────── 辅助 ─────────────

    def _extract_frame_images(self, state) -> list | None:
        """从 GameState.raw 中提取视频帧图片（Phase G 多模态）。

        如果状态里没有帧，返回 None（不影响纯文本推理流程）。
        """
        if not state.raw:
            return None
        frame = None
        if isinstance(state.raw, dict):
            frame = state.raw.get("frame")
        if frame is None:
            return None
        # Frame 对象 → Message.images 格式
        if hasattr(frame, "image_bytes") and frame.image_bytes:
            return [("base64", frame.image_bytes)]
        if hasattr(frame, "image_path") and frame.image_path:
            return [frame.image_path]
        return None

    def _record_tactic(self, decision: Decision) -> None:
        rec = self.records.get(decision.snapshot_id)
        if rec is None:
            return
        rec["tactic_intent"] = decision.tactic.intent
        rec["tactic_target"] = decision.tactic.target
        rec["code_changed"] = bool(decision.change and decision.change.syntax_ok)
        rec["submitted"] = decision.status == "submitted"

    def _judge_result(self, start: dict, final: dict) -> str:
        my_id = self.store.latest.state.my_id if self.store.latest else ""
        my_final = final.get(my_id, 0)
        my_start = start.get(my_id, 0)
        others = [v for k, v in final.items() if k != my_id]
        if not others:
            return "draw"
        max_other = max(others)
        if my_final > max_other:
            return "win"
        elif my_final < max_other:
            return "lose"
        return "draw"

    def _summarize_metrics(self) -> dict:
        lat = self.metrics["decision_latency"]
        return {
            "observation_count": self.metrics["observation_count"],
            "decision_count": self.metrics["decision_count"],
            "stale_count": self.metrics["stale_count"],
            "submitted_count": self.metrics["submitted_count"],
            "rejected_count": self.metrics["rejected_count"],
            "parse_failure_count": self.metrics["parse_failure_count"],
            "patch_deterministic_count": self.metrics["patch_deterministic_count"],
            "version_count": self.metrics["version_count"],
            "rollback_count": self.metrics["rollback_count"],
            "detected_event_count": self.metrics["detected_event_count"],
            "opponent_entities": self.metrics["opponent_entities"],
            "tactic_source": self.metrics["tactic_source"],
            "stale_rate": round(self.metrics["stale_count"] / max(1, self.metrics["decision_count"]), 3),
            "decision_latency_p50": round(statistics.median(lat), 3) if lat else 0.0,
            "decision_latency_p95": round(sorted(lat)[int(len(lat) * 0.95) - 1], 3) if len(lat) >= 2 else (lat[0] if lat else 0.0),
        }
