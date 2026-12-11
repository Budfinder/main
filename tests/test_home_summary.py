"""The homepage summary the admin export writes."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class HomeSummaryTests(unittest.TestCase):
    def setUp(self):
        try:
            import coffeeshop_menu_app as admin
        except ModuleNotFoundError as exc:
            if exc.name == 'flask':
                self.skipTest('Home summary tests require Flask')
            raise
        self.admin = admin

    def test_rare_finds_cover_the_whole_alphabet(self):
        # 40 strains each on two shops' menus, named from A to Z and beyond.
        shops = [{'shop_id': 1, 'name': 'One', 'city': 'Utrecht', 'show_in_admin': 1},
                 {'shop_id': 2, 'name': 'Two', 'city': 'Utrecht', 'show_in_admin': 1}]
        names = [f'{chr(ord("a") + index % 26)} strain {index}' for index in range(40)]
        offerings = [{'shop_id': shop, 'shop_city': 'Utrecht', 'strain_name': name, 'price_amount': 12,
                      'price_currency': '€', 'price_unit': 'g'}
                     for name in names for shop in (1, 2)]
        summary = self.admin._home_summary(shops, offerings, '2026-11-21T12:00:00+00:00')
        self.assertEqual(summary['rare_strain_count'], 40)
        self.assertEqual(sorted(row['name'] for row in summary['rare_strains']), sorted(names))

    def test_a_new_menu_in_a_closed_shops_folder_still_counts(self):
        # The menu site keeps Tyson 2.0's menus in the folder of Softland, which it replaced.
        shops = [
            {'shop_id': 1, 'name': 'Softland', 'shop_key': 'cs-softland', 'is_closed': 1, 'show_in_admin': 1},
            {'shop_id': 2, 'name': 'Leftover', 'shop_key': 'cs-leftover', 'show_in_admin': 1,
             'image_url': 'https://example.org/Softland/Menus/Softland20190927gts.jpg'},
            {'shop_id': 3, 'name': 'Tyson 2.0', 'shop_key': 'cs-tyson', 'show_in_admin': 1,
             'image_url': 'https://example.org/Softland/Menus/30378.jpg'},
        ]
        self.assertEqual(self.admin._home_unavailable_shop_ids(shops), {'1', '2'})
        search = self.admin.build_public_search_index(shops, [], [], '2026-12-02T12:00:00+00:00')
        self.assertIn('Tyson 2.0', str(search))
        self.assertNotIn('Leftover', str(search))


if __name__ == '__main__':
    unittest.main()
