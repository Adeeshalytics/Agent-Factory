import os
from collections.abc import Iterator
from contextlib import AbstractContextManager
from uuid import uuid4

import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.postgres import PostgresSaver

DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql://postgres:postgres@127.0.0.1:55432/agent"
)


def connect() -> AbstractContextManager[PostgresSaver]:
    return PostgresSaver.from_conn_string(DATABASE_URL)


@pytest.fixture(scope="session")
def checkpoint_tables() -> None:
    with connect() as saver:
        saver.setup()


@pytest.fixture
def saver(checkpoint_tables: None) -> Iterator[PostgresSaver]:
    with connect() as saver:
        yield saver


@pytest.fixture
def config(checkpoint_tables: None) -> RunnableConfig:
    return {"configurable": {"thread_id": str(uuid4())}}
