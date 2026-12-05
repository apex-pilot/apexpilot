# T15 spike（历史归档，不参与门禁）

这两轮 spike 在 T15 正式实现之前验证了图执行器的语义可行性，结论写在：

- `docs/实施/P2-T15-spike报告.md`（基础语义 + 嵌套/Send/reducer）
- `docs/实施/P2-T15-spike3并发失败策略.md`（并发失败策略）

**为什么不进门禁**：`src/apexpilot/agentkit/engine/` 已落地，语义由
`tests/test_engine.py` 用正式实现固定。spike 里的 `mini_engine.py` 是独立的
最小实现（且用表达式字符串做路由，与正式契约「注册函数」不同），继续跑只会
造成「两套实现」的漂移，也会让人误以为表达式路由仍受支持。

文件保留作为当时的验证证据，需要复跑时：

```bash
cd sdk
.venv/bin/python -m pytest archive/spike-t15 -q -p no:cacheprovider
```

**可以删**：本目录属于 `archive/`，整体删除不影响门禁、构建与发布。
