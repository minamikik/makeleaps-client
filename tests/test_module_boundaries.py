from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.req('SP-MLC-070')
def test_module_boundaries():
    """各 module は公開された名前だけを使い、依存の向きと循環の禁止を守る。"""
    result = subprocess.run(
        ['tach', 'check'], cwd=ROOT, text=True, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
