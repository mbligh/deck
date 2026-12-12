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
        parser.add_argument("--limit", type=int, help="Maximum download attempts per source (default: 100; unlimited with --redownload)")
        parser.add_argument("--site-config")
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--retry-failed", action="store_true", help="Requeue selected browser-enabled or LWN HTTP 403 failures")
        mode.add_argument("--redownload", action="store_true", help="Queue all stored articles from selected sources for a fresh download; preserve old content on failure")
    args = parser.parse_args(argv)
    selected = list(dict.fromkeys(args.sources + args.source))
    if command != "index" and args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if command != "index" and (args.retry_failed or args.redownload) and not selected:
        parser.error(("--redownload" if args.redownload else "--retry-failed") + " requires an explicit source")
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
            if args.retry_failed:
                reset = pipeline.retry_failed(db, active, dry_run=args.dry_run)
                print(f"{'Would requeue' if args.dry_run else 'Requeued'} browser-enabled or LWN HTTP 403 failures: {reset}")
            if args.redownload:
                queued = pipeline.queue_redownload(db, active, dry_run=args.dry_run)
                print(f"{'Would queue' if args.dry_run else 'Queued'} articles for redownload: {queued}")
                if args.dry_run:
                    return int(failed)
            limit = args.limit if args.redownload or args.limit is not None else 100
            count = pipeline.download(db, active, dry_run=args.dry_run, limit=limit, policy=policy) if active else 0
            print(f"Download attempts: {count}")
        return int(failed)
    except Exception as exc:
        print(f"Deck {command} failed: {type(exc).__name__}: {exc}" if isinstance(exc, RuntimeError) else f"Deck {command} failed: {type(exc).__name__}", file=sys.stderr)
        return 1

