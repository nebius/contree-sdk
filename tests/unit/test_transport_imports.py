import ast
from inspect import getfile
from pathlib import Path

import contree_sdk


def test_sdk_does_not_import_concrete_client_transports() -> None:
    package = Path(getfile(contree_sdk)).resolve().parent
    sources = sorted(package.rglob("*.py"))
    assert sources, f"No Python source files found in {package}"
    adapters = {"aiohttp", "http", "httpx", "requests", "urllib3"}
    violations = []

    for path in sources:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [f"{node.module}.{alias.name}" for alias in node.names]
            else:
                continue

            for name in names:
                root, _, submodule = name.partition(".")
                if root == "contree_client" and submodule.split(".", maxsplit=1)[0] in adapters:
                    violations.append(f"{path.relative_to(package.parent)}:{node.lineno} imports {name}")

    assert not violations, "Use contree_client.sync, contree_client.asyncio, or a client interface.\n" + "\n".join(
        violations
    )
