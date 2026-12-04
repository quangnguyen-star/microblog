#!/usr/bin/env python
from datetime import datetime, timedelta, timezone
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.models import (User, Event, Rsvp, PastEventError, going_counts,
                        RSVP_GOING, RSVP_NOT_GOING)
from config import Config


class RsvpTestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class RsvpModelCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(RsvpTestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.host = self.add_user('host')

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username):
        u = User(username=username, email=username + '@example.com')
        db.session.add(u)
        db.session.commit()
        return u

    def add_event(self, title='Meetup', **delta):
        e = Event(title=title, starts_at=utcnow() + timedelta(**delta),
                  location='Town Hall', author=self.host)
        db.session.add(e)
        db.session.commit()
        return e

    def future(self, title='Meetup', hours=3):
        return self.add_event(title, hours=hours)

    def past(self, title='Old meetup'):
        return self.add_event(title, hours=-3)

    def add_rsvp(self, event, user, status):
        # Bypasses set_rsvp, which refuses past events.
        db.session.add(Rsvp(event=event, user=user, status=status))
        db.session.commit()

    def rsvp_rows(self):
        return db.session.scalars(sa.select(Rsvp)).all()

    def test_rsvp_table_columns(self):
        table = db.metadata.tables['rsvp']
        self.assertEqual(set(table.columns.keys()),
                         {'id', 'event_id', 'user_id', 'status'})
        for name in ['id', 'event_id', 'user_id', 'status']:
            self.assertFalse(table.columns[name].nullable, name)
        self.assertEqual(table.columns['status'].type.length, 10)
        indexed = {col.name for index in table.indexes
                   for col in index.columns}
        self.assertEqual(indexed, {'event_id', 'user_id'})
        uniques = [c for c in table.constraints
                   if isinstance(c, sa.UniqueConstraint)]
        self.assertEqual([c.name for c in uniques], ['uq_rsvp_event_user'])
        self.assertEqual({col.name for col in uniques[0].columns},
                         {'event_id', 'user_id'})
        fk = next(iter(table.columns['event_id'].foreign_keys))
        self.assertEqual(fk.target_fullname, 'event.id')
        self.assertEqual(fk.ondelete, 'CASCADE')

    def test_event_table_is_unchanged(self):
        self.assertEqual(
            set(db.metadata.tables['event'].columns.keys()),
            {'id', 'title', 'starts_at', 'location', 'description',
             'user_id'})

    def test_status_constants(self):
        self.assertEqual(RSVP_GOING, 'going')
        self.assertEqual(RSVP_NOT_GOING, 'not_going')

    def test_second_row_for_same_event_and_user_is_rejected(self):
        e = self.future()
        u = self.add_user('susan')
        self.add_rsvp(e, u, RSVP_GOING)
        db.session.add(Rsvp(event=e, user=u, status=RSVP_NOT_GOING))
        with self.assertRaises(sa.exc.IntegrityError):
            db.session.commit()
        db.session.rollback()
        self.assertEqual(len(self.rsvp_rows()), 1)

    def test_is_upcoming(self):
        self.assertTrue(self.future().is_upcoming())
        self.assertFalse(self.past().is_upcoming())

    def test_set_rsvp_creates_a_row(self):
        e = self.future()
        u = self.add_user('susan')
        rsvp = e.set_rsvp(u, RSVP_GOING)
        self.assertIsInstance(rsvp, Rsvp)
        self.assertEqual(rsvp.status, RSVP_GOING)
        rows = self.rsvp_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].event_id, rows[0].user_id, rows[0].status),
                         (e.id, u.id, RSVP_GOING))
        self.assertEqual(e.rsvp_of(u), rsvp)

    def test_set_rsvp_changes_status_on_the_same_row(self):
        e = self.future()
        u = self.add_user('susan')
        first = e.set_rsvp(u, RSVP_GOING)
        row_id = first.id
        second = e.set_rsvp(u, RSVP_NOT_GOING)
        self.assertEqual(second.id, row_id)
        self.assertEqual(second.status, RSVP_NOT_GOING)
        third = e.set_rsvp(u, RSVP_GOING)
        self.assertEqual(third.id, row_id)
        rows = self.rsvp_rows()
        self.assertEqual([(r.id, r.status) for r in rows],
                         [(row_id, RSVP_GOING)])

    def test_set_rsvp_is_idempotent(self):
        e = self.future()
        u = self.add_user('susan')
        first = e.set_rsvp(u, RSVP_GOING)
        again = e.set_rsvp(u, RSVP_GOING)
        self.assertEqual(again.id, first.id)
        self.assertEqual(len(self.rsvp_rows()), 1)
        self.assertEqual(e.going_count(), 1)

    def test_set_rsvp_rejects_a_bad_status(self):
        e = self.future()
        u = self.add_user('susan')
        for bad in ['maybe', '', 'GOING', None]:
            with self.assertRaises(ValueError):
                e.set_rsvp(u, bad)
        self.assertEqual(self.rsvp_rows(), [])

    def test_bad_status_does_not_alter_an_existing_row(self):
        e = self.future()
        u = self.add_user('susan')
        e.set_rsvp(u, RSVP_GOING)
        with self.assertRaises(ValueError):
            e.set_rsvp(u, 'maybe')
        self.assertEqual(e.rsvp_of(u).status, RSVP_GOING)

    def test_past_event_refuses_set_and_clear(self):
        e = self.past()
        u = self.add_user('susan')
        with self.assertRaises(PastEventError):
            e.set_rsvp(u, RSVP_GOING)
        with self.assertRaises(PastEventError):
            e.clear_rsvp(u)
        self.assertEqual(self.rsvp_rows(), [])

    def test_past_event_leaves_existing_rows_untouched(self):
        e = self.past()
        u = self.add_user('susan')
        self.add_rsvp(e, u, RSVP_GOING)
        with self.assertRaises(PastEventError):
            e.set_rsvp(u, RSVP_NOT_GOING)
        with self.assertRaises(PastEventError):
            e.clear_rsvp(u)
        rows = self.rsvp_rows()
        self.assertEqual([(r.user_id, r.status) for r in rows],
                         [(u.id, RSVP_GOING)])

    def test_event_that_started_a_second_ago_is_past(self):
        e = self.add_event(seconds=-1)
        u = self.add_user('susan')
        with self.assertRaises(PastEventError):
            e.set_rsvp(u, RSVP_GOING)

    def test_clear_rsvp(self):
        e = self.future()
        u = self.add_user('susan')
        other = self.add_user('peter')
        e.set_rsvp(u, RSVP_GOING)
        e.set_rsvp(other, RSVP_GOING)
        self.assertTrue(e.clear_rsvp(u))
        self.assertIsNone(e.rsvp_of(u))
        self.assertIsNotNone(e.rsvp_of(other))
        self.assertEqual(len(self.rsvp_rows()), 1)

    def test_clear_rsvp_without_a_row_returns_false(self):
        e = self.future()
        u = self.add_user('susan')
        self.assertFalse(e.clear_rsvp(u))
        e.set_rsvp(u, RSVP_NOT_GOING)
        self.assertTrue(e.clear_rsvp(u))
        self.assertFalse(e.clear_rsvp(u))

    def test_rsvp_of_is_scoped_to_event_and_user(self):
        e1 = self.future('One')
        e2 = self.future('Two')
        u = self.add_user('susan')
        other = self.add_user('peter')
        r = e1.set_rsvp(u, RSVP_NOT_GOING)
        self.assertEqual(e1.rsvp_of(u), r)
        self.assertIsNone(e1.rsvp_of(other))
        self.assertIsNone(e2.rsvp_of(u))

    def test_author_may_rsvp_to_their_own_event(self):
        e = self.future()
        e.set_rsvp(self.host, RSVP_GOING)
        self.assertEqual(e.going_count(), 1)
        self.assertEqual(db.session.scalars(e.attendees_select()).all(),
                         [self.host])

    def test_going_count_counts_only_going(self):
        e = self.future()
        other_event = self.future('Other')
        for name, status in [('ann', RSVP_GOING), ('bob', RSVP_GOING),
                             ('cat', RSVP_NOT_GOING)]:
            e.set_rsvp(self.add_user(name), status)
        other_event.set_rsvp(self.add_user('dan'), RSVP_GOING)
        self.assertEqual(e.going_count(), 2)
        self.assertEqual(other_event.going_count(), 1)
        self.assertEqual(self.future('Empty').going_count(), 0)

    def test_attendees_select_is_going_only_ordered_by_username(self):
        e = self.future()
        users = {name: self.add_user(name)
                 for name in ['zed', 'amy', 'mia', 'out']}
        e.set_rsvp(users['zed'], RSVP_GOING)
        e.set_rsvp(users['amy'], RSVP_GOING)
        e.set_rsvp(users['mia'], RSVP_GOING)
        e.set_rsvp(users['out'], RSVP_NOT_GOING)
        self.future('Other').set_rsvp(self.add_user('far'), RSVP_GOING)
        attendees = db.session.scalars(e.attendees_select()).all()
        self.assertEqual([u.username for u in attendees],
                         ['amy', 'mia', 'zed'])

    def test_going_counts_is_one_grouped_query(self):
        e1 = self.future('One')
        e2 = self.future('Two')
        e3 = self.future('Three')
        a, b, c = (self.add_user(n) for n in ['ann', 'bob', 'cat'])
        e1.set_rsvp(a, RSVP_GOING)
        e1.set_rsvp(b, RSVP_GOING)
        e1.set_rsvp(c, RSVP_NOT_GOING)
        e2.set_rsvp(c, RSVP_NOT_GOING)
        ids = [e1.id, e2.id, e3.id]
        statements = []

        def record(conn, cursor, statement, *args):
            statements.append(statement)

        engine = db.engine
        sa.event.listen(engine, 'before_cursor_execute', record)
        try:
            counts = going_counts(ids)
        finally:
            sa.event.remove(engine, 'before_cursor_execute', record)
        self.assertEqual(counts, {e1.id: 2, e2.id: 0, e3.id: 0})
        self.assertEqual(len(statements), 1)
        self.assertIn('GROUP BY', statements[0])

    def test_going_counts_of_nothing_is_empty(self):
        self.assertEqual(going_counts([]), {})
        self.assertEqual(going_counts(iter([])), {})

    def test_upcoming_going_select(self):
        u = self.add_user('susan')
        other = self.add_user('peter')
        late = self.add_event('Late', days=9)
        early = self.add_event('Early', days=2)
        tie_a = Event(title='Tie A', starts_at=early.starts_at,
                      location='Hall', author=self.host)
        db.session.add(tie_a)
        db.session.commit()
        declined = self.add_event('Declined', days=3)
        unanswered = self.add_event('Unanswered', days=4)
        gone = self.past('Gone')
        theirs = self.add_event('Theirs', days=5)
        for e in (late, early, tie_a):
            e.set_rsvp(u, RSVP_GOING)
        declined.set_rsvp(u, RSVP_NOT_GOING)
        theirs.set_rsvp(other, RSVP_GOING)
        self.add_rsvp(gone, u, RSVP_GOING)
        mine = db.session.scalars(u.upcoming_going_select()).all()
        self.assertEqual(mine, [early, tie_a, late])
        self.assertNotIn(unanswered, mine)
        self.assertEqual(
            db.session.scalars(other.upcoming_going_select()).all(),
            [theirs])

    def test_deleting_an_event_removes_its_rsvps(self):
        e = self.future()
        keep = self.future('Keep')
        u = self.add_user('susan')
        e.set_rsvp(u, RSVP_GOING)
        e.set_rsvp(self.add_user('peter'), RSVP_NOT_GOING)
        keep.set_rsvp(u, RSVP_GOING)
        db.session.delete(e)
        db.session.commit()
        rows = self.rsvp_rows()
        self.assertEqual([(r.event_id, r.user_id) for r in rows],
                         [(keep.id, u.id)])

    def test_concurrent_first_rsvps_give_one_row(self):
        e = self.future()
        u = self.add_user('susan')
        real = Event.rsvp_of
        calls = []

        def racing(event, user):
            # Another request commits its first RSVP between our lookup and
            # our insert, so this one has to lose the race gracefully.
            calls.append(user.id)
            found = real(event, user)
            if len(calls) == 1:
                db.session.add(Rsvp(event=event, user=user,
                                    status=RSVP_NOT_GOING))
                db.session.commit()
            return found

        with mock.patch.object(Event, 'rsvp_of', racing):
            rsvp = e.set_rsvp(u, RSVP_GOING)
        self.assertEqual(len(calls), 2)
        rows = self.rsvp_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].id, rsvp.id)
        self.assertEqual(rows[0].status, RSVP_GOING)


if __name__ == '__main__':
    unittest.main(verbosity=2)
