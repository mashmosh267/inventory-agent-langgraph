"""Trusted, single-operator browser interface for the inventory exercise."""

import gradio as gr

from .scenarios import SCENARIOS
from .session import new_thread_id, open_session, thread_policy


ORDER_COLUMNS = ["Order", "Supplier", "Status", "SKU", "Units", "Due", "Received", "Order total (USD)",
                 "Cancelled", "Cancellation reason"]


def _current_thread(thread_id, state):
    if not isinstance(thread_id, str):
        return False
    try:
        thread_policy(thread_id, state, "analysis")
    except RuntimeError:
        return False
    return True


def _chat_history(messages):
    history = []
    for message in messages:
        if message.type == "human":
            history.append({"role": "user", "content": message.text})
        elif message.type == "ai" and message.text:
            history.append({"role": "assistant", "content": message.text})
    return history


def _order_rows(inventory):
    return [
        [str(order["id"]), order["supplier"],
         "Cancelled" if order.get("cancelled_on") else
         "Received" if order["received_on"] else "Sent" if order["sent_on"] else "Draft",
         line["sku"], line["units"],
         line.get("due_on") or "", line.get("received_on") or "", order["total"],
         order.get("cancelled_on") or "", order.get("cancellation_reason") or ""]
        for order in inventory["orders"]
        if order["run_id"] == inventory["state"]["run_id"]
        for line in order["lines"]
    ]


def build_gradio_app(session):
    """Build without opening connections or writing simulation data on page load."""
    def refresh(thread_id, status):
        try:
            inventory = session.service.list_inventory()
            state = inventory["state"]
            orders = _order_rows(inventory)
        except Exception:
            return (gr.skip(),) * 3 + ("Unavailable", "Unavailable", [], status + " Refresh failed. Reload to try again.")

        if not _current_thread(thread_id, state):
            if thread_id:
                status += " A new conversation is open for the current run."
            thread_id = new_thread_id(state["run_id"], state["scenario"])
        try:
            history = _chat_history(session.saved_messages(thread_id))
        except Exception:
            history = []
            status += " Conversation unavailable. Reload to try again."
        return (thread_id, thread_id, history, f"{state['scenario']} · {state['sim_date']}",
                inventory["remaining_budget"], orders, status)

    def load(thread_id):
        return refresh(thread_id, "Ready.")

    def restore(thread_id, requested):
        try:
            requested = requested.strip()
            if not session.saved_messages(requested):
                return refresh(thread_id, "No saved conversation for that thread in the current run.")
        except Exception:
            return refresh(thread_id, "Could not restore that thread for the current run.")
        return refresh(requested, "Thread restored.")

    def send(thread_id, message, mode, progress=gr.Progress()):
        if not message or not message.strip():
            return (*refresh(thread_id, "Enter a message."), gr.skip())
        status = "Response complete."
        try:
            progress(0, desc="Agent is processing your message")

            def report(message):
                if getattr(message, "tool_calls", None):
                    progress(0, desc="Agent is executing inventory tools")
                elif message.type == "tool":
                    progress(0, desc="Agent is processing tool results")

            session.run(thread_id, message.strip(), mode=mode, emit=report)
        except Exception:
            status = "Turn stopped. Check current orders and the conversation before retrying."
        return (*refresh(thread_id, status), "")

    def reset(thread_id, scenario):
        status = "Scenario reset."
        try:
            state = session.service.list_inventory()["state"]
            if scenario not in SCENARIOS or not _current_thread(thread_id, state):
                return refresh(thread_id, "Run or selection changed. Review the current run before resetting.")
            thread_id = session.reset(scenario)
        except Exception:
            status = "Reset could not be verified. Check the current run before retrying."
        return refresh(thread_id, status)

    def advance(thread_id, days):
        if type(days) not in (int, float) or not 1 <= days <= 2147483647 or days != int(days):
            return refresh(thread_id, "Enter a positive whole number of days.")
        try:
            result = session.advance_and_receive(thread_id, int(days))
            status = f"Clock advanced and daily sales recorded. Received {result['received_lines']} order lines."
        except Exception:
            status = "Clock or receipt outcome could not be verified. Check the date and orders before retrying."
        return refresh(thread_id, status)

    with gr.Blocks(title="Inventory agent", analytics_enabled=False) as app:
        thread = gr.BrowserState()
        gr.Markdown("# Inventory agent")
        with gr.Row():
            simulated_date = gr.Textbox(label="Current scenario and simulated date", interactive=False)
            budget = gr.Textbox(label="Remaining budget (USD)", interactive=False)
        status = gr.Textbox(label="Status", value="Loading current run…", interactive=False)
        with gr.Row():
            with gr.Column(scale=2):
                chat = gr.Chatbot(label="Conversation", render_markdown=False, sanitize_html=True)
                message = gr.Textbox(label="Message", lines=2)
                with gr.Row():
                    mode = gr.Radio(["analysis", "replenish"], value="analysis", label="Turn mode")
                    send_button = gr.Button("Send", variant="primary")
            with gr.Column():
                gr.Markdown("## Simulation controls")
                scenario = gr.Dropdown(list(SCENARIOS), label="Scenario to start", allow_custom_value=False)
                reset_button = gr.Button("Reset scenario and clear orders")
                days = gr.Number(value=1, label="Days to advance")
                advance_button = gr.Button("Advance clock and receive due orders")
                with gr.Accordion("Restore a saved thread", open=False):
                    thread_display = gr.Textbox(label="Current thread ID", interactive=False)
                    requested_thread = gr.Textbox(label="Saved thread ID")
                    restore_button = gr.Button("Restore")
        orders = gr.Dataframe(
            headers=ORDER_COLUMNS, datatype=["str"] * len(ORDER_COLUMNS),
            label="Current run purchase orders", interactive=False, wrap=True,
        )
        outputs = [thread, thread_display, chat, simulated_date, budget, orders, status]
        # One queue group covers all reads and writes across browser tabs.
        event = dict(concurrency_id="inventory-session", concurrency_limit=1, api_visibility="private")
        app.load(load, [thread], outputs, **event)
        gr.on([send_button.click, message.submit], send, [thread, message, mode],
              [*outputs, message], **event)
        reset_button.click(reset, [thread, scenario], outputs, **event)
        advance_button.click(advance, [thread, days], outputs, **event)
        restore_button.click(restore, [thread, requested_thread], outputs, **event)
    return app.queue(max_size=8)


def launch_gradio(session, *, inline=False):
    app = build_gradio_app(session)
    app.launch(
        inline=inline, prevent_thread_lock=inline, inbrowser=not inline,
        server_name="127.0.0.1", share=False, ssr_mode=False, show_error=False,
        enable_monitoring=False, run_history=False,
    )
    return app


def main():
    try:
        session = open_session()
    except Exception:
        raise SystemExit("Could not open the inventory backend. Check the configured secrets and connections.") from None
    try:
        launch_gradio(session)
    finally:
        session.close()


if __name__ == "__main__":
    main()
