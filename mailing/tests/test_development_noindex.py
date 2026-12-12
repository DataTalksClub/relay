from django.test import SimpleTestCase, override_settings


class DevelopmentNoindexTests(SimpleTestCase):
    @override_settings(RELAY_NOINDEX=True, DEBUG=False)
    def test_dev_flags_redirects_and_missing_pages(self):
        for path, status in (("/", 302), ("/robots.txt", 404), ("/not-a-relay-route/", 404)):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, status)
                self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow")

    @override_settings(RELAY_NOINDEX=False, DEBUG=False)
    def test_other_environments_do_not_add_noindex(self):
        self.assertNotIn("X-Robots-Tag", self.client.get("/").headers)
