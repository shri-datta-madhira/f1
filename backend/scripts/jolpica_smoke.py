"""Live smoke test for the Jolpica client. Run manually, not in CI.

    cd backend && .venv/bin/python -m scripts.jolpica_smoke

Hits a handful of tiny real endpoints to confirm: connectivity, the
.json/envelope handling, that values arrive as strings (so our casting
layer is justified), and that pagination terminates on ``total``. Uses
at most ~5 requests, well under any rate limit.
"""

from __future__ import annotations

import logging

from app.clients.jolpica import JolpicaClient

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")


def main() -> None:
    with JolpicaClient() as client:
        # 1. Single page: confirm connectivity + envelope unwrap.
        mrdata = client.get("seasons", {"limit": 1})
        first = mrdata["SeasonTable"]["Seasons"][0]
        print(f"connectivity OK — first season on record: {first['season']!r}")
        print(f"  -> note the value is a {type(first['season']).__name__} (casting layer needed)")
        print(f"  total seasons available: {mrdata['total']}")

        # 2. A known string-typed numeric field on a real result.
        page = client.get("2024/1/results", {"limit": 1})
        result = page["RaceTable"]["Races"][0]["Results"][0]
        print(
            f"\n2024 R1 winner points field: {result['points']!r} ({type(result['points']).__name__})"
        )

        # 3. Pagination terminates: count seasons across pages, compare to total.
        total = int(client.get("seasons", {"limit": 1})["total"])
        seen = sum(len(p["SeasonTable"]["Seasons"]) for p in client.paginate("seasons"))
        print(
            f"\npagination check: walked {seen} seasons vs total {total} -> "
            f"{'OK' if seen == total else 'MISMATCH'}"
        )


if __name__ == "__main__":
    main()