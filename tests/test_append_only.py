from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select, update

from oddsmaker.db.append_only import AppendOnlyError, insert_odds_snapshots, insert_predictions
from oddsmaker.db.models import Match, OddsSnapshot, Prediction, Team
from oddsmaker.db.schema import create_all
from oddsmaker.db.session import get_engine, session_scope

KO = datetime(2025, 8, 16, 14, 0, tzinfo=UTC)


@pytest.fixture
def engine(tmp_path):
    eng = get_engine(f"sqlite:///{(tmp_path / 't.db').as_posix()}")
    create_all(eng)
    with session_scope(eng) as s:
        s.add_all([Team(id="a", name="A", league="EPL"), Team(id="b", name="B", league="EPL")])
        s.flush()
        s.add(Match(id=1, league="EPL", season="2526", kickoff_utc=KO, home_id="a", away_id="b"))
    return eng


def _snap(**kw):
    row = dict(match_id=1, source="fdcouk", bookmaker="pinnacle", kind="closing", taken_at=KO,
               home=2.0, draw=3.4, away=4.0)
    row.update(kw)
    return row


def test_reinsert_never_modifies_existing_rows(engine):
    with session_scope(engine) as s:
        assert insert_odds_snapshots(s, [_snap()]) == 1
    with session_scope(engine) as s:
        # Same natural key with different prices: must be ignored, not overwrite.
        assert insert_odds_snapshots(s, [_snap(home=9.9, draw=9.9, away=9.9)]) == 0
        assert insert_odds_snapshots(s, [_snap(kind="pre_close")]) == 1
    with session_scope(engine) as s:
        rows = s.scalars(select(OddsSnapshot).order_by(OddsSnapshot.id)).all()
        assert [(r.kind, r.home) for r in rows] == [("closing", 2.0), ("pre_close", 2.0)]


def test_orm_update_and_delete_are_blocked(engine):
    with session_scope(engine) as s:
        insert_odds_snapshots(s, [_snap()])
    with pytest.raises(AppendOnlyError), session_scope(engine) as s:
        s.scalars(select(OddsSnapshot)).one().home = 5.0
    with pytest.raises(AppendOnlyError), session_scope(engine) as s:
        s.delete(s.scalars(select(OddsSnapshot)).one())
    with pytest.raises(AppendOnlyError), session_scope(engine) as s:
        s.execute(update(OddsSnapshot).values(home=5.0))
    with pytest.raises(AppendOnlyError), session_scope(engine) as s:
        s.execute(delete(OddsSnapshot))
    with session_scope(engine) as s:
        assert s.scalars(select(OddsSnapshot.home)).one() == 2.0


def _pred(**kw):
    p = dict(match_id=1, model_version="test-0", p_model_h=0.5, p_model_d=0.3, p_model_a=0.2,
             p_final_h=0.5, p_final_d=0.3, p_final_a=0.2)
    p.update(kw)
    return Prediction(**p)


def test_predictions_are_insert_only(engine):
    with session_scope(engine) as s:
        assert insert_predictions(s, [_pred()]) == 1
    with pytest.raises(AppendOnlyError), session_scope(engine) as s:
        insert_predictions(s, [s.scalars(select(Prediction)).one()])
    with pytest.raises(AppendOnlyError), session_scope(engine) as s:
        s.scalars(select(Prediction)).one().p_final_h = 0.9
    with pytest.raises(ValueError), session_scope(engine) as s:
        insert_predictions(s, [_pred(model_version="")])
    with session_scope(engine) as s:
        assert s.scalars(select(Prediction.p_final_h)).all() == [0.5]
