from datetime import date, datetime
from decimal import Decimal

from headless_et.agent.ledger_view import Movement
from headless_et.alerts.rules import (
    AnomalyRules,
    Due,
    anomaly_alerts,
    bill_dues,
    budget_alerts,
    card_dues,
    due_alerts,
    next_monthly,
    recurring_dues,
)
from headless_et.budgets import BudgetPlan, compute_status
from headless_et.firefly import Account, Bill, Recurrence

TODAY = date(2026, 12, 13)
PLAN = BudgetPlan("7", "Restaurantes", Decimal("800"), "PEN", date(2026, 12, 1), date(2026, 12, 31))
RULES = AnomalyRules()


def mv(id_, day, amount, cp=None, desc="compra", cur="PEN", budget="Restaurantes"):
    return Movement(
        id=str(id_),
        date=day,
        type="withdrawal",
        amount=Decimal(amount),
        currency=cur,
        description=desc,
        counterparty=cp,
        budget=budget,
    )


def budget_status(*amounts):
    movements = [mv(i, date(2026, 12, 1 + i), a) for i, a in enumerate(amounts)]
    return compute_status(PLAN, movements, TODAY)


# --------------------------------------------------------------------------- budgets


def test_budget_threshold_alerts_send_the_highest_crossed():
    [alert] = budget_alerts([budget_status("700")], TODAY)
    assert alert.key == "budget:7:2026-12-01:80"
    assert alert.text == (
        "🟠 Presupuesto Restaurantes al 87.5%: llevas S/ 700.00 de S/ 800.00. "
        "Te quedan S/ 100.00 para 18 días."
    )
    [over] = budget_alerts([budget_status("700", "150")], TODAY)
    assert over.key == "budget:7:2026-12-01:100"
    assert "Te pasaste" in over.text and "S/ 50.00 de más" in over.text


def test_budget_pace_alert_only_when_it_runs_out_before_month_end():
    # 500 in 13 days -> runs out around day 21.
    [alert] = budget_alerts([budget_status("500")], TODAY)
    assert alert.key == "budget:7:2026-12-01:pace"
    assert "se agota el lunes 21/12" in alert.text
    assert budget_alerts([budget_status("200")], TODAY) == []
    # Too early in the month to judge the pace.
    early = compute_status(PLAN, [mv(1, date(2026, 12, 2), "200")], date(2026, 12, 3))
    assert budget_alerts([early], date(2026, 12, 3)) == []


# --------------------------------------------------------------------------- anomalies


def test_duplicate_charge():
    movements = [
        mv(10, date(2026, 12, 11), "89.90", cp="SPOTIFY PE"),
        mv(11, date(2026, 12, 12), "89.90", cp="Spotify PE"),
    ]
    [alert] = anomaly_alerts(movements, TODAY, RULES)
    assert alert.key == "dup:10:11"
    assert "S/ 89.90" in alert.text and "#10" in alert.text and "#11" in alert.text


def test_unusual_amount_for_a_known_merchant():
    history = [
        mv(i, date(2026, 11, i), a, cp="Tambo") for i, a in [(1, "20"), (2, "25"), (3, "30")]
    ]
    spike = mv(50, date(2026, 12, 12), "150", cp="Tambo")
    normal = mv(51, date(2026, 12, 13), "32", cp="Tambo")
    [alert] = anomaly_alerts([*history, spike, normal], TODAY, RULES)
    assert alert.key == "anomaly:50"
    assert "S/ 150.00" in alert.text and "S/ 25.00" in alert.text


def test_small_spikes_need_a_minimum_difference():
    history = [mv(i, date(2026, 11, i), "4") for i in range(1, 5)]
    assert anomaly_alerts([*history, mv(9, TODAY, "12")], TODAY, RULES) == []


def test_large_first_charge_and_foreign_new_merchant():
    movements = [
        mv(1, date(2026, 12, 12), "1200", cp="Tienda Nueva"),
        mv(2, date(2026, 12, 12), "120", cp="Otra Nueva"),  # below the large amount
        mv(3, date(2026, 12, 13), "15.99", cp="SOME APP INC", cur="USD"),
    ]
    alerts = anomaly_alerts(movements, TODAY, RULES)
    assert [a.key for a in alerts] == ["anomaly:1", "anomaly:3"]
    assert alerts[1].text.startswith("🌎 Cargo en USD")


def test_old_movements_are_not_checked_again():
    movements = [mv(1, date(2026, 12, 1), "1200", cp="Tienda Nueva")]
    assert anomaly_alerts(movements, TODAY, RULES) == []


# --------------------------------------------------------------------------- due dates


def bill(**kw):
    base = {"id": "3", "name": "Netflix", "amount_min": "44.90", "amount_max": "44.90"}
    return Bill(**{**base, **kw})


def test_bill_dues_skip_paid_and_far_dates():
    due = bill(pay_dates=[datetime(2026, 12, 15)])
    paid = bill(
        id="4", name="Luz", pay_dates=[datetime(2026, 12, 14)], paid_dates=[datetime(2026, 12, 12)]
    )
    far = bill(id="5", name="Seguro", pay_dates=[datetime(2026, 12, 28)])
    ranged = bill(
        id="6", name="Agua", amount_min="50", amount_max="80", pay_dates=[datetime(2026, 12, 13)]
    )
    dues = bill_dues([due, paid, far, ranged], TODAY, 3)
    assert [(d.name, d.amount) for d in dues] == [
        ("Netflix", "S/ 44.90"),
        ("Agua", "entre S/ 50.00 y S/ 80.00"),
    ]


def test_card_dues_and_month_rollover():
    card = Account(
        id="8",
        name="Visa",
        type="asset",
        current_balance=Decimal("-300"),
        account_role="ccAsset",
        monthly_payment_date=datetime(2026, 1, 2),
    )
    assert card_dues([card], TODAY, 3) == []
    [due] = card_dues([card], date(2026, 12, 30), 3)
    assert due.day == date(2027, 1, 2) and due.amount == "saldo usado S/ 300.00"
    assert next_monthly(31, date(2027, 2, 10)) == date(2027, 2, 28)


def test_due_alert_text():
    [alert] = due_alerts(
        [Due("bill:3:2026-12-14", "Netflix", date(2026, 12, 14), "S/ 44.90")], TODAY
    )
    assert alert.text == "📅 Vence Netflix mañana: S/ 44.90."


def recurrence(**kw):
    base = {
        "type": "withdrawal",
        "title": "alquiler",
        "first_date": "2026-01-05",
        "repetitions": [
            {"type": "monthly", "moment": 15, "occurrences": ["2026-12-15", "2027-01-15"]}
        ],
        "transactions": [
            {
                "id": 40,
                "description": "alquiler",
                "amount": "1500.00",
                "source_name": "Interbank Casa",
            }
        ],
    }
    return Recurrence.from_api({"id": kw.pop("id", "12"), "attributes": {**base, **kw}})


def test_recurring_dues_within_the_horizon():
    [due] = recurring_dues([recurrence()], TODAY, 3)
    assert (due.key, due.day, due.amount) == (
        "recurring:12:2026-12-15",
        date(2026, 12, 15),
        "S/ 1,500.00",
    )
    assert due.name == "alquiler (de Interbank Casa)"
    [alert] = due_alerts([due], TODAY)
    assert alert.text.startswith("📅 Vence alquiler (de Interbank Casa)")
    assert recurring_dues([recurrence()], TODAY, 1) == []


def test_recurring_dues_skip_paused_income_and_ended():
    paused = recurrence(active=False)
    income = recurrence(id="13", type="deposit")
    ended = recurrence(id="14", repeat_until="2026-12-01")
    assert recurring_dues([paused, income, ended], TODAY, 3) == []


def test_recurring_dues_without_occurrences_use_the_monthly_day():
    rec = recurrence(repetitions=[{"type": "monthly", "moment": "14"}])
    [due] = recurring_dues([rec], TODAY, 3)
    assert due.day == date(2026, 12, 14)
