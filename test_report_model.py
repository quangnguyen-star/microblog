#!/usr/bin/env python
from datetime import datetime
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from flask_migrate import downgrade, upgrade
import sqlalchemy as sa
import sqlalchemy.orm as so
from sqlalchemy.dialects import postgresql
from app import create_app, db
from app.models import (AlreadyReportedError, Bookmark, OwnPostReportError,
                        PaginatedAPIMixin, Post, REPORT_DISMISSED,
                        REPORT_HIDDEN, REPORT_OPEN, REPORT_REASONS, Report,
                        ReportResolvedError, User)
from app.post_search import parse_search_args, search_query
from config import Config

MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              'migrations')
REPORTS_REVISION = 'e8b3d6f1a4c2'
PARENT_REVISION = 'd5f9b2c7a3e8'

T_EARLY = datetime(2026, 11, 30, 9, 0, 0)
T0 = datetime(2026, 12, 1, 9, 0, 0)
T1 = datetime(2026, 12, 1, 10, 0, 0)
T2 = datetime(2026, 12, 1, 11, 0, 0)


class ReportTestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'


class ReportModelCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(ReportTestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.author = self.add_user('author')

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username):
        u = User(username=username, email=username + '@example.com')
        db.session.add(u)
        db.session.commit()
        return u

    def add_post(self, body='hello', author=None, timestamp=T0):
        p = Post(body=body, author=author or self.author, timestamp=timestamp)
        db.session.add(p)
        db.session.commit()
        return p

    def add_report(self, reporter, post, timestamp=T0, reason='spam',
                   note=None):
        # Bypasses User.report_post so a test can choose the timestamp.
        r = Report(reporter=reporter, post=post, reason=reason, note=note,
                   timestamp=timestamp)
        db.session.add(r)
        db.session.commit()
        return r

    def report_rows(self):
        return db.session.scalars(sa.select(Report).order_by(Report.id)).all()

    def statuses(self, *reports):
        return [db.session.get(Report, r.id).status for r in reports]

    def bodies(self, select):
        return [p.body for p in db.session.scalars(select)]

    def search_bodies(self, viewer, q='hello'):
        criteria = parse_search_args({'q': q})
        return self.bodies(search_query(criteria, viewer))

    def test_report_table_columns(self):
        table = db.metadata.tables['report']
        self.assertEqual(
            set(table.columns.keys()),
            {'id', 'post_id', 'reporter_id', 'reason', 'note', 'status',
             'timestamp'})
        for name in ['id', 'post_id', 'reporter_id', 'reason', 'status',
                     'timestamp']:
            self.assertFalse(table.columns[name].nullable, name)
        self.assertTrue(table.columns['note'].nullable)
        self.assertEqual(table.columns['reason'].type.length, 20)
        self.assertEqual(table.columns['note'].type.length, 300)
        self.assertEqual(table.columns['status'].type.length, 10)
        indexed = {col.name for index in table.indexes
                   for col in index.columns}
        self.assertEqual(indexed, {'post_id', 'reporter_id'})
        uniques = [c for c in table.constraints
                   if isinstance(c, sa.UniqueConstraint)]
        self.assertEqual([c.name for c in uniques],
                         ['uq_report_reporter_post'])
        self.assertEqual({col.name for col in uniques[0].columns},
                         {'reporter_id', 'post_id'})

    def test_foreign_keys_cascade_from_the_post_only(self):
        table = db.metadata.tables['report']
        fks = {fk.parent.name: fk for fk in table.foreign_keys}
        self.assertEqual(set(fks), {'post_id', 'reporter_id'})
        self.assertEqual(fks['post_id'].target_fullname, 'post.id')
        self.assertEqual(fks['post_id'].ondelete, 'CASCADE')
        self.assertEqual(fks['reporter_id'].target_fullname, 'user.id')
        self.assertIsNone(fks['reporter_id'].ondelete)

    def test_moderator_and_hidden_columns_are_not_null_booleans(self):
        for table, name in [('user', 'is_moderator'), ('post', 'hidden')]:
            column = db.metadata.tables[table].columns[name]
            self.assertIsInstance(column.type, sa.Boolean, name)
            self.assertFalse(column.nullable, name)
            self.assertIsNotNone(column.server_default, name)
            ddl = str(sa.schema.CreateTable(
                db.metadata.tables[table]).compile(
                    dialect=postgresql.dialect()))
            self.assertIn(f'{name} BOOLEAN DEFAULT false NOT NULL', ddl)

    def test_rows_without_the_new_columns_default_to_false_on_sqlite(self):
        db.session.execute(sa.text(
            'INSERT INTO "user" (username, email) '
            "VALUES ('john', 'john@example.com')"))
        john = db.session.scalar(sa.select(User).where(
            User.username == 'john'))
        db.session.execute(
            sa.text('INSERT INTO post (body, timestamp, user_id) '
                    "VALUES ('raw', '2026-12-01 09:00:00.000000', :uid)"),
            {'uid': john.id})
        post = db.session.scalar(sa.select(Post).where(Post.body == 'raw'))
        self.assertIs(john.is_moderator, False)
        self.assertIs(post.hidden, False)
        self.assertIs(self.author.is_moderator, False)
        self.assertIs(self.add_post().hidden, False)

    def test_second_row_for_same_reporter_and_post_is_rejected(self):
        u = self.add_user('susan')
        p = self.add_post()
        self.add_report(u, p)
        db.session.add(Report(reporter=u, post=p, reason='other'))
        with self.assertRaises(sa.exc.IntegrityError):
            db.session.commit()
        db.session.rollback()
        self.assertEqual(len(self.report_rows()), 1)

    def test_report_is_a_paginated_api_model(self):
        self.assertTrue(issubclass(Report, PaginatedAPIMixin))
        self.assertEqual(REPORT_REASONS, ('spam', 'harassment', 'other'))
        self.assertEqual((REPORT_OPEN, REPORT_HIDDEN, REPORT_DISMISSED),
                         ('open', 'hidden', 'dismissed'))

    def test_report_post_creates_an_open_report(self):
        u = self.add_user('susan')
        p = self.add_post()
        report = u.report_post(p, 'harassment', 'rude to me')
        self.assertIsInstance(report, Report)
        rows = self.report_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].id, report.id)
        self.assertEqual(rows[0].post_id, p.id)
        self.assertEqual(rows[0].reporter_id, u.id)
        self.assertEqual(rows[0].reason, 'harassment')
        self.assertEqual(rows[0].note, 'rude to me')
        self.assertEqual(rows[0].status, REPORT_OPEN)
        self.assertIsInstance(rows[0].timestamp, datetime)
        self.assertIs(u.has_reported(p), True)

    def test_every_listed_reason_is_accepted(self):
        for reason in REPORT_REASONS:
            reporter = self.add_user('reporter-' + reason)
            report = reporter.report_post(self.add_post(), reason, None)
            self.assertEqual(report.reason, reason)

    def test_note_is_trimmed_and_an_empty_note_is_stored_as_null(self):
        cases = [('  padded note \n', 'padded note'), ('', None),
                 ('   \n\t ', None), (None, None)]
        for i, (given, stored) in enumerate(cases):
            reporter = self.add_user(f'reporter{i}')
            report = reporter.report_post(self.add_post(), 'spam', given)
            self.assertEqual(db.session.get(Report, report.id).note, stored,
                             repr(given))

    def test_a_bad_reason_raises_value_error_and_stores_nothing(self):
        u = self.add_user('susan')
        p = self.add_post()
        for reason in ['', 'Spam', 'SPAM', 'abuse', None, ' spam']:
            with self.assertRaises(ValueError, msg=repr(reason)):
                u.report_post(p, reason, None)
        self.assertEqual(self.report_rows(), [])
        self.assertIs(u.has_reported(p), False)

    def test_reporting_your_own_post_raises_and_stores_nothing(self):
        p = self.add_post()
        with self.assertRaises(OwnPostReportError):
            self.author.report_post(p, 'spam', None)
        self.assertEqual(self.report_rows(), [])

    def test_reporting_a_post_twice_raises_and_keeps_the_first_report(self):
        u = self.add_user('susan')
        p = self.add_post()
        first = u.report_post(p, 'spam', 'first')
        with self.assertRaises(AlreadyReportedError):
            u.report_post(p, 'harassment', 'second')
        rows = self.report_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].id, first.id)
        self.assertEqual((rows[0].reason, rows[0].note), ('spam', 'first'))

    def test_a_repeat_report_is_refused_even_after_resolution(self):
        u1 = self.add_user('susan')
        u2 = self.add_user('betty')
        p = self.add_post()
        q = self.add_post('other')
        u1.report_post(p, 'spam', None).dismiss()
        u2.report_post(q, 'spam', None).hide()
        with self.assertRaises(AlreadyReportedError):
            u1.report_post(p, 'spam', None)
        with self.assertRaises(AlreadyReportedError):
            u2.report_post(q, 'other', None)
        self.assertEqual(len(self.report_rows()), 2)

    def test_reports_are_per_reporter_and_per_post(self):
        u1 = self.add_user('susan')
        u2 = self.add_user('betty')
        p = self.add_post()
        q = self.add_post('other')
        u1.report_post(p, 'spam', None)
        u2.report_post(p, 'spam', None)
        u1.report_post(q, 'spam', None)
        self.assertEqual(len(self.report_rows()), 3)
        self.assertIs(u2.has_reported(q), False)

    def test_losing_a_duplicate_insert_race_is_already_reported(self):
        u = self.add_user('susan')
        p = self.add_post()
        real = User.has_reported
        calls = []

        def racing(user, post):
            # Another request commits the first report between our lookup
            # and our insert, so this one has to lose the race gracefully.
            calls.append(post.id)
            found = real(user, post)
            if len(calls) == 1:
                db.session.add(Report(reporter=user, post=post, reason='spam',
                                      timestamp=T0))
                db.session.commit()
            return found

        with mock.patch.object(User, 'has_reported', racing):
            with self.assertRaises(AlreadyReportedError):
                u.report_post(p, 'harassment', 'late')
        rows = self.report_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].reason, rows[0].timestamp), ('spam', T0))
        self.assertIs(u.has_reported(p), True)

    def test_an_integrity_error_without_a_row_is_not_swallowed(self):
        u = self.add_user('susan')
        p = self.add_post()
        error = sa.exc.IntegrityError('INSERT', {}, Exception('boom'))
        with mock.patch.object(db.session, 'commit', side_effect=error):
            with self.assertRaises(sa.exc.IntegrityError):
                u.report_post(p, 'spam', None)
        self.assertEqual(self.report_rows(), [])
        self.assertIsInstance(u.report_post(p, 'spam', None), Report)

    def test_hide_resolves_every_open_report_on_the_post_and_hides_it(self):
        u1 = self.add_user('susan')
        u2 = self.add_user('betty')
        u3 = self.add_user('carol')
        p = self.add_post()
        q = self.add_post('other')
        r1 = u1.report_post(p, 'spam', None)
        r2 = u2.report_post(p, 'other', None)
        r3 = u3.report_post(p, 'harassment', None)
        other = u1.report_post(q, 'spam', None)
        r2.hide()
        self.assertEqual(self.statuses(r1, r2, r3), [REPORT_HIDDEN] * 3)
        self.assertEqual(self.statuses(other), [REPORT_OPEN])
        self.assertIs(db.session.get(Post, p.id).hidden, True)
        self.assertIs(db.session.get(Post, q.id).hidden, False)

    def test_hide_leaves_an_earlier_dismissal_alone(self):
        u1 = self.add_user('susan')
        u2 = self.add_user('betty')
        p = self.add_post()
        dismissed = u1.report_post(p, 'spam', None)
        dismissed.dismiss()
        open_one = u2.report_post(p, 'spam', None)
        open_one.hide()
        self.assertEqual(self.statuses(dismissed, open_one),
                         [REPORT_DISMISSED, REPORT_HIDDEN])
        self.assertIs(db.session.get(Post, p.id).hidden, True)

    def test_dismiss_resolves_only_that_report_and_keeps_the_post_visible(
            self):
        u1 = self.add_user('susan')
        u2 = self.add_user('betty')
        p = self.add_post()
        r1 = u1.report_post(p, 'spam', None)
        r2 = u2.report_post(p, 'spam', None)
        r1.dismiss()
        self.assertEqual(self.statuses(r1, r2),
                         [REPORT_DISMISSED, REPORT_OPEN])
        self.assertIs(db.session.get(Post, p.id).hidden, False)

    def test_dismiss_never_unhides_a_hidden_post(self):
        u1 = self.add_user('susan')
        u2 = self.add_user('betty')
        p = self.add_post()
        u1.report_post(p, 'spam', None).hide()
        late = u2.report_post(p, 'spam', None)
        late.dismiss()
        self.assertEqual(self.statuses(late), [REPORT_DISMISSED])
        self.assertIs(db.session.get(Post, p.id).hidden, True)

    def test_a_resolved_report_cannot_be_resolved_again(self):
        u = self.add_user('susan')
        for first in ('hide', 'dismiss'):
            for second in ('hide', 'dismiss'):
                p = self.add_post(f'{first}-{second}')
                report = u.report_post(p, 'spam', None)
                getattr(report, first)()
                settled = db.session.get(Report, report.id).status
                hidden = db.session.get(Post, p.id).hidden
                with self.assertRaises(ReportResolvedError,
                                       msg=(first, second)):
                    getattr(report, second)()
                self.assertEqual(report.status, settled)
                self.assertEqual(db.session.get(Post, p.id).hidden, hidden)

    def test_a_failed_hide_does_not_hide_the_post(self):
        u = self.add_user('susan')
        p = self.add_post()
        report = u.report_post(p, 'spam', None)
        report.dismiss()
        with self.assertRaises(ReportResolvedError):
            report.hide()
        self.assertIs(db.session.get(Post, p.id).hidden, False)
        self.assertEqual(self.statuses(report), [REPORT_DISMISSED])

    def test_a_report_resolved_elsewhere_is_caught_by_the_database_guard(self):
        u = self.add_user('susan')
        for action in ('hide', 'dismiss'):
            p = self.add_post(action)
            report = u.report_post(p, 'spam', None)
            # A second moderator resolves it after this one loaded it, so
            # the status held in memory still says open.
            db.session.execute(
                sa.update(Report).where(Report.id == report.id)
                .values(status=REPORT_DISMISSED))
            db.session.commit()
            so.attributes.set_committed_value(report, 'status', REPORT_OPEN)
            self.assertEqual(report.status, REPORT_OPEN)
            with self.assertRaises(ReportResolvedError, msg=action):
                getattr(report, action)()
            self.assertEqual(self.statuses(report), [REPORT_DISMISSED])
            self.assertIs(db.session.get(Post, p.id).hidden, False)

    def test_open_select_lists_open_reports_oldest_first(self):
        u1 = self.add_user('susan')
        u2 = self.add_user('betty')
        u3 = self.add_user('carol')
        p1 = self.add_post('one')
        p2 = self.add_post('two')
        p3 = self.add_post('three')
        newest = self.add_report(u1, p1, T2)
        tie_a = self.add_report(u2, p1, T1)
        tie_b = self.add_report(u3, p1, T1)
        oldest = self.add_report(u1, p2, T0)
        resolved = self.add_report(u1, p3, T0)
        resolved.dismiss()
        ids = [r.id for r in db.session.scalars(Report.open_select())]
        self.assertEqual(ids, [oldest.id, tie_a.id, tie_b.id, newest.id])

    def test_open_select_is_empty_when_nothing_is_open(self):
        self.assertEqual(db.session.scalars(Report.open_select()).all(), [])
        u = self.add_user('susan')
        u.report_post(self.add_post(), 'spam', None).hide()
        self.assertEqual(db.session.scalars(Report.open_select()).all(), [])

    def test_to_dict_shape(self):
        u = self.add_user('susan')
        p = self.add_post('a questionable post')
        report = self.add_report(u, p, T0, 'harassment', 'please look')
        self.assertEqual(report.to_dict(), {
            'id': report.id,
            'post': {
                'id': p.id,
                'body': 'a questionable post',
                'author': {'id': self.author.id, 'username': 'author'},
            },
            'reporter': {'id': u.id, 'username': 'susan'},
            'reason': 'harassment',
            'note': 'please look',
            'status': 'open',
            'timestamp': '2026-12-01T09:00:00+00:00',
        })

    def test_to_dict_reports_a_missing_note_as_none_and_the_new_status(self):
        u = self.add_user('susan')
        report = u.report_post(self.add_post(), 'spam', '  ')
        report.hide()
        data = report.to_dict()
        self.assertIsNone(data['note'])
        self.assertEqual(data['status'], 'hidden')
        self.assertTrue(data['timestamp'].endswith('+00:00'))
        self.assertNotIn('hidden', data['post'])

    def test_post_to_dict_is_unchanged(self):
        p = self.add_post()
        self.assertEqual(
            set(p.to_dict()),
            {'id', 'body', 'timestamp', 'language', 'author'})

    def test_following_posts_omits_hidden_posts_except_for_the_author(self):
        viewer = self.add_user('viewer')
        viewer.follow(self.author)
        db.session.commit()
        self.add_post('visible', timestamp=T0)
        hidden = self.add_post('hidden', timestamp=T1)
        mine = self.add_post('mine', author=viewer, timestamp=T2)
        reporter = self.add_user('reporter')
        reporter.report_post(hidden, 'spam', None).hide()
        self.assertEqual(self.bodies(viewer.following_posts()),
                         ['mine', 'visible'])
        self.assertEqual(self.bodies(self.author.following_posts()),
                         ['hidden', 'visible'])
        self.assertEqual(self.bodies(reporter.following_posts()), [])
        mine_report = reporter.report_post(mine, 'other', None)
        mine_report.hide()
        self.assertEqual(self.bodies(viewer.following_posts()),
                         ['mine', 'visible'])

    def test_bookmarked_posts_omit_hidden_posts_except_for_the_author(self):
        viewer = self.add_user('viewer')
        reporter = self.add_user('reporter')
        kept = self.add_post('kept')
        gone = self.add_post('gone')
        viewer.bookmark(kept)
        viewer.bookmark(gone)
        self.author.bookmark(gone)
        reporter.report_post(gone, 'spam', None).hide()
        self.assertEqual(self.bodies(viewer.bookmarked_posts_select()),
                         ['kept'])
        self.assertEqual(self.bodies(self.author.bookmarked_posts_select()),
                         ['gone'])
        saved = db.session.scalars(sa.select(Bookmark)).all()
        self.assertEqual(len(saved), 3)

    def test_search_omits_hidden_posts_except_for_the_author(self):
        viewer = self.add_user('viewer')
        reporter = self.add_user('reporter')
        self.add_post('hello kept', timestamp=T0)
        gone = self.add_post('hello gone', timestamp=T1)
        reporter.report_post(gone, 'spam', None).hide()
        self.assertEqual(self.search_bodies(viewer), ['hello kept'])
        self.assertEqual(self.search_bodies(self.author),
                         ['hello gone', 'hello kept'])
        followed = parse_search_args({'q': 'hello', 'followed': '1'})
        viewer.follow(self.author)
        db.session.commit()
        self.assertEqual(self.bodies(search_query(followed, viewer)),
                         ['hello kept'])

    def test_a_dismissed_report_keeps_the_post_in_every_list(self):
        viewer = self.add_user('viewer')
        reporter = self.add_user('reporter')
        viewer.follow(self.author)
        post = self.add_post('hello again')
        viewer.bookmark(post)
        db.session.commit()
        reporter.report_post(post, 'spam', None).dismiss()
        self.assertEqual(self.bodies(viewer.following_posts()),
                         ['hello again'])
        self.assertEqual(self.bodies(viewer.bookmarked_posts_select()),
                         ['hello again'])
        self.assertEqual(self.search_bodies(viewer), ['hello again'])

    def test_lists_are_unchanged_when_nothing_is_hidden(self):
        viewer = self.add_user('viewer')
        viewer.follow(self.author)
        db.session.commit()
        self.add_post('hello one', timestamp=T0)
        self.add_post('hello two', timestamp=T1)
        mine = self.add_post('hello mine', author=viewer, timestamp=T2)
        viewer.bookmark(mine)
        viewer.bookmark(self.add_post('hello three', timestamp=T_EARLY))
        self.assertEqual(self.bodies(viewer.following_posts()),
                         ['hello mine', 'hello two', 'hello one',
                          'hello three'])
        self.assertEqual(self.bodies(viewer.bookmarked_posts_select()),
                         ['hello three', 'hello mine'])
        self.assertEqual(self.search_bodies(viewer),
                         ['hello mine', 'hello two', 'hello one',
                          'hello three'])

    def test_visible_to_is_a_clause_on_hidden_and_the_author(self):
        viewer = self.add_user('viewer')
        self.add_post('shown')
        self.add_post('hidden').hidden = True
        self.add_post('own', author=viewer).hidden = True
        db.session.commit()
        query = sa.select(Post).where(Post.visible_to(viewer)).order_by(
            Post.id)
        self.assertEqual(self.bodies(query), ['shown', 'own'])

    def test_set_moderator_promotes_the_user_and_is_idempotent(self):
        u = self.add_user('susan')
        other = self.add_user('betty')
        runner = self.app.test_cli_runner()
        for _ in range(2):
            result = runner.invoke(args=['set-moderator', 'susan'])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn('susan', result.output)
            db.session.expire_all()
            self.assertIs(u.is_moderator, True)
        self.assertIs(other.is_moderator, False)

    def test_set_moderator_with_an_unknown_username_fails(self):
        u = self.add_user('susan')
        result = self.app.test_cli_runner().invoke(
            args=['set-moderator', 'nobody'])
        self.assertNotEqual(result.exit_code, 0)
        try:
            message = result.stderr
        except ValueError:
            message = result.output
        self.assertIn('nobody', message)
        db.session.expire_all()
        self.assertIs(u.is_moderator, False)


class ReportMigrationCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp, 'migrate.db')
        self.config = type('MigrationConfig', (ReportTestConfig,), {
            'SQLALCHEMY_DATABASE_URI': 'sqlite:///' + self.db_path})
        self.app = create_app(self.config)
        self.app_context = self.app.app_context()
        self.app_context.push()

    def tearDown(self):
        db.session.remove()
        db.engine.dispose()
        self.app_context.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def inspector(self):
        return sa.inspect(db.engine)

    def columns(self, table):
        return {c['name']: c for c in self.inspector().get_columns(table)}

    def test_there_is_a_single_head_and_it_descends_from_bookmarks(self):
        cfg = AlembicConfig(os.path.join(MIGRATIONS_DIR, 'alembic.ini'))
        cfg.set_main_option('script_location', MIGRATIONS_DIR)
        script = ScriptDirectory.from_config(cfg)
        self.assertEqual(len(script.get_heads()), 1)
        self.assertEqual(
            script.get_revision(REPORTS_REVISION).down_revision,
            PARENT_REVISION)

    def test_upgrade_adds_the_table_and_columns_and_downgrade_drops_them(self):
        upgrade(directory=MIGRATIONS_DIR, revision=REPORTS_REVISION)
        inspector = self.inspector()
        self.assertIn('report', inspector.get_table_names())
        columns = self.columns('report')
        self.assertEqual(
            set(columns),
            {'id', 'post_id', 'reporter_id', 'reason', 'note', 'status',
             'timestamp'})
        for name, column in columns.items():
            self.assertEqual(column['nullable'], name == 'note', name)
        self.assertEqual(
            {i['name'] for i in inspector.get_indexes('report')},
            {'ix_report_post_id', 'ix_report_reporter_id'})
        uniques = inspector.get_unique_constraints('report')
        self.assertEqual([u['name'] for u in uniques],
                         ['uq_report_reporter_post'])
        self.assertEqual(set(uniques[0]['column_names']),
                         {'reporter_id', 'post_id'})
        self.assertFalse(self.columns('user')['is_moderator']['nullable'])
        self.assertFalse(self.columns('post')['hidden']['nullable'])
        downgrade(directory=MIGRATIONS_DIR, revision=PARENT_REVISION)
        self.assertNotIn('report', self.inspector().get_table_names())
        self.assertNotIn('is_moderator', self.columns('user'))
        self.assertNotIn('hidden', self.columns('post'))
        self.assertIn('avatar_data', self.columns('user'))
        self.assertIn('language', self.columns('post'))

    def test_upgrade_makes_existing_users_and_posts_false(self):
        upgrade(directory=MIGRATIONS_DIR, revision=PARENT_REVISION)
        with db.engine.begin() as conn:
            conn.execute(sa.text(
                'INSERT INTO "user" (username, email) '
                "VALUES ('john', 'john@example.com')"))
            conn.execute(sa.text(
                'INSERT INTO post (body, timestamp, user_id) '
                "SELECT 'old post', '2026-12-01 09:00:00.000000', id "
                'FROM "user"'))
        upgrade(directory=MIGRATIONS_DIR, revision=REPORTS_REVISION)
        with db.engine.connect() as conn:
            user = conn.execute(sa.text(
                'SELECT username, is_moderator FROM "user"')).one()
            post = conn.execute(sa.text(
                'SELECT body, hidden FROM post')).one()
        self.assertEqual(tuple(user), ('john', 0))
        self.assertEqual(tuple(post), ('old post', 0))

    def test_deleting_a_post_removes_its_reports_in_the_database(self):
        upgrade(directory=MIGRATIONS_DIR, revision=REPORTS_REVISION)
        stamp = '2026-12-04 10:00:00.000000'
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute('PRAGMA foreign_keys=ON')
            user_id = conn.execute(
                'INSERT INTO "user" (username, email) '
                "VALUES ('john', 'john@example.com')").lastrowid
            kept = conn.execute(
                'INSERT INTO post (body, timestamp, user_id) VALUES (?, ?, ?)',
                ('kept', stamp, user_id)).lastrowid
            gone = conn.execute(
                'INSERT INTO post (body, timestamp, user_id) VALUES (?, ?, ?)',
                ('gone', stamp, user_id)).lastrowid
            for post_id in (kept, gone):
                conn.execute(
                    'INSERT INTO report (post_id, reporter_id, reason, '
                    'timestamp) VALUES (?, ?, ?, ?)',
                    (post_id, user_id, 'spam', stamp))
            conn.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    'INSERT INTO report (post_id, reporter_id, reason, '
                    'timestamp) VALUES (?, ?, ?, ?)',
                    (kept, user_id, 'other', stamp))
            conn.rollback()
            conn.execute('DELETE FROM post WHERE id = ?', (gone,))
            conn.commit()
            remaining = conn.execute(
                'SELECT post_id, status FROM report').fetchall()
        finally:
            conn.close()
        self.assertEqual(remaining, [(kept, 'open')])


if __name__ == '__main__':
    unittest.main(verbosity=2)
