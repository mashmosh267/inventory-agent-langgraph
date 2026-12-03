"""Generate and check the standalone Colab notebook from local sources."""

import argparse
import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NOTEBOOK = ROOT / "inventory_agent_colab.ipynb"


def source(name):
    text = (ROOT / "inventory_agent" / f"{name}.py").read_text(encoding="utf-8")
    # Earlier notebook cells provide objects normally imported from this package.
    return "\n".join(line for line in text.splitlines() if not line.startswith("from .")).strip()


def cell(name, text, *, markdown=False, inline=False):
    result = {
        "cell_type": "markdown" if markdown else "code",
        "id": name,
        "metadata": {"tags": ["inline-application"]} if inline else {},
        "source": (text.strip() + "\n").splitlines(keepends=True),
    }
    if not markdown:
        result.update(execution_count=None, outputs=[])
    return result


def notebook():
    pins = [line for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
            if line and not line.startswith("#")]
    if not all("==" in pin for pin in pins):
        raise ValueError("The Colab install cell requires exact package pins.")
    install = """import subprocess
import sys
from importlib import metadata

def installed_version(package):
    try:
        return metadata.version(package)
    except metadata.PackageNotFoundError:
        return None

client_modules = {
    "openai": "openai", "langchain_openai": "langchain-openai",
    "langchain_core": "langchain-core", "pydantic": "pydantic",
    "pydantic_core": "pydantic-core", "httpx": "httpx", "httpx2": "httpx2",
    "gradio": "gradio", "gradio_client": "gradio-client",
}
loaded_versions = {
    package: getattr(sys.modules[module], "__version__", None) or installed_version(package)
    for module, package in client_modules.items() if module in sys.modules
}
subprocess.check_call([sys.executable, "-m", "pip", "install",
""" + "".join(f"    {pin!r},\n" for pin in pins) + """])

if any(installed_version(package) != before for package, before in loaded_versions.items()):
    raise RuntimeError("A client package changed after import. Restart the Colab session and run setup again.")
"""
    helpers, inventory_class = source("service").split("\nclass InventoryService:", 1)
    cells = [
        cell("introduction", """# Inventory agent exercise · Stage 3

Use a Python 3.12 Colab runtime. Enable notebook access to these Colab Secrets.

- `OPENAI_API_KEY` and `OPENAI_MODEL` from your OpenAI project. The selected model must emit structured tool calls.
- `SUPABASE_URL` and `SUPABASE_KEY` from your Stage 1 and 2 project. Use the backend service-role key.
- `SUPABASE_DB_URI` from the same project's SSL session pooler on port 5432. Its database role needs access to the pre-applied checkpoint schema and the private exercise operator functions.

Install packages, run the application cells, then open the session. If this runtime already imported the OpenAI SDK or another client package, restart the session after setup upgrades it. Opening the session sends a named, read-only tool-calling probe to OpenAI Chat Completions without executing an inventory tool. Reset only for a fresh scenario. Save the displayed thread ID outside Colab to return to the same conversation after a runtime restart.""", markdown=True),
        cell("setup", install),
        cell("arithmetic-label", "## Deterministic arithmetic and Supabase service", markdown=True),
        cell("arithmetic", helpers, inline=True),
        cell("inventory-service", "class InventoryService:" + inventory_class, inline=True),
        cell("structured-tools-label", "## Typed tools and separate operator utilities", markdown=True),
        cell("structured-tools", source("tools"), inline=True),
        cell("operator-utils", source("notebook"), inline=True),
        cell("graph-label", "## Instructions, graph, and streamed messages", markdown=True),
        cell("graph", source("agent"), inline=True),
        cell("persistence-label", "## Model preflight, thread policy, and database persistence", markdown=True),
        cell("persistence", source("session"), inline=True),
        cell("scenarios-label", "## Scenario prompts and acceptance checks", markdown=True),
        cell("scenarios", source("scenarios"), inline=True),
        cell("gradio-app", source("gradio_ui").split("\n\ndef main():", 1)[0], inline=True),
        cell("open-label", "## Open the Supabase and OpenAI session", markdown=True),
        cell("open-session", """SUPPLIER_MESSAGE_SEED = 0  # 32-bit integer, applied on the next scenario reset
session = open_colab_session(message_seed=SUPPLIER_MESSAGE_SEED)
print("Checkpoint migration and model tool calling verified.")"""),
        cell("gradio-label", """## Launch the Gradio interface

Set `LAUNCH_GRADIO` to `True` and run the next cell. Open the inline app or its Colab proxy link. The controls operate on the shared exercise run. Close the UI before using the operator cells below. To restore a thread after a runtime restart, copy the ID from the app's restore panel before closing the runtime.""", markdown=True),
        cell("launch-gradio", """LAUNCH_GRADIO = False
if globals().get("gradio_app") is not None:
    gradio_app.close()
gradio_app = launch_gradio(session, inline=True) if LAUNCH_GRADIO else None"""),
        cell("reset-label", """## Reset explicitly for a new scenario

Set `RESET_SCENARIO` to one of the five names printed below. A reset clears exercise orders and decisions and creates a new run and thread ID. Leave it blank when restoring a saved conversation.""", markdown=True),
        cell("reset", """RESET_SCENARIO = ""
print("Scenarios:", ", ".join(SCENARIOS))
if RESET_SCENARIO:
    thread_id = session.reset(RESET_SCENARIO)
    print("Save this thread ID for reconnection:", thread_id)"""),
        cell("execute-label", "## Run the selected scenario\n\nSet the flag only for the new run you intend to execute.", markdown=True),
        cell("execute", """RUN_SCENARIO = False
if RUN_SCENARIO:
    mode, prompt = SCENARIOS[RESET_SCENARIO]
    session.run(thread_id, prompt, mode=mode)"""),
        cell("checks-label", "## Inspect outcomes\n\nRun before advancing the clock or adding follow-ups for the initial scenario acceptance checks.", markdown=True),
        cell("outcomes", """CHECK_OUTCOME = False
if CHECK_OUTCOME:
    print(json.dumps(check_outcome(session, thread_id), indent=2, default=str))"""),
        cell("follow-up-label", """## Restore and follow up with the same thread

After runtime restart, rerun the setup, application, and open-session cells. Paste the saved ID below and leave the reset cell blank. Set `FOLLOW_UP_MODE` to `replenish` only when your new prompt explicitly requests replenishment. The default is analysis.""", markdown=True),
        cell("follow-up", """RESTORE_THREAD_ID = ""
FOLLOW_UP_PROMPT = ""
FOLLOW_UP_MODE = "analysis"
if RESTORE_THREAD_ID:
    thread_id = RESTORE_THREAD_ID
    session.show_saved_history(thread_id)
if FOLLOW_UP_PROMPT:
    session.run(thread_id, FOLLOW_UP_PROMPT, mode=FOLLOW_UP_MODE, require_history=True)"""),
        cell("recovery-label", """## Inspect an incomplete turn

If execution stopped during a write, inspect the current database orders before retrying. This optional cell continues an incomplete checkpoint with all writes blocked so the agent can reconcile what happened.""", markdown=True),
        cell("recovery", """RECOVER_INCOMPLETE = False
if RECOVER_INCOMPLETE:
    print(json.dumps(session.service.list_inventory(), indent=2))
    session.recover_incomplete(thread_id)"""),
        cell("clock-label", """## Advance the simulated clock, sell inventory, and receive due orders

Apply the daily sales migration before using this control. The current date is before today's sales. Advancing processes sales through the day before the new date and receives deliveries due on the new date. Deliveries arrive before sales on any processed day.

For the no-order disruption check, reset to March 1 and advance seven days. PAPER has 20 reams left on March 8. Advance two more days to see 20 reams sold March 8 and zero sold March 9. Sales continue past March 15.""", markdown=True),
        cell("clock", """ADVANCE_DAYS = 0
if ADVANCE_DAYS:
    print(session.advance_and_receive(thread_id, ADVANCE_DAYS))"""),
        cell("close-label", "## Close the session connections", markdown=True),
        cell("close", """CLOSE_SESSION = False
if CLOSE_SESSION:
    if globals().get("gradio_app") is not None:
        gradio_app.close()
    session.close()
    print("Connections closed.")"""),
    ]
    return {
        "cells": cells,
        "metadata": {
            "colab": {"provenance": []},
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python", "version": "3.12"},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }


def validate(document):
    ids = {entry["id"] for entry in document["cells"]}
    if len(ids) != len(document["cells"]):
        raise ValueError("Notebook cell IDs must be unique.")
    for entry in document["cells"]:
        if entry["cell_type"] != "code":
            continue
        if entry["execution_count"] is not None or entry["outputs"]:
            raise ValueError("Notebook code cells must have cleared outputs.")
        code = "".join(entry["source"])
        compile(code, entry["id"], "exec")
        for node in ast.walk(ast.parse(code)):
            if isinstance(node, ast.ImportFrom) and (node.level or node.module == "inventory_agent"):
                raise ValueError("Notebook must run without local project modules.")
            if isinstance(node, ast.Import) and any(alias.name.startswith("inventory_agent") for alias in node.names):
                raise ValueError("Notebook must run without local project modules.")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--check", action="store_true", help="Check that the saved notebook matches the sources.")
    options = cli.parse_args()
    document = notebook()
    validate(document)
    rendered = json.dumps(document, ensure_ascii=False, indent=1) + "\n"
    if options.check:
        if not NOTEBOOK.exists() or NOTEBOOK.read_text(encoding="utf-8") != rendered:
            cli.error("Notebook is out of sync. Regenerate it with python scripts/build_colab.py.")
    else:
        NOTEBOOK.write_text(rendered, encoding="utf-8")


if __name__ == "__main__":
    main()

