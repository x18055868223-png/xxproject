"""Deterministic regression & security matrix for P5 live underwriting revoke gate (v1.0)."""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
TESTS = ROOT / "tests"
DEPLOY = ROOT / "deploy" / "xxproject_server"
for p in (TOOLS, TESTS, DEPLOY):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import astra_exec_contracts_v1 as contracts  # noqa: E402
import astra_exec_policy_v1 as policy  # noqa: E402
import astra_exec_store_v1 as store  # noqa: E402
import astra_execution_coordinator_v1 as coord_mod  # noqa: E402
import astra_player_condition_v1 as condition  # noqa: E402
import astra_player_dossier_v1 as dossier  # noqa: E402
import astra_player_review_v1 as review  # noqa: E402
import astra_player_tracking_v13 as tracking  # noqa: E402
import test_astra_exec_p2_integration as exec_p2  # noqa: E402
import test_player_e2e_robustness_matrix as p5_e2e  # noqa: E402
import test_p5_exec_unified_joint as joint  # noqa: E402

D = contracts.D
ZERO = contracts.ZERO
MINUTE = 60_000
HOUR = 3_600_000


def _dense_index_path(
    *,
    expiry_ms: int,
    start_ms: int,
    end_ms: int,
    base_price: float = 59_400.0,
    overrides: dict[int, float] | None = None,
    missing: set[int] | None = None,
    semantics: str = "unverified_minute_label",
) -> dict[str, Any]:
    ov = overrides or {}
    miss = missing or set()
    pts: list[list[Any]] = []
    t0 = ((start_ms // MINUTE) * MINUTE)
    t1 = ((end_ms // MINUTE) * MINUTE)
    for ts in range(t0, t1 + 1, MINUTE):
        if ts in miss:
            continue
        pts.append([ts, float(ov.get(ts, base_price))])
    return {
        "schema": "index_path@0.1",
        "index_name": "btc_usd",
        "expiry_ms": expiry_ms,
        "timestamp_semantics": semantics,
        "points": pts,
    }


def _make_series_rows(
    *,
    entry_ms: int,
    timestamps: list[int],
    spots: list[float],
    short_strike: float = 60_000.0,
    side: str = "put",
    flow_dir: str = "bearish",
    flow_cvd_4h: float = -45.0,
    flow_cvd_12h: float = -95.0,
    flow_qual_status: str = "OBSERVED_ALIGNED",
    flow_start_offset_ms: int = 4 * HOUR,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for ts, px in zip(timestamps, spots):
        dist = ((px - short_strike) / short_strike * 100.0) if side == "put" else ((short_strike - px) / short_strike * 100.0)
        flow_asof = ts - 30_000
        rows.append({
            "at_ms": ts,
            "asof_ms": ts,
            "metrics": {
                "metrics_version": "v1",
                "at_ms": ts,
                "asof_ms": ts,
                "spot_usd": px,
                "short_distance_pct": round(dist, 4),
                "expected_move_usd": 950.0,
                "flow_ready": True,
                "flow_fast_4h_ready": True,
                "flow_asof_ms": flow_asof,
                "flow_qualification_status": flow_qual_status,
                "flow_qualification_reasons": [] if flow_qual_status == "OBSERVED_ALIGNED" else ["unaligned"],
                "flow_direction": flow_dir,
                "flow_cvd_4h": flow_cvd_4h,
                "flow_cvd_12h": flow_cvd_12h,
                "flow_momentum_4h_pct": -0.45,
                "flow_momentum_12h_pct": -0.65,
                "flow_window_basis": {
                    "source": "binance_spot_agg_trades",
                    "symbol": "BTCUSDT",
                    "start_ms": flow_asof - flow_start_offset_ms,
                    "end_ms": flow_asof,
                    "available_at_ms": flow_asof + 1_000,
                    "cum_session_id": "sess_test_1",
                    "last_bar_index": int((ts - entry_ms) // MINUTE) + 100,
                    "cum_gap_count": 0,
                },
            },
        })
    return rows


def _setup_live_tp_spread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    mode: str = "LIVE",
    env_tag: str = "live",
    tag: str = "case",
    enter: bool = True,
) -> tuple[Any, dossier.Dossiers, Path, Path, Path, Path, dict[str, Any], list[int], Any, str, Any, store.ExecutionStore, coord_mod.ExecutionCoordinator, Path]:
    monkeypatch.setenv("LLM_API_KEY", f"k-{tag}")
    monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(tmp_path / f"{tag}_sh.json"))
    monkeypatch.setenv("ASTRA_PLAYER_EXECUTION_MODE", mode)
    slot_0, _exp_ms, spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
    accept_put = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000, require_outside_at_t0=True)
    wb, d_obj, arch, dos, hand_dir, ep_dir, cond, clk, sync_fn, hand_id = joint._make_real_p5_accept(
        tmp_path / f"{tag}_p5", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag=tag
    )
    short_inst, long_inst = str(cond["short_instrument"]), str(cond["long_instrument"])
    venue = joint._new_venue_from_p5_contract(cond, now_ms=clk[0] + 2_000, spot_usd=spot)
    if mode == "LIVE" and env_tag == "live":
        st, _adp, coord = joint._new_live_armed_coord(tmp_path / f"{tag}_ex", venue, dos, qty_btc="0.2", slice_btc="0.2")
    else:
        ex_dir = tmp_path / f"{tag}_ex"
        ex_dir.mkdir(parents=True, exist_ok=True)
        venue.subaccount_id = f"sub-{env_tag}-1"
        st = store.ExecutionStore(ex_dir / "exec.sqlite3")
        adp = exec_p2.SimExchangeAdapter(venue)
        if not hasattr(adp, "get_cancel_on_disconnect"):
            adp.get_cancel_on_disconnect = lambda: {"scope": "account", "enabled": False}  # type: ignore[attr-defined]
        coord = coord_mod.ExecutionCoordinator(
            mode=mode,
            env_tag=env_tag,
            subaccount_id=f"sub-{env_tag}-1",
            store=st,
            adapter=adp,
            status_path=ex_dir / "public_status.json",
            dossier_root=dos,
            config=contracts.ExecConfig(initial_qty_btc=D("0.2"), max_entry_slice_btc=D("0.2")),
        )
        coord.startup_init(now_ms=venue.server_time_ms)
        coord.handle_capital_policy(
            {"entry_armed": True, "budget_cap_btc": "0.50", "max_qty_btc": "0.2", "operator": f"test_{tag}"},
            now_ms=venue.server_time_ms,
            run_tick_after=False,
        )
    st_path = tmp_path / f"{tag}_ex" / "public_status.json"
    if enter:
        exec_p2._drive(coord, venue, short_inst, long_inst, n=4, dt_ms=50)
        ep = st.get_latest_episode()
        assert ep is not None and ep.phase == contracts.LifecyclePhase.TP_MANAGED
    return wb, d_obj, arch, dos, hand_dir, ep_dir, cond, clk, sync_fn, hand_id, venue, st, coord, st_path


def _refresh_live_status(coord: coord_mod.ExecutionCoordinator, venue: Any, short_inst: str, long_inst: str, at_ms: int) -> None:
    if at_ms > venue.server_time_ms:
        venue.advance_time(at_ms - venue.server_time_ms)
    exec_p2._refresh_books(venue, short_inst, long_inst)
    coord.run_tick(now_ms=venue.server_time_ms)


def _seed_m1_intact(d_obj: dossier.Dossiers, ep_dir: Path, at_ms: int) -> None:
    chk_ts = at_ms - MINUTE
    d_obj.event(
        ep_dir,
        dossier.identity("chk_intact", chk_ts),
        "CONDITION_NOT_TRIGGERED",
        {"result": {"status": "not_triggered"}},
        observed=chk_ts,
        available=chk_ts,
    )


def _es_fill_ts_from_status(st_path: Path) -> int:
    pub = json.loads(st_path.read_text(encoding="utf-8"))
    trades = pub["active_episode"]["ledger"]["trades"]
    return min(int(t["timestamp_ms"]) for t in trades if t.get("purpose") == "ES")


def _exported_payload(hand_dir: Path, cond: dict[str, Any], rows: list[dict[str, Any]], spot_pt: dict[str, Any] | None = None) -> dict[str, Any]:
    link = json.loads((hand_dir / "tracking" / "link.json").read_text(encoding="utf-8"))
    t0_pt = json.loads((hand_dir / "tracking" / "t0" / "point.json").read_text(encoding="utf-8"))
    return {
        "episode": {
            "episode_id": (link.get("t0") or {}).get("tracker_episode_id") or link["origin"]["dossier_episode_id"],
            "status": "active",
            "contract": cond,
            "point_count": len(rows),
            "t0_baseline_point_id": t0_pt.get("point_id"),
            "latest_point_id": t0_pt.get("point_id"),
            "latest_recorded_at_ms": rows[-1]["at_ms"] if rows else t0_pt.get("recorded_at_ms"),
            "stopped_at_ms": None,
            "gap_count": 0,
            "gap_storage_truncated": False,
            "last_gap": None,
        },
        "t0": link["t0"],
        "point": t0_pt,
        "points": rows,
        "gaps": [],
        "thinned": False,
        "unreadable_points": 0,
        "latest_point": spot_pt or t0_pt,
    }


def _make_revoke_reply(
    *,
    affected: list[str] | None = None,
    key_facts: Any = None,
    extra_json: dict[str, Any] | None = None,
    verdict: str = "REVOKE",
) -> str:
    payload: dict[str, Any] = {
        "verdict": verdict,
        "affected_conditions": ["C1"] if affected is None else affected,
        "public_reply": "依据新增持仓后合格事实与 C1 证伪条件，对比未来风险与退出摩擦后做出独立判断。",
        "key_facts": {"new_refs": ["E1", "E2"], "counter_refs": ["K1"]} if key_facts is None else key_facts,
    }
    if extra_json:
        payload.update(extra_json)
    return f"## {verdict}\n\n正面引用冻结条件与新增证据完成判断。\n<HOLD_REVIEW_JSON>{json.dumps(payload, ensure_ascii=False)}</HOLD_REVIEW_JSON>"


# ---------------------------------------------------------------------------
# Row 1: 03:33-style untouched post-ES REVOKE denied & preserves raw reply + TP
# ---------------------------------------------------------------------------

def test_row01_0333_untouched_live_revoke_denied_and_keeps_tp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wb, d_obj, arch, _dos, hand_dir, ep_dir, cond, clk, _sync_fn, hand_id, venue, st, coord, st_path = _setup_live_tp_spread(
        tmp_path, monkeypatch, tag="r1"
    )
    try:
        short_inst, long_inst = str(cond["short_instrument"]), str(cond["long_instrument"])
        es_ts = _es_fill_ts_from_status(st_path)
        exp_ms = int(cond["expiry_ms"])
        # Advance 10m; lowest post-ES closed index sample mirrors 03:33 (`59207.77` above 60_000? wait: Put short is 60_000 -> keep > 60_000 e.g. 60_207.77!)
        # Also verify explicit 59_207.77 vs 59_000 directly on evaluator!
        chk_59000 = tracking.evaluate_post_es_touch(
            contract={**cond, "short_strike_usd": 59_000.0},
            es_fill_at_ms=es_ts,
            evidence_cutoff_ms=es_ts + 10 * MINUTE,
            index_path=_dense_index_path(
                expiry_ms=exp_ms, start_ms=es_ts, end_ms=es_ts + 10 * MINUTE,
                base_price=59_350.0, overrides={((es_ts + 5 * MINUTE) // MINUTE) * MINUTE: 59_207.77},
            ),
        )
        assert chk_59000["status"] == "NOT_OBSERVED_SUFFICIENT_COVERAGE"
        assert chk_59000["worst_post_es_point"]["price_usd"] == pytest.approx(59_207.77)

        at_ms = es_ts + 10 * MINUTE
        clk[0] = at_ms
        _refresh_live_status(coord, venue, short_inst, long_inst, at_ms)
        idx_untouched = _dense_index_path(
            expiry_ms=exp_ms,
            start_ms=es_ts - 5 * MINUTE,
            end_ms=at_ms + review.MIN_DEBOUNCE_MS,
            base_price=60_350.0,
            overrides={((es_ts + 4 * MINUTE) // MINUTE) * MINUTE: 60_207.77},
        )
        rows = _make_series_rows(
            entry_ms=cond_entry_ms(ep_dir),
            timestamps=[es_ts + 2 * MINUTE, es_ts + 4 * MINUTE, es_ts + 8 * MINUTE],
            spots=[60_420.0, 60_207.77, 60_230.0],
            short_strike=60_000.0,
        )
        exported = _exported_payload(hand_dir, cond, rows)
        d_clk = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
        live_ctx = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=at_ms)

        with p5_e2e._sse_mock_server(
            lambda _i, _b: {"status": 200, "text": _make_revoke_reply(key_facts={"new_refs": ["E1", "E2"], "counter_refs": ["K1", "K2", "K3"]}), "finish_reason": "stop"}
        ) as (llm_ep, _calls):
            q_res = tracking.evaluate_hold_management(
                d_clk, hand_dir, exported, archive_root=arch, index_path=idx_untouched,
                llm_config={"api_key": "k-r1", "model": "deepseek-v4-pro", "endpoint": llm_ep},
                debounce_ms=0, cooldown_ms=0, real_execution_context=live_ctx,
                live_budget_path=tmp_path / "r1_lv.json", live_mode=True, exec_status_path=st_path,
            )
            assert q_res["action"] == "QUEUED"
            clk[0] = at_ms + review.MIN_DEBOUNCE_MS
            _refresh_live_status(coord, venue, short_inst, long_inst, clk[0])
            d_clk2 = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
            _seed_m1_intact(d_clk2, ep_dir, clk[0])
            live_ctx2 = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=clk[0])
            res = tracking.evaluate_hold_management(
                d_clk2, hand_dir, exported, archive_root=arch, index_path=idx_untouched,
                llm_config={"api_key": "k-r1", "model": "deepseek-v4-pro", "endpoint": llm_ep},
                debounce_ms=0, cooldown_ms=0, real_execution_context=live_ctx2,
                live_budget_path=tmp_path / "r1_lv.json", live_mode=True, exec_status_path=st_path,
            )

        assert res["action"] == "REVIEWED" and res["verdict"] == "REVOKE"
        assert res["protocol_status"] == "DISCRETIONARY_REVOKE_UNVERIFIED"
        assert res["shadow_action"] == "REVOKE_UNVERIFIED_ATTRIBUTION"
        assert res["revoke_authorization"]["authorized"] is False
        assert res["revoke_authorization"]["deny_reasons"] == ["post_es_touch_not_observed_sufficient_coverage"]
        assert res["touch_status"] == "NOT_OBSERVED_SUFFICIENT_COVERAGE"

        tstate = json.loads((ep_dir / "trigger_state.json").read_text(encoding="utf-8"))
        assert tstate["revoked"] is False
        dec = json.loads((ep_dir / "reviews" / res["review_id"] / "decision.json").read_text(encoding="utf-8"))
        assert dec["verdict"] == "REVOKE" and dec["public_reply"]
        assert not (hand_dir / "tracking" / "shadow_exit.json").exists()

        # Run coordinator ticks: TP stays open, no exit latch, no RX/LX!
        exec_p2._drive(coord, venue, short_inst, long_inst, n=3, dt_ms=1_000)
        ep_after = st.get_latest_episode()
        assert ep_after is not None and ep_after.exit_latched is False and ep_after.phase == contracts.LifecyclePhase.TP_MANAGED
        assert [c.purpose for c in st.get_commands(ep_after.episode_id)] == ["EP", "ES", "TP"]
        assert not [c for c in st.get_commands(ep_after.episode_id) if c.purpose in {"RX", "LX"}]
    finally:
        st.close()


def cond_entry_ms(ep_dir: Path) -> int:
    return int(json.loads((ep_dir / "condition.json").read_text(encoding="utf-8"))["entry_at_ms"])


# ---------------------------------------------------------------------------
# Row 2 & 3 & 4: ES fill anchor, touch math, gaps/unknown/mismatch, TESTNET
# ---------------------------------------------------------------------------

def test_row02_es_fill_anchor_pre_es_touch_minute_ambiguity_and_partial_fills(tmp_path: Path) -> None:
    exp_ms = 1795939200000
    contract = {"side": "put", "short_strike_usd": 59_000.0, "long_strike_usd": 57_000.0, "expiry_ms": exp_ms, "short_instrument": "BTC-29NOV26-59000-P"}
    es_fill_ms = 1795888780_000 + 40_000  # 17:59:40Z -> minute 17:59:00 is pre-fill/ambiguous!
    fill_minute_ts = (es_fill_ms // MINUTE) * MINUTE
    pre_es_minute_ts = fill_minute_ts - MINUTE
    post_es_minute_ts = fill_minute_ts + MINUTE
    cutoff = post_es_minute_ts + 3 * MINUTE

    idx = _dense_index_path(
        expiry_ms=exp_ms,
        start_ms=pre_es_minute_ts - MINUTE,
        end_ms=cutoff,
        base_price=59_300.0,
        overrides={pre_es_minute_ts: 58_900.0, fill_minute_ts: 58_950.0},
    )
    res = tracking.evaluate_post_es_touch(contract=contract, es_fill_at_ms=es_fill_ms, evidence_cutoff_ms=cutoff, index_path=idx)
    assert res["status"] == "NOT_OBSERVED_SUFFICIENT_COVERAGE"
    assert res["min_valid_ts"] == post_es_minute_ts

    # Multiple partial ES fills + duplicate trade_id -> earliest ES fill wins
    st_file = tmp_path / "status.json"
    st_file.write_text(json.dumps({
        "generated_at_ms": cutoff,
        "stale": False,
        "mode": "LIVE",
        "facts_asof_ms": cutoff,
        "active_episode": {
            "episode_id": "ep_part",
            "hand_id": "h1",
            "dossier_id": "d1",
            "p5_episode_id": "p5_1",
            "short_instrument": "BTC-29NOV26-59000-P",
            "phase": "TP_MANAGED",
            "created_at_ms": pre_es_minute_ts - 60_000,
            "entry_started_at_ms": pre_es_minute_ts - 60_000,
            "ledger": {
                "trades": [
                    {"trade_id": "t_ep", "purpose": "EP", "direction": "buy", "instrument_name": "BTC-29NOV26-57000-P", "qty_btc": "0.2", "timestamp_ms": pre_es_minute_ts},
                    {"trade_id": "t_es2", "purpose": "ES", "direction": "sell", "instrument_name": "BTC-29NOV26-59000-P", "qty_btc": "0.1", "timestamp_ms": es_fill_ms + 90_000},
                    {"trade_id": "t_es1", "purpose": "ES", "direction": "sell", "instrument_name": "BTC-29NOV26-59000-P", "qty_btc": "0.1", "timestamp_ms": es_fill_ms},
                    {"trade_id": "t_es1", "purpose": "ES", "direction": "sell", "instrument_name": "BTC-29NOV26-59000-P", "qty_btc": "0.1", "timestamp_ms": es_fill_ms},
                ]
            },
        },
    }), encoding="utf-8")
    scope = tracking._resolve_real_exec_scope_and_es_anchor(
        st_file, real_execution_context={"actual_entry_at_ms": pre_es_minute_ts - 60_000},
        dossier_id="d1", hand_id="h1", p5_episode_id="p5_1", short_instrument="BTC-29NOV26-59000-P",
        now_ms=cutoff, cutoff_ms=cutoff, live_gate_enforced=True,
    )
    assert scope["position_scope"] == "POST_ES_POSITION"
    assert scope["es_fill_anchor"]["first_es_fill_at_ms"] == es_fill_ms
    assert scope["es_fill_anchor"]["fill_count"] == 2

    # Boolean / non-positive / future ES trade rejects cleanly to UNKNOWN
    bad_file = tmp_path / "bad_status.json"
    bad_file.write_text(json.dumps({
        "generated_at_ms": cutoff, "stale": False, "mode": "LIVE",
        "active_episode": {
            "episode_id": "ep_bad", "hand_id": "h1", "dossier_id": "d1", "p5_episode_id": "p5_1",
            "short_instrument": "BTC-29NOV26-59000-P", "phase": "TP_MANAGED",
            "ledger": {"trades": [{"trade_id": "t_b", "purpose": "ES", "direction": "sell", "instrument_name": "BTC-29NOV26-59000-P", "qty_btc": True, "timestamp_ms": es_fill_ms}]},
        },
    }), encoding="utf-8")
    bad_scope = tracking._resolve_real_exec_scope_and_es_anchor(
        bad_file, real_execution_context=None,
        dossier_id="d1", hand_id="h1", p5_episode_id="p5_1", short_instrument="BTC-29NOV26-59000-P",
        now_ms=cutoff, cutoff_ms=cutoff, live_gate_enforced=True,
    )
    assert bad_scope["position_scope"] == "LIVE_UNKNOWN_SCOPE" and bad_scope["es_fill_anchor"]["status"] == "UNKNOWN"


def test_row03_touch_equality_breach_partial_gaps_and_m1_unchanged(tmp_path: Path) -> None:
    exp_ms = 1795939200000
    es_ts = 1795888780_000
    t_m1 = (es_ts // MINUTE + 1) * MINUTE
    cutoff = t_m1 + 6 * MINUTE

    # Put equality (59_000 == 59_000) WITH missing minutes at t_m1+2..t_m1+4 -> STILL CONFIRMED_TOUCHED!
    put_c = {"venue": "Deribit", "underlying": "BTC", "settlement_currency": "BTC", "quantity_btc": 1.0,
             "side": "put", "short_instrument": "BTC-29NOV26-59000-P", "long_instrument": "BTC-29NOV26-57000-P",
             "short_strike_usd": 59_000.0, "long_strike_usd": 57_000.0, "expiry_ms": exp_ms}
    idx_put = _dense_index_path(
        expiry_ms=exp_ms, start_ms=t_m1, end_ms=cutoff, base_price=59_300.0,
        overrides={t_m1 + MINUTE: 59_000.0},
        missing={t_m1 + 2 * MINUTE, t_m1 + 3 * MINUTE},
    )
    r_put = tracking.evaluate_post_es_touch(contract=put_c, es_fill_at_ms=es_ts, evidence_cutoff_ms=cutoff, index_path=idx_put)
    assert r_put["status"] == "CONFIRMED_TOUCHED" and r_put["witness_point"] == {"timestamp_ms": t_m1 + MINUTE, "price_usd": 59_000.0}

    # Call equality (>=)
    call_c = {**put_c, "side": "call", "short_strike_usd": 62_000.0, "long_strike_usd": 64_000.0, "short_instrument": "BTC-29NOV26-62000-C", "long_instrument": "BTC-29NOV26-64000-C"}
    idx_call = _dense_index_path(expiry_ms=exp_ms, start_ms=t_m1, end_ms=cutoff, base_price=61_500.0, overrides={t_m1 + 2 * MINUTE: 62_000.0})
    r_call = tracking.evaluate_post_es_touch(contract=call_c, es_fill_at_ms=es_ts, evidence_cutoff_ms=cutoff, index_path=idx_call)
    assert r_call["status"] == "CONFIRMED_TOUCHED"

    # M1 exact equality check_condition stays `not_triggered`
    frozen_path = tmp_path / "frozen.json"
    entry_ms = es_ts
    first_chk = (entry_ms // MINUTE + 1) * MINUTE
    condition.freeze_condition(
        frozen_path, contract=put_c, entry_at_ms=entry_ms, entry_index_usd=59_300.0,
        historical_facts="h", accepted_conditions="c", invalidation="new_entry",
        first_check_ms=first_chk, check_interval_ms=5 * MINUTE, require_outside_at_t0=True,
    )
    m1_idx = _dense_index_path(expiry_ms=exp_ms, start_ms=first_chk, end_ms=first_chk + 5 * MINUTE, base_price=59_300.0,
                               overrides={first_chk: 59_000.0}, semantics="minute_close")
    chk_res = condition.check_condition(frozen_path, m1_idx, first_chk)
    assert chk_res["status"] == "not_triggered"


def test_row04_unknown_gaps_stale_mismatch_and_testnet_enforced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exp_ms = 1795939200000
    es_ts = 1795888780_000
    t_m1 = (es_ts // MINUTE + 1) * MINUTE
    cutoff = t_m1 + 5 * MINUTE
    put_c = {"side": "put", "short_strike_usd": 59_000.0, "long_strike_usd": 57_000.0, "expiry_ms": exp_ms, "short_instrument": "BTC-29NOV26-59000-P"}

    # Missing minute without any touch -> UNKNOWN (NEVER NOT_OBSERVED_SUFFICIENT_COVERAGE)
    idx_gap = _dense_index_path(expiry_ms=exp_ms, start_ms=t_m1, end_ms=cutoff, base_price=59_400.0, missing={t_m1 + 2 * MINUTE})
    r_gap = tracking.evaluate_post_es_touch(contract=put_c, es_fill_at_ms=es_ts, evidence_cutoff_ms=cutoff, index_path=idx_gap)
    assert r_gap["status"] == "UNKNOWN" and r_gap["reason"] == "incomplete_post_es_minute_coverage"

    # Stale public_status -> LIVE_UNKNOWN_SCOPE
    st_stale = tmp_path / "stale.json"
    st_stale.write_text(json.dumps({"generated_at_ms": cutoff - 120_000, "stale_after_ms": 45_000, "stale": False, "mode": "LIVE"}), encoding="utf-8")
    sc_stale = tracking._resolve_real_exec_scope_and_es_anchor(
        st_stale, real_execution_context=None, dossier_id="d1", hand_id="h1", p5_episode_id="p5_1",
        short_instrument="BTC-29NOV26-59000-P", now_ms=cutoff, cutoff_ms=cutoff, live_gate_enforced=True,
    )
    assert sc_stale["position_scope"] == "LIVE_UNKNOWN_SCOPE"

    # TESTNET still enforces full live discretionary touch gate!
    wb, d_obj, arch, _dos, hand_dir, ep_dir, cond, clk, _sync_fn, hand_id, venue, st, coord, st_path = _setup_live_tp_spread(
        tmp_path, monkeypatch, mode="TESTNET", env_tag="tn", tag="r4_tn"
    )
    try:
        short_inst, long_inst = str(cond["short_instrument"]), str(cond["long_instrument"])
        es_live_ts = _es_fill_ts_from_status(st_path)
        at_ms = es_live_ts + 8 * MINUTE
        clk[0] = at_ms
        _refresh_live_status(coord, venue, short_inst, long_inst, at_ms)
        idx_untouched = _dense_index_path(expiry_ms=int(cond["expiry_ms"]), start_ms=es_live_ts, end_ms=at_ms + review.MIN_DEBOUNCE_MS, base_price=60_350.0)
        rows = _make_series_rows(entry_ms=cond_entry_ms(ep_dir), timestamps=[es_live_ts + 2 * MINUTE, es_live_ts + 5 * MINUTE], spots=[60_350.0, 60_250.0], short_strike=60_000.0)
        exported_tn = _exported_payload(hand_dir, cond, rows)
        d_clk = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
        live_ctx = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=at_ms)
        assert live_ctx is not None and live_ctx["mode"] == "TESTNET"
        with p5_e2e._sse_mock_server(
            lambda _i, _b: {"status": 200, "text": _make_revoke_reply(), "finish_reason": "stop"}
        ) as (llm_ep, _calls):
            q_tn = tracking.evaluate_hold_management(
                d_clk, hand_dir, exported_tn, archive_root=arch, index_path=idx_untouched,
                llm_config={"api_key": "k-tn", "model": "deepseek-v4-pro", "endpoint": llm_ep},
                debounce_ms=0, cooldown_ms=0, real_execution_context=live_ctx, live_mode=False, exec_status_path=st_path,
            )
            assert q_tn["action"] == "QUEUED"
            clk[0] = at_ms + review.MIN_DEBOUNCE_MS
            _refresh_live_status(coord, venue, short_inst, long_inst, clk[0])
            d_clk2 = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
            _seed_m1_intact(d_clk2, ep_dir, clk[0])
            live_ctx2 = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=clk[0])
            res = tracking.evaluate_hold_management(
                d_clk2, hand_dir, exported_tn, archive_root=arch, index_path=idx_untouched,
                llm_config={"api_key": "k-tn", "model": "deepseek-v4-pro", "endpoint": llm_ep},
                debounce_ms=0, cooldown_ms=0, real_execution_context=live_ctx2, live_mode=False, exec_status_path=st_path,
            )
        assert res["protocol_status"] == "DISCRETIONARY_REVOKE_UNVERIFIED"
        assert res["revoke_authorization"]["authorized"] is False
    finally:
        st.close()


# ---------------------------------------------------------------------------
# Row 5: Pre-entry, EP-only, and ES-fill race guard
# ---------------------------------------------------------------------------

def test_row05_pre_entry_ep_only_and_es_fill_race(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "k-r5")
    monkeypatch.setenv("ASTRA_PLAYER_USAGE_LEDGER", str(tmp_path / "r5_sh.json"))
    monkeypatch.setenv("ASTRA_PLAYER_EXECUTION_MODE", "LIVE")
    slot_0, _exp_ms, spot, _rows, _cd = p5_e2e._nov26_27nov26_chain()
    accept_put = p5_e2e._strict_p5_reply_text("## Accept / Put", short_strike=60_000, long_strike=58_000, require_outside_at_t0=True)
    wb, d_obj, arch, dos, hand_dir, ep_dir, cond, clk, _sync_fn, hand_id = joint._make_real_p5_accept(
        tmp_path / "r5_p5", monkeypatch, slot_0=slot_0, accept_put=accept_put, tag="r5"
    )
    short_inst, long_inst = str(cond["short_instrument"]), str(cond["long_instrument"])
    venue = joint._new_venue_from_p5_contract(cond, now_ms=clk[0] + 2_000, spot_usd=spot)
    st, adp, coord = joint._new_live_armed_coord(tmp_path / "r5_ex", venue, dos, qty_btc="0.2", slice_btc="0.1")
    st_path = tmp_path / "r5_ex" / "public_status.json"
    try:
        # Case A: Tick 1 fills EP 0.1 while IOC ES misses fill (`filled_amount == ZERO`, unmatched_prot_qty_btc == 0.1).
        # Then PRE_ES_ENTRY discretionary REVOKE is issued and Coordinator settles via LX without any ES exposure!
        orig_submit = adp.submit_order

        def _rest_es_unfilled(**kw: Any) -> contracts.ExchangeOrder:
            if ":ES:" in str(kw.get("label") or ""):
                return orig_submit(**{**kw, "limit_price": D("0.0450"), "time_in_force": "IOC", "post_only": False})
            return orig_submit(**kw)

        monkeypatch.setattr(adp, "submit_order", _rest_es_unfilled)
        exec_p2._drive(coord, venue, short_inst, long_inst, n=1, dt_ms=500)
        ep_cur = st.get_latest_episode()
        assert ep_cur is not None and ep_cur.phase == contracts.LifecyclePhase.ENTRY
        assert ep_cur.matched_qty_btc == ZERO
        cmds_t1 = st.get_commands(ep_cur.episode_id)
        assert any(c.purpose == "EP" and c.status == contracts.CommandStatus.FILLED and c.filled_amount == D("0.1") for c in cmds_t1)
        assert all(c.filled_amount == ZERO for c in cmds_t1 if c.purpose == "ES")

        at_pre = clk[0] + 2_000
        clk[0] = at_pre
        rows = _make_series_rows(entry_ms=cond_entry_ms(ep_dir), timestamps=[at_pre - MINUTE, at_pre], spots=[60_250.0, 60_200.0], short_strike=60_000.0)
        idx = _dense_index_path(expiry_ms=int(cond["expiry_ms"]), start_ms=at_pre - 5 * MINUTE, end_ms=at_pre + review.MIN_DEBOUNCE_MS, base_price=60_250.0)
        exported_pre = _exported_payload(hand_dir, cond, rows)
        d_clk = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
        with p5_e2e._sse_mock_server(
            lambda _i, _b: {"status": 200, "text": _make_revoke_reply(), "finish_reason": "stop"}
        ) as (llm_ep, _calls):
            q_pre = tracking.evaluate_hold_management(
                d_clk, hand_dir, exported_pre, archive_root=arch, index_path=idx,
                llm_config={"api_key": "k-pre", "model": "deepseek-v4-pro", "endpoint": llm_ep},
                debounce_ms=0, cooldown_ms=0, real_execution_context={"live_episode_id": ep_cur.episode_id, "mode": "LIVE"},
                live_mode=True, exec_status_path=st_path,
            )
            assert q_pre["action"] == "QUEUED"
            clk[0] = at_pre + review.MIN_DEBOUNCE_MS
            pub_pre = json.loads(st_path.read_text(encoding="utf-8"))
            pub_pre["generated_at_ms"] = clk[0]
            pub_pre["facts_asof_ms"] = clk[0]
            st_path.write_text(json.dumps(pub_pre), encoding="utf-8")
            d_clk2 = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
            hr = tracking.evaluate_hold_management(
                d_clk2, hand_dir, exported_pre, archive_root=arch, index_path=idx,
                llm_config={"api_key": "k-pre", "model": "deepseek-v4-pro", "endpoint": llm_ep},
                debounce_ms=0, cooldown_ms=0, real_execution_context={"live_episode_id": ep_cur.episode_id, "mode": "LIVE"},
                live_mode=True, exec_status_path=st_path,
            )
        assert hr["action"] == "REVIEWED"
        assert hr["revoke_authorization"]["scope"] == "PRE_ES_ENTRY" and hr["revoke_authorization"]["authorized"] is True

        monkeypatch.setattr(adp, "submit_order", orig_submit)
        venue.advance_time(max(0, clk[0] - venue.server_time_ms))
        exec_p2._drive(coord, venue, short_inst, long_inst, n=6, dt_ms=500)
        ep_a = st.get_latest_episode()
        assert ep_a is not None and ep_a.phase == contracts.LifecyclePhase.CASHFLOW_SETTLED
        assert not ep_a.exit_latched and ep_a.entry_halt_reason == "P5_PRE_ES_REVOKE_HALT"
        cmds_a = st.get_commands(ep_a.episode_id)
        assert cmds_a[0].purpose == "EP" and cmds_a[-1].purpose == "LX"
        assert all(c.filled_amount == ZERO for c in cmds_a if c.purpose == "ES")
    finally:
        st.close()

    # Case B: ES-fill race! Coordinator reads PRE_ES_ENTRY revoke AFTER ES already filled 0.1 BTC -> MUST halt entry ONLY, NEVER latch position exit!
    wb2, d_obj2, arch2, dos2, hand_dir2, ep_dir2, cond2, clk2, _sync_fn2, hand_id2, venue2, st2, coord2, st_path2 = _setup_live_tp_spread(
        tmp_path, monkeypatch, mode="LIVE", tag="r5b"
    )
    try:
        ep2 = st2.get_latest_episode()
        assert ep2 is not None
        link2 = json.loads((hand_dir2 / "tracking" / "link.json").read_text(encoding="utf-8"))
        cond_sha2 = str((link2.get("origin") or {}).get("condition_sha256") or dossier.sha((ep_dir2 / "condition.json").read_text(encoding="utf-8").encode("utf-8")))
        # Simulate PRE_ES_ENTRY event that was issued before ES filled (same exec_episode_id)
        d_obj2.event(
            ep_dir2,
            "ai_rev_pre_es_race",
            "AI_REVOKE",
            {
                "review_id": "rev_pre_race",
                "verdict": "REVOKE",
                "protocol_status": "DISCRETIONARY_REVOKE",
                "shadow_action": "REVOKE_DISCRETIONARY",
                "discretionary_revoke_attribution": "VERIFIED",
                "public_reply": "Pre-ES candidate abort before short fill.",
                "model": "deepseek-v4-pro",
                "reasoning_effort": "high",
                "triggers": [],
                "raw_sha256": "b" * 64,
                "input_sha256": "a" * 64,
                "revoke_authorization": {
                    "version": "live_revoke_auth@1",
                    "authorized": True,
                    "path": "PRE_ES_ENTRY",
                    "scope": "PRE_ES_ENTRY",
                    "dossier_id": hand_dir2.parent.parent.name,
                    "hand_id": hand_id2,
                    "p5_episode_id": ep_dir2.name,
                    "exec_episode_id": ep2.episode_id,
                    "review_id": "rev_pre_race",
                    "input_sha256": "a" * 64,
                    "condition_sha256": cond_sha2,
                    "c_ids": ["C1"],
                    "auth_context_ref": "reviews/rev_pre_race/auth_context.json",
                },
            },
            observed=clk2[0], available=clk2[0], decided=clk2[0],
        )
        exec_p2._drive(coord2, venue2, str(cond2["short_instrument"]), str(cond2["long_instrument"]), n=3, dt_ms=500)
        ep2_after = st2.get_episode(ep2.episode_id)
        assert ep2_after is not None and ep2_after.exit_latched is False
        assert ep2_after.phase == contracts.LifecyclePhase.TP_MANAGED
        assert "P5_PRE_ES_REVOKE_HALT_NO_POSITION_EXIT" in ep2_after.alerts
        # Also sync() on this POST_ES position MUST NOT falsely short-circuit as LIVE_REVOKED_EXITING!
        assert tracking._is_active_position_revoke({"kind": "AI_REVOKE", "body": {"verdict": "REVOKE", "shadow_action": "REVOKE_DISCRETIONARY", "revoke_authorization": {"version": "live_revoke_auth@1", "authorized": True, "scope": "PRE_ES_ENTRY"}}}, post_es=True, live_gate_enforced=True) is False
    finally:
        st2.close()

    # Case C (Reviewer Blocker #1 regression): PRE_ES_ENTRY revoke via evaluate_hold_management sets trigger_state["revoked"]=True,
    # then ES fills concurrently -> POST_ES_POSITION -> subsequent SHORT_STRIKE_TOUCH MUST still run and authorize post-ES exit!
    wb3, d_obj3, arch3, _dos3, hand_dir3, ep_dir3, cond3, clk3, _sync_fn3, hand_id3, venue3, st3, coord3, st_path3 = _setup_live_tp_spread(
        tmp_path, monkeypatch, mode="LIVE", tag="r5c"
    )
    try:
        ep3 = st3.get_latest_episode()
        assert ep3 is not None
        short_inst3, long_inst3 = str(cond3["short_instrument"]), str(cond3["long_instrument"])
        es_ts3 = _es_fill_ts_from_status(st_path3)
        # Step 1: evaluate_hold_management runs while public_status still reports PRE_ES_CONFIRMED (`revoked=True`)
        at_pre3 = es_ts3 + 60_000
        clk3[0] = at_pre3
        pre_pub = json.loads(st_path3.read_text(encoding="utf-8"))
        pre_pub["generated_at_ms"] = at_pre3
        pre_pub["facts_asof_ms"] = at_pre3
        pre_pub["active_episode"]["phase"] = "ENTRY"
        pre_pub["active_episode"]["es_filled_btc"] = "0"
        pre_pub["active_episode"]["short_pos_btc"] = "0"
        pre_pub["active_episode"]["matched_qty_btc"] = "0"
        pre_pub["active_episode"]["ledger"]["trades"] = [t for t in pre_pub["active_episode"]["ledger"]["trades"] if t.get("purpose") != "ES"]
        pre_status_file = tmp_path / "r5c_pre_status.json"
        pre_status_file.write_text(json.dumps(pre_pub), encoding="utf-8")
        rows3_pre = _make_series_rows(entry_ms=cond_entry_ms(ep_dir3), timestamps=[at_pre3 - MINUTE, at_pre3], spots=[60_250.0, 60_200.0], short_strike=60_000.0)
        idx3 = _dense_index_path(expiry_ms=int(cond3["expiry_ms"]), start_ms=es_ts3 - 5 * MINUTE, end_ms=at_pre3 + review.MIN_DEBOUNCE_MS + 10 * MINUTE, base_price=60_300.0, overrides={((at_pre3 + review.MIN_DEBOUNCE_MS + 2 * MINUTE) // MINUTE) * MINUTE: 59_950.0})
        exp3_pre = _exported_payload(hand_dir3, cond3, rows3_pre)
        with p5_e2e._sse_mock_server(lambda _i, _b: {"status": 200, "text": _make_revoke_reply(), "finish_reason": "stop"}) as (llm_ep3, _):
            _ = tracking.evaluate_hold_management(
                dossier.Dossiers(d_obj3.root, clock=lambda: clk3[0]), hand_dir3, exp3_pre, archive_root=arch3, index_path=idx3,
                llm_config={"api_key": "k-r5c", "model": "deepseek-v4-pro", "endpoint": llm_ep3},
                debounce_ms=0, cooldown_ms=0, real_execution_context={"live_episode_id": ep3.episode_id, "mode": "LIVE"},
                live_mode=True, exec_status_path=pre_status_file,
            )
            clk3[0] = at_pre3 + review.MIN_DEBOUNCE_MS
            pre_pub["generated_at_ms"] = clk3[0]
            pre_pub["facts_asof_ms"] = clk3[0]
            pre_status_file.write_text(json.dumps(pre_pub), encoding="utf-8")
            hr_pre = tracking.evaluate_hold_management(
                dossier.Dossiers(d_obj3.root, clock=lambda: clk3[0]), hand_dir3, exp3_pre, archive_root=arch3, index_path=idx3,
                llm_config={"api_key": "k-r5c", "model": "deepseek-v4-pro", "endpoint": llm_ep3},
                debounce_ms=0, cooldown_ms=0, real_execution_context={"live_episode_id": ep3.episode_id, "mode": "LIVE"},
                live_mode=True, exec_status_path=pre_status_file,
            )
        assert hr_pre["revoke_authorization"]["scope"] == "PRE_ES_ENTRY"
        assert json.loads((ep_dir3 / "trigger_state.json").read_text(encoding="utf-8"))["revoked"] is True

        # Reproduce a crash after committing the PRE_ES decision, before its event was published.
        pre_event = ep_dir3 / "events" / (dossier.identity("ai_rev", hr_pre["review_id"]) + ".json")
        pre_event.unlink()
        # Step 2: Real coordinator now sees POST_ES_POSITION (`ES` filled); MUST NOT close position, and later post-ES touch MUST NOT deadlock!
        at_post3 = clk3[0] + 4 * MINUTE
        clk3[0] = at_post3
        _refresh_live_status(coord3, venue3, short_inst3, long_inst3, at_post3)
        ep3_mid = st3.get_episode(ep3.episode_id)
        assert ep3_mid is not None and ep3_mid.phase == contracts.LifecyclePhase.TP_MANAGED and ep3_mid.exit_latched is False
        d_post3 = dossier.Dossiers(d_obj3.root, clock=lambda: clk3[0])
        _seed_m1_intact(d_post3, ep_dir3, clk3[0])
        live_ctx3 = tracking._resolve_live_execution_context_for_hand(st_path3, hand_id3, now_ms=clk3[0])
        t_touch3 = ((at_pre3 + review.MIN_DEBOUNCE_MS + 2 * MINUTE) // MINUTE) * MINUTE
        rows3_post = _make_series_rows(entry_ms=cond_entry_ms(ep_dir3), timestamps=[t_touch3, clk3[0] - MINUTE], spots=[59_950.0, 60_040.0], short_strike=60_000.0)
        with p5_e2e._sse_mock_server(
            lambda _i, _b: {"status": 200, "text": _make_revoke_reply(affected=["C1"], key_facts={"new_refs": ["E1", "E2"], "counter_refs": ["K1"]}), "finish_reason": "stop"}
        ) as (llm_ep3_post, calls3_post):
            hr_post = tracking.evaluate_hold_management(
                d_post3, hand_dir3, _exported_payload(hand_dir3, cond3, rows3_post), archive_root=arch3, index_path=idx3,
                llm_config={"api_key": "k-r5c", "model": "deepseek-v4-pro", "endpoint": llm_ep3_post},
                debounce_ms=0, cooldown_ms=0, real_execution_context=live_ctx3, live_mode=True, exec_status_path=st_path3,
            )
        assert len(calls3_post) == 1 and hr_post["action"] == "REVIEWED"
        assert dossier.read(pre_event)["body"]["revoke_authorization"] == hr_pre["revoke_authorization"]
        assert hr_post["protocol_status"] == "DISCRETIONARY_REVOKE" and hr_post["revoke_authorization"]["authorized"] is True
        exec_p2._drive(coord3, venue3, short_inst3, long_inst3, n=10, dt_ms=1_500)
        assert st3.get_episode(ep3.episode_id).phase == contracts.LifecyclePhase.CASHFLOW_SETTLED
    finally:
        st3.close()


# ---------------------------------------------------------------------------
# Row 6 & 7: Touched + HOLD, and Touched + invalid attribution/refs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "case_name,affected,key_facts,placeholder_c,extra_json,expected_reason",
    [
        ("s_only", ["S1"], {"new_refs": ["E1"], "counter_refs": ["K1"]}, False, None, "valid_frozen_c_required"),
        ("r_only", ["R1"], {"new_refs": ["E1"], "counter_refs": ["K1"]}, False, None, "valid_frozen_c_required"),
        ("m1_only", ["M1"], {"new_refs": ["E1"], "counter_refs": ["K1"]}, False, None, "valid_frozen_c_required"),
        ("placeholder_c", ["C1"], {"new_refs": ["E1"], "counter_refs": ["K1"]}, True, None, "valid_frozen_c_required"),
        ("invalid_c99", ["C1", "C99"], {"new_refs": ["E1"], "counter_refs": ["K1"]}, False, None, "unmapped_condition_id"),
        ("list_key_facts", ["C1"], ["E1"], False, None, "key_facts_contract_not_met"),
        ("unknown_new_ref", ["C1"], {"new_refs": ["E99"], "counter_refs": ["K1"]}, False, None, "unknown_new_ref:E99"),
        ("observe_only_ref", ["C1"], {"new_refs": ["E_OBS_QUOTE"], "counter_refs": ["K1"]}, False, None, "unqualified_new_ref:E_OBS_QUOTE"),
        ("unaligned_flow_ref", ["C1"], {"new_refs": ["E2"], "counter_refs": ["K1"]}, False, None, "unqualified_new_ref:E2"),
        ("missing_counter_refs", ["C1"], {"new_refs": ["E1"], "counter_refs": []}, False, None, "missing_required_counter_refs"),
        ("model_spoof_auth", ["S1"], {"new_refs": ["E1"], "counter_refs": ["K1"]}, False, {"revoke_authorization": {"authorized": True}}, "valid_frozen_c_required"),
    ],
)
def test_row07_touched_invalid_attribution_and_ref_contracts_denied(
    case_name: str,
    affected: list[str],
    key_facts: Any,
    placeholder_c: bool,
    extra_json: dict[str, Any] | None,
    expected_reason: str,
) -> None:
    frozen = {
        "contract": {"side": "put", "short_strike_usd": 60_000.0, "long_strike_usd": 58_000.0, "expiry_ms": 1795939200000},
        "accepted_conditions": "NOT_RECORDED" if placeholder_c else "短腿外侧有效承保条件C1。",
        "ard_basis": {"responsibility_meaning": "r", "review_on": "pin"},
        "invalidation": "entry_not_returned",
        "check_clock": {"first_at_ms": 1795882080000, "interval_ms": 300_000},
    }
    cutoff = 1795890000000
    auth_ctx = {
        "live_gate_enforced": True,
        "recovery_valid": True,
        "review_id": "rev_x",
        "dossier_id": "dos_x",
        "hand_id": "hand_x",
        "p5_episode_id": "ep_x",
        "exec_episode_id": "exec_x",
        "input_sha256": "a" * 64,
        "condition_sha256": "b" * 64,
        "auth_context_ref": "reviews/rev_x/auth_context.json",
        "evidence_cutoff_ms": cutoff,
        "requested_at_ms": cutoff,
        "position_scope": "POST_ES_POSITION",
        "es_fill_anchor": {"status": "CONFIRMED", "first_es_fill_at_ms": cutoff - 300_000},
        "touch_evaluation": {"status": "CONFIRMED_TOUCHED", "witness_point": {"timestamp_ms": cutoff - 60_000, "price_usd": 59_950.0}},
        "evidence_manifest": {
            "evidence_refs": [
                {"id": "E1", "channel": "index_path", "qualified": True, "is_new_info": True, "usable_for_revoke_new_ref": True, "observed_at_ms": cutoff - 60_000, "available_at_ms": cutoff - 60_000},
                {"id": "E2", "channel": "spot_flow", "qualified": False, "is_new_info": False, "usable_for_revoke_new_ref": False, "observed_at_ms": cutoff - 60_000, "available_at_ms": cutoff - 60_000},
                {"id": "E_OBS_QUOTE", "channel": "observe_quote", "qualified": False, "is_new_info": False, "usable_for_revoke_new_ref": False, "observed_at_ms": cutoff - 30_000, "available_at_ms": cutoff - 30_000},
            ],
            "counter_refs": [{"id": "K1", "channel": "mechanical_m1", "summary": "M1=INTACT"}],
        },
        "program_triggered": False,
    }
    raw = _make_revoke_reply(affected=affected, key_facts=key_facts, extra_json=extra_json)
    parsed = review.parse_hold_review_response(raw, frozen_condition=frozen, program_triggered=False, live_auth_context=auth_ctx)
    assert parsed["verdict"] == "REVOKE" and parsed["public_reply"]
    assert parsed["protocol_status"] == "DISCRETIONARY_REVOKE_UNVERIFIED"
    assert parsed["revoke_authorization"]["authorized"] is False
    assert expected_reason in parsed["revoke_authorization"]["deny_reasons"]


@pytest.mark.parametrize("recover", [False, True], ids=["normal", "recover_committed_revoke"])
def test_row06_and_row08_touched_hold_and_authorized_discretionary_e2e(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recover: bool,
) -> None:
    # Row 6: Touched + recovered + HOLD -> never forces exit
    wb, d_obj, arch, _dos, hand_dir, ep_dir, cond, clk, _sync_fn, hand_id, venue, st, coord, st_path = _setup_live_tp_spread(
        tmp_path, monkeypatch, tag="r6_r8"
    )
    try:
        short_inst, long_inst = str(cond["short_instrument"]), str(cond["long_instrument"])
        es_ts = _es_fill_ts_from_status(st_path)
        exp_ms = int(cond["expiry_ms"])
        t_touch = (es_ts // MINUTE + 2) * MINUTE
        at_hold = es_ts + 6 * MINUTE
        clk[0] = at_hold
        _refresh_live_status(coord, venue, short_inst, long_inst, at_hold)
        idx_touched = _dense_index_path(expiry_ms=exp_ms, start_ms=es_ts, end_ms=at_hold, base_price=60_350.0, overrides={t_touch: 59_980.0})
        rows1 = _make_series_rows(entry_ms=cond_entry_ms(ep_dir), timestamps=[t_touch, at_hold - MINUTE], spots=[59_980.0, 60_350.0], short_strike=60_000.0)
        d_clk = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
        live_ctx = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=at_hold)
        assert live_ctx is not None

        with p5_e2e._sse_mock_server(
            lambda _i, _b: {"status": 200, "text": joint.HOLD_REPLY_TEXT, "finish_reason": "stop"}
        ) as (llm_ep, _calls):
            r_hold = tracking.evaluate_hold_management(
                d_clk, hand_dir, _exported_payload(hand_dir, cond, rows1), archive_root=arch, index_path=idx_touched,
                llm_config={"api_key": "k-r6", "model": "deepseek-v4-pro", "endpoint": llm_ep},
                debounce_ms=0, cooldown_ms=0, real_execution_context=live_ctx, live_mode=True, exec_status_path=st_path,
            )
        assert r_hold["action"] == "REVIEWED" and r_hold["verdict"] == "HOLD" and r_hold["touch_status"] == "CONFIRMED_TOUCHED"
        exec_p2._drive(coord, venue, short_inst, long_inst, n=2, dt_ms=500)
        assert st.get_latest_episode().exit_latched is False

        # Row 8: Subsequent REVOKE with valid C1 & qualified new_refs/counter_refs -> authorized unwind!
        at_rev = at_hold + 3 * MINUTE
        clk[0] = at_rev
        _refresh_live_status(coord, venue, short_inst, long_inst, at_rev)
        idx2 = _dense_index_path(expiry_ms=exp_ms, start_ms=es_ts, end_ms=at_rev + review.MIN_DEBOUNCE_MS, base_price=60_010.0, overrides={t_touch: 59_980.0})
        rows2 = _make_series_rows(entry_ms=cond_entry_ms(ep_dir), timestamps=[t_touch, at_hold, at_rev - MINUTE], spots=[59_980.0, 60_350.0, 60_010.0], short_strike=60_000.0)
        exported2 = _exported_payload(hand_dir, cond, rows2)
        d_clk2 = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
        live_ctx2 = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=at_rev)
        with p5_e2e._sse_mock_server(
            lambda _i, _b: {"status": 200, "text": _make_revoke_reply(affected=["C1"], key_facts={"new_refs": ["E1", "E2"], "counter_refs": ["K1"]}), "finish_reason": "stop"}
        ) as (llm_ep2, _calls2):
            q_rev = tracking.evaluate_hold_management(
                d_clk2, hand_dir, exported2, archive_root=arch, index_path=idx2,
                llm_config={"api_key": "k-r8", "model": "deepseek-v4-pro", "endpoint": llm_ep2},
                debounce_ms=0, cooldown_ms=0, real_execution_context=live_ctx2, live_mode=True, exec_status_path=st_path,
            )
            assert q_rev["action"] == "QUEUED"
            clk[0] = at_rev + review.MIN_DEBOUNCE_MS
            _refresh_live_status(coord, venue, short_inst, long_inst, clk[0])
            d_clk2b = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
            _seed_m1_intact(d_clk2b, ep_dir, clk[0])
            live_ctx2b = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=clk[0])
            if recover:
                record_event = tracking._record_review_event

                def failed_event(*args):
                    raise OSError("committed decision, failed event write")

                monkeypatch.setattr(tracking, "_record_review_event", failed_event)
            r_rev = tracking.evaluate_hold_management(
                d_clk2b, hand_dir, exported2, archive_root=arch, index_path=idx2,
                llm_config={"api_key": "k-r8", "model": "deepseek-v4-pro", "endpoint": llm_ep2},
                debounce_ms=0, cooldown_ms=0, real_execution_context=live_ctx2b, live_mode=True, exec_status_path=st_path,
            )
        if recover:
            assert r_rev["action"] == "RECOVERY_PENDING"
            rev_id = r_rev["review_id"]
            rev_dir = ep_dir / "reviews" / rev_id
            decision = dossier.read(rev_dir / "decision.json")
            event_file = ep_dir / "events" / (dossier.identity("ai_rev", rev_id) + ".json")
            assert not event_file.exists()
            assert decision["revoke_authorization"]["authorized"] is True

            def no_workbench(*_):
                raise tracking.Blocked("workbench unavailable")

            def sync_again():
                return tracking.sync(d_clk2b, hand_dir, no_workbench, run_review=True,
                                     exec_status_path=st_path, live_mode=True)

            assert sync_again()["state"] == "RECOVERY_PENDING"
            assert not event_file.exists()
            monkeypatch.setattr(tracking, "_record_review_event", record_event)
            frozen_context = rev_dir / "auth_context.json"
            context_bytes = frozen_context.read_bytes()
            frozen_context.unlink()
            with pytest.raises(tracking.Blocked, match="workbench unavailable"):
                sync_again()
            assert not event_file.exists()
            frozen_context.write_bytes(context_bytes)
            public_bytes = st_path.read_bytes()
            public = json.loads(public_bytes)
            public["active_episode"]["episode_id"] = "different-execution-episode"
            st_path.write_text(json.dumps(public), encoding="utf-8")
            with pytest.raises(tracking.Blocked, match="workbench unavailable"):
                sync_again()
            assert not event_file.exists()
            public["active_episode"]["episode_id"] = decision["revoke_authorization"]["exec_episode_id"]
            public["active_episode"]["cashflow_settled"] = True
            st_path.write_text(json.dumps(public), encoding="utf-8")
            with pytest.raises(tracking.Blocked, match="workbench unavailable"):
                sync_again()
            assert not event_file.exists()
            st_path.write_bytes(public_bytes)
            assert sync_again()["state"] == "LIVE_REVOKED_EXITING"
            before = event_file.read_bytes()
            assert dossier.read(event_file)["body"]["revoke_authorization"] == decision["revoke_authorization"]
            monkeypatch.setattr(tracking, "_record_review_event", failed_event)
            assert sync_again()["state"] == "LIVE_REVOKED_EXITING"
            assert event_file.read_bytes() == before
        else:
            assert r_rev["protocol_status"] == "DISCRETIONARY_REVOKE" and r_rev["shadow_action"] == "REVOKE_DISCRETIONARY"
            assert r_rev["revoke_authorization"]["authorized"] is True
        exec_p2._drive(coord, venue, short_inst, long_inst, n=10, dt_ms=1_500)
        ep_end = st.get_latest_episode()
        assert ep_end is not None and ep_end.phase == contracts.LifecyclePhase.CASHFLOW_SETTLED and ep_end.exit_latch_reason == "AI_REVOKE"
    finally:
        st.close()


# ---------------------------------------------------------------------------
# Row 9 & 10: Security bypass matrix, degraded reader, & orphan immutability
# ---------------------------------------------------------------------------

def test_row09_security_bypass_matrix_and_degraded_reader(tmp_path: Path) -> None:
    ev_dir = tmp_path / "dossiers" / "d1" / "episodes" / "ep1" / "events"
    ev_dir.mkdir(parents=True, exist_ok=True)
    base_auth = {
        "version": "live_revoke_auth@1", "authorized": True, "path": "POST_ES_DISCRETIONARY", "scope": "POST_ES_POSITION",
        "dossier_id": "d1", "hand_id": "h1", "p5_episode_id": "ep1", "exec_episode_id": "exec_1",
        "review_id": "rev_1", "input_sha256": "a" * 64, "condition_sha256": "b" * 64,
        "touch_status": "CONFIRMED_TOUCHED", "touch_witness": {"timestamp_ms": 100_000, "price_usd": 59_000.0},
        "es_fill_at_ms": 90_000, "c_ids": ["C1"], "auth_context_ref": "reviews/rev_1/auth_context.json",
    }

    def _scan_one(body: dict[str, Any], *, cond_sha: str = "b" * 64) -> dict[str, Any]:
        for p in ev_dir.glob("*.json"):
            p.unlink()
        (ev_dir / "ai_rev_1.json").write_text(json.dumps({"kind": "AI_REVOKE", "recorded_at_ms": 110_000, "body": body}), encoding="utf-8")
        return coord_mod._scan_episode_events(ev_dir, dossier_id="d1", hand_id="h1", p5_episode_id="ep1", condition_sha256=cond_sha)

    # 1) Legacy VERIFIED without revoke_authorization -> REVOKE_UNVERIFIED_ATTRIBUTION
    s_leg = _scan_one({"review_id": "rev_1", "protocol_status": "DISCRETIONARY_REVOKE", "discretionary_revoke_attribution": "VERIFIED", "shadow_action": "REVOKE_DISCRETIONARY"})
    assert s_leg["revoke_shadow_action"] == "REVOKE_UNVERIFIED_ATTRIBUTION" and s_leg["revoke_auth_scope"] == "UNVERIFIED"

    # 2) UNVERIFIED carrying raw REVOKE_DISCRETIONARY -> normalized to UNVERIFIED
    s_unv = _scan_one({"review_id": "rev_1", "protocol_status": "DISCRETIONARY_REVOKE_UNVERIFIED", "discretionary_revoke_attribution": "UNVERIFIED", "shadow_action": "REVOKE_DISCRETIONARY"})
    assert s_unv["revoke_shadow_action"] == "REVOKE_UNVERIFIED_ATTRIBUTION" and s_unv["revoke_auth_scope"] == "UNVERIFIED"

    # 3) Forged exec_episode_id mismatch blocked by policy (even on degraded read!)
    s_bad_csha = _scan_one({"review_id": "rev_1", "protocol_status": "DISCRETIONARY_REVOKE", "discretionary_revoke_attribution": "VERIFIED", "shadow_action": "REVOKE_DISCRETIONARY", "input_sha256": "a" * 64, "revoke_authorization": {**base_auth, "condition_sha256": "z" * 64}})
    assert s_bad_csha["revoke_shadow_action"] == "REVOKE_UNVERIFIED_ATTRIBUTION"

    # 4) Spoofed REVOKE_ALIGNED without CONDITION_TRIGGERED -> blocked!
    s_spoof_m1 = _scan_one({"review_id": "rev_1", "protocol_status": "ALIGNED", "shadow_action": "REVOKE_ALIGNED"})
    assert s_spoof_m1["revoke_shadow_action"] == "REVOKE_UNVERIFIED_ATTRIBUTION"

    # 5) Genuine live_revoke_auth@1 passes BOTH degraded read (when condition_sha256="" in degraded reader) and exact EpisodeState!
    s_ok = _scan_one({"review_id": "rev_1", "protocol_status": "DISCRETIONARY_REVOKE", "discretionary_revoke_attribution": "VERIFIED", "shadow_action": "REVOKE_DISCRETIONARY", "input_sha256": "a" * 64, "revoke_authorization": base_auth})
    assert s_ok["revoke_shadow_action"] == "REVOKE_DISCRETIONARY" and s_ok["revoke_auth_scope"] == "POST_ES_POSITION"
    deg_ok = coord_mod._degraded_contract_from_events(dossier_id="d1", hand_id="h1", p5_episode_id="ep1", ev_dir=ev_dir, reason="corrupt_decision")
    ep_match = contracts.EpisodeState(
        episode_id="exec_1", env="PROD", subaccount_id="main", dossier_id="d1", hand_id="h1", p5_episode_id="ep1",
        side="put", short_instrument="BTC-29NOV26-59000-P", long_instrument="BTC-29NOV26-57000-P",
        short_strike_usd=D("59000"), long_strike_usd=D("57000"), expiry_ms=1795939200000, decision_sha256="d" * 64,
        contract_hash=contracts.compute_contract_hash(
            dossier_id="d1", hand_id="h1", p5_episode_id="ep1", decision_sha256="d" * 64,
            condition_sha256="b" * 64, short_instrument="BTC-29NOV26-59000-P",
            long_instrument="BTC-29NOV26-57000-P", expiry_ms=1795939200000),
        phase=contracts.LifecyclePhase.TP_MANAGED, created_at_ms=1,
    )
    ep_other = contracts.EpisodeState(**{**ep_match.__dict__, "episode_id": "exec_OTHER"})
    assert policy.classify_p5_revoke_for_episode(deg_ok, ep_match) == ("EXIT", "AI_REVOKE")
    wrong_hash = contracts.P5DecisionContract(**{**deg_ok.__dict__, "revoke_condition_sha256": "e" * 64})
    assert policy.classify_p5_revoke_for_episode(wrong_hash, ep_match)[0] == "HALT_ENTRY_ONLY"
    assert policy.classify_p5_revoke_for_episode(deg_ok, ep_other) == ("HALT_ENTRY_ONLY", "P5_UNVERIFIED_REVOKE_HALT")


def test_row10_orphan_recovery_immutability_and_missing_auth_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wb, d_obj, arch, _dos, hand_dir, ep_dir, cond, clk, _sync_fn, hand_id, venue, st, coord, st_path = _setup_live_tp_spread(
        tmp_path, monkeypatch, tag="r10"
    )
    try:
        short_inst, long_inst = str(cond["short_instrument"]), str(cond["long_instrument"])
        es_ts = _es_fill_ts_from_status(st_path)
        exp_ms = int(cond["expiry_ms"])
        at_req = es_ts + 5 * MINUTE
        clk[0] = at_req
        _refresh_live_status(coord, venue, short_inst, long_inst, at_req)
        idx_untouched = _dense_index_path(expiry_ms=exp_ms, start_ms=es_ts, end_ms=at_req + review.MIN_DEBOUNCE_MS, base_price=60_400.0)
        rows = _make_series_rows(entry_ms=cond_entry_ms(ep_dir), timestamps=[es_ts + MINUTE, at_req - MINUTE], spots=[60_400.0, 60_200.0], short_strike=60_000.0)
        exported10 = _exported_payload(hand_dir, cond, rows)
        d_clk = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
        live_ctx = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=at_req)

        # Crash mid-call after reply.json was saved (pre-touch), simulating SIGKILL via SystemExit!
        def _crash_after_reply(messages, **kw):
            kw["on_response"]({"text": _make_revoke_reply(), "model": "deepseek-v4-pro", "http_status": 200})
            raise SystemExit(1)

        with monkeypatch.context() as mp:
            mp.setattr(tracking.review, "call_chat_llm", _crash_after_reply)
            q_fail = tracking.evaluate_hold_management(
                d_clk, hand_dir, exported10, archive_root=arch, index_path=idx_untouched,
                llm_config={"api_key": "k-r10", "model": "deepseek-v4-pro"},
                debounce_ms=0, cooldown_ms=0, real_execution_context=live_ctx, live_mode=True, exec_status_path=st_path,
            )
            assert q_fail["action"] == "QUEUED"
            clk[0] = at_req + review.MIN_DEBOUNCE_MS
            _refresh_live_status(coord, venue, short_inst, long_inst, clk[0])
            d_clk2 = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
            live_ctx2 = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=clk[0])
            with pytest.raises(SystemExit):
                tracking.evaluate_hold_management(
                    d_clk2, hand_dir, exported10, archive_root=arch, index_path=idx_untouched,
                    llm_config={"api_key": "k-r10", "model": "deepseek-v4-pro"},
                    debounce_ms=0, cooldown_ms=0, real_execution_context=live_ctx2, live_mode=True, exec_status_path=st_path,
                )
        auth_files = sorted((ep_dir / "review_calls").glob("rev_*/auth_context.json"))
        assert len(auth_files) == 1
        rev_id = auth_files[0].parent.name
        assert json.loads((ep_dir / "trigger_state.json").read_text(encoding="utf-8"))["inflight"] is True

        # Now spot CRASHES & touches 59_900 AFTER the request!
        # Orphan recovery MUST recover `rev_id` cleanly using frozen `auth_context.json` and DENY pre-touch,
        # while monitoring remains active for the new post-recovery SHORT_STRIKE_TOUCH trigger!
        at_rec = clk[0] + 60_000
        clk[0] = at_rec
        _refresh_live_status(coord, venue, short_inst, long_inst, at_rec)
        idx_later_touch = _dense_index_path(expiry_ms=exp_ms, start_ms=es_ts, end_ms=at_rec, base_price=60_400.0, overrides={((clk[0] - MINUTE) // MINUTE) * MINUTE: 59_900.0})
        rows_later = _make_series_rows(entry_ms=cond_entry_ms(ep_dir), timestamps=[es_ts + MINUTE, at_rec - MINUTE], spots=[60_400.0, 59_900.0], short_strike=60_000.0)
        d_rec = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
        live_ctx_rec = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=at_rec)
        with p5_e2e._sse_mock_server(lambda _i, _b: {"status": 200, "text": joint.HOLD_REPLY_TEXT, "finish_reason": "stop"}) as (llm_ep_rec, rec_calls):
            r_rec = tracking.evaluate_hold_management(
                d_rec, hand_dir, _exported_payload(hand_dir, cond, rows_later), archive_root=arch, index_path=idx_later_touch,
                llm_config={"api_key": "k-r10", "model": "deepseek-v4-pro", "endpoint": llm_ep_rec},
                debounce_ms=0, cooldown_ms=0, real_execution_context=live_ctx_rec, live_mode=True, exec_status_path=st_path,
            )
        assert r_rec["action"] == "REVIEWED" and r_rec["verdict"] == "HOLD" and len(rec_calls) == 1
        dec_rec = json.loads((ep_dir / "reviews" / rev_id / "decision.json").read_text(encoding="utf-8"))
        assert dec_rec["protocol_status"] == "DISCRETIONARY_REVOKE_UNVERIFIED"
        assert dec_rec["revoke_authorization"]["authorized"] is False
        assert "post_es_touch_not_observed_sufficient_coverage" in dec_rec["revoke_authorization"]["deny_reasons"]
        assert json.loads((ep_dir / "trigger_state.json").read_text(encoding="utf-8"))["revoked"] is False

        # Subcase B: missing auth_context.json on untouched recovery -> returns recovered_review_id without LLM call, preserves raw reply, denies authorization
        (ep_dir / "review_calls" / rev_id / "auth_context.json").unlink()
        shutil.rmtree(ep_dir / "reviews" / rev_id)
        tstate = json.loads((ep_dir / "trigger_state.json").read_text(encoding="utf-8"))
        tstate["inflight"] = True
        tstate["inflight_started_at_ms"] = json.loads((ep_dir / "review_calls" / rev_id / "dispatch.json").read_text(encoding="utf-8"))["started_at_ms"]
        (ep_dir / "trigger_state.json").write_text(json.dumps(tstate), encoding="utf-8")
        with monkeypatch.context() as mp:
            mp.setattr(tracking.review, "call_chat_llm", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should_recover_without_llm_call")))
            r_rec_b = tracking.evaluate_hold_management(
                d_rec, hand_dir, _exported_payload(hand_dir, cond, rows), archive_root=arch, index_path=idx_untouched,
                llm_config={"api_key": "k-r10", "model": "deepseek-v4-pro"},
                debounce_ms=0, cooldown_ms=0, real_execution_context=live_ctx_rec, live_mode=True, exec_status_path=st_path,
            )
        assert r_rec_b.get("recovered_review_id") == rev_id
        dec_miss = json.loads((ep_dir / "reviews" / rev_id / "decision.json").read_text(encoding="utf-8"))
        assert dec_miss["revoke_authorization"]["authorized"] is False
        assert "auth_context_unrecoverable_on_recovery" in dec_miss["revoke_authorization"]["deny_reasons"]
        assert json.loads((ep_dir / "trigger_state.json").read_text(encoding="utf-8"))["revoked"] is False
    finally:
        st.close()


# ---------------------------------------------------------------------------
# Row 11 + Supplementary Anti-Deadlock Suite
# ---------------------------------------------------------------------------

def test_row11_anti_deadlock_after_pretouch_budget_exhaustion_cooldown_and_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wb, d_obj, arch, _dos, hand_dir, ep_dir, cond, clk, _sync_fn, hand_id, venue, st, coord, st_path = _setup_live_tp_spread(
        tmp_path, monkeypatch, tag="r11_anti"
    )
    try:
        short_inst, long_inst = str(cond["short_instrument"]), str(cond["long_instrument"])
        es_ts = _es_fill_ts_from_status(st_path)
        exp_ms = int(cond["expiry_ms"])
        live_ctx = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=es_ts + MINUTE)
        ep_entry = cond_entry_ms(ep_dir)

        # 1) Pre-touch ordinary REVOKE #1 & #2 exhaust ordinary_review_count=2/2 + set 30m cooldown + fill dispatched_signatures!
        for step_idx, px in enumerate((60_240.0, 60_080.0), start=1):
            at_i = es_ts + (step_idx * 45) * MINUTE
            clk[0] = at_i
            _refresh_live_status(coord, venue, short_inst, long_inst, at_i)
            idx_i = _dense_index_path(expiry_ms=exp_ms, start_ms=es_ts, end_ms=at_i + review.MIN_DEBOUNCE_MS, base_price=60_450.0, overrides={((at_i - MINUTE) // MINUTE) * MINUTE: px})
            rows_i = _make_series_rows(
                entry_ms=ep_entry,
                timestamps=[es_ts + MINUTE, at_i - 2 * MINUTE, at_i - MINUTE],
                spots=[60_650.0, 60_450.0, px],
                short_strike=60_000.0,
            )
            exported_i = _exported_payload(hand_dir, cond, rows_i)
            d_i = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
            live_ctx_i = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=at_i)
            with p5_e2e._sse_mock_server(
                lambda _i, _b: {"status": 200, "text": _make_revoke_reply(), "finish_reason": "stop"}
            ) as (llm_ep, _calls):
                q_i = tracking.evaluate_hold_management(
                    d_i, hand_dir, exported_i, archive_root=arch, index_path=idx_i,
                    llm_config={"api_key": "k-ad", "model": "deepseek-v4-pro", "endpoint": llm_ep},
                    debounce_ms=0, cooldown_ms=30 * MINUTE, soft_budget=2,
                    real_execution_context=live_ctx_i, live_mode=True, exec_status_path=st_path,
                )
                assert q_i["action"] == "QUEUED"
                clk[0] = at_i + review.MIN_DEBOUNCE_MS
                _refresh_live_status(coord, venue, short_inst, long_inst, clk[0])
                d_i2 = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
                live_ctx_i2 = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=clk[0])
                res_i = tracking.evaluate_hold_management(
                    d_i2, hand_dir, exported_i, archive_root=arch, index_path=idx_i,
                    llm_config={"api_key": "k-ad", "model": "deepseek-v4-pro", "endpoint": llm_ep},
                    debounce_ms=0, cooldown_ms=30 * MINUTE, soft_budget=2,
                    real_execution_context=live_ctx_i2, live_mode=True, exec_status_path=st_path,
                )
            assert res_i["action"] == "REVIEWED" and res_i["protocol_status"] == "DISCRETIONARY_REVOKE_UNVERIFIED"

        tstate = json.loads((ep_dir / "trigger_state.json").read_text(encoding="utf-8"))
        assert tstate["revoked"] is False and tstate["ordinary_review_count"] == 2
        assert tstate.get("post_touch_ordinary_review_count", 0) == 0

        # 2) Pre-touch 3rd ordinary deterioration -> MUST defer under BUDGET_DEFERRED (even past cooldown)
        at_pre3 = clk[0] + 35 * MINUTE
        clk[0] = at_pre3
        _refresh_live_status(coord, venue, short_inst, long_inst, at_pre3)
        idx_pre3 = _dense_index_path(expiry_ms=exp_ms, start_ms=es_ts, end_ms=at_pre3 + review.MIN_DEBOUNCE_MS, base_price=60_450.0, overrides={((at_pre3 - MINUTE) // MINUTE) * MINUTE: 60_020.0})
        rows_pre3 = _make_series_rows(entry_ms=ep_entry, timestamps=[es_ts + MINUTE, at_pre3 - 2 * MINUTE, at_pre3 - MINUTE], spots=[60_650.0, 60_080.0, 60_020.0], short_strike=60_000.0)
        exported_pre3 = _exported_payload(hand_dir, cond, rows_pre3)
        d_pre3 = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
        live_ctx_pre3 = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=at_pre3)
        called_pre3 = {"n": 0}
        with p5_e2e._sse_mock_server(lambda _i, _b: called_pre3.__setitem__("n", called_pre3["n"] + 1) or {"status": 200, "text": joint.HOLD_REPLY_TEXT}) as (llm_ep3, _):
            _ = tracking.evaluate_hold_management(
                d_pre3, hand_dir, exported_pre3, archive_root=arch, index_path=idx_pre3,
                llm_config={"api_key": "k-ad", "model": "deepseek-v4-pro", "endpoint": llm_ep3},
                debounce_ms=0, cooldown_ms=30 * MINUTE, soft_budget=2,
                real_execution_context=live_ctx_pre3, live_mode=True, exec_status_path=st_path,
            )
            clk[0] = at_pre3 + review.MIN_DEBOUNCE_MS
            _refresh_live_status(coord, venue, short_inst, long_inst, clk[0])
            d_pre3b = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
            live_ctx_pre3b = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=clk[0])
            r_pre3 = tracking.evaluate_hold_management(
                d_pre3b, hand_dir, exported_pre3, archive_root=arch, index_path=idx_pre3,
                llm_config={"api_key": "k-ad", "model": "deepseek-v4-pro", "endpoint": llm_ep3},
                debounce_ms=0, cooldown_ms=30 * MINUTE, soft_budget=2,
                real_execution_context=live_ctx_pre3b, live_mode=True, exec_status_path=st_path,
            )
        assert r_pre3["action"] == "QUEUED" and called_pre3["n"] == 0
        assert (r_pre3.get("skip") or {}).get("reason") == "BUDGET_DEFERRED"

        # Verify directly that even WHILE IN active cooldown + exhausted ordinary budget + identical dispatched sigs, SHORT_STRIKE_TOUCH passes evaluate_review_gate!
        gate_touch = review.evaluate_review_gate(
            {**tstate, "cooldown_until_ms": clk[0] + 20 * MINUTE},
            [{"category": "A", "code": "SHORT_STRIKE_TOUCH", "signature": f"SHORT_STRIKE_TOUCH:{clk[0]}", "severity": 3, "observed_at_ms": clk[0]}],
            now_ms=clk[0], max_ordinary_reviews=2, post_touch_qualified=True,
        )
        assert gate_touch["allowed"] is True and gate_touch["priority_a_bypass"] is True

        # 3) Real EXACT touch (spot == 60_000) followed by slight bounce (60_200) -> SHORT_STRIKE_TOUCH breaks budget/debounce -> HOLD (post_touch_ordinary_review_count remains 0!)
        at_touch = clk[0] + 2 * MINUTE
        clk[0] = at_touch
        _refresh_live_status(coord, venue, short_inst, long_inst, at_touch)
        t_touch_min = ((at_touch - 2 * MINUTE) // MINUTE) * MINUTE
        idx_touch = _dense_index_path(expiry_ms=exp_ms, start_ms=es_ts, end_ms=at_touch, base_price=60_450.0, overrides={t_touch_min: 60_000.0})
        rows_touch = _make_series_rows(entry_ms=ep_entry, timestamps=[es_ts + MINUTE, t_touch_min, at_touch - MINUTE], spots=[60_650.0, 60_000.0, 60_200.0], short_strike=60_000.0)
        d_touch = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
        live_ctx_touch = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=at_touch)
        with p5_e2e._sse_mock_server(
            lambda _i, _b: {"status": 200, "text": joint.HOLD_REPLY_TEXT, "finish_reason": "stop"}
        ) as (llm_ep_t, touch_calls):
            r_touch = tracking.evaluate_hold_management(
                d_touch, hand_dir, _exported_payload(hand_dir, cond, rows_touch), archive_root=arch, index_path=idx_touch,
                llm_config={"api_key": "k-ad", "model": "deepseek-v4-pro", "endpoint": llm_ep_t},
                debounce_ms=10 * MINUTE, cooldown_ms=30 * MINUTE, soft_budget=2,
                real_execution_context=live_ctx_touch, live_mode=True, exec_status_path=st_path,
            )
        assert len(touch_calls) == 1 and r_touch["action"] == "REVIEWED" and r_touch["touch_status"] == "CONFIRMED_TOUCHED"

        state_after_touch = dossier.read(ep_dir / "trigger_state.json")
        assert state_after_touch["post_touch_dedup_reset"] and state_after_touch["post_touch_ordinary_review_count"] == 0
        with p5_e2e._sse_mock_server(lambda _i, _b: {"text": joint.HOLD_REPLY_TEXT}) as (endpoint, repeated):
            tracking.evaluate_hold_management(
                dossier.Dossiers(d_obj.root, clock=lambda: clk[0]), hand_dir,
                _exported_payload(hand_dir, cond, rows_touch), archive_root=arch, index_path=idx_touch,
                llm_config={"api_key": "k-ad", "model": "deepseek-v4-pro", "endpoint": endpoint},
                soft_budget=2, real_execution_context=live_ctx_touch, live_mode=True, exec_status_path=st_path)
        assert not repeated
        restored = dossier.read(ep_dir / "trigger_state.json")
        assert restored["dispatched_signatures"] == state_after_touch["dispatched_signatures"]
        assert restored["post_touch_dedup_reset"] and restored["post_touch_ordinary_review_count"] == 0

        # 4) Later post-touch ordinary deterioration (`near_zone` -> 60_040) after HOLD -> MUST NOT be blocked by pre-touch 2/2 budget OR dedup!
        at_post2 = at_touch + 35 * MINUTE
        clk[0] = at_post2
        _refresh_live_status(coord, venue, short_inst, long_inst, at_post2)
        idx_post2 = _dense_index_path(expiry_ms=exp_ms, start_ms=es_ts, end_ms=at_post2 + review.MIN_DEBOUNCE_MS, base_price=60_450.0, overrides={t_touch_min: 60_000.0, ((at_post2 - MINUTE) // MINUTE) * MINUTE: 60_040.0})
        rows_post2 = _make_series_rows(entry_ms=ep_entry, timestamps=[es_ts + MINUTE, t_touch_min, at_touch - MINUTE, at_post2 - 2 * MINUTE, at_post2 - MINUTE], spots=[60_650.0, 60_000.0, 60_200.0, 60_200.0, 60_040.0], short_strike=60_000.0)
        exported_post2 = _exported_payload(hand_dir, cond, rows_post2)
        d_post2 = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
        _seed_m1_intact(d_post2, ep_dir, at_post2)
        live_ctx_post2 = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=at_post2)
        with p5_e2e._sse_mock_server(
            lambda _i, _b: {"status": 200, "text": _make_revoke_reply(affected=["C1"], key_facts={"new_refs": ["E1", "E2"], "counter_refs": ["K1"]}), "finish_reason": "stop"}
        ) as (llm_ep_p2, post_calls):
            q_post2 = tracking.evaluate_hold_management(
                d_post2, hand_dir, exported_post2, archive_root=arch, index_path=idx_post2,
                llm_config={"api_key": "k-ad", "model": "deepseek-v4-pro", "endpoint": llm_ep_p2},
                debounce_ms=0, cooldown_ms=30 * MINUTE, soft_budget=2,
                real_execution_context=live_ctx_post2, live_mode=True, exec_status_path=st_path,
            )
            assert q_post2["action"] == "QUEUED"
            clk[0] = at_post2 + review.MIN_DEBOUNCE_MS
            _refresh_live_status(coord, venue, short_inst, long_inst, clk[0])
            d_post2b = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
            _seed_m1_intact(d_post2b, ep_dir, clk[0])
            live_ctx_post2b = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=clk[0])
            r_post2 = tracking.evaluate_hold_management(
                d_post2b, hand_dir, exported_post2, archive_root=arch, index_path=idx_post2,
                llm_config={"api_key": "k-ad", "model": "deepseek-v4-pro", "endpoint": llm_ep_p2},
                debounce_ms=0, cooldown_ms=30 * MINUTE, soft_budget=2,
                real_execution_context=live_ctx_post2b, live_mode=True, exec_status_path=st_path,
            )
        assert len(post_calls) == 1 and r_post2["protocol_status"] == "DISCRETIONARY_REVOKE"
        assert r_post2["revoke_authorization"]["authorized"] is True
        exec_p2._drive(coord, venue, short_inst, long_inst, n=10, dt_ms=1_500)
        assert st.get_latest_episode().phase == contracts.LifecyclePhase.CASHFLOW_SETTLED
    finally:
        st.close()


# ---------------------------------------------------------------------------
# Row 12: M1 Pre-Deploy 5-Branch Matrix + Historical Shadow Preservation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("pending_leg", "cancel_fill"), [("ES", "0"), ("ES", "0.1"), ("TP", "0.1"), ("TP", "0.2")])
def test_native_m1_fill_during_cancel_and_restart(tmp_path, monkeypatch, pending_leg, cancel_fill):
    # Keep the simulated ES unacknowledged by the matching engine until its cancellation.
    *_, hand, ep_dir, cond, clock, _sync, _hand_id, venue, st, coord, status = _setup_live_tp_spread(
        tmp_path, monkeypatch, tag="race", enter=pending_leg == "TP")
    short, long = cond["short_instrument"], cond["long_instrument"]
    adapter = coord.adapter
    if pending_leg == "ES":
        submit = adapter.submit_order

        def queue_es(**order):
            if ":ES:" in order["label"]:
                order.update(time_in_force="GTC", limit_price=D("0.045"))
            return submit(**order)

        monkeypatch.setattr(adapter, "submit_order", queue_es)
        exec_p2._drive(coord, venue, short, long)
    current = st.get_active_episode()
    assert any(c.purpose == pending_leg and c.status == contracts.CommandStatus.OPEN
               for c in st.get_commands(current.episode_id))
    first = dossier.read(ep_dir / "condition.json")["check_clock"]["first_at_ms"]
    clock[0] = max(venue.server_time_ms, first + MINUTE)
    venue.set_server_time(clock[0])
    writer = dossier.Dossiers(coord.dossier_root, clock=lambda: clock[0])
    event = joint._emit_native_m1(writer, ep_dir, clock[0])
    assert joint._emit_native_m1(writer, ep_dir, clock[0]) == event
    # Inflight review and damaged hand materials cannot delay the already published native check.
    (ep_dir / "trigger_state.json").write_text('{"inflight":true}', encoding="utf-8")
    (hand / "decision.json").write_text("{", encoding="utf-8")
    assert coord.has_fast_poll_trigger(current, {}, clock[0])
    if pending_leg == "TP":
        broken_revoke = dict(version="live_revoke_auth@1", authorized=True, dossier_id=current.dossier_id,
                             hand_id=hand.name, p5_episode_id=ep_dir.name, exec_episode_id=current.episode_id,
                             condition_sha256=event["body"]["mechanical_condition"]["condition_sha256"],
                             review_id="rev_bad", input_sha256="a" * 64, c_ids=["C1"],
                             auth_context_ref="reviews/rev_bad/auth_context.json", scope="POST_ES_POSITION",
                             path="POST_ES_DISCRETIONARY", es_fill_at_ms=current.created_at_ms,
                             touch_status="CONFIRMED_TOUCHED",
                             touch_witness={"price_usd": "NaN", "timestamp_ms": clock[0]})
        writer.event(ep_dir, "rev_bad", "AI_REVOKE",
                     dict(public_reply="Malformed touch evidence", review_id="rev_bad", input_sha256="a" * 64,
                          shadow_action="REVOKE_DISCRETIONARY", protocol_status="DISCRETIONARY_REVOKE",
                          discretionary_revoke_attribution="VERIFIED", revoke_authorization=broken_revoke))
    venue.inject_drop_next_cancel_ack(concurrent_fill_qty=D(cancel_fill),
                                      concurrent_fill_price=D("0.001"), cancel_succeeded_if_remaining=True)
    exec_p2._drive(coord, venue, short, long, n=1)
    try:
        state = st.get_episode(current.episode_id)
        assert state.entry_halt_reason == "M1_MECHANICAL"
        assert state.exit_latched is (pending_leg == "TP")
        assert not any(c.purpose == "RX" for c in st.get_commands(current.episode_id))
    finally:
        st.close()

    (ep_dir / "events" / (event["event_id"] + ".json")).unlink()
    reopened = store.ExecutionStore(status.parent / "exec.sqlite3")
    try:
        resumed = coord_mod.ExecutionCoordinator(mode="LIVE", env_tag="live", subaccount_id="sub-live-1",
                                                store=reopened, adapter=adapter, config=coord.config,
                                                status_path=status, dossier_root=coord.dossier_root)
        resumed.startup_init(now_ms=venue.server_time_ms)
        exec_p2._drive(resumed, venue, short, long, n=10, dt_ms=1500)
        final = reopened.get_episode(current.episode_id)
        cmds = reopened.get_commands(current.episode_id)
        rx = [c for c in cmds if c.purpose == "RX"]
        expected = D(cancel_fill) if pending_leg == "ES" else D("0.2") - D(cancel_fill)
        assert sum((c.filled_amount for c in rx), ZERO) == expected
        assert all(c.reduce_only for c in rx) and len(rx) == int(expected > 0)
        assert len([c for c in cmds if c.purpose == "ES"]) == 1
        assert final.cashflow_settled and final.short_liability_cleared and not venue.get_positions()
        reason = coord_mod.derive_actual_exit_reason(final, reopened.rebuild_episode_ledger(current.episode_id))
        if pending_leg == "ES" and expected == 0:
            assert not final.exit_latched and reason == "LONG_ONLY_ABORT_EXIT"
        elif expected == 0:
            assert final.exit_latch_reason == "M1_MECHANICAL" and reason == "TP_FILLED_EARLY_EXIT"
        else:
            assert final.exit_latch_reason == "M1_MECHANICAL" and reason == "M1_MECHANICAL_EXIT"
    finally:
        reopened.close()


def test_native_m1_rejects_unbound_cross_hand_historical_and_future_receipts(tmp_path, monkeypatch):
    *_, hand, ep_dir, cond, clock, _sync, _hid, venue, st, coord, _status = _setup_live_tp_spread(
        tmp_path, monkeypatch, tag="wrong")
    try:
        current = st.get_active_episode()
        clock[0] = max(venue.server_time_ms, dossier.read(ep_dir / "condition.json")["check_clock"]["first_at_ms"] + MINUTE)
        writer = dossier.Dossiers(coord.dossier_root, clock=lambda: clock[0])
        original = joint._emit_native_m1(writer, ep_dir, clock[0])
        path = ep_dir / "events" / (original["event_id"] + ".json")
        path.unlink()
        for patch in ({"hand_id": "another"}, {"p5_episode_id": "another"}, {"dossier_id": "another"},
                      {"condition_sha256": "f" * 64}, {"recorded_at_ms": clock[0] + 60_000},
                      {"recorded_at_ms": current.created_at_ms - 1}, {"bare": True}):
            ev = deepcopy(original)
            binding = ev["body"]["mechanical_condition"]
            if "recorded_at_ms" in patch:
                ev.update(patch)
            elif "bare" in patch:
                ev["body"] = {"result": {"status": "triggered"}}
            else:
                binding.update(patch)
                ev["event_id"] = dossier.identity("check", ev["observed_at_ms"], ev["body"]["path_used"],
                                                  ev["available_at_ms"], ev["body"]["result"], binding)
            invalid = path.with_name(ev["event_id"] + ".json")
            invalid.write_bytes(dossier.encode(ev))
            try:
                c = coord_mod.read_hand_p5_state(coord.dossier_root, dossier_id=current.dossier_id,
                                                 hand_id=hand.name, p5_episode_id=ep_dir.name)
                assert not policy.mechanical_condition_active(current, c, clock[0])
                venue.set_server_time(clock[0])
                coord.run_tick(now_ms=clock[0])
                assert not st.get_episode(current.episode_id).exit_latched
            finally:
                invalid.unlink()
        assert [c.purpose for c in st.get_commands(current.episode_id)] == ["EP", "ES", "TP"]
    finally:
        st.close()


@pytest.mark.parametrize("binding", ["during_lock", "before_lock", "before_decision"])
def test_pre_entry_revoke_recovery_keeps_original_scope_and_checks_age(tmp_path, monkeypatch, binding):
    from contextlib import contextmanager

    requested = 600_000
    review_id = "rev_pre_recovery"
    episode = tmp_path / "dossiers" / "d1" / "episodes" / "ep1"
    event_path = episode / "events" / (dossier.identity("ai_rev", review_id) + ".json")
    origin = {"dossier_id": "d1", "hand_id": "hand_1", "condition_sha256": "b" * 64}
    original_id = "exec_same_hand" if binding == "before_decision" else None
    auth = {
        **origin, "review_id": review_id, "p5_episode_id": episode.name, "exec_episode_id": original_id,
        "authorized": True, "scope": "PRE_ES_ENTRY", "version": "live_revoke_auth@1",
        "path": "PRE_ES_ENTRY", "c_ids": ["C1"],
        "auth_context_ref": f"reviews/{review_id}/auth_context.json",
        "input_sha256": "a" * 64, "requested_at_ms": requested, "evidence_cutoff_ms": requested,
    }
    context_file = episode / auth["auth_context_ref"]
    context_file.parent.mkdir(parents=True)
    context_file.write_bytes(dossier.encode({
        **auth, "schema": "live_auth_context@1", "live_gate_enforced": True, "recovery_valid": True,
        "position_scope": "PRE_ES_CONFIRMED" if original_id else "PRE_ENTRY_NO_ES", "short_instrument": "short",
    }))
    decision = {
        "review_id": review_id, "verdict": "REVOKE", "revoke_authorization": auth,
        "public_reply": "Deterministic PRE_ES_ENTRY receipt", "input_sha256": auth["input_sha256"],
        "protocol_status": "DISCRETIONARY_REVOKE", "shadow_action": "REVOKE_DISCRETIONARY",
        "discretionary_revoke_attribution": "VERIFIED",
        "requested_at_ms": requested, "decided_at_ms": requested + 10_000,
    }
    decision_file = context_file.with_name("decision.json")
    decision_file.write_bytes(dossier.encode(decision))
    clock = [requested + 179_000]
    d = dossier.Dossiers(tmp_path, clock=lambda: clock[0])
    frozen = {"contract": {"expiry_ms": 1_200_000, "short_instrument": "short"}}
    (episode / "condition.json").write_bytes(dossier.encode({"entry_at_ms": requested - 1000}))
    current = {"position_scope": "PRE_ES_INFLIGHT", "exec_episode_id": "exec_same_hand"}
    scope = {"position_scope": "PRE_ENTRY_NO_ES", "exec_episode_id": None}
    if binding == "before_lock":
        scope = dict(current)
    elif original_id:
        scope = {"position_scope": "PRE_ES_CONFIRMED", "exec_episode_id": original_id}
    monkeypatch.setattr(tracking, "_resolve_real_exec_scope_and_es_anchor", lambda *_a, **_kw: current)

    @contextmanager
    def delayed_writer(_d):
        clock[0] = requested + 181_000
        yield

    if original_id is None:
        with monkeypatch.context() as patch:
            patch.setattr(tracking, "_short_writer", delayed_writer)
            assert not tracking._recover_live_revoke_event(d, episode, decision, scope, frozen, origin, None)
        assert not event_path.exists()

    clock[0] = requested + 179_000
    current["position_scope"] = "POST_ES_POSITION"
    assert not tracking._recover_live_revoke_event(d, episode, decision, scope, frozen, origin, None)
    assert not event_path.exists()

    current["position_scope"] = "PRE_ES_INFLIGHT"
    assert tracking._is_active_position_revoke(
        decision, post_es=False, live_gate_enforced=True, episode=episode, origin=origin, scope=scope, now_ms=clock[0])
    assert tracking._recover_live_revoke_event(d, episode, decision, scope, frozen, origin, None)
    event = dossier.read(event_path)
    assert event["body"]["revoke_authorization"] == auth
    assert coord_mod._authorize_revoke_event_for_hand(
        event, **origin, p5_episode_id=episode.name, cond_triggered=False,
    )[:4] == (True, "REVOKE_PRE_ES_ENTRY", "PRE_ES_ENTRY", original_id)
    before = event_path.read_bytes()
    assert tracking._recover_live_revoke_event(d, episode, decision, scope, frozen, origin, None)
    assert event_path.read_bytes() == before
    assert dossier.read(decision_file) == decision


@pytest.mark.parametrize("reply", [joint.HOLD_REPLY_TEXT, joint.HOLD_UNKNOWN_REPLY_TEXT,
                                   _make_revoke_reply(affected=["C1"], key_facts={"new_refs": ["E1", "E2"], "counter_refs": ["K1"]})],
                         ids=["hold", "unknown", "revoke"])
def test_m1_check_process_runs_while_review_blocks(tmp_path, monkeypatch, reply):
    _, d, arch, dos, hand, episode, cond, clock, _, hand_id, venue, st, coord, status = _setup_live_tp_spread(
        tmp_path, monkeypatch, tag="split")
    try:
        short, long = cond["short_instrument"], cond["long_instrument"]
        es_ts = _es_fill_ts_from_status(status)
        at_review = es_ts + 6 * MINUTE
        clock[0] = at_review
        _refresh_live_status(coord, venue, short, long, at_review)
        frozen = dossier.read(episode / "condition.json")
        first = frozen["check_clock"]["first_at_ms"]
        interval = frozen["check_clock"]["interval_ms"]
        tick = first + ((at_review - first) // interval + 1) * interval
        touch = (es_ts // MINUTE + 2) * MINUTE
        idx = _dense_index_path(expiry_ms=cond["expiry_ms"], start_ms=frozen["entry_at_ms"], end_ms=at_review,
                                base_price=60_350.0, overrides={touch: 60_000.0})
        rows = _make_series_rows(entry_ms=frozen["entry_at_ms"], timestamps=[touch, at_review - MINUTE],
                                 spots=[60_000.0, 60_350.0])
        calls = []
        entry = st.get_active_episode()
        (hand / "tracking" / "terminal.json").write_bytes(dossier.encode({"export_id": "track_shadow"}))
        d.event(episode, "shadow_exit_before_live", "SHADOW_EXITED", {})
        subprocess_check = """
import json, os, sys
from tools import astra_player_tracking_v13 as tracking
root, archive, exec_status, at, index = json.load(sys.stdin)
os.environ.pop('ASTRA_PLAYER_EXECUTION_MODE', None)
assert not tracking._is_live_production_mode(exec_status, now_ms=at)
native_dossiers = tracking.dossier.Dossiers
tracking.dossier.Dossiers = lambda root: native_dossiers(root, clock=lambda: at)
tracking._merge_index_points = lambda *_: index
tracking.local_service = lambda *_: (_ for _ in ()).throw(AssertionError('checker called workbench'))
tracking.review.call_chat_llm = lambda *_a, **_k: (_ for _ in ()).throw(AssertionError('checker called LLM'))
tracking.main(['check-open', '--root', root, '--archive', archive, '--exec-status-path', exec_status])
"""
        def blocked_review(*args, **kwargs):
            calls.append(1)
            clock[0] = tick + MINUTE
            index = _dense_index_path(expiry_ms=cond["expiry_ms"], start_ms=frozen["entry_at_ms"],
                                      end_ms=tick, base_price=60_350.0, overrides={tick: 59_500.0})
            last_status = json.loads(status.read_text(encoding="utf-8"))
            last_status["stale"] = True
            stale_status = tmp_path / "unavailable_live_status.json"
            if reply == joint.HOLD_REPLY_TEXT:
                stale_status.write_text(json.dumps(last_status), encoding="utf-8")
            payload = json.dumps([str(dos), str(arch), str(stale_status), clock[0], index])
            # Deliberately hold the review/deal process lock across the real checker subprocess.
            with dossier.writer(d.root):
                for expected in (1, 0):
                    checked = subprocess.run([sys.executable, "-B", "-c", subprocess_check],
                                             input=payload, text=True, encoding="utf-8", capture_output=True,
                                             cwd=ROOT, timeout=15, check=False)
                    assert checked.returncode == 0, checked.stderr
                    triggered = [e for row in json.loads(checked.stdout) for e in row["checks"]
                                 if e["kind"] == "CONDITION_TRIGGERED"]
                    assert len(triggered) == expected
                    if expected:
                        assert triggered[0]["observed_at_ms"] == tick
                _refresh_live_status(coord, venue, short, long, clock[0])
                assert st.get_episode(entry.episode_id).exit_latch_reason == "M1_MECHANICAL"
            return {"text": reply, "http_status": 200}

        monkeypatch.setattr(tracking.review, "call_chat_llm", blocked_review)
        result = tracking.evaluate_hold_management(
            dossier.Dossiers(d.root, clock=lambda: clock[0]), hand, _exported_payload(hand, cond, rows),
            archive_root=arch, index_path=idx, llm_config={"api_key": "mock", "model": "deepseek-v4-pro"},
            real_execution_context=tracking._resolve_live_execution_context_for_hand(status, hand_id, now_ms=at_review),
            exec_status_path=status, live_mode=True)
        assert result["action"] == "REVIEWED" and len(calls) == 1, result
        exec_p2._drive(coord, venue, short, long, n=8, dt_ms=1500)
        final = st.get_episode(entry.episode_id)
        assert final.cashflow_settled and final.exit_latch_reason == "M1_MECHANICAL"
        assert [c.purpose for c in st.get_commands(entry.episode_id)] == ["EP", "ES", "TP", "RX", "LX"]
    finally:
        st.close()


def test_row12_m1_all_five_branches_and_historical_shadow_compat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Check baseline M1 policy on all 5 branches when CONDITION_TRIGGERED occurs on TP_MANAGED
    for branch in ("REVOKE", "HOLD", "UNKNOWN", "FAILED", "TIMEOUT"):
        wb, d_obj, arch, _dos, hand_dir, ep_dir, cond, clk, _sync_fn, hand_id, venue, st, coord, st_path = _setup_live_tp_spread(
            tmp_path, monkeypatch, tag=f"m1_{branch}"
        )
        try:
            short_inst, long_inst = str(cond["short_instrument"]), str(cond["long_instrument"])
            es_ts = _es_fill_ts_from_status(st_path)
            exp_ms = int(cond["expiry_ms"])
            at_m1 = es_ts + 5 * MINUTE
            clk[0] = at_m1
            venue.advance_time(at_m1 - venue.server_time_ms)
            _refresh_live_status(coord, venue, short_inst, long_inst, at_m1)
            d_clk = dossier.Dossiers(d_obj.root, clock=lambda: clk[0])
            joint._emit_native_m1(d_clk, ep_dir, at_m1)
            assert coord.has_fast_poll_trigger(st.get_active_episode(), {}, at_m1)
            idx_m1 = _dense_index_path(expiry_ms=exp_ms, start_ms=es_ts, end_ms=at_m1, base_price=59_500.0)
            rows_m1 = _make_series_rows(entry_ms=cond_entry_ms(ep_dir), timestamps=[es_ts + MINUTE, at_m1 - MINUTE], spots=[60_200.0, 59_500.0], short_strike=60_000.0)
            live_ctx = tracking._resolve_live_execution_context_for_hand(st_path, hand_id, now_ms=at_m1)

            if branch in {"REVOKE", "HOLD", "UNKNOWN"}:
                if branch == "REVOKE":
                    # Notice: M1 mechanical REVOKE uses list key_facts & M1 only — MUST NOT be blocked by discretionary gate!
                    txt = joint.REVOKE_REPLY_TEXT
                elif branch == "HOLD":
                    txt = joint.HOLD_REPLY_TEXT
                else:
                    txt = joint.HOLD_UNKNOWN_REPLY_TEXT
                with p5_e2e._sse_mock_server(lambda _i, _b: {"status": 200, "text": txt, "finish_reason": "stop"}) as (llm_ep, _):
                    hr = tracking.evaluate_hold_management(
                        d_clk, hand_dir, _exported_payload(hand_dir, cond, rows_m1), archive_root=arch, index_path=idx_m1,
                        llm_config={"api_key": "k-m1", "model": "deepseek-v4-pro", "endpoint": llm_ep},
                        debounce_ms=0, cooldown_ms=0, real_execution_context=live_ctx, live_mode=True, exec_status_path=st_path,
                    )
            else:
                def _err_llm(messages, **kw):
                    raise TimeoutError("llm_timeout") if branch == "TIMEOUT" else RuntimeError("llm_500")
                with monkeypatch.context() as mp:
                    mp.setattr(tracking.review, "call_chat_llm", _err_llm)
                    hr = tracking.evaluate_hold_management(
                        d_clk, hand_dir, _exported_payload(hand_dir, cond, rows_m1), archive_root=arch, index_path=idx_m1,
                        llm_config={"api_key": "k-m1", "model": "deepseek-v4-pro"},
                        debounce_ms=0, cooldown_ms=0, real_execution_context=live_ctx, live_mode=True, exec_status_path=st_path,
                    )

            exec_p2._drive(coord, venue, short_inst, long_inst, n=8, dt_ms=1_500)
            ep_res = st.get_latest_episode()
            assert ep_res is not None
            if branch == "REVOKE":
                assert hr["shadow_action"] == "REVOKE_ALIGNED"
                auth = hr["revoke_authorization"]
                assert auth["authorized"] and auth["scope"] == "MECHANICAL_M1"
                event_path = ep_dir / "events" / (dossier.identity("ai_rev", hr["review_id"]) + ".json")
                event_path.unlink()
                link = dossier.read(hand_dir / "tracking" / "link.json")
                frozen = dossier.read(ep_dir / "condition.json")
                decision = dossier.read(ep_dir / "reviews" / hr["review_id"] / "decision.json")
                pub = json.loads(st_path.read_text(encoding="utf-8"))
                # The coordinator has settled the execution, but Player has yet to archive it.
                pub["active_episode"] = {
                    "hand_id": hand_id, "episode_id": ep_res.episode_id, "cashflow_settled": True,
                }
                pub["generated_at_ms"] = at_m1
                st_path.write_text(json.dumps(pub), encoding="utf-8")
                scope = tracking._resolve_real_exec_scope_and_es_anchor(
                    st_path, real_execution_context=None, dossier_id=link["origin"]["dossier_id"],
                    hand_id=hand_id, p5_episode_id=ep_dir.name, short_instrument=short_inst,
                    now_ms=at_m1, cutoff_ms=at_m1, live_gate_enforced=True,
                )
                assert scope["position_scope"] == "LIVE_UNKNOWN_SCOPE"
                assert scope["exec_episode_id"] == auth["exec_episode_id"] == ep_res.episode_id
                assert not tracking._recover_live_revoke_event(
                    d_clk, ep_dir, decision, scope, frozen, link["origin"], st_path)
                assert not event_path.exists()
            elif branch == "HOLD":
                assert hr["protocol_status"] == "CONFLICT_WITH_FROZEN_INVALIDATION"
            elif branch == "UNKNOWN":
                assert hr["shadow_action"] == "HOLD_UNKNOWN_OBSERVE"
            else:
                assert hr["action"] == "FAILED"
            assert ep_res.entry_halted and ep_res.exit_latched and ep_res.exit_latch_reason == "M1_MECHANICAL"
            assert ep_res.phase == contracts.LifecyclePhase.CASHFLOW_SETTLED
            cmds = st.get_commands(ep_res.episode_id)
            assert [c.purpose for c in cmds] == ["EP", "ES", "TP", "RX", "LX"]
            assert cmds[2].status == contracts.CommandStatus.CANCELLED and cmds[3].reduce_only
            assert not venue.get_positions()
            assert coord_mod.derive_actual_exit_reason(ep_res, st.rebuild_episode_ledger(ep_res.episode_id)) == "M1_MECHANICAL_EXIT"
        finally:
            st.close()

    # Historical shadow dossier read compatibility (`execution_allowed=False, live_mode=False`) remains intact
    monkeypatch.setenv("ASTRA_PLAYER_EXECUTION_MODE", "SHADOW_ONLY")
    assert tracking._is_live_gate_enforced(False, None, exec_status_path=None) is False
