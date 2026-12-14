"""Run the alerts once by hand.

docker compose exec api python -m headless_et.alerts --dry-run   # only show them
docker compose exec api python -m headless_et.alerts             # send the new ones
"""

from __future__ import annotations

import argparse
import asyncio

from headless_et.alerts.wiring import alert_engine
from headless_et.config import get_settings


async def main(dry_run: bool) -> None:
    async with alert_engine(get_settings()) as (engine, _redis):
        report = await engine.run_once(dry_run=dry_run)
    print(f"{len(report.collected)} avisos, {len(report.pending)} sin enviar todavía.")
    for alert in report.pending:
        print(f"\n[{alert.key}]\n{alert.text}")
    if report.sent:
        print(f"\nEnviados: {len(report.sent)}")
    if report.skipped:
        print(f"\nNo envié nada: {report.skipped}")
    for error in report.errors:
        print(f"Error: {error}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="muestra sin enviar ni marcar")
    asyncio.run(main(parser.parse_args().dry_run))
