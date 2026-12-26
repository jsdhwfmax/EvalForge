"""Opt-in smoke test against the running dashboard, using its own loopback socket."""

import secrets
import socket
import time
from contextlib import closing
from dataclasses import dataclass, field
from hashlib import sha256

import pyarrow as pa
import websocket
from streamlit.proto.BackMsg_pb2 import BackMsg
from streamlit.proto.ForwardMsg_pb2 import ForwardMsg

from evalforge.config import get_settings


@dataclass
class _Page:
    script: str = ""
    password: str = ""
    buttons: dict[str, str] = field(default_factory=dict)
    metrics: dict[str, str] = field(default_factory=dict)
    tabs: set[str] = field(default_factory=set)
    tables: dict[str, bytes] = field(default_factory=dict)
    charts: int = 0
    online: bool = False
    rejected: bool = False
    checked: bool = False
    decision: str = ""

    def locked(self) -> bool:
        return bool(
            self.password and "Sign in" in self.buttons and "Sign out" not in self.buttons
            and not (self.metrics or self.tabs or self.tables or self.charts or self.online)
        )

    def read(self, message: ForwardMsg) -> None:
        if message.HasField("new_session"):
            self.script = message.new_session.page_script_hash
        if not message.HasField("delta"):
            return
        delta = message.delta
        if delta.add_block.HasField("tab"):
            self.tabs.add(delta.add_block.tab.label)
        element = delta.new_element
        kind = element.WhichOneof("type")
        if kind == "exception":
            raise RuntimeError("Dashboard exception")
        if kind == "button":
            self.buttons[element.button.label] = element.button.id
        elif kind == "text_input" and element.text_input.label == "Access key":
            self.password = element.text_input.id
        elif kind == "metric":
            self.metrics[element.metric.label] = element.metric.body
        elif kind in ("arrow_data_frame", "dataframe"):
            # Streamlit moved the Arrow payload inside Dataframe.arrow_data.
            frame = getattr(element, kind)
            data = frame.arrow_data.data if kind == "dataframe" else frame.data
            # Keep only a session-local digest of each nonempty workspace table.
            table = pa.ipc.open_stream(data).read_all()
            if table.num_rows:
                for marker in ("Answer", "Status", "Title", "Relevant docs", "Response", "metric"):
                    if marker in table.column_names:
                        self.tables[marker] = sha256(data).digest()
                        break
        elif kind == "plotly_chart":
            self.charts += 1
        elif kind == "alert":
            body = element.alert.body
            if body.startswith("API online · "):
                self.online = True
            elif body == "The access key is not valid.":
                self.rejected = True
            elif body == "Workflow check passed":
                self.checked = True
            elif body.startswith(("PASS ·", "FAIL ·")):
                self.decision = body.split()[0]


def _submit(ws, page: _Page, button: str = "", credential: str = "") -> _Page:
    request = BackMsg()
    rerun = request.rerun_script
    rerun.page_script_hash = page.script
    if credential:
        rerun.widget_states.widgets.add(id=page.password, string_value=credential)
    if button:
        rerun.widget_states.widgets.add(id=page.buttons[button], trigger_value=True)
    ws.send_binary(request.SerializeToString())
    output = _Page()
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        message = ForwardMsg.FromString(ws.recv())
        if message.HasField("script_finished"):
            if message.script_finished == ForwardMsg.FINISHED_SUCCESSFULLY:
                return output
            if message.script_finished != ForwardMsg.FINISHED_EARLY_FOR_RERUN:
                raise RuntimeError("Dashboard script failed")
            output = _Page()
        else:
            output.read(message)
    raise TimeoutError("Dashboard run timed out")


def _connect(port: int):
    # Never send a credential via a proxy, redirect or configurable remote address.
    for _ in range(60):
        try:
            transport = socket.create_connection(("127.0.0.1", port), timeout=2)
        except ConnectionRefusedError:
            time.sleep(0.5)
            continue
        # An already-connected socket keeps its own timeout during the handshake.
        transport.settimeout(30)
        ws = websocket.create_connection(
            f"ws://127.0.0.1:{port}/_stcore/stream",
            socket=transport, subprotocols=["streamlit"], redirect_limit=0, timeout=30,
        )
        if ws.getstatus() != 101:
            ws.close()
            raise RuntimeError("Dashboard handshake failed")
        return ws
    raise TimeoutError("Dashboard did not start")


def verify_dashboard(port: int) -> None:
    """Emit only fixed stage names and results, even if the server returns private data."""
    stage = "configuration"
    try:
        key = get_settings().access_key
        if not key or not key.get_secret_value().strip():
            raise RuntimeError
        stage = "connection"
        with closing(_connect(port)) as ws:
            stage = "signed-out"
            page = _submit(ws, _Page())
            if not page.locked():
                raise RuntimeError
            stage = "invalid-key"
            page = _submit(ws, page, "Sign in", secrets.token_urlsafe(32))
            if not page.locked() or not page.rejected:
                raise RuntimeError
            stage = "sign-in"
            page = _submit(ws, page, "Sign in", key.get_secret_value())
            if not page.online or "Sign out" not in page.buttons:
                raise RuntimeError
            stage = "workspace"
            if page.tabs != {"Overview", "Run experiment", "Release gate", "Dataset", "Security"}:
                raise RuntimeError
            fields = ("Documents", "Test cases", "Configurations")
            counts = {name: page.metrics[name] for name in fields}
            has_run = "Evaluate release gate" in page.buttons
            tables = page.tables
            if not has_run and ("Answer" in tables or "Recall@K" in page.metrics):
                raise RuntimeError
            if has_run and (
                "Recall@K" not in page.metrics or not page.charts
                or not {"Status", "Answer"} <= tables.keys()
                or "Retry loading results" in page.buttons
            ):
                raise RuntimeError
            if counts["Documents"] != "0" and "Title" not in tables:
                raise RuntimeError
            if counts["Test cases"] != "0" and "Relevant docs" not in tables:
                raise RuntimeError
            history = "present" if "Response" in tables else "empty"
            stage = "isolated-workflow"
            page = _submit(ws, page, "Run workflow check")
            if not page.checked or page.tables != tables:
                raise RuntimeError
            decision = "unavailable"
            if has_run:
                stage = "release-gate"
                page = _submit(ws, page, "Evaluate release gate")
                if not page.decision or "metric" not in page.tables:
                    raise RuntimeError
                decision = page.decision
            stage = "workspace-integrity"
            # The button handler runs after the initial workspace read. A gate click
            # fetches it again, but an empty workspace needs an explicit rerun.
            if not has_run:
                page = _submit(ws, page)
            current = {k: v for k, v in page.tables.items() if k != "metric"}
            if current != tables or any(page.metrics.get(k) != v for k, v in counts.items()):
                raise RuntimeError
            stage = "sign-out"
            if not _submit(ws, page, "Sign out").locked():
                raise RuntimeError
    except Exception:
        print(f"EvalForge dashboard verification FAILED stage={stage}", flush=True)
        return
    print(
        "EvalForge dashboard verification PASSED signed-out invalid-key sign-in workspace "
        f"security={history} isolated-workflow release-gate={decision} "
        "workspace-integrity sign-out",
        flush=True,
    )
