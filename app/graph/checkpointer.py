"""Where LangGraph saves a request's state while it waits for the patient: its Postgres checkpointer.

Each run opens its own connection and closes it when it ends, so nothing is kept open between requests.
The checkpointer keeps its state in its own tables. Create them once, after the app's tables:

    python -m app.graph.checkpointer
"""

from contextlib import AbstractContextManager

from langgraph.checkpoint.postgres import PostgresSaver
from sqlalchemy.engine import make_url

from app.config import get_settings


def open_checkpointer(database_url: str) -> AbstractContextManager[PostgresSaver]:
    """A Postgres checkpointer on its own connection, closed when the with-block ends.

    `database_url` is the app's SQLAlchemy URL (postgresql+psycopg://...); psycopg wants it without the driver.
    """
    url = make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)
    return PostgresSaver.from_conn_string(url)


if __name__ == "__main__":
    with open_checkpointer(get_settings().database_url) as checkpointer:
        checkpointer.setup()
    print("The checkpointer's tables are ready.")
