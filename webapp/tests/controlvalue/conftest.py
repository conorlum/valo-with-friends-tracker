import pytest


@pytest.fixture(autouse=True)
def clear_cache():
    from app.services import control_value_store

    control_value_store.clear_cache()
    yield
    control_value_store.clear_cache()
