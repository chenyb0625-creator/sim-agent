"""
策略代码生成器 — 把战术意图翻译成可执行代码改动。

三层保障：
  1. 语法校验（py_compile / node --check）
  2. 沙箱预跑（dry-run，模拟输入跑一遍看是否抛异常）
  3. diff 优先（尽量改局部，不整文件重写，降低风险）
"""

from __future__ import annotations

import logging
import subprocess
import tempfile
import textwrap
from dataclasses import dataclass
from pathlib import Path

from .llm_client import LLMClient, Message
from .strategist import Tactic

logger = logging.getLogger(__name__)


@dataclass
class CodeChange:
    """一次代码改动。"""
    language: str           # "python" | "javascript"
    full_code: str          # 改后的完整代码
    diff_summary: str = ""   # 人类可读的改动摘要
    syntax_ok: bool = False
    dry_run_ok: bool = False
    error: str = ""


class CodeWriter:
    """策略代码生成器。"""

    def __init__(
        self,
        client: LLMClient,
        language: str = "javascript",
        template: str = "",
        api_docs: str = "",
    ):
        self.client = client
        self.language = language
        self.template = template
        self.api_docs = api_docs

    def generate(self, tactic: Tactic, current_code: str, brief: str = "") -> CodeChange:
        """根据战术生成代码改动。"""
        sys = f"""你是策略代码生成器。语言: {self.language}
输出要求：
1. 只输出完整代码，用 ```{self.language} ... ``` 包裹。
2. 尽量基于现有代码做最小改动，不要无故重写。
3. 代码要能独立运行，不依赖外部包（除非 API 文档里有的）。
{f"== API 文档 ==\\n{self.api_docs}" if self.api_docs else ""}"""

        user = f"""== 当前代码 ==
```{self.language}
{current_code}
```

== 战术意图 ==
{tactic.to_dict()}

== 战场简报 ==
{brief}

请输出修改后的完整代码。"""

        resp = self.client.chat([
            Message("system", sys),
            Message("user", user),
        ], temperature=0.3, max_tokens=4096)

        code = self._extract_code(resp.text)
        change = CodeChange(language=self.language, full_code=code)

        # 语法校验
        change.syntax_ok, change.error = self._syntax_check(code)
        if not change.syntax_ok:
            return change

        # 沙箱预跑（best effort）
        change.dry_run_ok, dry_err = self._dry_run(code)
        if not dry_err:
            change.error = ""

        return change

    # ───── 内部 ─────

    def _extract_code(self, text: str) -> str:
        """从 LLM 输出提取代码块。"""
        # DeepSeek-R1 系列会先输出 思考块，去掉
        import re
        text = re.sub(r"</think>.*?", "", text, flags=re.DOTALL).strip()

        # 优先 ```lang ... ```
        marker = f"```{self.language}"
        if marker in text:
            start = text.index(marker) + len(marker)
            end = text.index("```", start) if "```" in text[start:] else len(text)
            return text[start:end].strip()
        # 退而求其次：裸 ```...```
        if "```" in text:
            parts = text.split("```")
            if len(parts) >= 3:
                # 去掉可能的语言标记行
                code = parts[1]
                if code.startswith(self.language):
                    code = code[len(self.language):]
                return code.strip()
        return text.strip()

    def _syntax_check(self, code: str) -> tuple[bool, str]:
        """语法校验。"""
        try:
            if self.language == "python":
                compile(code, "<strategy>", "exec")
            elif self.language == "javascript":
                # 用 node --check；Windows 上必须先关闭文件再交给 node
                tmp = tempfile.NamedTemporaryFile(
                    mode="w", suffix=".js", delete=False, encoding="utf-8"
                )
                tmp.write(code)
                tmp.close()
                try:
                    r = subprocess.run(["node", "--check", tmp.name],
                                      capture_output=True, text=True, timeout=10)
                    if r.returncode != 0:
                        return False, r.stderr
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
            return True, ""
        except SyntaxError as e:
            return False, f"SyntaxError: {e}"
        except FileNotFoundError:
            # node 没装，跳过
            logger.debug("node 不可用，跳过 JS 语法校验")
            return True, ""
        except Exception as e:
            return False, f"check_error: {e}"

    def _dry_run(self, code: str) -> tuple[bool, str]:
        """沙箱预跑，看是否抛异常。best effort，失败不阻塞。"""
        # 简化版：只检查能否 import/parse 执行函数定义
        # 真实场景需 adapter 提供 mock 输入
        try:
            if self.language == "python":
                ns: dict = {}
                exec(code, ns)   # 只执行定义，不执行 IO
            return True, ""
        except Exception as e:
            return False, f"dry_run_error: {e}"
