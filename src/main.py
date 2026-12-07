from __future__ import annotations

import logging
import math
import shutil
import signal
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional, Sequence

import pandas as pd

from src.auditing.outcome_resolver import resolve_single_target_horizon
from src.auditing.virtual_auditor import VirtualAuditor
from src.backtest.ablation_and_dsr import compute_cvar_99
from src.core.binance_client import (
    BinanceAPIError,
    ExchangeInfoCache,
    MonotonicClock,
    PublicBinanceClient,
    SignedBinanceClient,
    build_clients,
)
from src.core.config import (
    AnalystConfig,
    BinanceEnv,
    FORBIDDEN_EXECUTION_SYMBOLS,
    RunMode,
    RuntimeSettings,
    StrategiesConfig,
    load_config,
)
from src.core.database import CandleRow, CycleHealth, Database
from src.core.healthcheck import ping_healthcheck
from src.core.offsite_backup import upload_backup_via_telegram
from src.data.candle_collector import CandleCollector, align_4h_to_1h, align_btc_context, load_frame
from src.execution.executor_protocol import ExecutionReport, ExecutionRequest, NoOpExecutor
from src.execution.paper_executor import PaperExecutor
from src.features.feature_store import FeatureRequest, FeatureStore
from src.features.ml_judge import (
    MLJudge,
    compute_expected_calibration_error,
    extract_stationary_features,
)

if TYPE_CHECKING:
    from src.core.state_reconciler import StateReconciler
    from src.execution.oco_order_manager import OcoOrderManager
from src.notifications.telegram import (
    HttpTelegramTransport,
    TelegramOutbox,
    format_kill_switch_alert,
    format_radar_signal_alert,
    format_trade_entry_alert,
)
from src.radar.confluence_scorer import RadarSignal, score_and_build_signal
from src.radar.orderbook_inspector import OrderbookInspector
from src.radar.structure_ema import Layer123Score, score_layers_1_to_3
from src.regimes.regime_detector import MarketRegime, RegimeDetector
from src.risk.position_sizer import PositionSizer, SignalGrade
from src.risk.profit_splitter import ProfitSplitter
from src.risk.shadow_manager import ShadowManager
from src.strategies.bull_trend_pullback import BullTrendPullbackStrategy

logger = logging.getLogger("quant_orchestrator")
ONE_HOUR_MS = 3_600_000
ONE_DAY_MS = 86_400_000
ONE_WEEK_MS = 7 * ONE_DAY_MS
_LIVE_MODES = (RunMode.LIVE_CHAMELEON_PHASE_1, RunMode.LIVE_CHAMELEON_PHASE_2)


@dataclass(frozen=True, slots=True)
class CycleReport:
    cycle_close_time_ms: int
    mode: RunMode
    maintenance_blocked: bool
    emergency_halted: bool
    chameleon_executed: bool
    chameleon_symbol: Optional[str]
    radar_signals_emitted: int
    radar_signals_resolved: int
    backup_created: Optional[Path]
    unhandled_errors: int


class QuantOrchestrator:
    """Single-loop orchestrator unifying Chameleon v6 execution and Radar v1.1 (C2-9)."""

    def __init__(
        self,
        *,
        settings: RuntimeSettings,
        strategies_cfg: StrategiesConfig,
        analyst_cfg: AnalystConfig,
        db: Database,
        public_client: PublicBinanceClient,
        signed_client: SignedBinanceClient | None,
        clock: MonotonicClock,
        exchange_cache: ExchangeInfoCache,
        outbox: TelegramOutbox,
        collector: CandleCollector | None = None,
        orderbook_inspector: OrderbookInspector | None = None,
        ml_judge: MLJudge | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        disk_usage_fn: Callable[[Path], Any] = shutil.disk_usage,
    ) -> None:
        self.settings = settings
        self.strategies_cfg = strategies_cfg
        self.analyst_cfg = analyst_cfg
        self.db = db
        self.public_client = public_client
        self.signed_client = signed_client
        self.clock = clock
        self.exchange_cache = exchange_cache
        self.outbox = outbox
        self._sleep = sleep_fn
        self._disk_usage = disk_usage_fn

        self.collector = collector or CandleCollector(
            client=public_client,
            db=db,
            clock=clock,
            fetch_delay_s=strategies_cfg.execution_and_resilience.candle_close_fetch_delay_seconds,
            max_retries=strategies_cfg.execution_and_resilience.candle_fetch_max_retries,
            sleep=sleep_fn,
        )
        self.regime_detector = RegimeDetector(strategies_cfg.regimes_and_strategies.regime_thresholds_4h)
        self.strategy = BullTrendPullbackStrategy.from_config(
            strategies_cfg.regimes_and_strategies.bull_trend_pullback
        )
        self.feature_store = FeatureStore(
            [self.regime_detector, self.strategy],
            extra_requests=(
                FeatureRequest("ema", analyst_cfg.layer_1_structure_ema.ema_fast, "1h"),
                FeatureRequest("ema", analyst_cfg.layer_1_structure_ema.ema_mid, "1h"),
                FeatureRequest("ema", analyst_cfg.layer_1_structure_ema.ema_slow, "1h"),
                FeatureRequest("chop", analyst_cfg.layer_1_structure_ema.chop_period, "1h"),
                FeatureRequest("rvol", analyst_cfg.layer_3_volume_and_order_flow.rvol_lookback, "1h"),
                FeatureRequest("tbr", 1, "1h"),
                FeatureRequest("sweep", analyst_cfg.layer_2_price_action.liquidity_sweep_lookback_candles, "1h"),
            ),
        )
        self.shadow_manager = ShadowManager(
            strategies_cfg.drawdown_and_shadow_protection,
            strategies_cfg.portfolio,
            db=db,
        )
        if ml_judge is not None:
            self.ml_judge = ml_judge
        elif settings.ml_judge_artifact_path is not None:
            self.ml_judge = MLJudge.from_artifact(
                settings.ml_judge_artifact_path,
                strategies_cfg.ml_judge_and_validation,
                strategies_cfg.position_sizing,
            )
            logger.info(
                "Loaded calibrated MLJudge artifact from %s (ECE=%.4f, q33=%.4f, q70=%.4f)",
                settings.ml_judge_artifact_path,
                self.ml_judge.ece_out_of_sample,
                self.ml_judge.net_r_q33_threshold,
                self.ml_judge.net_r_q70_threshold,
            )
        else:
            self.ml_judge = MLJudge(
                strategies_cfg.ml_judge_and_validation,
                strategies_cfg.position_sizing,
            )

        phase2_ml_filter_active = bool(
            settings.mode == RunMode.LIVE_CHAMELEON_PHASE_2
            and strategies_cfg.ml_judge_and_validation.use_ml_filter
            and self.ml_judge.ece_out_of_sample <= strategies_cfg.ml_judge_and_validation.max_allowed_ece
        )
        self.position_sizer = PositionSizer(
            strategies_cfg.position_sizing,
            strategies_cfg.portfolio,
            use_ml_filter=phase2_ml_filter_active,
        )
        self.virtual_auditor = VirtualAuditor(db)
        self.orderbook_inspector = orderbook_inspector or OrderbookInspector(
            analyst_cfg.layer_4_orderbook_live,
            sleep_fn=sleep_fn,
        )

        # Executors by RunMode
        self.noop_executor = NoOpExecutor()
        self.paper_executor = PaperExecutor(
            db=db,
            public_client=public_client,
            sizing_cfg=strategies_cfg.position_sizing,
            shadow_manager=self.shadow_manager,
        )
        self.oco_manager: OcoOrderManager | None = None
        self.reconciler: StateReconciler | None = None
        self.profit_splitter: ProfitSplitter | None = None
        if settings.mode in _LIVE_MODES and signed_client is not None:
            from src.core.state_reconciler import StateReconciler as _StateReconciler
            from src.execution.oco_order_manager import OcoOrderManager as _OcoOrderManager

            self.oco_manager = _OcoOrderManager(
                db=db,
                signed_client=signed_client,
                resilience_cfg=strategies_cfg.execution_and_resilience,
                environment=settings.binance_env,
                alert_callback=lambda kind, text: self.outbox.enqueue(
                    kind,
                    text,
                    now_ms=self.clock.server_now_ms(),
                ),
                shadow_manager=self.shadow_manager,
                sleep_fn=sleep_fn,
            )
            self.reconciler = _StateReconciler(
                db=db,
                signed_client=signed_client,
                oco_manager=self.oco_manager,
                execution_universe=[
                    s for s in strategies_cfg.universe.symbols if s not in FORBIDDEN_EXECUTION_SYMBOLS
                ],
                filters_provider=exchange_cache.get,
                shadow_manager=self.shadow_manager,
            )
            self.profit_splitter = ProfitSplitter(
                strategies_cfg.profit_splitter,
                db=db,
                signed_client=signed_client,
            )

        self._last_clock_sync_ms: int = 0
        self._last_backup_day_utc: int = -1
        self._last_emitted_radar_signals: dict[str, str] = {}

    @property
    def _is_live_mode(self) -> bool:
        return self.settings.mode in _LIVE_MODES

    def _process_newly_closed_live_trades(self, now_ms: int) -> int:
        """
        Idempotently process newly closed LIVE trades (B7):
        1. Runs ShadowManager.evaluate_phase_downgrade() over the trailing 30 live trades + ECE_30;
        2. In Phase 2 with profit_splitter.enabled, invokes ProfitSplitter.on_trade_closed()
           at most once per trade_id (guarded by `last_post_close_processed_trade_id`).
        """
        if not self._is_live_mode:
            return 0
        raw_last = self.db.get_state("last_post_close_processed_trade_id")
        try:
            last_id = int(raw_last) if raw_last is not None else 0
        except ValueError:
            last_id = 0

        env_val = self.settings.binance_env.value
        with self.db.read() as conn:
            new_rows = conn.execute(
                """
                SELECT trade_id, realized_r, ml_p_cal_silent
                FROM trades
                WHERE environment = ? AND status = 'CLOSED' AND trade_id > ?
                ORDER BY trade_id ASC
                """,
                (env_val, last_id),
            ).fetchall()

        if not new_rows:
            return 0

        processed = 0
        prev_downgraded = self.db.get_state("conviction_downgraded") == "1"

        for r in new_rows:
            tid = int(r["trade_id"])

            # 1. Rolling 30-trade auto-downgrade evaluation (Roadmap §5.1)
            with self.db.read() as conn:
                tail_rows = conn.execute(
                    """
                    SELECT realized_r, ml_p_cal_silent
                    FROM trades
                    WHERE environment = ? AND status = 'CLOSED' AND trade_id <= ?
                      AND realized_r IS NOT NULL
                    ORDER BY trade_id DESC
                    LIMIT 30
                    """,
                    (env_val, tid),
                ).fetchall()
            tail_rows = list(reversed(tail_rows))
            r_30 = [float(tr["realized_r"]) for tr in tail_rows]
            probs_30: list[float] = []
            outcomes_30: list[int] = []
            for tr in tail_rows:
                if tr["ml_p_cal_silent"] is not None:
                    probs_30.append(float(tr["ml_p_cal_silent"]))
                    outcomes_30.append(1 if float(tr["realized_r"]) > 0.0 else 0)
            ece_30 = (
                compute_expected_calibration_error(probs_30, outcomes_30, n_bins=10)
                if len(probs_30) >= 30
                else None
            )
            conv_down, _ = self.shadow_manager.evaluate_phase_downgrade(
                recent_live_r_30=r_30,
                recent_ece_30=ece_30,
            )
            if conv_down and not prev_downgraded:
                mean_30 = (sum(r_30) / len(r_30)) if r_30 else 0.0
                ece_txt = f"{ece_30:.4f}" if ece_30 is not None else "N/A"
                self.outbox.enqueue(
                    "PHASE_DOWNGRADE",
                    (
                        f"⚠️ Auto-Downgrade Fase 2 -> Fase 1 acionado ({self.settings.mode.value}): "
                        f"mean(R_30)={mean_30:+.3f}R, ECE_30={ece_txt}. "
                        "Alocação extra Nota A+ desarmada (risco base restaurado)."
                    ),
                    now_ms=now_ms,
                )
            prev_downgraded = conv_down

            # 2. Idempotent ProfitSplitter (Phase 2 only, when enabled)
            if (
                self.settings.mode == RunMode.LIVE_CHAMELEON_PHASE_2
                and self.profit_splitter is not None
                and self.strategies_cfg.profit_splitter.enabled
                and self._has_open_live_trade() is None
            ):
                try:
                    _free_u, eq_after, bnb_u = self._get_live_balances()
                    prev_eq_str = self.db.get_state("current_equity_usdt")
                    eq_before = Decimal(prev_eq_str) if prev_eq_str else eq_after
                    def_check = self.shadow_manager.evaluate_defense(
                        current_equity_usdt=eq_after,
                        bnb_free_usdt_equiv=bnb_u,
                        trades_last_24h=self._count_trades_last_24h(now_ms),
                    )
                    split_res = self.profit_splitter.on_trade_closed(
                        equity_before_usdt=eq_before,
                        equity_after_usdt=eq_after,
                        cppi_drawdown_active=def_check.cppi_active,
                    )
                    if split_res.transferred_to_funding_usdt > Decimal("0"):
                        self.outbox.enqueue(
                            "PROFIT_SPLIT",
                            (
                                f"🏦 Cofre de Lucros MAIN_FUNDING ({self.settings.mode.value}): "
                                f"transferidos {split_res.transferred_to_funding_usdt:.2f} USDT "
                                f"(tranId={split_res.transfer_tx_id}, HWM={split_res.new_hwm_usdt:.2f} USDT)."
                            ),
                            now_ms=now_ms,
                        )
                except Exception as exc:
                    logger.warning("ProfitSplitter processing failed for trade #%s: %s", tid, exc)

            if self.settings.mode == RunMode.LIVE_CHAMELEON_PHASE_2:
                prev_cnt = int(self.db.get_state("phase2_closed_trades_count") or "0")
                self.db.set_state("phase2_closed_trades_count", str(prev_cnt + 1))

            self.db.set_state("last_post_close_processed_trade_id", str(tid))
            processed += 1

        return processed

    def _compute_phase2_sizing_guards(
        self,
        *,
        conviction_downgraded: bool,
    ) -> tuple[Optional[float], int]:
        """
        Compute (portfolio_cvar99_loss_pct, phase2b_graduation_stage) for Phase 2 sizing (B7):
        - Empirical CVaR 99% from realized live trade equity returns (when >= 10 closed trades);
        - Stage 1 (<= 1.5% on A+) until >= 30 Phase 2 closed trades maintain mean(R_30) > +0.15R
          without auto-downgrade, then Stage 2 (<= 2.0%).
        """
        env_val = self.settings.binance_env.value
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT realized_r, risk_pct
                FROM trades
                WHERE environment = ? AND status = 'CLOSED' AND realized_r IS NOT NULL
                ORDER BY trade_id ASC
                """,
                (env_val,),
            ).fetchall()

        cvar99_loss_pct: Optional[float] = None
        if len(rows) >= 10:
            eq_returns = [float(r["realized_r"]) * float(r["risk_pct"]) for r in rows]
            cvar_val = compute_cvar_99(eq_returns)
            cvar99_loss_pct = abs(min(0.0, float(cvar_val)))

        if conviction_downgraded:
            return cvar99_loss_pct, 1

        p2_count = int(self.db.get_state("phase2_closed_trades_count") or "0")
        if p2_count >= 30 and len(rows) >= 30:
            last_30_r = [float(r["realized_r"]) for r in rows[-30:]]
            if (sum(last_30_r) / len(last_30_r)) > 0.15:
                return cvar99_loss_pct, 2
        return cvar99_loss_pct, 1

    def _all_universe_symbols(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                list(self.strategies_cfg.universe.symbols)
                + list(self.analyst_cfg.scanner_universe.symbols)
                + ["BNBUSDT"]
            )
        )

    def boot_reconcile(self, *, enqueue_startup_alert: bool = True) -> None:
        """Run startup clock sync, exchangeInfo refresh, initial backfill, and StateReconciler."""
        self.clock.sync(self.public_client.get_server_time_ms)
        now_ms = self.clock.server_now_ms()
        self._last_clock_sync_ms = now_ms
        self.exchange_cache.refresh_if_stale(now_ms)

        # Ensure minimum historical candles exist on fresh DB boot so 4h regime & EMA 200 work immediately
        all_syms = self._all_universe_symbols()
        need_1h: list[str] = []
        need_4h: list[str] = []
        with self.db.read() as conn:
            for sym in all_syms:
                c1 = conn.execute(
                    "SELECT COUNT(*) FROM candles WHERE symbol = ? AND interval = '1h'",
                    (sym,),
                ).fetchone()[0]
                c4 = conn.execute(
                    "SELECT COUNT(*) FROM candles WHERE symbol = ? AND interval = '4h'",
                    (sym,),
                ).fetchone()[0]
                if int(c1) < 240:
                    need_1h.append(sym)
                if int(c4) < 140:
                    need_4h.append(sym)
        if need_1h:
            self.collector.backfill(need_1h, "1h", lookback_candles=500)
        if need_4h:
            self.collector.backfill(need_4h, "4h", lookback_candles=600)

        if self._is_live_mode and self.reconciler is not None:
            from src.core.state_reconciler import ReconcileAction as _ReconcileAction

            try:
                res = self.reconciler.reconcile()
            except Exception as exc:
                logger.error("Boot StateReconciler failed: %s", exc)
                if self.db.get_state("emergency_halt") == "1":
                    self.outbox.enqueue(
                        "KILL_SWITCH",
                        format_kill_switch_alert(self.settings.mode.value, str(exc)),
                        now_ms=now_ms,
                    )
                    self.outbox.flush(now_ms=now_ms)
                raise
            if res.action in (
                _ReconcileAction.HALT_REVIEW_UNTRACKED_BALANCE,
                _ReconcileAction.HALT_REVIEW_PERSISTENT,
            ) or self.db.get_state("emergency_halt") == "1":
                self.outbox.enqueue(
                    "KILL_SWITCH",
                    format_kill_switch_alert(
                        self.settings.mode.value,
                        res.details or res.action.value,
                    ),
                    now_ms=now_ms,
                )
                self.outbox.flush(now_ms=now_ms)

        if enqueue_startup_alert:
            offset_ms = self.clock.last_sample.wall_offset_ms if self.clock.last_sample else 0.0
            self.outbox.enqueue(
                "BOT_START",
                (
                    f"🤖 QuantCrypto iniciado\n"
                    f"Modo: {self.settings.mode.value} ({self.settings.binance_env.value})\n"
                    f"Símbolos monitorados: {len(all_syms)} | Offset relógio: {offset_ms:+.1f} ms"
                ),
                now_ms=now_ms,
            )
            self.outbox.flush(now_ms=now_ms)

    def _check_maintenance(self) -> bool:
        if self.signed_client is None:
            return False
        try:
            st = self.signed_client.sapi_system_status()
            return not bool(st.normal)
        except BinanceAPIError as exc:
            logger.warning("sapi_system_status failed (%s); assuming maintenance block.", exc)
            return True
        except Exception as exc:
            logger.warning("sapi_system_status error (%s); assuming maintenance block.", exc)
            return True

    def _should_emit_rate_limited_alert(
        self,
        state_key: str,
        now_ms: int,
        *,
        interval_ms: int = ONE_DAY_MS,
    ) -> bool:
        raw = self.db.get_state(state_key)
        if raw is not None:
            try:
                if (int(now_ms) - int(raw)) < int(interval_ms):
                    return False
            except ValueError:
                pass
        self.db.set_state(state_key, str(int(now_ms)))
        return True

    def _maybe_emit_weekly_radar_scorecard(self, now_ms: int) -> bool:
        """Send VirtualAuditor weekly scorecard via TelegramOutbox once per 7 days (B3)."""
        if not self.analyst_cfg.virtual_auditor.send_weekly_scorecard_telegram:
            return False
        raw_last = self.db.get_state("last_weekly_scorecard_ms")
        if raw_last is None:
            # Check if DB already has history >= 7 days old; otherwise seed baseline now.
            with self.db.read() as conn:
                row = conn.execute("SELECT MIN(cycle_close_time_ms) FROM cycle_health").fetchone()
            first_ts = int(row[0]) if (row is not None and row[0] is not None) else None
            if first_ts is None or (int(now_ms) - first_ts) < ONE_WEEK_MS:
                self.db.set_state("last_weekly_scorecard_ms", str(int(now_ms)))
                return False
            since_ms = int(now_ms) - ONE_WEEK_MS
        else:
            try:
                since_ms = int(raw_last)
            except ValueError:
                since_ms = int(now_ms) - ONE_WEEK_MS
            if (int(now_ms) - since_ms) < ONE_WEEK_MS:
                return False

        md = self.virtual_auditor.generate_weekly_scorecard_markdown(since_ms, int(now_ms))
        self.outbox.enqueue("RADAR_WEEKLY_SCORECARD", md, now_ms=int(now_ms))
        self.db.set_state("last_weekly_scorecard_ms", str(int(now_ms)))
        return True

    def _check_disk_usage(self, now_ms: int, *, warn_pct: float = 70.0) -> Optional[float]:
        """Monitor VPS disk usage around DB path and alert when >= warn_pct (B3)."""
        try:
            target = self.settings.db_path.parent
            if not target.exists():
                target = Path(".")
            usage = self._disk_usage(target)
            total = int(usage.total)
            used = int(usage.used)
            if total <= 0:
                return None
            used_pct = (used / total) * 100.0
            self.db.set_state("disk_usage_pct", f"{used_pct:.2f}")
            if used_pct >= float(warn_pct) and self._should_emit_rate_limited_alert(
                "last_disk_warn_alert_ms", now_ms
            ):
                free_gb = int(usage.free) / (1024**3)
                self.outbox.enqueue(
                    "DISK_USAGE_WARNING",
                    (
                        f"⚠️ Uso de disco elevado na VPS ({self.settings.mode.value}): "
                        f"{used_pct:.1f}% utilizado (limite preventivo {warn_pct:.0f}%, "
                        f"livre: {free_gb:.2f} GB). Verifique logs e backups."
                    ),
                    now_ms=int(now_ms),
                )
            return used_pct
        except Exception as exc:
            logger.warning("Disk usage check failed: %s", exc)
            return None

    def _count_trades_last_24h(self, now_ms: int) -> int:
        cutoff = now_ms - ONE_DAY_MS
        with self.db.read() as conn:
            if self.settings.mode == RunMode.SHADOW_CHAMELEON:
                row = conn.execute(
                    "SELECT COUNT(*) FROM shadow_trades WHERE created_at_ms >= ?",
                    (int(cutoff),),
                ).fetchone()
            else:
                # A2-05a: tentativas ENTRY_REJECTED nunca abrem posição e não devem acionar o teto diário
                row = conn.execute(
                    "SELECT COUNT(*) FROM trades WHERE created_at_ms >= ? AND status != 'ENTRY_REJECTED'",
                    (int(cutoff),),
                ).fetchone()
        return int(row[0]) if row else 0

    def _get_live_balances(self) -> tuple[Decimal, Decimal, Decimal]:
        """Return (free_usdt, tactical_equity_usdt, bnb_free_usdt_equiv)."""
        if self.signed_client is None:
            eq = Decimal(str(self.settings.shadow_initial_usdt))
            return eq, eq, Decimal("10.00")

        acc = self.signed_client.get_account(omit_zero_balances=True)
        free_usdt = Decimal("0")
        free_bnb = Decimal("0")
        for b in acc.get("balances", []):
            asset = str(b.get("asset", ""))
            if asset == "USDT":
                free_usdt = Decimal(str(b.get("free", "0")))
            elif asset == "BNB":
                free_bnb = Decimal(str(b.get("free", "0")))

        bnb_usdt = Decimal("0")
        if free_bnb > Decimal("0"):
            try:
                bt = self.public_client.get_book_ticker("BNBUSDT")
                bnb_usdt = free_bnb * bt.bid
            except Exception as exc:
                # A2-05b: fallback para último close de BNBUSDT no SQLite; se ausente, fail-closed = 0 (nunca $10 fictício)
                logger.warning("BNBUSDT ticker unavailable (%s); trying SQLite candle fallback", exc)
                try:
                    with self.db.read() as conn:
                        c_row = conn.execute(
                            "SELECT close FROM candles WHERE symbol = 'BNBUSDT' ORDER BY close_time_ms DESC LIMIT 1"
                        ).fetchone()
                    if c_row is not None and c_row["close"] is not None:
                        bnb_px = Decimal(str(c_row["close"]))
                        if bnb_px > Decimal("0"):
                            bnb_usdt = free_bnb * bnb_px
                except Exception:
                    bnb_usdt = Decimal("0")
        return free_usdt, free_usdt, bnb_usdt

    def _has_open_live_trade(self) -> dict[str, Any] | None:
        with self.db.read() as conn:
            row = conn.execute(
                """
                SELECT trade_id, symbol, status, oco_order_list_id, oco_qty,
                       oco_stop_price, oco_stop_limit_price, time_barrier_end_ms
                FROM trades
                WHERE status IN ('PENDING_ENTRY','ENTRY_FILLED','PROTECTED','CLOSING','HALT_REVIEW')
                LIMIT 1
                """
            ).fetchone()
        return dict(row) if row else None

    def _load_recent_1h_candle_rows(self, symbol: str, since_ms: int) -> list[CandleRow]:
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT symbol, interval, open_time_ms, close_time_ms, open, high, low, close,
                       volume, quote_volume, number_of_trades, taker_buy_base_volume,
                       taker_buy_quote_volume, ingested_at_ms
                FROM candles
                WHERE symbol = ? AND interval = '1h' AND open_time_ms >= ?
                ORDER BY open_time_ms ASC
                """,
                (symbol, int(since_ms)),
            ).fetchall()
        return [
            CandleRow(
                symbol=str(r["symbol"]),
                interval="1h",
                open_time_ms=int(r["open_time_ms"]),
                close_time_ms=int(r["close_time_ms"]),
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
                volume=float(r["volume"]),
                quote_volume=float(r["quote_volume"]),
                number_of_trades=int(r["number_of_trades"]),
                taker_buy_base_volume=float(r["taker_buy_base_volume"]),
                taker_buy_quote_volume=float(r["taker_buy_quote_volume"]),
                ingested_at_ms=int(r["ingested_at_ms"]),
            )
            for r in rows
        ]

    def _has_closed_trade_on_bar(self, cycle_close_ms: int) -> bool:
        """
        Paridade Single-Slot com CausalSingleSlotSimulator (t_ms <= slot_busy_until_ms):
        impede reentrada na mesma vela horária em que a posição anterior fechou.
        """
        if self.settings.mode == RunMode.SHADOW_CHAMELEON:
            with self.db.read() as conn:
                row = conn.execute(
                    """
                    SELECT 1 FROM shadow_trades
                    WHERE status = 'CLOSED'
                      AND closed_at_ms IS NOT NULL
                      AND closed_at_ms >= ?
                    LIMIT 1
                    """,
                    (int(cycle_close_ms),),
                ).fetchone()
            return row is not None
        if self._is_live_mode:
            raw_exit = self.db.get_state("last_live_exit_bar_close_ms")
            if raw_exit is not None:
                try:
                    return int(raw_exit) >= int(cycle_close_ms)
                except ValueError:
                    return False
        return False

    def _manage_shadow_open_positions(self) -> None:
        if self.settings.mode != RunMode.SHADOW_CHAMELEON:
            return
        with self.db.read() as conn:
            open_sh = conn.execute(
                "SELECT symbol, signal_close_time_ms FROM shadow_trades WHERE status = 'OPEN' LIMIT 1"
            ).fetchone()
        if open_sh is not None:
            sym = str(open_sh["symbol"])
            bars = self._load_recent_1h_candle_rows(sym, int(open_sh["signal_close_time_ms"]))
            self.paper_executor.evaluate_open_shadow_trade({sym: bars})

    def _is_live_trade_closed(self, trade_id: int) -> bool:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT status FROM trades WHERE trade_id = ?",
                (int(trade_id),),
            ).fetchone()
        return row is not None and str(row["status"]) == "CLOSED"

    def _manage_live_open_positions(self, now_ms: int) -> tuple[bool, int]:
        """
        Gerencia posições LIVE (StateReconciler, Time-Stop e Watchdog) em prioridade CRITICAL,
        isolado de erros em exchangeInfo ou velas exclusivas do Radar (A1-09, A2-01).
        Retorna (entries_blocked, unhandled_errors).
        """
        if not self._is_live_mode or self.oco_manager is None:
            return False, 0

        open_before = self._has_open_live_trade()
        errors = 0
        if self.reconciler is not None:
            from src.core.state_reconciler import ReconcileAction as _ReconcileAction

            try:
                res = self.reconciler.reconcile()
            except Exception as exc:
                logger.error("Live StateReconciler failed: %s", exc)
                errors += 1
                if self.db.get_state("emergency_halt") == "1":
                    self.outbox.enqueue(
                        "KILL_SWITCH",
                        format_kill_switch_alert(self.settings.mode.value, str(exc)),
                        now_ms=now_ms,
                    )
                return True, errors

            if res.action in (
                _ReconcileAction.HALT_REVIEW_UNTRACKED_BALANCE,
                _ReconcileAction.HALT_REVIEW_PERSISTENT,
            ) or self.db.get_state("emergency_halt") == "1":
                self.outbox.enqueue(
                    "KILL_SWITCH",
                    format_kill_switch_alert(
                        self.settings.mode.value,
                        res.details or res.action.value,
                    ),
                    now_ms=now_ms,
                )
                return True, errors

        open_t = self._has_open_live_trade()
        if open_t is None:
            if open_before is not None and self._is_live_trade_closed(int(open_before["trade_id"])):
                exit_bar_close_ms = (int(now_ms) // ONE_HOUR_MS) * ONE_HOUR_MS
                self.db.set_state("last_live_exit_bar_close_ms", str(exit_bar_close_ms))
                return True, errors
            return False, errors
        if open_t["status"] != "PROTECTED":
            return False, errors

        trade_id = int(open_t["trade_id"])
        sym = str(open_t["symbol"])
        try:
            filters = self.exchange_cache.get(sym)
            if now_ms >= int(open_t["time_barrier_end_ms"]):
                self.oco_manager.close_on_time_barrier(
                    trade_id=trade_id,
                    symbol=sym,
                    base_asset=filters.base_asset,
                    oco_order_list_id=int(open_t["oco_order_list_id"]),
                    oco_qty=Decimal(str(open_t["oco_qty"] or "0")),
                    symbol_filters=filters,
                )
            elif open_t["oco_stop_limit_price"] is not None:
                self.oco_manager.check_hanging_stop_watchdog(
                    trade_id=trade_id,
                    symbol=sym,
                    base_asset=filters.base_asset,
                    oco_order_list_id=int(open_t["oco_order_list_id"]),
                    oco_stop_price=Decimal(str(open_t["oco_stop_price"] or "0")),
                    oco_stop_limit_price=Decimal(str(open_t["oco_stop_limit_price"])),
                    symbol_filters=filters,
                    oco_qty=(
                        Decimal(str(open_t["oco_qty"]))
                        if open_t["oco_qty"] is not None
                        else None
                    ),
                )
        except Exception as exc:
            logger.error("Live position exit/watchdog failed for %s trade #%s: %s", sym, trade_id, exc)
            errors += 1
            if self.db.get_state("emergency_halt") == "1":
                self.outbox.enqueue(
                    "KILL_SWITCH",
                    format_kill_switch_alert(self.settings.mode.value, str(exc)),
                    now_ms=now_ms,
                )
            return True, errors

        if (
            open_before is not None
            and self._has_open_live_trade() is None
            and self._is_live_trade_closed(int(open_before["trade_id"]))
        ):
            exit_bar_close_ms = (int(now_ms) // ONE_HOUR_MS) * ONE_HOUR_MS
            self.db.set_state("last_live_exit_bar_close_ms", str(exit_bar_close_ms))
            return True, errors

        return False, errors

    def _manage_open_positions(self, now_ms: int) -> None:
        if self.settings.mode == RunMode.SHADOW_CHAMELEON:
            self._manage_shadow_open_positions()
            return
        if self._is_live_mode:
            self._manage_live_open_positions(now_ms)

    def _execute_chameleon_step(
        self,
        *,
        now_ms: int,
        cycle_close_ms: int,
        aligned_frames: dict[str, pd.DataFrame],
        regimes: dict[str, MarketRegime],
        entries_blocked: bool,
        live_already_managed: bool = False,
    ) -> tuple[bool, Optional[str]]:
        """Run Chameleon execution path FIRST (C2-9) before Radar L4."""
        if self.settings.mode == RunMode.SHADOW_CHAMELEON:
            self._manage_shadow_open_positions()
        elif self._is_live_mode and not live_already_managed:
            mgmt_blocked, _ = self._manage_live_open_positions(now_ms)
            if mgmt_blocked:
                entries_blocked = True

        if self._is_live_mode:
            self._process_newly_closed_live_trades(now_ms)

        if entries_blocked or self.settings.mode == RunMode.ANALYST_ONLY:
            return False, None

        if self.settings.mode == RunMode.SHADOW_CHAMELEON and self.paper_executor.has_open_shadow_trade():
            return False, None
        if self._is_live_mode and self._has_open_live_trade() is not None:
            return False, None
        if self._has_closed_trade_on_bar(cycle_close_ms):
            return False, None

        commission_payload: Optional[dict[str, Any]] = None
        if self._is_live_mode:
            free_usdt, eq_usdt, bnb_usdt = self._get_live_balances()
            self.db.set_state("current_equity_usdt", eq_usdt)
            self.db.set_state("bnb_free_usdt_equiv", bnb_usdt)
            if eq_usdt > Decimal("0") and self.db.get_state("initial_tactical_equity_usdt") is None:
                self.db.set_state("initial_tactical_equity_usdt", eq_usdt)
            get_comm = getattr(self.signed_client, "get_account_commission", None)
            if callable(get_comm) and self.strategies_cfg.universe.symbols:
                try:
                    ref_sym = next(
                        (
                            s
                            for s in self.strategies_cfg.universe.symbols
                            if s not in FORBIDDEN_EXECUTION_SYMBOLS
                        ),
                        self.strategies_cfg.universe.symbols[0],
                    )
                    commission_payload = get_comm(ref_sym)
                except Exception as exc:
                    logger.warning("get_account_commission unavailable (%s); continuing with defaults", exc)
        else:
            stored_eq = self.db.get_state("shadow_virtual_equity_usdt")
            if stored_eq is not None:
                eq_usdt = Decimal(stored_eq)
            else:
                eq_usdt = Decimal(str(self.settings.shadow_initial_usdt))
                self.db.set_state("shadow_virtual_equity_usdt", eq_usdt)
            free_usdt = eq_usdt
            bnb_usdt = Decimal("10.00")

        defense = self.shadow_manager.evaluate_defense(
            current_equity_usdt=eq_usdt,
            bnb_free_usdt_equiv=bnb_usdt,
            trades_last_24h=self._count_trades_last_24h(now_ms),
            account_commission_payload=commission_payload,
        )
        if defense.emergency_halt:
            self.outbox.enqueue(
                "KILL_SWITCH",
                format_kill_switch_alert(self.settings.mode.value, defense.kill_switch_reason.value),
                now_ms=now_ms,
            )
            return False, None
        if (
            self._is_live_mode
            and defense.bnb_below_recommended_reserve
            and self._should_emit_rate_limited_alert("last_bnb_warn_alert_ms", now_ms)
        ):
            rec_bnb = self.strategies_cfg.portfolio.min_bnb_fee_reserve_usdt_equiv
            self.outbox.enqueue(
                "BNB_LOW_WARNING",
                (
                    f"⚠️ Reserva preventiva de BNB baixa ({self.settings.mode.value}): "
                    f"{bnb_usdt:.2f} USDT < {rec_bnb:.2f} USDT recomendados "
                    "(hard stop em 2,00 USDT). Recarregue BNB na conta Spot."
                ),
                now_ms=now_ms,
            )
        if (
            self._is_live_mode
            and not defense.commission_rate_valid
            and self._should_emit_rate_limited_alert("last_commission_warn_alert_ms", now_ms)
        ):
            self.outbox.enqueue(
                "COMMISSION_WARNING",
                (
                    f"⚠️ Alerta de taxa de comissão ({self.settings.mode.value}): "
                    "taxa taker efetiva reportada pela Binance excede 0,10%. "
                    "Verifique se o desconto BNB ('Use BNB to pay fees') está ativo."
                ),
                now_ms=now_ms,
            )
        if defense.shadow_mode_active and self._is_live_mode:
            return False, None

        candidates: list[tuple[float, str, Any, pd.Series]] = []
        for sym in self.strategies_cfg.universe.symbols:
            if sym in FORBIDDEN_EXECUTION_SYMBOLS:  # C1-C
                continue
            df_al = aligned_frames.get(sym)
            if df_al is None or df_al.empty:
                continue
            row = df_al.iloc[-1]
            reg = regimes.get(sym, MarketRegime.TRANSITION)
            sig = self.strategy.evaluate_row(sym, row, reg)
            if sig is not None:
                candidates.append((float(sig.rs_vol_adjusted_12h), sym, sig, row))

        if not candidates:
            return False, None

        candidates.sort(key=lambda item: (-item[0], item[1]))
        _, sym, best_sig, best_row = candidates[0]

        filters = self.exchange_cache.get(sym)
        bt = self.public_client.get_book_ticker(sym)
        entry_ref = bt.ask

        stationary_feats = extract_stationary_features(best_row)
        ml_raw_score = self.ml_judge.score_features(
            stationary_feats,
            rs_vol_adjusted_12h=float(best_sig.rs_vol_adjusted_12h),
        )
        ml_eval = self.ml_judge.evaluate_signal(
            raw_score=ml_raw_score,
            stop_distance_pct=float(best_sig.stop_distance_pct),
            gross_rr_ratio=float(best_sig.gross_rr_ratio),
        )
        pending_hodl = Decimal(self.db.get_state("pending_hodl_bucket_usdt") or "0")

        proposed_grade = ml_eval.grade
        cvar99_loss_pct: Optional[float] = None
        phase2b_stage = 1
        if self.settings.mode == RunMode.LIVE_CHAMELEON_PHASE_2:
            cvar99_loss_pct, phase2b_stage = self._compute_phase2_sizing_guards(
                conviction_downgraded=defense.conviction_downgraded,
            )
            if defense.conviction_downgraded and proposed_grade == SignalGrade.A_PLUS:
                proposed_grade = SignalGrade.B

        sizing = self.position_sizer.evaluate_and_size(
            symbol=sym,
            entry_price=entry_ref,
            stop_price=Decimal(str(best_sig.stop_price)),
            target_price=Decimal(str(best_sig.target_price)),
            free_usdt=free_usdt,
            tactical_equity_usdt=eq_usdt,
            pending_hodl_bucket_usdt=pending_hodl,
            symbol_filters=filters,
            drawdown_risk_multiplier=defense.risk_multiplier,
            ml_calibrated_prob=ml_eval.calibrated_prob,
            ml_proposed_grade=proposed_grade,
            portfolio_cvar99_loss_pct=cvar99_loss_pct,
            phase2b_graduation_stage=phase2b_stage,
        )
        if not sizing.approved:
            return False, None

        time_barrier_end_ms = cycle_close_ms + int(
            self.strategies_cfg.regimes_and_strategies.bull_trend_pullback.time_barrier_candles_1h
        ) * ONE_HOUR_MS

        req = ExecutionRequest(
            symbol=sym,
            strategy=best_sig.strategy_name,
            regime=best_sig.regime.value,
            signal_close_time_ms=cycle_close_ms,
            atr_at_signal=float(best_sig.atr_14),
            time_barrier_end_ms=time_barrier_end_ms,
            sizing=sizing,
            symbol_filters=filters,
        )

        report: ExecutionReport
        if self.settings.mode == RunMode.SHADOW_CHAMELEON:
            report = self.paper_executor.execute_entry(
                req,
                virtual_equity_before=eq_usdt,
                now_ms=now_ms,
            )
        elif self._is_live_mode and self.oco_manager is not None:
            report = self.oco_manager.execute_entry(req)
        else:
            report = self.noop_executor.execute_entry(req)

        if report.executed:
            self.outbox.enqueue(
                "TRADE_ENTRY",
                format_trade_entry_alert(
                    mode=self.settings.mode.value,
                    symbol=sym,
                    regime=best_sig.regime.value,
                    quote_usdt=str(sizing.quote_order_qty),
                    entry_price=str(report.avg_entry_price),
                    stop_price=str(sizing.stop_price),
                    target_price=str(sizing.target_price),
                    ml_grade=sizing.ml_grade_silent,
                ),
                now_ms=now_ms,
            )
            return True, sym
        return False, None

    def _execute_radar_step(
        self,
        *,
        now_ms: int,
        aligned_frames: dict[str, pd.DataFrame],
        regimes: dict[str, MarketRegime],
    ) -> tuple[int, int]:
        """Run Radar L1-L3 -> L4 (top k_max interleaved) -> L5 -> VirtualAuditor (C2-9)."""
        l123_hits: list[Layer123Score] = []
        for sym in self.analyst_cfg.scanner_universe.symbols:
            df_al = aligned_frames.get(sym)
            if df_al is None or df_al.empty:
                continue
            reg = regimes.get(sym, MarketRegime.TRANSITION)
            hit = score_layers_1_to_3(sym, df_al, reg, self.analyst_cfg)
            if hit is not None and hit.subtotal_l1_l3 >= 40:
                l123_hits.append(hit)

        l123_hits.sort(key=lambda h: h.subtotal_l1_l3, reverse=True)
        k_max = int(self.analyst_cfg.layer_4_orderbook_live.max_symbols_per_cycle)
        top_hits = l123_hits[:k_max]

        ob_results = {}
        if self.analyst_cfg.layer_4_orderbook_live.enabled and top_hits:
            ob_results = self.orderbook_inspector.inspect_batch(
                [h.symbol for h in top_hits],
                self.public_client,
            )

        emitted = 0
        self._last_emitted_radar_signals = {}
        execution_set = set(self.strategies_cfg.universe.symbols) - set(FORBIDDEN_EXECUTION_SYMBOLS)
        va_cfg = self.analyst_cfg.virtual_auditor
        grade_rank = {"B": 1, "A": 2, "A+": 3}
        min_grade_rank = grade_rank.get(va_cfg.telegram_alert_min_grade, 1)
        for hit in top_hits:
            ob = ob_results.get(hit.symbol)
            if ob is not None and ob.best_ask_snapshot0 > 0.0:
                entry_ref = ob.best_ask_snapshot0
            else:
                try:
                    entry_ref = float(self.public_client.get_book_ticker(hit.symbol).ask)
                except Exception:
                    entry_ref = hit.close_price

            min_score_override = (
                int(va_cfg.min_score_to_record)
                if (va_cfg.record_all_l4_inspected and ob is not None and ob.ob_valid)
                else None
            )
            sig: RadarSignal | None = score_and_build_signal(
                hit,
                ob,
                entry_ref_price=entry_ref,
                emitted_at_ms=now_ms,
                analyst_cfg=self.analyst_cfg,
                strategies_cfg=self.strategies_cfg,
                min_score=min_score_override,
            )
            if sig is None:
                continue
            if self.virtual_auditor.record_signal(sig):
                emitted += 1
                self._last_emitted_radar_signals[sig.symbol] = sig.signal_id
                should_alert_telegram = (
                    sig.alerted_telegram
                    and sig.regime_4h in va_cfg.telegram_alert_regimes
                    and grade_rank.get(sig.grade, 0) >= min_grade_rank
                )
                if should_alert_telegram:
                    is_live_managed = (
                        self._is_live_mode
                        and sig.symbol in execution_set
                    )
                    self.outbox.enqueue(
                        "RADAR_SIGNAL",
                        format_radar_signal_alert(sig, live_managed_asset=is_live_managed),
                        reply_to_signal_id=sig.signal_id,
                        now_ms=now_ms,
                    )

        resolved_list = self.virtual_auditor.resolve_open_signals(now_ms)
        if va_cfg.send_radar_outcomes_telegram:
            for res in resolved_list:
                # Evita respostas orfas: so notifica o resultado se o sinal foi de fato
                # enfileirado no Telegram (regime/grade podem ter silenciado a emissao).
                if not res.alerted_telegram or not self._radar_signal_was_queued(res.signal_id):
                    continue
                r_txt = f"{res.outcome_r_net:+.2f}R" if res.outcome_r_net is not None else "N/A"
                self.outbox.enqueue(
                    "RADAR_OUTCOME",
                    f"✅ RADAR RESOLVIDO {res.symbol} [{res.grade}]: {res.status} ({r_txt})",
                    reply_to_signal_id=res.signal_id,
                    now_ms=now_ms,
                )
        return emitted, len(resolved_list)

    def _radar_signal_was_queued(self, signal_id: str) -> bool:
        """True se existe um RADAR_SIGNAL no outbox para este sinal (ou seja, houve alerta individual)."""
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT 1 FROM telegram_outbox WHERE kind = 'RADAR_SIGNAL' AND reply_to_signal_id = ? LIMIT 1",
                (str(signal_id),),
            ).fetchone()
        return row is not None

    def _resolve_k93_open_candidates(self, now_ms: int) -> None:
        """Resolve candidatos K9.3 OPEN (analitico). Falha de um registro nao afeta os demais."""
        with self.db.read() as conn:
            open_rows = conn.execute(
                """
                SELECT candidate_id, symbol, signal_close_time_ms, candle_close_price,
                       decision_ask_price, stop_price, target_price, horizon_end_ms, cost_roundtrip_pct
                FROM k93_candidate_audit
                WHERE status = 'OPEN'
                ORDER BY signal_close_time_ms ASC
                """
            ).fetchall()

        for row in open_rows:
            cand_id = str(row["candidate_id"])
            try:
                sym = str(row["symbol"])
                sig_close_ms = int(row["signal_close_time_ms"])
                entry_px = (
                    float(row["decision_ask_price"])
                    if row["decision_ask_price"] is not None
                    else float(row["candle_close_price"])
                )
                candle_rows = self._load_recent_1h_candle_rows(sym, sig_close_ms)
                outcome = resolve_single_target_horizon(
                    signal_close_time_ms=sig_close_ms,
                    entry_price=entry_px,
                    stop_price=float(row["stop_price"]),
                    target_price=float(row["target_price"]),
                    time_barrier_end_ms=int(row["horizon_end_ms"]),
                    candles=candle_rows,
                    roundtrip_cost_pct=float(row["cost_roundtrip_pct"]),
                )
                if outcome.status == "OPEN":
                    continue
                # SAME_CANDLE_STOP e STOP conservador: a tabela guarda STOP + flag de ambiguidade.
                status = "STOP" if outcome.status == "SAME_CANDLE_STOP" else outcome.status
                ambiguity = 1 if (outcome.same_candle_ambiguity or outcome.status == "SAME_CANDLE_STOP") else 0
                resolved_ts = int(outcome.resolved_at_ms if outcome.resolved_at_ms is not None else now_ms)
                with self.db.write_tx() as conn:
                    conn.execute(
                        """
                        UPDATE k93_candidate_audit
                        SET status = ?,
                            same_candle_ambiguity = ?,
                            resolved_at_ms = ?,
                            outcome_r_gross = ?,
                            outcome_r_net = ?,
                            mfe_r = ?,
                            mae_r = ?
                        WHERE candidate_id = ?
                        """,
                        (
                            status,
                            ambiguity,
                            resolved_ts,
                            outcome.r_gross,
                            outcome.r_net,
                            outcome.mfe_r,
                            outcome.mae_r,
                            cand_id,
                        ),
                    )
            except Exception as exc:
                logger.warning(
                    "k93_candidate_audit resolve failed for %s (non-blocking): %s", cand_id, exc
                )

    def _execute_k93_shadow_audit_step(
        self,
        *,
        now_ms: int,
        cycle_close_ms: int,
        aligned_frames: dict[str, pd.DataFrame],
        regimes: dict[str, MarketRegime],
        chameleon_executed: bool,
        chameleon_symbol: Optional[str],
        slot_occupied_before_step: bool,
    ) -> None:
        """Registra e resolve todos os candidatos K9.3 no universo completo (sem afetar execucao).

        Puramente analitico: nunca escreve em trades/shadow_trades e isola falhas por registro.
        """
        self._resolve_k93_open_candidates(now_ms)

        execution_set = set(self.strategies_cfg.universe.symbols) - set(FORBIDDEN_EXECUTION_SYMBOLS)
        time_barrier_ms = (
            int(self.strategies_cfg.regimes_and_strategies.bull_trend_pullback.time_barrier_candles_1h)
            * 3_600_000
        )
        cost_roundtrip_pct = float(
            self.strategies_cfg.position_sizing.roundtrip_fee_assumption_pct
            + self.strategies_cfg.position_sizing.stress_slippage_assumption_pct
        )
        audit_strategy = BullTrendPullbackStrategy.from_config(
            self.strategies_cfg.regimes_and_strategies.bull_trend_pullback
        )
        for sym, df_sym in aligned_frames.items():
            try:
                if df_sym.empty:
                    continue
                last_row = df_sym.iloc[-1]
                sig_close_ms = int(last_row.get("close_time_ms", cycle_close_ms))
                if sig_close_ms != cycle_close_ms:
                    continue
                reg = regimes.get(sym, MarketRegime.TRANSITION)
                intent = audit_strategy.evaluate_row(sym, last_row, reg)
                if intent is None:
                    continue
                candle_close_px = float(last_row["close"])
                decision_ask_px: Optional[float] = None
                anchor_drift_bps: Optional[float] = None
                try:
                    ask_val = float(self.public_client.get_book_ticker(sym).ask)
                    if ask_val > 0.0:
                        decision_ask_px = ask_val
                        if candle_close_px > 0.0:
                            anchor_drift_bps = (
                                (ask_val - candle_close_px) / candle_close_px
                            ) * 10_000.0
                except Exception:
                    pass
                rs_raw = float(intent.rs_vol_adjusted_12h)
                rs_12h: Optional[float] = rs_raw if math.isfinite(rs_raw) else None
                universe_role = "EXECUTION" if sym in execution_set else "RADAR_ONLY"
                was_winner = 1 if (chameleon_executed and chameleon_symbol == sym) else 0
                cand_id = f"k93_{sym}_{sig_close_ms}"
                with self.db.write_tx() as conn:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO k93_candidate_audit (
                            candidate_id, symbol, universe_role, signal_close_time_ms, emitted_at_ms,
                            regime_4h, rs_12h, was_slot_occupied, was_selected_winner,
                            candle_close_price, decision_ask_price, anchor_drift_bps,
                            stop_price, target_price, atr14, horizon_end_ms, cost_roundtrip_pct, status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN')
                        """,
                        (
                            cand_id,
                            sym,
                            universe_role,
                            sig_close_ms,
                            now_ms,
                            reg.value,
                            rs_12h,
                            1 if slot_occupied_before_step else 0,
                            was_winner,
                            candle_close_px,
                            decision_ask_px,
                            anchor_drift_bps,
                            float(intent.stop_price),
                            float(intent.target_price),
                            float(intent.atr_14),
                            sig_close_ms + time_barrier_ms,
                            cost_roundtrip_pct,
                        ),
                    )
            except Exception as exc:
                logger.warning("k93_candidate_audit record failed for %s (non-blocking): %s", sym, exc)

    def _backfill_trade_radar_signal_id(
        self,
        *,
        symbol: str,
        cycle_close_ms: int,
        radar_signal_id: str,
    ) -> None:
        """
        Anota silenciosamente trades.radar_signal_id / shadow_trades.radar_signal_id após o Radar
        persistir virtual_signals (preserva C2-9 sem atrasar a entrada e respeita a FK).
        """
        if self._is_live_mode:
            table = "trades"
        elif self.settings.mode == RunMode.SHADOW_CHAMELEON:
            table = "shadow_trades"
        else:
            return
        try:
            with self.db.write_tx() as tx:
                tx.execute(
                    f"""
                    UPDATE {table}
                    SET radar_signal_id = ?
                    WHERE symbol = ? AND signal_close_time_ms = ? AND radar_signal_id IS NULL
                    """,
                    (radar_signal_id, symbol, int(cycle_close_ms)),
                )
        except Exception as exc:
            logger.warning(
                "Failed to backfill radar_signal_id=%s on %s (%s): %s",
                radar_signal_id,
                table,
                symbol,
                exc,
            )

    def _has_cached_execution_filters(self) -> bool:
        for sym in self.strategies_cfg.universe.symbols:
            if sym in FORBIDDEN_EXECUTION_SYMBOLS:
                continue
            try:
                self.exchange_cache.get(sym)
            except KeyError:
                return False
        return True

    def run_once(self, *, now_ms: int | None = None, skip_collect: bool = False) -> CycleReport:
        """Execute a single hourly cycle deterministically."""
        t0 = time.monotonic()
        unhandled = 0
        self.public_client.governor.reset_peak()

        cur_ms = int(now_ms if now_ms is not None else self.clock.server_now_ms())
        sync_interval_ms = int(self.strategies_cfg.execution_and_resilience.clock_sync_interval_minutes) * 60_000
        if cur_ms - self._last_clock_sync_ms >= sync_interval_ms:
            try:
                self.clock.sync(self.public_client.get_server_time_ms)
                self._last_clock_sync_ms = self.clock.server_now_ms()
            except Exception as exc:
                logger.warning("Clock sync failed: %s", exc)
                unhandled += 1

        # A1-09 (C1-B): Em modo LIVE, reconciliação, Time-Stop e Watchdog rodam PRIMEIRO em prioridade
        # CRITICAL — antes de exchangeInfo (HIGH) e coleta de velas de símbolos exclusivos do Radar!
        live_mgmt_blocked = False
        live_already_managed = False
        if self._is_live_mode:
            live_mgmt_blocked, live_mgmt_errors = self._manage_live_open_positions(cur_ms)
            unhandled += live_mgmt_errors
            live_already_managed = True

        try:
            self.exchange_cache.refresh_if_stale(cur_ms)
            invalid_syms = getattr(self.exchange_cache, "last_invalid_symbols", ())
            if invalid_syms and self._should_emit_rate_limited_alert(
                "last_exchange_info_warn_ms", cur_ms
            ):
                self.outbox.enqueue(
                    "EXCHANGE_INFO_WARNING",
                    (
                        f"⚠️ Símbolo(s) inválido(s)/deslistado(s) isolado(s) em exchangeInfo "
                        f"(-1121): {', '.join(invalid_syms)}. Pares do Chameleon preservados."
                    ),
                    now_ms=cur_ms,
                )
        except Exception as exc:
            if self._has_cached_execution_filters():
                logger.warning(
                    "exchange_cache.refresh_if_stale failed (%s); continuing with cached filters",
                    exc,
                )
                unhandled += 1
            else:
                raise

        maintenance_blocked = self._check_maintenance()
        emergency_halted = self.db.get_state("emergency_halt") == "1"

        all_symbols = self._all_universe_symbols()
        stale_symbols: list[str] = []
        gaps_detected = 0
        if not skip_collect:
            reports = self.collector.run_cycle(all_symbols)
            for rep in reports:
                stale_symbols.extend(rep.stale)
                for sym, sym_gaps in rep.gaps.items():
                    gaps_detected += len(sym_gaps)
                    try:
                        self.collector.repair_gaps(sym, rep.interval, sym_gaps)
                    except Exception as exc:
                        logger.warning("Gap repair failed for %s (%s): %s", sym, rep.interval, exc)
            stale_symbols = list(dict.fromkeys(stale_symbols))

        # A1-08: símbolos marcados como stale são excluídos deste ciclo (não geram sinal e não retrocedem cycle_close_ms)
        stale_set = set(stale_symbols)
        aligned_frames: dict[str, pd.DataFrame] = {}
        regimes: dict[str, MarketRegime] = {}
        observed_closes: list[int] = []

        donchian_lb = int(
            self.strategies_cfg.regimes_and_strategies.bull_trend_pullback.donchian_lookback_1h
        )
        for sym in all_symbols:
            if sym in stale_set:
                continue
            df_1h = load_frame(self.db, sym, "1h", limit=500)
            df_4h = load_frame(self.db, sym, "4h", limit=600)
            if df_1h.empty or df_4h.empty:
                regimes[sym] = MarketRegime.TRANSITION
                continue
            df_1h_f = self.feature_store.compute_timeframe(df_1h, "1h")
            df_4h_f = self.feature_store.compute_timeframe(df_4h, "4h")
            df_al = align_4h_to_1h(df_1h_f, df_4h_f)
            if "atr_14" in df_al.columns:
                df_al["rs_vol_adjusted_12h"] = (df_al["close"] - df_al["close"].shift(12)) / df_al[
                    "atr_14"
                ].replace(0.0, float("nan"))
            if donchian_lb > 0 and "high" in df_al.columns:
                df_al[f"prev_high_{donchian_lb}h"] = (
                    df_al["high"].shift(1).rolling(donchian_lb, min_periods=donchian_lb).max()
                )
            aligned_frames[sym] = df_al
            # AUD-01 / AUD-05: evaluate MECE 4h regime directly on causal 4h history (<= last_1h_close_ms)
            # instead of the 1h-truncated df_al (which capped unique 4h bars below MIN_WARMUP_CANDLES_4H=120).
            last_1h_close_ms = int(df_1h["close_time_ms"].iloc[-1])
            df_4h_causal = df_4h_f[df_4h_f["close_time_ms"] <= last_1h_close_ms]
            snap = self.regime_detector.detect_on_4h_frame(df_4h_causal)
            regimes[sym] = snap.regime
            try:
                if not df_4h_causal.empty:
                    close_4h_ms = int(df_4h_causal["close_time_ms"].iloc[-1])
                    self.db.upsert_regime_history(
                        symbol=sym,
                        close_time_4h_ms=close_4h_ms,
                        regime=snap.regime.value,
                        close_4h=snap.close_4h,
                        ema100_4h=snap.ema100_4h,
                        ema100_slope_4h=snap.ema100_slope_4h,
                        chop14_4h=snap.chop14_4h,
                        adx14_4h=snap.adx14_4h,
                        fallback_reason=snap.fallback_reason,
                    )
            except Exception as exc:
                logger.warning("Failed to persist regime_history for %s: %s", sym, exc)
            observed_closes.append(last_1h_close_ms)

        cycle_close_ms = (
            max(observed_closes)
            if observed_closes
            else (cur_ms // ONE_HOUR_MS) * ONE_HOUR_MS
        )

        # Enrich all non-BTC frames with BTC 12h RS and BTC 4h regime (K9.3 context; AUD-06 fail-closed if BTC stale)
        btc_df = aligned_frames.get("BTCUSDT")
        if btc_df is not None and not btc_df.empty and "BTCUSDT" in regimes:
            btc_regime_str = regimes["BTCUSDT"].value
            btc_ctx = pd.DataFrame({"close_time_ms": btc_df["close_time_ms"]})
            if "rs_vol_adjusted_12h" in btc_df.columns:
                btc_ctx["rs_12h"] = btc_df["rs_vol_adjusted_12h"]
            for sym, df_al in list(aligned_frames.items()):
                if sym == "BTCUSDT":
                    df_al["btc_rs_12h"] = df_al.get("rs_vol_adjusted_12h", float("nan"))
                    df_al["btc_regime_4h"] = btc_regime_str
                    continue
                enriched = align_btc_context(df_al, btc_ctx)
                if "rs_12h_btc" in enriched.columns:
                    enriched["btc_rs_12h"] = enriched["rs_12h_btc"]
                else:
                    enriched["btc_rs_12h"] = float("nan")
                enriched["btc_regime_4h"] = btc_regime_str
                aligned_frames[sym] = enriched
        else:
            for sym, df_al in list(aligned_frames.items()):
                df_al["btc_rs_12h"] = float("nan")
                df_al["btc_regime_4h"] = ""
                aligned_frames[sym] = df_al

        # C2-9: Chameleon execution path FIRST, Radar L4 SECOND
        slot_occupied_before_step = (
            self.paper_executor.has_open_shadow_trade()
            if self.settings.mode == RunMode.SHADOW_CHAMELEON
            else (self._has_open_live_trade() is not None if self._is_live_mode else False)
        )
        chameleon_executed, chameleon_symbol = self._execute_chameleon_step(
            now_ms=cur_ms,
            cycle_close_ms=cycle_close_ms,
            aligned_frames=aligned_frames,
            regimes=regimes,
            entries_blocked=maintenance_blocked or emergency_halted or live_mgmt_blocked,
            live_already_managed=live_already_managed,
        )
        emitted, resolved = self._execute_radar_step(
            now_ms=cur_ms,
            aligned_frames=aligned_frames,
            regimes=regimes,
        )
        try:
            self._execute_k93_shadow_audit_step(
                now_ms=cur_ms,
                cycle_close_ms=cycle_close_ms,
                aligned_frames=aligned_frames,
                regimes=regimes,
                chameleon_executed=chameleon_executed,
                chameleon_symbol=chameleon_symbol,
                slot_occupied_before_step=slot_occupied_before_step,
            )
        except Exception as exc:
            logger.warning("k93_candidate_audit step failed (non-blocking): %s", exc)
        if chameleon_executed and chameleon_symbol:
            matched_sig_id = self._last_emitted_radar_signals.get(chameleon_symbol)
            if matched_sig_id:
                self._backfill_trade_radar_signal_id(
                    symbol=chameleon_symbol,
                    cycle_close_ms=cycle_close_ms,
                    radar_signal_id=matched_sig_id,
                )

        self._maybe_emit_weekly_radar_scorecard(cur_ms)
        self._check_disk_usage(cur_ms)
        self.outbox.flush(now_ms=cur_ms)

        backup_path: Optional[Path] = None
        day_utc = cur_ms // ONE_DAY_MS
        if (
            self.strategies_cfg.execution_and_resilience.daily_sqlite_backup_enabled
            and day_utc > self._last_backup_day_utc
        ):
            try:
                candidate_backup = self.db.backup_to(self.settings.backup_dir)
                if not Database.verify_backup(candidate_backup):
                    raise RuntimeError(f"Database.verify_backup failed for {candidate_backup}")
                backup_path = candidate_backup
                self._last_backup_day_utc = day_utc
                Database.prune_old_backups(
                    self.settings.backup_dir,
                    keep_latest=self.settings.backup_retention_days,
                    prefix=self.settings.db_path.stem,
                )
            except Exception as exc:
                logger.error("Daily SQLite backup failed: %s", exc)
                unhandled += 1

            if backup_path is not None and self.settings.offsite_backup_enabled:
                try:
                    target_chat = (
                        self.settings.backup_telegram_chat_id or self.settings.telegram_chat_id
                    )
                    enc_key = (
                        self.settings.backup_encryption_key.get_secret_value()
                        if self.settings.backup_encryption_key is not None
                        else None
                    )
                    upload_backup_via_telegram(
                        backup_path,
                        bot_token=self.settings.telegram_bot_token.get_secret_value(),
                        chat_id=target_chat,
                        mode=self.settings.mode.value,
                        encryption_key=enc_key,
                        transport=self.outbox._transport,
                    )
                except Exception as exc:
                    logger.error("Offsite SQLite backup upload failed: %s", exc)
                    try:
                        self.outbox.enqueue(
                            "BACKUP_ERROR",
                            f"⚠️ Falha no envio do backup offsite ({self.settings.mode.value}): {exc}",
                            now_ms=cur_ms,
                        )
                        self.outbox.flush(now_ms=cur_ms)
                    except Exception:
                        pass

        last_sample = self.clock.last_sample
        duration_ms = int((time.monotonic() - t0) * 1000)
        self.db.log_cycle_health(
            CycleHealth(
                cycle_close_time_ms=cycle_close_ms,
                mode=self.settings.mode.value,
                clock_offset_ms=last_sample.wall_offset_ms if last_sample else 0.0,
                clock_rtt_ms=last_sample.rtt_ms if last_sample else 0.0,
                used_weight_1m_peak=self.public_client.governor.peak_weight_1m,
                stale_symbols=tuple(stale_symbols),
                gaps_detected=gaps_detected,
                duration_ms=duration_ms,
                unhandled_errors=unhandled,
            )
        )

        # Heartbeat externo opcional (dead-man switch): somente após ciclo bem-sucedido,
        # garantidamente fora de transação SQLite e fora de governor.critical_section().
        if (
            unhandled == 0
            and self.settings.healthcheck_url is not None
            and not getattr(self.db, "_in_write_tx", False)
            and getattr(self.public_client.governor, "_critical_depth", 0) == 0
        ):
            ping_healthcheck(self.settings.healthcheck_url.get_secret_value())

        return CycleReport(
            cycle_close_time_ms=cycle_close_ms,
            mode=self.settings.mode,
            maintenance_blocked=maintenance_blocked,
            emergency_halted=self.db.get_state("emergency_halt") == "1",
            chameleon_executed=chameleon_executed,
            chameleon_symbol=chameleon_symbol,
            radar_signals_emitted=emitted,
            radar_signals_resolved=resolved,
            backup_created=backup_path,
            unhandled_errors=unhandled,
        )

    def run_subhourly_watchdog_tick(self, *, now_ms: int | None = None) -> bool:
        """
        Single-thread sub-hourly check for hanging STOP_LOSS_LIMIT orders while a LIVE trade is
        PROTECTED (B6, respects ADR-002 single-writer). Returns True if a liquidation occurred.
        Makes zero network calls when flat.
        """
        if self.oco_manager is None:
            return False
        open_t = self._has_open_live_trade()
        if open_t is None or open_t["status"] != "PROTECTED":
            return False

        cur_ms = int(now_ms if now_ms is not None else self.clock.server_now_ms())
        trade_id = int(open_t["trade_id"])
        sym = str(open_t["symbol"])
        try:
            filters = self.exchange_cache.get(sym)
            if cur_ms >= int(open_t["time_barrier_end_ms"]):
                rep = self.oco_manager.close_on_time_barrier(
                    trade_id=trade_id,
                    symbol=sym,
                    base_asset=filters.base_asset,
                    oco_order_list_id=int(open_t["oco_order_list_id"]),
                    oco_qty=Decimal(str(open_t["oco_qty"] or "0")),
                    symbol_filters=filters,
                )
                if rep.executed:
                    self.db.set_state(
                        "last_live_exit_bar_close_ms",
                        str(int(open_t["time_barrier_end_ms"])),
                    )
                    self.outbox.enqueue(
                        "TIME_STOP",
                        f"⏱️ Time-Stop executado em {sym} (trade #{trade_id}, status={rep.status}).",
                        now_ms=cur_ms,
                    )
                    self.outbox.flush(now_ms=cur_ms)
                    return True
                return False

            if open_t["oco_stop_limit_price"] is None:
                return False
            wd_rep = self.oco_manager.check_hanging_stop_watchdog(
                trade_id=trade_id,
                symbol=sym,
                base_asset=filters.base_asset,
                oco_order_list_id=int(open_t["oco_order_list_id"]),
                oco_stop_price=Decimal(str(open_t["oco_stop_price"] or "0")),
                oco_stop_limit_price=Decimal(str(open_t["oco_stop_limit_price"])),
                symbol_filters=filters,
                oco_qty=(
                    Decimal(str(open_t["oco_qty"]))
                    if open_t["oco_qty"] is not None
                    else None
                ),
            )
            if wd_rep is not None and wd_rep.executed:
                exit_bar_close_ms = ((cur_ms - 1) // ONE_HOUR_MS + 1) * ONE_HOUR_MS
                self.db.set_state("last_live_exit_bar_close_ms", str(exit_bar_close_ms))
                self.outbox.enqueue(
                    "STOP_WATCHDOG",
                    (
                        f"🚨 STOP_WATCHDOG sub-horário acionado em {sym} (trade #{trade_id}): "
                        f"OCO cancelada e vendida a MARKET ({wd_rep.filled_qty})."
                    ),
                    now_ms=cur_ms,
                )
                self.outbox.flush(now_ms=cur_ms)
                return True
            return False
        except Exception as exc:
            logger.warning(
                "Sub-hourly watchdog check failed for %s trade #%s: %s",
                sym,
                trade_id,
                exc,
            )
            if self.db.get_state("emergency_halt") == "1":
                try:
                    self.outbox.enqueue(
                        "KILL_SWITCH",
                        format_kill_switch_alert(self.settings.mode.value, str(exc)),
                        now_ms=cur_ms,
                    )
                    self.outbox.flush(now_ms=cur_ms)
                except Exception:
                    pass
            return False

    def wait_for_next_cycle_with_watchdog(
        self,
        *,
        stop_requested_fn: Callable[[], bool] = lambda: False,
        poll_interval_s: float = 20.0,
    ) -> int:
        """
        Wait until next hourly boundary + fetch_delay_s while polling sub-hourly watchdog
        whenever a LIVE trade is PROTECTED and honoring SIGTERM promptly (B6).
        """
        start_ms = self.clock.server_now_ms()
        delay_ms = int(round(self.collector.fetch_delay_s * 1000.0))
        current_boundary_ms = (start_ms // ONE_HOUR_MS) * ONE_HOUR_MS
        if start_ms < current_boundary_ms + delay_ms:
            target_boundary_ms = current_boundary_ms
        else:
            target_boundary_ms = current_boundary_ms + ONE_HOUR_MS
        wake_ms = target_boundary_ms + delay_ms

        interval = max(1.0, float(poll_interval_s))
        while not stop_requested_fn():
            now_ms = self.clock.server_now_ms()
            if now_ms >= wake_ms:
                break
            has_open_live = self.oco_manager is not None and self._has_open_live_trade() is not None
            if has_open_live:
                self.run_subhourly_watchdog_tick(now_ms=now_ms)
                now_ms = self.clock.server_now_ms()
                if now_ms >= wake_ms:
                    break
                step_s = interval
            else:
                step_s = min(interval, 5.0)
            remaining_s = max(0.0, (wake_ms - now_ms) / 1000.0)
            sleep_s = min(step_s, remaining_s)
            if sleep_s > 0.0:
                self._sleep(sleep_s)
        return target_boundary_ms


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    cfg = load_config()
    settings = cfg.runtime
    strategies_cfg = cfg.strategies
    analyst_cfg = cfg.analyst
    db = Database(settings.db_path)
    db.connect()
    db.migrate()

    public_client, signed_client, _governor, clock = build_clients(cfg)
    exchange_cache = ExchangeInfoCache(
        public_client,
        db,
        cfg.market_data_universe,
        priority_symbols=cfg.execution_universe,
    )
    transport = HttpTelegramTransport(settings.telegram_bot_token.get_secret_value())
    outbox = TelegramOutbox(db, settings.telegram_chat_id, transport=transport)

    orch = QuantOrchestrator(
        settings=settings,
        strategies_cfg=strategies_cfg,
        analyst_cfg=analyst_cfg,
        db=db,
        public_client=public_client,
        signed_client=signed_client,
        clock=clock,
        exchange_cache=exchange_cache,
        outbox=outbox,
    )
    orch.boot_reconcile()

    stop_requested = False

    def _handle_sig(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    try:
        while not stop_requested:
            orch.wait_for_next_cycle_with_watchdog(
                stop_requested_fn=lambda: stop_requested,
                poll_interval_s=settings.watchdog_poll_interval_seconds,
            )
            if stop_requested:
                break
            try:
                rep = orch.run_once()
                logger.info(
                    "Cycle %d complete | mode=%s | maint=%s | halt=%s | cham=%s(%s) | radar=%d/%d",
                    rep.cycle_close_time_ms,
                    rep.mode.value,
                    rep.maintenance_blocked,
                    rep.emergency_halted,
                    rep.chameleon_executed,
                    rep.chameleon_symbol,
                    rep.radar_signals_emitted,
                    rep.radar_signals_resolved,
                )
            except Exception as exc:
                logger.exception("Unhandled error during hourly cycle: %s", exc)
                try:
                    outbox.enqueue(
                        "CYCLE_ERROR",
                        f"⚠️ Erro transitório no ciclo horário ({settings.mode.value}): {exc}",
                    )
                    outbox.flush()
                except Exception:
                    pass
    finally:
        db.close()


if __name__ == "__main__":
    main()
