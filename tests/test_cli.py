"""``apex`` 四个子命令的行为契约。

断言集中在**退出码**与**输出里该出现/不该出现什么**，而不是内部函数调用顺序：
命令行的价值就在于这两样东西，重构内部实现不该让这些测试变红。

``apex init`` / ``apex plugin new`` 的测试会真的把文件写到临时目录，并**真的装配一次** ——
脚手架生成的东西能不能用，只有装一遍才知道。
"""

from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path

import pytest

from apexpilot.cli import doctor, main
from apexpilot.cli.doctor import FAIL, OK, WARN, collect_checks, foreign_imports
from apexpilot.kernel import SUPPORTED_ABI, Settings, create_app


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out


# ---------------------------------------------------------------- version / help


def test_version_prints_package_and_abi(capsys: pytest.CaptureFixture[str]) -> None:
    code, out = _run(capsys, "version")
    assert code == 0
    assert "apexpilot-framework" in out
    assert f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}" in out


def test_bare_invocation_shows_help_and_succeeds(capsys: pytest.CaptureFixture[str]) -> None:
    """裸敲 `apex` 是在查用法，不是出错，退出码应为 0。"""
    code, out = _run(capsys)
    assert code == 0
    for command in ("version", "doctor", "init", "plugin"):
        assert command in out


# ---------------------------------------------------------------- doctor


def test_every_check_carries_a_concrete_detail() -> None:
    checks = collect_checks()
    assert checks, "至少要有几项检查"
    for check in checks:
        assert check.name
        assert check.detail, f"{check.name} 没写清事实，只说通过等于没说"
        assert check.status in {OK, WARN, FAIL}


def test_doctor_returns_zero_without_failures(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        doctor,
        "collect_checks",
        lambda: [
            doctor.Check("假检查", OK, "事实"),
            doctor.Check("另一项", WARN, "隐患"),
        ],
    )
    assert doctor.run() == 0


def test_doctor_returns_one_on_failure(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(doctor, "collect_checks", lambda: [doctor.Check("假检查", FAIL, "坏了")])
    assert doctor.run() == 1
    out = capsys.readouterr().out
    assert "坏了" in out


def test_doctor_json_output_is_parseable(capsys: pytest.CaptureFixture[str]) -> None:
    import json

    doctor.run(as_json=True)
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload["checks"], list)
    assert set(payload["summary"]) == {OK, WARN, FAIL}


def test_foreign_imports_ignores_stdlib_and_relative(tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text(
        "import json\nimport requests\nfrom .sibling import thing\n",
        encoding="utf-8",
    )
    found = foreign_imports(tmp_path)
    assert any("requests" in item for item in found)
    assert not any("json" in item for item in found)
    assert not any("sibling" in item for item in found)


def test_kernel_purity_check_catches_third_party(tmp_path: Path) -> None:
    """这条检查是「kernel 零第三方依赖」的可执行版本，必须真能命中。"""
    (tmp_path / "leaky.py").write_text("import httpx\n", encoding="utf-8")
    assert foreign_imports(tmp_path) == ["leaky.py: httpx"]


def test_foreign_imports_ignores_lazy_function_level_import(tmp_path: Path) -> None:
    """函数体内的惰性导入是「可选依赖」的正当写法，不能算违规。

    kernel 就是这么用 fastapi 的：没装也能 ``import apexpilot.kernel``。
    把这种情况判成违规，等于逼着内核删掉可选能力。
    """
    (tmp_path / "lazy.py").write_text(
        "import json\n\n\ndef build():\n    from fastapi import FastAPI\n\n    return FastAPI\n",
        encoding="utf-8",
    )
    assert foreign_imports(tmp_path) == []


def test_foreign_imports_still_catches_try_guarded_top_level_import(tmp_path: Path) -> None:
    """模块顶层即便用 try/except 包着，仍是违规：包着只保证不报错，不保证不尝试加载。"""
    (tmp_path / "guarded.py").write_text(
        "try:\n    import fastapi\nexcept ImportError:\n    fastapi = None\n",
        encoding="utf-8",
    )
    assert foreign_imports(tmp_path) == ["guarded.py: fastapi"]


def test_real_kernel_directory_has_no_module_level_third_party_import() -> None:
    """把 G-SDK-2 变成 pytest 门禁：真实 kernel 目录必须干净，不靠人记得跑 doctor。"""
    import apexpilot.kernel

    kernel_dir = Path(apexpilot.kernel.__file__).resolve().parent
    assert foreign_imports(kernel_dir) == []


def test_supported_length_accepts_single_major_on_first_release() -> None:
    """major 1 时没有「上一个 major」，只支持自己一个是合法的。"""
    check = next(item for item in collect_checks() if item.name == "保留期长度")
    assert check.status == OK, check.detail


# ---------------------------------------------------------------- init


def test_init_generates_compilable_project(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    target = tmp_path / "demo"
    assert main(["init", str(target)]) == 0

    app = target / "app.py"
    assert app.exists()
    assert (target / "README.md").exists()
    assert f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}" in (target / "README.md").read_text(
        encoding="utf-8"
    )
    # 生成物必须是合法 Python —— 语法错的脚手架比没有脚手架更糟
    compile(app.read_text(encoding="utf-8"), str(app), "exec")


def test_init_does_not_clobber_existing_file(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    target = tmp_path / "mine"
    target.mkdir()
    (target / "app.py").write_text("# 我写了一半\n", encoding="utf-8")

    assert main(["init", str(target)]) == 0
    assert (target / "app.py").read_text(encoding="utf-8") == "# 我写了一半\n"

    # 显式 --force 才覆盖
    assert main(["init", str(target), "--force"]) == 0
    assert "ApexPilot" in (target / "app.py").read_text(encoding="utf-8")


# ---------------------------------------------------------------- plugin new


def test_plugin_new_rejects_invalid_name(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert main(["plugin", "new", "Bad-Name", "--dir", str(tmp_path)]) == 2
    assert "不合法" in capsys.readouterr().out


def test_plugin_new_generates_installable_plugin(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """生成 → import → 装配 → startup 全链路：证明脚手架拿过去就能用。

    这里刻意不用 ``pytest.importorskip``：若导入失败，skip 会让这条测试变成绿色，
    而它恰好是唯一验证「生成的插件真能装上」的地方。导不进来就必须红。
    """
    package = "demo_plugin"
    assert main(["plugin", "new", package, "--dir", str(tmp_path)]) == 0

    root: Path = tmp_path / package
    for name in ("__init__.py", "manifest.py", "plugin.py", "README.md"):
        assert (root / name).exists(), f"缺少 {name}"

    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    sys.modules.pop(package, None)

    try:
        plugin = importlib.import_module(package)

        app = create_app(Settings(app_name="plugin-host", env="test"))
        plugin.register(app)
        app.startup()  # startup 会校验模块声明的 abi，写错在这里就炸

        manifests = app.ctx.modules.all_manifests()
        assert [item.id for item in manifests] == [package]
        assert manifests[0].abi == f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}"
        assert app.ctx.tool_registry.has(f"module:{package}.echo")

        app.shutdown()
    finally:
        # 同测试会话里再生成同名包时，旧模块不能残留成假通过
        for key in [key for key in sys.modules if key == package or key.startswith(f"{package}.")]:
            sys.modules.pop(key, None)


def test_plugin_new_generates_runnable_tests(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """生成的 tests/ 必须真能跑起来，而不是一份摆设。

    用子进程跑 pytest：证明「作者拿到手就能自检」，而不是只有我们在仓库里能跑通。
    """
    assert main(["plugin", "new", "tested_plugin", "--dir", str(tmp_path)]) == 0
    package = tmp_path / "tested_plugin"
    assert (package / "tests" / "test_plugin.py").exists()

    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests", "-q"],
        cwd=package,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_plugin_new_can_skip_tests(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    assert main(["plugin", "new", "bare_plugin", "--dir", str(tmp_path), "--no-tests"]) == 0
    assert not (tmp_path / "bare_plugin" / "tests").exists()
    assert main(["contract", str(tmp_path / "bare_plugin")]) == 0


# ---------------------------------------------------------------- contract


def test_contract_command_passes_scaffolded_plugin(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """CLI 层走一遍：脚手架的产物必须能过契约检查（G-SDK-4 的命令行入口）。"""
    assert main(["plugin", "new", "cli_demo", "--dir", str(tmp_path)]) == 0
    capsys.readouterr()

    assert main(["contract", str(tmp_path / "cli_demo")]) == 0
    out = capsys.readouterr().out
    assert "0 项失败" in out


def test_contract_command_reports_missing_target(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert main(["contract", str(tmp_path / "nope")]) == 1
    assert "路径不存在" in capsys.readouterr().out
