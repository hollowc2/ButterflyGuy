"""Retrospective VIX versus price-placement study using the canonical research core.

Run from the repository root; see --help. This tool never connects to a broker or DB.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from butterfly_guy.research.accounting import MODELS, Costs
from butterfly_guy.research.dataset import Dataset
from butterfly_guy.research.entry import (
    PROFILES,
    BaselineEntry,
    Entry,
    RunContext,
    SessionLoader,
    load_spx_config,
    selection_span,
)
from butterfly_guy.research.evaluate import EvalParams, common_dates, evaluate, trade_metrics
from butterfly_guy.research.market import Fly
from butterfly_guy.research.registry import Registry
from butterfly_guy.research.report import dump_canonical, trade_record
from butterfly_guy.research.simulate import Variant, run_variants
from butterfly_guy.strategy.butterfly_builder import ButterflyBuilder, resolve_wing_widths_for_vix
from butterfly_guy.strategy.entry_selection import select_entry_candidate

DATASETS = (
    'spx_0dte_local_durable_development_20261001',
    'spx_0dte_local_durable_validation_20261001',
)


def price_candidate(quotes, spot, direction, vix, config, mode):
    """Retain VIX width buckets while removing only the VIX center anchor."""
    widths, _ = resolve_wing_widths_for_vix(vix, config.strategy.vix_width_buckets)
    strategy = config.strategy.model_copy(update={'wing_widths': list(widths)})
    if mode == 'TARGET_COST':
        cfg = config.model_copy(update={
            'strategy': strategy,
            'entry': config.entry.model_copy(update={'strike_selection_method': 'TARGET_COST'}),
        })
        return select_entry_candidate(
            quotes=quotes, spot=spot, direction=direction, vix=vix, config=cfg,
            asset='SPX',
        ).candidate
    if mode != 'PRICE_RR_7_12':
        raise ValueError(mode)
    # R/R=(width-debit)/debit: 7R permits debit <= width/8. No runtime config changes.
    strategy = strategy.model_copy(update={
        'rr_min': 7.0,
        'max_cost_per_width': {w: w / 8 for w in widths},
    })
    candidates = ButterflyBuilder(strategy).build_candidates(quotes, spot, direction)
    candidates = [c for c in candidates if 7.0 <= c.reward_risk <= 12.0]
    return min(candidates, key=lambda c: (abs(c.reward_risk - 10), -c.wing_width,
                                         c.distance_from_spot), default=None)


@dataclass(frozen=True)
class PriceEntry:
    mode: str

    def entries(self, s, ctx):
        lo, hi = ctx.window(s.date)
        direction = BaselineEntry()._direction(s, lo)
        for ts in s.clock_ts[(s.clock_ts >= lo) & (s.clock_ts <= hi)]:
            ts = int(ts)
            vix = s.vix.at_or_before(ts, max_age_s=ctx.max_vix_age_s)
            if vix is None:
                continue
            i = s.market.at_or_before(ts)
            if i < 0:
                continue
            spot = float(s.clock_spot[s.clock_index(ts)])
            quotes = s.market.quotes_at(i, direction, near=spot, span=selection_span(ctx.config))
            candidate = price_candidate(quotes, spot, direction, vix[0], ctx.config, self.mode)
            if candidate is not None:
                return [Entry(Fly.from_candidate(candidate), ts, i, candidate.cost, direction,
                              vix=vix[0], spot=spot, candidate=candidate)]
        return []


class ProgressLoader(SessionLoader):
    def load(self, day):
        self.loaded = getattr(self, 'loaded', 0) + 1
        if self.loaded % 25 == 1:
            print(f'{self.dataset.name}: session {self.loaded}, {day}', flush=True)
        return super().load(day)


def subset_metrics(trades):
    return {model: trade_metrics(np.array([t.pnl(model) for t in trades
                                           if t.pnl(model) is not None])) for model in MODELS}


def supplemental(result, dates):
    valid = set(dates)
    base = {t.date: t for t in result.runs['VIX'].trades if t.date in valid}
    out = {}
    for name, arm in result.runs.items():
        trades = [t for t in arm.trades if t.date in valid]
        own = {t.date: t for t in trades}
        extra = [t for t in trades if t.date not in base]
        shared = [t for t in trades if t.date in base]
        missed = [t for d, t in base.items() if d not in own]
        both_base = [base[t.date] for t in shared]
        buckets = {}
        for label, low, high in [('VIX<17', 0, 17), ('17<=VIX<24.5', 17, 24.5),
                                 ('24.5<=VIX<32', 24.5, 32), ('VIX>=32', 32, float('inf'))]:
            ts = [t for t in trades if t.vix is not None and low <= t.vix < high]
            if ts:
                buckets[label] = subset_metrics(ts)
        months = {}
        for month in sorted({t.date.isoformat()[:7] for t in trades}):
            months[month] = subset_metrics([t for t in trades if t.date.isoformat().startswith(month)])
        rr = [(t.fly.width - t.entry_cost) / t.entry_cost for t in trades]
        out[name] = {
            'no_trade_sessions': len(dates) - len(trades),
            'additional_dates': [str(t.date) for t in extra], 'additional': subset_metrics(extra),
            'shared': subset_metrics(shared), 'shared_baseline': subset_metrics(both_base),
            'missed_baseline_dates': [str(t.date) for t in missed],
            'missed_baseline': subset_metrics(missed), 'by_vix': buckets, 'by_month': months,
            'average_mark_reward_risk': float(np.mean(rr)) if rr else None,
            'mean_center_distance': float(np.mean([abs(t.fly.center-t.spot) for t in trades]))
                if trades else None,
            'stressed_entry_cap_exceedances': sum(
                t.fills.fills['stressed'].entry is not None and
                t.fills.fills['stressed'].entry > t.fly.width / (8 if name == 'PRICE_RR_7_12' else 10)
                for t in trades),
        }
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--cache', type=Path, default=Path('data/research_cache'))
    parser.add_argument('--datasets', nargs='+', default=list(DATASETS))
    parser.add_argument('--profile', choices=sorted(PROFILES), default='vendor_1m')
    parser.add_argument('--start', type=dt.date.fromisoformat)
    parser.add_argument('--end', type=dt.date.fromisoformat)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    config = load_spx_config()
    variants = [Variant('VIX', BaselineEntry()),
                Variant('TARGET_COST', PriceEntry('TARGET_COST')),
                Variant('PRICE_RR_7_12', PriceEntry('PRICE_RR_7_12'))]
    sources = sorted(Path('src/butterfly_guy').rglob('*.py')) + [Path(__file__)]
    source_hashes = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}
    plan = {
        'created_utc': dt.datetime.now(dt.timezone.utc).isoformat(),
        'command': sys.argv, 'git_sha': subprocess.check_output(['git','rev-parse','HEAD'], text=True).strip(),
        'git_status': subprocess.check_output(['git','status','--short'], text=True),
        'config': config.model_dump(mode='json', exclude={'schwab', 'database', 'notifications'}),
        'config_sha256': hashlib.sha256(Path('configs/config.yaml').read_bytes()).hexdigest(),
        'source_hashes': source_hashes,
        'variants': {v.name: v.definition() for v in variants},
        'design': 'Retrospective, previously inspected history; no fresh holdout. No tuning.',
        'bounds': {'start': args.start, 'end': args.end}, 'profile': args.profile,
        'shared': 'Gap direction; VIX-dependent widths; 07:00-07:45 America/Los_Angeles; '
                  'first qualifying snapshot; one butterfly/session; center OTM within 100 points; '
                  'current configured exits; official cash settlement; no cross-day risk-state simulation.',
        'arms': {
            'VIX': 'Current config exactly, including VIX targets +/-15, RR>=8 and debit<=10% width.',
            'TARGET_COST': 'Same widths/caps/RR minimum; remove center anchor; existing target-cost '
                           'selector: nearest cap per width, then highest RR across width finalists.',
            'PRICE_RR_7_12': 'Same widths; no center anchor; strict mark RR 7..12 inclusive; '
                             'closest to 10, wider width on tie; max mark debit width/8.',
        },
        'accounting': 'Current $1.15/contract fee, four contracts/side. Midpoint, executable '
                      'ask/bid, stressed ask/bid plus $0.05/contract/side, and one-snapshot exit delay. '
                      'Stressed exit proceeds floor $0. Selection at marks does not guarantee a '
                      'fillable limit within the debit cap. Snapshot replay; no order fill probability.',
        'criterion': 'Candidate evidence requires positive stressed delta in both chronological '
                     'development halves and validation, positive additional-trade net in validation, '
                     'positive delta after removing top 3 positive paired session deltas and delayed '
                     'exit stress, and paired 90% day-block bootstrap lower bound >0. Otherwise '
                     'reject or insufficient evidence; never automatic deployment.',
        'capital': 'Fixed one-lot; no starting capital specified, dollar PnL only; no annualized return.',
        'prior_inspection': 'March-September 2026 placement study inspected in this conversation; '
                            'canonical development/validation previously used by other studies.',
    }
    (args.out/'plan.json').write_text(dump_canonical(plan))
    import structlog
    structlog.configure(processors=[structlog.processors.JSONRenderer()],
                        wrapper_class=structlog.make_filtering_bound_logger(40))
    for name in args.datasets:
        ds = Dataset.open(name, cache_root=args.cache)
        problems = ds.verify()
        if problems:
            raise RuntimeError(f'Dataset verification failed: {problems}')
        sessions = sorted(ds.sessions()['date'])
        split = sessions[(len(sessions)-1)//2]
        params = EvalParams(split=split)
        registry = Registry.for_dataset(Path('reports/research/registry'), name)
        for v in variants:
            registry.append('evaluate', variant=v.name, definition=v.definition(),
                            definition_hash=v.definition_hash(), dataset_hash=ds.hash,
                            note=f'Retrospective placement study; prewritten plan {args.out}/plan.json')
        print(f'START {name}: {len(sessions)} sessions; verified {ds.hash}', flush=True)
        result = run_variants(ProgressLoader(ds, PROFILES[args.profile]), variants,
                              RunContext(config), start=args.start, end=args.end,
                              costs=Costs(config.execution.paper_commission_per_contract,
                                          stressed_exit_floor=0.0))
        dates, _ = common_dates(result, list(result.runs))
        evaluation = evaluate(result, 'VIX', params)
        extra = supplemental(result, dates)
        out = args.out/name
        out.mkdir()
        payload = {'dataset': name, 'dataset_hash': ds.hash, 'split': str(split),
                   'profile': args.profile,
                   'evaluation': evaluation, 'supplemental': extra, 'eval_params': params.as_dict()}
        (out/'results.json').write_text(dump_canonical(payload))
        with (out/'trades.jsonl').open('w') as f:
            for run in result.runs.values():
                for t in run.trades:
                    record = trade_record(t)
                    record['included'] = t.date in set(dates)
                    f.write(json.dumps(record, default=str)+'\n')
        print('COMPLETE', name, json.dumps({n: a['stressed'] for n,a in evaluation['arms'].items()}), flush=True)
    outputs = {str(p.relative_to(args.out)): hashlib.sha256(p.read_bytes()).hexdigest()
               for p in args.out.rglob('*') if p.is_file()}
    (args.out/'hashes.json').write_text(dump_canonical(outputs))


if __name__ == '__main__':
    main()
