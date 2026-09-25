import pytest


def pytest_addoption(parser):
    parser.addoption("--runslow", action="store_true", default=False, help="slow マークのテストも実行する")


def pytest_collection_modifyitems(config, items):
    if config.getoption("--runslow"):
        return
    skip = pytest.mark.skip(reason="--runslow 指定時のみ実行")
    for item in items:
        if "slow" in item.keywords:
            item.add_marker(skip)
