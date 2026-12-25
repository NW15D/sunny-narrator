"""SUNNY_NO_PROJECT_ENV: the switch that keeps the suite away from the live .env.

On the machine that translates, the project .env is the production config
(PARALLEL_STAGES=2, COVERAGE_CHECK=fix, DEBUG=1, ...). src/config.py calls
load_dotenv() on every Config(), so without the switch the suite tests that
config instead of the code defaults. The switch itself (a real environment
variable, checked before the file is read, so the file cannot disable its own
reading; a presence flag, any non-empty value, '0' included, skips) and both
directions are pinned here.

Adapted for this branch: Config() loads the .env directly, so the tests drive
_config via Config(env_path=...) rather than a module-level fill function.
"""
import os

import src.config as config


NAME = 'SUNNY_TEST_DOTENV_NAME'


def _env_file(tmp_path, value='from-file'):
    path = tmp_path / '.env'
    path.write_text(f'{NAME}={value}\n', encoding='utf-8')
    return path


def test_the_suite_runs_with_the_switch_on():
    # tests/conftest.py sets it before src.config is first imported; a run
    # without conftest is not the suite this switch exists for.
    assert os.environ.get('SUNNY_NO_PROJECT_ENV')


def test_the_switch_skips_the_file(tmp_path, monkeypatch):
    monkeypatch.delenv(NAME, raising=False)
    monkeypatch.setenv('SUNNY_NO_PROJECT_ENV', '1')
    config.Config(env_path=str(_env_file(tmp_path)))
    assert NAME not in os.environ


def test_without_the_switch_the_file_fills_an_unset_name(tmp_path, monkeypatch):
    monkeypatch.delenv(NAME, raising=False)
    monkeypatch.delenv('SUNNY_NO_PROJECT_ENV', raising=False)
    config.Config(env_path=str(_env_file(tmp_path)))
    assert os.environ[NAME] == 'from-file'


def test_a_real_variable_still_wins_over_the_file(tmp_path, monkeypatch):
    monkeypatch.setenv(NAME, 'from-environment')
    monkeypatch.delenv('SUNNY_NO_PROJECT_ENV', raising=False)
    config.Config(env_path=str(_env_file(tmp_path)))
    assert os.environ[NAME] == 'from-environment'


def test_the_file_cannot_disable_its_own_reading(tmp_path, monkeypatch):
    # The switch is read from the environment before the file is parsed, so a
    # SUNNY_NO_PROJECT_ENV line inside .env must not take effect for THIS pass.
    monkeypatch.delenv('SUNNY_NO_PROJECT_ENV', raising=False)
    monkeypatch.delenv(NAME, raising=False)
    path = _env_file(tmp_path)
    with open(path, 'a', encoding='utf-8') as f:
        f.write('SUNNY_NO_PROJECT_ENV=1\n')
    config.Config(env_path=str(path))
    assert os.environ[NAME] == 'from-file'
