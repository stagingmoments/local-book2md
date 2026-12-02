import sys

import pytest

from pdf_to_md.power_guard import ES_CONTINUOUS, ES_SYSTEM_REQUIRED, SystemSleepGuard


def test_system_sleep_guard_sets_system_required_only_and_releases_on_exit():
    calls: list[int] = []

    def fake_set_state(flags: int) -> int:
        calls.append(flags)
        return ES_CONTINUOUS

    with SystemSleepGuard(enabled=True, set_state_fn=fake_set_state) as guard:
        assert guard._active is True
        assert calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED]
        # Must NOT block monitor power-off (ES_DISPLAY_REQUIRED = 0x2)
        assert (calls[0] & 0x00000002) == 0

    assert calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED, ES_CONTINUOUS]
    assert guard._active is False


def test_system_sleep_guard_releases_even_on_exception_and_handles_real_win32():
    calls: list[int] = []

    def fake_set_state(flags: int) -> int:
        calls.append(flags)
        return ES_CONTINUOUS

    with pytest.raises(RuntimeError):
        with SystemSleepGuard(enabled=True, set_state_fn=fake_set_state):
            raise RuntimeError("boom")

    assert calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED, ES_CONTINUOUS]

    if sys.platform == "win32":
        with SystemSleepGuard(enabled=True) as real_guard:
            assert real_guard._active is True
        assert real_guard._active is False
