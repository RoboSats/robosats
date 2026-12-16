from celery import current_app
from django.test import SimpleTestCase


def queue_for_task(task_name):
    route = current_app.amqp.router.route({}, task_name)
    return route["queue"].name


class TestCeleryTaskRouting(SimpleTestCase):
    def test_user_facing_sinks_route_to_the_notify_queue(self):
        for task_name in (
            "send_notification",
            "nostr_send_order_event",
            "nostr_send_notification_event",
            "nostr_send_forward_notification_event",
            "send_webhook_test",
        ):
            with self.subTest(task=task_name):
                self.assertEqual(queue_for_task(task_name), "notify")

    def test_payments_route_to_the_payments_queue(self):
        for task_name in (
            "follow_send_payment",
            "send_devfund_donation",
            "send_community_donation",
        ):
            with self.subTest(task=task_name):
                self.assertEqual(queue_for_task(task_name), "payments")

    def test_maintenance_tasks_stay_on_the_default_queue(self):
        for task_name in (
            "users_cleansing",
            "payments_cleansing",
            "chatrooms_cleansing",
            "do_accounting",
            "compute_node_balance",
            "cache_external_market_prices",
        ):
            with self.subTest(task=task_name):
                self.assertEqual(queue_for_task(task_name), "celery")
