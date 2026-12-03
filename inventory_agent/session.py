"""Colab setup, persisted threads, and notebook-only operations."""

import os
import re
import secrets
from importlib.metadata import version
from uuid import UUID

import httpx
import psycopg
from langchain_core.messages import HumanMessage
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from supabase import create_client
from supabase.lib.client_options import SyncClientOptions

from .agent import TurnPolicy, build_agent, show_message, stream_turn, thread_config
from .notebook import reset_scenario
from .service import InventoryService, secret
from .tools import build_tools


def connect_checkpoint(uri, *, hosted=True):
    """Open and validate a session without applying checkpoint DDL."""
    conn = None
    try:
        settings = conninfo_to_dict(uri)
        if hosted:
            host = settings.get("host", "").lower()
            if not host.endswith(".pooler.supabase.com") or settings.get("port") != "5432":
                raise ValueError("Use the Supabase session-pooler URI on port 5432.")
            ssl = settings.get("sslmode", "require")
            if ssl not in {"require", "verify-ca", "verify-full"}:
                raise ValueError("SUPABASE_DB_URI must require SSL.")
            settings["sslmode"] = ssl
        settings["connect_timeout"] = 10
        conn = psycopg.connect(**settings, autocommit=True, prepare_threshold=0, row_factory=dict_row)
        conn.execute("SET search_path TO inventory_checkpoints")
        conn.execute("SET statement_timeout TO '30s'")
        conn.execute("SET lock_timeout TO '8s'")
        rows = conn.execute("SELECT v FROM inventory_checkpoints.checkpoint_migrations ORDER BY v").fetchall()
    except Exception as exc:
        if conn is not None:
            conn.close()
        if isinstance(exc, ValueError) and str(exc) in {
            "Use the Supabase session-pooler URI on port 5432.", "SUPABASE_DB_URI must require SSL."
        }:
            raise RuntimeError(str(exc)) from None
        raise RuntimeError(
            "Could not open the checkpoint session. Check SUPABASE_DB_URI, SSL, permissions, "
            "and the pre-applied inventory_checkpoints migration."
        ) from None

    expected = list(range(len(PostgresSaver.MIGRATIONS)))
    if [row["v"] for row in rows] != expected:
        conn.close()
        raise RuntimeError(f"Checkpoint migration mismatch. Expected versions 0 through {expected[-1]}.")
    saver = PostgresSaver(conn, serde=JsonPlusSerializer(allowed_msgpack_modules=[]))
    return conn, saver


def _openai_diagnostic(exc, phase):
    """Report only structured, allowlisted fields from the exception chain."""
    chain = []
    while exc is not None and len(chain) < 8 and all(exc is not item for item in chain):
        chain.append(exc)
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    kinds = " -> ".join(type(item).__name__ for item in chain)
    status = next(
        (code for item in chain if type(code := getattr(item, "status_code", None)) is int
         and 100 <= code <= 599),
        None,
    )
    fields = [f"phase={phase}", f"error={kinds}", f"HTTP status={status or 'unavailable'}"]
    known_codes = {
        "invalid_api_key", "invalid_request_error", "insufficient_quota", "rate_limit_exceeded",
        "model_not_found", "permission_denied", "unsupported_parameter", "unsupported_value",
        "invalid_function_parameters", "server_error", "invalid_json_schema",
    }
    for item in reversed(chain):
        body = getattr(item, "body", None)
        data = body.get("error", body) if isinstance(body, dict) else {}
        if not isinstance(data, dict):
            continue
        code = data.get("code") or getattr(item, "code", None)
        param = data.get("param") or getattr(item, "param", None)
        if isinstance(code, str) and code in known_codes:
            fields.append(f"API code={code}")
        if isinstance(param, str) and re.fullmatch(
            r"model|messages|temperature|reasoning_effort|parallel_tool_calls|tool_choice|"
            r"tool_choice\.function\.name|tools(?:\[\d{1,3}\](?:\.function(?:\.parameters|\.name)?)?)?",
            param,
        ):
            fields.append(f"parameter={param}")
        if any(value.startswith(("API code=", "parameter=")) for value in fields):
            break
    for item in reversed(chain):
        request_id = getattr(item, "request_id", None)
        if isinstance(request_id, str) and re.fullmatch(r"req_[A-Za-z0-9]{1,64}", request_id):
            fields.append(f"request ID={request_id}")
            break
    fields.append(f"clients: openai {version('openai')}, langchain-openai {version('langchain-openai')}")
    guidance = {
        400: "OpenAI rejected the request parameters or tool schema.",
        401: "OpenAI rejected authentication. Check the key in Colab Secrets.",
        403: "OpenAI denied access. Check project and model permissions.",
        404: "OpenAI could not find the selected model for this project.",
        429: "OpenAI rate limit or quota blocked the request.",
    }
    if status and status >= 500:
        detail = "The API reported a server-side failure."
    elif status:
        detail = guidance.get(status, "The API returned an unexpected HTTP response.")
    elif phase == "tool binding" or any(isinstance(item, (ImportError, AttributeError, TypeError)) for item in chain):
        detail = "Check the pinned client versions and restart the Colab runtime after package upgrades."
    else:
        detail = "No HTTP status was available. Check the transport, proxy, or notebook connectivity."
    return f"OpenAI tool-calling preflight failed ({'; '.join(fields)}). {detail}"


def create_openai_model(model_id, api_key, *, http_client=None):
    """Use the OpenAI Chat Completions endpoint for both the probe and the graph."""
    return ChatOpenAI(
        model=model_id, api_key=api_key, base_url="https://api.openai.com/v1",
        use_responses_api=False, timeout=45, max_retries=1, http_client=http_client,
    )


def validate_model(model, service):
    """Require an actual structured tool call, without executing the tool."""
    phase = "tool binding"
    try:
        tool = next(tool for tool in build_tools(service) if tool.name == "list_inventory")
        probe = model.bind_tools([tool], tool_choice=tool.name)
        phase = "Chat Completions request"
        result = probe.invoke([
            HumanMessage(content="Call list_inventory with an empty JSON object to verify tool calling.")
        ])
    except Exception as exc:
        raise RuntimeError(_openai_diagnostic(exc, phase)) from None
    calls = getattr(result, "tool_calls", [])
    invalid_calls = getattr(result, "invalid_tool_calls", [])
    if (invalid_calls or len(calls) != 1 or calls[0]["name"] != tool.name
            or calls[0]["args"] != {} or not calls[0].get("id")):
        raise RuntimeError(
            "The selected OPENAI_MODEL did not emit the expected structured tool call "
            f"(HTTP request completed; parsed calls={len(calls)}, invalid calls={len(invalid_calls)})."
        )


def _colab_secret(name):
    try:
        from google.colab import userdata
        value = userdata.get(name)
    except Exception:
        raise RuntimeError(f"Enable notebook access to {name} in Colab Secrets.") from None
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"Set {name} in Colab Secrets.")
    return value.strip()


def open_colab_session(*, message_seed=None):
    """Open the existing session with Colab Secrets."""
    return open_session(_colab_secret, message_seed=message_seed)


def _configured_secret(name):
    value = secret(name)
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"Set {name} in the environment or Colab Secrets.")
    return value.strip()


def open_session(load_secret=_configured_secret, *, message_seed=None):
    """Open the shared backend with settings loaded only on the server."""
    if message_seed is None and "SUPPLIER_MESSAGE_SEED" in os.environ:
        try:
            message_seed = int(os.environ["SUPPLIER_MESSAGE_SEED"])
        except ValueError:
            raise ValueError("SUPPLIER_MESSAGE_SEED must be a 32-bit integer.") from None
    if message_seed is not None and (type(message_seed) is not int or not -2147483648 <= message_seed <= 2147483647):
        raise ValueError("SUPPLIER_MESSAGE_SEED must be a 32-bit integer.")
    api_key = load_secret("OPENAI_API_KEY")
    model_id = load_secret("OPENAI_MODEL")
    url = load_secret("SUPABASE_URL")
    key = load_secret("SUPABASE_KEY")
    uri = load_secret("SUPABASE_DB_URI")
    http = httpx.Client(timeout=httpx.Timeout(25, connect=8))
    conn = model = None
    try:
        service = InventoryService(create_client(url, key, options=SyncClientOptions(httpx_client=http)))
        conn, saver = connect_checkpoint(uri)
        session_run(conn, service)
        try:
            model = create_openai_model(model_id, api_key)
        except Exception as exc:
            raise RuntimeError(_openai_diagnostic(exc, "client initialization")) from None
        validate_model(model, service)
        return NotebookSession(service, conn, build_agent(model, service, saver), http, model,
                               message_seed=message_seed)
    except Exception as exc:
        if conn is not None:
            conn.close()
        http.close()
        if model is not None and model.root_client is not None:
            model.root_client.close()
        if isinstance(exc, RuntimeError):
            raise exc from None
        raise RuntimeError("Could not start the notebook session. Check the configured client settings.") from None


def session_run(conn, service):
    """Avoid using separate projects for the PostgREST and operator connections."""
    try:
        row = conn.execute("SELECT run_id, scenario FROM inventory.demo_state WHERE singleton").fetchone()
        state = service.list_inventory()["state"]
    except Exception:
        raise RuntimeError("Could not verify the current exercise through both Supabase connections.") from None
    if row is None or (str(row["run_id"]), row["scenario"]) != (state["run_id"], state["scenario"]):
        raise RuntimeError("The database URI and Supabase API are not reporting the same exercise run.")
    return state


def new_thread_id(run_id, scenario):
    return f"inventory:{UUID(run_id)}:{scenario}:{secrets.token_hex(12)}"


def thread_policy(thread_id, state, mode):
    if mode not in {"analysis", "replenish", "recovery"}:
        raise ValueError("Choose analysis or replenish for a user turn.")
    expected = f"inventory:{state['run_id']}:{state['scenario']}:"
    if not thread_id.startswith(expected) or not re.fullmatch(r"[0-9a-f]{24}", thread_id[len(expected):]):
        raise RuntimeError("This thread belongs to a different run. Use the new thread ID returned after reset.")
    return TurnPolicy(state["run_id"], state["scenario"], mode)


class NotebookSession:
    def __init__(self, service, connection, graph, http, model, *, message_seed=None):
        self.service = service
        self.connection = connection
        self.graph = graph
        self._http = http
        self._model = model
        self._message_seed = message_seed

    def reset(self, scenario):
        # Check both connections before an operator write.
        session_run(self.connection, self.service)
        try:
            run_id = reset_scenario(self.connection, scenario, self._message_seed)
        except Exception:
            raise RuntimeError("Reset outcome uncertain. Check the current exercise run before repeating it.") from None
        state = session_run(self.connection, self.service)
        if state["run_id"] != run_id or state["scenario"] != scenario:
            raise RuntimeError("The run changed during reset. Check the current run before continuing.")
        return new_thread_id(run_id, scenario)

    def _thread(self, thread_id, mode):
        state = session_run(self.connection, self.service)
        policy = thread_policy(thread_id, state, mode)
        config = thread_config(thread_id)
        try:
            checkpoint = self.graph.get_state(config)
        except Exception:
            raise RuntimeError("Could not load the persisted thread. Check the checkpoint connection.") from None
        return config, policy, checkpoint

    def run(self, thread_id, prompt, *, mode="analysis", require_history=False, emit=show_message):
        if mode not in {"analysis", "replenish"}:
            raise ValueError("Use analysis or replenish.")
        config, policy, checkpoint = self._thread(thread_id, mode)
        if require_history and not checkpoint.values.get("messages"):
            raise RuntimeError("No saved conversation for that thread ID. Check the saved ID before continuing.")
        if checkpoint.next:
            raise RuntimeError(
                "The previous turn is incomplete. Check current orders, then use recover_incomplete on this thread."
            )
        stream_turn(self.graph, config, policy, prompt, emit=emit)

    def saved_messages(self, thread_id):
        _, _, snapshot = self._thread(thread_id, "analysis")
        return snapshot.values.get("messages", [])

    def show_saved_history(self, thread_id):
        for message in self.saved_messages(thread_id):
            show_message(message)

    def recover_incomplete(self, thread_id):
        """Recover an interrupted execution with all write tools blocked."""
        config, policy, checkpoint = self._thread(thread_id, "recovery")
        if checkpoint.next:
            stream_turn(self.graph, config, policy)

    def advance_and_receive(self, thread_id, days):
        _, policy, _ = self._thread(thread_id, "analysis")
        if type(days) is not int or days <= 0:
            raise ValueError("Advance by a positive integer number of days.")
        try:
            row = self.connection.execute(
                "SELECT sim_date, received_lines FROM inventory.advance_simulation(%s,%s)",
                (policy.run_id, days),
            ).fetchone()
        except Exception:
            raise RuntimeError("Clock advance outcome uncertain. Check the live date before advancing again.") from None
        return {"sim_date": row["sim_date"].isoformat(), "received_lines": row["received_lines"]}

    def close(self):
        try:
            self.connection.close()
        finally:
            try:
                self._http.close()
            finally:
                if self._model.root_client is not None:
                    self._model.root_client.close()

