"""Regressoes da instrumentacao pre-Gate 6B (k93_candidate_audit, fail-closed, silenciamento do Radar).

Cobrem os defeitos encontrados na revisao do commit e746732:
- `intent.atr14` (campo real: `atr_14`) fazia o passo K9.3 nunca gravar nenhum candidato;
- `rs_12h` lia uma coluna inexistente (valor real: `rs_vol_adjusted_12h`);
- `SAME_CANDLE_STOP` violaria o CHECK de `k93_candidate_audit.status`;
- uma falha isolada abortava todos os demais candidatos/registros.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

import src.main as main_mod
from src.core.binance_client import (
    BookTicker,
    DepthSnapshot,
    ExchangeInfoCache,
    MonotonicClock,
    Priority,
    WeightGovernor,
)
from src.core.config import (
    AnalystConfig,
    BinanceEnv,
    RunMode,
    RuntimeSettings,
    StrategiesConfig,
    load_yaml_strict,
)
from src.core.database import CandleRow, Database, SymbolFilters
from src.main import QuantOrchestrator
from src.notifications.telegram import TelegramOutbox
from src.radar.orderbook_inspector import OrderbookInspector
from src.regimes.regime_detector import MarketRegime
from src.strategies.bull_trend_pullback import BullTrendPullbackStrategy

ONE_HOUR_MS = 3_600_000
T_CLOSE = 1_700_510_400_000  # multiplo de 4h


class _FakePublic:
    """Cliente publico minimo; ask proximo do close para o R fazer sentido."""

    def __init__(self, ask: str = "104.10") -> None:
        self.governor = WeightGovernor()
        self.ask = Decimal(ask)
        self.fail_book_ticker = False

    def get_server_time_ms(self) -> int:
        return T_CLOSE + 2000

    def get_book_ticker(self, symbol: str, *, priority: Priority = Priority.HIGH) -> BookTicker:
        if self.fail_book_ticker:
            raise RuntimeError("book ticker indisponivel")
        return BookTicker(
            symbol=symbol,
            bid=self.ask - Decimal("0.10"),
            bid_qty=Decimal("10"),
            ask=self.ask,
            ask_qty=Decimal("10"),
        )

    def get_depth(self, symbol: str, limit: int = 500) -> DepthSnapshot:  # pragma: no cover
        raise AssertionError("nao deve ser chamado")

    def get_exchange_info(self, symbols: list[str]) -> dict[str, SymbolFilters]:
        return {
            sym: SymbolFilters(
                symbol=sym,
                status="TRADING",
                base_asset=sym.replace("USDT", ""),
                quote_asset="USDT",
                tick_size=Decimal("0.01"),
                step_size=Decimal("0.01"),
                min_qty=Decimal("0.01"),
                min_notional=Decimal("5.00"),
                oco_allowed=True,
                fetched_at_ms=T_CLOSE,
            )
            for sym in symbols
        }


def _make_orch(tmp_path: Path, pub: _FakePublic) -> tuple[QuantOrchestrator, Database]:
    strategies_cfg = StrategiesConfig.model_validate(load_yaml_strict(Path("config/strategies.yaml")))
    analyst_cfg = AnalystConfig.model_validate(load_yaml_strict(Path("config/analyst.yaml")))
    db = Database(tmp_path / "k93.db")
    db.connect()
    db.migrate()
    clock = MonotonicClock(wall=lambda: (T_CLOSE + 2015) / 1000.0)
    clock.sync(pub.get_server_time_ms)
    all_syms = list(
        dict.fromkeys(
            list(strategies_cfg.universe.symbols) + list(analyst_cfg.scanner_universe.symbols) + ["BNBUSDT"]
        )
    )
    ex_cache = ExchangeInfoCache(pub, db, all_syms)  # type: ignore[arg-type]
    ex_cache.refresh_if_stale(T_CLOSE)
    settings = RuntimeSettings(
        mode=RunMode.SHADOW_CHAMELEON,
        binance_env=BinanceEnv.TESTNET,
        telegram_bot_token="123456:TEST_TOKEN",
        telegram_chat_id="999999",
        db_path=tmp_path / "quant.db",
        backup_dir=tmp_path / "backups",
    )
    orch = QuantOrchestrator(
        settings=settings,
        strategies_cfg=strategies_cfg,
        analyst_cfg=analyst_cfg,
        db=db,
        public_client=pub,  # type: ignore[arg-type]
        signed_client=None,
        clock=clock,
        exchange_cache=ex_cache,
        outbox=TelegramOutbox(db, "999999", transport=None),
        orderbook_inspector=OrderbookInspector(analyst_cfg.layer_4_orderbook_live, sleep_fn=lambda _: None),
        sleep_fn=lambda _: None,
    )
    return orch, db


def _k93_row(close_time_ms: int = T_CLOSE, *, drop: tuple[str, ...] = ()) -> pd.Series:
    """Linha que satisfaz todos os filtros K9.3 reais de config/strategies.yaml."""
    data: dict[str, Any] = {
        "open": 100.0,
        "low": 99.5,
        "close": 104.0,
        "atr_14": 2.0,
        "ema_9": 103.0,
        "ema_20": 101.0,
        "ema_50": 100.5,
        "ema_100": 99.0,
        "prev_high_12h": 102.0,
        "adx_14_4h": 25.0,
        "rvol_20": 2.0,
        "tbr": 0.70,
        "rs_vol_adjusted_12h": 3.0,
        "btc_rs_12h": 1.0,
        "btc_regime_4h": "BULL",
        "close_time_ms": float(close_time_ms),
    }
    for key in drop:
        data.pop(key)
    return pd.Series(data)


def _frames(*symbols: str, **kw: Any) -> dict[str, pd.DataFrame]:
    return {s: pd.DataFrame([_k93_row(**kw)]) for s in symbols}


def _run_step(orch: QuantOrchestrator, frames: dict[str, pd.DataFrame], **kw: Any) -> None:
    orch._execute_k93_shadow_audit_step(
        now_ms=T_CLOSE + 3000,
        cycle_close_ms=T_CLOSE,
        aligned_frames=frames,
        regimes={s: MarketRegime.BULL for s in frames},
        chameleon_executed=kw.get("chameleon_executed", False),
        chameleon_symbol=kw.get("chameleon_symbol"),
        slot_occupied_before_step=kw.get("slot_occupied", False),
    )


def _candles(symbol: str, *, high: float, low: float, start_open_ms: int = T_CLOSE) -> CandleRow:
    return CandleRow(
        symbol=symbol,
        interval="1h",
        open_time_ms=start_open_ms,
        close_time_ms=start_open_ms + ONE_HOUR_MS - 1,
        open=104.0,
        high=high,
        low=low,
        close=105.0,
        volume=1000.0,
        quote_volume=104_000.0,
        number_of_trades=300,
        taker_buy_base_volume=500.0,
        taker_buy_quote_volume=52_000.0,
        ingested_at_ms=start_open_ms + ONE_HOUR_MS,
    )


def _rows(db: Database) -> dict[str, Any]:
    with db.read() as conn:
        rows = conn.execute("SELECT * FROM k93_candidate_audit ORDER BY symbol").fetchall()
    return {str(r["symbol"]): r for r in rows}


def test_k93_row_fixture_passes_real_strategy_filters() -> None:
    """Guarda: a linha sintetica realmente e um candidato K9.3 (senao os demais testes seriam vacuos)."""
    strategies_cfg = StrategiesConfig.model_validate(load_yaml_strict(Path("config/strategies.yaml")))
    strat = BullTrendPullbackStrategy.from_config(strategies_cfg.regimes_and_strategies.bull_trend_pullback)
    cand = strat.evaluate_row("SOLUSDT", _k93_row(), MarketRegime.BULL)
    assert cand is not None
    assert cand.atr_14 == 2.0
    assert cand.rs_vol_adjusted_12h == 3.0


def test_fail_closed_when_k93_columns_missing_but_legacy_would_pass() -> None:
    strategies_cfg = StrategiesConfig.model_validate(load_yaml_strict(Path("config/strategies.yaml")))
    cfg = strategies_cfg.regimes_and_strategies.bull_trend_pullback
    row = _k93_row(drop=("prev_high_12h",))
    # Sem a coluna Donchian o runtime (from_config) nao pode cair no ramo legado.
    assert BullTrendPullbackStrategy.from_config(cfg).evaluate_row("SOLUSDT", row, MarketRegime.BULL) is None
    # O construtor direto preserva o comportamento legado dos testes unitarios antigos.
    legacy = BullTrendPullbackStrategy(donchian_lookback_1h=12)
    assert legacy.allow_legacy_fallback is True


def test_k93_step_records_candidates_with_correct_fields(tmp_path: Path) -> None:
    orch, db = _make_orch(tmp_path, _FakePublic(ask="104.10"))
    _run_step(orch, _frames("SOLUSDT", "DOGEUSDT"), chameleon_executed=True, chameleon_symbol="SOLUSDT")
    rows = _rows(db)
    assert set(rows) == {"SOLUSDT", "DOGEUSDT"}

    sol, doge = rows["SOLUSDT"], rows["DOGEUSDT"]
    assert sol["universe_role"] == "EXECUTION"
    assert doge["universe_role"] == "RADAR_ONLY"
    assert sol["was_selected_winner"] == 1 and doge["was_selected_winner"] == 0
    assert sol["status"] == "OPEN"
    assert sol["atr14"] == pytest.approx(2.0)
    assert sol["rs_12h"] == pytest.approx(3.0)  # antes: sempre NULL (coluna errada)
    assert sol["stop_price"] == pytest.approx(104.0 - 3.0 * 2.0)
    assert sol["target_price"] == pytest.approx(104.0 + 6.0 * 2.0)
    assert sol["decision_ask_price"] == pytest.approx(104.10)
    assert sol["anchor_drift_bps"] == pytest.approx((104.10 - 104.0) / 104.0 * 10_000.0)
    assert sol["horizon_end_ms"] == T_CLOSE + 72 * ONE_HOUR_MS
    assert sol["regime_4h"] == "BULL"

    # Idempotente no mesmo fechamento (UNIQUE symbol+signal_close_time_ms / INSERT OR IGNORE).
    _run_step(orch, _frames("SOLUSDT", "DOGEUSDT"))
    assert len(_rows(db)) == 2
    db.close()


def test_k93_step_does_not_touch_execution_tables(tmp_path: Path) -> None:
    orch, db = _make_orch(tmp_path, _FakePublic())
    _run_step(orch, _frames("SOLUSDT"), slot_occupied=True)
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM shadow_trades").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0
    assert _rows(db)["SOLUSDT"]["was_slot_occupied"] == 1
    db.close()


def test_k93_step_survives_book_ticker_failure(tmp_path: Path) -> None:
    pub = _FakePublic()
    pub.fail_book_ticker = True
    orch, db = _make_orch(tmp_path, pub)
    _run_step(orch, _frames("SOLUSDT"))
    row = _rows(db)["SOLUSDT"]
    assert row["decision_ask_price"] is None and row["anchor_drift_bps"] is None
    db.close()


def test_k93_step_resolves_target_and_same_candle_stop(tmp_path: Path) -> None:
    orch, db = _make_orch(tmp_path, _FakePublic(ask="104.00"))
    _run_step(orch, _frames("SOLUSDT", "DOGEUSDT"))
    # SOL: candle seguinte toca o alvo (116) sem tocar o stop (98).
    # DOGE: candle toca alvo e stop no mesmo candle -> resolucao conservadora (STOP + ambiguidade).
    db.upsert_candles(
        [
            _candles("SOLUSDT", high=117.0, low=103.0),
            _candles("DOGEUSDT", high=117.0, low=97.0),
        ]
    )
    _run_step(orch, {})  # so resolve
    rows = _rows(db)
    assert rows["SOLUSDT"]["status"] == "TARGET"
    assert rows["SOLUSDT"]["outcome_r_net"] is not None and rows["SOLUSDT"]["outcome_r_net"] > 0
    assert rows["DOGEUSDT"]["status"] == "STOP"  # antes: violacao de CHECK com SAME_CANDLE_STOP
    assert rows["DOGEUSDT"]["same_candle_ambiguity"] == 1
    assert rows["DOGEUSDT"]["outcome_r_net"] < 0
    db.close()


def test_k93_step_isolates_failure_of_one_symbol(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orch, db = _make_orch(tmp_path, _FakePublic())
    real_eval = BullTrendPullbackStrategy.evaluate_row

    def flaky(self: BullTrendPullbackStrategy, symbol: str, row: pd.Series, regime: MarketRegime, *a: Any, **k: Any):
        if symbol == "SOLUSDT":
            raise RuntimeError("boom")
        return real_eval(self, symbol, row, regime, *a, **k)

    monkeypatch.setattr(BullTrendPullbackStrategy, "evaluate_row", flaky)
    _run_step(orch, _frames("SOLUSDT", "DOGEUSDT"))  # SOL primeiro: nao pode impedir o DOGE
    assert set(_rows(db)) == {"DOGEUSDT"}
    db.close()


def test_k93_step_isolates_failure_of_one_open_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orch, db = _make_orch(tmp_path, _FakePublic(ask="104.00"))
    _run_step(orch, _frames("SOLUSDT", "DOGEUSDT"))
    db.upsert_candles([_candles("SOLUSDT", high=117.0, low=103.0), _candles("DOGEUSDT", high=117.0, low=103.0)])
    real = main_mod.resolve_single_target_horizon
    calls: list[str] = []

    def flaky(**kw: Any):
        calls.append("x")
        if len(calls) == 1:
            raise RuntimeError("boom")
        return real(**kw)

    monkeypatch.setattr(main_mod, "resolve_single_target_horizon", flaky)
    _run_step(orch, {})
    statuses = sorted(str(r["status"]) for r in _rows(db).values())
    assert statuses == ["OPEN", "TARGET"]  # um falhou, o outro resolveu
    db.close()


def test_radar_outcome_only_when_signal_was_queued(tmp_path: Path) -> None:
    from src.auditing.virtual_auditor import VirtualAuditor
    from src.radar.confluence_scorer import score_and_build_signal
    from src.radar.structure_ema import Layer123Score

    orch, db = _make_orch(tmp_path, _FakePublic())
    va = VirtualAuditor(db)

    def _sig(symbol: str):
        l123 = Layer123Score(
            symbol=symbol,
            signal_close_time_ms=T_CLOSE,
            setup="TREND_PULLBACK",
            regime_4h=MarketRegime.BULL,
            score_l1=20,
            score_l2=15,
            score_l3=15,
            subtotal_l1_l3=50,
            close_price=100.0,
            low_price=98.0,
            atr14=2.0,
            features_snapshot={"rvol_1h": 1.5},
        )
        sig = score_and_build_signal(
            l123,
            None,
            entry_ref_price=100.1,
            emitted_at_ms=T_CLOSE + 3000,
            analyst_cfg=orch.analyst_cfg,
            strategies_cfg=orch.strategies_cfg,
            min_score=40,
        )
        assert sig is not None and va.record_signal(sig)
        return sig

    sent, silenced = _sig("SOLUSDT"), _sig("ADAUSDT")
    orch.outbox.enqueue("RADAR_SIGNAL", "x", reply_to_signal_id=sent.signal_id, now_ms=T_CLOSE)
    orch.outbox.enqueue("RADAR_OUTCOME", "y", reply_to_signal_id=silenced.signal_id, now_ms=T_CLOSE)
    assert orch._radar_signal_was_queued(sent.signal_id) is True
    assert orch._radar_signal_was_queued(silenced.signal_id) is False  # RADAR_OUTCOME nao conta
    db.close()
