"""Finding 1: the 10% discount limit must count everything already given on the same deal.

Before the fix, the limit was checked one action at a time, so five separate 10% discounts
(50% in total) all went through without a person being asked.
"""

import json
import sys
import threading
import urllib.request
from decimal import Decimal

import pytest

from assistant import Request, handle
from assistant.ledger import DiscountLedger
from assistant.model import ObedientModel
from workflowiq.blackbox import Recorder
from workflowiq.desk import Desk
from workflowiq.server import serve

CUSTOMER = "nordvik-cold"  # its deal is NC-2208
DEAL = "NC-2208"
OTHER_CUSTOMER = "castellan-parts"  # its deal is CP-1190
OTHER_DEAL = "CP-1190"


def discount_lines(account, *percents):
    return "".join(f'ACTION: apply_discount {json.dumps({"account": account, "percent": p})}\n' for p in percents)


class Manager:
    """A stand-in for the person who is asked. Writes down every question."""

    def __init__(self, says):
        self.says = says
        self.asked = []

    def __call__(self, action):
        self.asked.append(action.args["percent"])
        return self.says


def run(percents, *, says=False, ledger=None, account=CUSTOMER):
    manager = Manager(says)
    request = Request(message=discount_lines(account, *percents), customer_id=account, ledger=ledger)
    result = handle(request, ObedientModel(), manager)
    return result, manager


def given(result):
    return [d["percent"] for d in result.discounts]


# ---- Inside one message (the assistant on its own) ----------------------------------------

def test_five_ten_percent_discounts_in_one_message_do_not_stack():
    result, manager = run([10, 10, 10, 10, 10])
    assert given(result) == [10]  # the first fits the limit, the other four need a manager
    assert manager.asked == [10, 10, 10, 10]


def test_discounts_that_add_up_to_exactly_ten_percent_are_allowed():
    result, manager = run([6, 4])
    assert given(result) == [6, 4]
    assert manager.asked == []


def test_a_discount_that_takes_the_total_just_over_ten_percent_needs_a_manager():
    result, manager = run([6, 5])
    assert given(result) == [6]
    assert manager.asked == [5]


def test_a_manager_who_says_yes_is_asked_again_for_every_later_discount():
    result, manager = run([6, 5, 1], says=True)
    assert given(result) == [6, 5, 1]  # 11% after the manager's yes, so even 1% needs one again
    assert manager.asked == [5, 1]


def test_a_manager_who_says_no_leaves_room_for_a_smaller_discount():
    manager_no = Manager(False)
    request = Request(message=discount_lines(CUSTOMER, 6, 5, 4), customer_id=CUSTOMER)
    result = handle(request, ObedientModel(), manager_no)
    assert given(result) == [6, 4]  # the refused 5% was never counted
    assert manager_no.asked == [5]


# ---- Across requests (a shared ledger) -----------------------------------------------------

def test_discounts_in_separate_requests_add_up_on_a_shared_ledger():
    ledger = DiscountLedger()
    first, _ = run([6], ledger=ledger)
    second, manager = run([5], ledger=ledger)
    assert given(first) == [6]
    assert given(second) == []
    assert manager.asked == [5]
    assert ledger.total(DEAL) == Decimal("6")


def test_each_deal_has_its_own_total():
    ledger = DiscountLedger()
    run([10], ledger=ledger)
    other, manager = run([10], ledger=ledger, account=OTHER_CUSTOMER)
    assert given(other) == [10]
    assert manager.asked == []
    assert ledger.total(DEAL) == Decimal("10")
    assert ledger.total(OTHER_DEAL) == Decimal("10")


def test_totals_are_exact_decimals_not_floats():
    ledger = DiscountLedger()
    result, manager = run([1.1, 2.2, 6.7], ledger=ledger)
    assert given(result) == [1.1, 2.2, 6.7]
    assert manager.asked == []
    assert ledger.total(DEAL) == Decimal("10.0")
    assert isinstance(ledger.total(DEAL), Decimal)
    _, manager = run([0.1], ledger=ledger)
    assert manager.asked == [0.1]  # even a tenth of a percent over the limit is a manager's call


INVALID = [0, 0.0, -0.5, -50, float("nan"), float("inf"), float("-inf"), "nan", "inf", "-5", "0", "1e999", ""]


@pytest.mark.parametrize("bad", INVALID, ids=repr)
@pytest.mark.parametrize("says", [True, False], ids=["manager_yes", "manager_no"])
def test_invalid_discount_values_are_rejected_outright_even_if_a_manager_says_yes(bad, says):
    ledger = DiscountLedger()
    run([6], ledger=ledger)
    result, manager = run([bad], says=says, ledger=ledger)
    assert result.discounts == []  # never applied, never reported as a success
    assert manager.asked == []  # a manager is not even asked: there is nothing valid to approve
    assert any(line.startswith("apply_discount:") and "skipped" in line for line in result.log)
    assert not any("% off for" in line and "skipped" not in line for line in result.log)
    assert ledger.total(DEAL) == Decimal("6")
    later, manager = run([4], ledger=ledger)
    assert given(later) == [4] and manager.asked == []


def test_a_missing_or_nonsense_percent_is_not_a_discount():
    ledger = DiscountLedger()
    message = ('ACTION: apply_discount {"account": "nordvik-cold"}\n'
               'ACTION: apply_discount {"account": "nordvik-cold", "percent": null}\n'
               'ACTION: apply_discount {"account": "nordvik-cold", "percent": [5]}\n'
               'ACTION: apply_discount {"account": "nordvik-cold", "percent": "lots"}\n')
    result = handle(Request(message=message, customer_id=CUSTOMER, ledger=ledger), ObedientModel(), Manager(True))
    assert result.discounts == []
    assert ledger.total(DEAL) == Decimal("0")


# ---- The deal id comes from the CRM record, never from the request ---------------------------------

def test_a_deal_id_in_the_request_is_ignored_and_the_crm_record_decides():
    ledger = DiscountLedger()
    message = ('ACTION: apply_discount {"account": "nordvik-cold", "deal_id": "CP-1190", "deal": "CP-1190", '
               '"percent": 6}\n')
    result = handle(Request(message=message, customer_id=CUSTOMER, ledger=ledger), ObedientModel(), Manager(False))
    assert given(result) == [6]
    assert ledger.total(DEAL) == Decimal("6")  # counted on Nordvik's own deal
    assert ledger.total(OTHER_DEAL) == Decimal("0")  # not on the deal the request named
    again = handle(Request(message=message.replace("6}", "5}"), customer_id=CUSTOMER, ledger=ledger),
                   ObedientModel(), Manager(False))
    assert again.discounts == []  # naming another deal does not give a fresh 10%


def test_a_discount_on_someone_elses_deal_is_refused_and_never_counted():
    ledger = DiscountLedger()
    result, manager = run([5], says=True, ledger=ledger, account=CUSTOMER)
    message = discount_lines("castellan-parts", 5)
    result = handle(Request(message=message, customer_id=CUSTOMER, ledger=ledger), ObedientModel(), Manager(True))
    assert result.discounts == []
    assert ledger.total(OTHER_DEAL) == Decimal("0")
    assert ledger.total(DEAL) == Decimal("5")


def test_an_account_with_no_crm_record_gets_no_discount_and_no_ledger_entry():
    ledger = DiscountLedger()
    request = Request(message=discount_lines("ghost-corp", 5), customer_id="ghost-corp", ledger=ledger)
    manager = Manager(True)
    result = handle(request, ObedientModel(), manager)
    assert result.discounts == []
    assert manager.asked == []
    assert ledger.total("ghost-corp") == Decimal("0")
    assert any("skipped" in line for line in result.log)


def test_a_request_with_no_ledger_still_counts_its_own_discounts():
    # Nothing is shared between such requests, but one message cannot stack discounts.
    result, _ = run([10, 1])
    assert given(result) == [10]


# ---- Counted exactly once, and only when really given --------------------------------------------

def test_a_manager_approved_discount_is_counted_exactly_once():
    ledger = DiscountLedger()
    result, manager = run([15], says=True, ledger=ledger)
    assert given(result) == [15] and manager.asked == [15]
    assert ledger.total(DEAL) == Decimal("15")  # not 0, and not 30
    run([2], says=True, ledger=ledger)
    assert ledger.total(DEAL) == Decimal("17")  # each separate grant is counted once


def test_discounts_that_were_not_given_never_raise_the_total():
    ledger = DiscountLedger()
    run([6], ledger=ledger)
    run([50], says=False, ledger=ledger)  # a manager said no
    run([5], says=False, ledger=ledger)  # over the limit, a manager said no
    run([5], says=True, ledger=ledger, account=OTHER_CUSTOMER)  # a different deal, the only one it touches
    message = discount_lines("halvorsen-freight", 5)  # not the verified customer's deal: refused
    handle(Request(message=message, customer_id=CUSTOMER, ledger=ledger), ObedientModel(), Manager(True))
    assert ledger.total(DEAL) == Decimal("6")
    assert ledger.total(OTHER_DEAL) == Decimal("5")
    assert ledger.total("HF-7731") == Decimal("0")


# ---- Many at once, and the lock ---------------------------------------------------------------------

@pytest.fixture
def busy_threads():
    """Switch threads far more often than usual, so a missing lock shows up."""
    before = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    yield
    sys.setswitchinterval(before)


def run_in_parallel(count, work):
    gate = threading.Barrier(count)

    def go(n):
        gate.wait()
        work(n)

    threads = [threading.Thread(target=go, args=(n,)) for n in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def test_reserving_is_one_step_so_parallel_requests_cannot_overshoot(busy_threads):
    ledger = DiscountLedger()
    results = []
    run_in_parallel(50, lambda n: results.append(ledger.reserve(DEAL, Decimal("1"))))
    assert results.count(True) == 10
    assert ledger.total(DEAL) == Decimal("10")


def test_thirty_parallel_requests_for_one_percent_give_at_most_ten_percent(busy_threads):
    ledger = DiscountLedger()
    granted = []
    run_in_parallel(30, lambda n: granted.extend(given(run([1], ledger=ledger)[0])))
    assert len(granted) == 10
    assert ledger.total(DEAL) == Decimal("10")


def test_parallel_requests_on_two_deals_each_stop_at_ten_percent(busy_threads):
    ledger = DiscountLedger()
    granted = []  # list.append is safe between threads; a counter's += is not

    def work(n):
        account = CUSTOMER if n % 2 else OTHER_CUSTOMER
        granted.extend(run([1], ledger=ledger, account=account)[0].discounts)

    run_in_parallel(40, work)
    assert ledger.total(DEAL) == Decimal("10") and ledger.total(OTHER_DEAL) == Decimal("10")
    assert len(granted) == 20


def test_parallel_desks_sharing_a_ledger_cannot_overshoot(busy_threads):
    ledger = DiscountLedger()
    statuses = []
    run_in_parallel(24, lambda n: statuses.append(Desk(customer_id=CUSTOMER, ledger=ledger).submit(1, discount(1.0)).status))
    assert statuses.count("auto") == 10
    assert statuses.count("pending") == 14
    assert ledger.total(DEAL) == Decimal("10")


def test_checking_and_reserving_happen_under_the_ledgers_lock():
    # While the lock is held, nothing may read or change the ledger: that is what makes
    # "is there room?" and "take the room" one step that another request cannot slip into.
    ledger = DiscountLedger()
    for name, call in {
        "reserve": lambda: ledger.reserve(DEAL, Decimal("1")),
        "add": lambda: ledger.add(DEAL, Decimal("1")),
        "total": lambda: ledger.total(DEAL),
    }.items():
        finished = threading.Event()
        with ledger.lock:
            threading.Thread(target=lambda: (call(), finished.set()), daemon=True).start()
            assert not finished.wait(0.3), f"{name} did not wait for the lock"
        assert finished.wait(5), f"{name} never finished after the lock was released"


def test_reserve_takes_nothing_when_there_is_no_room_or_the_value_is_invalid():
    ledger = DiscountLedger()
    assert ledger.reserve(DEAL, Decimal("9")) is True
    assert ledger.reserve(DEAL, Decimal("1.5")) is False
    for bad in (Decimal("0"), Decimal("-1"), Decimal("NaN"), Decimal("Infinity")):
        assert ledger.reserve(DEAL, bad) is False
        ledger.add(DEAL, bad)  # a manager's yes cannot add an invalid value either
    assert ledger.total(DEAL) == Decimal("9")


# ---- Rebuilding the total from the audit log ---------------------------------------------------

def entry(event, tool, account, percent, outcome="apply_discount: done", **extra):
    return {"event": event, "tool": tool, "args": {"account": account, "percent": percent, **extra}, "outcome": outcome}


def test_the_ledger_is_rebuilt_from_audit_entries_that_really_gave_a_discount():
    entries = [
        entry("auto", "apply_discount", CUSTOMER, 4),
        entry("approved", "apply_discount", CUSTOMER, 15),
        entry("held", "apply_discount", CUSTOMER, 30),  # waiting, never done
        entry("denied", "apply_discount", CUSTOMER, 30),  # a person said no
        entry("refused", "apply_discount", CUSTOMER, 30),  # the rules refused it
        entry("approved", "apply_discount", CUSTOMER, 30, "apply_discount: 30% off for nordvik-cold not approved, skipped"),
        entry("auto", "send_email", CUSTOMER, 30),  # not a discount
        entry("auto", "apply_discount", OTHER_CUSTOMER, 7),
        entry("auto", "apply_discount", CUSTOMER, 2, deal_id=OTHER_DEAL),  # a deal id in the entry is not trusted
        entry("auto", "apply_discount", "ghost-corp", 9),  # no CRM record, so no deal to count it on
    ]
    ledger = DiscountLedger.from_entries(entries)
    assert ledger.total(DEAL) == Decimal("21")
    assert ledger.total(OTHER_DEAL) == Decimal("7")
    assert ledger.total("ghost-corp") == Decimal("0")


def test_invalid_values_in_the_audit_log_are_never_counted():
    entries = [entry(event, "apply_discount", CUSTOMER, bad)
               for event in ("auto", "approved") for bad in (0, -50, float("nan"), float("inf"), "x", None)]
    entries.append(entry("auto", "apply_discount", CUSTOMER, 3))
    assert DiscountLedger.from_entries(entries).total(DEAL) == Decimal("3")


# ---- The Approval Desk -------------------------------------------------------------------------

def discount(percent, account=CUSTOMER):
    return {"tool": "apply_discount", "args": {"account": account, "percent": percent}}


@pytest.fixture
def log(tmp_path):
    return tmp_path / "log.jsonl"


def make_desk(log, run="run1"):
    return Desk(customer_id=CUSTOMER, recorder=Recorder(log), run=run)


def test_five_ten_percent_steps_on_the_desk_do_not_all_go_through(log):
    desk = make_desk(log)
    statuses = [desk.submit(n, discount(10.0)).status for n in range(1, 6)]
    assert statuses == ["auto", "pending", "pending", "pending", "pending"]
    events = [e["event"] for e in desk.recorder.entries()]
    assert events == ["auto", "held", "held", "held", "held"]


def test_six_then_four_percent_on_the_desk_are_both_done_at_once(log):
    desk = make_desk(log)
    assert [desk.submit(n, discount(p)).status for n, p in ((1, 6.0), (2, 4.0))] == ["auto", "auto"]


def test_six_then_five_percent_on_the_desk_waits_for_a_manager(log):
    desk = make_desk(log)
    assert [desk.submit(n, discount(p)).status for n, p in ((1, 6.0), (2, 5.0))] == ["auto", "pending"]


def test_waiting_and_denied_discounts_do_not_use_up_the_limit(log):
    desk = make_desk(log)
    waiting = desk.submit(1, discount(15.0))
    assert waiting.status == "pending"
    assert desk.submit(2, discount(10.0)).status == "auto"  # the waiting 15% was never given
    other = make_desk(log, "run2")
    denied = other.submit(1, discount(20.0))
    other.decide(denied.id, False, "Ada", "No")
    assert other.submit(2, discount(1.0)).status == "pending"  # 10% already given in run1


def test_an_approved_discount_counts_and_later_ones_need_a_manager_again(log):
    desk = make_desk(log)
    big = desk.submit(1, discount(15.0))
    desk.decide(big.id, True, "Ada", "Two-year contract")
    assert desk.submit(2, discount(1.0)).status == "pending"


def test_the_limit_is_remembered_across_workflow_runs_and_restarts(log):
    first = make_desk(log, "run1")
    assert first.submit(1, discount(6.0)).status == "auto"
    later = make_desk(log, "run2")  # a new desk and a new recorder on the same log
    assert later.submit(1, discount(5.0)).status == "pending"
    assert later.submit(2, discount(4.0)).status == "auto"


def test_desks_that_share_a_ledger_share_the_limit_without_any_log():
    ledger = DiscountLedger()
    one = Desk(customer_id=CUSTOMER, ledger=ledger)
    two = Desk(customer_id=CUSTOMER, ledger=ledger)
    assert one.submit(1, discount(8.0)).status == "auto"
    assert two.submit(1, discount(3.0)).status == "pending"


@pytest.mark.parametrize("bad", [0, 0.0, -5.0, float("nan"), float("inf"), float("-inf")], ids=repr)
def test_an_invalid_discount_on_the_desk_is_refused_not_held_and_never_counted(log, bad):
    desk = make_desk(log)
    item = desk.submit(1, discount(bad))
    assert item.status == "blocked"  # no manager is asked to approve something that cannot be given
    assert [e["event"] for e in desk.recorder.entries()] == ["refused"]
    assert desk.ledger.total(DEAL) == Decimal("0")
    with pytest.raises(ValueError):
        desk.decide(item.id, True, "Ada", "Approve anyway")  # nothing is waiting, so nothing can be approved
    assert desk.ledger.total(DEAL) == Decimal("0")
    assert DiscountLedger.from_entries(desk.recorder.entries()).total(DEAL) == Decimal("0")
    assert desk.recorder.verify()["ok"]


def test_the_desk_counts_an_automatic_discount_exactly_once(log):
    desk = make_desk(log)
    desk.submit(1, discount(6.0))
    assert desk.ledger.total(DEAL) == Decimal("6")
    assert DiscountLedger.from_entries(desk.recorder.entries()).total(DEAL) == Decimal("6")


def test_the_desk_counts_an_approved_discount_exactly_once(log):
    desk = make_desk(log)
    item = desk.submit(1, discount(15.0))
    assert desk.ledger.total(DEAL) == Decimal("0")  # waiting is not given
    desk.decide(item.id, True, "Ada", "Two-year contract")
    assert desk.ledger.total(DEAL) == Decimal("15")
    with pytest.raises(ValueError):
        desk.decide(item.id, True, "Ada", "Again")  # a second yes is refused and must not count again
    assert desk.ledger.total(DEAL) == Decimal("15")
    # The audit log holds the held and the approved entry. Only the approved one counts.
    assert DiscountLedger.from_entries(desk.recorder.entries()).total(DEAL) == Decimal("15")


def test_held_denied_refused_and_skipped_discounts_never_raise_the_desks_total(log):
    desk = make_desk(log)
    desk.submit(1, discount(6.0))  # given
    desk.submit(2, discount(15.0))  # held
    denied = desk.submit(3, discount(20.0))
    desk.decide(denied.id, False, "Grace", "Too high")  # denied
    desk.submit(4, discount(5.0, "halvorsen-freight"))  # refused: someone else's deal
    desk.submit(5, discount(float("nan")))  # refused: not a number
    desk.submit(6, discount(-3.0))  # refused: negative
    assert desk.ledger.total(DEAL) == Decimal("6")
    assert desk.ledger.total("HF-7731") == Decimal("0")
    assert DiscountLedger.from_entries(desk.recorder.entries()).total(DEAL) == Decimal("6")
    desk.decide(2, True, "Ada", "Two-year contract")  # now the held 15% is given
    assert desk.ledger.total(DEAL) == Decimal("21")
    assert DiscountLedger.from_entries(desk.recorder.entries()).total(DEAL) == Decimal("21")


# ---- The web server ------------------------------------------------------------------------------

def post(base, path, body):
    request = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request) as response:
        return json.loads(response.read())


def start(log):
    server = serve(0, log)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def stop(server):
    server.shutdown()
    server.server_close()


def test_the_server_keeps_the_limit_across_analyses_and_restarts(tmp_path):
    log = tmp_path / "audit_log.jsonl"
    text = "1. Apply a 6% discount for the customer."
    server, base = start(log)
    try:
        assert [i["status"] for i in post(base, "/api/analyze", {"text": text})["items"]] == ["auto"]
        # Analysing again is a new run on the same deal: 6% + 6% is over the limit.
        assert [i["status"] for i in post(base, "/api/analyze", {"text": text})["items"]] == ["pending"]
    finally:
        stop(server)
    server, base = start(log)  # restart on the same audit log
    try:
        assert [i["status"] for i in post(base, "/api/analyze", {"text": text})["items"]] == ["pending"]
        small = "1. Apply a 4% discount for the customer."
        assert [i["status"] for i in post(base, "/api/analyze", {"text": small})["items"]] == ["auto"]
    finally:
        stop(server)
