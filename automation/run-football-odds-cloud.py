from __future__ import annotations

import argparse
import base64
import json
import os
import getpass
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from football_odds_reporting import classify_result, new_direct, add_outcome, write_report, coverage_status

WORKER_DEFAULT = "https://football-analyzer.2w77ywngkv.workers.dev"
MAX_WORKERS_DEFAULT = 2
D1_OVERLOAD_RETRY_DELAYS = (12, 24, 36)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def auth_header(password: str) -> str:
    token = base64.b64encode(f"admin:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


class WorkerHttpError(RuntimeError):
    def __init__(self, status, detail):
        self.status = status
        super().__init__(f"Worker HTTP {status}: {detail}")


def request_json(
    base: str,
    password: str,
    path: str,
    *,
    method: str = "GET",
    payload=None,
    timeout: int = 240,
):
    headers = {
        "Authorization": auth_header(password),
        "Accept": "application/json",
        "User-Agent": "Football-Analyzer-Cloud-Odds-Sync/1.0",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(
        f"{base.rstrip('/')}{path}",
        data=data,
        headers=headers,
        method=method,
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            body = json.loads(raw) if raw else {}
            if not isinstance(body, dict):
                raise RuntimeError(f"Nieoczekiwana odpowiedź Worker: {type(body).__name__}")
            if body.get("ok") is not True:
                raise RuntimeError("Worker did not acknowledge operation")
            return body
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw else {}
        except Exception:
            body = {"error": raw or str(exc)}
        detail = body.get("error") if isinstance(body, dict) else body
        raise WorkerHttpError(exc.code, detail or body) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Worker: błąd połączenia: {exc}") from exc


def mapped_targets(base: str, password: str, run_id: str):
    body = request_json(
        base,
        password,
        f"/admin/sync/targets?run_id={run_id}",
        timeout=120,
    )
    return body, list(body.get("fixtures") or [])


def is_d1_overloaded(error: Exception) -> bool:
    text = str(error).lower()
    return (
        "d1 db is overloaded" in text
        or "too many resources consumed within a 10 second window" in text
    )


def run_one_fixture(base: str, password: str, run_id: str, fixture: dict):
    fixture_id = int(fixture["fixture_id"])
    retries = 0

    for attempt in range(len(D1_OVERLOAD_RETRY_DELAYS) + 1):
        try:
            body = request_json(
                base,
                password,
                "/admin/sync/superbet-model",
                method="POST",
                payload={"run_id": run_id, "fixture_id": fixture_id},
                timeout=180,
            )
            result = body.get("result")
            return fixture, result, retries
        except Exception as exc:
            if not is_d1_overloaded(exc) or attempt >= len(D1_OVERLOAD_RETRY_DELAYS):
                raise

            delay = D1_OVERLOAD_RETRY_DELAYS[attempt]
            retries += 1
            print(
                f"  D1 overload fixture={fixture_id} | "
                f"retry {retries}/{len(D1_OVERLOAD_RETRY_DELAYS)} za {delay}s"
            )
            time.sleep(delay)

    raise RuntimeError(f"Nie udało się przetworzyć fixture_id={fixture_id}.")


def is_expected_superbet_skip(error: Exception) -> bool:
    text = str(error).lower()
    return (
        "brak snapshotu marketów superbet" in text
        or "brak snapshotu marketow superbet" in text
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Cloud orchestration: OddsPAPI tylko discovery/mapping, "
            "Superbet Direct pełne rynki, potem model."
        )
    )
    parser.add_argument("--base", default=WORKER_DEFAULT)
    parser.add_argument("--skip-discovery", action="store_true")
    parser.add_argument("--workers", type=int, default=MAX_WORKERS_DEFAULT)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--report", default="football-odds-sync-report.json")
    args = parser.parse_args()

    password = os.getenv("ADMIN_PASSWORD", "").strip()
    if not password:
        password = getpass.getpass(
            "Hasło admina Football Analyzer: "
        ).strip()
    if not password:
        print("BŁĄD: brak ADMIN_PASSWORD.")
        return 2

    workers = max(1, min(6, int(args.workers or MAX_WORKERS_DEFAULT)))
    started_at = now_iso()

    print("=" * 100)
    print("FOOTBALL ANALYZER — CLOUD ODDS + MODEL")
    print("=" * 100)
    print(f"Start UTC: {started_at}")
    print(f"Worker:    {args.base}")
    print(f"Discovery: {'POMINIĘTE' if args.skip_discovery else 'OddsPAPI -> mapping Superbet'}")
    print(f"Kursy:     Superbet Direct")
    print(f"Wątki:     {workers}")
    print()

    summary = {
        "source": "github-actions-cloud", "mode": "odds" if args.skip_discovery else "discovery",
        "started_at": started_at, "run_id": None, "discovery": None, "targets": {},
        "direct": new_direct(), "skip_samples": [], "error_samples": [],
    }

    def early(outcome, code):
        write_report(args.report, summary, outcome, now_iso(), False)
        print(f"RUN_REPORT | execution={outcome} | coverage=NOT_CONFIRMED")
        return code

    try:
        # Atomic start is authoritative; status read retained for compatibility with old Worker.
        status = request_json(args.base, password, "/admin/sync/status", timeout=60)
        if (status.get("state") or {}).get("status") == "RUNNING":
            print("SKIP: inna sesja odświeżania jest aktywna.")
            return early("LOCK_BUSY", 0)
        try:
            started = request_json(args.base, password, "/admin/sync/start",
                                   method="POST", payload={}, timeout=60)
        except WorkerHttpError as exc:
            if exc.status == 409:
                return early("LOCK_BUSY", 0)
            raise
        run_id = started.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise RuntimeError("Worker nie zwrócił run_id.")
        summary["run_id"] = run_id
    except Exception as exc:
        print(f"BŁĄD rozpoczęcia: {type(exc).__name__}")
        return early("START_ERROR", 1)

    finish_status = "OK"
    finish_error = None

    try:
        if not args.skip_discovery:
            print("[1/2] OddsPAPI autodiscovery...")
            discovery = request_json(
                args.base,
                password,
                "/admin/sync/autodiscover",
                method="POST",
                payload={"run_id": run_id},
                timeout=300,
            ).get("result") or {}
            summary["discovery"] = discovery
            print(
                "  PAPI req={req} | D1 unmapped={unmapped} | candidates={cand} | mapped={mapped}".format(
                    req=discovery.get("api_requests", 0),
                    unmapped=discovery.get("d1_unmapped_before", 0),
                    cand=discovery.get("candidate_matches", 0),
                    mapped=discovery.get("mapped", 0),
                )
            )
        else:
            print("[1/2] OddsPAPI discovery pominięte — używam istniejących mapowań.")

        target_body, fixtures = mapped_targets(args.base, password, run_id)
        if args.limit > 0:
            fixtures = fixtures[: args.limit]

        summary["targets"] = {
            "window_days": target_body.get("window_days"),
            "fixtures_total": target_body.get("fixtures_total"),
            "fixtures_mapped": target_body.get("fixtures_mapped"),
            "fixtures_unmapped": target_body.get("fixtures_unmapped"),
        }
        summary["direct"]["requested"] = len(fixtures)

        print(
            f"[2/2] Superbet Direct + model: {len(fixtures)} zmapowanych meczów "
            f"(okno {target_body.get('window_days', '?')} dni)."
        )

        if fixtures:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {
                    pool.submit(run_one_fixture, args.base, password, run_id, fixture): fixture
                    for fixture in fixtures
                }

                done = 0
                for future in as_completed(future_map):
                    fixture = future_map[future]
                    done += 1
                    label = f"{fixture.get('home', '?')} - {fixture.get('away', '?')}"
                    try:
                        _, result, d1_retries = future.result()
                        outcome = classify_result(result, int(fixture["fixture_id"]))
                        add_outcome(summary["direct"], outcome, d1_retries)
                        print(
                            f"  [{done}/{len(fixtures)}] {outcome['category']} {label} | "
                            f"quotes={outcome['quotes']} | predictions={outcome['predictions']}"
                            + (f" | reason={outcome['reason']}" if outcome["reason"] else "")
                            + (f" | D1 retry={d1_retries}" if d1_retries else "")
                        )
                    except Exception as exc:
                        if is_expected_superbet_skip(exc):
                            add_outcome(summary["direct"], {"category": "skipped", "reason": "NO_MARKET_SNAPSHOT"})
                            if len(summary["skip_samples"]) < 10:
                                summary["skip_samples"].append(
                                    {
                                        "fixture_id": fixture.get("fixture_id"),
                                        "match": label,
                                        "reason": str(exc),
                                    }
                                )
                            print(
                                f"  [{done}/{len(fixtures)}] SKIP {label} | "
                                "Superbet nie udostępnił jeszcze snapshotu marketów."
                            )
                            continue

                        add_outcome(summary["direct"], {"category": "error"})
                        if len(summary["error_samples"]) < 10:
                            summary["error_samples"].append(
                                {
                                    "fixture_id": fixture.get("fixture_id"),
                                    "match": label,
                                    "error": str(exc),
                                }
                            )
                        print(f"  [{done}/{len(fixtures)}] BŁĄD {label} | {exc}")

        if summary["direct"]["errors"] or sum(summary["direct"]["categories"].values()) != summary["direct"]["requested"]:
            finish_status = "ERROR"
            finish_error = f"Superbet/model errors: {summary['direct']['errors']}"

    except Exception as exc:
        finish_status = "ERROR"
        finish_error = str(exc)
        summary["fatal_error"] = str(exc)
        print(f"BŁĄD KRYTYCZNY: {exc}")

    summary["finished_at"] = now_iso()
    summary["coverage"] = coverage_status(summary["direct"])
    finish_acknowledged = False

    try:
        finished = request_json(
            args.base,
            password,
            "/admin/sync/finish",
            method="POST",
            payload={
                "run_id": run_id,
                "status": finish_status,
                "summary": summary,
                "error": finish_error,
            },
            timeout=60,
        )
        if finished.get("status") != finish_status:
            raise RuntimeError("Worker finish status mismatch")
        finish_acknowledged = True
    except Exception as exc:
        print(f"UWAGA: nie udało się zamknąć sesji: {exc}")
        if finish_status == "OK":
            finish_status = "ERROR"

    print()
    print("=" * 100)
    print(
        "KONIEC | status={status} | direct OK={ok} | skip={skipped} | błędy={errors} | quotes={quotes} | prognozy={pred} | D1 retry={d1_retries} | D1 recovered={d1_recovered}".format(
            status=finish_status,
            ok=summary["direct"]["ok"],
            skipped=summary["direct"]["skipped"],
            errors=summary["direct"]["errors"],
            quotes=summary["direct"]["quotes"],
            pred=summary["direct"]["predictions"],
            d1_retries=summary["direct"]["d1_retries"],
            d1_recovered=summary["direct"]["d1_recovered"],
        )
    )
    print("=" * 100)

    report = write_report(args.report, summary, finish_status, now_iso(), finish_acknowledged)
    print(f"RUN_REPORT | execution={report['execution']} | coverage={report['coverage']} | categories={json.dumps(summary['direct']['categories'], sort_keys=True)}")
    return 0 if finish_status == "OK" else 1


if __name__ == "__main__":
    raise SystemExit(main())
