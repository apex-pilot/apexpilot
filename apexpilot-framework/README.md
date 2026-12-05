# apexpilot-framework（· Kernel）

零第三方依赖的内核骨架：**一个进程里可以创建多个 app 实例，互不干扰**（事件、工具、策略、队列、会话池、模型缓存各自隔离）。
未安装 `fastapi` 时 `App.router is None`，嵌入式形态照常可用。

```python
from apexpilot.kernel import Settings, create_app

a = create_app(Settings(app_name="a", env="test"))
b = create_app(Settings(app_name="b", env="test"))
print(a.ctx.app_id, b.ctx.app_id)   # 两个不同的 app_id，例如 a-3f2c1d9b7a01 b-8e4d5c6a1b02
```

安装与自检：`pip install -e .` → `pytest tests/ -v`；需要 HTTP 时 `pip install -e ".[http]"`。

## 命令行

装完包就有 `apex`，纯标准库实现，不需要额外装东西：

```bash
apex version                 # 版本与宿主 ABI
apex doctor                  # 环境自检；有失败项时退出码 1
apex init .                  # 生成一个立刻能跑的最小项目（不联网、不要 Key）
apex plugin new user_profile # 生成插件脚手架（manifest + 装配入口 + 自带契约测试）
apex plugin new user_profile --no-tests  # 只要骨架，不要生成的测试
apex contract ./user_profile # 插件契约检查；全绿才算合规
```

`doctor` 查的都是「装错了才发现」的事：Python 版本、是从源码目录还是 site-packages 加载、
ABI 声明是否自洽、kernel 里有没有混进模块级第三方 import。`--json` 输出给 CI 用。

## 验证

```bash
./scripts/ci.sh    # ruff → pytest → 构建 wheel → 全新 venv 只装 wheel 跑冒烟
```

后两步刻意离开源码树执行：`pytest` 走 `pythonpath=src`，源码能跑不代表装出来的包能跑。
