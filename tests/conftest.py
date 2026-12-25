import os

# The suite never reads the project .env: on the machine that translates it is
# the live pipeline config, and its leakage into pytest changes the behaviour
# under test. src/config.py honours SUNNY_NO_PROJECT_ENV before it reads the
# file (see there); the import below is what makes the ordering a fact, since
# the env has to be set before src.config is first imported. Import sits after
# every pin.
os.environ['SUNNY_NO_PROJECT_ENV'] = '1'

import pytest  # noqa: E402

import src.config  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _reset_length_calibration():
    # Learned length ratios are module-level state; keep tests independent.
    from src.utils import length_calibration
    length_calibration.reset()
    yield
    length_calibration.reset()
