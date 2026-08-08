"""Where LangGraph saves a paused request's state: its Postgres checkpointer (app/graph/checkpointer.py).

Needs the database running with the checkpointer's tables created (`python -m app.graph.checkpointer`, see README).
"""

from fastapi import FastAPI

from app.graph.checkpointer import open_checkpointer


def test_saved_state_goes_to_the_apps_database(app: FastAPI) -> None:
    with open_checkpointer(app.state.settings.database_url) as checkpointer:
        assert checkpointer.get_tuple({"configurable": {"thread_id": "999999999:1"}}) is None
