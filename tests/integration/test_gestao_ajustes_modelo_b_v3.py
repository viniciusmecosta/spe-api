from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from api_workflow_support import DAY, PASSWORD, PERIOD
from sqlalchemy import event, select
from test_api_workflows import api

from app.core.security import get_password_hash
from app.features.adjustments.adjustment_models import AdjustmentRequest
from app.features.adjustments.adjustment_service import adjustment_service
from app.features.daily_summaries.daily_summary_models import DailySummary
from app.features.payroll.payroll_models import PayrollClosure
from app.features.system.system_models import AuditLog
from app.features.time_records.time_record_models import TimeRecord
from app.features.users.user_models import User
from app.shared.enums import AdjustmentStatus, AdjustmentType, UserRole

__all__ = ["api"]
pytestmark = pytest.mark.asyncio


async def _create_user_with_role(
    factory,
    *,
    username: str,
    name: str,
    role: UserRole,
    is_active: bool = True,
) -> int:
    async with factory() as session:
        user = User(
            username=username,
            name=name,
            role=role,
            is_active=is_active,
            password_hash=get_password_hash(PASSWORD),
        )
        session.add(user)
        await session.commit()
        return user.id


async def _seed_40min_excess_scenario(api):
    """Escala 08-12 / 13-17 (480min), batidas 08:00, 12:00, 12:50, 17:30 -> 520 trabalhados (30+10)."""
    user_id = await api.create_employee()
    await api.request(
        "POST",
        "/schedules/bulk",
        json={
            "valid_from": "2026-09-01",
            "valid_until": "2026-09-30",
            "users": [
                {
                    "user_id": user_id,
                    "schedules": [
                        {
                            "day_of_week": 1,
                            "daily_minutes": 480,
                            "entry_1": "08:00",
                            "exit_1": "12:00",
                            "entry_2": "13:00",
                            "exit_2": "17:00",
                            "is_daily_excess_enabled": True,
                        }
                    ],
                }
            ],
        },
    )
    punches = [
        await api.add_punch(user_id, "ENTRY", "08:00"),
        await api.add_punch(user_id, "EXIT", "12:00"),
        await api.add_punch(user_id, "ENTRY", "12:50"),
        await api.add_punch(user_id, "EXIT", "17:30"),
    ]
    adjustments = await api.json(
        "GET",
        "/adjustments",
        params={"scope": "team", "user_id": user_id, "adjustment_type": "DAILY_EXCESS"},
    )
    assert len(adjustments) == 1
    return user_id, punches, adjustments[0]


async def _count_sql_statements(session, coro):
    statements: list[str] = []
    engine = session.bind.sync_engine

    def _record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    try:
        result = await coro
        return result, statements
    finally:
        event.remove(engine, "before_cursor_execute", _record)


async def test_end_to_end_daily_excess_composition_recalculation_and_manager_handoff(
    api, pg_session_factory
):
    user_id, punches, excess = await _seed_40min_excess_scenario(api)
    excess_id = excess["id"]

    # Antes da revisão
    assert excess["manager_name"] is None
    assert excess["metadata_info"] == {
        **excess["metadata_info"],
        "tempo_excedente_minutos": 40,
        "tempo_aprovado_minutos": None,
        "jornada_excedente_minutos": 30,
        "almoco_adiantado_minutos": 10,
        "trabalhado_minutos": 520,
        "expediente_previsto_minutos": 480,
        "periodo_fechado": False,
    }

    history = await api.json("GET", "/reports/history", params={"user_id": user_id, **PERIOD})
    report = await api.json("GET", f"/reports/user/{user_id}", params=PERIOD)
    hist_day = next(d for d in history["days"] if d["date"] == DAY)
    rep_day = next(d for d in report["daily_details"] if d["date"] == DAY)
    for info in (hist_day["daily_excess"], rep_day["daily_excess"]):
        assert info["work_excess_minutes"] == 30
        assert info["work_excess_time"] == "00:30"
        assert info["early_return_minutes"] == 10
        assert info["early_return_time"] == "00:10"
        assert info["total_minutes"] == 40
        assert info["total_time"] == "00:40"

    # Aprovar 30 minutos
    reviewed = await api.json(
        "PUT",
        f"/adjustments/{excess_id}/review",
        json={"status": "APPROVED", "approved_amount_minutes": 30, "comment": "Aprovado parcial"},
    )
    assert reviewed["manager_name"] == "Gestor Sintetico"
    assert reviewed["approved_amount_minutes"] == 30
    assert reviewed["metadata_info"]["jornada_excedente_minutos"] == 30
    assert reviewed["metadata_info"]["almoco_adiantado_minutos"] == 10
    assert reviewed["metadata_info"]["tempo_aprovado_minutos"] == 30

    history_after = await api.json("GET", "/reports/history", params={"user_id": user_id, **PERIOD})
    report_after = await api.json("GET", f"/reports/user/{user_id}", params=PERIOD)
    hist_excess = next(d for d in history_after["days"] if d["date"] == DAY)["daily_excess"]
    rep_excess = next(d for d in report_after["daily_details"] if d["date"] == DAY)["daily_excess"]
    for info in (hist_excess, rep_excess):
        assert info["work_excess_minutes"] == 30
        assert info["work_excess_time"] == "00:30"
        assert info["early_return_minutes"] == 10
        assert info["early_return_time"] == "00:10"
        assert info["approved_minutes"] == 30
        assert info["blocked_minutes"] == 10

    # Alterar batidas atomicamente na mesma transação: 12:50 -> 12:45 e 17:30 -> 17:25
    # (total permanece 40, composição muda de 30+10 para 25+15).
    entry_2, exit_2 = punches[2], punches[3]
    async with pg_session_factory() as session:
        rec_entry = await session.get(TimeRecord, entry_2["id"])
        rec_exit = await session.get(TimeRecord, exit_2["id"])
        rec_entry.record_datetime = datetime.fromisoformat(f"{DAY}T12:45:00-03:00")
        rec_exit.record_datetime = datetime.fromisoformat(f"{DAY}T17:25:00-03:00")
        await session.commit()

    async with pg_session_factory() as session:
        active_excess = list(
            (
                await session.scalars(
                    select(AdjustmentRequest).where(
                        AdjustmentRequest.user_id == user_id,
                        AdjustmentRequest.target_date == date.fromisoformat(DAY),
                        AdjustmentRequest.adjustment_type == AdjustmentType.DAILY_EXCESS,
                        AdjustmentRequest.deleted_at.is_(None),
                    )
                )
            ).all()
        )
        assert len(active_excess) == 1
        assert active_excess[0].id == excess_id
        assert active_excess[0].status == AdjustmentStatus.APPROVED
        assert active_excess[0].approved_amount_minutes == 30

        invalidations = list(
            (
                await session.scalars(
                    select(AuditLog).where(AuditLog.action == "INVALIDATE_DAILY_EXCESS")
                )
            ).all()
        )
        assert invalidations == []

    adj_recalc = await api.json(
        "GET",
        "/adjustments",
        params={"scope": "team", "user_id": user_id, "adjustment_type": "DAILY_EXCESS"},
    )
    assert len(adj_recalc) == 1
    assert adj_recalc[0]["id"] == excess_id
    assert adj_recalc[0]["status"] == "APPROVED"
    assert adj_recalc[0]["approved_amount_minutes"] == 30
    assert adj_recalc[0]["metadata_info"]["jornada_excedente_minutos"] == 25
    assert adj_recalc[0]["metadata_info"]["almoco_adiantado_minutos"] == 15

    history_recalc = await api.json("GET", "/reports/history", params={"user_id": user_id, **PERIOD})
    recalc_excess = next(d for d in history_recalc["days"] if d["date"] == DAY)["daily_excess"]
    assert recalc_excess["work_excess_minutes"] == 25
    assert recalc_excess["work_excess_time"] == "00:25"
    assert recalc_excess["early_return_minutes"] == 15
    assert recalc_excess["early_return_time"] == "00:15"
    assert recalc_excess["approved_minutes"] == 30
    assert recalc_excess["blocked_minutes"] == 10

    # Troca de responsável por outro mantenedor
    await _create_user_with_role(
        pg_session_factory,
        username="outro_mantenedor",
        name="Outro Mantenedor",
        role=UserRole.MAINTAINER,
    )
    other_headers = await api.login("outro_mantenedor")
    reverted = await api.json(
        "PUT",
        f"/adjustments/admin/{excess_id}/revert-status",
        headers=other_headers,
        json={"status": "PENDING", "comment": "Assumindo revisão"},
    )
    assert reverted["manager_name"] == "Outro Mantenedor"
    assert reverted["status"] == "PENDING"


async def test_filters_and_summary_by_user_reconciliation_and_rbac(api, pg_session_factory):
    emp_a_id = await api.create_employee()  # Colaborador Alfa (ativo, >0 ajustes)
    emp_b_id = await _create_user_with_role(
        pg_session_factory,
        username="emp_beta",
        name="Colaborador Beta",
        role=UserRole.EMPLOYEE,
        is_active=True,
    )  # ativo, 0 ajustes
    emp_c_id = await _create_user_with_role(
        pg_session_factory,
        username="emp_gama",
        name="Colaborador Gama",
        role=UserRole.EMPLOYEE,
        is_active=True,
    )  # ativo, empate de pending_count com Alfa, data mais antiga
    emp_inact_pend = await _create_user_with_role(
        pg_session_factory,
        username="emp_inact_pend",
        name="Inativo Pendente",
        role=UserRole.EMPLOYEE,
        is_active=False,
    )
    emp_inact_clean = await _create_user_with_role(
        pg_session_factory,
        username="emp_inact_clean",
        name="Inativo Sem Pendencia",
        role=UserRole.EMPLOYEE,
        is_active=False,
    )
    await _create_user_with_role(
        pg_session_factory,
        username="gestor_area",
        name="Gestor Area",
        role=UserRole.MANAGER,
        is_active=True,
    )
    manager_headers = await api.login("gestor_area")

    async with pg_session_factory() as session:
        session.info["skip_daily_summary_tracking"] = True
        session.add_all(
            [
                # emp_a: 1 DAILY_EXCESS pendente (2026-09-10) + 1 WAIVER aprovado
                AdjustmentRequest(
                    user_id=emp_a_id,
                    adjustment_type=AdjustmentType.DAILY_EXCESS,
                    target_date=date(2026, 9, 10),
                    amount_minutes=30,
                    status=AdjustmentStatus.PENDING,
                ),
                AdjustmentRequest(
                    user_id=emp_a_id,
                    adjustment_type=AdjustmentType.WAIVER,
                    target_date=date(2026, 9, 11),
                    amount_minutes=60,
                    status=AdjustmentStatus.APPROVED,
                ),
                # emp_c: 1 WAIVER pendente mais antigo (2026-09-05) -> desempata antes de emp_a
                AdjustmentRequest(
                    user_id=emp_c_id,
                    adjustment_type=AdjustmentType.WAIVER,
                    target_date=date(2026, 9, 5),
                    amount_minutes=60,
                    status=AdjustmentStatus.PENDING,
                ),
                # inativo com pendência
                AdjustmentRequest(
                    user_id=emp_inact_pend,
                    adjustment_type=AdjustmentType.WAIVER,
                    target_date=date(2026, 9, 12),
                    amount_minutes=30,
                    status=AdjustmentStatus.PENDING,
                ),
                # inativo apenas com histórico
                AdjustmentRequest(
                    user_id=emp_inact_clean,
                    adjustment_type=AdjustmentType.WAIVER,
                    target_date=date(2026, 9, 1),
                    amount_minutes=30,
                    status=AdjustmentStatus.REJECTED,
                ),
                # soft-deleted não conta
                AdjustmentRequest(
                    user_id=emp_b_id,
                    adjustment_type=AdjustmentType.DAILY_EXCESS,
                    target_date=date(2026, 9, 2),
                    amount_minutes=15,
                    status=AdjustmentStatus.PENDING,
                    deleted_at=datetime(2026, 9, 3, tzinfo=UTC),
                ),
            ]
        )
        await session.commit()

    # Filtros user_id e adjustment_type em scope=team vs scope=mine
    team_excess = await api.json(
        "GET",
        "/adjustments",
        params={"scope": "team", "user_id": emp_a_id, "adjustment_type": "DAILY_EXCESS"},
    )
    assert len(team_excess) == 1
    assert team_excess[0]["adjustment_type"] == "DAILY_EXCESS"
    assert team_excess[0]["status"] == "PENDING"

    mine_excess = await api.json(
        "GET",
        "/adjustments",
        headers=api.employee_headers,
        params={"scope": "mine", "adjustment_type": "DAILY_EXCESS"},
    )
    assert mine_excess == []

    mine_waiver = await api.json(
        "GET",
        "/adjustments",
        headers=api.employee_headers,
        params={"scope": "mine", "adjustment_type": "WAIVER"},
    )
    assert len(mine_waiver) == 1
    assert mine_waiver[0]["user_id"] == emp_a_id

    # RBAC em summary-by-user
    await api.request("GET", "/adjustments/summary-by-user", 403, headers=api.employee_headers)
    await api.request("GET", "/adjustments/summary-by-user", 200, headers=manager_headers)
    summary_default = await api.json("GET", "/adjustments/summary-by-user")

    # include_inactive=False: inclui ativos (inclusive emp_b com 0) e inativo com pendência; omite emp_inact_clean
    ids_default = [e["user_id"] for e in summary_default["employees"]]
    assert ids_default == [emp_c_id, emp_a_id, emp_inact_pend, emp_b_id]
    assert summary_default["employees"][-1]["oldest_pending_date"] is None
    assert summary_default["employees"][-1]["pending_count"] == 0
    assert summary_default["employees"][-1]["history_count"] == 0

    # include_inactive=True: inclui emp_inact_clean (NULLS LAST, desempate por nome)
    summary_all = await api.json(
        "GET", "/adjustments/summary-by-user", params={"include_inactive": True}
    )
    ids_all = [e["user_id"] for e in summary_all["employees"]]
    assert emp_inact_clean in ids_all
    assert ids_all == [emp_c_id, emp_a_id, emp_inact_pend, emp_b_id, emp_inact_clean]

    # Reconciliação exata com GET /adjustments?scope=team
    team_pending = await api.json("GET", "/adjustments", params={"scope": "team", "status": "PENDING"})
    team_history = await api.json("GET", "/adjustments", params={"scope": "team", "status": "NOT_PENDING"})
    assert summary_all["total_pending"] == len(team_pending)
    assert summary_all["total_history"] == len(team_history)

    # Filtro por adjustment_type no summary
    summary_excess = await api.json(
        "GET",
        "/adjustments/summary-by-user",
        params={"adjustment_type": "DAILY_EXCESS", "include_inactive": True},
    )
    assert summary_excess["total_pending"] == 1
    assert summary_excess["total_history"] == 0
    assert summary_excess["employees"][0]["user_id"] == emp_a_id


async def test_revert_status_daily_excess_transitions_and_rollback(api, pg_session_factory):
    user_id, _punches, excess = await _seed_40min_excess_scenario(api)
    excess_id = excess["id"]
    target_day = date.fromisoformat(DAY)

    async def _get_state():
        async with pg_session_factory() as session:
            adj = await session.scalar(select(AdjustmentRequest).where(AdjustmentRequest.id == excess_id))
            summary = await session.scalar(
                select(DailySummary).where(
                    DailySummary.user_id == user_id,
                    DailySummary.apuration_date == target_day,
                )
            )
            audits = len(
                list(
                    await session.scalars(
                        select(AuditLog).where(AuditLog.entity_id == excess_id)
                    )
                )
            )
            return adj, summary, audits

    # Prepara como APPROVED com 30
    await api.json(
        "PUT",
        f"/adjustments/{excess_id}/review",
        json={"status": "APPROVED", "approved_amount_minutes": 30},
    )
    adj, summary, _ = await _get_state()
    assert (adj.status, adj.approved_amount_minutes) == (AdjustmentStatus.APPROVED, 30)
    assert (summary.authorized_excess_minutes, summary.accounted_minutes) == (30, 510)

    # APPROVED -> PENDING
    res = await api.json(
        "PUT",
        f"/adjustments/admin/{excess_id}/revert-status",
        json={"status": "PENDING", "comment": "Volta para pendente"},
    )
    assert res["approved_amount_minutes"] is None
    adj, summary, _ = await _get_state()
    assert (adj.status, adj.approved_amount_minutes) == (AdjustmentStatus.PENDING, None)
    assert summary.authorized_excess_minutes == 0

    # PENDING -> APPROVED com 30
    res = await api.json(
        "PUT",
        f"/adjustments/admin/{excess_id}/revert-status",
        json={"status": "APPROVED", "comment": "Reaprova 30", "approved_amount_minutes": 30},
    )
    assert res["approved_amount_minutes"] == 30
    adj, summary, _ = await _get_state()
    assert (summary.authorized_excess_minutes, summary.accounted_minutes) == (30, 510)

    # APPROVED -> REJECTED
    res = await api.json(
        "PUT",
        f"/adjustments/admin/{excess_id}/revert-status",
        json={"status": "REJECTED", "comment": "Rejeita tudo"},
    )
    assert res["approved_amount_minutes"] == 0
    adj, summary, _ = await _get_state()
    assert (summary.authorized_excess_minutes, summary.accounted_minutes) == (0, 480)

    # REJECTED -> APPROVED omitindo approved_amount_minutes -> aprova total (40)
    res = await api.json(
        "PUT",
        f"/adjustments/admin/{excess_id}/revert-status",
        json={"status": "APPROVED", "comment": "Aprova integral"},
    )
    assert res["approved_amount_minutes"] == 40
    adj, summary, _ = await _get_state()
    assert (summary.authorized_excess_minutes, summary.accounted_minutes) == (40, 520)

    # APPROVED -> REJECTED e depois REJECTED -> APPROVED com 0
    await api.json(
        "PUT",
        f"/adjustments/admin/{excess_id}/revert-status",
        json={"status": "REJECTED", "comment": "Rejeita novamente"},
    )
    res = await api.json(
        "PUT",
        f"/adjustments/admin/{excess_id}/revert-status",
        json={"status": "APPROVED", "comment": "Aprova zerado", "approved_amount_minutes": 0},
    )
    assert res["approved_amount_minutes"] == 0
    adj, summary, _ = await _get_state()
    assert (summary.authorized_excess_minutes, summary.accounted_minutes) == (0, 480)

    # APPROVED -> REJECTED e REJECTED -> APPROVED com 41 -> 400 + rollback intacto
    await api.json(
        "PUT",
        f"/adjustments/admin/{excess_id}/revert-status",
        json={"status": "REJECTED", "comment": "Volta a rejeitado"},
    )
    before_adj, before_sum, before_audits = await _get_state()
    await api.request(
        "PUT",
        f"/adjustments/admin/{excess_id}/revert-status",
        400,
        json={"status": "APPROVED", "comment": "Acima do limite", "approved_amount_minutes": 41},
    )
    after_adj, after_sum, after_audits = await _get_state()
    assert after_adj.status == before_adj.status == AdjustmentStatus.REJECTED
    assert after_adj.approved_amount_minutes == before_adj.approved_amount_minutes == 0
    assert after_sum.authorized_excess_minutes == before_sum.authorized_excess_minutes == 0
    assert after_sum.accounted_minutes == before_sum.accounted_minutes == 480
    assert after_audits == before_audits

    # approved_amount_minutes = -1 -> 422
    await api.request(
        "PUT",
        f"/adjustments/admin/{excess_id}/revert-status",
        422,
        json={"status": "APPROVED", "comment": "Negativo", "approved_amount_minutes": -1},
    )

    # Folha fechada -> 400 + rollback intacto
    async with pg_session_factory() as session:
        session.info["skip_daily_summary_tracking"] = True
        manager = await session.scalar(select(User).where(User.username == "qa_root"))
        session.add(
            PayrollClosure(
                month=9,
                year=2026,
                is_closed=True,
                closed_by_user_id=manager.id,
            )
        )
        await session.commit()

    before_adj, before_sum, before_audits = await _get_state()
    await api.request(
        "PUT",
        f"/adjustments/admin/{excess_id}/revert-status",
        400,
        json={"status": "APPROVED", "comment": "Folha fechada", "approved_amount_minutes": 20},
    )
    after_adj, after_sum, after_audits = await _get_state()
    assert after_adj.status == before_adj.status
    assert after_adj.approved_amount_minutes == before_adj.approved_amount_minutes
    assert after_sum.authorized_excess_minutes == before_sum.authorized_excess_minutes
    assert after_audits == before_audits


async def test_payroll_closure_flags_legacy_read_and_sql_query_counts(api, pg_session_factory):
    user_id = await api.create_employee()

    async with pg_session_factory() as session:
        session.info["skip_daily_summary_tracking"] = True
        manager = await session.scalar(select(User).where(User.username == "qa_root"))
        # Folhas: 2025-05 fechada, 2025-06 fechamento soft-deleted (aberta), 2026-01 aberta
        session.add_all(
            [
                PayrollClosure(month=5, year=2025, is_closed=True, closed_by_user_id=manager.id),
                PayrollClosure(
                    month=6,
                    year=2025,
                    is_closed=True,
                    closed_by_user_id=manager.id,
                    deleted_at=datetime(2025, 7, 1, tzinfo=UTC),
                    deleted_by=manager.id,
                ),
            ]
        )

        # Legados (sem gravar nada ao ler)
        legacy_two = AdjustmentRequest(
            user_id=user_id,
            adjustment_type=AdjustmentType.DAILY_EXCESS,
            target_date=date(2025, 5, 10),
            amount_minutes=40,
            work_excess_minutes=None,
            early_return_minutes=None,
            reason_text="Excedente automático detectado: 25min de jornada excedente, 15min de almoço adiantado",
        )
        legacy_one = AdjustmentRequest(
            user_id=user_id,
            adjustment_type=AdjustmentType.DAILY_EXCESS,
            target_date=date(2025, 6, 11),
            amount_minutes=20,
            work_excess_minutes=None,
            early_return_minutes=None,
            reason_text="Excedente automático detectado: 20min de almoço adiantado",
        )
        legacy_invalid = AdjustmentRequest(
            user_id=user_id,
            adjustment_type=AdjustmentType.DAILY_EXCESS,
            target_date=date(2026, 1, 12),
            amount_minutes=30,
            work_excess_minutes=None,
            early_return_minutes=None,
            reason_text="Motivo livre legado",
        )
        legacy_col_wins = AdjustmentRequest(
            user_id=user_id,
            adjustment_type=AdjustmentType.DAILY_EXCESS,
            target_date=date(2026, 2, 13),
            amount_minutes=40,
            work_excess_minutes=12,
            early_return_minutes=28,
            reason_text="Excedente automático detectado: 30min de jornada excedente, 10min de almoço adiantado",
        )
        session.add_all([legacy_two, legacy_one, legacy_invalid, legacy_col_wins])
        session.add_all(
            [
                DailySummary(
                    user_id=user_id,
                    apuration_date=date(2025, 5, 10),
                    worked_minutes=Decimal(520),
                    expected_minutes=Decimal(480),
                    excess_minutes=Decimal(40),
                    work_excess_minutes=Decimal(0),
                    early_return_minutes=Decimal(0),
                ),
                DailySummary(
                    user_id=user_id,
                    apuration_date=date(2025, 6, 11),
                    worked_minutes=Decimal(500),
                    expected_minutes=Decimal(480),
                    excess_minutes=Decimal(20),
                    work_excess_minutes=Decimal(0),
                    early_return_minutes=Decimal(0),
                ),
                DailySummary(
                    user_id=user_id,
                    apuration_date=date(2026, 1, 12),
                    worked_minutes=Decimal(510),
                    expected_minutes=Decimal(480),
                    excess_minutes=Decimal(30),
                    work_excess_minutes=Decimal(0),
                    early_return_minutes=Decimal(0),
                ),
            ]
        )
        await session.commit()
        legacy_ids = {
            "two": legacy_two.id,
            "one": legacy_one.id,
            "invalid": legacy_invalid.id,
            "col_wins": legacy_col_wins.id,
        }

    # Verifica leitura via API
    items = await api.json(
        "GET",
        "/adjustments",
        params={"scope": "team", "user_id": user_id, "adjustment_type": "DAILY_EXCESS"},
    )
    by_id = {item["id"]: item for item in items}

    assert by_id[legacy_ids["two"]]["metadata_info"]["periodo_fechado"] is True
    assert by_id[legacy_ids["two"]]["metadata_info"]["jornada_excedente_minutos"] == 25
    assert by_id[legacy_ids["two"]]["metadata_info"]["almoco_adiantado_minutos"] == 15

    assert by_id[legacy_ids["one"]]["metadata_info"]["periodo_fechado"] is False
    assert by_id[legacy_ids["one"]]["metadata_info"]["jornada_excedente_minutos"] == 0
    assert by_id[legacy_ids["one"]]["metadata_info"]["almoco_adiantado_minutos"] == 20

    assert by_id[legacy_ids["invalid"]]["metadata_info"]["periodo_fechado"] is False
    assert by_id[legacy_ids["invalid"]]["metadata_info"]["jornada_excedente_minutos"] is None
    assert by_id[legacy_ids["invalid"]]["metadata_info"]["almoco_adiantado_minutos"] is None

    assert by_id[legacy_ids["col_wins"]]["metadata_info"]["jornada_excedente_minutos"] == 12
    assert by_id[legacy_ids["col_wins"]]["metadata_info"]["almoco_adiantado_minutos"] == 28

    # Garante que leitura não gravou backfill no banco
    async with pg_session_factory() as session:
        two_db = await session.get(AdjustmentRequest, legacy_ids["two"])
        assert (two_db.work_excess_minutes, two_db.early_return_minutes) == (None, None)
        sum_two = await session.scalar(
            select(DailySummary).where(
                DailySummary.user_id == user_id,
                DailySummary.apuration_date == date(2025, 5, 10),
            )
        )
        assert (sum_two.work_excess_minutes, sum_two.early_return_minutes) == (0, 0)

    # Contagem SQL em PG 17: summary-by-user = 1 query; _enrich_adjustments_with_records = 3 queries (1 vs 100)
    async with pg_session_factory() as session:
        session.info["skip_daily_summary_tracking"] = True
        extra_adjustments = []
        for idx in range(100):
            yr = 2024 + (idx % 3)
            mo = 1 + (idx % 12)
            dy = 1 + (idx % 28)
            extra_adjustments.append(
                AdjustmentRequest(
                    user_id=user_id,
                    adjustment_type=AdjustmentType.DAILY_EXCESS,
                    target_date=date(yr, mo, dy),
                    amount_minutes=30,
                    work_excess_minutes=20,
                    early_return_minutes=10,
                )
            )
        session.add_all(extra_adjustments)
        await session.commit()

    async with pg_session_factory() as session:
        _summary, summary_stmts = await _count_sql_statements(
            session, adjustment_service.get_summary_by_user(session)
        )
        assert len(summary_stmts) == 1, f"Esperava 1 SQL, obteve {len(summary_stmts)}"

        loaded_100 = list(
            (
                await session.scalars(
                    select(AdjustmentRequest)
                    .where(
                        AdjustmentRequest.user_id == user_id,
                        AdjustmentRequest.adjustment_type == AdjustmentType.DAILY_EXCESS,
                        AdjustmentRequest.target_date >= date(2024, 1, 1),
                    )
                    .limit(100)
                )
            ).all()
        )
        assert len(loaded_100) == 100

        _, stmts_1 = await _count_sql_statements(
            session, adjustment_service._enrich_adjustments_with_records(session, loaded_100[:1])
        )
        _, stmts_100 = await _count_sql_statements(
            session, adjustment_service._enrich_adjustments_with_records(session, loaded_100)
        )
        assert len(stmts_1) == 3, f"Esperava 3 SQLs para 1 ajuste, obteve {len(stmts_1)}"
        assert len(stmts_100) == 3, f"Esperava 3 SQLs para 100 ajustes, obteve {len(stmts_100)}"
