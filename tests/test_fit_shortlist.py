from dataclasses import replace
import unittest

from loomclip.fixtures import load_scenario, load_settings
from loomclip.changeable_parts.contracts import ChangeablePartsEntry
from loomclip.loom_compatibility.contracts import LoomCompatibilityDemand
from loomclip.gripper_terms.contracts import GripperTermsInquiry
from loomclip.gripper_terms.service import token_values
from loomclip.wear_history.contracts import WearHistoryFeature
from loomclip.part_recall.contracts import PartRecallMatch
from loomclip.fit_shortlist.contracts import FitShortlistCandidate, FitShortlistDecisionInput
from loomclip.fit_shortlist.selection import plan


class TestDecision(unittest.TestCase):
    def setUp(self):
        self.settings = load_settings()
        scenario = load_scenario()
        rows = scenario['catalog']['changes'][:3]
        self.candidates = tuple(FitShortlistCandidate(ChangeablePartsEntry.read(row), PartRecallMatch(row['identifier'],(),0.17,0.85),
                                          WearHistoryFeature(value,'live',0,None))
                                for row, value in zip(rows, (1.1, 1.8, 1.5)))
        first = scenario['query']
        terms = token_values('夹纬器')
        self.view = FitShortlistDecisionInput(GripperTermsInquiry('夹纬器', terms, (), (), (), (), {}), LoomCompatibilityDemand.read(first,'reader'),
                                  first['at'],first['limit'],first['subject'],first['request_id'],(),{})

    def decide(self, candidates=None, view=None):
        return plan(self.candidates if candidates is None else candidates, view or self.view, self.settings)

    def test_empty_candidates_have_typed_reason(self):
        self.assertEqual(self.decide(()).reasons, {'no_candidates':1})

    def test_online_business_outcome_from_measured_inputs(self):
        result = self.decide()
        self.assertEqual(result.status, 'parts_proposed')
        self.assertTrue(result.lines)
        supplied = {item.part_number:item.entry.pieces for item in self.candidates}
        self.assertTrue(all(0 < item.quantity <= supplied[item.candidate.part_number] for item in result.lines))

    def test_optional_order_is_deterministic(self):
        result = self.decide()
        backwards = self.decide(tuple(reversed(self.candidates)))
        self.assertEqual(backwards, result)

    def test_display_budget_caps_recommendations(self):
        result = self.decide(view=replace(self.view,limit=1))
        self.assertLessEqual(len(result.lines),1)

    def test_domain_edge_changes_actual_recommendation(self):
        view = replace(self.view,demand=replace(self.view.demand,amount=20))
        result = self.decide(view=view)
        self.assertEqual(result.lines[0].reason,'specification_fit')
        self.assertEqual(result.details['shortage'] + sum(line.quantity for line in result.lines),20)

    def test_explanation_tracks_the_returned_items(self):
        result = self.decide()
        documents = result.describe()['items']
        observed = {item.part_number:item.feature.value for item in self.candidates}
        for item in documents:
            self.assertEqual(item['signals']['value'], observed[item['identifier']])
            self.assertTrue(item['reason'])
