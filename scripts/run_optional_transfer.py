"""Prepare or run the three registered optional lookup conditions on archived openings."""
import argparse
from pathlib import Path

from agent_memory_eval.contracts.validation import ROOT
from agent_memory_eval.study.lookup_execution import execute

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['preflight', 'smoke', 'run'])
    parser.add_argument('benchmark', choices=['bank', 'airline'])
    parser.add_argument('--workspace', type=Path, default=ROOT)
    args = parser.parse_args()
    execute(args.workspace.resolve(), ROOT, args.benchmark, args.phase)
