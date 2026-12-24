"""Проверка структуры, синтаксиса и импортов без доступа к Telegram/PostgreSQL."""

import argparse
import ast
import asyncio
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REQUIRED = (
    "cases.py","publication.py",
    "main.py",
    "config.py",
    "requirements.txt",
    "jobs.py",
    "keyboards.py",
    "states.py",
    "database/__init__.py",
    "database/db.py",
    "database/models.py",
    "database/crud.py",
    "handlers/__init__.py",
    "subscription.py",
    "handlers/profile.py",
    "navigation.py",
    "database/migrations.py",
    "delivery_state.py",
    "moderation.py",
    "text_utils.py",
    "version.py",
    "webhook_server.py",
    "handlers/start.py",
    "handlers/scout.py",
    "handlers/buyer.py",
    "handlers/admin.py",
    "payments.py",
    "payments_jump.py",
)


def bound_names(target):
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        return set().union(*(bound_names(item) for item in target.elts))
    return set()


def check_static():
    missing = [name for name in REQUIRED if not (ROOT / name).is_file()]
    if missing:
        raise RuntimeError(
            "Не хватает файлов/папок: " + ", ".join(missing) + ". Загружайте проект с сохранением папок."
        )
    modules = {}
    for path in (ROOT / item for item in REQUIRED if item.endswith(".py")):
        if any(part in (".venv", "venv", "__pycache__") for part in path.relative_to(ROOT).parts):
            continue
        source = path.read_text(encoding="utf-8-sig")
        compile(source, str(path), "exec")
        name = ".".join(path.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__")
        modules[name] = ast.parse(source)
    exports = {}
    for name, tree in modules.items():
        names = set()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    names.update(bound_names(target))
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names.update(a.asname or a.name.split(".")[0] for a in node.names)
        exports[name] = names
    for name, tree in modules.items():
        aliases = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for item in node.names:
                    child = f"{node.module}.{item.name}"
                    if child in modules:
                        aliases[item.asname or item.name] = child
                    elif (
                        item.name != "*" and node.module in modules and item.name not in exports[node.module]
                    ):
                        raise RuntimeError(f"{name}:{node.lineno}: нет {node.module}.{item.name}")
            elif isinstance(node, ast.Import):
                for item in node.names:
                    if item.name in modules:
                        aliases[item.asname or item.name] = item.name
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id in aliases
            ):
                target = aliases[node.value.id]
                if node.attr not in exports[target]:
                    raise RuntimeError(f"{name}:{node.lineno}: нет {target}.{node.attr}")
    print(f"OK: структура, синтаксис и локальные импорты ({len(modules)} модулей).")


def check_runtime():
    # Только фиктивные данные для сборочной проверки. Сетевых вызовов здесь нет.
    os.environ["BOT_TOKEN"] = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    os.environ["DATABASE_URL"] = "postgresql://test:test@localhost:5432/test"
    os.environ["ADMIN_CHAT_ID"] = "123456789"
    os.environ["FEED_CHANNEL_ID"] = "0"
    os.environ["BOT_USERNAME"] = "test_bot"
    os.environ["PAYMENTS_TEST_MODE"] = "true"
    for key in list(os.environ):
        if key.lower().endswith("_proxy"):
            os.environ.pop(key)
    asyncio.set_event_loop(asyncio.new_event_loop())
    try:
        import main
        import webhook_server
        from sqlalchemy.orm import configure_mappers

        configure_mappers()
        app = main.build_application()
        assert app.job_queue is not None, "Не установлен python-telegram-bot[job-queue]"
        assert len(app.job_queue.jobs()) == 7, "Зарегистрированы не все фоновые задачи"
        assert app.handlers, "Обработчики бота не зарегистрированы"
        assert webhook_server.app is not None
        print("OK: зависимости, модели ORM, обработчики и 7 фоновых задач.")
    finally:
        asyncio.get_event_loop().close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--runtime", action="store_true", help="Дополнительно импортировать установленные зависимости"
    )
    args = parser.parse_args()
    check_static()
    if args.runtime:
        check_runtime()
