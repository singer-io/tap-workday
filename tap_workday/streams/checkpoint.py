"""State helpers for resuming an interrupted FULL_TABLE stream.

Layout in state (only while a stream is mid-load):

    {"bookmarks": {"<stream>": {"full_table_checkpoint": {
        "page": 3, "page_size": 100, "last_key": "<key_value of last row on page 3>"
    }}}}
"""

from singer import get_logger, write_state

LOGGER = get_logger()

CHECKPOINT_KEY = "full_table_checkpoint"


def build_checkpoint(page, page_size, last_key):
    """Build the resume position persisted after a completed page."""
    return {"page": page, "page_size": page_size, "last_key": last_key}


def read_checkpoint(state, stream_id, page_size):
    """Return a trusted checkpoint dict for the stream, or None.

    Saved state is untrusted: anything malformed or tied to a different
    page size is ignored so the caller falls back to a full load.
    """
    bookmarks = state.get("bookmarks") if isinstance(state, dict) else None
    stream_state = bookmarks.get(stream_id) if isinstance(bookmarks, dict) else None
    saved = stream_state.get(CHECKPOINT_KEY) if isinstance(stream_state, dict) else None
    if saved is None:
        return None

    page = saved.get("page") if isinstance(saved, dict) else None
    last_key = saved.get("last_key") if isinstance(saved, dict) else None
    valid = (
        isinstance(page, int) and not isinstance(page, bool) and page >= 1
        and isinstance(last_key, str) and last_key
        and saved.get("page_size") == page_size
    )
    if not valid:
        LOGGER.warning(
            "Ignoring invalid or incompatible checkpoint for stream '%s'; running a full load",
            stream_id,
        )
        return None
    return saved


def write_checkpoint(snapshot, stream_id, checkpoint):
    """Set the checkpoint in `snapshot` and emit it immediately."""
    snapshot.setdefault("bookmarks", {}).setdefault(stream_id, {})[CHECKPOINT_KEY] = checkpoint
    write_state(snapshot)


def clear_checkpoint(stream_id, *states):
    """Remove the stream's checkpoint from each state dict; return True if any was removed.

    A bookmark entry left empty by the removal is dropped too, so a FULL_TABLE
    stream ends with the same state as before checkpointing existed.
    """
    removed = False
    for state in states:
        bookmarks = state.get("bookmarks") if isinstance(state, dict) else None
        stream_state = bookmarks.get(stream_id) if isinstance(bookmarks, dict) else None
        if isinstance(stream_state, dict) and CHECKPOINT_KEY in stream_state:
            del stream_state[CHECKPOINT_KEY]
            removed = True
            if not stream_state:
                del bookmarks[stream_id]
    return removed
