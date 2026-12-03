"""Exercise Gradio callbacks against checkpoints and an offline inventory."""

from types import SimpleNamespace
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph

from inventory_agent.agent import TurnPolicy
from inventory_agent.gradio_ui import build_gradio_app
from inventory_agent.service import InventoryService
from inventory_agent.session import NotebookSession, new_thread_id
from inventory_agent.tools import build_tools


class Simulation:
    def __init__(self):
        self.state = {"run_id": str(uuid4()), "scenario": "disruption", "sim_date": "2026-03-01"}
        self.budget = "20000.00"
        self.orders = []
        self.writes = []

    def execute(self, *_):
        return SimpleNamespace(fetchone=lambda: self.state.copy())

    def list_inventory(self):
        return {"state": self.state.copy(), "remaining_budget": self.budget, "orders": self.orders}


def test_gradio_restores_checkpoint_and_refreshes_state_after_actions(monkeypatch):
    simulation = Simulation()
    saver = InMemorySaver()

    def request_inventory(_):
        return {"messages": [AIMessage(content="", tool_calls=[
            {"id": "read", "name": "list_inventory", "args": {}}
        ])]}

    def tool_result(_):
        simulation.budget = "19440.00"
        order = {
            "id": str(uuid4()), "supplier": "WEST", "total": "560.00",
            "sent_on": "2026-03-01", "received_on": None,
            "lines": [{"sku": "PAPER", "units": 100, "due_on": "2026-03-04"}],
        }
        simulation.orders = [
            {**order, "run_id": simulation.state["run_id"]}, {**order, "run_id": str(uuid4())},
        ]
        return {"messages": [ToolMessage(content="Tool output", tool_call_id="read")]}

    def answer(_):
        return {"messages": [AIMessage(content="Inventory checked.")]}

    def make_session():
        workflow = StateGraph(MessagesState, context_schema=TurnPolicy)
        workflow.add_node("request_inventory", request_inventory)
        workflow.add_node("tool_result", tool_result)
        workflow.add_node("answer", answer)
        workflow.add_edge(START, "request_inventory")
        workflow.add_edge("request_inventory", "tool_result")
        workflow.add_edge("tool_result", "answer")
        workflow.add_edge("answer", END)
        return NotebookSession(simulation, simulation, workflow.compile(checkpointer=saver), None, None)

    session = make_session()

    def advance(thread_id, days):
        assert thread_id.startswith(f"inventory:{simulation.state['run_id']}:")
        simulation.writes.append(("advance", days))
        simulation.state["sim_date"] = "2026-03-04"
        simulation.orders[0]["received_on"] = "2026-03-04"
        simulation.orders[0]["lines"][0]["received_on"] = "2026-03-04"
        return {"received_lines": 1}

    def reset(scenario):
        simulation.writes.append(("reset", scenario))
        simulation.state.update(run_id=str(uuid4()), scenario=scenario, sim_date="2026-03-01")
        simulation.budget = "20000.00"
        simulation.orders = []
        return new_thread_id(simulation.state["run_id"], scenario)

    monkeypatch.setattr(session, "advance_and_receive", advance)
    monkeypatch.setattr(session, "reset", reset)
    app = build_gradio_app(session)
    callbacks = {event.fn.__name__: event.fn for event in app.fns.values()}
    assert {event.concurrency_id for event in app.fns.values()} == {"inventory-session"}
    assert {event.concurrency_limit for event in app.fns.values()} == {1}
    assert any(component.get_block_name() == "browserstate" for component in app.blocks.values())

    initial = callbacks["load"](None)
    thread = initial[0]
    assert initial[2:6] == ([], "disruption · 2026-03-01", "20000.00", [])
    assert simulation.writes == []

    progress = []
    response = callbacks["send"](
        thread, "Check inventory", "analysis", progress=lambda _, desc: progress.append(desc),
    )
    assert "Agent is executing inventory tools" in progress
    assert response[2] == [
        {"role": "user", "content": "Check inventory"},
        {"role": "assistant", "content": "Inventory checked."},
    ]
    assert response[4] == "19440.00"
    assert len(response[5]) == 1 and response[5][0][3:7] == ["PAPER", 100, "2026-03-04", ""]
    assert simulation.writes == []

    # A rebuilt graph and UI restore the chat from the checkpoint using only the ID.
    rebuilt = build_gradio_app(make_session())
    reload_page = next(event.fn for event in rebuilt.fns.values() if event.fn.__name__ == "load")
    assert reload_page(thread) == response[:6] + ("Ready.",)

    assert "whole number" in callbacks["advance"](thread, 1.5)[6]
    advanced = callbacks["advance"](thread, 3)
    assert advanced[0] == thread and advanced[3] == "disruption · 2026-03-04"
    assert advanced[5][0][6] == "2026-03-04"

    reset_view = callbacks["reset"](thread, "anomaly")
    assert reset_view[0] != thread
    assert reset_view[2:6] == ([], "anomaly · 2026-03-01", "20000.00", [])
    assert "changed" in callbacks["reset"](thread, "budget")[6]
    assert simulation.writes == [("advance", 3), ("reset", "anomaly")]


def test_browser_errors_hide_backend_details_and_refresh():
    simulation = Simulation()
    thread = new_thread_id(simulation.state["run_id"], "disruption")

    def fail(*_, **__):
        simulation.state["sim_date"] = "2026-03-02"
        raise RuntimeError("private credential in upstream error")

    session = SimpleNamespace(service=simulation, run=fail, advance_and_receive=fail,
                              saved_messages=lambda _: [HumanMessage(content="Existing question")])
    app = build_gradio_app(session)
    callbacks = {event.fn.__name__: event.fn for event in app.fns.values()}
    for result in (
        callbacks["send"](thread, "Check inventory", "analysis", progress=lambda *_, **__: None),
        callbacks["advance"](thread, 1),
    ):
        assert result[3] == "disruption · 2026-03-02" and "credential" not in str(result)


def test_operator_actions_stay_outside_the_model_tools():
    tools = {tool.name for tool in build_tools(InventoryService(None))}
    assert not any("reset" in name or "advance" in name for name in tools)


def test_cancelled_order_and_refunded_budget_survive_reload():
    simulation = Simulation()
    thread = new_thread_id(simulation.state["run_id"], "disruption")
    simulation.budget = "19440.00"
    order = {"run_id": simulation.state["run_id"], "id": str(uuid4()), "supplier": "WEST",
             "sent_on": "2026-03-01", "received_on": None, "total": "560.00",
             "lines": [{"sku": "PAPER", "units": 100, "due_on": "2026-03-04"}]}
    simulation.orders = [order]
    messages = []

    def cancel(thread_id, prompt, *, mode, emit):
        assert thread_id == thread and mode == "replenish"
        order.update(cancelled_on="2026-03-03", cancellation_reason="Verified supplier delay")
        simulation.budget = "20000.00"
        messages.extend([HumanMessage(content=prompt), AIMessage(content="Cancelled.")])

    app = build_gradio_app(SimpleNamespace(service=simulation, run=cancel, saved_messages=lambda _: messages))
    callbacks = {event.fn.__name__: event.fn for event in app.fns.values()}
    response = callbacks["send"](thread, f"Cancel purchase order {order['id']}.", "replenish",
                                 progress=lambda *_, **__: None)
    assert response[4] == "20000.00"
    assert response[5][0][2] == "Cancelled"
    assert response[5][0][-2:] == ["2026-03-03", "Verified supplier delay"]
    assert callbacks["load"](thread)[:6] == response[:6]
