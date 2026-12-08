import unittest

from service.domain import semantics
from service.domain.postings import Hit


def evidence(**overrides):
    base = {'region': 'River East', 'ledger': 'Old Quay', 'base_unit': 'minim', 'start_year': 1860, 'end_year': 1885,
            'denominations': {'c': '12', 'm': '1'}, 'authority': 'River East Folio 38'}
    return Hit('main', 'first', 1, semantics.clean(base | overrides))


class Ledgers(unittest.TestCase):
    def setUp(self):
        self.q = {'notation': '2 c + 1/2 m', 'region': 'River East', 'year': 1865, 'ledger': 'Old Quay'}

    def test_mixed_notation_uses_exact_fraction(self):
        result = semantics.evaluate([(evidence(), [])], semantics.query(self.q))
        self.assertEqual(result['outcome'], semantics.CONFIRMED)
        self.assertEqual(result['matches'][0]['total'], '49/2')

    def test_unknown_mark_leaves_completed_components_but_no_total(self):
        outcome = semantics.evaluate([(evidence(), [])], semantics.query(dict(self.q, notation='2 c + 1 z')))
        self.assertEqual(outcome['outcome'], 'unknown_denominations')
        self.assertEqual(outcome['partial'][0]['unknown_marks'], ['z'])
        self.assertIsNone(outcome['partial'][0]['total'])

    def test_period_filters_old_rules_and_includes_end_year(self):
        current = evidence(end_year=1865)
        expired = evidence(start_year=1830, end_year=1864, denominations={'c': '2', 'm': '1'})
        result = semantics.evaluate([(current, []), (expired, [])], semantics.query(self.q))
        self.assertEqual([row['total'] for row in result['matches']], ['49/2'])

    def test_conflicting_values_do_not_collapse_into_single_meaning(self):
        other = evidence(denominations={'c': '11', 'm': '1'})
        result = semantics.evaluate([(evidence(), []), (other, [])], semantics.query(self.q))
        self.assertEqual(result['outcome'], 'conflicting_ledger_conventions')

    def test_denominator_zero_is_rejected_before_lookup(self):
        with self.assertRaisesRegex(ValueError, 'denominator'):
            semantics.parse('1/0 m')

    def test_region_and_mark_become_independent_search_keys(self):
        self.assertEqual(semantics.terms(semantics.query(self.q)), ['river-east/c', 'river-east/m'])
