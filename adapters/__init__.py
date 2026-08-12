"""adapters 包 — 仿真比赛平台 adapter 集合。

import 本包会自动触发所有 adapter 注册到 registry。
"""
from . import agentank  # noqa: F401
from . import cfield    # noqa: F401
from . import werewolf  # noqa: F401
from . import video_log_adapter  # noqa: F401  (Phase G: 多模态观测)
