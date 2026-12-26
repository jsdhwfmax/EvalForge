from dataclasses import replace
from unittest.mock import Mock

import pyarrow as pa
import pytest
from pydantic import SecretStr
from streamlit.proto.BackMsg_pb2 import BackMsg
from streamlit.proto.ForwardMsg_pb2 import ForwardMsg

from evalforge import dashboard_check as check

KEY = "mock-key-never-log"
LOCKED = check._Page(password="password", buttons={"Sign in": "login"})
WORKSPACE = check._Page(
    online=True,
    buttons={"Sign out": "logout", "Run workflow check": "run", "Evaluate release gate": "gate"},
    metrics={"Documents": "1", "Test cases": "1", "Configurations": "1", "Recall@K": "100%"},
    tabs={"Overview", "Run experiment", "Release gate", "Dataset", "Security"},
    charts=1,
    tables={"Title": b"d", "Relevant docs": b"t", "Status": b"s", "Answer": b"a", "Response": b"r"},
)
CHECKED = replace(WORKSPACE, checked=True)
GATED = replace(WORKSPACE, decision="PASS", tables={**WORKSPACE.tables, "metric": b"m"})


@pytest.fixture
def session(monkeypatch, capsys, caplog):
    monkeypatch.setattr(check.get_settings(), "access_key", SecretStr(KEY))
    ws = Mock()
    monkeypatch.setattr(check, "_connect", Mock(return_value=ws))

    def run(pages):
        submit = Mock(side_effect=pages)
        monkeypatch.setattr(check, "_submit", submit)
        check.verify_dashboard(8501)
        ws.close.assert_called_once_with()
        captured = capsys.readouterr()
        assert KEY not in captured.out + captured.err + caplog.text
        return captured.out.strip(), submit.call_args_list

    return run


def test_dashboard_verifies_login_results_gate_and_sign_out(session):
    output, calls = session(
        [LOCKED, replace(LOCKED, rejected=True), WORKSPACE, CHECKED, GATED, LOCKED]
    )
    assert "verification PASSED" in output
    assert "security=present isolated-workflow release-gate=PASS" in output
    assert calls[1].args[3] != KEY and calls[2].args[3] == KEY
    assert [call.args[2] for call in calls[1:]] == [
        "Sign in",
        "Sign in",
        "Run workflow check",
        "Evaluate release gate",
        "Sign out",
    ]


@pytest.mark.parametrize("added_history", [False, True])
def test_empty_workspace_reloads_after_check(session, added_history):
    empty = replace(
        WORKSPACE,
        buttons={"Sign out": "logout", "Run workflow check": "run"},
        metrics={"Documents": "0", "Test cases": "0", "Configurations": "0"},
        tables={},
        charts=0,
    )
    refreshed = replace(empty, tables={"Response": b"added"}) if added_history else empty
    output, calls = session([
        LOCKED, replace(LOCKED, rejected=True), empty, replace(empty, checked=True),
        refreshed, LOCKED,
    ])
    assert len(calls[4].args) == 2
    if added_history:
        assert "FAILED stage=workspace-integrity" in output
    else:
        assert "verification PASSED" in output and "release-gate=unavailable" in output


@pytest.mark.parametrize(
    "index, page, stage",
    [
        (0, replace(LOCKED, tabs={"Overview"}), "signed-out"),
        (1, WORKSPACE, "invalid-key"),
        (1, LOCKED, "invalid-key"),
        (2, replace(LOCKED, rejected=True), "sign-in"),
        (2, RuntimeError(KEY), "sign-in"),
        (2, replace(WORKSPACE, tabs={"Overview"}), "workspace"),
        (2, replace(WORKSPACE, buttons={"Sign out": "logout"}), "workspace"),
        (2, replace(WORKSPACE, tables={"Status": b"s"}), "workspace"),
        (3, WORKSPACE, "isolated-workflow"),
        (3, replace(CHECKED, tables={**CHECKED.tables, "Answer": b"changed"}), "isolated-workflow"),
        (4, replace(GATED, tables=WORKSPACE.tables), "release-gate"),
        (4, replace(GATED, tables={**GATED.tables, "Status": b"changed"}), "workspace-integrity"),
        (5, replace(LOCKED, metrics=WORKSPACE.metrics), "sign-out"),
    ],
)
def test_dashboard_fails_at_first_invalid_page_without_leaking_details(session, index, page, stage):
    pages = [LOCKED, replace(LOCKED, rejected=True), WORKSPACE, CHECKED, GATED, LOCKED]
    pages[index] = page
    output, calls = session(pages)
    assert output == f"EvalForge dashboard verification FAILED stage={stage}"
    assert len(calls) == index + 1


def test_submit_sends_login_widgets_and_discards_stale_data_on_rerun():
    stale = ForwardMsg()
    stale.delta.new_element.alert.body = "Workflow check passed"
    password = ForwardMsg()
    password.delta.new_element.text_input.label = "Access key"
    password.delta.new_element.text_input.id = "password"
    login = ForwardMsg()
    login.delta.new_element.button.label = "Sign in"
    login.delta.new_element.button.id = "login"
    ws = Mock()
    ws.recv.side_effect = [
        message.SerializeToString()
        for message in (
            stale,
            ForwardMsg(script_finished=ForwardMsg.FINISHED_EARLY_FOR_RERUN),
            password,
            login,
            ForwardMsg(script_finished=ForwardMsg.FINISHED_SUCCESSFULLY),
        )
    ]

    page = check._submit(ws, LOCKED, "Sign in", KEY)

    assert page.locked() and not page.checked
    request = BackMsg.FromString(ws.send_binary.call_args.args[0])
    field, button = request.rerun_script.widget_states.widgets
    assert field.id == "password" and field.string_value == KEY
    assert button.id == "login" and button.trigger_value


def test_page_detects_changed_answer_without_retaining_plaintext():
    page = check._Page()
    for value in (KEY, "different answer"):
        table = pa.table({"Answer": [value]})
        data = pa.BufferOutputStream()
        with pa.ipc.new_stream(data, table.schema) as writer:
            writer.write_table(table)
        message = ForwardMsg()
        element = message.delta.new_element
        if hasattr(element, "dataframe"):
            element.dataframe.arrow_data.data = data.getvalue().to_pybytes()
        else:
            element.arrow_data_frame.data = data.getvalue().to_pybytes()
        previous = page.tables.get("Answer")
        page.read(message)
        assert page.tables["Answer"] != previous
        assert KEY not in repr(page)
