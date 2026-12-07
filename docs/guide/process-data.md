# Process data

The [`ProcessData`][atonix.ProcessData] resource (`client.process_data`) covers historian
servers, tags, and time-series reads and writes.

## Servers, tags, and archives

=== "Sync"

    ```python
    from itertools import islice

    server = next(iter(client.process_data.get_servers()))

    # First 5 tags, without fetching the whole list.
    tags = list(islice(client.process_data.get_tags_list(server.server_id), 5))

    for archive in client.process_data.get_archives(server.server_id):
        print(archive.name, archive.interval)
    ```

=== "Async"

    ```python
    server = await anext(aiter(client.process_data.get_servers()))

    tags = []
    async for tag in client.process_data.get_tags_list(server.server_id):
        tags.append(tag)
        if len(tags) == 5:
            break

    async for archive in client.process_data.get_archives(server.server_id):
        print(archive.name, archive.interval)
    ```

!!! note
    `anext` and `aiter` are built in from Python 3.10.

## Reading data

[`get_data_for_range`][atonix.ProcessData.get_data_for_range] returns one
[`TagData`][atonix.object_models.processdata.TagData] per tag.

=== "Sync"

    ```python
    from datetime import datetime, timedelta, timezone

    end = datetime.now(timezone.utc)
    results = client.process_data.get_data_for_range(
        server_id=server.server_id,
        start_time=end - timedelta(hours=1),
        end_time=end,
        tag_ids=[t.tag_id for t in tags],
        archive="1min",
    )
    for series in results:
        print(series.tag_id, len(series.values))
    ```

=== "Async"

    ```python
    from datetime import datetime, timedelta, timezone

    end = datetime.now(timezone.utc)
    results = await client.process_data.get_data_for_range(
        server_id=server.server_id,
        start_time=end - timedelta(hours=1),
        end_time=end,
        tag_ids=[t.tag_id for t in tags],
        archive="1min",
    )
    for series in results:
        print(series.tag_id, len(series.values))
    ```

### Archive lookups

A read needs the archive's interval to size the query, so the first read from a server looks up
that server's archives. The result is cached on the client, and later reads from the same server
don't repeat the lookup, whichever archive they use. If you already have an
[`Archive`][atonix.object_models.processdata.Archive] from `get_archives`, pass it instead of a
name to skip the lookup altogether:

```python
archives = {a.name: a for a in client.process_data.get_archives(server.server_id)}
results = client.process_data.get_data_for_range(server.server_id, start, end, tag_ids, archive=archives["1min"])
```

### Per-tag errors

A read can succeed as a whole while some tags fail: the API reports a result per tag, with its
own `http_code` and `error`. A tag ID that doesn't exist, or that you don't have access to, comes
back as a `TagData` with a non-2xx `http_code` and no data. It is logged at ERROR, but it's
still in the returned list, so check [`TagData.ok`][atonix.object_models.processdata.TagData.ok]
before you use a series:

```python
for series in results:
    if not series.ok:
        print(f"{series.tag_id} failed: HTTP {series.http_code} {series.error}")
        continue
    print(series.tag_id, len(series.values))
```

Pass `raise_on_tag_error=True` to raise [`TagDataError`][atonix.TagDataError] instead when any tag
fails. Its `failures` lists the failed tags, and `results` still holds every tag's data:

```python
from atonix import TagDataError

try:
    results = client.process_data.get_data_for_range(server_id, start, end, tag_ids, "1min", raise_on_tag_error=True)
except TagDataError as e:
    for failure in e.failures:
        print(failure.tag_id, failure.http_code, failure.error)
    results = [r for r in e.results if r.ok]
```

When a large read is split into sub-queries, a tag that fails in any of them is reported as
failed, with the first error seen, and keeps the data from the sub-queries that worked.

### Last known value

[`get_adjacent_record`][atonix.ProcessData.get_adjacent_record] finds each tag's stored record
just before (`mode="previous"`, the default) or just after (`mode="next"`) a reference time, so
you don't have to guess a query window. It returns one
[`TagRecord`][atonix.object_models.processdata.TagRecord] per tag:

=== "Sync"

    ```python
    from datetime import datetime, timezone

    records = client.process_data.get_adjacent_record(
        server_id=server.server_id,
        tag_ids=[t.tag_id for t in tags],
        timestamp=datetime.now(timezone.utc),
        archive="raw",
    )
    for record in records:
        if record.ok:
            print(record.tag_id, record.timestamp, record.value)
    ```

=== "Async"

    ```python
    from datetime import datetime, timezone

    records = await client.process_data.get_adjacent_record(
        server_id=server.server_id,
        tag_ids=[t.tag_id for t in tags],
        timestamp=datetime.now(timezone.utc),
        archive="raw",
    )
    ```

As with [range reads](#per-tag-errors), a tag that fails comes back with a non-2xx `http_code`, an `error`, and no
data, so check `record.ok`.

### Large reads

The API caps a single query at 250,000 tag × timestamp points. Bigger reads are split
automatically, by tag group and, when one tag alone is over the limit, by time window. The
per-tag series are stitched back together before they're returned.

Pass `chunk=False` to raise [`QuerySizeError`][atonix.QuerySizeError] instead:

```python
from atonix import QuerySizeError

try:
    client.process_data.get_data_for_range(server_id, start, end, tag_ids, "1min", chunk=False)
except QuerySizeError as e:
    print(e.limit, e.tag_count, e.timestamps_per_tag, e.total_points)
```

## Writing data

!!! warning
    Writes change data in a live tenant. Try them against a non-production environment first.
    You're responsible for any data you write with this library.

[`write_tag_data`][atonix.ProcessData.write_tag_data] takes a list of `TagData` and batches it
to stay under the API's per-call limit (about 30,000 points).

=== "Sync"

    ```python
    from datetime import datetime, timezone

    from atonix.object_models.processdata import TagData

    data = [
        TagData(tag_id="tag-guid", timestamps=[datetime.now(timezone.utc)], values=[10.5], statuses=[0]),
    ]
    client.process_data.write_tag_data(server_id=server.server_id, archive="1min", data=data)
    ```

=== "Async"

    ```python
    await client.process_data.write_tag_data(server_id=server.server_id, archive="1min", data=data)
    ```

## Logging payloads

DEBUG logs only include short summaries (tag and point counts) by default. Set
`ATONIX_LOG_PAYLOADS=1` to log full request and response payloads while debugging.
