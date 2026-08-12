"""
Phase C 测试 — P0.3 结构化决策 + 分层 fallback；P0.4 PatchPlan + 确定性执行器。

覆盖 AGENTS.md §7.1 / §15：
  - 格式修复（repaired）
  - schema coercion（coerced）
  - 使用上一有效 tactic（last）
  - adapter safe policy（safe）
  - 末级 hold（最后才允许）
  - 解析失败**不**直接退化为 hold（当 last/safe 可用时）
  - PatchExecutor 参数级 patch 确定性应用（不调 LLM）
  - PatchExecutor 对 llm/function plan 退回 LLM
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.llm_client import LLMClient, LLMResponse, Message, BackendConfig
from core.strategist import Strategist, Tactic
from core.patch import PatchExecutor, PatchPlan
from core.base_adapter import BaseAdapter


class FakeClient(LLMClient):
    """返回固定文本（模拟各种 LLM 输出）。"""
    def __init__(self, text: str):
        self.backend = BackendConfig(name="fake", base_url="", model="fake")
        self.text = text

    def chat(self, messages, *, stream=False, temperature=None, max_tokens=None, retries=1):
        return LLMResponse(text=self.text, backend="fake")


def test_fallback_repaired():
    print("[test] fallback: repaired ...")
    # 未引号 key + 尾随逗号 + think 块
    bad = '<think>let me think</think>\n{\n  intent: "retreat",\n  target: "enemy_1",\n  urgency: 0.9,\n  risk: 0.4,\n}'
    s = Strategist(FakeClient(bad), domain="agentank")
    t = s.reason("brief", "", "snap-1")
    assert t.source == "repaired", t.source
    assert t.intent == "retreat"
    print(f"  source={t.source} intent={t.intent} OK")


def test_fallback_coerced():
    print("[test] fallback: coerced ...")
    # JSON 能 parse 但缺 intent（必填）→ schema coercion 补默认
    partial = '{"target":"star@(18,10)","reason":"nearest"}'
    s = Strategist(FakeClient(partial), domain="agentank")
    t = s.reason("brief", "", "snap-1")
    assert t.source == "coerced", t.source
    assert t.intent == "hold"   # 缺 intent 时补默认 hold，不盲目沿用
    assert 0.0 <= t.urgency <= 1.0
    print(f"  source={t.source} intent={t.intent} urgency={t.urgency} OK")


def test_fallback_last_valid():
    print("[test] fallback: last valid ...")
    good = '{"intent":"engage","target":"enemy_1","urgency":0.6,"risk":0.5,"reason":"ok"}'
    s = Strategist(FakeClient(good), domain="agentank")
    first = s.reason("brief", "", "snap-1")
    assert first.source == "llm"
    # 第二次返回垃圾 → 沿用上一有效
    s.client = FakeClient("这不是 JSON 完全乱码 @@@")
    second = s.reason("brief", "", "snap-2")
    assert second.source == "last", second.source
    assert second.intent == "engage"
    print(f"  first={first.source} second={second.source} OK")


def test_fallback_safe():
    print("[test] fallback: safe policy ...")
    safe = Tactic(intent="retreat", reason="adapter safe", source="safe")
    s = Strategist(FakeClient("乱码@@@"), domain="agentank", safe_policy=lambda: safe)
    t = s.reason("brief", "", "snap-1")
    assert t.source == "safe", t.source
    assert t.intent == "retreat"
    print(f"  source={t.source} intent={t.intent} OK")


def test_fallback_hold_last_resort():
    print("[test] fallback: hold (末级) ...")
    s = Strategist(FakeClient("乱码@@@"), domain="agentank")  # 无 last、无 safe
    t = s.reason("brief", "", "snap-1")
    assert t.source == "hold", t.source
    assert t.intent == "hold"
    print(f"  source={t.source} OK")


def test_no_blind_hold_when_safe_available():
    print("[test] 解析失败不盲目 hold（safe 可用时）...")
    safe = Tactic(intent="hold", reason="safe", source="safe")
    s = Strategist(FakeClient("完全无法解析 <<<"), domain="agentank", safe_policy=lambda: safe)
    t = s.reason("brief", "", "snap-1")
    assert t.source != "hold", "有 safe policy 时不应直接 hold"
    print(f"  source={t.source} OK")


def test_patch_executor_param():
    print("[test] PatchExecutor: param patch 确定性 ...")
    code = """// ==PARAMS==
const PARAMS = {
  AGGRESSION: 0.7,
  RETREAT_HP: 30,
};
// ==/PARAMS==

function strategy(state) { return {move:{dx:0,dy:0}}; }
"""
    ex = PatchExecutor(language="javascript")
    change = ex.apply([PatchPlan(kind="param", payload={"key": "AGGRESSION", "value": 0.95})], code)
    assert change is not None, "确定性 patch 应成功"
    assert "AGGRESSION: 0.95" in change.full_code, change.full_code
    assert change.syntax_ok, change.error
    print(f"  syntax_ok={change.syntax_ok} OK")


def test_patch_executor_llm_route():
    print("[test] PatchExecutor: llm plan 退回 LLM ...")
    code = "function strategy(s){return {move:{dx:0,dy:0}};}"
    ex = PatchExecutor(language="javascript")
    change = ex.apply([PatchPlan(kind="llm", payload={"hint": "rewrite"})], code)
    assert change is None, "llm plan 应交由 CodeWriter"
    print("  returned None (→ CodeWriter) OK")


def test_patch_executor_missing_block():
    print("[test] PatchExecutor: 无 PARAMS 块退回 LLM ...")
    code = "function strategy(s){return {move:{dx:0,dy:0}};}"
    ex = PatchExecutor(language="javascript")
    change = ex.apply([PatchPlan(kind="param", payload={"key": "X", "value": 1})], code)
    assert change is None, "找不到 PARAMS 块应退回 LLM"
    print("  returned None OK")


def test_base_adapter_safe_tactic():
    print("[test] BaseAdapter.safe_tactic 默认 ...")
    class DummyAdapter(BaseAdapter):
        def create_collector(self):
            raise NotImplementedError
        def create_submitter(self, snapshot_dir):
            raise NotImplementedError
    a = DummyAdapter({"name": "x"})
    t = a.safe_tactic()
    assert t.intent == "hold" and t.source == "safe"
    print(f"  intent={t.intent} source={t.source} OK")


def main():
    test_fallback_repaired()
    test_fallback_coerced()
    test_fallback_last_valid()
    test_fallback_safe()
    test_fallback_hold_last_resort()
    test_no_blind_hold_when_safe_available()
    test_patch_executor_param()
    test_patch_executor_llm_route()
    test_patch_executor_missing_block()
    test_base_adapter_safe_tactic()
    print("\n=== Phase C Tests PASSED ===")


if __name__ == "__main__":
    main()
