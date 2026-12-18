"""Run one experiment or pilot in the bounded Compose runner."""
import argparse

from .common import Run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--series", choices=("pilot", "measurement"), default="pilot")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--seed", type=int, default=42)
    commands = parser.add_subparsers(dest="command", required=True)
    flow = commands.add_parser("flow")
    flow.add_argument("--flow-profile", choices=("cold", "hot", "shared"), default="cold")
    for name in ("latency", "gas", "centralized", "integrity", "safety", "capacity",
                 "ml-paired", "ml-robustness", "ml-learning", "cache-replay", "cache-seasonal", "storage-paths", "cache-live"):
        commands.add_parser(name)
    fault = commands.add_parser("fault-probe")
    fault.add_argument("--fault", choices=("postgres", "ipfs", "oracle"), required=True)
    fault.add_argument("--phase", choices=("before", "during", "after", "pause", "resume"), required=True)
    load = commands.add_parser("load")
    load.add_argument("--architecture", choices=("evm", "centralized"), default="evm")
    load.add_argument("--clients", type=int, choices=(2, 10, 20, 50, 100, 150), default=2)
    load.add_argument("--mode", choices=("ram", "mixed"), default="ram")
    load.add_argument("--oracle-fixtures", type=int, default=2)
    load.add_argument("--warmup", type=int, default=1)
    load.add_argument("--seconds", type=int, default=2)
    load.add_argument("--minimum", type=int, default=10)
    args = parser.parse_args()
    if args.command == "load" and (args.seconds < 1 or args.minimum < 0 or args.warmup < 0
                                   or not 1 <= args.oracle_fixtures <= (2 if args.series == "pilot" else 100)):
        parser.error("Choose valid measurement and warmup sizes")

    if args.command in {"latency", "gas"}:
        from . import chain
        action = {"latency": chain.latency, "gas": chain.gas}[args.command]
    elif args.command == "load" and args.architecture == "centralized":
        from .centralized.pilot import load as action
    elif args.command in {"flow", "load", "integrity", "storage-paths", "cache-live"}:
        from . import workload
        action = {"flow": workload.flow, "load": workload.load, "integrity": workload.integrity, "storage-paths": workload.storage_paths, "cache-live": workload.live_cache}[args.command]
    elif args.command == "centralized":
        from .centralized.pilot import run_flow as action
    elif args.command in {"safety", "capacity", "fault-probe"}:
        from . import checks
        action = {"safety": checks.safety, "capacity": checks.capacity, "fault-probe": checks.fault_probe}[args.command]
    else:
        from . import ml_cache
        action = {"ml-paired": ml_cache.paired, "ml-robustness": ml_cache.robustness,
                  "ml-learning": ml_cache.learning, "cache-replay": ml_cache.replay,
                  "cache-seasonal": ml_cache.seasonal}[args.command]
    Run(args).execute(action)


if __name__ == "__main__":
    main()
