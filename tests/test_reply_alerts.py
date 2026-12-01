"""M6: личные напоминания выключены постоянно, джоба больше не регистрируется."""
import ast
import inspect

from app.main import lifespan


def test_flag_off_unowned_or_no_chat_are_skipped():
    # Вместо вызова удалённой OFF-джобы проверяем точку её подключения:
    # ни для какого владельца личное напоминание не попадёт в планировщик.
    tree = ast.parse(inspect.getsource(lifespan))
    registered = [node.args[0].value for node in ast.walk(tree)
                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and node.func.attr == "register" and node.args
                  and isinstance(node.args[0], ast.Constant)]
    assert "watchdog" in registered
    assert "reply_alerts" not in registered
