from pathlib import Path
import unittest


class DashboardOrderPreviewTemplateTests(unittest.TestCase):
    def test_shopify_cards_include_shared_style_order_preview(self):
        template = (Path(__file__).parents[1] / "templates" / "track.html").read_text()

        card = (Path(__file__).parents[1] / "templates" / "shopify_order_card.html").read_text()
        self.assertIn("{% include 'shopify_order_card.html' %}", template)
        self.assertIn("openDashboardOrderPreview('{{ order.id }}')", card)
        self.assertIn('id="dashboardOrderPreview"', template)
        self.assertIn("items.map(item=>", template)
        self.assertIn("object-fit:contain!important", template)
        self.assertIn("/tracking-summary/", template)
        self.assertIn("Promise.all(numbers.map", template)
        self.assertIn("No courier tracking is attached to this order.", template)

    def test_stats_include_in_process_shipments(self):
        template = (Path(__file__).parents[1] / "templates" / "track.html").read_text()

        self.assertIn("processExcluded", template)
        self.assertIn("inProcessCount", template)
        self.assertIn("In Process", template)


if __name__ == "__main__":
    unittest.main()
