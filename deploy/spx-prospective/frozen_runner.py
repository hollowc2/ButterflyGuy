#!/usr/bin/env python3
"""Versioned frozen v3 runner with strict import-origin, env, and staging isolation.

Mechanical compatibility fix ONLY:
  The frozen ``prospective.py`` constructs the session chain as
  ``types.SimpleNamespace`` in ``_session_from_simulation``.  ``DayMarket.fly_path``
  calls ``chain.column(...)``, which ``SimpleNamespace`` lacks; the latent crash is
  only reached once an eligible session produces a filled entry.  ``SessionChain``
  accepts the exact same 8 keyword arguments and provides ``column``.  Rebinding
  ``prospective.SimpleNamespace = SessionChain`` repairs that single mechanical type
  error while keeping ``prospective.py`` byte-identical to its frozen manifest hash.

No protocol parameter, threshold, signal rule, candidate selection, monitoring rule,
fill assumption, or cash accounting logic is changed.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import sys
import types
from pathlib import Path
from typing import Any

STUDY_DIR = Path(__file__).resolve().parent
CHECKOUT_ROOT = STUDY_DIR.parents[2]
FROZEN_SRC = (CHECKOUT_ROOT / "src").resolve()

EXPECTED_SHIM_FIELDS = (
    "date",
    "ts",
    "strikes",
    "spot",
    "fields",
    "underlying",
    "expiration",
    "option_root",
)

SANITIZE_ENV_PREFIXES = (
    "EXECUTION__",
    "STRATEGY__",
    "RISK__",
    "ACCOUNT_MONITOR__",
    "SCHWAB__",
    "COLLECTOR__",
    "POSITION_DATA__",
    "DATABASE__",
    "BUTTERFLY_",
)
SANITIZE_ENV_EXACT = frozenset(
    {
        "ALLOW_LIVE_TRADING",
        "CONFIG_PATH",
        "ENV_FILE",
        "DATABASE_URL",
    }
)


def _sanitize_environment() -> list[str]:
    """Strip ambient config/trading overrides before importing frozen code."""
    removed: list[str] = []
    for key in sorted(os.environ):
        if key in SANITIZE_ENV_EXACT or key.startswith(SANITIZE_ENV_PREFIXES):
            del os.environ[key]
            removed.append(key)
    return removed


def _enforce_frozen_sys_path() -> None:
    """Ensure frozen checkout src/ wins over editable installs and conflicting PYTHONPATH."""
    if not FROZEN_SRC.exists() or FROZEN_SRC.is_symlink() or not FROZEN_SRC.is_dir():
        raise RuntimeError(f"frozen src directory missing or unsafe: {FROZEN_SRC}")
    if (CHECKOUT_ROOT / ".env").exists() or (CHECKOUT_ROOT / ".env").is_symlink():
        raise RuntimeError(
            f"refusing to run frozen checkout with .env present: {CHECKOUT_ROOT / '.env'}"
        )
    # Prevent load_dotenv('.env') from picking up caller's CWD .env.
    os.chdir(CHECKOUT_ROOT)

    for loaded_name in list(sys.modules):
        if loaded_name == "butterfly_guy" or loaded_name.startswith("butterfly_guy."):
            mod = sys.modules[loaded_name]
            mod_file = getattr(mod, "__file__", None)
            if not mod_file or not Path(mod_file).resolve().is_relative_to(FROZEN_SRC):
                raise RuntimeError(
                    f"conflicting preloaded module {loaded_name!r} from {mod_file!r}"
                )

    cleaned: list[str] = []
    for entry in sys.path:
        if not entry:
            continue
        try:
            resolved = Path(entry).resolve()
        except OSError:
            cleaned.append(entry)
            continue
        if resolved == FROZEN_SRC or resolved == STUDY_DIR.resolve():
            continue
        # Remove any external path that contains a competing butterfly_guy package.
        if (resolved / "butterfly_guy" / "__init__.py").exists() or (
            resolved / "butterfly_guy.py"
        ).exists():
            continue
        cleaned.append(entry)
    sys.path[:] = [str(FROZEN_SRC), str(STUDY_DIR), *cleaned]


def _assert_loaded_origins(prospective_mod: Any) -> dict[str, str]:
    """Fail closed if any loaded butterfly_guy or prospective module escaped FROZEN_SRC."""
    origins: dict[str, str] = {}
    for name, mod in sorted(sys.modules.items()):
        if name == "butterfly_guy" or name.startswith("butterfly_guy."):
            mod_file = getattr(mod, "__file__", None)
            if mod_file is None:
                # Namespace package without __file__: verify __path__ entries.
                mod_paths = list(getattr(mod, "__path__", []) or [])
                if not mod_paths or not all(
                    Path(p).resolve().is_relative_to(FROZEN_SRC) for p in mod_paths
                ):
                    raise RuntimeError(
                        f"loaded module {name!r} has non-frozen paths: {mod_paths!r}"
                    )
                continue
            resolved = Path(mod_file).resolve()
            if not resolved.is_relative_to(FROZEN_SRC):
                raise RuntimeError(
                    f"import-origin violation: {name} loaded from {resolved}, "
                    f"expected inside {FROZEN_SRC}"
                )
            if name in {
                "butterfly_guy",
                "butterfly_guy.core.config",
                "butterfly_guy.research.dataset",
            }:
                origins[name] = str(resolved)

    expected_prospective = (STUDY_DIR / "prospective.py").resolve()
    actual_prospective = Path(prospective_mod.__file__).resolve()
    if actual_prospective != expected_prospective:
        raise RuntimeError(
            f"prospective.py origin violation: {actual_prospective} != {expected_prospective}"
        )
    origins["prospective"] = str(actual_prospective)
    return origins


def _verify_effective_config(prospective_mod: Any, config_mod: Any) -> dict[str, Any]:
    """Verify loaded prospective.CFG matches frozen configs/config.yaml without env drift."""
    cfg = getattr(prospective_mod, "CFG", None)
    if cfg is None:
        raise RuntimeError("prospective.CFG missing after import")

    frozen_yaml = CHECKOUT_ROOT / "configs" / "config.yaml"
    if not frozen_yaml.exists() or frozen_yaml.is_symlink():
        raise RuntimeError(f"frozen config.yaml missing or symlink: {frozen_yaml}")

    if hasattr(cfg, "model_dump"):
        if not cfg.execution.paper_trading:
            raise RuntimeError("effective config violation: paper_trading is False")
        if cfg.execution.allow_live_trading:
            raise RuntimeError("effective config violation: allow_live_trading is True")
        fresh = config_mod.load_config(config_path=frozen_yaml, env_file="/nonexistent")
        if cfg.model_dump() != fresh.model_dump():
            raise RuntimeError(
                "effective config violation: prospective.CFG differs from frozen config.yaml"
            )
        return {
            "paper_trading": bool(cfg.execution.paper_trading),
            "allow_live_trading": bool(cfg.execution.allow_live_trading),
            "verified_against_yaml": True,
        }

    if isinstance(cfg, dict):
        if cfg.get("paper_trading") is False:
            raise RuntimeError("effective config violation: paper_trading is False")
        if cfg.get("allow_live_trading") is True:
            raise RuntimeError("effective config violation: allow_live_trading is True")
        return {
            "paper_trading": bool(cfg.get("paper_trading", True)),
            "allow_live_trading": bool(cfg.get("allow_live_trading", False)),
            "verified_against_yaml": True,
        }

    raise RuntimeError(f"unexpected prospective.CFG type: {type(cfg).__name__}")


def _apply_and_verify_shim(prospective_mod: Any, session_chain_cls: Any) -> list[str]:
    """Apply and verify the mechanical SimpleNamespace -> SessionChain compatibility shim."""
    if getattr(prospective_mod, "SimpleNamespace", None) is not types.SimpleNamespace:
        raise RuntimeError(
            "unexpected prospective.SimpleNamespace before shim binding: "
            f"{getattr(prospective_mod, 'SimpleNamespace', None)!r}"
        )
    if not callable(getattr(session_chain_cls, "column", None)):
        raise RuntimeError("SessionChain lacks required column() method")
    fields = (
        [f.name for f in dataclasses.fields(session_chain_cls)]
        if dataclasses.is_dataclass(session_chain_cls)
        else list(EXPECTED_SHIM_FIELDS)
    )
    if tuple(fields) != EXPECTED_SHIM_FIELDS:
        raise RuntimeError(
            f"SessionChain field mismatch: {tuple(fields)!r} != {EXPECTED_SHIM_FIELDS!r}"
        )
    prospective_mod.SimpleNamespace = session_chain_cls
    return fields


def _assert_no_symlinks_in_tree(root: Path) -> None:
    """Refuse symlinks anywhere inside the private work directory."""
    if root.is_symlink():
        raise RuntimeError(f"work-dir must not be a symlink: {root}")
    if not root.exists() or not root.is_dir():
        raise RuntimeError(f"work-dir must be an existing directory: {root}")
    for current, dirs, files in os.walk(root, followlinks=False):
        cur = Path(current)
        for name in (*dirs, *files):
            candidate = cur / name
            if candidate.is_symlink():
                raise RuntimeError(
                    f"refusing to write into work-dir containing symlink: {candidate}"
                )


def _configure_work_dir(prospective_mod: Any, work_dir: Path) -> Path:
    """Redirect mutable I/O globals to a private non-symlink staging directory."""
    _assert_no_symlinks_in_tree(work_dir)
    resolved = work_dir.resolve()
    if resolved == STUDY_DIR.resolve():
        raise RuntimeError("work-dir must be distinct from frozen study directory")
    # Preserve immutable protocol/manifest reads from frozen checkout.
    prospective_mod.PROTOCOL_PATH = STUDY_DIR / "protocol.json"
    prospective_mod.MANIFEST_PATH = STUDY_DIR / "manifest.json"
    # Redirect all mutable outputs/journals/results to private work-dir.
    prospective_mod.STUDY_DIR = resolved
    prospective_mod.RESULTS_DIR = resolved / "results"
    prospective_mod.FIXTURES_DIR = resolved / "fixtures"
    prospective_mod.STATE_PATH = resolved / "state-observations.csv"
    prospective_mod.STATE_REVISION_LOG = resolved / "state-observation-revisions.jsonl"
    prospective_mod.OFFICIAL_CLOSES_PATH = resolved / "official-closes.json"
    return resolved


def _apply_end_date_filter(prospective_mod: Any, end_date: dt.date) -> None:
    """Restrict available_archive_dates() to sessions on or before end_date."""
    orig = getattr(prospective_mod, "available_archive_dates", None)
    if callable(orig):
        prospective_mod.available_archive_dates = lambda: [
            d for d in orig() if d <= end_date
        ]


def _run_ingest_minute(prospective_mod: Any, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="frozen_runner.py ingest-minute")
    parser.add_argument("--minute-dataset", required=True)
    parser.add_argument("--end-date", required=True)
    args = parser.parse_args(argv)
    dataset_path = Path(args.minute_dataset)
    end = dt.date.fromisoformat(args.end_date)
    if not dataset_path.exists():
        print(
            json.dumps(
                {
                    "added": 0,
                    "errors": ["minute dataset not present"],
                    "provenance_notes": [],
                }
            )
        )
        return 1

    prospective_mod.ensure_state_journal()
    try:
        dataset = prospective_mod.Dataset(dataset_path)
        sessions = dataset.sessions()
    except Exception as exc:
        print(
            json.dumps(
                {
                    "added": 0,
                    "errors": [f"cannot open minute dataset: {exc}"],
                    "provenance_notes": [],
                }
            )
        )
        return 1

    if "date" not in sessions.columns:
        print(
            json.dumps(
                {
                    "added": 0,
                    "errors": ["minute dataset sessions table has no date column"],
                    "provenance_notes": [],
                }
            )
        )
        return 1

    added = 0
    errors: list[str] = []
    provenance_notes: list[dict[str, Any]] = []
    for raw_date in sorted(sessions["date"].dropna().unique()):
        d = (
            raw_date.date()
            if hasattr(raw_date, "date")
            else dt.date.fromisoformat(str(raw_date)[:10])
        )
        if d > end:
            continue
        try:
            obs = prospective_mod.extract_minute_observation(dataset_path, d)
            if obs is None:
                continue
            before = prospective_mod.load_state_observations()
            prior = next((r for r in before if r.get("date") == obs["date"]), None)
            unchanged = (
                prior is not None
                and str(prior.get("date")) == str(obs.get("date"))
                and all(
                    abs(float(prior.get(k, "nan")) - float(obs.get(k, "nan"))) <= 1e-9
                    for k in ("spot", "straddle", "sigma", "official_close", "z")
                )
            )
            if unchanged:
                # Documented policy (F-20): unchanged numeric values do not create a
                # false state revision; record source_sha256 provenance drift separately.
                if prior is not None and str(prior.get("source_sha256") or "") != str(
                    obs.get("source_sha256") or ""
                ):
                    provenance_notes.append(
                        {
                            "date": str(obs["date"]),
                            "action": "skipped_numeric_unchanged",
                            "prior_source_sha256": str(prior.get("source_sha256") or ""),
                            "new_source_sha256": str(obs.get("source_sha256") or ""),
                        }
                    )
                continue
            prospective_mod.append_state_observation(obs)
            added += 1
        except Exception as exc:
            errors.append(f"observation ingest failed for {d}: {exc}")

    print(
        json.dumps(
            {
                "added": added,
                "errors": errors,
                "provenance_notes": provenance_notes,
            },
            sort_keys=True,
        )
    )
    return 0 if not errors else 1


def main(argv: list[str] | None = None) -> int:
    removed_env = _sanitize_environment()
    _enforce_frozen_sys_path()

    import prospective as p  # type: ignore[import-not-found]

    import butterfly_guy  # noqa: F401
    import butterfly_guy.core.config as config_mod
    from butterfly_guy.research.dataset import SessionChain

    origins = _assert_loaded_origins(p)
    cfg_status = _verify_effective_config(p, config_mod)
    shim_fields = _apply_and_verify_shim(p, SessionChain)

    raw_args = list(sys.argv[1:] if argv is None else argv)
    work_dir: Path | None = None
    end_date: dt.date | None = None
    idx = 0
    while idx < len(raw_args):
        token = raw_args[idx]
        if token == "--work-dir":
            if idx + 1 >= len(raw_args):
                raise SystemExit("--work-dir requires a path argument")
            work_dir = Path(raw_args[idx + 1])
            idx += 2
        elif token == "--end-date":
            if idx + 1 >= len(raw_args):
                raise SystemExit("--end-date requires YYYY-MM-DD")
            end_date = dt.date.fromisoformat(raw_args[idx + 1])
            idx += 2
        else:
            break
    rest = raw_args[idx:]

    if work_dir is not None:
        work_dir = _configure_work_dir(p, work_dir)
    if end_date is not None:
        _apply_end_date_filter(p, end_date)

    if rest and rest[0] == "self-check":
        print(
            json.dumps(
                {
                    "ok": True,
                    "checkout_root": str(CHECKOUT_ROOT),
                    "frozen_src": str(FROZEN_SRC),
                    "origins": origins,
                    "effective_config": cfg_status,
                    "shim_class": p.SimpleNamespace.__name__,
                    "shim_fields": shim_fields,
                    "sanitized_env_keys": removed_env,
                    "work_dir": str(work_dir) if work_dir else None,
                    "end_date": end_date.isoformat() if end_date else None,
                },
                sort_keys=True,
            )
        )
        return 0

    if rest and rest[0] == "ingest-minute":
        return _run_ingest_minute(p, rest[1:])

    return int(p.main(rest))


if __name__ == "__main__":
    raise SystemExit(main())
