"""Поддержка запуска pytest из корня проекта и его родительской папки.

В старом репозитории в корне есть __init__.py. Фикстуры приложения
находятся в tests/conftest.py, загружать базу до них не нужно.
"""

import sys
from pathlib import Path

root = str(Path(__file__).resolve().parent)
if root not in sys.path:
    sys.path.insert(0, root)
