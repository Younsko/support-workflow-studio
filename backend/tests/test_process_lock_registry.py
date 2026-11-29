import asyncio
import gc
import weakref
from uuid import uuid4

import pytest
from app import main


@pytest.mark.parametrize(
    "registry_name",
    ("WORKFLOW_LOCKS", "PUBLISH_LOCKS", "DECISION_LOCKS"),
)
def test_idle_per_record_locks_are_not_retained(registry_name: str) -> None:
    registry = getattr(main, registry_name)
    key = f"test-lock-{uuid4().hex}"
    lock = asyncio.Lock()
    lock_ref = weakref.ref(lock)
    registry[key] = lock

    assert registry[key] is lock

    del lock
    gc.collect()

    assert lock_ref() is None
    assert key not in registry
