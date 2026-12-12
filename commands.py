"""One-shot executable entry points, matching PVR's repeatable source flag."""
import argparse
import sys
import deck
import pipeline
import health


def main(command, argv=None):
    parser = argparse.ArgumentParser(description=f"Deck {command}: index and/or download articles")
    parser.add_argument("sources", nargs="*", choices=None)
    parser.add_argument("--source", action="append", default=[])
    parser.add_argument("--dry-run", action="store_true", help="Never mutate Atlas")
    if command != "index":
        parser.add_argument("--limit", type=int, default=100, help="Maximum download attempts per source (default: 100)")
        parser.add_argument("--site-config")
    args = parser.parse_args(argv)
    selected = list(dict.fromkeys(args.sources + args.source))
    if command != "index" and args.limit < 1:
        parser.error("--limit must be positive")
    try:
        policy = pipeline.SitePolicy(args.site_config) if command != "index" else None
        db = deck.get_database()
        if db is not None:
            db.command("ping")
        configured = deck.configured_sources(db)
        if set(selected) - {source.name for source in configured}:
            parser.error("Unknown source")
        failed = False
        if command in ("index", "run"):
            for source in configured:
                if selected and source.name not in selected:
                    continue
                try:
                    health.index_source(source, db, dry_run=args.dry_run)
                except Exception as exc:
                    print(f"INDEX FAILED {source.name}: {type(exc).__name__}: {exc}" if isinstance(exc, RuntimeError) else f"INDEX FAILED {source.name}: {type(exc).__name__}", file=sys.stderr)
                    failed = True
        if command in ("download", "run"):
            active = [source.id for source in configured if not selected or source.name in selected]
            count = pipeline.download(db, active, dry_run=args.dry_run, limit=args.limit, policy=policy) if active else 0
            print(f"Download attempts: {count}")
        return int(failed)
    except Exception as exc:
        print(f"Deck {command} failed: {type(exc).__name__}: {exc}" if isinstance(exc, RuntimeError) else f"Deck {command} failed: {type(exc).__name__}", file=sys.stderr)
        return 1

