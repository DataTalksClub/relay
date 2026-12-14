from unittest.mock import patch

from mailing.management.commands.monitor_postgres_connections import RECIPIENTS, notify


def test_alert_above_80_percent_rearms_after_recovery():
    delivered = set()
    with patch("mailing.management.commands.monitor_postgres_connections.send_ops_smtp") as send:
        notify(80, 100, delivered)
        send.assert_not_called()

        notify(81, 100, delivered)
        assert [call.args[1] for call in send.call_args_list] == list(RECIPIENTS)
        notify(99, 100, delivered)
        assert send.call_count == 2

        notify(80, 100, delivered)
        notify(81, 100, delivered)
        assert [call.args[1] for call in send.call_args_list[2:]] == list(RECIPIENTS)


def test_failed_delivery_only_retries_that_recipient():
    delivered = set()
    with patch(
        "mailing.management.commands.monitor_postgres_connections.send_ops_smtp",
        side_effect=[RuntimeError("ops_alert_transport_failed"), None, None],
    ) as send:
        notify(81, 100, delivered)
        notify(81, 100, delivered)
        assert [call.args[1] for call in send.call_args_list] == [*RECIPIENTS, RECIPIENTS[0]]
