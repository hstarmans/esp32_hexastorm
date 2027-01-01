import pytest

from control._paths import configure_cpython_paths

configure_cpython_paths()


@pytest.fixture(autouse=True, scope="session")
def _mock_z_soft_limits():
    """Use deterministic Z travel limits in tests when mock_config.json is absent.

    Production ``src/root/config.json`` defaults Z to ``[-50.0, 0.0]`` mm, while
    the gitignored local ``mock_config.json`` uses ``[0.0, 100.0]`` mm. Setting
    the in-memory config here keeps CI identical to local test runs without
    changing the real hardware configuration.
    """
    from control import constants

    z_cfg = constants.CONFIG.get("motors", {}).get("z")
    if isinstance(z_cfg, dict):
        orig_min = z_cfg.get("min_mm")
        orig_max = z_cfg.get("max_mm")
        z_cfg["min_mm"] = 0.0
        z_cfg["max_mm"] = 100.0
        try:
            yield
        finally:
            if orig_min is not None:
                z_cfg["min_mm"] = orig_min
            if orig_max is not None:
                z_cfg["max_mm"] = orig_max
    else:
        yield
