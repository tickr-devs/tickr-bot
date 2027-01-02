"""The sealed exam window (config/research.toml [sealed], backlog R20): every research command
that takes dates or reads dated inputs refuses one that touches it, as a whole, with the cause
`sealed_window`; an input ending the day before the window opens passes."""

from __future__ import annotations

import csv
import json
import tomllib
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal as D

import pytest
from research_helpers import HERE, NY, bar_json, flat, record, series, write_jsonl

from tickr.backtest import __main__ as backtest_cli
from tickr.data.capture import CaptureWriter
from tickr.replay import __main__ as replay_cli
from tickr.replay.errors import MeasuredSlippageError
from tickr.replay.measured import FORMAT as MEASURED_FORMAT
from tickr.replay.measured import OPERATIONS_FORMAT, load_measured_slippage
from tickr.research import report, sealed
from tickr.research.__main__ import COMMANDS, _parser, main
from tickr.research.errors import ResearchSettingsError
from tickr.research.gate import TRADE_COLUMNS
from tickr.research.records import write_records
from tickr.research.sealed import (
    SealedWindowRefused,
    check_command,
    refuse_sealed,
    refuse_sealed_own_records,
    window_from_mapping,
)
from tickr.simulation import __main__ as simulation_cli
from tickr.store import Store
from tickr.types import Quote

ROOT = HERE.parent.parent
CONFIG = ROOT / "config" / "research.toml"
SETTINGS = ["--settings", str(HERE / "research_settings.toml")]
PLACES = ["--replay-settings", str(HERE / "replay_settings.toml"),
          "--config", str(ROOT / "config" / "bot.toml")]
OPEN = date(2026, 6, 30)  # the day before the window opens
SEALED = (date(2026, 7, 1), date(2026, 8, 14), date(2026, 11, 20), date(2027, 1, 4))
BARS = [flat("10.00"), ("10.00", "10.20", "10.00", "10.03"), ("10.03", "10.30", "10.03", "10.30"),
        flat("10.30"), flat("10.40"), flat("10.40")]


def test_the_window_has_one_home_with_the_documented_dates():
    window, zone = sealed.load()
    assert window.ranges == ((date(2026, 7, 1), date(2026, 8, 14)),)
    assert window.every_day_from == date(2026, 11, 20) and zone == NY
    assert sealed.SEALED_FILE == CONFIG


@pytest.mark.parametrize(
    ("first", "last", "hit"),
    [
        (date(2026, 6, 1), OPEN, None),
        (date(2026, 8, 15), date(2026, 11, 19), None),
        (date(2026, 6, 1), date(2026, 12, 31), date(2026, 7, 1)),
        (date(2026, 8, 14), date(2026, 8, 20), date(2026, 8, 14)),
        (date(2026, 9, 1), date(2026, 11, 20), date(2026, 11, 20)),
        (date(2027, 3, 1), date(2027, 3, 2), date(2027, 3, 1)),
    ],
)
def test_a_range_is_refused_on_its_first_sealed_day(first, last, hit):
    window, _ = sealed.load()
    assert window.first_sealed(first, last) == hit
    if hit is None:
        refuse_sealed("range", first=first, last=last)
        return
    with pytest.raises(SealedWindowRefused) as info:
        refuse_sealed("range", first=first, last=last)
    assert (info.value.cause, info.value.day) == ("sealed_window", hit)


def test_a_time_counts_on_its_exchange_date():
    late = datetime(2026, 7, 1, 2, 0, tzinfo=UTC)  # 22:00 New York on 2026-06-30
    refuse_sealed("times", days=[late, OPEN])
    with pytest.raises(SealedWindowRefused):
        refuse_sealed("times", days=[late + timedelta(hours=4)])
    with pytest.raises(SealedWindowRefused, match="2026-08-14"):
        refuse_sealed("days", days=[OPEN, date(2026, 8, 14), OPEN])  # one is enough


def _table(**changes):
    data = tomllib.loads(CONFIG.read_text("utf-8"))
    data["sealed"].update(changes)
    return data


@pytest.mark.parametrize(
    "changes",
    [{"ranges": [["2026-07-01", "2026-08-14"]]}, {"ranges": [[date(2026, 8, 14)]]},
     {"ranges": [[date(2026, 8, 14), date(2026, 7, 1)]]}, {"every_day_from": "2026-11-20"},
     {"surprise": 1}],
)
def test_a_broken_window_is_refused(changes):
    with pytest.raises(ResearchSettingsError):
        window_from_mapping(_table(**changes))
    data = tomllib.loads(CONFIG.read_text("utf-8"))
    del data["sealed"]
    with pytest.raises(ResearchSettingsError):
        window_from_mapping(data)


# One builder per command: the argv of a run whose every input lies on `days`.


def _bars(tmp_path, days):
    rows = [bar_json(b) for day in days for b in series("10:00", BARS, day=day)]
    return str(write_jsonl(tmp_path / "bars.jsonl", rows))


def _decisions(tmp_path, days, name="decisions.jsonl"):
    path = tmp_path / name
    write_records(path, [record("10:02", day=day, low="10.20", high="10.30", stop="10.00",
                                quantity="10") for day in days])
    return str(path)


def _capture(tmp_path, days):
    w = CaptureWriter(tmp_path / "cap", "massive")
    paths = {"quotes": []}
    for day in days:
        t0 = datetime.combine(day, time(10), NY).astimezone(UTC)
        w.on_quote(Quote("ABC", D("10.00"), D("10.02"), D(1), D(1), t0, t0))
        for kind in paths:
            paths[kind].append(str(tmp_path / "cap" / day.isoformat() / f"{kind}.jsonl"))
    w.close()
    return paths


def _database(tmp_path, days, opened=None):
    """One stopped trade closed on each of `days`, opened that day or on `opened`."""
    path = tmp_path / "tickr.sqlite3"
    first = datetime.combine(days[0], time(11), NY)
    store = Store.open(path, busy_timeout_seconds=1, now=lambda: first)
    run = store.start_run(environment="sandbox", config_digest="d", strategy="s",
                          strategy_version="1", code_version="c")
    for n, day in enumerate(days):
        closed = datetime.combine(day, time(11), NY).astimezone(UTC).isoformat()
        start = closed if opened is None else datetime.combine(
            opened, time(11), NY).astimezone(UTC).isoformat()
        with store.transaction():
            store.execute(
                "INSERT INTO trades(trade_id, run_id, symbol, state, entry_quantity, "
                "entry_limit_price, stop_price, planned_loss_usd, opened_at, closed_at, "
                "close_cause) VALUES (?, ?, 'ABC', 'closed', '10', '10.00', '9.80', '2.00', ?, "
                "?, 'stopped-out')", (f"t{n}", run, start, closed))
            for leg, side, limit, price in (("entry", "BUY", "10.00", "10.01"),
                                            ("stop", "SELL", None, "9.70")):
                store.execute(
                    "INSERT INTO orders(client_order_id, trade_id, leg, symbol, side, "
                    "order_type, quantity, limit_price, stop_price, send_state, "
                    "filled_quantity, average_fill_price, updated_at) VALUES (?, ?, ?, 'ABC', "
                    "?, 'LIMIT', '10', ?, '9.80', 'acknowledged', '10', ?, ?)",
                    (f"t{n}-{leg}", f"t{n}", leg, side, limit, price, closed))
    store.close()
    return str(path)


def _strategy_values(tmp_path):
    path = tmp_path / "v.toml"
    path.write_text('[strategy]\nversion = "1"\nedge = "0"\n')
    return str(path)


def _decide(tmp_path, days):
    return ["decide", "--bars", _bars(tmp_path, days), *PLACES, "--strategy",
            "research_helpers", "--values", _strategy_values(tmp_path)]


def _outcomes(tmp_path, days):
    return ["outcomes", "--bars", _bars(tmp_path, days), "--decisions",
            _decisions(tmp_path, days), *SETTINGS, *PLACES]


def _whatif(tmp_path, days):
    return ["whatif", "--bars", _bars(tmp_path, days), "--decisions",
            _decisions(tmp_path, days), *PLACES]


def _observers(tmp_path, days):
    return ["observers", "--bars", _bars(tmp_path, days), "--decisions",
            _decisions(tmp_path, days), *PLACES]


def _diff(tmp_path, days):
    # The candidate is always open: a sealed baseline alone is enough to refuse.
    return ["diff", "--baseline", _decisions(tmp_path, days, "a.jsonl"), "--candidate",
            _decisions(tmp_path, [OPEN], "b.jsonl"), *SETTINGS, *PLACES]


def _refusals(tmp_path, days):
    return ["refusals", "--decisions", _decisions(tmp_path, days), *SETTINGS, *PLACES]


def _latency(tmp_path, days):
    cap = _capture(tmp_path, days)
    return ["latency", "--quotes", *cap["quotes"], *SETTINGS, *PLACES]


def _slippage(tmp_path, days):
    return ["slippage", "--database", _database(tmp_path, days), *SETTINGS, *PLACES]


def _fill_quality(tmp_path, days):
    return ["fill-quality", "--database", _database(tmp_path, days), *SETTINGS, *PLACES]


def _fill_quality_quotes(tmp_path, days):
    return ["fill-quality", "--database", _database(tmp_path / "open", [OPEN]), "--quotes",
            *_capture(tmp_path, days)["quotes"], *SETTINGS, *PLACES]


def _gate_files(tmp_path, days):
    trades = tmp_path / "trades.csv"
    with open(trades, "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(TRADE_COLUMNS)
    covered = tmp_path / "covered.csv"
    covered.write_text("day\n" + "".join(f"{d.isoformat()}\n" for d in days))
    return str(trades), str(covered)


def _gate(tmp_path, days, start=None, end=None):
    trades, covered = _gate_files(tmp_path, days)
    return ["gate", "--trades", trades, "--covered-days", covered,
            "--start", (start or min(days)).isoformat(), "--end", (end or max(days)).isoformat(),
            "--all-sessions-usd", "4000", "--model-version", "v", "--results", "simulated",
            *SETTINGS, *PLACES]


def _sizing(tmp_path, days):
    answers = tmp_path / "answers.csv"
    answers.write_text("outcome,p_a,day,session,result_pct\n" + "".join(
        f"1,0.8,{d.isoformat()},regular,1.0\n" for d in days))
    return ["sizing", "--answers", str(answers), "--all-sessions-usd", "4000", "--min-usd", "500",
            "--max-usd", "1000", *PLACES]


def _calibration(tmp_path, days):
    answers = tmp_path / "answers.csv"
    answers.write_text("p_a,outcome,day\n" + "".join(f"0.8,1,{d.isoformat()}\n" for d in days))
    return ["calibration", "--answers", str(answers), *SETTINGS, *PLACES]


def _gate_covered(tmp_path, days):
    # The range is open; one covered day outside it lies in the window.
    return _gate(tmp_path, days, start=date(2026, 6, 1), end=OPEN)


# Runs that touch a sealed input every command refuses: market data, decision records of the
# strategies, model trades. The execution reports are here only with a market-data file.
REFUSED = {"decide": _decide, "outcomes": _outcomes, "whatif": _whatif,
           "observers": _observers, "diff": _diff, "gate": _gate, "sizing": _sizing,
           "calibration": _calibration,
           "latency": _latency, "fill-quality --quotes": _fill_quality_quotes}
# Execution reports reading only the bot's own order, fill and timing records of sealed days.
OWN_RECORDS = {"refusals": _refusals,
               "slippage": _slippage, "fill-quality": _fill_quality}
ALL = {**REFUSED, **OWN_RECORDS}


def _builder(build):
    def make(where, days):
        where.mkdir(parents=True)
        (where / "open").mkdir()
        return build(where, days)
    return make


@pytest.mark.parametrize("name", sorted(ALL))
def test_every_command_passes_the_day_before_the_window(name, tmp_path):
    build = _builder(ALL[name])
    assert main([*build(tmp_path / "open", [OPEN]), "--out", str(tmp_path / "o")]) == 0


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_a_sealed_input_is_refused(name, tmp_path, capsys):
    build = _builder(REFUSED[name])
    for n, day in enumerate(SEALED):
        out = tmp_path / f"s{n}"
        # Open days around it change nothing: nothing is skipped, the whole run is refused.
        assert main([*build(out / "in", [OPEN, day]), "--out", str(out / "o")]) == 2
        assert "research refused: sealed_window" in capsys.readouterr().err
        assert not (out / "o").exists()


@pytest.mark.parametrize("name", sorted(OWN_RECORDS))
def test_an_execution_report_reads_its_own_records_of_sealed_days(name, tmp_path):
    build = _builder(OWN_RECORDS[name])
    for n, day in enumerate(SEALED):
        out = tmp_path / f"s{n}"
        assert main([*build(out / "in", [OPEN, day]), "--out", str(out / "o")]) == 0


def test_an_execution_report_touching_sealed_market_data_is_refused(tmp_path, capsys):
    # fill-quality on sealed days of its own database passes; a sealed captured quote does not.
    (tmp_path / "db").mkdir()
    (tmp_path / "q").mkdir()
    database = _database(tmp_path / "db", [date(2026, 7, 1)])
    quotes = _capture(tmp_path / "q", [date(2026, 7, 1)])["quotes"]
    base = ["fill-quality", "--database", database, *SETTINGS, *PLACES]
    assert main([*base, "--out", str(tmp_path / "a")]) == 0
    assert main([*base, "--quotes", *quotes, "--out", str(tmp_path / "b")]) == 2
    assert "sealed_window: quotes of records" in capsys.readouterr().err
    assert not (tmp_path / "b").exists()


def _csv(path):
    with open(path, newline="") as handle:
        return {r["day"]: r for r in csv.DictReader(handle)}


def test_slippage_on_a_sealed_day_keeps_slippage_and_withholds_prices_and_pnl(tmp_path):
    (tmp_path / "in").mkdir()
    argv = _slippage(tmp_path / "in", [OPEN, date(2026, 11, 20)])
    assert main([*argv, "--out", str(tmp_path / "o")]) == 0
    trades = _csv(tmp_path / "o" / "slippage_trades.csv")
    sealed_row, open_row = trades["2026-11-20"], trades[OPEN.isoformat()]
    for column in ("stop_price", "stop_fill_price", "entry_price", "realized_loss_usd"):
        assert sealed_row[column] == "" and open_row[column] != ""
    assert sealed_row["slippage_usd"] == open_row["slippage_usd"] != ""
    assert sealed_row["slippage_percent"] != ""
    days = _csv(tmp_path / "o" / "slippage_days.csv")
    assert days["2026-11-20"]["realized_loss_usd"] == ""
    assert days["2026-11-20"]["stop_slippage_percent"] != ""


def test_the_replay_feed_excludes_sealed_days_and_refuses_the_operations_file(tmp_path):
    (tmp_path / "in").mkdir()
    argv = _slippage(tmp_path / "in", [OPEN, date(2026, 11, 20)])
    assert main([*argv, "--out", str(tmp_path / "o")]) == 0
    summary = json.loads((tmp_path / "o" / "slippage_summary.json").read_text())
    assert summary["format"] == MEASURED_FORMAT
    assert summary["days"] == [OPEN.isoformat()] and summary["measured_trades"] == 1
    assert summary["sealed_days_excluded"] == ["2026-11-20"]
    assert summary["realized_loss_usd"] is not None
    operations = json.loads((tmp_path / "o" / "slippage_operations.json").read_text())
    assert operations["format"] == OPERATIONS_FORMAT and operations["measured_trades"] == 2
    assert operations["sealed_days"] == ["2026-11-20"] and operations["realized_loss_usd"] is None
    assert load_measured_slippage(tmp_path / "o" / "slippage_summary.json", 1) >= 0
    with pytest.raises(MeasuredSlippageError, match="never a replay input"):
        load_measured_slippage(tmp_path / "o" / "slippage_operations.json", 1)


def test_fill_quality_on_a_sealed_day_withholds_absolute_prices(tmp_path):
    (tmp_path / "in").mkdir()
    argv = _fill_quality(tmp_path / "in", [OPEN, date(2026, 7, 1)])
    assert main([*argv, "--out", str(tmp_path / "o")]) == 0
    trades = _csv(tmp_path / "o" / "records" / "fill_quality_trades.csv")
    for column in ("entry_limit", "entry_fill"):  # the stop exits have no market exit price
        assert trades["2026-07-01"][column] == "" and trades[OPEN.isoformat()][column] != ""
    assert trades["2026-07-01"]["entry_vs_limit_usd"] != ""


def test_refusals_on_a_sealed_day_count_platform_causes_only(tmp_path):
    (tmp_path / "in").mkdir()
    argv = _refusals(tmp_path / "in", [OPEN, date(2026, 7, 1)])
    assert main([*argv, "--out", str(tmp_path / "o")]) == 0
    with open(tmp_path / "o" / "refusals.csv", newline="") as handle:
        rows = list(csv.DictReader(handle))
    sealed_rows = [r for r in rows if r["day"] == "2026-07-01"]
    assert [(r["strategy"], r["version"], r["role"], r["setup"], r["kind"], r["name"], r["count"])
            for r in sealed_rows] == [("", "", "", "", "platform_refusal", "daily loss ceiling",
                                       "1")]
    assert {r["kind"] for r in rows if r["day"] == OPEN.isoformat()} == {
        "enter", "platform_refusal"}
    assert all(r["strategy"] == "s" for r in rows if r["day"] == OPEN.isoformat())
    summary = json.loads((tmp_path / "o" / "refusals_summary.json").read_text())
    assert summary["platform_only_days"] == ["2026-07-01"]


def test_every_command_is_in_exactly_one_list():
    window, _ = sealed.load()
    parser_commands = set(_parser()._subparsers._group_actions[0].choices)  # noqa: SLF001
    assert parser_commands == COMMANDS
    steps = set(backtest_cli.build_parser()._subparsers._group_actions[0].choices)  # noqa: SLF001
    assert backtest_cli.COMMANDS == {f"backtest {step}" for step in steps}
    steps = set(simulation_cli.build_parser()._subparsers._group_actions[0].choices)  # noqa: SLF001
    assert simulation_cli.COMMANDS == {f"simulation {step}" for step in steps}
    lists = (window.sealed_commands, window.execution_commands, window.live_commands)
    assert frozenset().union(*lists) == (
        COMMANDS | backtest_cli.COMMANDS | simulation_cli.COMMANDS | {replay_cli.COMMAND})
    assert sum(map(len, lists)) == len(frozenset().union(*lists))
    # Only downloads and the Lab may meet a sealed day outside the bot's own records.
    assert window.live_commands == {"backtest fetch-universe", "backtest fetch-daily",
                                    "backtest fetch-minutes", "backtest fetch-all",
                                    "backtest nightly", "backtest lab"}
    assert window.execution_commands == {"fill-quality", "latency", "refusals", "slippage"}
    check_command("gate", COMMANDS)
    with pytest.raises(ResearchSettingsError, match="not in"):
        check_command("surprise", COMMANDS | {"surprise"})
    with pytest.raises(ResearchSettingsError, match="do not exist"):
        check_command("gate", COMMANDS - {"diff"})
    with pytest.raises(ResearchSettingsError, match="both lists"):
        window_from_mapping(_table(sealed_commands=["gate", "latency"]))
    with pytest.raises(ResearchSettingsError, match="both lists"):
        window_from_mapping(_table(live_commands=["gate"]))
    check_command("backtest run", backtest_cli.COMMANDS)
    with pytest.raises(ResearchSettingsError, match="not in"):
        check_command("backtest score", backtest_cli.COMMANDS | {"backtest score"})
    with pytest.raises(ResearchSettingsError, match="do not exist"):
        check_command("backtest run", backtest_cli.COMMANDS - {"backtest lab"})


def test_own_records_of_a_sealed_command_are_refused():
    refuse_sealed_own_records("latency", "--trades", days=[date(2026, 7, 1)])
    with pytest.raises(SealedWindowRefused):
        refuse_sealed_own_records("outcomes", "--decisions", days=[date(2026, 7, 1)])


def test_gate_refuses_an_overlapping_range_before_opening_its_files(tmp_path, capsys):
    argv = ["gate", "--trades", str(tmp_path / "none.csv"), "--covered-days",
            str(tmp_path / "none.csv"), "--start", "2026-06-01", "--end", "2026-07-01",  # absent
            "--all-sessions-usd", "4000", "--model-version", "v", "--results", "simulated",
            *SETTINGS, *PLACES, "--out", str(tmp_path / "o")]
    assert main(argv) == 2
    err = capsys.readouterr().err
    assert "sealed_window: --start..--end" in err and "2026-07-01" in err


def test_gate_refuses_a_covered_day_in_the_window(tmp_path, capsys):
    argv = [*_gate_covered(tmp_path, [OPEN, date(2026, 7, 1)]), "--out", str(tmp_path / "o")]
    assert main(argv) == 2
    assert "sealed_window: --covered-days" in capsys.readouterr().err


# Every contributing record: each time of a record, records that span days, cached summaries, and
# the replay and backtest commands. All records here are made up.


def test_a_quote_counts_on_both_its_times(tmp_path, capsys):
    late = datetime(2026, 6, 30, 23, 59, 59, tzinfo=NY).astimezone(UTC)
    early = late + timedelta(seconds=2)  # 2026-07-01, sealed
    for n, (provider, receipt) in enumerate(((early, late), (late, early))):
        path = write_jsonl(tmp_path / f"q{n}.jsonl", [{
            "symbol": "ABC", "bid": "10.00", "ask": "10.02", "bid_size": "1", "ask_size": "1",
            "provider_time": provider.isoformat(), "receipt_time": receipt.isoformat(),
            "provider": "massive", "source": "stream"}])
        assert main(["latency", "--quotes", str(path), *SETTINGS, *PLACES,
                     "--out", str(tmp_path / "o")]) == 2
        assert "sealed_window: --quotes" in capsys.readouterr().err


def test_gate_refuses_a_trade_that_exits_in_the_window(tmp_path, capsys):
    argv = _gate(tmp_path, [OPEN])
    values = {"trade_id": "t", "symbol": "ABC", "session": "regular",
              "entry_time": "2026-06-30T10:00:00-04:00", "exit_time": "2026-07-01T10:00:00-04:00",
              "notional_usd": "1000", "return_units": "pct_of_notional", "result": "1", "fees": "0",
              "slippage": "0", "spread": "0", "spread_in_result": "true",
              "cost_provenance": "broker_fills", "cost_version": "v"}
    with open(tmp_path / "trades.csv", "w", newline="") as handle:
        writer = csv.DictWriter(handle, TRADE_COLUMNS)
        writer.writeheader()
        writer.writerow({c: values.get(c, "") for c in TRADE_COLUMNS})
    assert main([*argv, "--out", str(tmp_path / "o")]) == 2
    assert "sealed_window: --trades" in capsys.readouterr().err


@pytest.mark.parametrize(("opened", "closed"), [
    (date(2026, 8, 14), date(2026, 8, 17)),  # opened in the window
    (OPEN, date(2026, 8, 17)),  # open and closed outside it, held through it
])
def test_a_trade_held_through_a_sealed_day_is_withheld(tmp_path, opened, closed):
    database = _database(tmp_path, [closed], opened=opened)
    for command in ("slippage", "fill-quality"):
        assert main([command, "--database", database, *SETTINGS, *PLACES,
                     "--out", str(tmp_path / command)]) == 0
    row = _csv(tmp_path / "slippage" / "slippage_trades.csv")[closed.isoformat()]
    assert row["entry_price"] == row["realized_loss_usd"] == "" != row["slippage_usd"]
    day = _csv(tmp_path / "slippage" / "slippage_days.csv")[closed.isoformat()]
    assert day["realized_loss_usd"] == ""
    summary = json.loads((tmp_path / "slippage" / "slippage_summary.json").read_text())
    assert summary["days"] == [] and summary["measured_trades"] == 0
    assert summary["sealed_days_excluded"] == [closed.isoformat()]
    fill = _csv(tmp_path / "fill-quality" / "records" / "fill_quality_trades.csv")
    assert fill[closed.isoformat()]["entry_fill"] == ""


def test_an_unclassified_output_column_is_refused_only_on_a_sealed_day(tmp_path, monkeypatch,
                                                                       capsys):
    monkeypatch.setattr(report, "SLIPPAGE_SHOWN_COLUMNS",
                        report.SLIPPAGE_SHOWN_COLUMNS - {"planned_loss_usd"})
    for name, day, code in (("open", OPEN, 0), ("sealed", date(2026, 7, 1), 2)):
        (tmp_path / name).mkdir()
        out = tmp_path / name / "o"
        assert main([*_slippage(tmp_path / name, [day]), "--out", str(out)]) == code
        assert (out / "slippage_trades.csv").exists() is (code == 0)
    assert "not classified for a sealed day: ['planned_loss_usd']" in capsys.readouterr().err


@pytest.mark.parametrize(("days", "cause"), [
    ([OPEN.isoformat()], None),
    ([OPEN.isoformat(), "2026-07-01"], "sealed_window"),
    ([], "days is not"),
    (None, "days is not"),
    (["June"], "days is not"),
    ([20260630], "days is not"),
])
def test_a_cached_slippage_summary_is_refused_by_the_days_it_was_summed_over(tmp_path, days,
                                                                             cause):
    path = tmp_path / "slippage_summary.json"
    path.write_text(json.dumps({"format": MEASURED_FORMAT, "measured_trades": 5,
                                "stop_slippage_percent": "0.2",
                                **({} if days is None else {"days": days})}))
    if cause is None:
        assert load_measured_slippage(path, 1) == D("0.2")
        return
    with pytest.raises(MeasuredSlippageError, match=cause):
        load_measured_slippage(path, 1)


def test_the_replay_refuses_a_sealed_bar(tmp_path, capsys):
    argv = ["--strategy", "research_helpers", "--values", _strategy_values(tmp_path),
            "--settings", str(HERE / "replay_settings.toml"),
            "--config", str(ROOT / "config" / "bot.toml")]
    assert replay_cli.main(["--bars", _bars(tmp_path, [OPEN]), *argv,
                            "--out", str(tmp_path / "a")]) == 0
    assert replay_cli.main(["--bars", _bars(tmp_path, [OPEN, date(2026, 7, 1)]), *argv,
                            "--out", str(tmp_path / "b")]) == 2
    assert "replay refused: sealed_window: --bars" in capsys.readouterr().err
    assert not (tmp_path / "b").exists()


@pytest.mark.parametrize(("first", "last"), [
    ("2026-06-29", "2026-07-02"),
    ("2026-08-17", "2026-08-18"),  # the session before the first one is sealed
])
def test_a_pool_selection_over_a_sealed_day_is_refused(tmp_path, capsys, first, last):
    assert backtest_cli.main(["--config", str(ROOT / "config" / "bot.toml"), "select", "--out",
                              str(tmp_path), "--first", first, "--last", last]) == 2
    assert "backtest refused: sealed_window: --first..--last" in capsys.readouterr().err
