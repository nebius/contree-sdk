from contree_sdk.cli import FORMATTER, SESSION_STORE
from contree_sdk.cli.commands.build import BuildArgs, cmd_build
from contree_sdk.cli.output import JSONFormatter


def test_build_formats_sdk_result_and_tags_image(contree_client, session_store, tmp_path, capsys):
    (tmp_path / "Dockerfile").write_text("FROM tag:base\n")
    contree_client.mock("resolve_image", "base")
    contree_client.mock("update_image_tag", None)
    store_token = SESSION_STORE.set(session_store)
    formatter_token = FORMATTER.set(JSONFormatter())
    try:
        assert cmd_build(BuildArgs(context=str(tmp_path), tag="selected")) is None
    finally:
        FORMATTER.reset(formatter_token)
        SESSION_STORE.reset(store_token)
    assert contree_client.calls_for("update_image_tag")[0].args == ("base", "selected")
    assert '"base"' in capsys.readouterr().out
