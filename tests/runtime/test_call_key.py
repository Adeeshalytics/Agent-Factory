from typing import Any, TypedDict

import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from runtime.tools import call_key


class State(TypedDict, total=False):
    rounds: int


def test_a_retry_repeats_the_key_and_a_new_round_does_not() -> None:
    keys: list[str] = []

    def write(state: State, config: RunnableConfig) -> State:
        keys.append(call_key(config, 1))
        if len(keys) == 1:
            raise ConnectionError("the worker died after the write")
        return {"rounds": state.get("rounds", 0) + 1}

    def again(state: State) -> str:
        return "write" if state["rounds"] < 2 else END

    builder: Any = StateGraph(State)
    builder.add_node("write", write)
    builder.add_edge(START, "write")
    builder.add_conditional_edges("write", again, ["write", END])
    graph = builder.compile(checkpointer=InMemorySaver())
    config: RunnableConfig = {"configurable": {"thread_id": "case-1"}}

    with pytest.raises(ConnectionError):
        graph.invoke({"rounds": 0}, config)
    graph.invoke(None, config)

    first, retried, next_round = keys
    assert first == retried
    assert next_round != first
