from __future__ import annotations

from pathlib import Path

import app.main as app_main


def test_module_global_app_never_opens_installed_database_during_pytest() -> None:
    actual = Path(app_main.app.state.app_state.data_dir).resolve()
    installed = (
        Path.home()
        / "Library"
        / "Application Support"
        / "YiyuThinkTankWorkbench2"
    ).resolve()

    assert actual != installed
    assert "yiyu-pytest-global-" in actual.name
