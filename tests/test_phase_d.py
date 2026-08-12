"""
Phase D 测试 — P0.5 StrategyVersion + 自动回滚。

覆盖 AGENTS.md §9 / §15：
  - StrategyVersion 创建（含 parent / metrics / status）
  - 硬失败立即回滚（rollback 返回父版本代码）
  - 软回归在 evaluation window 后判定（带噪声容忍）
  - 软回归未达阈值 → accepted（不误回滚）
  - runner 集成：真实软回归触发回滚（rollback_count >= 1）
"""

import sys
import asyncio
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.llm_client import LLMClient, LLMResponse, Message, BackendConfig
from core.strategist import Strategist, Tactic
from core.code_writer import CodeWriter, CodeChange
from core.runner import Runner, RunnerConfig, Decision
from core.versioning import VersionManager
from core.snapshot import make_snapshot
from core.state_collector import GameState, Entity
from adapters.agentank import AgenTankCollector, AgenTankSubmitter

logging = __import__("logging")
logging.basicConfig(level=logging.ERROR)


class MockLLM(LLMClient):
    def __init__(self):
        self.backend = BackendConfig(name="mock", base_url="", model="mock")
        self.calls = 0
    def chat(self, messages, *, stream=False, temperature=None, max_tokens=None, retries=1):
        self.calls += 1
        if "战术" in messages[0].content:
            return LLMResponse(text='{"intent":"rush_star","target":"star@(18,10)","urgency":0.8,"reason":"ok"}', backend="mock")
        return LLMResponse(text="```javascript\nfunction strategy(s){return {move:{dx:0,dy:0},fire:null,useShield:false};}\n```", backend="mock")


def _tactic(intent="rush"):
    return Tactic(intent=intent, target="x", snapshot_id="snap-1")


def test_version_create():
    print("[test] version 创建 ...")
    vm = VersionManager()
    v1 = vm.create_version(parent_version="", source_snapshot_id="s1", tactic=_tactic(),
                           patch_summary="p1", code="code1", validation_result="ok",
                           metrics_before={"score": 5}, evaluation_window=3)
    assert v1.version_id == "v0001" and v1.status == "candidate"
    assert vm.active_version == "v0001"
    print(f"  {v1.version_id} active={vm.active_version} OK")


def test_hard_rollback():
    print("[test] 硬失败立即回滚 ...")
    vm = VersionManager()
    v1 = vm.create_version(parent_version="", source_snapshot_id="s1", tactic=_tactic(),
                           patch_summary="p1", code="code1", validation_result="ok",
                           metrics_before={"score": 5}, evaluation_window=3)
    v2 = vm.create_version(parent_version=v1.version_id, source_snapshot_id="s2", tactic=_tactic(),
                           patch_summary="p2", code="code2", validation_result="ok",
                           metrics_before={"score": 7}, evaluation_window=3)
    assert vm.active_version == "v0002"
    parent_code = vm.hard_rollback("v0002")
    assert parent_code == "code1", parent_code
    assert vm.versions["v0002"].status == "rolled_back"
    assert vm.active_version == "v0001"
    print(f"  rolled_back v0002 -> active={vm.active_version} OK")


def test_soft_regression_rollback():
    print("[test] 软回归 → 回滚 ...")
    vm = VersionManager()
    v1 = vm.create_version(parent_version="", source_snapshot_id="s1", tactic=_tactic(),
                           patch_summary="p1", code="code1", validation_result="ok",
                           metrics_before={"score": 10}, evaluation_window=3)
    v2 = vm.create_version(parent_version=v1.version_id, source_snapshot_id="s2", tactic=_tactic(),
                           patch_summary="p2", code="code2", validation_result="ok",
                           metrics_before={"score": 10}, evaluation_window=3)
    # 采样：分数持续下降，超过窗口
    for sc in [9, 8, 6]:
        vm.record_metrics("v0002", {"score": sc})
    res = vm.evaluate_soft("v0002", window=3, tolerance=0.1)
    assert res == "rolled_back", res
    assert vm.active_version == "v0001"
    print(f"  res={res} active={vm.active_version} OK")


def test_soft_regression_accept():
    print("[test] 软回归未达阈值 → accepted ...")
    vm = VersionManager()
    vm.create_version(parent_version="", source_snapshot_id="s1", tactic=_tactic(),
                      patch_summary="p1", code="code1", validation_result="ok",
                      metrics_before={"score": 10}, evaluation_window=3)
    v2 = vm.create_version(parent_version="v0001", source_snapshot_id="s2", tactic=_tactic(),
                           patch_summary="p2", code="code2", validation_result="ok",
                           metrics_before={"score": 10}, evaluation_window=3)
    # 分数持平（带噪声，delta 在容忍内）
    for sc in [10, 10, 10]:
        vm.record_metrics("v0002", {"score": sc})
    res = vm.evaluate_soft("v0002", window=3, tolerance=0.1)
    assert res == "accepted", res
    assert vm.versions["v0002"].status == "accepted"
    print(f"  res={res} OK")


def test_soft_pending_before_window():
    print("[test] 窗口未到 → pending ...")
    vm = VersionManager()
    vm.create_version(parent_version="", source_snapshot_id="s1", tactic=_tactic(),
                      patch_summary="p1", code="code1", validation_result="ok",
                      metrics_before={"score": 10}, evaluation_window=3)
    v2 = vm.create_version(parent_version="v0001", source_snapshot_id="s2", tactic=_tactic(),
                           patch_summary="p2", code="code2", validation_result="ok",
                           metrics_before={"score": 10}, evaluation_window=3)
    vm.record_metrics("v0002", {"score": 1})  # 即便暴跌，窗口没到不回滚
    res = vm.evaluate_soft("v0002", window=3, tolerance=0.1)
    assert res == "pending", res
    print(f"  res={res} OK")


class DegradeCollector(AgenTankCollector):
    """分数在 tick>=9 后崩塌，用于触发软回归回滚。"""
    def _mock_state(self):
        st = AgenTankCollector._mock_state(self)
        if st["tick"] >= 9:
            st["score"] = {self.my_tank_id: 0, "enemy_1": 20}
            st["myTank"]["hp"] = 1
        return st


def test_runner_soft_rollback_integration():
    print("[test] runner 集成：软回归触发回滚 ...")
    client = MockLLM()
    collector = DegradeCollector(api_base="http://mock", token="t", my_tank_id="my_tank", mock=True)
    submitter = AgenTankSubmitter(api_base="http://mock", token="t", mock=True,
                                  snapshot_dir=ROOT / "runtime" / "snapshots")
    briefer = __import__("core.state_briefer", fromlist=["StateBriefer"]).StateBriefer()
    strategist = Strategist(client)
    code_writer = CodeWriter(client, language="javascript")
    config = RunnerConfig(tick_interval=0.01, decide_interval=3, max_ticks=14,
                          enable_code_gen=True, enable_submit=True,
                          evaluation_window=3, soft_regression_tolerance=0.5)
    runner = Runner(collector=collector, briefer=briefer, strategist=strategist,
                    code_writer=code_writer, submitter=submitter,
                    submit_fn=submitter.submit, config=config)
    record = asyncio.run(runner.run())
    print(f"  version_count={record.metrics['version_count']} rollback_count={record.metrics['rollback_count']}")
    assert record.metrics["version_count"] >= 1, "应创建版本"
    assert record.metrics["rollback_count"] >= 1, "软回归应触发至少一次回滚"
    print("  OK")


def main():
    test_version_create()
    test_hard_rollback()
    test_soft_regression_rollback()
    test_soft_regression_accept()
    test_soft_pending_before_window()
    test_runner_soft_rollback_integration()
    print("\n=== Phase D Tests PASSED ===")


if __name__ == "__main__":
    main()
