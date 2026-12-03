"""Operator utilities kept outside the model tool registry."""

from collections.abc import Mapping
from uuid import UUID


def reset_scenario(operator_connection, scenario: str, message_seed: int | None = None) -> str:
    """Call the private reset with an explicitly supplied privileged psycopg connection."""
    with operator_connection.transaction():
        if message_seed is None:
            row = operator_connection.execute("select inventory.reset_demo(%s) as run_id", (scenario,)).fetchone()
        else:
            row = operator_connection.execute(
                "select inventory.reset_demo(%s,%s) as run_id", (scenario, message_seed)
            ).fetchone()
    return str(row["run_id"] if isinstance(row, Mapping) else row[0])


def receive_due(service, run_id: str) -> int:
    """Receive due lines after the operator advances the Stage 1 clock."""
    return service._rpc("inventory_receive_due", p_run_id=str(UUID(str(run_id))))

