"""Tells an OpenLineage collector which data was made from which. Holds names only, no data."""

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import cache

from openlineage.client import OpenLineageClient
from openlineage.client.event_v2 import (
    InputDataset,
    Job,
    OutputDataset,
    Run,
    RunEvent,
    RunState,
)
from openlineage.client.facet_v2 import DatasetFacet, dataset_version_dataset
from openlineage.client.transport.http import HttpConfig, HttpTransport
from openlineage.client.uuid import generate_new_uuid

log = logging.getLogger(__name__)

# Feast names its own datasets in the same place, so the two parts of the trail join up.
NAMESPACE = "context"


class Lineage:
    def __init__(self, url: str) -> None:
        self._url = url

    @contextmanager
    def run(
        self, job: str, inputs: Mapping[str, str | None], outputs: Mapping[str, str | None]
    ) -> Iterator[str]:
        """Report the work done inside. Gives the id of the run.

        Every dataset comes with the version of it that was used or made, if it has versions.
        """
        run_id = str(generate_new_uuid())
        self._send(RunState.START, job, run_id, inputs, outputs)
        try:
            yield run_id
        except BaseException:
            self._send(RunState.FAIL, job, run_id, inputs, outputs)
            raise
        self._send(RunState.COMPLETE, job, run_id, inputs, outputs)

    def _send(
        self,
        state: RunState,
        job: str,
        run_id: str,
        inputs: Mapping[str, str | None],
        outputs: Mapping[str, str | None],
    ) -> None:
        if not self._url:
            return
        event = RunEvent(
            eventTime=datetime.now(UTC).isoformat(),
            eventType=state,
            run=Run(runId=run_id),
            job=Job(namespace=NAMESPACE, name=job),
            producer="https://github.com/Adeeshalytics/Agent-Factory",
            inputs=[InputDataset(NAMESPACE, n, facets=_facets(v)) for n, v in inputs.items()],
            outputs=[OutputDataset(NAMESPACE, n, facets=_facets(v)) for n, v in outputs.items()],
        )
        try:
            _client(self._url).emit(event)
        except Exception as error:
            # The figures are right without it. Only their history has a gap.
            log.warning("the lineage of %s was not saved: %s", job, type(error).__name__)


def _facets(version: str | None) -> dict[str, DatasetFacet]:
    if version is None:
        return {}
    return {"version": dataset_version_dataset.DatasetVersionDatasetFacet(datasetVersion=version)}


@cache
def _client(url: str) -> OpenLineageClient:
    return OpenLineageClient(transport=HttpTransport(HttpConfig(url=url, timeout=5)))
