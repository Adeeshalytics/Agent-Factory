# Context store

```sh
docker compose --profile context up -d --build --wait
```

It starts with a made-up history of 20 customers. Agents work without it, and say what they do not
know. After an update from a version without documents, create Keycloak anew, so that it reads its new scopes:

```sh
docker compose up -d --force-recreate --wait keycloak
```

| Feature | Too old after |
| --- | --- |
| `txn_count_24h`, `amount_vs_usual`, `new_device` | 15 minutes |
| `avg_amount_30d`, `countries_7d` | 1 day |

The [definitions](../context-store/context_store/features.py) are SQL. Each has a version, which is a hash of its
calculation, type and age limit. An agent is built for one version and does not use values of another.

## From a payment to a feature

1. Live payments arrive in the Kafka topic `transactions`. Each batch is saved as a raw file first, like the history.
2. Pandera checks every row. Bad rows go to the table `quarantine` with a reason.
3. Every 60 seconds (`REFRESH_SECONDS`) the features are calculated for all customers. Earlier values are kept.
4. Feast hands out the latest ones.

**Event time:** a value is true for the moment up to which all payments have been read, not for the time of the
calculation. If Kafka is down, or the reader has fallen behind, that moment stands still, and the features become too old
instead of looking new. A payment that arrives late counts from then on, and changes no earlier value.

**Stopped batches:** if more than a tenth of a batch is bad, and at least 5 rows, none of it is used. The event time stands
still until somebody decides:

```sh
alias store='docker compose exec context-jobs .venv/bin/python -m context_store'
store batches
store accept <batch>   # use the good rows
store drop <batch>     # use none
```

## Try it

```sh
store pay customer-3 7000 FR new-phone
curl -X POST http://127.0.0.1:58003/read -H "Content-Type: application/json" -d '{"customer_id": "customer-3"}'
```

A case that was started before keeps the old figures under `GET /v1/cases/{id}/context`, and a new one gets the new
ones. `store seed` adds a new history, for when the first has become too old to compare with.

## Documents

The [policy of the made-up bank](../context-store/documents/fraud-policy) is split by section and stored with vectors in
PostgreSQL. An agent names a collection and what to look for:

```yaml
context:
  documents:
    collection: fraud-policy
    top_k: 4
    query: "How to rate a fraud alert. Payments for: {transactions.note}"
```

- **Search:** full text and vectors each find up to 20 passages. Reciprocal rank fusion joins them, and a cross-encoder
  picks the best. Both models are small, run on the processor and are part of the image.
- **Access:** the query first selects the documents that the reader may read, and everything after that only sees those.
  The reader is the client that started the case. A new document can be read by nobody until it is granted.
- **Sign-in:** a search needs a token with the audience `context-store` and the scope `documents.search`. An agent signs
  in as itself and names the reader, because the reader's own token has long expired when a case is retried.
- **Citations:** the model has to cite with a claim, a passage and a quote. A citation is dropped unless the passage was
  found for this case and holds the quoted words. The analyst sees how many were dropped and why, but not what they
  claimed.

```sh
store readers
store revoke fraud-policy/alert-handling '*'       # * is everyone, counts from the next search on
store grant fraud-policy/alert-handling '*'
store documents fraud-policy documents/fraud-policy   # make the collection equal to a folder
```

A case keeps the passages it was shown, so an old decision still shows them after access was revoked or the text has
changed.

## Lineage

Every value carries the id of the calculation it comes from. Marquez shows that run, and what it was made from, at
<http://127.0.0.1:58096> in the namespace `context`. Feast reports its own steps there too. The file of each batch is the
version of its dataset.

## Limits

- One reader and one topic partition. All customers are calculated each time, and old values are never deleted.
- The features need no sign-in. Like the tool servers, they are only for the network of the agents.
- Every vector is compared, without an index. An index would look for neighbours before it knows who is asking.
- The citation check compares words. Whether they support the claim, the analyst has to judge.
- Whoever may see a case sees the passages it was shown.
- The models only know English.
- The raw files are in RustFS, because the images of MinIO are no longer published. Anything with an S3 interface works.

The object storage listens on port 59000, Kafka on 59092, the store on 58003, and Marquez on 58095 and 58096.
