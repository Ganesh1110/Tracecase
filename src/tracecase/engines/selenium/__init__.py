"""Selenium WebDriver engine exports."""

from tracecase.engines.selenium.adapter import (
    SeleniumEngineAdapter,
    SeleniumExecutor,
    SeleniumSession,
    build_selenium_options,
    create_webdriver,
    get_selenium_version,
    is_selenium_installed,
    normalize_selenium_browser,
)
from tracecase.engines.selenium.capabilities import get_selenium_capability_profile
from tracecase.engines.selenium.grid import (
    SeleniumGridNode,
    SeleniumGridStatus,
    generate_grid_compose,
    normalize_grid_url,
    parse_grid_status_payload,
    probe_selenium_grid,
    run_grid_matrix,
)

__all__ = [
    "SeleniumEngineAdapter",
    "SeleniumExecutor",
    "SeleniumGridNode",
    "SeleniumGridStatus",
    "SeleniumSession",
    "build_selenium_options",
    "create_webdriver",
    "generate_grid_compose",
    "get_selenium_capability_profile",
    "get_selenium_version",
    "is_selenium_installed",
    "normalize_grid_url",
    "normalize_selenium_browser",
    "parse_grid_status_payload",
    "probe_selenium_grid",
    "run_grid_matrix",
]
