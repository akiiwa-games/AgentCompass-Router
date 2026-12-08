"""The five-axis path (round 047, rounds 2-7): off by default; when on, the axes are the only dimension system (no tier,
vectors, route lists, harness factors or difficulty floors; round 7), quality is the continuous fit of the axis scores to
the demand with a shortfall penalty, usd merges cited sources, capacity comes down the cited ladder (community,
time-to-exhaust, vendor multiplier; an empty ladder is a data error that still prices scarcity live), every long window
charges burn x a pacing shadow price, ties go to the lower opportunity cost then the higher level, and the classifier may
answer the axis demand itself."""
import copy
from datetime import datetime, timedelta, timezone
import json
import math
import re
import shutil
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace


import allocator
import account_fleet
import axis_scores
import candidate_ranking
import ledger_snapshot
import provider_inventory
import quota_economy
import task_intake
import route_judge
import scorer_client
import usage_reading
import route_simulation as sim
from router_test_support import isolated_router_state
from test_fleet_parity import shipped_template, snapshot


# accounts.json's declarations the build reads (sources.effort_readings, five_axis.estimation_order)
# declared family rows (series.identity) for the gpt-6 / gpt-5.6 luna and astra rows and the claude rows of the fixtures
GPT_FAMILIES = {'rows': [{'pattern': '^gpt-(?:6|5\\.6).*luna', 'models': [], 'maker': 'openai', 'product': 'openai', 'line': 'luna', 'size': 'full'},
                         {'pattern': '^gpt', 'models': [], 'maker': 'openai', 'product': 'openai', 'line': 'astra', 'size': 'full'},
                         {'pattern': '^claude', 'models': [], 'maker': 'anthropic', 'product': 'anthropic', 'line': 'claude', 'size': 'full'}]}
READINGS = {'effort_readings': {'labels': {'non-reasoning': 'none', 'reasoning': 'default'}, 'reads': {'default': 'high'}},
            'estimation_order': {'order': [], 'sibling_first_up_to_distance': 1,
                                 'speed_cross_line_before_fit': True, 'evidence': 'synthetic'}}


def setUpModule():
    isolated_router_state(unittest.addModuleCleanup, discovery=False, policy=False)


NOW = datetime(2026, 11, 4, 12, tzinfo=timezone.utc)
PROFILE = {'work_kind': 'code_implementation', 'primary_level': 2,
           'secondary_kind': 'none', 'secondary_level': 0, 'access': 'write',
           'needs_visual': False, 'needs_repo_files': False, 'local_only': True, 'wants_fast': False,
           'task_count': '1', 'expected_hours': 1.0}
EFFORT_NAMES = ('low', 'medium', 'high', 'xhigh', 'max')


def ceiling_row(value):
    return {'value': value, 'model': 'best', 'status': 'measured', 'n': 12}


def level_targets(t1=-1.0, t2=-0.5, t3=0.0, ceiling=None):
    """One category's panel targets as five-axis-scores.json writes them (level 1 the panel's weakest, 2 the median, 3
    the panel's best; `zero` is the level-1 target; the level-3 row carries the `ceiling`, the best measured model, t3 unless
    given). tool_operation asks per facet."""
    def lv(t, name):
        return {'target': t, 'zero': t1, 'statistic': name, 'n': 12}
    return {'levels': {'1': lv(t1, 'panel minimum'), '2': lv(t2, 'panel median'),
                       '3': {**lv(t3, 'panel maximum'), 'ceiling': ceiling_row(t3 if ceiling is None else ceiling)}},
            'continuity': round(t3 - t2, 4)}


def aesthetics_targets(t1=-1.0, t2=-0.5, t3=0.0, ceiling=None):
    facet = lambda t: {'target': t, 'zero': t1, 'n': 12}
    top = lambda t: {**facet(t), 'ceiling': ceiling_row(t if ceiling is None else max(t, ceiling))}
    return {'levels': {'1': {'by_facet': {'design': facet(t1)}},
                       '2': {'by_facet': {'design': facet(t2), 'image_recognition': facet(t2)}},
                       '3': {'by_facet': {'design': top(t3), 'image_recognition': top(t3)}}},
            'continuity': round(t3 - t2, 4)}


def tool_targets(t1=-1.0, t2=-0.5, t3=0.0, ceiling=None):
    facet = lambda t: {'target': t, 'zero': t1, 'n': 12}
    top = lambda t: {**facet(t), 'ceiling': ceiling_row(t3 if ceiling is None else max(t3, ceiling))}
    return {'levels': {'1': {'by_facet': {}, 'reason': 'no ability requirement'},
                       '2': {'by_facet': {'responsiveness': facet(t2)}},
                       '3': {'by_facet': {'responsiveness': top(t2), 'image_recognition': top(t3)}}},
            'continuity': round(max(t3 - t2, 0.0), 4)}


TARGETS = {'creativity': level_targets(), 'coding': level_targets(), 'aesthetics': aesthetics_targets(),
           'tool_operation': tool_targets()}
ANCHOR = {'model': 'claude-opus-5-5', 'value': 0.0, 'scale': 'panel standard score', 'panel_n': 12, 'targets': TARGETS}


def demand(cre, coding, aes, tool):
    return {'creativity': cre, 'coding': coding, 'aesthetics': aes, 'tool_operation': tool}


def z_of(s):
    """A fixture score on the old 0..1 reading as a panel standard score: the anchor's 1.0 is 0."""
    return round(float(s) - 1.0, 4)


def cell(z, status='measured'):
    return {'value': z, 'by_effort': dict.fromkeys(EFFORT_NAMES, z), 'status': status}


# The facets the fit reads per category, as the shipped five-axis-scores.json carries them.
FIXTURE_FACETS = {'aesthetics': ('design',), 'tool_operation': ('responsiveness', 'image_recognition')}


def axes_of(scores, missing=()):
    out = {}
    for a in axis_scores.FIVE_AXES:
        if a in missing:
            out[a] = {'value': None, 'by_effort': {}, 'status': 'missing', 'flag': 'missing', 'facets': {},
                      'missing_facets': []}
            continue
        z = z_of(scores[a])
        out[a] = {**cell(z), 'facets': {f: cell(z) for f in FIXTURE_FACETS.get(a, ())}}
    return out


def row(scores=0.8, usd=5.0, missing=(), image_input='yes', dur=1.0, price=True):
    scores = scores if isinstance(scores, dict) else dict.fromkeys(axis_scores.FIVE_AXES, scores)
    img_val = True if image_input == 'yes' else False if image_input == 'no' else None
    axes = axes_of(scores, missing)
    out = {'axes': axes, 'scores': {a: c['value'] for a, c in axes.items()}, 'missing_axes': list(missing),
           'usd_per_hour': {'value': usd},
           'duration_multiplier': {'status': 'ok', 'by_effort': dict.fromkeys(EFFORT_NAMES, dur),
                                   'basis_by_effort': {e: {'method': 'aa', 'source': 'aa.cost_time'} for e in EFFORT_NAMES},
                                   'efforts_without_time': []},
           'intelligence_index': 50.0,
           'image_input': {'value': img_val, 'status': image_input,
                           'source': 'aa.modality' if image_input in ('yes', 'no') else None}}
    if price:       # the data's `price` row: public USD per million tokens with its source (aa.price, openrouter.price)
        out['price'] = {'value': {'input': 0.1, 'output': 0.4, 'cache_read': 0.01}, 'source': 'aa.price', 'kind': 'vendor',
                        'as_of': '2026-11-09', 'url': 'https://artificialanalysis.ai/leaderboards/models'}
    return out


def document(models, **override):
    rows = {name: row() for name, info in models.items() if isinstance(info, dict)}
    rows['claude-opus-5-5'] = row(1.0, 15.0)
    rows.update(override)
    return {'schema': axis_scores.FIVE_AXIS_SCHEMA, 'models': rows, 'anchor': ANCHOR, 'capacity': CAPACITY,
            'effort_readings': {'default': 'high'}}


def window(usd, as_of='2026-11-10', ref=None):
    return {'unit': 'usd', 'capacity_usd': usd, 'status': 'ok', 'as_of': as_of, 'reference_model': ref}


# Community capacity per family / plan / window, as five_axis.capacity writes it (Max 20x weekly_fable left out).
CAPACITY = {'claude': {'max20': {'seven_day': window(1700.0, ref='claude-opus-5-5'),
                                 'five_hour': window(270.0, ref='claude-opus-5-5')}},
            'codex': {'pro': {'usage': window(615.0)}}}


def _synthetic_doc_ctx(doc):
    import contextlib
    from unittest.mock import patch

    @contextlib.contextmanager
    def _ctx():
        with patch.object(axis_scores, 'load_five_axis', lambda path=None: doc), \
                patch.object(axis_scores.user_scores, 'load_public', lambda path=None: {'schema_version': 2, 'scores': {}}):
            yield
    return _ctx()


class FiveAxisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.accounts = sim.fresh_accounts(shipped_template(), snapshot())
        cls.policy = {'allowed_accounts': list(cls.accounts['accounts'])}

    def usage(self, accounts, state='ample'):
        return sim.snapshot(sim.synthetic_document(accounts, NOW, sim.STATES[state]), accounts, NOW)

    def plan(self, accounts, doc, state='ample', **task):
        acc = copy.deepcopy(accounts)
        with _synthetic_doc_ctx(doc):
            profile = {**PROFILE, **task.pop('profile', {})}
            return allocator.plan({'objective': 't', 'profile': profile, **task}, self.usage(acc, state), NOW,
                                  accounts=acc, overrides=[], records=[], host_policy_config=self.policy)

    def rows_for(self, decision, model):
        return [c for c in decision['ranking'] if account_fleet.canonical(c['bundle']['model'], self.accounts) == model]

    def test_the_fit_follows_the_demanded_axes_continuously_and_no_floor_excludes(self):
        # Sol: precise coder, weak creativity. Round 7: nothing excludes it on a creative task; its fit pays for the
        # shortfall on the demanded axis instead, continuously.
        doc = document(self.accounts['models'], **{'gpt-6.1-sol': row(demand(0.2, 0.9, 0.9, 0.5))})
        coding = self.plan(self.accounts, doc, profile={'axis_demand': demand(0, 2, 0, 0)})
        creative = self.plan(self.accounts, doc, profile={'work_kind': 'creative_ideation', 'axis_demand': demand(3, 1, 0, 0), 'access': 'read-only'})
        sol_high = lambda d: next(c for c in self.rows_for(d, 'gpt-6.1-sol') if c['bundle'].get('effort') == 'high')
        for d in (coding, creative):
            self.assertFalse([e for c in d['ranking'] for e in c['excluded'] if 'floor' in e])
            self.assertFalse([c for c in d['ranking'] if c.get('below_floor')])
        self.assertEqual(sol_high(creative)['excluded'], [])
        self.assertGreater(sol_high(creative)['five_axis_fit']['creativity']['shortfall'], 0.5)
        self.assertGreater(sol_high(coding)['components']['fit'], sol_high(creative)['components']['fit'] + 0.3)
        self.assertEqual(sol_high(coding)['components']['five_axis_shortfall'], 0.0)

    def test_fit_is_the_capped_distance_from_the_panel_weakest_in_panel_sd_units(self):
        """Q7 (user, 2026-11-11): fit = sum w (min(z, c) - t1) / sum w; 0 is the panel's weakest, below the weakest is
        negative; c is the target at levels 1 and 2 and the ceiling at level 3 (owner, 2026-11-13). tool_operation level 1
        asks for nothing; level 3 is min over its facets."""
        d = demand(3, 1, 0, 2)
        targets = axis_scores.five_axis_targets(d, TARGETS)
        self.assertEqual(targets, {'creativity': {'target': 0.0, 'zero': -1.0, 'cap': 0.0},
                                   'coding': {'target': -1.0, 'zero': -1.0, 'cap': -1.0},
                                   'tool_operation': {'by_facet': {'responsiveness': {'target': -0.5, 'zero': -1.0,
                                                                                      'cap': -0.5}}}})
        values = {'creativity': -0.3, 'coding': 0.4,
                  'aesthetics': {'design': -3.0, 'image_recognition': -3.0},
                  'tool_operation': {'responsiveness': -0.8, 'image_recognition': -5.0}}
        fit, rows = axis_scores.five_axis_fit(values, d, targets)
        self.assertAlmostEqual(fit, (3 * 0.7 + 1 * 0.0 + 2 * 0.2) / 6, places=4)
        self.assertNotIn('aesthetics', rows)                 # an undemanded category does not count
        below = axis_scores.five_axis_fit({**values, 'creativity': -2.0}, d, targets)[0]
        self.assertLess(below, 0.2)
        self.assertAlmostEqual(below, (3 * -1.0 + 0 + 2 * 0.2) / 6, places=4)       # below the weakest: negative term
        # tool_operation level 1: no requirement, so it is not part of the fit at all
        self.assertEqual(axis_scores.five_axis_targets(demand(0, 0, 0, 1), TARGETS), {})
        # level 3: the weaker facet decides; a level-3 task asks of responsiveness what a level-2 task asks (declared rule)
        t3 = axis_scores.five_axis_targets(demand(0, 0, 0, 3), TARGETS)['tool_operation']['by_facet']
        t2 = axis_scores.five_axis_targets(demand(0, 0, 0, 2), TARGETS)['tool_operation']['by_facet']
        self.assertEqual(t3['responsiveness']['target'], t2['responsiveness']['target'])
        mono = axis_scores.five_axis_targets(demand(0, 0, 0, 3), {'tool_operation': tool_targets(-1.7, 0.14, 0.0)})
        self.assertEqual(mono['tool_operation']['by_facet']['responsiveness']['target'], 0.14)
        fit3, rows3 = axis_scores.five_axis_fit(values, demand(0, 0, 0, 3), {'tool_operation': {'by_facet': t3}})
        self.assertAlmostEqual(fit3, -4.0, places=4)
        self.assertEqual(rows3['tool_operation']['facets']['image_recognition']['term'], -4.0)

    def test_levels_one_and_two_stop_at_the_target_and_level_three_climbs_to_the_ceiling(self):
        """Owner 2026-11-13: routine levels pay nothing for surplus ability; a level-3 demand is capped at the category's
        ceiling (the best measured model): its fit is non-decreasing in z, strictly increasing between t3 and the
        ceiling, and the same min cuts anything above the ceiling."""
        targets = {'creativity': level_targets(-1.0, -0.5, 0.0, ceiling=0.6), 'coding': level_targets(),
                   'aesthetics': aesthetics_targets(-1.0, -0.5, 0.0, ceiling=0.6),
                   'tool_operation': tool_targets(-1.0, -0.5, 0.0, ceiling=0.6)}
        zs = [x / 10 for x in range(-15, 16)]

        def fit_at(d, t, z):
            return axis_scores.five_axis_fit(
                {'creativity': z,
                 'aesthetics': {'design': z, 'image_recognition': z},
                 'tool_operation': {'responsiveness': z, 'image_recognition': z}}, d, t)[0]
        for level in (1, 2):
            for d, key in ((demand(level, 0, 0, 0), 'creativity'),
                           (demand(0, 0, level, 0), 'aesthetics'),
                           (demand(0, 0, 0, level), 'tool_operation')):
                t = axis_scores.five_axis_targets(d, targets)
                rows = [t[key]] if key == 'creativity' else list((t.get(key) or {}).get('by_facet', {}).values())
                if not rows:
                    continue                                     # tool_operation level 1 asks for nothing
                target = max(r['target'] for r in rows)
                self.assertEqual({fit_at(d, t, z) for z in zs if z >= target}, {fit_at(d, t, target)})
        for d, key in ((demand(3, 0, 0, 0), 'creativity'),
                       (demand(0, 0, 3, 0), 'aesthetics'),
                       (demand(0, 0, 0, 3), 'tool_operation')):
            t = axis_scores.five_axis_targets(d, targets)
            fits = [fit_at(d, t, z) for z in zs]
            self.assertTrue(all(b >= a for a, b in zip(fits, fits[1:])))
            row3 = targets[key]['levels']['3']
            rows = [row3] if key == 'creativity' else list(row3['by_facet'].values())
            t3, ceiling = max(r['target'] for r in rows), min(r['ceiling']['value'] for r in rows)
            between = [z for z in zs if t3 <= z <= ceiling]
            self.assertGreater(len(between), 2)
            self.assertTrue(all(fit_at(d, t, b) > fit_at(d, t, a) for a, b in zip(between, between[1:])))
            self.assertEqual(fit_at(d, t, ceiling + 1.0), fit_at(d, t, ceiling))

    def test_a_candidate_at_or_below_t3_scores_as_before_the_ceiling(self):
        """Owner 2026-11-13: the ceiling changes only what lies above t3; any candidate with every demanded z <= t3 has
        the fit it had when the level-3 cap was t3 (a ceiling equal to t3)."""
        import random
        raised = {
            a: (tool_targets(ceiling=0.8) if a == 'tool_operation'
                else aesthetics_targets(ceiling=0.8) if a == 'aesthetics'
                else level_targets(ceiling=0.8))
            for a in TARGETS
        }
        rng = random.Random(7)
        for _ in range(200):
            d = demand(*(rng.randint(0, 3) for _ in range(4)))
            values = {a: rng.uniform(-3.0, 0.0) for a in ('creativity', 'coding')}
            img_z = rng.uniform(-3.0, 0.0)
            values['aesthetics'] = {'design': rng.uniform(-3.0, 0.0), 'image_recognition': img_z}
            values['tool_operation'] = {'responsiveness': rng.uniform(-3.0, 0.0), 'image_recognition': img_z}
            before = axis_scores.five_axis_fit(values, d, axis_scores.five_axis_targets(d, TARGETS))[0]
            after = axis_scores.five_axis_fit(values, d, axis_scores.five_axis_targets(d, raised))[0]
            self.assertEqual(before, after)

    def test_aesthetics_shares_image_recognition_at_levels_two_and_three_and_keeps_level_one_design_only(self):
        """Rule (2026-11-17): aesthetics level 1 reads design only (never excluding a model that lacks image_recognition);
        aesthetics levels 2 and 3 read min(term_design, term_image_recognition) sharing tool_operation.image_recognition,
        and exclude missing image_recognition under Mode B naming tool_operation.image_recognition."""
        shipped = axis_scores.load_five_axis()['anchor']['targets']
        t_l1 = axis_scores.five_axis_targets(demand(0, 0, 1, 0), shipped)['aesthetics']['by_facet']
        t_l2 = axis_scores.five_axis_targets(demand(0, 0, 2, 0), shipped)['aesthetics']['by_facet']
        t_l3 = axis_scores.five_axis_targets(demand(0, 0, 3, 0), shipped)['aesthetics']['by_facet']
        self.assertEqual(set(t_l1), {'design'})
        self.assertEqual(set(t_l2), {'design', 'image_recognition'})
        self.assertEqual(set(t_l3), {'design', 'image_recognition'})

        # Weak image_recognition bottlenecks aesthetics at L2 and L3, while L1 depends only on design.
        strong_design_weak_vision = {
            'creativity': 0.0, 'coding': 0.0,
            'aesthetics': {'design': 0.0, 'image_recognition': -2.0},
            'tool_operation': {'responsiveness': 0.5, 'image_recognition': -2.0},
        }
        strong_both = {
            'creativity': 0.0, 'coding': 0.0,
            'aesthetics': {'design': 0.0, 'image_recognition': 0.0},
            'tool_operation': {'responsiveness': 0.5, 'image_recognition': 0.0},
        }
        for lvl, expected_equal in ((1, True), (2, False), (3, False)):
            d = demand(0, 0, lvl, 0)
            tgts = axis_scores.five_axis_targets(d, shipped)
            f_weak = axis_scores.five_axis_fit(strong_design_weak_vision, d, tgts)[0]
            f_strong = axis_scores.five_axis_fit(strong_both, d, tgts)[0]
            if expected_equal:
                self.assertEqual(f_weak, f_strong)
            else:
                self.assertLess(f_weak, f_strong)

        # Mode B: missing image_recognition passes at aesthetics=1 and leaves automatic routing at aesthetics>=2.
        target = 'claude-sonnet-5-5'
        no_vision = row(demand(0.95, 0.95, 0.95, 0.9))
        no_vision['axes']['tool_operation']['facets'].pop('image_recognition', None)
        no_vision['axes']['tool_operation']['missing_facets'] = ['image_recognition']
        doc = document(self.accounts['models'], **{target: no_vision})
        at_l1 = self.plan(self.accounts, doc, profile={'axis_demand': demand(0, 1, 1, 0)})
        at_l2 = self.plan(self.accounts, doc, profile={'axis_demand': demand(0, 1, 2, 0)})
        self.assertFalse(any('no trusted data' in e for c in self.rows_for(at_l1, target) for e in c['excluded']))
        self.assertTrue(all(any('missing tool_operation.image_recognition' in e for e in c['excluded'])
                            for c in self.rows_for(at_l2, target)))

    def test_the_radar_stops_at_the_anchor_and_the_hover_names_the_level_three_headroom(self):
        """The radar spoke is (min(z, t3) - t1) / (t3 - t1) whatever the ceiling; a level-3 demand's credit above the
        anchor and its cap (the ceiling with the model that sets it) are display facts for the hover, computed from the
        fit rows, and only for categories demanded at level 3."""
        targets = {**TARGETS, 'creativity': level_targets(-1.0, -0.5, 0.0, ceiling=1.0),
                   'tool_operation': tool_targets(-1.0, -0.5, 0.0, ceiling=0.6)}
        values = {'creativity': 0.5, 'coding': -0.2,
                  'aesthetics': {'design': None, 'image_recognition': 0.1},
                  'tool_operation': {'responsiveness': 0.3, 'image_recognition': 0.1}}
        shares = axis_scores.five_axis_shares(values, targets)
        self.assertEqual((shares['creativity'], shares['tool_operation']), (1.0, 1.0))
        self.assertEqual(shares, axis_scores.five_axis_shares(values, TARGETS))     # the ceiling never moves a spoke
        d = demand(3, 2, 0, 3)
        rows = axis_scores.five_axis_fit(values, d, axis_scores.five_axis_targets(d, targets))[1]
        headroom = axis_scores.five_axis_headroom(rows, targets)
        self.assertEqual(set(headroom), {'creativity', 'tool_operation'})            # coding is demanded at level 2
        self.assertEqual(headroom['creativity'], {'above_anchor': 0.5, 'ceiling': 1.0, 'model': 'best'})
        name, deciding = min(rows['tool_operation']['facets'].items(), key=lambda kv: kv[1]['term'])
        tool = headroom['tool_operation']
        self.assertEqual(tool['facet'], name)
        self.assertEqual(tool['above_anchor'], round(max(0.0, min(deciding['score'], tool['ceiling'])), 4))
        t = axis_scores.five_axis_targets(d, targets)
        for z, shown in ((-0.4, 0.0), (1.4, 1.0)):       # nothing at or below the anchor; never more than the ceiling
            rows_z = axis_scores.five_axis_fit({**values, 'creativity': z}, d, t)[1]
            self.assertEqual(axis_scores.five_axis_headroom(rows_z, targets)['creativity']['above_anchor'], shown)


    def test_continuity_is_one_demand_level_of_the_highest_demanded_categories(self):
        targets = {**TARGETS, 'coding': level_targets(-2.0, -1.4, 0.0), 'tool_operation': tool_targets(-1.7, 0.14, 0.0)}
        self.assertEqual(axis_scores.five_axis_continuity_value(demand(1, 3, 0, 3), targets), 1.4)
        self.assertEqual(axis_scores.five_axis_continuity_value(demand(0, 0, 0, 3), targets), 0.0)    # t3 - t2 = 0
        self.assertEqual(axis_scores.five_axis_continuity_value(demand(0, 0, 0, 0), targets), 0.0)

    def test_missing_demanded_axis_leaves_automatic_routing_but_a_named_model_runs(self):
        target = 'claude-sonnet-5-5'
        doc = document(self.accounts['models'], **{target: row(demand(0.0, 0.95, 0.95, 0.9), missing=['creativity'])})
        blind = self.plan(self.accounts, doc, profile={'axis_demand': demand(2, 2, 0, 0)})
        sighted = self.plan(self.accounts, doc, profile={'axis_demand': demand(0, 2, 0, 0)})
        named = self.plan(self.accounts, doc, profile={'axis_demand': demand(2, 2, 0, 0)}, constraints={'model': target})
        self.assertTrue(all(any('no trusted data for the demanded category creativity' in e for e in c['excluded'])
                            for c in self.rows_for(blind, target)))
        self.assertFalse(any('no trusted data' in e for c in self.rows_for(sighted, target) for e in c['excluded']))
        chosen = next(c for c in named['ranking'] if c['id'] == named['choice'])
        self.assertEqual(account_fleet.canonical(chosen['bundle']['model'], self.accounts), target)
        self.assertIn('no trusted data for the demanded category creativity', ' '.join(chosen['notes']))

    def test_missing_usd_is_removed_not_defaulted(self):
        acc = copy.deepcopy(self.accounts)
        out = axis_scores.five_axis_overlay(acc, document(acc['models'], **{'claude-sonnet-5-5': row(0.8, None)}))
        info = account_fleet.model_spec(out, 'claude-sonnet-5-5')
        self.assertEqual(info['five_axis']['usd_status'], 'missing')
        self.assertNotIn('usd_per_hour', info)

    def test_unsourced_usd_is_never_priced_at_the_default(self):
        acc = copy.deepcopy(self.accounts)
        target = 'claude-sonnet-5-5'
        doc = document(acc['models'], **{target: row(0.8, None)})
        out = axis_scores.five_axis_overlay(acc, doc)
        info = account_fleet.model_spec(out, target)
        self.assertEqual(quota_economy.model_usd_per_hour(target, info), 0.0)
        self.assertEqual(quota_economy.unit_rate({'windows': {'w': {}}}, 'w', target, info), 0.0)
        auto = self.plan(acc, doc, profile={'axis_demand': demand(0, 2, 0, 0)})
        self.assertTrue(all(any('usd_per_hour has no cited source on a metered account' in e for e in c['excluded'])
                            for c in self.rows_for(auto, target)))
        named = self.plan(acc, doc, profile={'axis_demand': demand(0, 2, 0, 0)}, constraints={'model': target})
        chosen = next(c for c in named['ranking'] if c['id'] == named['choice'])
        self.assertEqual(account_fleet.canonical(chosen['bundle']['model'], acc), target)
        self.assertIn('its cost is not priced', ' '.join(chosen['notes']))

    def test_capacity_is_the_community_figure_of_the_account_plan(self):
        acc = copy.deepcopy(self.accounts)
        acc['accounts']['pi']['family'] = 'pi'      # discovery is off here; on a host it names the family
        out = axis_scores.five_axis_overlay(acc, document(acc['models']))
        spec = out['accounts']['claude']
        self.assertEqual(spec['capacity_usd'], {'seven_day': 1700.0, 'five_hour': 270.0})
        # Max 20x weekly_fable has no community value in CAPACITY here: unknown, with neither the template figure nor the burn prior.
        self.assertTrue(spec['capacity_unknown'])
        self.assertEqual(spec['capacity_source']['weekly_fable']['status'], 'missing')
        self.assertIsNone(quota_economy.capacity_usd(spec, 'weekly_fable'))
        self.assertEqual(out['accounts']['codex']['capacity_usd'], {'usage': 615.0})
        self.assertFalse(out['accounts']['codex'].get('capacity_unknown'))
        # Pi signs in with ChatGPT: the Codex account's plan and windows.
        self.assertEqual(out['accounts']['pi']['capacity_usd'], {'usage': 615.0})
        self.assertEqual(out['accounts']['pi']['capacity_source']['usage']['plan'], 'pro')
        # Antigravity has no community source: every window unknown.
        self.assertEqual(out['accounts']['antigravity']['capacity_usd'], {})
        self.assertTrue(out['accounts']['antigravity']['capacity_unknown'])
        # OpenCode ("free" pool) is an ordinary quota pool on the five-axis path: no unmetered/unlimited flag. Its vendor
        # publishes no capacity (plan-templates `capacity_unpublished`); its capacity is the maintainer's measurement
        # shipped beside that declaration (`capacity_measured`).
        self.assertFalse(out['accounts']['opencode'].get('unmetered'))
        self.assertFalse(out['accounts']['opencode'].get('unlimited'))
        self.assertEqual(out['accounts']['opencode']['capacity_unpublished']['kind'], 'vendor')
        measured = out['accounts']['opencode']['capacity_unpublished']['measured']
        self.assertEqual(out['accounts']['opencode']['capacity_usd'], {'allowance': measured['capacity_usd']})
        self.assertFalse(out['accounts']['opencode'].get('capacity_unknown'))

    def test_tie_break_order_net_score_then_wait_then_faster_then_fewer_usd_then_level(self):
        """Quota economy v3 + R2-F4: N = F - C is never rounded; C carries billed vs free, pool used share, and +fast burn.
        `earliest_reset_hours` is NOT in `five_axis_order` — reset timing enters only through C inside N."""
        self.assertNotIn('earliest_reset_hours', candidate_ranking.FIVE_AXIS_ORDER_KEYS)
        def cand(name, score=0.5, hours=1.0, usd=10.0, level=0.8, wait=0.0, place=0, reset=48.0, unmetered=False):
            return {'id': name, 'score': score, 'available_in_hours': wait or None, 'unmetered': unmetered,
                    'expected_hours': hours, 'duration_hours': hours, 'expected_usd': usd,
                    'components': {'five_axis_level': level, 'harness_place': place, 'earliest_reset_hours': reset}}
        # Pairwise properties of the docstring's tuple order: change one key in the better direction while every
        # later key moves the other way; the changed key alone decides, and the better candidate sorts first.
        base = dict(score=0.5, hours=1.0, usd=10.0, level=0.8, wait=0.0, place=0)
        worse_later = {
            'net_score': dict(wait=3.0, hours=5.0, usd=50.0, level=0.1, place=9),
            'wait_hours': dict(hours=5.0, usd=50.0, level=0.1, place=9),
            'unmetered': dict(hours=5.0, usd=50.0, level=0.1, place=9),
            'completion_hours': dict(usd=50.0, level=0.1, place=9),
            'usd': dict(level=0.1, place=9),
            'axis_level': dict(place=9),
            'harness_place': {},
        }
        better = {'net_score': dict(score=0.50001), 'wait_hours': dict(wait=0.0), 'unmetered': dict(unmetered=True),
                  'completion_hours': dict(hours=0.2),
                  'usd': dict(usd=5.0), 'axis_level': dict(level=0.9), 'harness_place': dict(place=0)}
        start = {'wait_hours': dict(wait=1.0), 'harness_place': dict(place=1)}
        self.assertEqual(tuple(better), candidate_ranking.FIVE_AXIS_ORDER_KEYS)
        for key in candidate_ranking.FIVE_AXIS_ORDER_KEYS:
            with self.subTest(key=key):
                loser = cand('loser', **{**base, **start.get(key, {})})
                winner = cand('winner', **{**base, **worse_later[key], **better[key]})
                self.assertEqual(candidate_ranking.five_axis_deciding_key(winner, loser), key)
                self.assertEqual([c['id'] for c in sorted([loser, winner], key=candidate_ranking.five_axis_order)],
                                 ['winner', 'loser'])
        # Reset timing alone never reorders: it enters only through C inside N.
        self.assertEqual(candidate_ranking.five_axis_deciding_key(cand('a', reset=1.0), cand('b', reset=160.0)), 'tie')
        self.assertEqual(axis_scores.FIVE_AXIS_DEFAULTS['weights']['fit'], 1.0)
        for gone in ('overqualification_weight', 'strong_level', 'pace', 'pace_smoothing'):
            self.assertNotIn(gone, axis_scores.FIVE_AXIS_DEFAULTS, gone)
        for gone in ('five_axis_overqualification', 'five_axis_gate', 'five_axis_gate_level',
                     'five_axis_pacing', 'five_axis_wait_cost', 'five_axis_beta', 'five_axis_beta_fallback',
                     'five_axis_over_line_usd', 'five_axis_non_expiring_under_line_usd'):
            self.assertFalse(hasattr(allocator, gone), gone)

    def test_window_clock_across_reset_unstarted_and_infinite_reset(self):
        """Quota economy v3: each window is read on its own clock. `five_axis_window_recovery` gives the elapsed fraction e of
        its period (the recovery line is C e), a rolling window that starts on first use is at e = 0, and a starter
        allowance (T = inf) never advances."""
        rec = quota_economy.five_axis_window_recovery(
            {'known': True, 'full': 100.0, 'hours': 168.0, 'remaining': 70.0, 'reset_hours': 84.0}, 1700.0)
        self.assertAlmostEqual(rec['capacity_usd'], 1700.0)
        self.assertAlmostEqual(rec['used_usd'], 510.0)
        self.assertAlmostEqual(rec['elapsed_frac'], 0.5)
        self.assertAlmostEqual(rec['line_now_usd'], 850.0)
        cross = quota_economy.five_axis_window_recovery(
            {'known': True, 'full': 100.0, 'hours': 168.0, 'remaining': 40.0, 'reset_hours': 2.0}, 1704.5)
        self.assertAlmostEqual(cross['elapsed_frac'], 1 - 2 / 168)
        self.assertAlmostEqual(cross['reset_hours'], 2.0)
        unstarted = quota_economy.five_axis_window_recovery(
            {'known': True, 'full': 100.0, 'hours': 168.0, 'remaining': 100.0, 'reset_hours': 168.0, 'unstarted': True}, 2580.0)
        self.assertTrue(unstarted['unstarted'])
        self.assertEqual((unstarted['elapsed_frac'], unstarted['used_usd']), (0.0, 0.0))
        starter = quota_economy.five_axis_window_recovery(
            {'known': True, 'full': 100.0, 'hours': None, 'remaining': 80.0, 'reset_hours': float('inf')}, 50.0)
        self.assertEqual((starter['elapsed_frac'], starter['line_now_usd'], starter['reset_hours']), (0.0, 0.0, float('inf')))
        self.assertAlmostEqual(starter['used_usd'], 10.0)
        self.assertIsNone(quota_economy.five_axis_window_recovery({'known': False}, 100.0))
        # The starter allowance's clock never runs: its need probability depends on use only.
        self.assertGreater(quota_economy.five_axis_need_probability({**starter, 'lump_usd': 5.0}, starter['used_usd']), 0.0)

    def test_nested_windows_and_5h_plus_weekly_price_only_the_dearest_long_window_once(self):
        """Quota economy v3: a candidate drawing the 5-hour window, the weekly window and the nested weekly_fable window
        pays its dearest long window once (never the sum); the 5-hour window keeps only feasibility."""
        acc = copy.deepcopy(self.accounts)
        doc = document(acc['models'], **{'claude-fable-5-1': row(0.85, usd=36.11)})
        doc['capacity'] = {
            'claude': {'max20': {
                'seven_day': window(1700.0, ref='claude-opus-5-5'),
                'five_hour': window(270.0, ref='claude-opus-5-5'),
                'weekly_fable': window(850.0, ref='claude-fable-5-1'),
            }},
            'codex': {'pro': {'usage': window(615.0)}},
        }
        acc = axis_scores.five_axis_overlay(acc, doc)
        usage = self.usage(acc, 'ample')
        # seven_day behind its line (80% left at mid-week), weekly_fable well ahead of it (30% left at mid-week).
        for w in usage['accounts']['claude']['windows']:
            if w['id'] == 'seven_day':
                w['remaining_pct_before_reset'] = 25.0
                w['seconds_until_reset'] = 84 * 3600
            elif w['id'] == 'five_hour':
                w['remaining_pct_before_reset'] = 90.0
                w['seconds_until_reset'] = int(2.5 * 3600)
            elif w['id'] == 'weekly_fable':
                w['remaining_pct_before_reset'] = 12.0
                w['seconds_until_reset'] = 84 * 3600
        # Claude alone: with no other account to take displaced work the windows price (round 15: the burst size is small, so a
        # window that another account could cover is nearly free; both weekly windows are tight here so that none of them can)
        with _synthetic_doc_ctx(doc):
            d = allocator.plan({'objective': 't', 'hours': 1.0, 'profile': {**PROFILE, 'axis_demand': demand(2, 2, 0, 0)}},
                               usage, NOW, accounts=acc, overrides=[], records=[], host_policy_config={'allowed_accounts': ['claude']})
        fable_high = next(c for c in d['ranking'] if c['id'] == 'fable51_high')
        opus_high = next(c for c in d['ranking'] if c['id'] == 'opus55_high')
        fable_windows = {w['window']: w for w in fable_high['economy']['windows']}
        self.assertEqual(set(fable_windows), {'seven_day', 'weekly_fable'})        # no 5-hour window prices
        self.assertEqual({w['window'] for w in opus_high['economy']['windows']}, {'seven_day'})
        dearest = max(fable_windows, key=lambda w: fable_windows[w]['cost'])
        self.assertEqual(fable_high['capacity']['window'], dearest)                # the dearer of its two long windows
        self.assertAlmostEqual(fable_high['components']['opportunity_cost'], fable_windows[dearest]['cost'], places=4)
        self.assertLess(fable_high['components']['opportunity_cost'],
                        sum(w['cost'] for w in fable_windows.values()))             # never the sum
        self.assertGreater(fable_high['components']['opportunity_cost'], opus_high['components']['opportunity_cost'])

    def test_a_pool_close_to_its_reset_is_cheaper_than_one_on_its_line_and_has_no_substitute_discount(self):
        """Quota economy v3 on the round-11 desync example (Pool A `claude`: 2h to reset with 40% left; Pool B `claude-2`:
        144h to reset exactly on the old recovery line): every window is priced on its own state and clock, with no
        pool absorbing another's spend. The pool about to reset pays far less than the one with a week still to run; a
        longer task that crosses Pool A's reset pays its second part on a fresh period."""
        acc = copy.deepcopy(self.accounts)
        acc.pop('_discovery', None)
        acc['accounts']['claude']['windows'] = {'seven_day': {'hours': 168}, 'five_hour': {'hours': 5}}
        acc['accounts']['claude-2']['windows'] = {'seven_day': {'hours': 168}, 'five_hour': {'hours': 5}}
        acc['accounts']['claude-2']['plan'] = 'pool_b'
        acc['accounts']['claude']['bundles'] = {
            'opus55_high': {'provider': 'claude', 'harness': 'claude', 'account': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'},
        }
        acc['accounts']['claude-2']['bundles'] = {
            'claude-2__opus55_high': {'provider': 'claude', 'harness': 'claude', 'account': 'claude-2', 'model': 'claude-opus-5-5', 'effort': 'high'},
        }
        base_rows = {name: row(0.5, usd=5.0) for name, info in acc['models'].items() if isinstance(info, dict)}
        doc = document(
            acc['models'],
            **{
                **base_rows,
                'claude-opus-5-5': row(demand(0.7333, 0.8, 0.8, 0.8000), usd=22.86, dur=1.0),
                'claude-sonnet-5-5': row(demand(0.6000, 0.6, 0.6, 0.7000), usd=12.83, dur=0.98),
                'claude-haiku-5-5': row(demand(0.5000, 0.45, 0.45, 0.5000), usd=2.67, dur=0.11),
                'glm-5.3-flash-free': row(demand(0.6820, 0.558, 0.558, 0.5000), usd=1.50, image_input='no'),
            },
        )
        doc['capacity'] = {
            'claude': {
                'max20': {'seven_day': window(1704.5, ref='claude-opus-5-5'),
                          'five_hour': window(1000.0, ref='claude-opus-5-5')},
                'pool_b': {'seven_day': window(2580.0, ref='claude-opus-5-5'),
                           'five_hour': window(1000.0, ref='claude-opus-5-5')},
            },
            'codex': {'pro': {'usage': window(615.0)}},
        }
        usage = self.usage(acc, 'ample')
        usage['accounts']['claude']['windows'] = [
            {'id': 'seven_day', 'remaining_pct_before_reset': 40.0, 'seconds_until_reset': 2 * 3600},
            {'id': 'five_hour', 'remaining_pct_before_reset': 95.0, 'seconds_until_reset': 5 * 3600},
        ]
        usage['accounts']['claude-2'] = {
            'status': 'fresh', 'available': True, 'fetched_at': NOW.isoformat(),
            'windows': [
                {'id': 'seven_day', 'remaining_pct_before_reset': 100.0 * 144.0 / 168.0, 'seconds_until_reset': 144 * 3600},
                {'id': 'five_hour', 'remaining_pct_before_reset': 95.0, 'seconds_until_reset': 5 * 3600},
            ],
        }

        def run_case(hours):
            with _synthetic_doc_ctx(doc):
                return allocator.plan(
                    {'objective': 'frontier rewrite', 'expected_hours': hours,
                     'profile': {**PROFILE, 'axis_demand': demand(2, 3, 0, 0), 'expected_hours': hours}},
                    copy.deepcopy(usage), NOW, accounts=copy.deepcopy(acc),
                    overrides=[], records=[], host_policy_config={'allowed_accounts': ['claude', 'claude-2']},
                )

        def pools(d):
            plain = lambda i: next(c for c in d['ranking'] if c['id'] == i)
            return plain('opus55_high'), plain('claude-2__opus55_high')

        for hours in (1.0, 1.9):        # the task ends before Pool A's reset: its last dollars lapse, so they cost less
            d = run_case(hours)
            pool_a, pool_b = pools(d)
            self.assertAlmostEqual(pool_a['components']['fit'], pool_b['components']['fit'])
            w_a0, w_b0 = pool_a['economy']['windows'][0], pool_b['economy']['windows'][0]
            self.assertLess(w_a0['need_start'], 1e-6)                    # 2h to the reset with 40% left: nothing of it is needed
            self.assertGreater(w_b0['need_start'], 0.4)                  # on its line, a week to run: a coin flip
            self.assertLessEqual(pool_a['components']['opportunity_cost'], pool_b['components']['opportunity_cost'])
            w_a = pool_a['economy']['windows'][0]
            self.assertEqual(w_a['window'], 'seven_day')
            self.assertAlmostEqual(w_a['elapsed_hours'], 166.0)
            self.assertEqual(w_a['spend_after_reset'], 0.0)
        before = pool_a['components']['opportunity_cost']      # the 1.9h task: all of it ends before Pool A's reset
        # 2h before the reset with a 3h task: one hour of it falls into Pool A's next period, where its first dollar is needed
        # again with the new period's own odds, so Pool A pays for that hour. Each pool is priced on its own account's
        # quota and its own clock (owner, 2026-12-08): Pool B's room takes nothing off Pool A's price.
        d3 = run_case(3.0)
        a3, _ = pools(d3)
        self.assertGreater(a3['economy']['windows'][0]['spend_after_reset'], 0.0)
        self.assertGreater(a3['components']['opportunity_cost'], before)
        # 6h: four of the six hours fall in the next period of Pool A.
        d6 = run_case(6.0)
        cross, _ = pools(d6)
        w_cross = cross['economy']['windows'][0]
        self.assertAlmostEqual(w_cross['spend_before_reset'], cross['expected_usd'] * 2.0 / 6.0, places=1)
        self.assertAlmostEqual(w_cross['spend_after_reset'], cross['expected_usd'] * 4.0 / 6.0, places=1)
        self.assertGreater(cross['components']['opportunity_cost'], a3['components']['opportunity_cost'])

    def test_image_input_exclusion_and_unknown_modality_mode_b(self):
        """Round 11 item 4: when the task reads images (tool_operation 3, or needs_visual), models with public image_input == 'no' are
        excluded; models with unknown modality leave automatic routing under Mode B (dispatched with warning only when
        named via --model)."""
        doc = document(
            self.accounts['models'],
            **{
                'gpt-6.1-sol': row(0.85, usd=6.12, image_input='no'),
                'claude-sonnet-5-5': row(0.85, usd=12.83, image_input='unknown'),
                'claude-opus-5-5': row(0.85, usd=22.86, image_input='yes'),
            },
        )
        # Level 3 (reading images or operating a GUI through screenshots):
        for vis_level in (3,):
            d = self.plan(self.accounts, doc, profile={'axis_demand': demand(1, 2, 0, vis_level)})
            sol_rows = self.rows_for(d, 'gpt-6.1-sol')
            sonnet_rows = self.rows_for(d, 'claude-sonnet-5-5')
            opus_rows = [c for c in self.rows_for(d, 'claude-opus-5-5') if not c['excluded']]
            self.assertTrue(all(any('model does not accept image input' in e for e in c['excluded']) for c in sol_rows))
            self.assertTrue(all(any('image_input modality has no cited source' in e for e in c['excluded']) for c in sonnet_rows))
            self.assertTrue(opus_rows)
        # Naming the unknown-modality model via --model dispatches it with a Mode B warning:
        named = self.plan(self.accounts, doc, profile={'axis_demand': demand(1, 2, 0, 3)},
                          constraints={'model': 'claude-sonnet-5-5'})
        chosen = next(c for c in named['ranking'] if c['id'] == named['choice'])
        self.assertEqual(account_fleet.canonical(chosen['bundle']['model'], self.accounts), 'claude-sonnet-5-5')
        self.assertIn('data error: image_input modality has no cited source; dispatched because it was named',
                      ' '.join(chosen['notes']))
        # Naming a model whose public data explicitly says no image input stays blocked even when named:
        blocked = self.plan(self.accounts, doc, profile={'axis_demand': demand(1, 2, 0, 3)},
                            constraints={'model': 'gpt-6.1-sol'})
        self.assertEqual(blocked['choice'], 'none')
        # Level 0-2 and no visual flag (no image input needed): neither is excluded for modality.
        text_only = self.plan(self.accounts, doc, profile={'axis_demand': demand(1, 2, 0, 2)})
        self.assertFalse(any('image input' in e or 'image_input' in e
                             for c in text_only['ranking'] for e in c['excluded']))
        # needs_visual is a required modality at any tool_operation level: the same two gates apply.
        for level in (0, 2):
            d = self.plan(self.accounts, doc, profile={'axis_demand': demand(1, 2, 0, level), 'needs_visual': True})
            self.assertTrue(all(any('model does not accept image input' in e for e in c['excluded'])
                                for c in self.rows_for(d, 'gpt-6.1-sol')))
            self.assertTrue(all(any('image_input modality has no cited source' in e for e in c['excluded'])
                                for c in self.rows_for(d, 'claude-sonnet-5-5')))
            self.assertTrue([c for c in self.rows_for(d, 'claude-opus-5-5') if not c['excluded']])

    def test_free_pool_mode_b_and_opencode_db_local_spend_lower_bound(self):
        """Round 11 item 5: 'free' models are an ordinary quota pool; when capacity is unreadable (opencode), they are
        marked capacity_unknown (out of automatic routing, surfaced in plan warnings and tray warnings, runnable via
        --model with 'quota unknown, spend unpriced' warning, and opencode.db token counts x public list price give U)."""
        import account_state
        tray_dir = str(Path(__file__).resolve().parents[3] / 'tray')
        if tray_dir not in sys.path:
            sys.path.insert(0, tray_dir)
        doc = document(self.accounts['models'], **{'glm-5.3-flash-free': row(0.75, usd=1.50, image_input='no')})
        acc = copy.deepcopy(self.accounts)
        acc['accounts']['opencode']['bundles'] = {
            'glm53_free': {'provider': 'opencode', 'harness': 'opencode', 'account': 'opencode', 'model': 'glm-5.3-flash-free'}
        }
        # The free plan as declared, with no capacity measurement shipped beside it: no C (the shipped one is read in
        # test_free_pool_unpublished.py).
        acc['plan_templates'] = {'opencode': {'free': {k: v for k, v in
                                                       provider_inventory.shipped_plan_templates()['opencode']['free'].items()
                                                       if k != 'capacity_measured'}}}
        acc.setdefault('_discovery', {}).setdefault('accounts', {})['opencode'] = {
            'usage': {'models': {'glm-5.3-flash-free': {'input': 1_000_000, 'output': 500_000, 'cache_read': 0, 'cost': 0.0}}}
        }
        auto = self.plan(acc, doc, profile={'axis_demand': demand(1, 2, 0, 0)})
        glm_rows = self.rows_for(auto, 'glm-5.3-flash-free')
        self.assertTrue(glm_rows)
        self.assertTrue(all(any('capacity_unknown (quota unknown, spend unpriced)' in e for e in c['excluded'])
                            for c in glm_rows))
        self.assertTrue(any('opencode: capacity_unknown — quota unknown, spend unpriced' in w
                            for w in auto['decision'].get('warnings', ())))
        # Naming --model glm-5.3-flash-free runs it with the "quota unknown, spend unpriced" warning and local spend U:
        named = self.plan(acc, doc, profile={'axis_demand': demand(1, 2, 0, 0)},
                          constraints={'model': 'glm-5.3-flash-free'})
        chosen = next(c for c in named['ranking'] if c['id'] == named['choice'])
        self.assertEqual(account_fleet.canonical(chosen['bundle']['model'], acc), 'glm-5.3-flash-free')
        self.assertIn('capacity_unknown (quota unknown, spend unpriced); dispatched because it was named',
                      ' '.join(chosen['notes']))
        self.assertIn('local opencode.db lower-bound spend', ' '.join(chosen['notes']))
        # Tray / account_state warnings surface opencode when five_axis is enabled:
        overlaid = copy.deepcopy(acc)
        overlaid = axis_scores.five_axis_overlay(overlaid, doc)
        self.assertGreater(overlaid['accounts']['opencode'].get('local_spend_usd', 0.0), 0.0)
        ws = account_state.warnings(overlaid.get('_discovery'), overlaid['accounts'])
        self.assertTrue(any('opencode:' in w and 'quota unknown, spend unpriced' in w for w in ws), ws)
        self.assertTrue(overlaid['accounts']['opencode'].get('five_axis_free_pool'))

    # ---- round 12 -------------------------------------------------------------------------------------------------

    def test_a_new_model_without_a_sourced_price_never_wins_through_a_default(self):
        """A model without a cited `usd_per_hour` is unpriced and leaves automatic routing on a metered account; no
        default price makes it the cheapest option."""
        acc = copy.deepcopy(self.accounts)
        acc['models']['newcomer-9'] = copy.deepcopy(acc['models']['claude-opus-5-5'])
        acc['models']['newcomer-9'].pop('usd_per_hour', None)
        acc['accounts']['claude']['bundles']['newcomer_high'] = {'model': 'newcomer-9', 'effort': 'high'}
        self.assertTrue(quota_economy.usd_unpriced('newcomer-9', acc['models']['newcomer-9']))
        self.assertEqual(quota_economy.model_usd_per_hour('newcomer-9', acc['models']['newcomer-9']), 0.0)
        for state in ('ample', 'claude scarce'):
            decision = allocator.plan({'objective': 't', 'profile': {**PROFILE, 'primary_level': 3}},
                                      self.usage(acc, state), NOW, accounts=copy.deepcopy(acc), overrides=[], records=[],
                                      host_policy_config=self.policy)
            rows = [c for c in decision['ranking'] if c['bundle']['model'] == 'newcomer-9']
            self.assertTrue(rows)
            self.assertTrue(all(any('usd_per_hour has no cited source' in e for e in c['excluded']) for c in rows))
            self.assertNotEqual(decision['choice'], rows[0]['id'])

    def test_every_shipped_model_carries_a_sourced_price_or_says_it_has_none(self):
        shipped = axis_scores.load_five_axis()
        for name, row in shipped['models'].items():
            usd = row['usd_per_hour']
            if usd.get('status') == 'ok':
                self.assertTrue(usd.get('sources'), name)
            else:
                self.assertIsNone(usd.get('value'), name)
                self.assertIn('no_cited_source', {e['reason'] for e in row['data_errors']}, name)

    def test_fable_5_2_reads_its_own_sessions_figure_and_converts_the_rest_from_fable_5_1(self):
        """User 2026-11-10 ("后续同系列新出，缺少实测数据的情况下，先按照同系列的全分数进行折算，不要留下任何一个默认值或者
        fallback"): every type score claude-fable-5-2 does not measure is claude-fable-5-1's (its same-series sibling) moved along
        the type score's fit on tier by the two tiers' difference. Its usd_per_hour is the figure of arena.ai's Agent sessions
        when that board lists it, else 5.1's times the declared API list price ratio over the community token mix. No
        pessimistic 0, no option-B fallback. Its maintainer image-input declaration (2026-11-12) stays its own."""
        shipped = axis_scores.load_five_axis()
        fable52, fable51 = shipped['models']['claude-fable-5-2'], shipped['models']['claude-fable-5-1']
        usd = fable52['usd_per_hour']
        # Rule: a model arena.ai's Agent sessions list has its own community figure; one they do not list is converted from
        # its sibling at the price ratio; neither is ever the option-B fallback.
        self.assertFalse(usd['fallback'])
        self.assertIn(usd['kind'], ('community', 'converted'))
        if usd['kind'] == 'converted':
            self.assertEqual(usd['sources']['base']['model'], 'claude-fable-5-1')
            self.assertAlmostEqual(usd['value'], round(fable51['usd_per_hour']['value'] * usd['sources']['ratio'], 3), places=2)
            self.assertAlmostEqual(usd['sources']['ratio'], 0.8, places=4)      # $8/$40/$0.20 against $10/$50/$0.25
        else:
            self.assertEqual(usd['used'], ['arena.agent_sessions'])
            self.assertEqual(usd['value'], usd['sources']['arena.agent_sessions']['value'])      # the cited reading, nothing else
        self.assertEqual((fable52['image_input']['status'], fable52['image_input']['source']), ('yes', 'maintainer.image_input'))
        fits = shipped['estimate_fits']
        rejected = shipped['rejected_fits']
        t, tb = fable52['tier']['value'], fable51['tier']['value']
        estimated = 0
        for axis, ax in fable52['axes'].items():
            for comp, row in ax['facets'].items():
                self.assertIn(row['status'], ('measured', 'measured_partial', 'estimated'), (axis, comp))
                if row['status'] != 'estimated':
                    continue
                estimated += 1
                est, base = row['estimate'], fable51['axes'][axis]['facets'][comp]
                fit_key = f'{axis}.{comp}~tier'
                self.assertEqual((est['method'], est['base_model']), ('sibling_shift', 'claude-fable-5-1'))
                if fit_key in fits:
                    f = fits[fit_key]
                    self.assertEqual({k: est[k] for k in ('r', 'skill', 'loo_rmse', 'n')},
                                     {'r': round(f['r'], 4), 'skill': round(f['skill'], 4), 'loo_rmse': round(f['loo_rmse'], 4),
                                      'n': f['n']})
                    self.assertAlmostEqual(row['value'], base['value'] + f['b'] * (t - tb), places=3)
                else:
                    # R2-F3: rejected fits (e.g. coding.faithfulness~tier with skill <= 0) never add noise slope (shift = 0)
                    self.assertIn(fit_key, rejected)
                    self.assertEqual(est['shift'], 0.0)
                    self.assertAlmostEqual(row['value'], base['value'], places=4)
        self.assertTrue(estimated)
        # Design Arena lists it: its evidence is not Artificial Analysis alone.
        self.assertFalse(fable52['evidence']['aa_only'])
        self.assertFalse(fable51['evidence']['aa_only'])

    def test_no_history_read_by_five_axis_economics(self):
        """Round 11 item 2: five-axis economics reads ONLY current-period window state (C, U, t0, T) + in-flight leases +
        public model data. Fails if usage samples, capacity.json, or completed ledger
        history is read or changes any five-axis score."""
        doc = document(self.accounts['models'])
        acc = copy.deepcopy(self.accounts)
        usage = self.usage(acc, 'ample')
        # Inject poisoned 24h burn rates into usage windows and completed history into records:
        usage_poisoned = copy.deepcopy(usage)
        for row_u in usage_poisoned['accounts'].values():
            for w in row_u.get('windows', ()):
                w['pct_per_hour_24h'] = 999.0
                w['historical_samples'] = [1, 2, 3]
        completed_history = [
            {'ts': '2026-11-04T08:00:00Z', 'status': 'completed',
             'bundle': {'account': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high', 'bundle_id': 'opus55_high'},
             'expected_usd': 500.0, 'expected_hours': 10.0}
        ]
        with _synthetic_doc_ctx(doc):
            clean = allocator.plan({'objective': 't', 'profile': {**PROFILE, 'axis_demand': demand(2, 3, 0, 0)}},
                                   usage, NOW, accounts=copy.deepcopy(acc), overrides=[], records=[],
                                   host_policy_config=self.policy)
            poisoned = allocator.plan({'objective': 't', 'profile': {**PROFILE, 'axis_demand': demand(2, 3, 0, 0)}},
                                      usage_poisoned, NOW, accounts=copy.deepcopy(acc), overrides=[],
                                      records=completed_history, host_policy_config=self.policy)
        self.assertEqual(clean['choice'], poisoned['choice'])
        self.assertEqual({c['id']: c['score'] for c in clean['ranking']},
                         {c['id']: c['score'] for c in poisoned['ranking']})

    def test_classifier_axis_demand_is_projected_deterministically_and_caller_demand_is_validated(self):
        # Classifier profiles omit axis_demand and project it deterministically from (work_kind, primary_level, secondary_kind, secondary_level).
        projected = task_intake.validate_profile(dict(PROFILE))
        self.assertEqual(projected['axis_demand'], task_intake.project_axis_demand('code_implementation', 2))
        self.assertEqual(projected['axis_demand'], demand(1, 2, 0, 1))
        # Tropical max envelope properties across all 11 atomic work kinds: monotonicity in depth, identity on 'none'/0, idempotence, symmetry.
        for kind in task_intake.WORK_KINDS:
            d1, d2, d3 = (task_intake.project_axis_demand(kind, s) for s in (1, 2, 3))
            self.assertTrue(all(d1[a] <= d2[a] <= d3[a] for a in axis_scores.FIVE_AXES), kind)
            self.assertEqual(task_intake.project_axis_demand(kind, 2, 'none', 0), d2)
            self.assertEqual(task_intake.project_axis_demand(kind, 2, kind, 2), d2)
        for k1 in ('creative_ideation', 'architecture_reasoning', 'code_implementation'):
            for k2 in ('frontend_ui', 'visual_analysis', 'live_loop'):
                self.assertEqual(task_intake.project_axis_demand(k1, 2, k2, 3),
                                 task_intake.project_axis_demand(k2, 3, k1, 2))
        # Cognitive role invariants: creative_ideation is P on creativity and 0 on coding; architecture_reasoning is P on coding and S on creativity (caps at L2);
        # live_loop holds tool_operation at 2 across depths; gui_control holds tool_operation at 3 across depths.
        self.assertEqual(task_intake.project_axis_demand('creative_ideation', 3), demand(3, 0, 1, 0))
        self.assertEqual(task_intake.project_axis_demand('architecture_reasoning', 3), demand(2, 3, 0, 0))
        self.assertEqual([task_intake.project_axis_demand('live_loop', s)['tool_operation'] for s in (1, 2, 3)], [2, 2, 2])
        self.assertEqual([task_intake.project_axis_demand('gui_control', s)['tool_operation'] for s in (1, 2, 3)], [3, 3, 3])
        # Explicit caller axis_demand (e.g. grid sweeps) is validated strictly.
        prof = task_intake.validate_profile({**PROFILE, 'axis_demand': demand(1, 2, 3, 0)})
        self.assertEqual(prof['axis_demand'], demand(1, 2, 3, 0))
        self.assertEqual(axis_scores.five_axis_demand({'profile': prof}), demand(1, 2, 3, 0))
        for bad in (demand(1, 2, 4, 0), {**demand(1, 2, 3, 0), 'economy': 1}, {'creativity': 1}, demand(True, 2, 3, 0)):
            with self.assertRaises(ValueError):
                task_intake.validate_profile({**PROFILE, 'axis_demand': bad})
        self.assertEqual(axis_scores.five_axis_demand({'profile': {**PROFILE, 'axis_demand': demand(0, 0, 0, 0)}}), demand(0, 0, 0, 0))

    def test_the_scorer_schema_asks_for_eleven_observable_fields_and_never_raw_axis_demand(self):
        caps = {'routes': {'code_implementation': {}, 'other_or_mixed': {}}}
        schema = scorer_client.scorer_schema(caps)
        expected = {'work_kind', 'primary_level', 'secondary_kind', 'secondary_level', 'access',
                    'needs_repo_files', 'local_only', 'needs_visual', 'wants_fast', 'expected_hours', 'task_count'}
        self.assertEqual(set(schema['properties']), expected)
        self.assertEqual(set(schema['required']), expected)
        self.assertNotIn('axis_demand', schema['properties'])

    def test_can_wait_hours_defers_only_for_higher_net_score_without_fixed_wait_cost_constant(self):
        """Rounds 8-13b + F3: no fixed 0.15 delay penalty and no 0.06 five_axis_wait_cost constant on the five-axis path.
        Without `can_wait_hours`, `plan()` starts the best ready-now candidate immediately; when `can_wait_hours` is given,
        a task defers when and only when a waiting candidate has a strictly higher unrounded net score `N = F - C` than the
        best ready-now candidate (so a local routine task where Claude's $1,700 pool costs less per dollar than Codex's $615
        pool defers, while an outbound routine task where free `dot` has `C = 0` starts immediately)."""
        self.assertFalse(hasattr(allocator, 'five_axis_wait_cost'))
        base = {name: row(0.55, usd=5.0) for name, info in self.accounts['models'].items() if isinstance(info, dict)}
        doc = document(self.accounts['models'],
                       **{**base,
                          'claude-opus-5-5': row(demand(0.733, 0.8, 0.8, 0.800), usd=22.86),
                          'gpt-6.1-sol': row(demand(0.587, 0.787, 0.787, 0.732), usd=6.12)})
        # Without can_wait_hours: resolves to the best immediately startable candidate when there is one (never a deferral),
        # and `better_if_waiting` never names candidates beyond `can_wait_hours`.
        immediate = self.plan(self.accounts, doc, state='5h-only scarce',
                              profile={'work_kind': 'architecture_reasoning', 'axis_demand': demand(3, 3, 0, 0), 'access': 'read-only'})
        self.assertEqual(immediate['decision']['action'], 'start')
        self.assertEqual(immediate['selected_bundle']['account'], 'codex')
        self.assertNotIn('better_if_waiting', immediate['decision'])
        chosen_now = next(c for c in immediate['ranking'] if c['id'] == immediate['choice'])
        self.assertGreater(immediate['ranking'][0]['score'], chosen_now['score'])
        # With can_wait_hours: defers iff the waiting candidate has strictly higher unrounded N = F - C.
        routine = self.plan(self.accounts, doc, state='5h-only scarce', can_wait_hours=4.0,
                            profile={'axis_demand': demand(0, 1, 0, 0)})
        routine_free = self.plan(self.accounts, doc, state='5h-only scarce', can_wait_hours=4.0,
                                 profile={'work_kind': 'architecture_reasoning', 'axis_demand': demand(0, 1, 0, 0), 'needs_repo_files': False, 'local_only': False, 'access': 'read-only'})
        frontier = self.plan(self.accounts, doc, state='5h-only scarce', can_wait_hours=4.0,
                             profile={'work_kind': 'architecture_reasoning', 'axis_demand': demand(3, 3, 0, 0), 'access': 'read-only'})
        ready_now = max((c for c in routine['ranking'] if not c.get('excluded') and not c.get('available_in_hours')),
                        key=lambda c: c['score'])
        self.assertEqual(routine['ranking'][0]['score'], max(c['score'] for c in routine['ranking'] if not c.get('excluded')))
        # Round 15 + R2-F11: with the v3.1 task-sized burst size at 10% weekly use, neither pool's quota costs above float64
        # resolution, so waiting candidates do not beat ready-now N and the routine task starts now on codex:
        self.assertEqual(round(routine['ranking'][0]['score'], 4), round(ready_now['score'], 4))
        self.assertEqual(routine['decision']['action'], 'start')
        self.assertEqual(ready_now['bundle']['account'], 'codex')
        # When codex is over its weekly line and claude's 7-day has moderate use (<100% slack so codex prices >0, while
        # claude's 7-day is still well under its line behind its 5h wait), routine defers for claude's strictly higher N = F - C:
        from unittest.mock import patch as _patch
        tight_codex_usage = self.usage(self.accounts, '5h-only scarce')
        for w in tight_codex_usage['accounts']['codex']['windows']:
            if w['id'] == 'usage':
                w['remaining_pct_before_reset'] = 8.0
                w['observed_remaining_pct'] = 8.0
                w['used_pct'] = 92.0
        for w in tight_codex_usage['accounts']['claude']['windows']:
            if w['id'] == 'seven_day':
                w['remaining_pct_before_reset'] = 45.0
                w['observed_remaining_pct'] = 45.0
                w['used_pct'] = 55.0
        with _synthetic_doc_ctx(doc):
            routine_tight = allocator.plan(
                {'objective': 't', 'can_wait_hours': 4.0,
                 'profile': {**PROFILE, 'axis_demand': demand(0, 1, 0, 0)}},
                tight_codex_usage, NOW, accounts=copy.deepcopy(self.accounts),
                overrides=[], records=[], host_policy_config={'allowed_accounts': ['claude', 'codex']},
            )
        ready_tight = max((c for c in routine_tight['ranking'] if not c.get('excluded') and not c.get('available_in_hours')),
                          key=lambda c: c['score'])
        self.assertGreater(routine_tight['ranking'][0]['score'], ready_tight['score'])
        self.assertEqual(routine_tight['decision']['action'], 'defer')
        self.assertEqual(routine_free['decision']['action'], 'start')
        self.assertEqual(routine_free['selected_bundle']['account'], 'dot')
        self.assertEqual(frontier['decision']['action'], 'defer')
        self.assertEqual(frontier['selected_bundle']['account'], 'claude')
        self.assertGreater(frontier['decision']['start_after_hours'], 0.0)

    def test_roll_launches_best_ready_now_without_can_wait_and_never_launches_a_defer(self):
        """Rounds 9-10 (F1 + --can-wait-hours CLI): roll without --can-wait-hours launches the best ready-now candidate
        when 5h is empty on the top owner; when --can-wait-hours is passed on the CLI, plan and roll return
        start_after_hours (caller_action='wait_for_reset') and roll never launches into an empty window."""
        import contextlib
        import io
        import json
        from unittest.mock import patch
        import roll
        base = {name: row(0.55, usd=5.0) for name, info in self.accounts['models'].items() if isinstance(info, dict)}
        doc = document(self.accounts['models'],
                       **{**base,
                          'claude-opus-5-5': row(demand(0.733, 0.8, 0.8, 0.800), usd=22.86),
                          'gpt-6.1-sol': row(demand(0.587, 0.787, 0.787, 0.732), usd=6.12)})
        launched_bundles = []

        def run_roll_cli(extra_argv=()):
            acc = copy.deepcopy(self.accounts)
            usage = self.usage(acc, '5h-only scarce')
            profile = {**PROFILE, 'work_kind': 'architecture_reasoning', 'axis_demand': demand(3, 3, 0, 0), 'access': 'read-only'}

            def fake_plan_stage(payload, cli_args):
                t = dict(payload['task'], profile=profile)
                if getattr(cli_args, 'can_wait_hours', None) is not None and t.get('can_wait_hours') is None:
                    t['can_wait_hours'] = cli_args.can_wait_hours
                with _synthetic_doc_ctx(doc):
                    d = allocator.plan(t, usage, NOW, accounts=acc,
                                       overrides=[], records=[], host_policy_config=self.policy)
                return d, 0

            argv = ['route_judge.py', 'roll', '--task', 'frontier proof', '--task-id', 't-f1', '--hours', '2.0',
                    '--parent-id', 'parent-1', '--new-worker', *extra_argv]
            buf = io.StringIO()
            with patch.object(sys, 'argv', argv), \
                    patch.object(route_judge, 'plan_stage', side_effect=fake_plan_stage), \
                    patch.object(usage_reading, 'usage_snapshot', return_value=usage), \
                    patch.object(route_judge.antigravity_plan, 'refresh_in_background'), \
                    patch.object(roll, 'resolve_parent', return_value=('parent-1', 'cli', 'parent-1')), \
                    patch.object(roll.registry, 'pending', return_value=[]), \
                    patch.object(roll.registry, 'reusable_workers', return_value=[]), \
                    patch.object(roll, 'can_launch_via_paseo', return_value=False), \
                    patch.object(roll, 'cli', side_effect=lambda _a, out, b, _txt, **_kw: (
                        launched_bundles.append((b['account'], b['model'])) or
                        (dict(out, launched=True, dispatch_mode='cli',
                              caller_action='already_launched_do_not_respawn',
                              worker={'pid': 123, 'output': 'o', 'stderr': 'e'}), 0))), \
                    contextlib.redirect_stdout(buf):
                code = route_judge.main()
            return json.loads(buf.getvalue()), code

        res_now, code_now = run_roll_cli()
        self.assertEqual(code_now, 0)
        self.assertEqual(res_now['status'], 'launched')
        self.assertEqual(res_now['worker']['account'], 'codex')
        self.assertEqual(launched_bundles, [('codex', 'gpt-6.1-sol')])

        launched_bundles.clear()
        res_defer, code_defer = run_roll_cli(['--can-wait-hours', '4'])
        self.assertEqual(code_defer, 2)
        self.assertEqual(res_defer['status'], 'blocked')
        self.assertEqual(res_defer['caller_action'], 'wait_for_reset')
        self.assertEqual(res_defer['worker']['account'], 'claude')
        self.assertEqual(res_defer['start_after_hours'], 3.0)
        self.assertEqual(launched_bundles, [])


class GrokPlanCapacityRuleTests(unittest.TestCase):
    """Task 7 redo (user 2026-11-11): Grok tier -> plan & cited price via plan-templates.json, runtime Claude-price
    capacity rule, Opus 5.5 usd_per_hour via same_model, and zero plan/price literals in Python code paths."""

    def test_detected_tiers_map_to_plan_and_cited_vendor_price_via_data(self):
        import provider_inventory
        accounts = account_fleet.load_accounts(account_fleet.reference_fleet_path())
        grok_table = provider_inventory.plan_table(accounts, 'grok')
        claude_table = provider_inventory.plan_table(accounts, 'claude')
        self.assertNotIn('supergrok', grok_table)
        expected = [
            ('SuperGrok', 'premium', 30),
            ('GrokPro', 'premium', 30),
            ('Grok Pro', 'premium', 30),
            ('Premium', 'premium', 30),
            ('The X Subscription Premium', 'premium', 30),
            ('Super', 'super', 100),
            ('The X Subscription Super', 'super', 100),
            ('Ultra', 'ultra', 200),
            ('Plus', 'plus', 8),
            ('Free', 'free', 0),
        ]
        for tier_label, plan_id, monthly_usd in expected:
            with self.subTest(tier=tier_label):
                resolved = provider_inventory.configured_plan('grok', tier_label, accounts=accounts)
                self.assertEqual(resolved, plan_id)
                self.assertEqual(grok_table[resolved]['price_usd_per_month'], monthly_usd)
                src = grok_table[resolved]['price_source']
                self.assertEqual(src['kind'], 'vendor')
                self.assertTrue(str(src['url']).startswith('https://'))
        for claude_plan, monthly_usd in (('pro', 20), ('max5', 100), ('max20', 200)):
            self.assertEqual(claude_table[claude_plan]['price_usd_per_month'], monthly_usd)
            self.assertEqual(claude_table[claude_plan]['price_source']['kind'], 'vendor')
            self.assertTrue(str(claude_table[claude_plan]['price_source']['url']).startswith('https://'))
        for bad in ('UnrecognizedFutureTier', 'subscription'):
            self.assertIsNone(provider_inventory.plan_defaults(
                accounts, 'grok', provider_inventory.configured_plan('grok', bad, accounts=accounts)))

    def test_runtime_capacity_matches_same_price_or_scales_nearest_claude_plan_and_yields_to_measurements(self):
        import provider_inventory
        scores = axis_scores.load_five_axis()
        claude_cap = {
            p: float(scores['capacity']['claude'][p]['seven_day']['capacity_usd'])
            for p in ('pro', 'max5', 'max20')
        }

        def overlay_for_tier(tier_label, extra_scores=None):
            snap = {
                'accounts': {
                    'grok': {
                        'family': 'grok', 'status': 'ready', 'billing': 'subscription',
                        'plan': provider_inventory.configured_plan('grok', tier_label) if tier_label else None,
                        'plan_source': 'settings_api' if tier_label else None,
                        'usage_windows': ['credits'],
                    },
                    'grok-bot': {'family': 'grok-bot', 'status': 'ready', 'billing': 'unknown'},
                },
                'launchers': {},
            }
            fleet = provider_inventory.apply(account_fleet.load_accounts(account_fleet.reference_fleet_path()), snap)
            return axis_scores.five_axis_overlay(fleet, extra_scores or scores)

        # Exact-price matches: Super ($100) == claude/max5 ($100), Ultra ($200) == claude/max20 ($200).
        for tier_label, ref_plan in (('Super', 'max5'), ('Ultra', 'max20')):
            over = overlay_for_tier(tier_label)
            for acct in ('grok', 'grok-bot'):
                self.assertFalse(over['accounts'][acct].get('capacity_unknown'))
                self.assertAlmostEqual(over['accounts'][acct]['capacity_usd']['credits'], claude_cap[ref_plan], places=2)
                src = over['accounts'][acct]['capacity_source']['credits']
                self.assertEqual((src['match'], src['price_ratio'], src['reference_plan']), ('exact_price', 1.0, ref_plan))
                self.assertIn(f'same-price claude subscription: claude/{ref_plan}', src['evidence'])

        # Nearest-price ratio scaling: SuperGrok -> premium ($30) -> 30/20 * claude/pro ($20); Plus ($8) -> 8/20 * claude/pro ($20).
        for tier_label, expected_plan, ratio in (('SuperGrok', 'premium', 30.0 / 20.0), ('Plus', 'plus', 8.0 / 20.0)):
            over = overlay_for_tier(tier_label)
            expected = round(claude_cap['pro'] * ratio, 2)
            for acct in ('grok', 'grok-bot'):
                self.assertFalse(over['accounts'][acct].get('capacity_unknown'))
                self.assertAlmostEqual(over['accounts'][acct]['capacity_usd']['credits'], expected, places=2)
                src = over['accounts'][acct]['capacity_source']['credits']
                self.assertEqual((src['plan'], src['match'], src['reference_plan']), (expected_plan, 'nearest_price_scaled', 'pro'))
                self.assertAlmostEqual(src['price_ratio'], ratio, places=4)
                self.assertIn('nearest plan by price is claude/pro', src['evidence'])

        # Free ($0) and missing tier stay capacity_unknown (never defaulted).
        for unpriced in ('Free', None):
            over = overlay_for_tier(unpriced)
            self.assertTrue(over['accounts']['grok-bot'].get('capacity_unknown'))
            self.assertEqual(over['accounts']['grok-bot']['capacity_usd'], {})

        # Direct measurement on capacity['grok']['premium']['credits'] overrides the maintainer rule automatically.
        measured_scores = json.loads(json.dumps(scores))
        measured_scores.setdefault('capacity', {}).setdefault('grok', {}).setdefault('premium', {})['credits'] = {
            'capacity_usd': 410.0, 'rung': 1, 'status': 'ok', 'sources': [{'source': 'community.test', 'value': 410.0}],
        }
        over_measured = overlay_for_tier('SuperGrok', extra_scores=measured_scores)
        self.assertEqual(over_measured['accounts']['grok-bot']['capacity_usd']['credits'], 410.0)
        self.assertNotIn('rule', over_measured['accounts']['grok-bot']['capacity_source']['credits'])


    def test_antigravity_tier_mapping_lives_only_in_plan_templates_with_no_default_plan(self):
        import ast
        refs_dir = Path(__file__).resolve().parent.parent / 'references'
        scripts_dir = Path(__file__).resolve().parent
        plan_templates = json.loads((refs_dir / 'plan-templates.json').read_text(encoding='utf-8'))
        for family, plans in plan_templates.items():
            self.assertNotIn('default', plans, f'{family} must not declare a default plan')
        agy_plans = plan_templates['antigravity']
        self.assertEqual(set(agy_plans), {'pro', 'ultra5', 'ultra20'})
        for plan_key, tpl in agy_plans.items():
            self.assertEqual(tpl['price_source']['kind'], 'vendor', plan_key)
            self.assertTrue(tpl['price_source']['url'].startswith('https://'), plan_key)
            self.assertTrue(tpl.get('tiers'), plan_key)

        forbidden_agy_tiers = {
            'g1-pro-tier', 'g1-ultra-lite-tier', 'g1-ultra-tier',
            'google ai pro', 'google ai ultra', 'google ai ultra (5x)', 'google ai ultra (20x)',
        }
        for fname in ('antigravity_plan.py', 'provider_inventory.py', 'axis_scores.py', 'candidate_eval.py'):
            path = scripts_dir / fname
            tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertNotIn(node.value.strip().lower(), forbidden_agy_tiers, f'{fname}:{node.lineno}')
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'plan_defaults':
                    for arg in node.args:
                        if isinstance(arg, ast.Constant) and arg.value == 'default':
                            self.fail(f'{fname}:{node.lineno} calls plan_defaults(..., "default")')


class FloorScoreProvenanceTests(unittest.TestCase):
    """Rule (reference_provenance.validate_scores_against_floors, owner 2026-11-19, round 7): a shipped maintainer score on
    responsiveness that reads faster than the same row's declared response floor refuses the references, naming both; a
    score at or slower than the floor passes."""

    def test_a_maintainer_score_faster_than_the_floor_is_refused_and_one_slower_passes(self):
        import reference_provenance
        acc = {'models': {'pro': {'response_time_source': {'kind': 'maintainer', 'as_of': '2026-11-19', 'min_seconds': 600,
                                                            'statement': 's'}}},
               'provider_names': {'statement': 'none', 'defaults': {}, 'rows': {}}}
        meas = {'sources': {'aa.ttfa': {'scale': {'anchor_raw': -3.0, 'sd_panel': 1.0}}}}
        levels = {str(k): {'target': t} for k, t in ((1, -5.0), (2, -1.0), (3, 1.0))}
        five = {'anchor': {'targets': {'tool_operation': {'facets': {'responsiveness': {'levels': levels}}}}}}

        def scores(level):
            return {'scores': {'pro': {'tool_operation.responsiveness': {'level': level, 'kind': 'maintainer',
                                                                          'as_of': '2026-11-11'}}}}
        z_floor = -math.log(600) + 3.0                    # -3.397: level 1.4 on this scale
        with self.assertRaisesRegex(ValueError, 'pro tool_operation.responsiveness level 2.*response_time_source'):
            reference_provenance.validate_scores_against_floors(scores(2.0), acc, five, meas)
        reference_provenance.validate_scores_against_floors(scores(1.0), acc, five, meas)
        self.assertLess(-5.0, z_floor)

    def test_a_score_under_another_spelling_of_the_row_is_checked_too(self):
        """Round 8 item 2: the score's key is resolved to its row first (an alias, a provider-qualified name), as the
        overlay reads it, so writing the score under another spelling does not pass the check."""
        import reference_provenance
        acc = {'models': {'pro': {'response_time_source': {'kind': 'maintainer', 'as_of': '2026-11-19', 'min_seconds': 600,
                                                            'statement': 's'}}},
               'aliases': {'Pro via consult': 'pro'}, 'provider_names': {'statement': 'none', 'defaults': {}, 'rows': {}}}
        meas = {'sources': {'aa.ttfa': {'scale': {'anchor_raw': -3.0, 'sd_panel': 1.0}}}}
        levels = {str(k): {'target': t} for k, t in ((1, -5.0), (2, -1.0), (3, 1.0))}
        five = {'anchor': {'targets': {'tool_operation': {'facets': {'responsiveness': {'levels': levels}}}}}}
        for key in ('Pro via consult', 'vendor/pro', 'vendor/Pro via consult'):
            for target in reference_provenance.FLOOR_TARGETS:
                doc = {'scores': {key: {target: {'level': 2.0, 'kind': 'maintainer', 'as_of': '2026-11-11'}}}}
                with self.subTest(key=key, target=target), \
                        self.assertRaisesRegex(ValueError, f'{re.escape(key)} \\(row pro\\) {re.escape(target)} level 2'):
                    reference_provenance.validate_scores_against_floors(doc, acc, five, meas)


if __name__ == '__main__':
    unittest.main()


class FixedRuntimeRules(unittest.TestCase):
    def test_an_incompatible_axis_schema_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'restore the reference set'):
            axis_scores.require_current_schema({'schema': 'agent-compass.five-axis-scores/5'})
        axis_scores.require_current_schema(axis_scores.load_five_axis())

    def test_level_three_is_the_panel_maximum_not_the_anchor(self):
        import user_scores
        panel = [-2.0, -0.5, 2.0]
        self.assertEqual(user_scores.z_to_level(max(panel), *panel), 3)
        self.assertLess(user_scores.z_to_level(0.0, *panel), 3)
        self.assertGreater(user_scores.z_to_level(3.0, *panel), 3)

    def test_shipped_duration_efforts_carry_same_effort_basis_or_explicit_gap(self):
        import user_scores
        for model, row in axis_scores.load_five_axis()['models'].items():
            duration = row['duration_multiplier']
            available = set(duration['by_effort'])
            self.assertEqual(available, set(duration['basis_by_effort']), model)
            self.assertEqual(available | set(duration['efforts_without_time']), set(user_scores.EFFORTS), model)
            self.assertTrue(all(b.get('method') for b in duration['basis_by_effort'].values()), model)

    def test_shipped_declared_response_floors_bound_the_fixed_estimates(self):
        data = axis_scores.load_five_axis()
        scale = data['response_floor_scale']
        for model, entry in account_fleet.fleet_document()['models'].items():
            decl = entry.get('response_time_source')
            if not decl:
                continue
            row = data['models'][model]
            duration = row['duration_multiplier']
            floor = round(decl['min_seconds'] / 60, 3)
            for effort, basis in duration['basis_by_effort'].items():
                if basis['method'] == 'declared_response_floor' and 'bounded_by' not in basis:
                    self.assertGreaterEqual(duration['minutes_by_effort'][effort], floor, model)
            resp = row['axes']['tool_operation']['facets']['responsiveness']
            if resp.get('estimate', {}).get('method') == 'declared_response_floor':
                z_floor = (-math.log(decl['min_seconds']) - scale['anchor_raw']) / scale['sd_panel']
                self.assertTrue(all(v <= z_floor + 2e-4 for v in resp['by_effort'].values()), model)
