"""Offline demo: the package runs end to end with no broker, key or network."""

import json

from moomoo_bot import demo


def test_demo_places_a_simulated_trade(capsys):
    assert demo.main(["--days", "1", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["days"] == 1
    assert report["orders"] >= 1
    assert report["fills"] >= 1
    assert report["final_equity"] > 0
